import asyncio
import logging
import os
import secrets
import time
from hashlib import sha256

import psycopg

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr

from .session_crypto import SessionCipher, SessionKeyError
from .sessions import save_session
from .telegram_qr_login import QrLogin, operator_fingerprint
from .telegram.runtime import client, enabled


_log = logging.getLogger('uvicorn.error')


class LoginInput(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    phone: SecretStr | None = None
    challenge: SecretStr | None = None
    code: SecretStr | None = None
    password: SecretStr | None = None


def operator_token() -> str | None:
    return os.getenv('WVB_TELEGRAM_OPERATOR_TOKEN') if enabled() else None


def authorize(request: Request) -> str:
    token = operator_token()
    if not token:
        raise HTTPException(503, 'Telegram not configured')
    if not secrets.compare_digest(request.headers.get('Authorization', '').encode(), f'Bearer {token}'.encode()):
        raise HTTPException(401, 'Operator authorization required')
    return token


def session_cipher():
    try:
        return SessionCipher.from_env()
    except SessionKeyError:
        raise HTTPException(503, 'Telegram session encryption not configured') from None


async def login_input(request: Request) -> LoginInput:
    try:
        return LoginInput.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, 'Invalid login input') from None


def login_client(session=''):
    # Telethon 切换到账号所在的 DC 后，需要重试才能完成登录请求。
    return client(session, request_retries=2)


def login_router(db, factory=login_client, *, on_saved=lambda: None, authorize_owner=None, owner_valid=None,
                 sources=lambda: (), latest_application=None):
    def app_fingerprint(application):
        return sha256(f'{application.revision}\0{application.enabled}\0{application.api_id}\0{application.api_hash}'.encode()).hexdigest().encode()

    def request_owner(request: Request) -> bytes:
        if authorize_owner is not None:
            from .telegram_application import get
            return authorize_owner(request)+b'.'+app_fingerprint(get())
        return operator_fingerprint(authorize(request))

    def valid_owner(owner: bytes) -> bool:
        if owner_valid is not None:
            from .telegram_application import get
            identity,separator,fingerprint=owner.rpartition(b'.')
            try:
                application=latest_application() if latest_application else get()
                return bool(separator) and owner_valid(identity) and secrets.compare_digest(fingerprint,app_fingerprint(application))
            except (HTTPException,psycopg.Error):
                return False
        token = operator_token()
        return bool(token) and secrets.compare_digest(owner, operator_fingerprint(token))

    def require_ready():
        # The bearer-only compatibility path exists solely for explicit offline test
        # fixtures. Production routes are always bound to the admin session below.
        if authorize_owner is None:
            return
        if not enabled():
            raise HTTPException(503, 'Telegram login service disabled')
        from .telegram_application import get
        from .telegram_application import configured
        if not configured(get().api_id,get().api_hash):
            raise HTTPException(503, 'Telegram application configuration missing')
        session_cipher()

    def persist(tg, user, cipher):
        from .telegram.account_profiles import save_profile
        with db() as conn,conn.transaction():
            if authorize_owner is not None:
                from .telegram_application import get
                revision=conn.execute('SELECT revision FROM telegram_application WHERE singleton FOR UPDATE').fetchone()['revision']
                if revision!=get().revision:
                    raise HTTPException(409,'账号或应用已变更，请重新开始登录。')
            save_session(conn, cipher, 'user', user.id, tg.session.save())
            save_profile(conn,user)
            conn.execute("UPDATE account_sessions SET session_status='authorized',session_checked_at=now() WHERE kind='user' AND telegram_id=%s",(user.id,))

    qr = QrLogin(factory, session_cipher, persist, on_saved, valid_owner)
    router = APIRouter(prefix='/api/telegram/login', lifespan=qr.lifespan)
    pending = {}
    lock = asyncio.Lock()
    next_send = 0.0

    @router.post('/qr/{step}')
    async def qr_login(step: str, request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            owner = request_owner(request)
            require_ready()
            body = await login_input(request)
            if step == 'start':
                return await qr.start(owner)
            challenge = body.challenge.get_secret_value() if body.challenge else ''
            record = qr.lookup(owner, challenge)
            if step == 'status':
                return await qr.status(record)
            if step == 'cancel':
                return await qr.cancel(record)
            if step == 'password' and body.password:
                return await qr.verify(record, body.password)
            raise HTTPException(422, 'Missing login input')
        except HTTPException as exc:
            raise HTTPException(exc.status_code, exc.detail,
                                headers={**(exc.headers or {}), 'Cache-Control': 'no-store'}) from None

    @router.get('/status')
    async def login_status(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        request_owner(request)
        from .telegram_application import get, configured
        application=get()
        meta={'mode':application.api_mode,'defaultConfigured':application.default_configured}
        if not enabled():
            return {'status': 'disabled', 'missing': [], 'accounts': [], **meta}
        missing = []
        if not configured(application.api_id,application.api_hash):
            missing.append('application')
        try:
            SessionCipher.from_env()
        except SessionKeyError:
            missing.append('session_encryption')
        if missing:
            return {'status': 'missing_config', 'missing': missing, 'accounts': [], **meta}
        with db() as conn:
            accounts = sorted({row['account_key'] for row in conn.execute('SELECT account_key FROM account_sessions')
                               if isinstance(row['account_key'], str) and row['account_key'].startswith('user:')})
        try:
            bound = {entry[0].account if isinstance(entry,tuple) else entry.account for entry in sources()}
        except (HTTPException,psycopg.Error):
            bound = None
        return {'status': 'ready', 'missing': [], 'accounts': [
            {'telegramId': account[5:], 'sourceBound': account in bound if bound is not None else None} for account in accounts
        ], **meta}

    @router.post('/cancel')
    async def cancel_phone(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        owner = request_owner(request)
        body = await login_input(request)
        challenge = body.challenge.get_secret_value() if body.challenge else ''
        async with lock:
            if challenge:
                record = pending.get(challenge)
                if record and record[6] == owner:
                    pending.pop(challenge, None)
            else:
                # If the UI closed while /send was in flight, the challenge ID was
                # not yet available. The shared lock serializes this cleanup after it.
                for key, record in list(pending.items()):
                    if record[6] == owner:
                        pending.pop(key, None)
        return {'status': 'cancelled'}

    @router.post('/{step}')
    async def login(step: str, request: Request, response: Response):
        nonlocal next_send
        response.headers['Cache-Control'] = 'no-store'
        owner = request_owner(request)
        require_ready()
        cipher = session_cipher()
        body = await login_input(request)
        async with lock:
            now = time.monotonic()
            for key, value in list(pending.items()):
                if value[0] <= now:
                    del pending[key]
            field = getattr(body, step, None) if step in ('code', 'password') else body.phone
            if step not in ('send', 'code', 'password') or not field:
                raise HTTPException(422, 'Missing login input')
            value = field.get_secret_value()
            if step == 'send':
                if len(pending) >= 16 or now < next_send:
                    raise HTTPException(429, 'Wait before sending another code', headers={'Retry-After': str(max(1, int(next_send-now+0.999)))})
                next_send = now + 5
                phone, state, code_hash = value, '', None
                challenge = secrets.token_urlsafe(32)
            else:
                challenge = body.challenge.get_secret_value() if body.challenge else ''
                record = pending.get(challenge)
                if not record or record[4] != step:
                    raise HTTPException(409, 'Login challenge missing, expired or out of sequence')
                if record[6] != owner:
                    raise HTTPException(409, 'Login challenge missing, expired or out of sequence')
                deadline, phone, state, code_hash, _, tries, _owner = record
                if tries >= 5:
                    del pending[challenge]
                    raise HTTPException(429, 'Too many attempts; send another code')
                pending[challenge] = (*record[:5], tries + 1, record[6])
            try:
                tg = factory(state)
            except ValueError:
                raise HTTPException(503, 'Telegram credentials not configured') from None
            try:
                await asyncio.wait_for(tg.connect(), 15)
                if step == 'send':
                    sent = await asyncio.wait_for(tg.send_code_request(phone), 20)
                    pending[challenge] = (now + 300, phone, tg.session.save(), sent.phone_code_hash, 'code', 0, owner)
                    response.headers['Retry-After'] = '5'
                    return {'status': 'code_required', 'challenge': challenge}
                args = {'phone': phone, 'code': value, 'phone_code_hash': code_hash} if step == 'code' else {'password': value}
                user = await asyncio.wait_for(tg.sign_in(**args), 20)
                if not valid_owner(owner):
                    pending.pop(challenge,None)
                    raise HTTPException(409,'管理员会话或应用配置已变化，请重新登录。')
                persist(tg, user, cipher)
                del pending[challenge]
                on_saved()
                return {'status': 'signed_in', 'telegramId': str(user.id)}
            except HTTPException:
                raise
            except Exception as exc:
                name = type(exc).__name__
                if name == 'SessionPasswordNeededError' and step == 'code':
                    pending[challenge] = (deadline, phone, tg.session.save(), code_hash, 'password', 0, owner)
                    return {'status': 'password_required', 'challenge': challenge}
                if name == 'PhoneCodeExpiredError':
                    pending.pop(challenge, None)
                    raise HTTPException(409, 'Telegram code expired') from None
                if name in {'PhoneCodeInvalidError', 'PhoneNumberInvalidError', 'PasswordHashInvalidError'}:
                    raise HTTPException(422, 'Telegram rejected login input') from None
                if name == 'FloodWaitError':
                    seconds = max(1, int(exc.seconds))
                    if step == 'send':
                        next_send = max(next_send, time.monotonic() + seconds)
                    raise HTTPException(429, 'Telegram rate limit', headers={'Retry-After': str(seconds)}) from None
                _log.warning('Telegram 手机号登录失败 step=%s error=%s', step, name)
                raise HTTPException(502, 'Telegram login or session storage failed') from None
            finally:
                await tg.disconnect()

    return router
