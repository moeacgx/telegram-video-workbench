from __future__ import annotations

import json
import time
from dataclasses import dataclass
from hashlib import file_digest, sha256
from http.client import HTTPException
from io import SEEK_END
from typing import BinaryIO, Protocol
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener
from uuid import UUID

from ..publish_jobs import Claim, FrozenEpisode, FrozenSnapshot, Receipt
from ..site_metadata import NoRedirect
from ._common import Checkpoint, MediaResult, RemoteError

_HOST = 'video.bunnycdn.com'
_API = f'https://{_HOST}'
_TUS = f'{_API}/tusupload'
_UPLOADED = {1, 2, 3, 4}
_PROCESSING_FAILED = {5, 6}


@dataclass(frozen=True)
class BunnyVideo:
    video_id: str
    library: str
    collection_id: str | None
    title: str
    status: int
    progress: int | None = None
    width: int | None = None
    height: int | None = None


class BunnyClient(Protocol):
    def get_video(self, library: str, video_id: str) -> BunnyVideo | None: ...
    def find_videos(self, library: str, collection: str, title: str) -> list[BunnyVideo]: ...
    def create_video(self, library: str, collection: str, title: str) -> BunnyVideo: ...
    def new_upload(self, library: str, video_id: str, size: int) -> str: ...
    def upload_offset(self, library: str, video_id: str, url: str, size: int) -> int: ...
    def upload_chunk(self, library: str, video_id: str, url: str, offset: int, chunk: bytes) -> int: ...


def _upload_url(value: str) -> str:
    try:
        url = urlsplit(value)
    except ValueError:
        raise RemoteError('Bunny 返回的 TUS 地址无法验证') from None
    if (url.scheme != 'https' or url.netloc != _HOST or not url.path.startswith('/tusupload/')
            or url.query or url.fragment):
        raise RemoteError('Bunny 返回的 TUS 地址无法验证')
    return value


class BunnyStreamMediaClient:
    """注入 HTTP open 函数即可离线使用。目录绑定由发布快照提供。"""

    def __init__(self, access_key: str, *, open_request=None, clock=time.time, timeout: float = 30):
        self._access_key = access_key
        self._open = open_request if open_request is not None else build_opener(NoRedirect()).open
        self._clock = clock
        self._timeout = timeout

    def _request(self, method, url, headers, body=None, *, missing=False, response_json=False):
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with self._open(request, timeout=self._timeout) as response:
                if not 200 <= response.status < 300:
                    raise RemoteError(f'Bunny 返回 HTTP {response.status}')
                if not response_json:
                    return response.headers
                payload = response.read(2 * 1024 * 1024 + 1)
                if len(payload) > 2 * 1024 * 1024:
                    raise RemoteError('Bunny 视频响应过大')
                return json.loads(payload)
        except HTTPError as exc:
            exc.close()
            if missing and exc.code == 404:
                return None
            raise RemoteError(f'Bunny 返回 HTTP {exc.code}') from None
        except (OSError, HTTPException, ValueError) as exc:
            raise RemoteError('无法读取 Bunny 响应') from exc

    def _videos(self, library, method, suffix='', query=None, data=None, *, missing=False):
        if not library.isascii() or not library.isdecimal():
            raise ValueError('Bunny 库 ID 必须为数字')
        url = f'{_API}/library/{library}/videos{suffix}'
        if query:
            url += '?' + urlencode(query)
        headers = {'AccessKey': self._access_key, 'Accept': 'application/json'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        return self._request(method, url, headers, None if data is None else json.dumps(data).encode(),
                             missing=missing, response_json=True)

    @staticmethod
    def _video(row):
        try:
            library, status, title = row['videoLibraryId'], row['status'], row['title']
            if type(library) is not int or type(status) is not int or not isinstance(title, str):
                raise ValueError
            collection = row.get('collectionId')
            progress = row.get('encodeProgress')
            return BunnyVideo(str(UUID(row['guid'])), str(library), str(UUID(collection)) if collection else None,
                              title, status, progress if type(progress) is int and 0 <= progress <= 100 else None,
                              row.get('width'), row.get('height'))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise RemoteError('Bunny 视频详情缺少可验证的标识或状态') from None

    def get_video(self, library, video_id):
        try:
            guid = UUID(video_id)
        except (AttributeError, ValueError):
            raise RemoteError('已有 Bunny 视频 ID 无效') from None
        row = self._videos(library, 'GET', f'/{guid}', missing=True)
        return self._video(row) if row is not None else None

    def find_videos(self, library, collection, title):
        seen, matches = set(), []
        for page in range(1, 101):
            result = self._videos(library, 'GET', query={'collection': collection, 'search': title,
                                                        'page': page, 'itemsPerPage': 100})
            if not isinstance(result, dict) or not isinstance(result.get('items'), list):
                raise RemoteError('Bunny 视频搜索返回了无效分页')
            items, total = result['items'], result.get('totalItems')
            if type(total) is not int or total < 0:
                raise RemoteError('Bunny 视频搜索缺少有效总数')
            for item in items:
                video = self._video(item)
                if video.video_id in seen:
                    raise RemoteError('Bunny 视频搜索分页出现重复条目')
                seen.add(video.video_id)
                if (video.library, video.collection_id, video.title) == (library, collection, title):
                    matches.append(video)
            if len(seen) == total:
                return matches
            if not items or len(seen) > total:
                break
        raise RemoteError('Bunny 视频搜索未完整返回')

    def create_video(self, library, collection, title):
        return self._video(self._videos(library, 'POST', data={'title': title, 'collectionId': collection}))

    def _tus_headers(self, library, video_id):
        expires = str(int(self._clock()) + 3600)
        signature = sha256(f'{library}{self._access_key}{expires}{video_id}'.encode()).hexdigest()
        return {'Tus-Resumable': '1.0.0', 'LibraryId': library, 'VideoId': video_id,
                'AuthorizationExpire': expires, 'AuthorizationSignature': signature}

    def new_upload(self, library, video_id, size):
        headers = self._tus_headers(library, video_id)
        headers['Upload-Length'] = str(size)
        reply = self._request('POST', _TUS, headers, b'')
        location = reply.get('Location')
        if not location:
            raise RemoteError('Bunny TUS 创建响应缺少上传地址')
        return _upload_url(urljoin(_TUS, location))

    def upload_offset(self, library, video_id, url, size):
        reply = self._request('HEAD', _upload_url(url), self._tus_headers(library, video_id))
        if reply.get('Upload-Length') != str(size):
            raise RemoteError('Bunny TUS 原片大小与冻结版本不符')
        return self._offset(reply)

    def upload_chunk(self, library, video_id, url, offset, chunk):
        headers = self._tus_headers(library, video_id)
        headers.update({'Content-Type': 'application/offset+octet-stream', 'Upload-Offset': str(offset)})
        reply = self._request('PATCH', _upload_url(url), headers, chunk)
        return self._offset(reply)

    @staticmethod
    def _offset(reply):
        offset = reply.get('Upload-Offset', '')
        if not offset.isascii() or not offset.isdecimal():
            raise RemoteError('Bunny TUS 响应缺少有效偏移')
        return int(offset)


def _stable_title(snapshot: FrozenSnapshot, episode: FrozenEpisode) -> str:
    identity = [snapshot.key.site, str(snapshot.key.work_id), snapshot.bunny_library, snapshot.bunny_collection_id,
                str(episode.episode_id), episode.asset_id, episode.original.version]
    if episode.media_revision is not None:
        identity.append(episode.media_revision)
    return 'workbench-' + sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()


class BunnyMedia:
    def __init__(self, client: BunnyClient, chunk_size: int):
        if chunk_size < 1:
            raise ValueError('Bunny 上传块大小必须为正数')
        self.client = client
        self.chunk_size = chunk_size

    def upload(self, snapshot: FrozenSnapshot, episode: FrozenEpisode, claim: Claim, save: Checkpoint,
               file: BinaryIO | None, source: Receipt | None) -> MediaResult:
        library, collection = snapshot.bunny_library, snapshot.bunny_collection_id
        if not collection:
            return MediaResult('retry' if claim.action == 'execute' else 'unknown', reason='发布快照缺少 Bunny 目录')
        saved = claim.checkpoint
        phase, video_id = saved.get('phase'), saved.get('video_id')
        size = episode.original.size or (source.data.get('size') if source else None)
        checksum = episode.original.checksum or (source.data.get('checksum') if source else None)
        reconcile = claim.action == 'reconcile'
        title = _stable_title(snapshot, episode)
        if reconcile and phase is None and not video_id:
            return MediaResult('absent', reason='Bunny 尚未保存视频或 TUS 会话的创建意图。')
        try:
            if video_id:
                video = self.client.get_video(library, video_id)
                if video is None or video.video_id != video_id:
                    return MediaResult('unknown', reason='已有 Bunny 视频 ID 无法查回。')
                self._require_identity(video, library, collection, title)
            else:
                videos = self.client.find_videos(library, collection, title)
                if len(videos) > 1:
                    return MediaResult('manual', reason='冻结分集标识匹配多个 Bunny 视频，需人工核对归属。')
                video = videos[0] if videos else None
                if video is None and (reconcile or phase is not None):
                    return MediaResult('manual', reason='Bunny 无法按冻结标识证明前次创建结果。请核对远端记录，恢复只读查回。')
                if video is not None:
                    self._require_identity(video, library, collection, title)
                    if episode.media_revision and (saved.get('checksum'), saved.get('size')) != (checksum, size):
                        return MediaResult('manual', reason='同名 Bunny 视频缺少与冻结原片匹配的本地上传证据，需人工对账。')
                    adoption = 'bunny_video' if phase == 'bunny_create' else 'bunny_found'
                    save({'phase': adoption, 'video_id': video.video_id})
                    if video.status == 0 and adoption == 'bunny_found':
                        return MediaResult('manual', reason='已找到 Bunny 视频，仍缺少可核对的上传会话。')
        except RemoteError as exc:
            status = 'unknown' if reconcile or video_id or phase is not None else 'retry'
            return MediaResult(status, reason=str(exc))

        if video is not None and video.status in _UPLOADED:
            if episode.media_revision and (saved.get('checksum'), saved.get('size')) != (checksum, size):
                return MediaResult('manual', reason='已完成的 Bunny 视频缺少与冻结原片匹配的本地上传校验记录。')
            return self._receipt(video, saved.get('size'), saved.get('checksum'))
        if video is not None and video.status in _PROCESSING_FAILED and phase == 'bunny_tus':
            checked = self._reconcile(video, claim, save)
            if checked.status == 'succeeded':
                return checked
            return MediaResult('manual', reason='Bunny 处理失败，尚无法核验同一视频的完整上传回执。')
        if video is not None and video.status != 0:
            return MediaResult('unknown', reason=f'Bunny 上传状态待核对（状态 {video.status}）')
        if reconcile:
            return self._reconcile(video, claim, save)
        if phase in ('bunny_tus_create', 'bunny_found'):
            return MediaResult('manual', reason='Bunny TUS 会话创建结果待核对。缺少会话地址时只读核对视频状态。')
        if file is None:
            return MediaResult('retry', reason='冻结原片尚不可读')
        expected_size, expected_checksum = size, checksum
        try:
            size = file.seek(0, SEEK_END)
            file.seek(0)
            checksum = file_digest(file, 'sha256').hexdigest()
        except (OSError, ValueError):
            return MediaResult('failed', reason='Bunny 上传原片不可完整读取，请恢复原片缓存后重试。')
        if (size <= 0 or (expected_size is not None and size != expected_size)
                or (saved.get('size') is not None and size != saved['size'])):
            return MediaResult('failed', reason='Bunny 上传原片大小与冻结版本不符，请恢复原片缓存后重试。')
        if any(value and checksum != value for value in (saved.get('checksum'), expected_checksum)):
            return MediaResult('failed', reason='Bunny 上传原片校验和与冻结版本不符，请恢复原片缓存后重试。')

        try:
            if video is None:
                save({'phase': 'bunny_create', 'size': size, 'checksum': checksum})
                video = self.client.create_video(library, collection, title)
                self._require_identity(video, library, collection, title)
                save({'phase': 'bunny_video', 'video_id': video.video_id})
            return self._transfer(video, saved, save, file, size, checksum)
        except (RemoteError, OSError) as exc:
            if isinstance(exc, OSError):
                return MediaResult('unknown', reason='Bunny 上传中断，需核对已确认偏移')
            return MediaResult('unknown', reason=str(exc))

    @staticmethod
    def _require_identity(video, library, collection, title):
        if (video.library, video.collection_id, video.title) != (library, collection, title):
            raise RemoteError('Bunny 视频与冻结目录或分集标识不匹配')

    @staticmethod
    def _receipt(video, size, checksum):
        return MediaResult.success(library=video.library, collection_id=video.collection_id,
                                   video_id=video.video_id, size=size, checksum=checksum)

    def _reconcile(self, video, claim, save):
        saved = claim.checkpoint
        phase, url, size = saved.get('phase'), saved.get('tus_url'), saved.get('size')
        if phase in ('bunny_create', 'bunny_video'):
            return MediaResult('absent', reason='视频 ID 已核对，尚未请求上传原片')
        if phase != 'bunny_tus' or not url or type(size) is not int or size <= 0:
            return MediaResult('manual', reason='缺少 Bunny TUS 会话地址或原片证据，无法安全重建会话。请核对远端记录。')
        try:
            offset = self._offset(video, url, size, saved)
        except RemoteError as exc:
            return MediaResult('unknown', reason=str(exc))
        save({'offset': offset})
        if offset == size:
            return self._receipt(video, size, saved.get('checksum'))
        if saved.get('pending_end', size) < size:
            return MediaResult('absent', reason='已核对 TUS 偏移，前次请求无法完成整片上传')
        return MediaResult('manual', reason='Bunny 最后一块回执未确认。恢复只按已记录会话核对偏移和视频状态。')

    def _transfer(self, video, saved, save, file, size, checksum):
        library, video_id = video.library, video.video_id
        url = saved.get('tus_url')
        if not url:
            save({'phase': 'bunny_tus_create', 'size': size, 'checksum': checksum})
            url = _upload_url(self.client.new_upload(library, video_id, size))
            save({'phase': 'bunny_tus', 'tus_url': url, 'offset': 0, 'pending_end': 0})
        offset = self._offset(video, url, size, saved)
        file.seek(offset)
        while offset < size:
            length = min(self.chunk_size, size - offset)
            chunk = file.read(length)
            if len(chunk) != length:
                raise RemoteError('Bunny 上传时冻结原片不可完整读取')
            end = offset + length
            save({'offset': offset, 'pending_end': end})
            received = self.client.upload_chunk(library, video_id, url, offset, chunk)
            if type(received) is not int or received != end:
                raise RemoteError('Bunny TUS 未确认预期上传偏移')
            offset = received
            save({'offset': offset})
        return self._receipt(video, size, checksum)

    def _offset(self, video, url, size, saved):
        offset = self.client.upload_offset(video.library, video.video_id, _upload_url(url), size)
        if type(offset) is not int or not 0 <= offset <= size or offset < saved.get('offset', 0):
            raise RemoteError('Bunny TUS 偏移与已确认进度不符')
        return offset

    def ready(self, snapshot: FrozenSnapshot, upload: Receipt, save: Checkpoint, *, need_dimensions=False) -> MediaResult:
        library, collection = snapshot.bunny_library, snapshot.bunny_collection_id
        video_id = upload.data['video_id']
        if upload.data.get('library') != library or (collection is not None and upload.data.get('collection_id') != collection):
            return MediaResult('retry', reason='上传回执与冻结的 Bunny 目录不匹配')
        try:
            video = self.client.get_video(library, video_id)
        except RemoteError as exc:
            return MediaResult('retry', reason=str(exc))
        if (video is None or (video.video_id, video.library) != (video_id, library)
                or (collection is not None and video.collection_id != collection)):
            return MediaResult('retry', reason='Bunny 视频详情与上传回执不匹配')
        save({'status': video.status, 'encode_progress': video.progress})
        if video.status == 4:
            if need_dimensions:
                if any(type(n) is not int or n <= 0 for n in (video.width, video.height)):
                    return MediaResult('retry', reason='等待 Bunny 返回首张截图所在分集的视频宽高。')
                return MediaResult.success(library=library, video_id=video_id, status=4,
                                           width=video.width, height=video.height)
            return MediaResult.success(library=library, video_id=video_id, status=4)
        if video.status in _PROCESSING_FAILED:
            return MediaResult('failed', reason=f'Bunny 处理失败（状态 {video.status}）。请检查同一视频的转码状态，处理后重新核验。')
        return MediaResult('retry', reason=f'等待 Bunny 转码就绪（状态 {video.status}）')
