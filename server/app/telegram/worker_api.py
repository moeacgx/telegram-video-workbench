import asyncio
import json
import os
import secrets
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import Literal
from uuid import UUID
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request as HttpRequest, build_opener

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, ValidationError
from telethon import errors

from ..assets_api import CacheDirLocator
from ..intake import Media, PgIntakeStore, raw_chat_id
from ..media_preview.original import OriginalDamaged, OriginalEvidenceConflict, OriginalUnverified
from ..site_metadata import NoRedirect
from .history import MAX_MESSAGE_ID, HistoryAlbumBoundaryError, history_page, valid_history_dates
from .inbox import PgInbox
from .jobs import PgOriginalJobs, PgTelegramJobs, RECHECK_SECONDS, record_worker_presence, worker_presence
from .recollection import selection, submit
from .original_access import ChannelChoice, ChannelFailure, PgChannelChoice
from .originals import CacheConflict, CacheRejected, configured_account, original_target, relay_channel, require_distinct_relay
from .runtime import AccountBusy, AccountUnavailable, SOURCE_READ_DENIED, SourceDenied, authorized_user, enabled, user_id


WORKER_TOKEN_KEYS = {'agent': 'WVB_TELEGRAM_AGENT_INTERNAL_TOKEN', 'bot': 'WVB_TELEGRAM_BOT_INTERNAL_TOKEN'}
AGENT_ACTIONS = frozenset({'claim', 'renew', 'finish'})


def worker_token(role):
    token = os.getenv(WORKER_TOKEN_KEYS[role], '')
    if len(token) >= 16 and token.isascii() and token.isprintable() and ' ' not in token:
        return token
    return None


def worker_tokens():
    tokens = {role: token for role in WORKER_TOKEN_KEYS if (token := worker_token(role))}
    operator_tokens = {os.getenv(key, '').strip() for key in ('WVB_TELEGRAM_OPERATOR_TOKEN', 'WVB_OPERATOR_TOKEN')}
    if not enabled() or len(set(tokens.values())) != len(tokens) or operator_tokens.intersection(tokens.values()):
        return {}
    return tokens


def intake_worker_status(db, sources, *, managed=False):
    tokens = worker_tokens()
    roles = {'source': 'agent', 'bot': 'bot'}
    status = {transport: 'offline' if role in tokens else 'not_configured' for transport, role in roles.items()}
    if managed and not enabled():
        return {'source':'disabled','bot':'disabled'}, {}
    if not tokens and not managed:
        return status, {}
    accounts = sorted({source.account for source in sources if user_id(source.account)})
    try:
        with db() as conn:
            workers, claimable = worker_presence(conn, accounts)
            if managed:
                from ..telegram_application import get
                from ..telegram_bot_settings import bot_status
                status['bot']=bot_status(conn,get(),'bot' in tokens)['state']
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return {key: 'unavailable' if role in tokens else 'not_configured' for key, role in roles.items()}, {}

    last_seen = {}
    for transport, role in roles.items():
        if role in tokens and role in workers:
            last_seen[transport] = workers[role]['seen_at']
            if workers[role]['online'] and not (managed and role=='bot'):
                status[transport] = 'online'
    if status['source'] == 'online':
        ready = sum(source.account in claimable for source in sources)
        if not ready:
            status['source'] = 'no_accounts'
        elif ready < len(sources):
            status['source'] = 'partial'
    return status, last_seen


def media_for(message):
    if message.photo:
        size = getattr(getattr(message, 'file', None), 'size', None)
        return Media('photo', None, size, caption=message.raw_text or None)
    if not message.document:
        return None
    name = getattr(message.file, 'name', None)
    duration = getattr(message.file, 'duration', None)
    video = message.video or (getattr(message.document, 'mime_type', '') or '').startswith('video/')
    return Media('video' if video else 'document', name[:300] if name else None,
                 message.document.size, duration_ms=round(duration * 1000) if duration is not None else None,
                 caption=message.raw_text or None)


async def call(action, data, *, role='agent'):
    token = worker_token(role)
    if token is None:
        raise RuntimeError(f'{WORKER_TOKEN_KEYS[role]} 缺失或格式无效。')

    def send():
        base = os.getenv('WVB_INTERNAL_API', 'http://api:8787').rstrip('/')
        request = HttpRequest(f'{base}/internal/telegram/{action}', json.dumps(data).encode(),
                              {'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'})
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=10) as response:
            return json.load(response)
    return await asyncio.to_thread(send)


async def wait_for_worker_auth(stop, role):
    if worker_token(role) is None:
        print(f'{WORKER_TOKEN_KEYS[role]} 缺失或格式无效。', flush=True)
        return False
    while not stop.is_set():
        try:
            await call('heartbeat', {'role': role}, role=role)
            return True
        except OSError as exc:
            reason = f'HTTP {exc.code}' if isinstance(exc, HTTPError) else type(exc).__name__
            print(f'Telegram {role} 内部鉴权失败（{reason}）。', flush=True)
        try:
            await asyncio.wait_for(stop.wait(), 10)
        except TimeoutError:
            pass
    return False


async def report_worker_ready(role):
    try:
        payload={'role':role,'ready':True}
        if role=='bot':
            from ..telegram_bot_settings import current
            config=current.get()
            if config is not None:payload['configRevision']=config.revision
        await call('heartbeat', payload, role=role)
    except (OSError, ValueError) as exc:
        reason = f'HTTP {exc.code}' if isinstance(exc, HTTPError) else type(exc).__name__
        print(f'Telegram {role} 心跳失败（{reason}）。', flush=True)


class IntakeScope(BaseModel):
    topic: int | None = Field(default=None, ge=1, le=MAX_MESSAGE_ID)
    first: int | None = Field(default=None, ge=1, le=MAX_MESSAGE_ID)
    last: int | None = Field(default=None, ge=1, le=MAX_MESSAGE_ID)
    start: datetime | None = None
    end: datetime | None = None


class Job(BaseModel):
    source: str
    proof: str | None = Field(None, pattern=r'^[0-9]{10}:[0-9a-f]{64}$')
    ids: list[int] | None = Field(default=None, min_length=1, max_length=100)
    first: int | None = Field(default=None, ge=1, le=MAX_MESSAGE_ID)
    last: int | None = Field(default=None, ge=1, le=MAX_MESSAGE_ID)
    scope: IntakeScope | None = None


class Lease(BaseModel):
    id: UUID
    lease: UUID


class ItemResult(BaseModel):
    messageId: int = Field(gt=0, lt=2**31)
    status: Literal['sent', 'pending', 'unknown', 'absent', 'content_protected', 'permission_denied',
                    'unsupported_form', 'missing_media', 'skipped']
    receipt: UUID | None = None
    error: str | None = Field(default=None, max_length=500)


class Finish(Lease):
    results: list[ItemResult] = Field(default_factory=list, max_length=100)
    error: str | None = Field(default=None, max_length=500)
    retryable: bool = False
    retryAfter: int = Field(default=RECHECK_SECONDS, ge=RECHECK_SECONDS, le=2**31-1)


def verified_cursor(conn, source, jobs, topic):
    # A successful send alone does not establish the forum topic. Match each
    # delivery against its registered source message before advancing.
    if source.can_have_topics and topic is None:
        return None
    expected = {}
    for job in jobs:
        if job['state'] != 'finished':
            return None
        ids = set(job['message_ids'])
        for item in job['results']:
            if item.get('status') != 'sent' or not item.get('receipt') or item.get('messageId') not in ids:
                return None
            ids.remove(item['messageId'])
            expected[item['receipt']] = item['messageId']
        if ids:
            return None
    if not expected:
        return None
    verified = conn.execute("""SELECT r.id::text AS receipt, a.source_message_id, a.source_topic_id
        FROM intake_receipts r JOIN intake_assets a ON a.id = r.asset_id
        WHERE r.id = ANY(%s::uuid[]) AND r.status = 'sent' AND a.source_chat_id = %s""",
        (list(expected), raw_chat_id(source.peer)))
    last = None
    for row in verified:
        message = expected.pop(row['receipt'], None)
        if not message or row['source_message_id'] != message or (topic and not row['source_topic_id']):
            return None
        if topic is None or row['source_topic_id'] == topic:
            last = max(last or 0, message)
    return None if expected else last


def job_body(job, *, source=None):
    results = job['results']
    body = {'id': job['id'], 'source': job['source_id'], 'ids': job['message_ids'], 'state': job['state'],
            'results': results, 'receipts': [item['receipt'] for item in results if item.get('receipt')],
            'error': job['error']}
    body['scope'] = (job.get('source_snapshot') or {}).get('intake_scope')
    body['paused'] = job.get('paused_ids', [])
    if source is not None:
        body.update(source=job.get('source_snapshot') or asdict(source), lease=job['lease_token'])
    return body


def worker_router(db, registry, *, operator=None, media_cache=None, open_user=authorized_user, bot=None, refresh_sources=None,
                  history_issuer=None, sign_selection=None):
    router = APIRouter()

    def authorize(request, key):
        token = os.getenv(key)
        if not enabled() or not token:
            raise HTTPException(503, 'Telegram not configured')
        if not secrets.compare_digest(request.headers.get('Authorization', '').encode(), f'Bearer {token}'.encode()):
            raise HTTPException(401, 'Authorization required')

    def require_operator(request, *, allow_disabled=False):
        if not enabled() and not allow_disabled:
            raise HTTPException(503, 'Telegram 尚未配置。')
        if operator is None:
            authorize(request, 'WVB_TELEGRAM_OPERATOR_TOKEN')
            return
        try:
            operator(request)
        except HTTPException as exc:
            token = os.getenv('WVB_TELEGRAM_OPERATOR_TOKEN')
            bearer = request.headers.get('Authorization', '')
            if exc.status_code != 401 or not token or not secrets.compare_digest(bearer.encode(), f'Bearer {token}'.encode()):
                raise

    def source_for(source_id):
        source = registry.get(source_id)
        if source is None:
            raise HTTPException(404, '来源未登记。')
        if not user_id(source.account):
            raise HTTPException(409, '来源未绑定 Telegram 用户账号。')
        return source

    def current_relay():
        try:
            from ..telegram_application import get
            return relay_channel(int(get().relay))
        except ValueError:
            raise HTTPException(503, 'Telegram 中转频道尚未配置。') from None

    def user_sessions(conn):
        return conn.execute("SELECT account_key FROM account_sessions WHERE kind = 'user' ORDER BY telegram_id").fetchall()

    @router.get('/api/telegram/settings')
    async def read_settings(request: Request, response: Response):
        require_operator(request,allow_disabled=True)
        response.headers['Cache-Control'] = 'private, no-store'
        from ..telegram_application import get
        account = get().relay_account
        try:
            relay = current_relay()
        except HTTPException:
            relay = None
        with db() as conn:
            choice = PgChannelChoice(conn).get()
            accounts = [row['account_key'] for row in user_sessions(conn)]
        from .account_profiles import read_profiles
        profiles=await read_profiles(db)
        return {'originalChannel': choice.model_dump(), 'defaultAccount': account,'accountProfiles':profiles,
                 'accounts': accounts, 'relay': str(relay) if relay else None,'relayName':get().relay_name,
                'bot': {'originalConfigured': bool(bot and bot.socket)},
                'sources': [{'id': source.id, 'name': source.name, 'account': source.account}
                            for source in registry.all()]}

    @router.put('/api/telegram/settings/original-channel')
    async def save_original_channel(request: Request, response: Response):
        require_operator(request,allow_disabled=True)
        response.headers['Cache-Control'] = 'private, no-store'
        try:
            choice = ChannelChoice.model_validate(await request.json())
        except (ValidationError, ValueError):
            raise HTTPException(422, '请选择自动、已登录的用户账号或 Bot。') from None

        def save():
            with db() as conn,conn.transaction():
                conn.execute('SELECT revision FROM telegram_application WHERE singleton FOR UPDATE')
                if choice.account and choice.account not in {row['account_key'] for row in user_sessions(conn)}:
                    raise HTTPException(409, '指定的 Telegram 用户账号尚无已保存的登录会话。')
                PgChannelChoice(conn).save(choice)

        await asyncio.to_thread(save)
        return choice.model_dump()

    @router.get('/api/telegram/settings/bot-permissions')
    async def bot_permissions(request: Request, response: Response):
        require_operator(request)
        try:
            require_distinct_relay(registry, raw_chat_id(current_relay()))
        except SourceDenied as exc:
            raise HTTPException(403, str(exc)) from None
        response.headers['Cache-Control'] = 'private, no-store'
        if bot is None:
            raise HTTPException(503, 'Bot 原片读取进程未配置。')
        try:
            return await bot.permissions()
        except ChannelFailure as exc:
            raise HTTPException(503, str(exc), headers={'Cache-Control': 'private, no-store'}) from None

    @router.get('/api/telegram/sources/{source_id}/history')
    async def read_history(source_id: str, request: Request, response: Response,
                           limit: int = Query(50, ge=1, le=100),
                            before: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
                            first: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
                            last: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
                            topic: int | None = Query(None,ge=1,le=MAX_MESSAGE_ID),
                           start: datetime | None = None, end: datetime | None = None):
        require_operator(request)
        source = source_for(source_id)
        if source.topic_id and source.topic_id!='all':
            if topic is not None and str(topic)!=source.topic_id:
                raise HTTPException(422,'话题与当前来源绑定不符，请重新选择来源。')
            topic=int(source.topic_id)
        if topic is not None and not source.can_have_topics:
            raise HTTPException(422,'该来源没有论坛话题。')
        response.headers['Cache-Control'] = 'private, no-store'
        if not valid_history_dates(start, end) or (first is not None and last is not None and first > last):
            raise HTTPException(422, '日期范围须包含时区且顺序有效，消息范围须从小到大。')
        try:
            async with asyncio.timeout(25), open_user(db, source.account) as tg:
                page = await history_page(tg, source, read_media=media_for, limit=limit,
                                           before=before, first=first, last=last, start=start, end=end,topic=topic,
                                            thumbnail_ticket=history_issuer(request, source) if history_issuer else None)
            if sign_selection and page['items']:
                def annotate():
                    with db() as conn:
                        rows = selection(conn, source, [i['messageId'] for i in page['items']])
                    for item in page['items']:
                        item['removed'] = rows.get(item['messageId'], {}).get('removed', False)
                await asyncio.to_thread(annotate)
            return page
        except AccountUnavailable as exc:
            raise HTTPException(409, str(exc)) from None
        except AccountBusy as exc:
            raise HTTPException(409, str(exc), headers={'Retry-After': '5'}) from None
        except (SourceDenied, *SOURCE_READ_DENIED):
            raise HTTPException(403, '当前账号没有读取该来源的权限。') from None
        except errors.FloodWaitError as exc:
            raise HTTPException(429, '读取历史被 Telegram 限流。', headers={'Retry-After': str(exc.seconds)}) from None
        except HistoryAlbumBoundaryError as exc:
            raise HTTPException(422, str(exc)) from None
        except (errors.RPCError, TimeoutError, OSError):
            raise HTTPException(502, '暂时无法读取 Telegram 来源历史。') from None

    @router.post('/api/telegram/jobs/preview')
    def preview_job(body: Job, request: Request):
        if body.proof or not body.ids:
            raise HTTPException(422, '请明确选择消息后预检。')
        return prepare_job(body, request, preview=True)

    @router.post('/api/telegram/jobs')
    def enqueue(body: Job, request: Request):
        if body.proof and not body.ids:
            raise HTTPException(422, '重采须明确选择消息。')
        return job_body(prepare_job(body, request, preview=False))

    def prepare_job(body, request, *, preview):
        require_operator(request)
        source = source_for(body.source)
        if body.ids and body.first is None and body.last is None and all(0 < i <= MAX_MESSAGE_ID for i in body.ids):
            ids = sorted(set(body.ids))
        elif body.ids is None and body.first is not None and body.last is not None and 0 <= body.last - body.first < 100:
            ids = list(range(body.first, body.last + 1))
        else:
            raise HTTPException(422, '请选择消息列表，或提交最多含 100 个消息 ID 的连续范围。')
        scope = body.scope
        if scope:
            if not valid_history_dates(scope.start, scope.end) or (scope.first and scope.last and scope.first > scope.last):
                raise HTTPException(422, '采集范围无效，请重新读取历史。')
            if scope.topic and (not source.can_have_topics or (source.topic_id not in (None, 'all', str(scope.topic)))):
                raise HTTPException(422, '采集话题与授权来源不符。')
            if any((scope.first and i < scope.first) or (scope.last and i > scope.last) for i in ids):
                raise HTTPException(422, '选择超出已应用消息范围。')
        with db() as conn,conn.transaction():
            from ..telegram_application import LOCK
            conn.execute('SELECT pg_advisory_xact_lock_shared(%s)',(LOCK,))
            conn.execute('SELECT revision FROM telegram_application WHERE singleton FOR UPDATE')
            from ..telegram_application import load,get
            from contextlib import nullcontext
            live=load(lambda:nullcontext(conn))
            if live.revision!=get().revision:
                raise HTTPException(409,'应用或中转目标已变化，请重新读取来源。')
            return submit(PgTelegramJobs(conn), source, ids, scope.model_dump(mode='json') if scope else None,
                          live, preview=preview, proof=body.proof, sign=sign_selection)

    @router.get('/api/telegram/jobs')
    def recent(request: Request, source: str | None = None, topic: int | None = Query(None,ge=1,le=MAX_MESSAGE_ID),state:str|None=None):
        if operator is None:require_operator(request)
        else:operator(request)
        selected=source_for(source) if source else None
        if topic is not None and not (selected and selected.can_have_topics):
            raise HTTPException(422, '话题需要指定论坛来源。')
        states={'pending':('queued','claimed'),'failed':('failed',),'needs_reconcile':('needs_reconcile',)}
        if state and state not in states:raise HTTPException(422,'未知采集筛选状态。')
        last=None
        with db() as conn:
            rows = conn.execute('SELECT id,source_id,account,source_peer,state,message_ids,results FROM telegram_intake_jobs '
                                'WHERE (%s::text IS NULL OR source_id=%s) AND (%s::text[] IS NULL OR state=ANY(%s)) '
                                'ORDER BY created_at DESC LIMIT 100', (source,source,list(states[state]) if state else None,list(states[state]) if state else None))
            jobs = [row for row in rows if (s:=registry.get(row['source_id'])) and
                     (s.account,s.peer)==(row['account'],row['source_peer'])]
            if selected and not state:
                last=verified_cursor(conn, selected, jobs, topic)
        return {'ids':[row['id'] for row in jobs], 'lastSent':last if source else None}

    @router.get('/api/telegram/jobs/{job_id}')
    def status(job_id: UUID, request: Request):
        if operator is None:require_operator(request)
        else:operator(request)
        with db() as conn:
            jobs = PgTelegramJobs(conn)
            job = jobs.get(job_id)
            if enabled() and job and job['state'] in ('queued', 'claimed', 'needs_reconcile') and not jobs.claimable(job['account']):
                configured = [asdict(source) for source in registry.all() if user_id(source.account)]
                jobs.fail_unrouted(configured, job_id=job_id)
                job = jobs.get(job_id)
            if job and job['state'] == 'failed':
                jobs.refresh_failed_results(job)
        if job is None:
            raise HTTPException(404, 'Job not found')
        source = registry.get(job['source_id'])
        if source is None or source.account != job['account'] or source.peer != job['source_peer']:
            raise HTTPException(403, '来源授权已变更。')
        return job_body(job)

    @router.get('/api/telegram/recovery')
    def recovery(request: Request, response: Response):
        require_operator(request)
        response.headers['Cache-Control'] = 'private, no-store'
        with db() as conn:
            return PgInbox(conn).recovery_status(current_relay())

    @router.post('/api/telegram/recovery/relay', status_code=202)
    def reconcile_relay(request: Request):
        require_operator(request)
        relay = current_relay()
        from ..telegram_application import get
        account = get().relay_account
        with db() as conn:
            if not account or not PgTelegramJobs(conn).claimable(account):
                raise HTTPException(409, '中转核对账号未登录，或当前没有 Agent 可领取。')
            return PgInbox(conn).request_relay_check(relay)

    @router.post('/api/telegram/recovery/private-gaps/{gap_id}/acknowledge')
    def acknowledge_gap(gap_id: UUID, request: Request):
        require_operator(request)
        with db() as conn:
            if not PgInbox(conn).acknowledge_gap(gap_id):
                raise HTTPException(404, '私聊补录窗口不存在。')
        return {'state': 'acknowledged'}

    def original_status(asset_id, request, *, recover):
        if operator is None:
            raise HTTPException(503, '工作台操作员会话尚未配置。')
        operator(request)
        try:
            relay = raw_chat_id(current_relay())
        except ValueError:
            relay = None
        if not enabled() or relay is None or not isinstance(media_cache, CacheDirLocator):
            raise HTTPException(503, '原片缓存或 Telegram 中转频道尚未配置。')
        with db() as conn:
            jobs = PgOriginalJobs(conn)
            with jobs.recovery_request(asset_id) if recover else nullcontext():
                row = jobs.get(asset_id)
                verified = row.get('verified') if row else None
                try:
                    original_target(PgIntakeStore(conn), registry, relay, asset_id, verified=verified)
                except LookupError as exc:
                    raise HTTPException(404, str(exc)) from None
                except SourceDenied as exc:
                    raise HTTPException(403, str(exc)) from None
                except CacheConflict as exc:
                    raise HTTPException(409, str(exc)) from None
                except CacheRejected as exc:
                    raise HTTPException(422, str(exc)) from None
                state = row['state'] if row else 'missing'
                error = row['error'] if row else None
                if state in ('queued', 'claimed'):
                    return {'state': state, 'error': error, 'verifiedChannel': None}
                try:
                    frozen = jobs.frozen_identity(asset_id)
                    original = media_cache.verified_content(asset_id, verified, frozen)
                    if state == 'ready' and original is None:
                        state = 'missing'
                except (OriginalDamaged, OriginalUnverified) as exc:
                    state = 'corrupt' if isinstance(exc, OriginalDamaged) else 'unverified'
                    error = f'{exc} 上次重取失败：{error}' if error else str(exc)
                except OriginalEvidenceConflict as exc:
                    return {'state': 'blocked', 'error': str(exc), 'verifiedChannel': None}
                except OSError:
                    raise HTTPException(503, '暂时无法核验原片缓存，请稍后重试。') from None
                if recover and state != 'ready':
                    row = jobs.request(asset_id)
                    return {'state': row['state'], 'error': row['error'], 'verifiedChannel': None}
                channel = (verified or {}).get('channel') if state == 'ready' else None
                return {'state': state, 'error': error, 'verifiedChannel': channel}

    @router.get('/api/assets/{asset_id}/original-cache')
    def read_original_cache(asset_id: UUID, request: Request, response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        return original_status(asset_id, request, recover=False)

    @router.post('/api/assets/{asset_id}/original-cache', status_code=202)
    def recover_original_cache(asset_id: UUID, request: Request, response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        return original_status(asset_id, request, recover=True)

    @router.post('/internal/telegram/{action}')
    async def worker(action: str, request: Request):
        tokens = worker_tokens()
        if not tokens or (action in AGENT_ACTIONS and 'agent' not in tokens):
            raise HTTPException(503, 'Telegram 内部鉴权未正确配置。')
        authorization = request.headers.get('Authorization', '').encode()
        role = next((role for role, token in tokens.items()
                     if secrets.compare_digest(authorization, f'Bearer {token}'.encode())), None)
        if role is None:
            raise HTTPException(401, '需要有效的 Telegram 内部令牌。')
        if action != 'heartbeat' and action not in AGENT_ACTIONS:
            raise HTTPException(404, '未知的 Telegram 内部操作。')
        if action in AGENT_ACTIONS and role != 'agent':
            raise HTTPException(403, '当前进程无权执行此操作。')
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(422, 'Invalid Telegram worker payload') from None
        if not isinstance(data, dict):
            raise HTTPException(422, 'Invalid Telegram worker payload')
        if action == 'heartbeat':
            if data.get('role') != role:
                raise HTTPException(403, '心跳角色与令牌身份不符。')
            if 'ready' in data and type(data['ready']) is not bool:
                raise HTTPException(422, '心跳就绪标记无效。')
            if data.get('ready') is True:
                revision=data.get('configRevision')
                if revision is not None and (role!='bot' or type(revision) is not int or revision<0):
                    raise HTTPException(422,'Bot 配置修订无效。')
                def persist():
                    with db() as conn:
                        record_worker_presence(conn, role)
                        if role=='bot':
                            conn.execute("UPDATE telegram_worker_presence SET config_revision=%s WHERE role='bot'",(revision,))
                await asyncio.to_thread(persist)
            return {'ok': True}
        return await asyncio.to_thread(handle, action, data)

    def handle(action, data):
        if action == 'claim':
            if refresh_sources:
                registry.refresh(refresh_sources())
            account = data.get('account')
            if user_id(account) is None:
                raise HTTPException(422, 'Invalid Telegram account')
            with db() as conn:
                jobs = PgTelegramJobs(conn)
                if not jobs.claimable(account):
                    return None
                job = jobs.claim(account)
                if job is None:
                    return None
                source = registry.get(job['source_id'])
                if source is not None and source.account == account and source.peer == job['source_peer']:
                    snapshot = job.get('source_snapshot') or {}
                    if not snapshot.get('recollect') or all(snapshot.get(k) == v for k, v in asdict(source).items()):
                        return job_body(job, source=source)
                jobs.finish(job['id'], job['lease_token'], 'failed', job['results'], '来源授权或聊天标识已变更。')
                return None
        if action in ('renew', 'finish'):
            try:
                lease = Lease.model_validate(data) if action == 'renew' else Finish.model_validate(data)
            except ValidationError:
                raise HTTPException(422, 'Invalid lease or results') from None
            with db() as conn:
                jobs = PgTelegramJobs(conn)
                if action == 'renew':
                    updated = jobs.renew(lease.id, lease.lease)
                else:
                    open_status = {'pending', 'unknown', 'absent'}
                    if lease.retryable or any(item.status in open_status for item in lease.results):
                        state = 'needs_reconcile'
                    elif lease.error or any(item.status != 'sent' for item in lease.results):
                        state = 'failed'
                    else:
                        state = 'finished'
                    if not lease.error and not lease.results:
                        raise HTTPException(422, 'Missing per-message results')
                    if lease.results:
                        job = jobs.get(lease.id)
                        if job is None or job['lease_token'] != lease.lease:
                            raise HTTPException(409, '领取令牌失效或已过期。')
                        if [item.messageId for item in lease.results] != job['message_ids']:
                            raise HTTPException(422, '回执条目须按顺序对应所有已领取的消息。')
                    results = [item.model_dump(mode='json') for item in lease.results] or None
                    updated = jobs.finish(lease.id, lease.lease, state, results, lease.error, lease.retryAfter)
            if not updated:
                raise HTTPException(409, '领取令牌失效或已过期。')
            return {'ok': True}
        raise HTTPException(404, 'Unknown worker action')

    return router
