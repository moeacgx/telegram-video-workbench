"""FastAPI app. Run: uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787"""
from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, ExitStack

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from pydantic import BaseModel, ConfigDict, Field

from . import store
from .admin_auth import AdminAuth, AuthGate, MemoryCredentialStore, PgCredentialStore, create_auth_router
from .asset_fields import PgFieldStore
from .assets_api import AssetsWiring, CacheDirLocator, MediaLocator, OperatorAuth, SourceIndex, Stores, create_assets_router, preview_hooks
from .attachments import AttachmentError, AttachmentStore, IntegrityError
from .config import Settings
from .db import connect
from .drafts import SLOT, Draft, attachment_url, check_slot
from .intake import PgIntakeStore, raw_chat_id
from .library_cleanup import cleanup_router, reader
from .media_preview import create_preview_router
from .playback_trace import PlaybackTrace
from .media_preview.telegram import TelegramPreviewLocator, preview_errors
from .migrate import MigrationError, latest_version, validate_schema
from .push_api import push_router
from .publish_api import publish_router
from .publish_runtime import originals_for
from .telegram_login_api import login_router
from .telegram.bot_original import BotOriginalClient
from .telegram.jobs import PgOriginalJobs
from .telegram.original_access import ChannelChoice, OriginalAccess, PgChannelChoice
from .telegram.originals import (
    CacheConflict, CacheRejected, ProtectedOriginal, configured_account, original_target, preview_target, relay_channel,
)
from .telegram.photos import PhotoRejected, PhotoUnavailable, fetch_photo_original
from .telegram.runtime import AccountBusy, SourceDenied, authorized_user, enabled
from .telegram.worker_api import intake_worker_status, worker_router
from .telegram.listen import listen_router
from .telegram.thumbnails import Thumbnails
from .telegram_sources_api import sources_router, SourceStore
from .connection_settings import RequestSettings, ServiceStore, connection_router, effective
from . import telegram_application
from .topics import SourceConfigError, SourceRegistry, TopicFetcher, TopicService, load_sources, read_telegram_topics


class SaveRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    baseVersion: int | None = Field(default=None, ge=1)
    draft: Draft


def create_app(settings: Settings | None = None, topic_fetcher: TopicFetcher | None = None, *,
               stores: Stores | None = None, media: MediaLocator | None = None,
               transports: dict[str, str] | None = None, auth: AdminAuth | None = None) -> FastAPI:
    """Assemble the public API.

    stores / media / transports are injection points. Left out, assets come from PostgreSQL
    (intake tables, 0003) and fields from 0005, and preview prefers the configured original cache.
    """
    settings = settings or Settings.from_env()
    persistent = stores is None and not settings.operator_token
    files = AttachmentStore(settings.attachment_dir, settings.max_attachment_bytes)
    expected = latest_version()
    try:
        sources = SourceRegistry(load_sources())
    except SourceConfigError as exc:
        raise RuntimeError(f'服务端来源配置无法使用：{exc}') from None
    topics = TopicService(topic_fetcher) if topic_fetcher is not None else None
    # 正式运行只认管理员口令；旧操作员令牌只在测试显式注入 Settings.operator_token 时作为兼容通道。
    legacy = OperatorAuth(settings.operator_token) if settings.operator_token else None
    if auth is None:
        if stores is not None:
            admin_store = MemoryCredentialStore()
        else:
            admin_store = PgCredentialStore(settings.database_url)
        auth = AdminAuth(store=admin_store, secret=settings.auth_secret, secure_cookie=settings.auth_cookie_secure)
    gate = AuthGate(auth, legacy)
    use_telegram_preview = media is None or isinstance(media, CacheDirLocator)
    if media is None and settings.media_cache_dir is not None:
        media = CacheDirLocator(settings.media_cache_dir)
    app = FastAPI(title='视频中转工作台 API', version='0.1.0')
    app.add_middleware(PlaybackTrace)
    app.state.settings = settings
    app.state.sources = sources
    app.include_router(create_auth_router(auth))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith('/api/auth/'):
            return JSONResponse({'detail': '请检查用户名、密码及字段长度。'}, 422, headers={'Cache-Control': 'no-store'})
        return await request_validation_exception_handler(request, exc)

    # Pure ASGI: preserve the original disconnect channel for streaming previews.
    async def protect_workbench(app, scope, receive, send):
        if scope['type'] != 'http':
            return await app(scope, receive, send)
        request = Request(scope)
        path = request.scope['path']
        # Internal worker RPCs have their own per-role checks and are blocked at the web edge.
        public = {'/healthz', '/api/health', '/api/auth/bootstrap', '/api/auth/login'}
        if path.startswith('/internal/') or (legacy is not None and path == '/api/session'):
            return await app(scope, receive, send)
        if path == '/api/session':
            return await Response(status_code=404)(scope, receive, send)
        static = settings.static_dir
        if static and path in ('/', '/auth.html') and request.method in ('GET', 'HEAD'):
            editor = path == '/' and await run_in_threadpool(auth.authenticated, request)
            page = FileResponse(static / ('index.html' if editor else 'auth.html'), headers={'Cache-Control': 'no-store'})
            return await page(scope, receive, send)
        if path not in public:
            try:
                await run_in_threadpool(auth.require_setup if path == '/api/auth/setup' else gate.require, request)
            except HTTPException as exc:
                denied = JSONResponse({'detail': exc.detail}, exc.status_code,
                                      headers={**(exc.headers or {}), 'Cache-Control': 'private, no-store'})
                return await denied(scope, receive, send)

        async def send_private(message):
            if message['type'] == 'http.response.start':
                MutableHeaders(scope=message).setdefault('Cache-Control', 'no-store')
            await send(message)
        tg_token=service_token=None
        try:
            try:
                local_accounts=path=='/api/telegram/accounts' or path.startswith('/api/telegram/accounts/')
                if persistent and not local_accounts and path.startswith(('/api/sources','/api/telegram/','/api/assets','/api/intake','/api/video-merges')):
                    login_request=path.startswith('/api/telegram/login/')
                    tg_token=telegram_application.current.set(await run_in_threadpool(telegram_application.load,db,with_relay=not login_request))
                    if not login_request:
                        sources.refresh(await run_in_threadpool(source_store.all))
                # 发布记录的列表和详情也要用当前目标核对回执，其他本地查询只读历史数据。
                history_only = path.startswith(('/api/publish/local-sites', '/api/publish/local-versions',
                                                '/api/publish/local-preparations'))
                if persistent and path.startswith(('/api/push/','/api/publish')) and not history_only:
                    directory={'/api/push/metadata':'site',
                               '/api/push/bunny/collections':'bunny'}.get(path, '' if path.startswith('/api/publish') else None)
                    state=await run_in_threadpool(services.read_targets if directory == '' else services.read)
                    service_token=active.current.set(effective(settings,state,'api',directory=directory))
            except (HTTPException,psycopg.Error):
                return await JSONResponse({'detail':'服务配置暂不可用，请检查应用设置和数据库。'},503)(scope,receive,send_private)
            # Keep reader protection through the last Range chunk, including disconnect cleanup.
            with ExitStack() as leases:
                match = re.fullmatch(r'/api/assets/(?!cleanup/)([^/]+)/(?:preview(?:/.*)?|frame|original-cache|title(?:/retry)?|photo)', path)
                if persistent and match:
                    try:
                        asset_id = uuid.UUID(match[1])
                        await run_in_threadpool(leases.enter_context, reader(db, asset_id))
                    except ValueError:
                        return await JSONResponse({'detail':'素材 ID 无效。'},422)(scope,receive,send_private)
                    except HTTPException as exc:
                        return await JSONResponse({'detail':exc.detail},exc.status_code)(scope,receive,send_private)
                await app(scope,receive,send_private)
        finally:
            if service_token is not None:active.current.reset(service_token)
            if tg_token is not None:telegram_application.current.reset(tg_token)

    app.add_middleware(lambda app: lambda scope, receive, send: protect_workbench(app, scope, receive, send))

    @contextmanager
    def db() -> Iterator[psycopg.Connection]:
        try:
            conn = connect(settings.database_url)
        except psycopg.OperationalError:
            raise HTTPException(503, '数据库不可用：本次操作未执行，没有写入服务器。') from None
        try:
            version = store.schema_version(conn)
            if version != expected:
                raise HTTPException(503, f'数据库结构版本为 {version or "未初始化"}，需要 {expected}；请先运行迁移。本次未执行。')
            yield conn
        except psycopg.errors.ForeignKeyViolation:
            raise HTTPException(422, '草稿引用的附件或截图不存在；请重新上传图片后再保存。') from None
        except MigrationError as exc:
            raise HTTPException(503, str(exc)) from None
        except psycopg.errors.UndefinedTable as exc:
            raise HTTPException(503, f'数据库缺少必要表：{exc.diag.table_name or "unknown"}，请先运行迁移。') from None
        except psycopg.errors.UndefinedColumn as exc:
            raise HTTPException(503, f'数据库缺少必要字段：{exc.diag.column_name or "unknown"}，请先运行迁移。') from None
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, '分集或截图 ID 已被另一份草稿使用，本次未保存。') from None
        except psycopg.OperationalError:
            raise HTTPException(503, '数据库连接中断：本次未保存。') from None
        finally:
            conn.close()

    def payload(slot: str, version: int, saved_at, draft: Draft) -> dict:
        return {'slot': slot, 'version': version, 'savedAt': saved_at.isoformat(), 'draft': draft.doc()}

    def valid_slot(slot: str) -> str:
        if not SLOT.match(slot):
            raise HTTPException(404, '没有这个草稿槽位')
        return slot

    def require_operator(request: Request) -> None:
        gate.require(request)

    def record_frame(asset_id, checksum, size, ms, image):
        try:
            stored = files.check(image, 'image/jpeg', None)
        except AttachmentError as exc:
            raise HTTPException(422, str(exc)) from None
        with db() as conn, conn.transaction():
            try:
                files.write(stored, image)
            except IntegrityError as exc:
                raise HTTPException(500, str(exc)) from None
            attachment = store.put_attachment(conn, stored)
            origin = store.put_frame_origin(conn, asset_id=asset_id, original_sha256=checksum,
                                            original_size=size, ms=ms, attachment=attachment)
        return str(origin.id), attachment_url(attachment['id'], attachment['media_type'])

    @app.post('/api/assets/{asset_id}/photo', dependencies=[Depends(require_operator)])
    async def import_telegram_photo(asset_id: uuid.UUID):
        """把一条已登记的 Telegram 图片原图拉取为工作台附件，供相册或图文视频引用。"""
        if not persistent:
            raise HTTPException(503, 'Telegram 图片原图读取需要 PostgreSQL 与 Telegram 配置。')
        try:
            return await fetch_photo_original(db, sources, asset_id, files)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ProtectedOriginal as exc:
            raise HTTPException(409, str(exc)) from None
        except SourceDenied as exc:
            raise HTTPException(403, str(exc)) from None
        except (PhotoRejected, CacheRejected, CacheConflict) as exc:
            raise HTTPException(422, str(exc)) from None
        except PhotoUnavailable as exc:
            raise HTTPException(503, str(exc)) from None
        except AccountBusy as exc:
            raise HTTPException(429, str(exc), headers={'Retry-After': '1'}) from None

    if topics is None:
        topics = TopicService(read=lambda source: read_telegram_topics(
            source, lambda account: authorized_user(db, account), db=db))

    source_store = SourceStore(db)
    if persistent:
        telegram_application.loader=lambda:telegram_application.load(db)
    app.include_router(sources_router(db, sources, auth.require, source_store,
                                      invalidate=lambda: topics.clear() if topics is not None else None))
    app.include_router(listen_router(db, sources, auth.require))
    services=ServiceStore(db)
    active=RequestSettings(settings)
    app.include_router(connection_router(services,auth.require,settings))
    if persistent:
        from .r2_settings import router as storage_router
        app.include_router(storage_router(db, auth.require, settings))
        from .watermark_settings import watermark_router
        app.include_router(watermark_router(db, files, auth.require))
    app.include_router(telegram_application.router(db,auth.require))
    from .telegram_bot_settings import router as bot_settings_router
    app.include_router(bot_settings_router(db,auth.require))
    from .telegram_accounts_api import accounts_router
    app.include_router(accounts_router(db,auth.require,sources,invalidate=topics.clear))
    app.include_router(push_router(active, db, require_operator))
    source_index = SourceIndex(sources)
    preparation = None
    if persistent:
        from .publish_preparation import Preparation
        preparation = Preparation(db, media, sources, source_store, active,
                                  lambda: effective(settings, services.read(), 'api', directory=''), record_frame, files=files)
        app.add_event_handler('startup', preparation.start)
        app.add_event_handler('shutdown', preparation.shutdown)
        from .video_merge import VideoMergeWorker, video_merge_router
        video_merger = VideoMergeWorker(db, media, sources, source_store)
        app.add_event_handler('startup', video_merger.start)
        app.add_event_handler('shutdown', video_merger.shutdown)
        app.include_router(video_merge_router(db, sources, require_operator, media))
    app.include_router(publish_router(active, db, require_operator, preparation=preparation, files=files,
                                     load_originals=lambda conn, draft: originals_for(conn, draft, sources=source_index)))
    app.include_router(login_router(db, on_saved=lambda: topics.clear() if topics is not None else None,
                                     authorize_owner=gate.session_owner, owner_valid=gate.session_active,
                                     sources=lambda: source_store.all() if persistent else [(s,0) for s in sources.all()],
                                     latest_application=(lambda:telegram_application.load(db,with_relay=False)) if persistent else None))
    bot = BotOriginalClient(os.getenv('WVB_TELEGRAM_BOT_SOCKET'))
    thumbnails = Thumbnails(db, sources, auth, media=media)
    if persistent:
        thumbnails.refresh_sources = source_store.all
    app.state.thumbnails = thumbnails
    app.include_router(thumbnails.router)
    app.include_router(worker_router(db, sources, operator=require_operator, media_cache=media, bot=bot,
                                      sign_selection=auth.sign_field_preview,
                                     refresh_sources=source_store.all if persistent else None,
                                     history_issuer=thumbnails.history_issuer))

    @app.get('/healthz', include_in_schema=False)
    @app.get('/api/health')
    def health():
        try:
            conn = connect(settings.database_url)
        except psycopg.OperationalError:
            return JSONResponse({'mode': 'server', 'database': 'unavailable', 'expectedSchema': expected}, 503)
        try:
            validate_schema(conn)
            version = store.schema_version(conn)
            if version == expected:
                try:
                    validate_schema(conn)
                except MigrationError as exc:
                    return JSONResponse({'mode': 'server', 'database': 'incomplete_schema', 'schema': version,
                                         'expectedSchema': expected, 'detail': str(exc)}, 503)
        except MigrationError as exc:
            return JSONResponse({'mode': 'server', 'database': 'incomplete_schema',
                                 'expectedSchema': expected, 'detail': str(exc)}, 503)
        finally:
            conn.close()
        body = {'mode': 'server', 'database': 'ok', 'schema': version, 'expectedSchema': expected}
        return JSONResponse(body, 200 if version == expected else 503)

    @app.post('/api/attachments', status_code=201)
    async def upload_attachment(request: Request):
        require_operator(request)
        length = request.headers.get('content-length')
        if length and length.isdigit() and int(length) > settings.max_attachment_bytes:
            raise HTTPException(413, '附件超过大小上限')
        data = await request.body()
        try:
            stored = files.check(data, request.headers.get('content-type'), request.headers.get('x-content-sha256'))
        except AttachmentError as exc:
            raise HTTPException(422, str(exc)) from None  # a bad upload is a client error, independent of the database
        with db() as conn:  # connect before writing: no file lands on disk when the database is down
            try:
                files.write(stored, data)
            except IntegrityError as exc:
                raise HTTPException(500, str(exc)) from None
            with conn.transaction():
                row = store.put_attachment(conn, stored)
                conn.execute('INSERT INTO editor_image_uploads(attachment_id) VALUES (%s) ON CONFLICT DO NOTHING', (row['id'],))
        return {
            'id': str(row['id']), 'sha256': row['sha256'], 'size': row['size_bytes'],
            'mediaType': row['media_type'], 'url': attachment_url(row['id'], row['media_type']),
        }

    @app.get('/api/attachments/{name}')
    def read_attachment(name: str, request: Request):
        require_operator(request)
        match = re.fullmatch(r'([0-9a-f-]{36})\.(jpg|png|webp)', name)
        if not match:
            raise HTTPException(404, '附件不存在')
        try:
            att_id = uuid.UUID(match.group(1))
        except ValueError:
            raise HTTPException(404, '附件不存在') from None
        with db() as conn:
            row = store.get_attachment(conn, att_id)
        if row is None or attachment_url(row['id'], row['media_type']) != f'/api/attachments/{name}':
            raise HTTPException(404, '附件不存在')
        try:
            path = files.verify(row['storage_key'], row['sha256'])
        except IntegrityError as exc:
            raise HTTPException(500, str(exc)) from None
        return FileResponse(path, media_type=row['media_type'], headers={
             'Cache-Control': 'private, no-store', 'ETag': f'"{row["sha256"]}"'})

    from .console_api import console_router
    app.include_router(console_router(db,auth.require))

    @app.get('/api/drafts')
    def list_drafts(request: Request):
        require_operator(request)
        with db() as conn:
            rows = store.list_drafts(conn)
        return {'drafts': [
            {'slot': r['slot'], 'version': r['version'], 'draftId': str(r['id']), 'title': r['title'], 'savedAt': r['updated_at'].isoformat()}
            for r in rows]}

    @app.get('/api/drafts/{slot}')
    def read_draft(slot: str, request: Request):
        require_operator(request)
        valid_slot(slot)
        with db() as conn:
            found = store.load_draft(conn, slot)
        if found is None:
            raise HTTPException(404, '服务器上没有这份草稿')
        return payload(slot, *found)

    @app.put('/api/drafts/{slot}', dependencies=[Depends(require_operator)])
    def save_draft(slot: str, body: SaveRequest):
        valid_slot(slot)
        try:
            check_slot(slot, body.draft)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with db() as conn:
            try:
                saved = store.save_draft(conn, slot, body.draft, body.baseVersion, require_frame_origins=True)
            except store.Conflict as conflict:
                return JSONResponse({'detail': '服务器上的草稿版本已变化，本次未保存。', 'currentVersion': conflict.current}, 409)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        return payload(slot, *saved)

    @app.delete('/api/drafts/{slot}', status_code=204)
    def delete_draft(slot: str, request: Request, draft_id: uuid.UUID = Query(alias='draftId'),
                     version: int = Query(ge=1)):
        require_operator(request)
        valid_slot(slot)
        with db() as conn:
            try:
                with conn.transaction():
                    row = conn.execute('SELECT id, version FROM drafts WHERE slot = %s FOR UPDATE NOWAIT', (slot,)).fetchone()
                    if row is None:
                        raise HTTPException(404, '没有这份草稿')
                    if row['id'] != draft_id or row['version'] != version:
                        raise HTTPException(409, '草稿已变化，请重新打开后再删除。')
                    used = conn.execute(
                        'SELECT EXISTS (SELECT 1 FROM publish_preparations WHERE work_id = %s) '
                        'OR EXISTS (SELECT 1 FROM publish_jobs WHERE work_id = %s) AS used',
                        (row['id'], row['id']),
                    ).fetchone()['used']
                    if used:
                        raise HTTPException(409, '这份草稿已有发布任务或记录，不能删除。')
                    conn.execute('DELETE FROM drafts WHERE id = %s', (row['id'],))
            except psycopg.errors.LockNotAvailable:
                raise HTTPException(409, '草稿正在保存或处理中，请稍后重试。') from None
        return Response(status_code=204)

    # ---- assets: listing, operator session, fields, and preview by asset UUID.
    store_kind = 'memory' if stores is not None else 'postgres'
    if stores is None:
        @contextmanager
        def pg_stores():
            with db() as conn:
                yield PgIntakeStore(conn), PgFieldStore(conn)
        stores = pg_stores
    remote_preview = None
    check_cached_original = None
    if use_telegram_preview:
        def current_relay():
            try:return relay_channel(int(telegram_application.get().relay))
            except ValueError:raise HTTPException(503,'Telegram 中转频道尚未配置。') from None
        def validate_original(intake, asset_id):
            job = PgOriginalJobs(intake.conn).get(asset_id) if isinstance(intake, PgIntakeStore) else None
            verified = job['verified'] if job else None
            return original_target(intake, sources, raw_chat_id(current_relay()), asset_id, verified=verified), verified

        def check_cached_original(intake, asset_id):
            asset = intake.asset(asset_id)
            if asset is not None and not asset.trashed and asset.origin == 'merged':
                return
            with preview_errors():
                validate_original(intake, asset_id)

        def load_preview_target(asset_id, relay):
            if current_relay() != relay:
                raise HTTPException(409, '中转频道已更改，请重新加载预览。')
            with stores() as (intake, _):
                job = PgOriginalJobs(intake.conn).get(asset_id) if isinstance(intake, PgIntakeStore) else None
                verified = job['verified'] if job else None
                target = preview_target(intake, sources, relay, asset_id, verified=verified)
                choice = PgChannelChoice(intake.conn).get() if isinstance(intake, PgIntakeStore) else ChannelChoice()
            return target, verified, choice

        @app.get('/api/assets/{asset_id}/message-link', dependencies=[Depends(require_operator)])
        def message_link(asset_id: uuid.UUID):
            if not enabled():
                raise HTTPException(503, 'Telegram 服务未启用。')
            with preview_errors():
                relay = current_relay()
                target, _, _ = load_preview_target(asset_id, relay)
                try:
                    peer = relay_channel(target.source.peer) if target.source else relay
                except ValueError:
                    raise HTTPException(404, '消息所在会话不支持频道链接。') from None
                return {'url': f'https://t.me/c/{raw_chat_id(peer)}/{target.message_id}',
                        'location': '来源消息' if target.source else '中转频道'}

        class DynamicPreview:
            kind='telegram'
            async def locate(self,asset):
                if not enabled():raise HTTPException(503,'Telegram 服务未启用。')
                access=OriginalAccess(db,telegram_application.get().relay_account,bot.open if bot.socket else None,open_user=authorized_user)
                relay = current_relay()
                return await TelegramPreviewLocator(relay, lambda key: load_preview_target(key, relay), access).locate(asset)
        remote_preview = DynamicPreview()
    wiring = AssetsWiring(
        stores=stores, store_kind=store_kind, sources=sources, auth=gate, legacy=legacy,
        media=media, remote_preview=remote_preview,
        check_cached_original=check_cached_original,
        record_frame=record_frame if store_kind == 'postgres' else None,
        worker_status=(lambda all_sources: intake_worker_status(db, all_sources,managed=persistent)) if store_kind == 'postgres' else None,
        transports={'source': 'not_configured', 'bot': 'not_configured',
                    'topics': 'telethon' if topics is not None else 'not_configured',
                    **(transports or {})})
    if persistent:
        wiring.reader_lease = lambda asset_id: reader(db, asset_id)
        app.include_router(cleanup_router(db, auth, media))
    app.include_router(create_assets_router(wiring))
    authorize, resolve = preview_hooks(wiring)
    app.include_router(create_preview_router(authorize=authorize, resolve_media=resolve))

    # ---- read-only forum topics. The client names a configured source; it never names a peer or a session.
    CODES = {'ok': 200, 'empty': 200, 'no_account': 503, 'no_permission': 403,
             'rate_limited': 429, 'error': 502}

    @app.get('/api/sources', dependencies=[Depends(require_operator)])
    def list_sources(response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        return {'sources': sources.public()}

    @app.get('/api/sources/{source_id}/topics')
    async def read_topics(source_id: str, request: Request, refresh: bool = False):
        require_operator(request)
        source = sources.get(source_id)
        if source is None:
            raise HTTPException(404, '没有这个已配置的来源')
        if source.kind != 'group':
            return JSONResponse({'sourceId': source.id, 'groupId': str(source.peer), 'status': 'empty',
                                 'message': '频道没有论坛话题。', 'stale': False, 'topics': []})
        if topics is None:
            # No logged-in reader is wired up: say so instead of an empty list that looks like "no topics".
            return JSONResponse({'sourceId': source.id, 'groupId': str(source.peer), 'status': 'no_account',
                                 'message': '服务端尚未接入可用的 Telegram 账号，暂时无法列出话题。',
                                 'stale': False, 'topics': []}, 503)
        result = await topics.topics(source, refresh=refresh)
        return JSONResponse(result.as_dict(source), CODES.get(result.status, 502))

    if settings.static_dir and settings.static_dir.is_dir():
        app.mount('/', StaticFiles(directory=settings.static_dir, html=True), name='static')
    return app
