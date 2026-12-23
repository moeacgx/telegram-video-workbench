"""素材接口：分页列出已登记素材、操作员会话、按素材 UUID 取流预览、字段试跑与保存。

数据只来自服务端：素材来自收片登记（app.intake），来源来自 WVB_SOURCES，媒体来自服务端注入的
定位器。没有配置的部分如实返回「未配置」，不拿样片或空列表冒充。
"""
from __future__ import annotations

import hashlib
import hmac
import mimetypes
import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import anyio
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import store
from .asset_fields import (
    FieldSet, FieldStore, RevisionConflict, check_key, evidence_to_json, state_to_json, value_from_json,
    value_to_json,
)
from .asset_titles import (
    MemoryAssetTitles, PgAssetTitles, TitleConflict, TitleState, TitleWorkflow, configured_relay, source_title,
)
from .drafts import MAX_FRAME_MS
from .field_rules import (
    Budget, Diagnostic, FieldSpec, FieldState, MaterialText, Option, PreviewResult, Rule, apply_rules, preview_rules,
)
from .field_rules.batch import (
    BatchApplyIn, BatchPreviewIn, SampleIn, SaveCatalogIn, StalePreview, preview_digest,
)
from .field_rules.catalog import (
    MAX_BATCH, CatalogConflict, CatalogField, CatalogSnapshot, MemoryCatalog, PgCatalog, SourceScopeError,
    check_date,
)
from .frames import NoFrameError, frame_jpeg
from .intake import Asset, IntakeStore, PgIntakeStore
from .intake.store import AssetQuery, ListedAsset, asset_album_key
from .media_preview import COMPATIBILITY_PATH, PreviewMedia, create_preview_router
from .media_preview.compatibility import CompatibilityPreviews
from .media_preview.original import (OriginalContent, OriginalDamaged, OriginalEvidenceConflict,
                                     OriginalUnverified, PreviewFailed, expected_original, protect_reader)
from .media_preview.retention import ORIGINAL_CACHE_BYTES, PROXY_CACHE_BYTES, cache_quota
from .telegram.jobs import PgOriginalJobs
from .telegram.inbox import PgInbox
from .topics import Source, SourceRegistry, asset_chat_key, source_chat_key

COOKIE = 'wvb_operator'
AUTH_HEADER = 'X-WVB-Auth'
MIN_TOKEN = 16
Stores = Callable[[], AbstractContextManager[tuple[IntakeStore, FieldStore]]]


class AuthLike(Protocol):
    configured: bool

    def require(self, request: Request) -> None: ...

    def authenticated(self, request: Request) -> bool: ...

    def sign_field_preview(self, digest: bytes) -> str: ...


# ---- 操作员会话 ------------------------------------------------------------------------

class OperatorAuth:
    """单一操作员令牌（WVB_OPERATOR_TOKEN）。浏览器用它换一个 HttpOnly 会话 Cookie，Cookie 里只有
    令牌的 HMAC，不含令牌本身。未配置令牌时素材与预览接口一律关闭，而不是默认放行。"""

    def __init__(self, token: str | None):
        token = (token or '').strip() or None
        if token is not None and len(token) < MIN_TOKEN:
            raise RuntimeError(f'WVB_OPERATOR_TOKEN 太短：至少 {MIN_TOKEN} 个字符')
        self._token = token
        secure = os.getenv('WVB_OPERATOR_COOKIE_SECURE', '0')
        if secure not in ('0', '1'):
            raise RuntimeError('WVB_OPERATOR_COOKIE_SECURE 只接受 0（本机 HTTP）或 1（HTTPS）。')
        self._secure_cookie = secure == '1'

    @property
    def configured(self) -> bool:
        return self._token is not None

    def _session(self) -> str:
        return hmac.new(self._token.encode(), b'wvb-operator-session-v1', hashlib.sha256).hexdigest()

    def accepts_token(self, token: str) -> bool:
        return self.configured and hmac.compare_digest(token.encode(), self._token.encode())

    def authenticated(self, request: Request) -> bool:
        if not self.configured:
            return False
        bearer = request.headers.get('authorization', '')
        if bearer.lower().startswith('bearer ') and self.accepts_token(bearer[7:].strip()):
            return True
        cookie = request.cookies.get(COOKIE)
        return bool(cookie) and hmac.compare_digest(cookie.encode(), self._session().encode())

    def require(self, request: Request) -> None:
        if not self.configured:
            raise HTTPException(401, '服务端没有设置 WVB_OPERATOR_TOKEN，素材与预览接口未开放。',
                                headers={AUTH_HEADER: 'not_configured'})
        if not self.authenticated(request):
            raise HTTPException(401, '需要先用操作员令牌登录。', headers={AUTH_HEADER: 'required'})

    def sign_field_preview(self, digest: bytes) -> str:
        return hmac.new(self._token.encode(), b'wvb-field-preview-v1\x00' + digest, hashlib.sha256).hexdigest()

    def set_cookie(self, response: Response, _request: Request) -> None:
        response.set_cookie(COOKIE, self._session(), httponly=True, samesite='strict', path='/api',
                            secure=self._secure_cookie)


# ---- 媒体定位 ------------------------------------------------------------------------

class MediaLocator(Protocol):
    kind: str

    async def locate(self, asset: Asset) -> PreviewMedia | None:
        """定位素材的播放来源，没有可用副本时返回 None。"""


class _FileReader:
    def __init__(self, handle, original=None):
        self._handle = handle
        self._original = original

    async def read(self, limit: int) -> bytes:
        def read():
            data = self._handle.read(limit)
            if self._original is not None:
                try:
                    self._original.check_reader(self._handle)
                except PreviewFailed as exc:
                    raise OSError(str(exc)) from exc
            return data

        return await anyio.to_thread.run_sync(read)


def _local_preview(path: Path, size: int, media_type: str, *, try_read=None, original=None) -> PreviewMedia:
    @asynccontextmanager
    async def open_reader(start: int, length: int):
        lease = try_read(path) if try_read else nullcontext()
        if lease is None:
            raise HTTPException(503, '兼容预览缓存正在整理，请重新加载。')
        with lease:
            try:
                handle = path.open('rb')
            except FileNotFoundError:
                raise HTTPException(404, '预览文件已回收或原片缓存已变更，请重新加载。') from None
            with handle:
                if original is not None:
                    try:
                        protect_reader(handle)
                        original.check_reader(handle)
                    except PreviewFailed as exc:
                        raise original_preview_error(exc) from None
                if try_read:
                    os.utime(path, None)
                handle.seek(start)
                yield _FileReader(handle, original)

    return PreviewMedia(size=size, media_type=media_type, open_reader=open_reader)


VIDEO_TYPES = {'.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/quicktime', '.webm': 'video/webm',
               '.mkv': 'video/x-matroska'}


class CacheDirLocator:
    """服务端媒体缓存目录（WVB_MEDIA_CACHE_DIR）：文件名为 <素材 UUID>.<扩展名>。

    Telegram 采集进程核验后写入。预览、截帧和发布都通过这里查找同一个文件。
    """

    kind = 'cache_dir'

    def __init__(self, root: Path, *, max_cache_bytes: int = ORIGINAL_CACHE_BYTES):
        self.root = Path(root)
        self.max_cache_bytes = max_cache_bytes

    def path(self, asset_id: uuid.UUID) -> Path | None:
        candidates = self.existing(asset_id)
        if len(candidates) == 1:
            path, = candidates
            if not path.is_symlink() and path.is_file() and path.stat().st_size > 0:
                return path
        return None

    def existing(self, asset_id: uuid.UUID) -> tuple[Path, ...]:
        return tuple(path for path in self.candidates(asset_id) if path.exists() or path.is_symlink())

    def candidates(self, asset_id: uuid.UUID) -> tuple[Path, ...]:
        if not isinstance(asset_id, uuid.UUID):
            raise ValueError('原片缓存需要有效的素材 UUID。')
        return tuple(self.root / f'{asset_id}{ext}' for ext in VIDEO_TYPES)

    def candidate(self, asset_id):
        paths = self.existing(asset_id)
        if len(paths) > 1:
            raise OriginalEvidenceConflict('原片缓存目录存在多个候选，请核对后再恢复。')
        return paths[0] if paths else None

    def verified_content(self, asset_id, verified, frozen=None, *, require_evidence=True):
        expected = expected_original(verified, frozen)
        if verified and (extension := verified.get('extension')) is not None:
            if not isinstance(extension, str) or extension not in VIDEO_TYPES:
                raise OriginalEvidenceConflict('原片核验记录中的扩展名无效。')
            expected['extension'] = extension
        path = self.candidate(asset_id)
        if path is None:
            return None
        original = OriginalContent.from_path(path, expected if 'checksum' in expected else None)
        if original.size <= 0 or expected.get('size', original.size) != original.size:
            raise OriginalDamaged('原片缓存为空或字节数与核验记录不符，请恢复原片。')
        if original.checksum is None and require_evidence:
            raise OriginalUnverified('现有原片没有可核对的摘要，请从已确认的中转消息重新获取。')
        if original.checksum is not None:
            original.verify_checksum(reuse=True)
        return original

    async def locate(self, asset: Asset) -> PreviewMedia | None:
        path = await anyio.to_thread.run_sync(self.path, asset.id)
        if path is None:
            return None
        size = path.stat().st_size
        media_type = VIDEO_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or 'video/mp4'
        return _local_preview(path, size, media_type)


# ---- 来源映射 ------------------------------------------------------------------------

class SourceIndex:
    """把素材上的 Telegram 原始群 ID 对回服务端配置的来源。"""

    def __init__(self, registry: SourceRegistry):
        self.registry = registry

    def of(self, asset: Asset) -> Source | None:
        if asset.source_conflict or not asset.ref:return None
        key = asset_chat_key(asset.ref.chat_id, asset.ref.account)
        candidates=[s for s in self.registry.all() if source_chat_key(s.kind,s.forum,s.peer)==key and
                    (s.topic_id in (None,'all') or s.topic_id==str(asset.ref.topic_id))]
        return next((s for s in candidates if s.topic_id==str(asset.ref.topic_id)),candidates[0] if candidates else None)

    def chats(self, kind: str) -> tuple[int, ...]:
        return tuple(source_chat_key(s.kind,s.forum,s.peer) for s in self.registry.all() if s.kind == kind)

    def unreadable(self, asset: Asset) -> str | None:
        """来源采集依赖来源授权。私聊和中转投片通过各自的入口授权。"""
        if asset.source_conflict:
            return '这条素材的历史来源聊天类型存在冲突，请先在素材库核实并移除后再处理。'
        if asset.origin == 'source' and self.of(asset) is None:
            return '这条素材的来源已不在服务端授权配置中，不能读取原片。'
        return None


def title_of(asset: Asset) -> str:
    return source_title(asset)


def asset_json(item: ListedAsset, sources: SourceIndex, title: TitleState | None = None) -> dict:
    a, source = item.asset, sources.of(item.asset)
    delivery = item.delivery
    return {
        'id': str(a.id),
        'origin': a.origin,
        'title': title.title if title else title_of(a),
        'titleSync': title.public() if title else None,
        'sourceId': source.id if source else None,
        'sourceName': source.name if source else None,
        'sourceKind': source.kind if source else None,
        'groupId': str(a.ref.chat_id) if a.ref else None,
        'topicId': str(a.ref.topic_id) if a.ref and a.ref.topic_id else None,
        'topicName': (source.topic_name if source and source.topic_id not in (None, 'all')
                      and a.ref and str(source.topic_id) == str(a.ref.topic_id) else None),
        'messageId': a.ref.message_id if a.ref else None,
        'album': {'groupId': str(a.album.group_id), 'index': a.album.index, 'size': a.album.size,
                  'key': asset_album_key(a.ref, a.album)} if a.album else None,
        'media': {'kind': a.media.kind, 'fileName': a.media.file_name, 'sizeBytes': a.media.size_bytes,
                  'durationMs': a.media.duration_ms, 'caption': a.media.caption},
        'receivedAt': item.received_at.isoformat() if item.received_at else None,
        'delivery': None if delivery is None else {
            'status': delivery.status, 'lane': delivery.lane,
            'relay': {'chatId': str(delivery.relay[0]), 'messageId': delivery.relay[1]} if delivery.relay else None},
    }


# ---- 字段请求 ------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class RuleIn(_Strict):
    id: str = Field(min_length=1, max_length=64)
    fieldKey: str = Field(min_length=1, max_length=64)
    kind: Literal['keyword', 'regex']
    pattern: str = Field(min_length=1, max_length=512)
    input: Literal['source_text', 'source_title', 'current_title'] = 'source_text'
    sourceId: str | None = Field(default=None, max_length=64)
    priority: int = 0
    value: str | None = Field(default=None, max_length=300)

    def rule(self) -> Rule:
        return Rule(self.id, self.fieldKey, self.kind, self.pattern, self.input, self.sourceId, self.priority,
                    self.value)


class OptionIn(_Strict):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=100)
    aliases: list[str] = Field(default_factory=list, max_length=20)


class FieldSpecIn(_Strict):
    kind: Literal['text', 'enum', 'date']
    multiple: bool = False
    options: list[OptionIn] = Field(default_factory=list, max_length=200)

    def spec(self) -> FieldSpec:
        return FieldSpec(self.kind, tuple(Option(o.id, o.label, tuple(o.aliases)) for o in self.options),
                         self.multiple)


class RunIn(_Strict):
    rules: list[RuleIn] = Field(max_length=64)
    fields: dict[str, FieldSpecIn] = Field(default_factory=dict, max_length=64)

    def specs(self) -> dict[str, FieldSpec]:
        return {check_key(k): v.spec() for k, v in self.fields.items()}


class ApplyIn(RunIn):
    baseRevision: int = Field(ge=0)


class LoginIn(_Strict):
    token: str = Field(min_length=1, max_length=512)


class ManualIn(_Strict):
    baseRevision: int = Field(ge=0, strict=True)
    value: str | list[str] | None = None
    locked: bool = Field(default=True, strict=True)


class TitleRevisionIn(_Strict):
    baseRevision: int = Field(ge=0, strict=True)


class TitleIn(TitleRevisionIn):
    title: str = Field(min_length=1, max_length=1024)


def fields_json(found: FieldSet) -> dict:
    return {'revision': found.revision, 'fields': {k: state_to_json(v) for k, v in sorted(found.fields.items())}}


def material_of(asset: Asset, sources: SourceIndex, title: TitleState | None = None, *,
                source_title_from_filename: bool = False) -> MaterialText:
    source = sources.of(asset)
    caption = (asset.media.caption or '').strip()
    original_title = caption.splitlines()[0].strip() if caption else asset.media.file_name
    return MaterialText(source_text=asset.media.caption,
                        source_title=asset.media.file_name if source_title_from_filename else original_title,
                        current_title=title.title if title else title_of(asset), source_id=source.id if source else None)


def _conflict(exc: RevisionConflict) -> JSONResponse:
    return JSONResponse({'detail': f'字段已被修改（当前第 {exc.current} 版），本次未保存；请刷新后重试。',
                         'currentRevision': exc.current}, 409)


def _diag(d: Diagnostic) -> dict:
    return {'code': d.code, 'message': d.message, 'ruleId': d.rule_id, 'fieldKey': d.field_key, 'locked': d.locked,
            'input': d.input, 'evidence': evidence_to_json((d.evidence,))[0] if d.evidence else None}


def _rule_preview(result: PreviewResult) -> dict:
    return {
        'candidates': {key: {'value': value_to_json(candidate.value), 'locked': candidate.locked,
                             'evidence': evidence_to_json(candidate.evidence)}
                       for key, candidate in result.candidates.items()},
        'hits': [{'fieldKey': hit.field_key, 'value': hit.value, 'evidence': evidence_to_json((hit.evidence,))[0]}
                 for hit in result.hits],
        'diagnostics': [_diag(item) for item in result.diagnostics],
        'incompleteFields': list(result.incomplete_fields),
    }


def _check_manual(value: str | tuple[str, ...] | None, field: CatalogField | None) -> None:
    if value is None:
        return
    parts = (value,) if isinstance(value, str) else value
    if len(parts) > 200 or any(not s.strip() or len(s) > 8192 or '\x00' in s or any(
        0xD800 <= ord(char) <= 0xDFFF for char in s
    ) for s in parts):
        raise ValueError('字段值含空白项、无效字符或超出长度限制。')
    if field is None:
        return
    if field.multiple != isinstance(value, tuple) or len(set(parts)) != len(parts):
        raise ValueError('字段值须符合单值或多值设置，且选值不可重复。')
    if field.kind == 'enum' and field.options and not set(parts) <= {option.id for option in field.options}:
        raise ValueError('请使用该字段已配置的选项 ID。')
    if field.kind == 'date':
        check_date(parts[0])


# ---- 路由 ------------------------------------------------------------------------------

@dataclass
class AssetsWiring:
    stores: Stores
    store_kind: str
    sources: SourceRegistry
    auth: AuthLike
    media: MediaLocator | None
    transports: dict[str, str]
    legacy: OperatorAuth | None = None
    budget: Budget = Budget()
    remote_preview: MediaLocator | None = None
    compatibility: CompatibilityPreviews | None = None
    check_cached_original: Callable[[IntakeStore, uuid.UUID], None] | None = None
    record_frame: Callable[[uuid.UUID, str, int, int, bytes], tuple[str, str]] | None = None
    worker_status: Callable | None = None
    reader_lease: Callable | None = None


def original_preview_error(exc):
    state = ('original-corrupt' if isinstance(exc, OriginalDamaged) else
             'original-unverified' if isinstance(exc, OriginalUnverified) else 'original-blocked')
    return HTTPException(409, str(exc), headers={'X-WVB-Preview-State': state})


def cached_content(w, intake, asset_id, *, allow_remote=False):
    managed = isinstance(intake, PgIntakeStore)
    jobs = PgOriginalJobs(intake.conn) if managed else None
    row = jobs.get(asset_id) if jobs else None
    verified = row['verified'] if row else None
    frozen = jobs.frozen_identity(asset_id) if jobs else None
    # An empty cache has no original to authorize. Remote preview validates its own locator.
    if allow_remote and verified is None and frozen is None and not w.media.existing(asset_id):
        return None, False
    if w.check_cached_original is not None:
        w.check_cached_original(intake, asset_id)
    original = w.media.verified_content(asset_id, verified, frozen, require_evidence=managed)
    # A deliberate eviction retains verification for Telegram reads and exact recovery.
    evicted = row is not None and row['state'] == 'missing'
    return original, not evicted and (verified is not None or frozen is not None)


def preview_hooks(w: AssetsWiring):
    """create_preview_router 的两个回调：先鉴权和来源授权，再按 UUID 定位服务端媒体。"""
    sources = SourceIndex(w.sources)

    def lookup(asset_id: uuid.UUID) -> Asset | None:
        with w.stores() as (intake, _):
            asset = intake.asset(asset_id)
            return None if asset and asset.trashed else asset

    async def authorize(request: Request, asset_id: uuid.UUID) -> bool:
        w.auth.require(request)  # 401 先于任何数据库或媒体访问
        asset = await anyio.to_thread.run_sync(lookup, asset_id)
        if asset is None:
            return True  # 让 resolve 给出 404，不在这里泄露存在与否以外的信息
        reason = sources.unreadable(asset)
        if reason:
            raise HTTPException(403, reason)
        return True

    async def resolve(asset_id: uuid.UUID) -> PreviewMedia | None:
        asset = await anyio.to_thread.run_sync(lookup, asset_id)
        if asset is None:
            return None
        reason = sources.unreadable(asset)
        if reason:
            raise HTTPException(403, reason)
        if isinstance(w.media, CacheDirLocator):
            def verify_local():
                with w.stores() as (intake, _):
                    try:
                        return cached_content(w, intake, asset_id, allow_remote=w.remote_preview is not None)
                    except PreviewFailed as exc:
                        raise original_preview_error(exc) from None
                    except OSError:
                        raise HTTPException(503, '暂时无法访问原片缓存，请稍后重试。') from None

            # 无数据库的测试和预览保持可注入的媒体定位器。
            if w.store_kind == 'memory' and not w.media.existing(asset_id):
                original, pinned = None, False
            else:
                original, pinned = await anyio.to_thread.run_sync(verify_local)
            if original is not None:
                return _local_preview(original.path, original.size, VIDEO_TYPES[original.path.suffix], original=original)
            if pinned:
                raise HTTPException(503, '已核验原片未落盘，请先恢复原片。',
                                    headers={'X-WVB-Preview-State': 'original-missing'})
        elif w.media is not None and (media := await w.media.locate(asset)) is not None:
            if w.check_cached_original is not None:
                def verify_receipt():
                    with w.stores() as (intake, _):
                        w.check_cached_original(intake, asset_id)

                await anyio.to_thread.run_sync(verify_receipt)
            return media
        if w.remote_preview is not None:
            return await w.remote_preview.locate(asset)
        if w.media is None:
            raise HTTPException(503, '服务端没有接入媒体取流（未设置 WVB_MEDIA_CACHE_DIR，Telegram 分块读取也未接入）。')
        raise HTTPException(503, '这条素材的原片还没有缓存到服务器，暂时不能预览。',
                            headers={'X-WVB-Preview-State': 'original-missing'})

    return authorize, resolve


def _compatibility_router(w: AssetsWiring, sources: SourceIndex) -> APIRouter:
    router = APIRouter()
    authorize, _ = preview_hooks(w)
    cache = w.media if isinstance(w.media, CacheDirLocator) else None
    previews = w.compatibility
    if cache is not None:
        original_root = cache.root.resolve()
        if previews is None:
            directory = os.getenv('WVB_COMPAT_PREVIEW_DIR')
            quota = cache_quota('WVB_COMPAT_CACHE_MAX_BYTES', PROXY_CACHE_BYTES)
            if directory:
                previews = CompatibilityPreviews(Path(directory), max_cache_bytes=quota)
            elif original_root.name:
                previews = CompatibilityPreviews(original_root.with_name(f'{original_root.name}-compat-previews'),
                                                 max_cache_bytes=quota)
        if previews is not None:
            proxy_root = previews.root.resolve()
            if proxy_root.is_relative_to(original_root) or original_root.is_relative_to(proxy_root):
                raise RuntimeError('原片与兼容预览必须使用独立目录。')

    def find_original(asset_id: uuid.UUID, existing_store=None) -> OriginalContent | None:
        stores = w.stores() if existing_store is None else nullcontext((existing_store, None))
        with stores as (intake, _):
            asset = intake.asset(asset_id)
            if asset is None or asset.trashed:
                raise HTTPException(404, '没有这条素材')
            if reason := sources.unreadable(asset):
                raise HTTPException(403, reason)
            if asset.media.kind != 'video':
                raise HTTPException(422, '只有已登记的视频可以准备兼容预览。')
            if cache is None:
                return None
            return cached_content(w, intake, asset_id)[0]

    @contextmanager
    def reclaimable(path: Path):
        try:
            asset_id = uuid.UUID(path.name[:36])
        except ValueError:
            yield False
            return
        with w.stores() as (intake, _):
            if not isinstance(intake, PgIntakeStore):
                yield False
                return
            with intake.conn.transaction():
                if (not store.lock_media_retention(intake.conn, str(asset_id), wait=False)
                        or store.has_unfinished_media_use(intake.conn, asset_id)):
                    yield False
                    return
                try:
                    original = find_original(asset_id, intake)
                    available = (original is not None and original.checksum is not None
                                 and path.name.startswith(f'{original.key(asset_id)}-'))
                    if available:
                        original.verify_checksum()
                except (HTTPException, OSError, PreviewFailed):
                    available = False
                yield available

    @router.get(COMPATIBILITY_PATH)
    @router.post(COMPATIBILITY_PATH, status_code=202)
    def compatibility_status(asset_id: uuid.UUID, request: Request, in_use: bool = False):
        headers = {'Cache-Control': 'private, no-store'}
        original = None
        try:
            w.auth.require(request)
            original = find_original(asset_id)
            if previews is None or cache is None:
                body = {'state': 'unavailable', 'originalCached': original is not None,
                        'error': '服务器没有接入兼容预览缓存。'}
            elif original is None:
                body = {'state': 'original-missing', 'originalCached': False}
            else:
                body = previews.status(original, original.key(asset_id), prepare=request.method == 'POST',
                                       in_use=in_use, reclaimable=reclaimable,
                                       **({'reader_lease': lambda: w.reader_lease(asset_id)} if w.reader_lease else {}))
        except HTTPException as exc:
            raise HTTPException(exc.status_code, exc.detail, headers={**(exc.headers or {}), **headers}) from exc
        except (OriginalDamaged, OriginalUnverified, OriginalEvidenceConflict) as exc:
            error = original_preview_error(exc)
            body = {'state': error.headers['X-WVB-Preview-State'], 'originalCached': False, 'error': str(exc)}
        except PreviewFailed as exc:
            body = {'state': 'unavailable', 'originalCached': False, 'error': str(exc)}
        except OSError:
            body = {'state': 'unavailable', 'originalCached': original is not None,
                    'error': '暂时无法访问媒体缓存，请检查服务器后重试。'}
        return JSONResponse(body, 202 if request.method == 'POST' and body['state'] == 'preparing' else 200,
                            headers=headers)

    def resolve_sync(asset_id: uuid.UUID) -> PreviewMedia | None:
        try:
            original = find_original(asset_id)
            if previews is not None and original is not None and (ready := previews.prepared(original.key(asset_id))):
                return _local_preview(ready.path, ready.size, 'video/mp4', try_read=previews.try_read)
        except (FileNotFoundError, PreviewFailed):
            return None
        except OSError:
            raise HTTPException(503, '暂时无法访问兼容预览缓存。') from None
        return None

    async def resolve(asset_id: uuid.UUID) -> PreviewMedia | None:
        return await anyio.to_thread.run_sync(resolve_sync, asset_id)

    router.include_router(create_preview_router(authorize=authorize, resolve_media=resolve,
                                               path=f'{COMPATIBILITY_PATH}/video'))
    return router


def create_assets_router(w: AssetsWiring) -> APIRouter:
    router = APIRouter()
    sources = SourceIndex(w.sources)
    offline_titles = MemoryAssetTitles()
    router.include_router(_compatibility_router(w, sources))

    def titles(intake):
        return PgAssetTitles(intake.conn) if isinstance(intake, PgIntakeStore) else offline_titles

    # -- 状态与会话（状态需要登录；会话路由只在测试注入旧令牌时存在） --
    @router.get('/api/intake/status')
    def status(request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'no-store'
        all_sources = w.sources.all()
        workers, last_seen = w.worker_status(all_sources) if w.worker_status is not None else ({}, {})
        result = {
            'store': w.store_kind,
            'sources': {'configured': len(all_sources),
                        'channels': sum(s.kind == 'channel' for s in all_sources),
                        'groups': sum(s.kind == 'group' for s in all_sources),
                        'withAccount': sum(bool(s.account) for s in all_sources),
                        'allowCopy': sum(s.allow_copy_media for s in all_sources)},
            'transports': {**w.transports, **workers},
            'preview': (w.media or w.remote_preview).kind if (w.media or w.remote_preview) else 'not_configured',
            'auth': 'configured' if w.auth.configured else 'not_configured',
        }
        if workers:
            result['workerLastSeenAt'] = last_seen
        return result

    if w.legacy is not None:
        @router.get('/api/session')
        def session(request: Request):
            return {'configured': w.legacy.configured, 'authenticated': w.legacy.authenticated(request)}

        @router.post('/api/session', status_code=204)
        def login(body: LoginIn, request: Request):
            if not w.legacy.configured:
                raise HTTPException(401, '服务端没有设置旧操作员令牌，无法登录。', headers={AUTH_HEADER: 'not_configured'})
            if not w.legacy.accepts_token(body.token):
                raise HTTPException(401, '操作员令牌不正确。', headers={AUTH_HEADER: 'required'})
            response = Response(status_code=204)
            w.legacy.set_cookie(response, request)
            return response

        @router.delete('/api/session', status_code=204)
        def logout():
            response = Response(status_code=204)
            response.delete_cookie(COOKIE, path='/api')
            return response

    # -- 素材 --
    def find(intake: IntakeStore, asset_id: uuid.UUID) -> Asset:
        asset = intake.asset(asset_id)
        if asset is None or asset.trashed:
            raise HTTPException(404, '没有这条素材')
        return asset

    @router.get('/api/assets')
    def list_assets(request: Request,
                    trash: bool = False,
                    received: Literal['today'] | None = None,
                    batch: uuid.UUID | None = None, q: str = Query('',max_length=128),
                    dimension: Literal['all', 'channel', 'group'] = 'all',
                    source: str | None = Query(default=None, max_length=64),
                     topic: str | None = Query(default=None, pattern=r'^[1-9][0-9]{0,18}$'),
                     cursor: str | None = Query(default=None, max_length=200),
                     limit: int = Query(default=60, ge=1, le=200),
                     keepAlbums: bool = False):
        w.auth.require(request)
        if trash:
            raise HTTPException(410, '已移除的素材不再提供列表。')
        chats: tuple[int, ...] | None = None
        if source:
            found = w.sources.get(source)
            if found is None:
                raise HTTPException(404, '没有这个已配置的来源')
            if dimension != 'all' and found.kind != dimension:
                raise HTTPException(422, f'来源 {source} 不是{"频道" if dimension == "channel" else "群组"}')
            if topic and found.kind != 'group':
                raise HTTPException(422, '频道没有论坛话题')
            chats = (source_chat_key(found.kind, found.forum, found.peer),)
        elif topic:
            raise HTTPException(422, '按话题筛选必须先选定所属的群')
        elif dimension != 'all':
            chats = sources.chats(dimension)
        try:
            with w.stores() as (intake, _):
                receipts = None
                if batch:
                    if not source or not hasattr(intake, 'conn'):
                        raise HTTPException(422, '批次筛选需要有效的服务器来源。')
                    from .telegram.jobs import PgTelegramJobs
                    job = PgTelegramJobs(intake.conn).get(batch)
                    if not job or (job['source_id'],job['source_peer'],job['account']) != (source,found.peer,found.account):
                        raise HTTPException(404, '未找到与当前来源匹配的批次。')
                    receipts = tuple(uuid.UUID(str(r['receipt'])) for r in job['results'] if r.get('receipt') and r['status']=='sent')
                start=end=None
                if received:
                    import os
                    from zoneinfo import ZoneInfo
                    from datetime import datetime,time,timedelta
                    zone=ZoneInfo(os.getenv('WVB_BUSINESS_TIMEZONE','Asia/Shanghai'))
                    day=datetime.now(zone).date();start=datetime.combine(day,time.min,zone);end=datetime.combine(day+timedelta(days=1),time.min,zone)
                query = AssetQuery(chats=chats, topic_id=int(topic) if topic else None, limit=limit, cursor=cursor,
                                   search=q.strip(), receipts=receipts,received_from=start,received_until=end,
                                   keep_albums=keepAlbums)
                managed = isinstance(intake, PgIntakeStore)
                with intake.conn.transaction() if managed else nullcontext():
                    if managed:
                        intake.conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                    page = intake.list_assets(query)
                    ids = [item.asset.id for item in page.items]
                    local_titles = titles(intake).many(ids)
                    cache_states = {r['asset_id']: r['state'] for r in intake.conn.execute(
                        'SELECT asset_id,state FROM telegram_original_jobs WHERE asset_id=ANY(%s)', (ids,))} if managed and ids else {}
                    for asset_id, state in cache_states.items():
                        if state == 'ready':
                            try:
                                if not isinstance(w.media, CacheDirLocator) or not w.media.path(asset_id):
                                    cache_states[asset_id] = 'missing'
                            except OSError:
                                cache_states[asset_id] = 'unavailable'
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {'items': [{**asset_json(i, sources, local_titles.get(i.asset.id)),
                           'cacheState': cache_states.get(i.asset.id, 'missing')} for i in page.items], 'next': page.next,
                'counts': {'active': page.active_count}}

    @router.get('/api/assets/{asset_id}')
    def read_asset(asset_id: uuid.UUID, request: Request):
        w.auth.require(request)
        with w.stores() as (intake, _):
            asset = find(intake, asset_id)
            receipts = intake.receipts(asset_id)
            title = titles(intake).get(asset_id)
        sent = [r for r in receipts if r.status == 'sent']
        item = ListedAsset(asset, sent[0] if sent else (receipts[-1] if receipts else None), None)
        body = asset_json(item, sources, title)
        body['receipts'] = [{'key': r.key, 'lane': r.lane, 'status': r.status, 'error': r.error,
                             'relay': {'chatId': str(r.relay[0]), 'messageId': r.relay[1]} if r.relay else None}
                            for r in receipts]
        return body

    def title_asset(intake, asset_id):
        asset = find(intake, asset_id)
        if reason := sources.unreadable(asset):
            raise HTTPException(403, reason)
        return asset

    def title_body(asset, saved):
        value = saved or TitleState(title_of(asset), 0, 0, 'idle', False)
        return {**value.public(), 'sourceText': asset.media.caption, 'sourceName': asset.media.file_name}

    @router.get('/api/assets/{asset_id}/title')
    def read_title(asset_id: uuid.UUID, request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'private, no-store'
        with w.stores() as (intake, _):
            return title_body(title_asset(intake, asset_id), titles(intake).get(asset_id))

    @router.put('/api/assets/{asset_id}/title')
    def save_title(asset_id: uuid.UUID, body: TitleIn, request: Request):
        w.auth.require(request)
        with w.stores() as (intake, _):
            asset = title_asset(intake, asset_id)
            try:
                return title_body(asset, TitleWorkflow(titles(intake), intake).save(asset_id, body.baseRevision, body.title))
            except TitleConflict as exc:
                return JSONResponse({'detail': str(exc), 'current': title_body(asset, exc.current)}, 409)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @router.post('/api/assets/{asset_id}/title/retry')
    def retry_title(asset_id: uuid.UUID, body: TitleRevisionIn, request: Request):
        w.auth.require(request)
        with w.stores() as (intake, _):
            asset = title_asset(intake, asset_id)
            try:
                saved = TitleWorkflow(titles(intake), intake).retry(asset_id, body.baseRevision)
                if (isinstance(intake, PgIntakeStore) and saved and saved.attempt and saved.attempt.kind == 'copy'
                        and saved.state == 'needs_reconcile' and saved.attempt.relay == configured_relay()):
                    from telethon import types, utils

                    PgInbox(intake.conn).request_relay_check(utils.get_peer_id(types.PeerChannel(saved.attempt.relay)))
                return title_body(asset, saved)
            except TitleConflict as exc:
                return JSONResponse({'detail': str(exc), 'current': title_body(asset, exc.current)}, 409)

    @router.get('/internal/asset-titles/{asset_id}/policy')
    def bot_title_policy(asset_id: uuid.UUID, request: Request):
        from .telegram.runtime import enabled
        from .telegram.worker_api import worker_token

        token = worker_token('bot')
        operator = os.getenv('WVB_TELEGRAM_OPERATOR_TOKEN', '').strip()
        if (not enabled() or token is None or token == operator or token == worker_token('agent')
                or (w.legacy is not None and w.legacy.accepts_token(token))):
            raise HTTPException(503, 'Bot 内部鉴权未正确配置。')
        if not hmac.compare_digest(request.headers.get('Authorization', '').encode(), f'Bearer {token}'.encode()):
            raise HTTPException(401, '需要有效的 Bot 内部令牌。')
        relay = configured_relay()
        with w.stores() as (intake, _):
            asset = title_asset(intake, asset_id)
            source = sources.of(asset)
            relay_is_source = relay in sources.chats('channel') or relay in sources.chats('group')
            allowed = relay is not None and not relay_is_source
            # 已知来源需显式允许复制。未知来源还要由 Bot 检查是否为可安全复制的原生中转帖。
            return {'relayChatId': str(relay) if relay else None, 'allowed': allowed,
                    'copyAllowed': allowed and (asset.ref is None or bool(source and source.allow_copy_media))}

    @router.post('/api/assets/{asset_id}/frame', response_class=Response)
    def extract_asset_frame(asset_id: uuid.UUID, request: Request, ms: int = Query(ge=0, le=MAX_FRAME_MS),
                            preview: bool = False):
        w.auth.require(request)
        with w.stores() as (intake, _):
            asset = find(intake, asset_id)
            if reason := sources.unreadable(asset):
                raise HTTPException(403, reason)
            if asset.media.kind != 'video':
                raise HTTPException(422, '只有已登记的视频可以截图。')
            if not isinstance(w.media, CacheDirLocator):
                raise HTTPException(503, '截图需要服务器上的原片缓存。')
            try:
                original, _ = cached_content(w, intake, asset_id)
            except PreviewFailed as exc:
                raise original_preview_error(exc) from None
            except OSError:
                raise HTTPException(503, '暂时无法访问原片缓存，请稍后重试。') from None
        if original is None:
            raise HTTPException(503, '这条素材的原片还没有缓存，暂时不能截图。')
        try:
            checksum = original.verify_checksum(reuse=True) if w.record_frame is not None else None
            image = frame_jpeg(original.path, ms)
            if original.checksum is not None:
                original.verify_checksum(reuse=True)
            elif not original.still_current():
                raise PreviewFailed('截帧期间原片发生变化，请重试。')
        except PreviewFailed as exc:
            raise HTTPException(409, str(exc)) from None
        except NoFrameError:
            raise HTTPException(422, '原片在此时间点没有可截取的画面。') from None
        except FileNotFoundError:
            raise HTTPException(503, '原片缓存或 FFmpeg 不可用，暂时不能截图。') from None
        except subprocess.TimeoutExpired:
            raise HTTPException(504, 'FFmpeg 截图超时，请重试。') from None
        except subprocess.CalledProcessError:
            raise HTTPException(422, 'FFmpeg 无法解码这条原片。') from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        headers = {'Cache-Control': 'private, no-store'}
        if checksum is not None and not preview:
            origin_id, url = w.record_frame(asset_id, checksum, original.size, ms, image)
            headers.update({'X-WVB-Frame-Origin': origin_id, 'Content-Location': url})
        return Response(image, media_type='image/jpeg', headers=headers)

    # -- 字段：读、试跑、应用、人工修改 --
    memory_catalog = MemoryCatalog()
    source_ids = {source.id for source in w.sources.all()}

    def catalog(intake):
        return PgCatalog(intake.conn) if isinstance(intake, PgIntakeStore) else memory_catalog

    def catalog_json(snapshot: CatalogSnapshot):
        return {'revision': snapshot.revision, 'maxBatch': MAX_BATCH,
                'fields': {key: field.model_dump() for key, field in snapshot.configuration.definitions().items()},
                'rules': [rule.model_dump() for rule in snapshot.configuration.rules],
                'sources': [{'id': source.id, 'name': source.name} for source in w.sources.all()]}

    def require_scope(source_id):
        if source_id is not None and source_id not in source_ids:
            raise HTTPException(403, '该来源未在服务端授权。')

    def require_rule_scopes(body):
        for rule in body.rules:
            require_scope(rule.sourceId)

    def catalog_conflict(revision):
        return JSONResponse({'detail': '字段与规则配置已变更，请读取最新版后重试。',
                             'currentRevision': revision}, 409, headers={'Cache-Control': 'private, no-store'})

    @router.get('/api/field-rules')
    def read_rule_catalog(request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'private, no-store'
        with w.stores() as (intake, _):
            return catalog_json(catalog(intake).load())

    @router.put('/api/field-rules')
    def save_rule_catalog(body: SaveCatalogIn, request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'private, no-store'
        config = body.configuration()
        try:
            config.validate_config(source_ids, w.budget)
            with w.stores() as (intake, _):
                return catalog_json(catalog(intake).save(body.baseRevision, config))
        except CatalogConflict as exc:
            return catalog_conflict(exc.revision)
        except SourceScopeError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.post('/api/field-rules/sample')
    def sample_rule_catalog(body: SampleIn, request: Request, response: Response):
        w.auth.require(request)
        require_scope(body.sourceId)
        response.headers['Cache-Control'] = 'private, no-store'
        try:
            material = body.material()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with w.stores() as (intake, _):
            snapshot = catalog(intake).load()
        specs, rules = snapshot.configuration.matching(material)
        result = preview_rules(material, rules, fields=specs, budget=w.budget)
        return {'catalogRevision': snapshot.revision, **_rule_preview(result)}

    def batch_trial(intake, fields, snapshot, asset_id):
        asset = title_asset(intake, asset_id)
        title = titles(intake).get(asset_id)
        material = material_of(asset, sources, title)
        specs, rules = snapshot.configuration.matching(material)
        current = fields.load(asset_id)
        result = apply_rules(material, rules, fields=specs, current=current.fields, budget=w.budget)
        return {'assetId': str(asset_id), 'title': material.current_title, 'sourceId': material.source_id,
                'status': 'previewed', 'revision': current.revision, **_rule_preview(result.preview),
                'current': fields_json(current)['fields'], 'applicable': sorted(result.updates),
                'proof': w.auth.sign_field_preview(preview_digest(asset_id, snapshot.revision, current.revision,
                                                                 material, result))}

    def batch_error(asset_id, exc):
        return {'assetId': str(asset_id), 'status': 'forbidden' if exc.status_code == 403 else 'missing',
                'detail': exc.detail}

    @router.post('/api/field-rules/batch/preview')
    def preview_rule_batch(body: BatchPreviewIn, request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'private, no-store'
        items = []
        with w.stores() as (intake, fields):
            snapshot = catalog(intake).load()
            for asset_id in body.assetIds:
                try:
                    items.append(batch_trial(intake, fields, snapshot, asset_id))
                except HTTPException as exc:
                    items.append(batch_error(asset_id, exc))
        return {'catalogRevision': snapshot.revision, 'items': items}

    def apply_batch_item(intake, fields, snapshot, item):
        asset = title_asset(intake, item.assetId)

        def compute(current):
            material = material_of(asset, sources, titles(intake).get(item.assetId))
            specs, rules = snapshot.configuration.matching(material)
            result = apply_rules(material, rules, fields=specs, current=current.fields, budget=w.budget)
            proof = w.auth.sign_field_preview(preview_digest(item.assetId, snapshot.revision, current.revision,
                                                            material, result))
            if not hmac.compare_digest(proof, item.proof):
                raise StalePreview
            return result.updates

        saved, patch = fields.commit(item.assetId, item.baseRevision, compute)
        return {'assetId': str(item.assetId), 'status': 'applied' if patch else 'unchanged',
                'revision': saved.revision, 'applied': sorted(patch)}

    @router.post('/api/field-rules/batch/apply')
    def apply_rule_batch(body: BatchApplyIn, request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'private, no-store'
        items = []
        with w.stores() as (intake, fields), catalog(intake).locked() as snapshot:
            if body.catalogRevision != snapshot.revision:
                return catalog_conflict(snapshot.revision)
            # 以固定顺序加素材锁，避免重叠批次因勾选顺序不同而发生死锁。
            for item in sorted(body.items, key=lambda row: row.assetId):
                try:
                    result = apply_batch_item(intake, fields, snapshot, item)
                except RevisionConflict as exc:
                    result = {'assetId': str(item.assetId), 'status': 'conflict', 'revision': exc.current,
                              'detail': '素材字段已修改，请重新试跑。'}
                except StalePreview:
                    result = {'assetId': str(item.assetId), 'status': 'conflict',
                              'detail': '素材输入或试跑结果已变化，请重新试跑。'}
                except HTTPException as exc:
                    result = batch_error(item.assetId, exc)
                items.append(result)
        by_id = {result['assetId']: result for result in items}
        return {'catalogRevision': snapshot.revision, 'items': [by_id[str(item.assetId)] for item in body.items]}

    @router.get('/api/assets/{asset_id}/fields')
    def read_fields(asset_id: uuid.UUID, request: Request, response: Response):
        w.auth.require(request)
        response.headers['Cache-Control'] = 'private, no-store'
        with w.stores() as (intake, fields):
            title_asset(intake, asset_id)
            return fields_json(fields.load(asset_id))

    @router.post('/api/assets/{asset_id}/fields/preview')
    def preview_fields(asset_id: uuid.UUID, body: RunIn, request: Request):
        """只读试跑：用库里最新字段的锁定状态，返回候选、命中依据和诊断；不写库。"""
        w.auth.require(request)
        require_rule_scopes(body)
        try:
            specs = body.specs()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with w.stores() as (intake, fields):
            asset = title_asset(intake, asset_id)
            current = fields.load(asset_id)
            material = material_of(asset, sources, titles(intake).get(asset_id), source_title_from_filename=True)
        result = preview_rules(material, [r.rule() for r in body.rules], fields=specs,
                               current=current.fields, budget=w.budget)
        return {'revision': current.revision, **_rule_preview(result)}

    @router.post('/api/assets/{asset_id}/fields/apply')
    def apply_fields(asset_id: uuid.UUID, body: ApplyIn, request: Request):
        """按 baseRevision 原子保存：锁内用最新字段与锁定状态重算补丁，旧试跑不覆盖人工修改。"""
        w.auth.require(request)
        require_rule_scopes(body)
        try:
            specs = body.specs()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        rules = [r.rule() for r in body.rules]
        diagnostics: list[dict] = []
        with w.stores() as (intake, fields):
            asset = title_asset(intake, asset_id)
            material = material_of(asset, sources, titles(intake).get(asset_id), source_title_from_filename=True)

            def compute(current: FieldSet):
                result = apply_rules(material, rules, current=current.fields, fields=specs, budget=w.budget)
                diagnostics.extend(_diag(d) for d in result.preview.diagnostics)
                return result.updates

            try:
                saved, patch = fields.commit(asset_id, body.baseRevision, compute)
            except RevisionConflict as exc:
                return _conflict(exc)
        return {**fields_json(saved), 'applied': sorted(patch), 'diagnostics': diagnostics}

    @router.put('/api/assets/{asset_id}/fields/{key}')
    def set_field(asset_id: uuid.UUID, key: str, body: ManualIn, request: Request):
        """人工修改或清空（value=null）。默认锁定，之后的规则应用不再改它。"""
        w.auth.require(request)
        try:
            check_key(key)
            value = value_from_json(body.value)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with w.stores() as (intake, fields), catalog(intake).locked() as snapshot:
            title_asset(intake, asset_id)
            try:
                _check_manual(value, snapshot.configuration.definitions().get(key))
                saved, _ = fields.commit(asset_id, body.baseRevision,
                                         lambda current: {key: FieldState(value, locked=body.locked)})
            except RevisionConflict as exc:
                return _conflict(exc)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        return fields_json(saved)

    return router


def memory_stores(intake: IntakeStore, fields: FieldStore) -> Stores:
    """把同一组进程内存储包装成 Stores 工厂（测试与 Demo 用）。"""
    from contextlib import contextmanager

    @contextmanager
    def provide() -> Iterator[tuple[IntakeStore, FieldStore]]:
        yield intake, fields

    return provide


__all__ = ['AssetsWiring', 'CacheDirLocator', 'MediaLocator', 'OperatorAuth', 'Stores', 'create_assets_router',
           'memory_stores', 'preview_hooks']
