import asyncio
import hashlib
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
from telethon import errors, types

from ..assets_api import CacheDirLocator
from ..intake import Media, PgIntakeStore, raw_chat_id
from ..media_preview.original import OriginalDamaged, OriginalEvidenceConflict, OriginalUnverified
from ..site_metadata import NoRedirect
from ..topics import is_ordinary_group
from .history import MAX_MESSAGE_ID, HistoryAlbumBoundaryError, history_page, valid_history_dates
from .inbox import PgInbox
from .jobs import PgOriginalJobs, PgTelegramJobs, RECHECK_SECONDS, record_worker_presence, worker_presence
from .recollection import selection, submit
from .original_access import ChannelChoice, ChannelFailure, PgChannelChoice
from .originals import CacheConflict, CacheRejected, configured_account, original_target, relay_channel, require_distinct_relay
from .runtime import AccountBusy, AccountUnavailable, SOURCE_READ_DENIED, SourceDenied, authorized_user, enabled, user_id


WORKER_TOKEN_KEYS = {'agent': 'WVB_TELEGRAM_AGENT_INTERNAL_TOKEN', 'bot': 'WVB_TELEGRAM_BOT_INTERNAL_TOKEN'}
AGENT_ACTIONS = frozenset({'claim', 'renew', 'finish'})
MAX_RANGE_MESSAGES = 1000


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
    media = getattr(message, 'media', None)
    # Telethon's convenience photo/document properties also expose web preview
    # media and service actions such as ChatEditPhoto. Those are not copyable
    # source media, even though `.photo`/`.document` look non-empty.
    if getattr(message, 'action', None) is not None or getattr(message, 'web_preview', None) is not None:
        return None
    if isinstance(media, types.MessageMediaWebPage):
        return None
    if isinstance(media, types.MessageMediaPhoto):
        if not isinstance(getattr(media, 'photo', None), types.Photo):
            return None
        is_photo = True
    elif isinstance(media, types.MessageMediaDocument):
        if not isinstance(getattr(media, 'document', None), types.Document):
            return None
        is_photo = False
    else:
        # Synthetic fixtures do not carry Telethon media types; keep their
        # duck-typed photo/document handling without accepting previews above.
        is_photo = bool(getattr(message, 'photo', None))
        if not is_photo and not getattr(message, 'document', None):
            return None
    if is_photo:
        size = getattr(getattr(message, 'file', None), 'size', None)
        return Media('photo', None, size, caption=getattr(message, 'raw_text', None) or None)
    document = getattr(message, 'document', None)
    file = getattr(message, 'file', None)
    name = getattr(file, 'name', None)
    duration = getattr(file, 'duration', None)
    video = getattr(message, 'video', None) or (getattr(document, 'mime_type', '') or '').startswith('video/')
    return Media('video' if video else 'document', name[:300] if name else None,
                 getattr(document, 'size', None),
                 duration_ms=round(duration * 1000) if duration is not None else None,
                 caption=getattr(message, 'raw_text', None) or None)


def source_binding_token(conn, source, *, fixed=False) -> str:
    row = conn.execute(
        'SELECT revision,peer,account,forum,kind,topic_id FROM console_sources WHERE id=%s',
        (source.id,)).fetchone()
    if row is not None and not fixed and (
            row['peer'] != source.peer or row['account'] != (source.account or '')
            or bool(row['forum']) != bool(source.forum) or row['kind'] != source.kind
            or row['topic_id'] != source.topic_id):
        raise HTTPException(409, '来源绑定已变化，请重新读取来源历史。')
    value = [source.id, source.kind, str(source.peer), source.account or '', bool(source.forum),
             source.topic_id, row['revision'] if row else None]
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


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
    binding: str | None = Field(None, pattern=r'^[0-9a-f]{64}$')
    ids: list[int] | None = Field(default=None, min_length=1)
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
    results: list[ItemResult] = Field(default_factory=list)
    error: str | None = Field(default=None, max_length=500)
    retryable: bool = False
    retryAfter: int = Field(default=RECHECK_SECONDS, ge=1, le=2**31-1)
    deferAuto: bool = False


def verified_cursor(conn, source, topic):
    # A successful send alone does not establish the forum topic. Match each
    # delivery against its registered source message before advancing.
    if source.can_have_topics and topic is None:
        return None
    recent = """
        WITH recent AS (
          SELECT id,state,account,source_peer,message_ids,results
          FROM telegram_intake_jobs
          WHERE source_id=%s AND COALESCE(source_snapshot->>'auto_listen','false') <> 'true'
          ORDER BY created_at DESC, id DESC LIMIT 100
        ), selected AS (
          SELECT * FROM recent WHERE account=%s AND source_peer=%s
        )
    """
    row = conn.execute(recent + """,
        stats AS (
          SELECT count(*) AS jobs,
                 count(*) FILTER (
                   WHERE r.state='finished'
                     AND jsonb_array_length(r.results)=jsonb_array_length(r.message_ids)
                     AND jsonb_array_length(r.results)=(
                       SELECT count(DISTINCT i->>'messageId') FROM jsonb_array_elements(r.results) i)
                     AND jsonb_array_length(r.results)=(
                       SELECT count(DISTINCT i->>'receipt') FROM jsonb_array_elements(r.results) i)
                     AND NOT EXISTS (
                       SELECT i->>'messageId' FROM jsonb_array_elements(r.results) i
                       EXCEPT
                       SELECT m FROM jsonb_array_elements_text(r.message_ids) m)
                     AND NOT EXISTS (
                       SELECT m FROM jsonb_array_elements_text(r.message_ids) m
                       EXCEPT
                       SELECT i->>'messageId' FROM jsonb_array_elements(r.results) i)
                     AND NOT EXISTS (
                       SELECT 1 FROM jsonb_array_elements(r.results) i
                     WHERE i->>'status' IS DISTINCT FROM 'sent'
                       OR COALESCE(i->>'receipt','')=''
                       OR COALESCE(i->>'receipt','') !~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
                       OR COALESCE(i->>'messageId','') !~ '^[0-9]+$')
                 ) AS valid,
                 COALESCE(sum(jsonb_array_length(r.results)),0) AS items
          FROM selected r
        ),
        verified AS (
          SELECT count(*) AS verified_items,
                 count(a.id) AS matched,
                 max((i->>'messageId')::bigint) FILTER (
                   WHERE a.id IS NOT NULL AND (%s::bigint IS NULL OR a.source_topic_id=%s::bigint)
                 ) AS last,
                 count(*) FILTER (
                   WHERE a.id IS NOT NULL AND %s::bigint IS NOT NULL
                     AND COALESCE(a.source_topic_id,0) = 0
                 ) AS missing_topic
          FROM selected s
          CROSS JOIN LATERAL jsonb_array_elements(s.results) i
          LEFT JOIN intake_receipts rc
            ON rc.id = CASE
                 WHEN COALESCE(i->>'receipt','') ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
                 THEN (i->>'receipt')::uuid
               END
           AND rc.status = 'sent'
          LEFT JOIN intake_assets a
            ON a.id = rc.asset_id AND a.source_chat_id = %s AND a.source_account = %s
           AND a.source_message_id = (i->>'messageId')::bigint
           AND NOT a.source_conflict
        )
        SELECT jobs, valid, items, verified_items, matched, last, missing_topic
        FROM stats CROSS JOIN verified
    """, (source.id, source.account, source.peer, topic, topic, topic,
          raw_chat_id(source.peer), source.account if is_ordinary_group(source) else '')).fetchone()
    if row['jobs'] <= 0 or row['valid'] != row['jobs'] or row['items'] <= 0:
        return None
    if (row['matched'] != row['verified_items'] or row['missing_topic'] > 0
            or row['verified_items'] != row['items']):
        return None
    return row['last']


def job_body(job, *, source=None):
    results = job['results']
    body = {'id': job['id'], 'source': job['source_id'], 'ids': job['message_ids'], 'state': job['state'],
            'results': results, 'receipts': [item['receipt'] for item in results if item.get('receipt')],
            'error': job['error'], 'autoListen': bool((job.get('source_snapshot') or {}).get('auto_listen'))}
    stored = job.get('source_snapshot') or {}
    scope = stored.get('intake_scope')
    if stored.get('auto_listen') and int(stored.get('listen_topic') or 0) > 0:
        scope = {**(scope or {}), 'topic': int(stored['listen_topic'])}
    body['scope'] = scope
    body['paused'] = job.get('paused_ids', [])
    if source is not None:
        snapshot = asdict(source)
        snapshot['allow_copy_media'] = (bool(stored.get('allow_copy_media'))
                                        and bool(source.allow_copy_media))
        for key in ('recollect', 'intake_scope', 'auto_listen', 'listen_topic',
                    'listen_group_epoch', 'listen_topic_epoch'):
            if key in stored:
                snapshot[key] = stored[key]
        body.update(source=snapshot, lease=job['lease_token'])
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
                           after: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
                           order: Literal['asc', 'desc'] = Query('desc'),
                           first: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
                           last: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
                           topic: int | None = Query(None, ge=1, le=MAX_MESSAGE_ID),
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
        if (before is not None and after is not None) or (order == 'asc' and before is not None) or (order == 'desc' and after is not None):
            raise HTTPException(422, '分页游标与排序方向不匹配。')
        if not valid_history_dates(start, end) or (first is not None and last is not None and first > last):
            raise HTTPException(422, '日期范围须包含时区且顺序有效，消息范围须从小到大。')
        with db() as conn:
            binding = source_binding_token(conn, source, fixed=source in registry.fixed)
        from .listen import flood_wait_remaining, record_flood_wait
        remaining = flood_wait_remaining(source.account, db=db)
        if remaining > 0:
            raise HTTPException(429, '该账号正在等待 Telegram 限流恢复，请稍后重试。',
                                headers={'Retry-After': str(max(1, int(remaining) + 1))})
        try:
            async with asyncio.timeout(25), open_user(db, source.account) as tg:
                page = await history_page(tg, source, read_media=media_for, limit=limit,
                                           before=before, after=after, order=order,
                                           first=first, last=last, start=start, end=end, topic=topic,
                                           thumbnail_ticket=history_issuer(request, source) if history_issuer else None)
            if sign_selection and page['items']:
                def annotate():
                    with db() as conn:
                        rows = selection(conn, source, [i['messageId'] for i in page['items']])
                    for item in page['items']:
                        item['removed'] = rows.get(item['messageId'], {}).get('removed', False)
                await asyncio.to_thread(annotate)
            with db() as conn:
                if source_binding_token(conn, source, fixed=source in registry.fixed) != binding:
                    raise HTTPException(409, '来源绑定已变化，请重新读取历史。')
            page['binding'] = binding
            return page
        except AccountUnavailable as exc:
            raise HTTPException(409, str(exc)) from None
        except AccountBusy as exc:
            raise HTTPException(409, str(exc), headers={'Retry-After': '5'}) from None
        except (SourceDenied, *SOURCE_READ_DENIED):
            raise HTTPException(403, '当前账号没有读取该来源的权限。') from None
        except errors.FloodWaitError as exc:
            record_flood_wait(source.account, exc.seconds, db=db)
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
        elif body.ids is None and body.first is not None and body.last is not None and body.first <= body.last:
            if body.last - body.first >= MAX_RANGE_MESSAGES:
                raise HTTPException(422, f'连续消息范围一次最多 {MAX_RANGE_MESSAGES} 条消息，请直接提交明确选择的消息 ID 列表。')
            ids = list(range(body.first, body.last + 1))
        else:
            raise HTTPException(422, '请提交明确选择的消息 ID 列表，或有效的连续消息范围。')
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
            scope_data = scope.model_dump(mode='json') if scope else None
            if body.proof:
                from hashlib import sha256
                used = conn.execute('SELECT id FROM telegram_intake_jobs WHERE confirmation_hash=%s',
                                    (sha256(body.proof.encode()).hexdigest(),)).fetchone()
                if used is not None:
                    existing = PgTelegramJobs(conn).get(used['id'])
                    if existing is None or (
                            existing['source_id'], existing['account'], existing['source_peer'],
                            existing['message_ids'], (existing.get('source_snapshot') or {}).get('intake_scope'),
                    ) != (source.id, source.account, source.peer, ids, scope_data):
                        raise HTTPException(409, '确认与所选来源、消息或范围不符。')
                    return existing
            current_binding = source_binding_token(conn, source, fixed=source in registry.fixed)
            from ..topics import is_ordinary_group
            if body.binding:
                if body.binding != current_binding:
                    raise HTTPException(409, '来源绑定已变化，请重新读取历史后再提交。')
            elif is_ordinary_group(source):
                raise HTTPException(409, '请重新读取来源历史后再提交。')
            job = submit(PgTelegramJobs(conn), source, ids, scope_data,
                         live, preview=preview, proof=body.proof, sign=sign_selection)
            return job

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
            rows = conn.execute('SELECT id,source_id,account,source_peer FROM telegram_intake_jobs '
                                'WHERE (%s::text IS NULL OR source_id=%s) AND (%s::text[] IS NULL OR state=ANY(%s)) '
                                'ORDER BY created_at DESC LIMIT 100', (source,source,list(states[state]) if state else None,list(states[state]) if state else None))
            jobs = [row for row in rows if (s:=registry.get(row['source_id'])) and
                     (s.account,s.peer)==(row['account'],row['source_peer'])]
            if selected and not state:
                last=verified_cursor(conn, selected, topic)
        return {'ids':[row['id'] for row in jobs], 'lastSent':last if source else None}

    @router.get('/api/telegram/jobs/{job_id}')
    def status(job_id: UUID, request: Request):
        if operator is None:require_operator(request)
        else:operator(request)
        with db() as conn, conn.transaction():
            jobs = PgTelegramJobs(conn)
            job = jobs.get(job_id)
            if enabled() and job and job['state'] in ('queued', 'claimed', 'needs_reconcile') and not jobs.claimable(job['account']):
                configured = [asdict(source) for source in registry.all() if user_id(source.account)]
                jobs.fail_unrouted(
                    configured, job_id=job_id, skip_auto=True,
                    fixed_accounts={source.id: source.account or '' for source in registry.fixed},
                    registry=registry)
                job = jobs.get(job_id)
            if job and job['state'] == 'failed':
                locked = getattr(jobs, 'get_locked', None)
                if locked is not None:
                    job = locked(job_id) or job
                started_ids = {item['messageId'] for item in (job.get('results') or [])
                               if item.get('status') in ('sent', 'pending', 'unknown')}
                before = json.dumps(job.get('results') or [], default=str, sort_keys=True)
                jobs.refresh_failed_results(job)
                changed = json.dumps(job.get('results') or [], default=str, sort_keys=True) != before
                if changed:
                    conn.execute('UPDATE telegram_intake_jobs SET results = %s::jsonb WHERE id = %s',
                                 (json.dumps(job['results']), job['id']))
                if changed and not (job.get('source_snapshot') or {}).get('auto_listen'):
                    eligible = {**job, 'results': [item for item in (job.get('results') or [])
                                                   if item.get('messageId') in started_ids]}
                    if eligible['results']:
                        jobs.advance_collect_cursors(eligible, registry=registry)
            source = registry.get(job['source_id']) if job is not None else None
            binding = (source_binding_token(conn, source, fixed=source in registry.fixed)
                       if source is not None and source.account == job['account']
                       and source.peer == job['source_peer'] else None)
        if job is None:
            raise HTTPException(404, 'Job not found')
        if binding is None:
            raise HTTPException(403, '来源授权已变更。')
        body = job_body(job)
        body['binding'] = binding
        return body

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
        if not isinstance(media_cache, CacheDirLocator):
            raise HTTPException(503, '原片缓存尚未配置。')
        with db() as conn:
            intake = PgIntakeStore(conn)
            asset = intake.asset(asset_id)
            jobs = PgOriginalJobs(conn)
            if asset is not None and not asset.trashed and asset.origin == 'merged':
                row = jobs.get(asset_id)
                verified = row.get('verified') if row else None
                try:
                    frozen = jobs.frozen_identity(asset_id)
                    original = media_cache.verified_content(asset_id, verified, frozen)
                except (OriginalDamaged, OriginalUnverified, OriginalEvidenceConflict) as exc:
                    return {'state': 'blocked', 'error': str(exc), 'verifiedChannel': None}
                except OSError:
                    raise HTTPException(503, '暂时无法核验原片缓存，请稍后重试。') from None
                if original is None:
                    return {'state': 'blocked', 'error': '本地合并视频的原片缓存已丢失，无法从 Telegram 重取。', 'verifiedChannel': None}
                return {'state': 'ready', 'error': None, 'verifiedChannel': 'local'}
            try:
                relay = raw_chat_id(current_relay())
            except ValueError:
                relay = None
            if not enabled() or relay is None:
                raise HTTPException(503, '原片缓存或 Telegram 中转频道尚未配置。')
            with jobs.recovery_request(asset_id) if recover else nullcontext():
                row = jobs.get(asset_id)
                verified = row.get('verified') if row else None
                try:
                    original_target(intake, registry, relay, asset_id, verified=verified)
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
            session_pid = data.get('sessionPid')
            if session_pid is not None and (type(session_pid) is not int or session_pid <= 0):
                raise HTTPException(422, 'Invalid session holder')
            with db() as conn:
                jobs = PgTelegramJobs(conn)
                if not jobs.claimable(account):
                    return None

                def retire_manual(job, reason):
                    with conn.transaction():
                        jobs.finish(job['id'], job['lease_token'], 'failed', job['results'],
                                    reason, defer_auto=True)
                        current = jobs.get(job['id'])
                        if current is None or (current.get('source_snapshot') or {}).get('auto_listen'):
                            return
                        before = json.dumps(current.get('results') or [], default=str, sort_keys=True)
                        jobs.refresh_failed_results(current, recover_missing=True)
                        if json.dumps(current.get('results') or [], default=str,
                                      sort_keys=True) != before:
                            conn.execute(
                                'UPDATE telegram_intake_jobs SET results = %s::jsonb WHERE id = %s',
                                (json.dumps(current['results']), current['id']))
                        jobs.advance_collect_cursors(current, registry=registry)

                for _ in range(1000):
                    job = (jobs.claim(account, session_pid=session_pid)
                           if session_pid is not None else jobs.claim(account))
                    if job is None:
                        return None
                    source = registry.get(job['source_id'])
                    if source is None or source.account != account or source.peer != job['source_peer']:
                        snapshot = job.get('source_snapshot') or {}
                        if snapshot.get('auto_listen'):
                            body = job_body(job)
                            body.update(source=dict(snapshot), lease=job['lease_token'],
                                        bindingError='来源授权或聊天标识已变更。')
                            return body
                        retire_manual(job, '来源授权或聊天标识已变更。')
                        continue
                    snapshot = job.get('source_snapshot') or {}
                    if snapshot.get('auto_listen') and (
                            snapshot.get('account') != source.account
                            or snapshot.get('peer') != source.peer
                            or snapshot.get('kind') != source.kind
                            or bool(snapshot.get('forum')) != bool(source.forum)
                            or str(snapshot.get('topic_id') or '') != str(source.topic_id or '')):
                        body = job_body(job)
                        body.update(source=dict(snapshot), lease=job['lease_token'],
                                    bindingError='来源授权或聊天标识已变更。')
                        return body
                    if snapshot.get('recollect') and not all(snapshot.get(k) == v for k, v in asdict(source).items()):
                        if snapshot.get('auto_listen'):
                            body = job_body(job)
                            body.update(source=dict(snapshot), lease=job['lease_token'],
                                        bindingError='来源授权或聊天标识已变更。')
                            return body
                        retire_manual(job, '来源授权或聊天标识已变更。')
                        continue
                    if snapshot.get('auto_listen'):
                        from .listen import LISTEN_ORDINARY_OFFSET, auto_listen_current, worker_chat_id
                        job_chat = worker_chat_id(snapshot, job['source_peer'])
                        if not auto_listen_current(conn, snapshot, job['source_peer']):
                            asset_account = source.account if job_chat >= LISTEN_ORDINARY_OFFSET else ''
                            receipts = conn.execute(
                                'SELECT a.source_message_id, r.id::text AS receipt, r.status, r.attempt_started, '
                                '  a.generation, a.retired '
                                'FROM intake_receipts r JOIN intake_assets a ON a.id=r.asset_id '
                                'WHERE a.source_chat_id=%s AND a.source_account=%s '
                                "  AND a.source_message_id=ANY(%s) AND r.lane IN ('forward','resend') "
                                'ORDER BY a.retired, a.generation, r.updated_at DESC',
                                (raw_chat_id(job['source_peer']), asset_account or '',
                                 list(job['message_ids']))).fetchall()
                            previous_results = {int(item.get('messageId') or 0): item
                                                for item in (job.get('results') or [])
                                                if isinstance(item, dict)}
                            invoice_options: dict[int, list] = {}
                            for row in receipts:
                                invoice_options.setdefault(int(row['source_message_id']), []).append(row)

                            def preferred_receipt(message_id: int, known: str | None):
                                rows = invoice_options.get(message_id, [])
                                if known:
                                    matched = next((row for row in rows if row['receipt'] == known), None)
                                    if matched is not None:
                                        return matched
                                active = [row for row in rows if not row['retired']]
                                pool = active or rows
                                if not pool:
                                    return None
                                generation = min(row['generation'] for row in pool)
                                pool = [row for row in pool if row['generation'] == generation]
                                for status in ('sent', 'pending', 'unknown'):
                                    match = next((row for row in pool if row['status'] == status
                                                  and (status == 'sent' or row['attempt_started'])), None)
                                    if match is not None:
                                        return match
                                return pool[0]

                            paused_ids = {int(x) for x in (job.get('paused_ids') or [])}
                            lookup_results = []
                            for message_id in job['message_ids']:
                                previous_item = previous_results.get(message_id)
                                if message_id in paused_ids and previous_item is not None:
                                    lookup_results.append(previous_item)
                                    continue
                                known = str(previous_item.get('receipt')) if previous_item and previous_item.get('receipt') else None
                                row = preferred_receipt(message_id, known)
                                if row and row['status'] == 'sent':
                                    lookup_results.append({
                                        'messageId': message_id, 'status': 'sent',
                                        'receipt': row['receipt'], 'error': None})
                                elif row and row['status'] in ('pending', 'unknown') and row['attempt_started']:
                                    lookup_results.append({
                                        'messageId': message_id, 'status': 'pending',
                                        'receipt': row['receipt'], 'error': None})
                                elif message_id in previous_results:
                                    item = previous_results[message_id]
                                    if item.get('status') in ('pending', 'unknown'):
                                        lookup_results.append({
                                            'messageId': message_id, 'status': 'skipped',
                                            'receipt': row['receipt'] if row else None,
                                            'error': '自动监听已关闭，未发送。'})
                                    else:
                                        lookup_results.append(item)
                                else:
                                    lookup_results.append({
                                        'messageId': message_id, 'status': 'skipped',
                                        'receipt': row['receipt'] if row else None,
                                        'error': '自动监听已关闭，未发送。'})
                            body = job_body({**job, 'results': lookup_results}, source=source)
                            body['paused'] = body.get('paused') or [0]
                            return body
                    return job_body(job, source=source)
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
                    results = [item.model_dump(mode='json') for item in lease.results] or None
                    with conn.transaction():
                        if lease.results:
                            job = jobs.get(lease.id)
                            if job is None or job['lease_token'] != lease.lease:
                                raise HTTPException(409, '领取令牌失效或已过期。')
                            if [item.messageId for item in lease.results] != job['message_ids']:
                                raise HTTPException(422, '回执条目须按顺序对应所有已领取的消息。')
                        if lease.deferAuto:
                            updated = jobs.finish(lease.id, lease.lease, state, results, lease.error,
                                                  lease.retryAfter, defer_auto=True,
                                                  fixed_accounts={source.id: source.account or ''
                                                                  for source in registry.fixed})
                        else:
                            updated = jobs.finish(lease.id, lease.lease, state, results, lease.error,
                                                  lease.retryAfter)
                        if updated:
                            current = jobs.get(lease.id)
                            auto_listen = bool(((current or {}).get('source_snapshot') or {}).get('auto_listen'))
                            if current is not None and not auto_listen:
                                if len(current.get('results') or []) < len(current.get('message_ids') or []):
                                    before = json.dumps(current.get('results') or [], default=str, sort_keys=True)
                                    jobs.refresh_failed_results(current, recover_missing=True)
                                    if json.dumps(current.get('results') or [], default=str,
                                                  sort_keys=True) != before:
                                        conn.execute(
                                            'UPDATE telegram_intake_jobs SET results = %s::jsonb WHERE id = %s',
                                            (json.dumps(current['results']), current['id']))
                                jobs.advance_collect_cursors(current, registry=registry)
            if not updated:
                raise HTTPException(409, '领取令牌失效或已过期。')
            return {'ok': True}
        raise HTTPException(404, 'Unknown worker action')

    return router
