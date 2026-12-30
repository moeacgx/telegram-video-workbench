"""管理 Telegram 官方扫码登录的进程内挑战。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import ceil

from fastapi import HTTPException
from pydantic import SecretStr
from telethon import errors


_log = logging.getLogger('uvicorn.error')

TWO_FACTOR_SECONDS = 120
MAX_SCAN_SECONDS = 120
RESULT_SECONDS = 300
MAX_RESULTS = 32
ACTIVE = {'starting', 'waiting_scan', 'password_required'}


def operator_fingerprint(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def missing_challenge():
    return HTTPException(409, 'Login challenge missing, expired or out of sequence')


def rate_limited(seconds):
    return HTTPException(429, 'Telegram rate limit', headers={'Retry-After': str(max(1, ceil(seconds)))})


@dataclass(repr=False)
class Challenge:
    id: str
    owner: bytes
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    status: str = 'starting'
    qr_url: str | None = None
    expires_at: datetime | None = None
    deadline: float = 0
    retain_until: float = 0
    telegram_id: str | None = None
    failure: HTTPException | None = None
    task: asyncio.Task | None = None
    answer: asyncio.Future[SecretStr] | None = None
    reply: asyncio.Future | None = None

    def result(self):
        result = {'status': self.status}
        if self.telegram_id is not None:
            result['telegramId'] = self.telegram_id
        elif self.status == 'password_required':
            result['expiresAt'] = self.expires_at.isoformat()
        return result


class QrLogin:
    def __init__(self, factory, cipher, persist, on_saved, still_authorized):
        self.factory = factory
        self.cipher = cipher
        self.persist = persist
        self.on_saved = on_saved
        self.still_authorized = still_authorized
        self.records: dict[str, Challenge] = {}
        self.active = None
        self.lock = asyncio.Lock()
        self.next_start = 0.0

    @asynccontextmanager
    async def lifespan(self, _app):
        try:
            yield
        finally:
            if self.active is not None:
                await self.cancel(self.active)
            self.records.clear()

    async def start(self, owner):
        loop = asyncio.get_running_loop()
        async with self.lock:
            if not self.still_authorized(owner):
                raise HTTPException(401, 'Operator authorization required')
            record = self.active
            if record and (record.status not in ACTIVE or not secrets.compare_digest(record.owner, owner)):
                await self.cancel(record)
                record = None
                if not self.still_authorized(owner):
                    raise HTTPException(401, 'Operator authorization required')
            if record is None:
                remaining = self.next_start - loop.time()
                if remaining > 0:
                    raise rate_limited(remaining)
                self.cipher()
                self.records = {key: value for key, value in self.records.items() if value.retain_until > loop.time()}
                if len(self.records) >= MAX_RESULTS:
                    del self.records[next(iter(self.records))]
                record = Challenge(secrets.token_urlsafe(32), owner)
                self.active = record
                self.records[record.id] = record
                record.task = asyncio.create_task(self._run(record))
        await record.ready.wait()
        if not self.still_authorized(owner):
            raise HTTPException(401, 'Operator authorization required')
        if record.failure is not None:
            error = record.failure
            raise HTTPException(error.status_code, error.detail, headers=error.headers)
        result = {'challenge': record.id, **record.result()}
        if record.status == 'waiting_scan':
            result.update(qrUrl=record.qr_url, expiresAt=record.expires_at.isoformat())
        return result

    def lookup(self, owner, challenge):
        record = self.records.get(challenge)
        if (record is None or not secrets.compare_digest(record.owner, owner)
                or (record.retain_until and record.retain_until <= asyncio.get_running_loop().time())):
            raise missing_challenge()
        return record

    async def status(self, record):
        if record.status not in ACTIVE:
            await asyncio.gather(asyncio.shield(record.task), return_exceptions=True)
        return record.result()

    async def cancel(self, record):
        if record.status in ACTIVE:
            record.status = 'cancelled'
            record.task.cancel()
        await asyncio.gather(asyncio.shield(record.task), return_exceptions=True)
        # 任务可能在获得首次执行机会之前被取消。
        record.ready.set()
        if self.active is record:
            self.active = None
            record.retain_until = asyncio.get_running_loop().time() + RESULT_SECONDS
        return record.result()

    async def verify(self, record, answer):
        if (record.status != 'password_required' or record.answer is None or record.answer.done()
                or asyncio.get_running_loop().time() >= record.deadline):
            raise missing_challenge()
        reply = record.reply = asyncio.get_running_loop().create_future()
        record.answer.set_result(answer)
        result = await asyncio.shield(reply)
        if isinstance(result, HTTPException):
            raise result
        return result

    async def _run(self, record):
        loop = asyncio.get_running_loop()
        tg = None
        failure = None
        try:
            try:
                tg = self.factory('')
            except ValueError:
                raise HTTPException(503, 'Telegram credentials not configured') from None
            await asyncio.wait_for(tg.connect(), 15)
            qr = await asyncio.wait_for(tg.qr_login(), 20)
            now = datetime.now(UTC)
            record.expires_at = min(qr.expires, now + timedelta(seconds=MAX_SCAN_SECONDS))
            record.deadline = loop.time() + (record.expires_at - now).total_seconds()
            if record.deadline <= loop.time():
                record.status = 'expired'
                return
            record.qr_url = qr.url
            record.status = 'waiting_scan'
            # wait 会先安装 UpdateLoginToken 监听，再首次让出事件循环。
            loop.call_soon(record.ready.set)
            try:
                async with asyncio.timeout_at(record.deadline):
                    user = await qr.wait()
            except errors.SessionPasswordNeededError:
                if loop.time() >= record.deadline:
                    record.status = 'expired'
                    return
                if not self.still_authorized(record.owner):
                    record.status = 'cancelled'
                    return
                record.qr_url = None
                record.expires_at = datetime.now(UTC) + timedelta(seconds=TWO_FACTOR_SECONDS)
                record.deadline = loop.time() + TWO_FACTOR_SECONDS
                record.status = 'password_required'
                async with asyncio.timeout_at(record.deadline):
                    user = await self._verify_with_telegram(record, tg)
            if loop.time() >= record.deadline:
                record.status = 'expired'
            elif not self.still_authorized(record.owner):
                record.status = 'cancelled'
            else:
                if user.bot:
                    raise ValueError('Expected a Telegram user session')
                self.persist(tg, user, self.cipher())
                record.telegram_id = str(user.id)
                record.status = 'signed_in'
                self.on_saved()
        except (TimeoutError, errors.AuthTokenExpiredError) as exc:
            if record.status == 'starting':
                _log.warning('Telegram 扫码登录超时 status=%s error=%s', record.status, type(exc).__name__)
                failure = HTTPException(502, 'Telegram login timed out')
            else:
                record.status = 'expired'
        except asyncio.CancelledError:
            record.status = 'cancelled'
        except errors.FloodWaitError as exc:
            self.next_start = max(self.next_start, loop.time() + exc.seconds)
            failure = rate_limited(exc.seconds)
        except HTTPException as exc:
            failure = HTTPException(exc.status_code, exc.detail, headers=exc.headers)
        except Exception as exc:
            _log.warning('Telegram 扫码登录失败 status=%s error=%s', record.status, type(exc).__name__)
            failure = HTTPException(502, 'Telegram login or session storage failed')
        finally:
            if failure and record.status in ACTIVE:
                record.failure = failure
                record.status = 'failed'
            record.qr_url = None
            record.answer = None
            try:
                if tg is not None:
                    await asyncio.wait_for(tg.disconnect(), 5)
            except Exception:
                pass
            finally:
                record.retain_until = loop.time() + RESULT_SECONDS
                if self.active is record:
                    self.active = None
                if record.reply is not None:
                    result = record.result() if record.status == 'signed_in' else failure or missing_challenge()
                    record.reply.set_result(result)
                    record.reply = None
                record.ready.set()

    async def _verify_with_telegram(self, record, tg):
        loop = asyncio.get_running_loop()
        rejected = 0
        next_attempt = 0.0
        while True:
            record.answer = loop.create_future()
            answer = await record.answer
            record.answer = None
            remaining = next_attempt - loop.time()
            if remaining > 0:
                failure = rate_limited(remaining)
            elif not self.still_authorized(record.owner):
                raise HTTPException(401, 'Operator authorization required')
            else:
                try:
                    return await tg.sign_in(password=answer.get_secret_value())
                except errors.PasswordHashInvalidError:
                    rejected += 1
                    if rejected >= 5:
                        raise HTTPException(429, 'Too many attempts; start a new QR login') from None
                    failure = HTTPException(422, 'Telegram rejected login input')
                except errors.FloodWaitError as exc:
                    next_attempt = loop.time() + exc.seconds
                    failure = rate_limited(exc.seconds)
            del answer
            record.reply.set_result(failure)
            record.reply = None
