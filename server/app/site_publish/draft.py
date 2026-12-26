"""Translate a claimed draft step into one POST; a binding alone is not a job receipt."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
from typing import Callable, Literal
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from ..attachments import sniff
from ..publish_jobs import DraftSubmission, FrozenImage, FrozenSnapshot, Receipt, SnapshotKey
from ..publish_jobs.snapshot import episode_cover_urls
from ..site_metadata import NoRedirect, SITE_USER_AGENT

_DRAFT_PATH = '/api/script/videos/draft'
MAX_DRAFT_REQUEST_BYTES = 16 * 1024 * 1024
MAX_SITE_VERSION = 2_147_483_647
SITE_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
_WRITE_REJECTIONS = frozenset({400, 401, 403, 404, 409, 413, 422, 429})
_KNOWN_REJECTIONS = {
    (409, -1002, 'bunny_episode_not_ready'): '站点 Bunny 库尚未确认全部分集可以播放。',
    (409, -1002, 'draft already exists or its version changed'): '站点草稿已存在或版本已变化。',
    (403, -1006, 'managed script.publish key is required'): '站点需要具备 script.publish 权限的托管密钥。',
    (409, -1002, 'original does not belong to the configured bucket and episode'): '原片桶或对象键与站点配置或分集不符。',
    (409, -1002, 'the authorized site download catalog is disabled'): '站点尚未启用授权下载目录。',
    (403, -1006, 'workbench operation requires the owning script key'): '站点要求使用原托管密钥。',
}
_RESPONSE_LIMIT = 2 * 1024 * 1024
_MEDIA_TYPES = {'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}
ImageRoute = Literal['site', 'r2']
ImageRoutes = tuple[ImageRoute, ImageRoute]  # (cover, gallery)
AttachmentReader = Callable[[UUID], bytes]


class SitePublishInputError(ValueError):
    """No HTTP write was attempted."""


class UnconfirmedCapability(SitePublishInputError):
    """This deployment has not been verified for the requested image routes."""


class DraftOutcomeUnknown(RuntimeError):
    """The POST may have landed. Read back by sourceKey before retrying."""


class SiteWriteRejected(SitePublishInputError):
    """The HTTP write received a rejection; only an endpoint-specific reply proves no commit."""

    def __init__(self, message, *, confirmed=False):
        super().__init__(message)
        self.confirmed = confirmed


@dataclass(frozen=True)
class SiteCapabilities:
    """目标部署已经过核验的站点合同。"""

    confirmed_url_routes: frozenset[ImageRoutes] = frozenset()
    draft: bool = False
    download_registration: bool = False
    publication: bool = False
    write_fence: bool = False
    owner_key_id: str | None = None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')


class SiteImage(_Frozen):
    kind: Literal['url', 'sha256']
    value: str
    url: str


class DraftImageProof(_Frozen):
    """站点按来源读回的海报、图序、内容身份和存储地址。"""

    draft_version: int
    source_key: str
    site_work_id: str
    images: tuple[SiteImage, ...]


class DraftWriteResult(_Frozen):
    key: SnapshotKey
    source_key: str
    site_work_id: str
    episode_bindings: tuple[tuple[str, str], ...]
    expected_images: tuple[tuple[str, str, str], ...]  # 按顺序记录本地标识、证据类型和证据值。

    @property
    def episode_ids(self) -> dict[str, str]:
        return dict(self.episode_bindings)

    def verified_receipt(self, proof: DraftImageProof | None) -> Receipt:
        if (proof is None or proof.source_key != self.source_key or proof.site_work_id != self.site_work_id
                or proof.draft_version != self.key.version
                or tuple((image.kind, image.value) for image in proof.images) !=
                tuple((kind, value) for _, kind, value in self.expected_images)):
            raise DraftOutcomeUnknown('site image readback did not verify the cover and ordered gallery')
        return Receipt(data={'is_draft': True, 'site_work_id': self.site_work_id, 'episode_ids': self.episode_ids,
                             'draft_version': self.key.version, 'source_updated_on_synced': True,
                             'images': [subject for subject, _, _ in self.expected_images],
                             'image_proof': [image.model_dump() for image in proof.images]})


def _send(request: Request) -> HttpResponse:
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            return HttpResponse(response.status, response.read(_RESPONSE_LIMIT + 1))
    except HTTPError as exc:
        with exc:
            return HttpResponse(exc.code, exc.read(_RESPONSE_LIMIT + 1))


def _https(value: str | None):
    if not value or any(c.isspace() or ord(c) < 32 for c in value) or '\\' in value:
        raise SitePublishInputError('expected HTTPS URL')
    try:
        parsed = urlsplit(value)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
            raise ValueError
        _ = parsed.port
    except ValueError:
        raise SitePublishInputError('expected HTTPS URL without credentials, query or fragment') from None
    return parsed


def _multipart(boundary: str, payload: bytes, files: list[tuple[str, str, str, bytes]]) -> list[bytes]:
    line = f'--{boundary}\r\n'.encode('ascii')
    parts = [line, b'Content-Disposition: form-data; name="payload"\r\n'
                   b'Content-Type: application/json; charset=utf-8\r\n\r\n', payload, b'\r\n']
    for field, filename, mime, body in files:
        parts.extend([line, f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                            f'Content-Type: {mime}\r\n\r\n'.encode('ascii'), body, b'\r\n'])
    parts.append(f'--{boundary}--\r\n'.encode('ascii'))
    return parts


def _uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _validate_submission(snapshot: FrozenSnapshot, submission: DraftSubmission) -> None:
    payload = submission.payload
    expected = {'sourceKey': snapshot.source_key, 'sourceName': 'telegram-video-workbench', 'isDraft': True,
                'episodesMode': 'merge', 'title': snapshot.title, 'permission': snapshot.permission,
                'draftVersion': snapshot.key.version,
                'sourceUpdatedOn': snapshot.source_updated_on.isoformat() if snapshot.source_updated_on else None,
                **snapshot.site_metadata}
    if snapshot.cover.mode == 'site' and snapshot.cover.upload_directory:
        expected.update({'mediaStorage': 'AUTO', 'coverDirectory': snapshot.cover.upload_directory})
    if snapshot.gallery and snapshot.gallery[0].mode == 'site' and snapshot.gallery[0].upload_directory:
        expected.update({'mediaStorage': 'AUTO', 'screenshotsDirectory': snapshot.gallery[0].upload_directory})
    allowed = set(expected) | {'episodes', 'description', 'coverUrl', 'screenshots'}
    if (payload.keys() - allowed or expected.keys() - payload.keys()
            or any(payload[k] != v for k, v in expected.items()) or payload.get('isDraft') is not True
            or not site_version(payload['draftVersion']) or payload.get('description', '') != snapshot.note
            or (snapshot.permission == 'PAY' and snapshot.price is None)):
        raise SitePublishInputError('payload does not match the frozen draft fields')
    episodes = payload.get('episodes')
    if not isinstance(episodes, list) or not 1 <= len(episodes) == len(snapshot.episodes) <= 50:
        raise SitePublishInputError('payload needs one explicit row for each frozen episode')
    expected_episode_covers = (
        episode_cover_urls(snapshot, snapshot.cover.url, [image.url for image in snapshot.gallery])
        if snapshot.cover.mode == 'r2' and snapshot.cover.url
        and all(image.mode == 'r2' and image.url for image in snapshot.gallery)
        else {}
    )
    for row, episode in zip(episodes, snapshot.episodes, strict=True):
        required = {'sourceEpisodeKey': str(episode.episode_id), 'episodeNumber': episode.number,
                    'title': episode.title, 'status': 'draft'}
        expected_cover = expected_episode_covers.get(str(episode.episode_id))
        if expected_cover is not None:
            required['coverUrl'] = expected_cover
        if (not isinstance(row, dict) or row.keys() != (required.keys() | {'bunnyVideoId'})
                or any(row[k] != v for k, v in required.items()) or type(row['episodeNumber']) is not int
                or not episode.title.strip() or not _uuid(row['bunnyVideoId'])):
            raise SitePublishInputError('episode does not match frozen draft order, key or ready Bunny UUID')
    if len({row['bunnyVideoId'] for row in episodes}) != len(episodes):
        raise SitePublishInputError('站点要求每集使用不同的 Bunny 视频 UUID。')


def _validate_images(snapshot, submission) -> tuple[ImageRoutes, list[tuple[str, FrozenImage]]]:
    cover, gallery = snapshot.cover, snapshot.gallery
    if len(gallery) > 200:
        raise SitePublishInputError('站点草稿最多接受 200 张截图。')
    gallery_mode = gallery[0].mode if gallery else 'site'
    if any(img.mode != gallery_mode for img in gallery):
        raise SitePublishInputError('all screenshots must use the frozen gallery route')
    files = []
    urls = {}
    if cover.mode == 'site':
        files.append(('coverFile', cover))
    else:
        _image_url(cover.url)
        urls['coverUrl'] = cover.url
    if gallery_mode == 'site':
        files.extend(('screenshotFiles', img) for img in gallery)
    else:
        for img in gallery:
            _image_url(img.url)
        urls['screenshots'] = [img.url for img in gallery]
    expected_files = {field: tuple(img.attachment_id for name, img in files if name == field)
                      for field in dict.fromkeys(name for name, _ in files)}
    supplied_urls = {k: submission.payload[k] for k in ('coverUrl', 'screenshots') if k in submission.payload}
    if expected_files != submission.files or urls != supplied_urls:
        raise SitePublishInputError('picture files and URLs must match the frozen routes and gallery order')
    return (cover.mode, gallery_mode), files


def _image_url(value):
    _https(value)
    if len(value) > 2048 or '?' in value or '#' in value:
        raise SitePublishInputError('图片 URL 超出站点限制或包含查询参数。')


def site_version(value: object) -> bool:
    return type(value) is int and 1 <= value <= MAX_SITE_VERSION


def _identifier(value: object) -> str:
    if isinstance(value, str) and SITE_ID.fullmatch(value):
        return value
    raise DraftOutcomeUnknown('site response is missing a valid work or episode ID')


def _distinct_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON fields')
    return result


def response_envelope(response: HttpResponse) -> dict:
    if len(response.body) > _RESPONSE_LIMIT:
        raise DraftOutcomeUnknown('站点响应超过大小限制')
    try:
        envelope = json.loads(response.body, object_pairs_hook=_distinct_fields)
    except (ValueError, RecursionError):
        raise DraftOutcomeUnknown('站点响应无法解析') from None
    if not isinstance(envelope, dict) or type(envelope.get('code')) is not int:
        raise DraftOutcomeUnknown('站点响应格式无法核实')
    return envelope


def response_data(response: HttpResponse) -> dict:
    if not 200 <= response.status < 300:
        raise DraftOutcomeUnknown(f'站点返回 HTTP {response.status}')
    envelope = response_envelope(response)
    if envelope['code'] != 0:
        raise DraftOutcomeUnknown('站点响应格式无法核实')
    data = envelope.get('data')
    if not isinstance(data, dict):
        raise DraftOutcomeUnknown('站点响应缺少数据')
    return data


def write_data(transport, request: Request, before_write: Callable[[], None]) -> dict:
    before_write()
    try:
        response = transport(request)
    except (OSError, HTTPException):
        raise DraftOutcomeUnknown('站点写入请求已派发，回执未取得。') from None
    if response.status in _WRITE_REJECTIONS:
        reason = None
        if len(response.body) <= _RESPONSE_LIMIT:
            try:
                envelope = json.loads(response.body, object_pairs_hook=_distinct_fields)
                if (isinstance(envelope, dict) and set(envelope) == {'code', 'data', 'message'}
                        and envelope['data'] is None and type(envelope['code']) is int and isinstance(envelope['message'], str)):
                    reason = _KNOWN_REJECTIONS.get((response.status, envelope['code'], envelope['message']))
            except (ValueError, RecursionError):
                pass
        raise SiteWriteRejected(reason or f'站点拒绝请求（HTTP {response.status}）。', confirmed=reason is not None)
    return response_data(response)


def _bind_response(data: dict, snapshot: FrozenSnapshot, submission: DraftSubmission,
                   expected_site_work_id: str | None):
    work = data.get('data')
    if (data.get('ownedByCaller') is not True or type(data.get('draftVersion')) is not int
            or data['draftVersion'] != snapshot.key.version
            or data.get('sourceKey') != snapshot.source_key or not isinstance(work, dict)
            or work.get('sourceKey') != snapshot.source_key or work.get('status') != 'draft'):
        raise DraftOutcomeUnknown('site response does not identify the expected work in draft state')
    work_id = _identifier(work.get('id'))
    if expected_site_work_id is not None and work_id != expected_site_work_id:
        raise DraftOutcomeUnknown('site draft ID does not match preflight')
    rows = data.get('episodes')
    if not isinstance(rows, list) or len(rows) != len(snapshot.episodes):
        raise DraftOutcomeUnknown('site response is missing the complete episode bindings')
    expected = {row['sourceEpisodeKey']: row for row in submission.payload['episodes']}
    ids = {}
    for row in rows:
        key = row.get('sourceEpisodeKey') if isinstance(row, dict) else None
        if (not isinstance(key, str) or key not in expected or key in ids or row.get('status') != 'draft'
                or row.get('scriptManaged') is not True or row.get('autoGeneratedRoot') is not False
                or type(row.get('episodeNumber')) is not int or row['episodeNumber'] != expected[key]['episodeNumber']
                or row.get('bunnyVideoId') != expected[key]['bunnyVideoId']):
            raise DraftOutcomeUnknown('site response has a missing, duplicate or foreign episode key')
        ids[key] = _identifier(row.get('id'))
    if len(set(ids.values())) != len(ids):
        raise DraftOutcomeUnknown('site response reused an episode ID')
    return work_id, tuple((key, ids[key]) for key in expected)


class SiteDraftAdapter:
    """按站点查回的上一版进行条件写入，传输层禁用重定向和自动重发。"""

    def __init__(self, base_url: str, script_token: str, *, transport: Callable[[Request], HttpResponse] = _send,
                 capabilities: SiteCapabilities = SiteCapabilities(), max_request_bytes: int = MAX_DRAFT_REQUEST_BYTES):
        origin = _https(base_url)
        if (origin.path not in ('', '/') or not script_token or not script_token.isascii()
                or any(not 33 <= ord(c) <= 126 for c in script_token)):
            raise SitePublishInputError('site draft writes require an HTTPS origin and a script token')
        if max_request_bytes <= 0:
            raise SitePublishInputError('request size limit must be positive')
        self._endpoint = base_url.removesuffix('/') + _DRAFT_PATH
        self._token = script_token
        self._transport = transport
        self.capabilities = capabilities
        self._max_request_bytes = min(max_request_bytes, MAX_DRAFT_REQUEST_BYTES)

    def write_draft(self, snapshot: FrozenSnapshot, submission: DraftSubmission, read_attachment: AttachmentReader,
                    *, expected_site_work_id: str | None = None,
                    expected_draft_version: int | None = None,
                    before_write: Callable[[], None] = lambda: None) -> DraftWriteResult:
        _validate_submission(snapshot, submission)
        routes, file_images = _validate_images(snapshot, submission)
        if not self.capabilities.draft or ('r2' in routes and routes not in self.capabilities.confirmed_url_routes):
            raise UnconfirmedCapability(f'站点草稿或图片组合 {routes} 尚未通过目标部署核验。')
        if ((expected_site_work_id is None) != (expected_draft_version is None)
                or expected_draft_version is not None and
                (not site_version(expected_draft_version) or expected_draft_version >= snapshot.key.version)):
            raise SitePublishInputError('站点草稿更新需要上一版的作品 ID 和版本号。')
        payload = json.dumps({**submission.payload, 'expectedDraftVersion': expected_draft_version},
                             ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        size = len(payload)
        self._check_size(size)
        files, hashes = [], {}
        for field, img in file_images:
            media_type = _MEDIA_TYPES[img.extension]
            try:
                raw = read_attachment(img.attachment_id)
            except (OSError, KeyError):
                raise SitePublishInputError(f'draft image attachment is not readable: {img.step_subject}') from None
            if not isinstance(raw, bytes) or sniff(raw) != media_type:
                raise SitePublishInputError(f'draft image attachment type does not match: {img.step_subject}')
            size += len(raw)
            self._check_size(size)
            hashes[img.step_subject] = sha256(raw).hexdigest()
            files.append((field, f'{img.attachment_id}.{img.extension}', media_type, raw))

        body, content_type = payload, 'application/json'
        if files:
            boundary = f'workbench-{uuid4().hex}'
            parts = _multipart(boundary, payload, files)
            self._check_size(sum(map(len, parts)))
            body, content_type = b''.join(parts), f'multipart/form-data; boundary={boundary}'
        request = Request(self._endpoint, data=body, method='POST', headers={
            'Accept': 'application/json', 'Content-Type': content_type, 'Content-Length': str(len(body)),
            'X-Script-Token': self._token, 'User-Agent': SITE_USER_AGENT,
        })
        if expected_site_work_id is not None:
            request.add_header('X-Workbench-Expected-Site-Video-Id', _identifier(expected_site_work_id))
        data = write_data(self._transport, request, before_write)
        work_id, bindings = _bind_response(data, snapshot, submission, expected_site_work_id)
        return DraftWriteResult(key=snapshot.key, source_key=snapshot.source_key, site_work_id=work_id,
                                episode_bindings=bindings,
                                expected_images=tuple((img.step_subject, 'url', img.url) if img.mode == 'r2'
                                                      else (img.step_subject, 'sha256', hashes[img.step_subject])
                                                      for img in (snapshot.cover, *snapshot.gallery)))

    def _check_size(self, size: int) -> None:
        if size > self._max_request_bytes:
            raise SitePublishInputError('draft request exceeds the local size limit')
