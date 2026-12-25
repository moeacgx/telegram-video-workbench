from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass, field
from hashlib import md5, sha256
from http.client import HTTPException
from typing import BinaryIO, Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler

from ..publish_jobs import Claim
from ..site_metadata import NoRedirect, SITE_USER_AGENT
from ._common import Checkpoint, MediaResult, RemoteError

MIN_PART_SIZE = 5 * 1024 * 1024
MAX_PARTS = 10_000


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    checksum: str | None
    content_type: str | None
    etag: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Part:
    etag: str
    size: int


class R2Client(Protocol):
    def head(self, bucket: str, key: str) -> ObjectInfo | None: ...
    def put(self, bucket: str, key: str, file: BinaryIO, info: ObjectInfo, *, before_write=lambda: None,
            if_match: str | None = None) -> None: ...
    def public_matches(self, url: str, info: ObjectInfo) -> bool: ...
    def start_multipart(self, bucket: str, key: str, info: ObjectInfo) -> str: ...
    def multipart_candidates(self, bucket: str, key: str) -> int: ...
    def parts(self, bucket: str, key: str, upload_id: str) -> dict[int, Part]: ...
    def put_part(self, bucket: str, key: str, upload_id: str, number: int, chunk: bytes) -> str: ...
    def finish_multipart(self, bucket: str, key: str, upload_id: str, parts: dict[int, str]) -> None: ...


def _md5(data: bytes) -> str:
    return b64encode(md5(data, usedforsecurity=False).digest()).decode('ascii')


class S3R2Client:
    """接收已配置的 S3 兼容客户端。调用方应关闭 SDK 自动重试，由任务队列负责对账。"""

    def __init__(self, client, *, open_request=None, timeout: float = 15):
        self._client = client
        self._open = open_request if open_request is not None else build_opener(ProxyHandler({}), NoRedirect()).open
        self._timeout = timeout

    @staticmethod
    def _call(method, *, allow_missing=False, **kwargs):
        try:
            return method(**kwargs)
        except Exception as exc:
            response = getattr(exc, 'response', {})
            status = response.get('ResponseMetadata', {}).get('HTTPStatusCode')
            code = response.get('Error', {}).get('Code')
            if allow_missing and (status == 404 or code in ('404', 'NotFound', 'NoSuchKey')):
                return None
            suffix = f'（HTTP {status}）' if type(status) is int else ''
            raise RemoteError(f'R2 {method.__name__} 调用结果无法确认{suffix}') from exc

    def head(self, bucket, key):
        result = self._call(self._client.head_object, allow_missing=True, Bucket=bucket, Key=key)
        if result is None:
            return None
        if type(result.get('ContentLength')) is not int or not isinstance(result.get('Metadata'), dict):
            raise RemoteError('R2 对象头缺少可验证的元数据')
        etag = result.get('ETag')
        return ObjectInfo(result['ContentLength'], result['Metadata'].get('sha256'), result.get('ContentType'),
                          etag if isinstance(etag, str) and etag else None)

    def put(self, bucket, key, file, info, *, before_write=lambda: None, if_match=None):
        body = file.read(info.size)
        if len(body) != info.size or sha256(body).hexdigest() != info.checksum:
            raise RemoteError('冻结文件在上传前发生变化')
        before_write()
        condition = {'IfMatch': if_match} if if_match is not None else {'IfNoneMatch': '*'}
        self._call(self._client.put_object, Bucket=bucket, Key=key, Body=body, ContentLength=info.size,
                   ContentType=info.content_type, Metadata={'sha256': info.checksum}, ContentMD5=_md5(body),
                   **condition)

    def start_multipart(self, bucket, key, info):
        result = self._call(self._client.create_multipart_upload, Bucket=bucket, Key=key,
                            ContentType=info.content_type, Metadata={'sha256': info.checksum})
        upload_id = result.get('UploadId')
        if not isinstance(upload_id, str) or not upload_id:
            raise RemoteError('R2 未返回分片上传 ID')
        return upload_id

    def multipart_candidates(self, bucket, key):
        # Prefix 查询只用于诊断。列表没有对象校验值，无法证明候选属于当前任务。
        result = self._call(self._client.list_multipart_uploads, Bucket=bucket, Prefix=key, MaxUploads=1000)
        rows = result.get('Uploads', [])
        if (result.get('IsTruncated') is not False or not isinstance(rows, list)
                or any(not isinstance(row, dict) or not isinstance(row.get('Key'), str) for row in rows)):
            raise RemoteError('R2 未完成上传列表不完整')
        return sum(1 for row in rows if row['Key'] == key)

    def parts(self, bucket, key, upload_id):
        parts, marker = {}, 0
        while True:
            cursor = {'PartNumberMarker': str(marker)} if marker else {}
            result = self._call(self._client.list_parts, Bucket=bucket, Key=key, UploadId=upload_id,
                                **cursor)
            try:
                for item in result.get('Parts', []):
                    number, size, etag = item['PartNumber'], item['Size'], item['ETag']
                    if (type(number) is not int or not marker < number <= MAX_PARTS or number in parts
                            or type(size) is not int or size <= 0 or not isinstance(etag, str) or not etag):
                        raise ValueError
                    parts[number] = Part(etag, size)
                truncated = result['IsTruncated']
                if truncated is False:
                    return parts
                next_marker = result['NextPartNumberMarker']
                if isinstance(next_marker, str) and next_marker.isascii() and next_marker.isdecimal():
                    next_marker = int(next_marker)
                if truncated is not True or type(next_marker) is not int or not marker < next_marker < MAX_PARTS:
                    raise ValueError
                marker = next_marker
            except (KeyError, TypeError, ValueError):
                raise RemoteError('R2 分片列表缺少可验证的分页或分片信息') from None

    def put_part(self, bucket, key, upload_id, number, chunk):
        result = self._call(self._client.upload_part, Bucket=bucket, Key=key, UploadId=upload_id,
                            PartNumber=number, Body=chunk, ContentLength=len(chunk), ContentMD5=_md5(chunk))
        etag = result.get('ETag')
        if not isinstance(etag, str) or not etag:
            raise RemoteError('R2 分片上传响应缺少 ETag')
        return etag

    def finish_multipart(self, bucket, key, upload_id, parts):
        rows = [{'PartNumber': number, 'ETag': etag} for number, etag in sorted(parts.items())]
        self._call(self._client.complete_multipart_upload, Bucket=bucket, Key=key, UploadId=upload_id,
                   MultipartUpload={'Parts': rows}, IfNoneMatch='*')

    def public_matches(self, url, info):
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
            raise ValueError('图片需要使用冻结的 HTTPS 地址')
        request = Request(url, headers={'Accept-Encoding': 'identity', 'User-Agent': SITE_USER_AGENT})
        try:
            with self._open(request, timeout=self._timeout) as response:
                if response.status != 200 or response.headers.get_content_type() != info.content_type:
                    return False
                checksum, remaining = sha256(), info.size
                while chunk := response.read(min(remaining + 1, 64 * 1024)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        return False
                    checksum.update(chunk)
                return remaining == 0 and checksum.hexdigest() == info.checksum
        except HTTPError as exc:
            exc.close()
            raise RemoteError(f'图片展示地址返回 HTTP {exc.code}') from None
        except (OSError, HTTPException) as exc:
            raise RemoteError('无法读取图片展示地址') from exc


class R2Media:
    def __init__(self, client: R2Client, part_size: int, *, before_public=None, identity=None):
        if not MIN_PART_SIZE <= part_size <= 5 * 1024**3:
            raise ValueError('R2 分片大小必须介于 5 MiB 和 5 GiB 之间')
        self.client = client
        self.part_size = part_size
        self.before_public = before_public
        self.identity = identity

    def store(self, claim: Claim, save: Checkpoint, bucket: str, key: str, expected: ObjectInfo,
              file: BinaryIO | None, *, public_url: str | None = None, attachment_id: str | None = None,
              allow_completion=False) -> MediaResult:
        saved = claim.checkpoint
        if self.identity:
            if saved.get('storage_identity') not in (None,self.identity):
                return MediaResult('manual',reason='分片属于不同的冻结目标。')
            if not saved.get('storage_identity'):
                save({'storage_identity':self.identity})
        phase = saved.get('phase')
        reconcile = claim.action == 'reconcile'
        if (expected.size <= 0 or not expected.checksum or not expected.content_type):
            if reconcile and phase is None:
                return MediaResult('absent', reason='R2 检查点尚未保存写入意图。')
            return MediaResult('unknown' if reconcile else 'retry', reason='缺少可验证的冻结文件大小或校验和')
        try:
            remote = self.client.head(bucket, key)
        except RemoteError as exc:
            return MediaResult('unknown' if reconcile or phase else 'retry', reason=str(exc))
        if remote is not None:
            if self._fixed_cover(claim, key) and not self._matches(remote, expected, public_url):
                return self._overwrite_cover(claim, save, remote, bucket, key, expected, file, public_url,
                                              attachment_id, reconcile)
            return self._verified(remote, expected, bucket, key, public_url, attachment_id, reconcile, save)
        if reconcile:
            if phase == 'r2_put':
                if (saved.get('put_requested') is not True or saved.get('put_replayed') is True or file is None
                        or (saved.get('size'), saved.get('checksum')) != (expected.size, expected.checksum)):
                    return MediaResult('manual', reason='R2 对象暂不可见。恢复可按相同冻结键和校验值补发一次条件 PUT。'
                                       if saved.get('put_replayed') is not True else
                                       'R2 已补发条件 PUT，后续只读核对冻结对象。')
                try:
                    self.client.put(bucket, key, file, expected, before_write=lambda: save({'put_replayed': True}))
                    remote = self.client.head(bucket, key)
                except (RemoteError, OSError):
                    remote = None
                if remote is not None:
                    return self._verified(remote, expected, bucket, key, public_url, attachment_id, True, save)
                return MediaResult('unknown', reason='R2 条件 PUT 已核对，仍待读回同一冻结对象。')
            return self._reconcile(saved, bucket, key, expected, save, public_url, attachment_id, allow_completion)
        if phase in ('r2_put', 'r2_start', 'r2_complete'):
            return MediaResult('unknown', reason='R2 写入回执待核对，冻结对象键暂不可见')
        if file is None:
            return MediaResult('retry', reason='冻结文件尚不可读')
        part_size = saved.get('part_size', self.part_size)
        if expected.size > MAX_PARTS * part_size:
            return MediaResult('retry', reason='R2 原片超过当前分片大小所能承载的上限')
        try:
            save({'size': expected.size, 'checksum': expected.checksum})
            if phase == 'r2_parts' or expected.size > self.part_size:
                self._multipart(bucket, key, expected, file, saved, save)
            else:
                self.client.put(bucket, key, file, expected, before_write=lambda: save({'phase': 'r2_put'}))
            remote = self.client.head(bucket, key)
        except (RemoteError, OSError) as exc:
            if isinstance(exc, OSError):
                return MediaResult('unknown', reason='R2 上传中断，需核对对象或分片')
            return MediaResult('unknown', reason=str(exc))
        if remote is None:
            return MediaResult('unknown', reason='R2 写入后尚未读回冻结对象')
        return self._verified(remote, expected, bucket, key, public_url, attachment_id, reconcile, save)

    def _verified(self, remote, expected, bucket, key, public_url, attachment_id, reconcile, save):
        if (remote.size != expected.size or remote.checksum != expected.checksum
                or (public_url is not None and remote.content_type != expected.content_type)):
            return MediaResult('unknown', reason='R2 对象与冻结的大小、内容校验和或图片类型不匹配')
        save({'size': remote.size, 'uploaded_bytes': remote.size})
        data = dict(bucket=bucket, object_key=key, size=remote.size, checksum=remote.checksum)
        if self.identity:
            data['storage_identity'] = self.identity
        if public_url is not None:
            status = 'unknown' if reconcile else 'retry'
            try:
                if self.before_public:
                    self.before_public(expected)
                if not self.client.public_matches(public_url, expected):
                    return MediaResult(status, reason='公开图片地址尚未读回匹配的图片')
            except RemoteError as exc:
                return MediaResult(status, reason=str(exc))
            data['url'] = public_url
        if attachment_id is not None:
            data['attachment_id'] = attachment_id
        return MediaResult.success(**data)

    @staticmethod
    def _fixed_cover(claim, key):
        return claim.step.kind == 'image' and key.rsplit('/', 1)[-1] == 'cover.webp'

    @staticmethod
    def _matches(remote, expected, public_url):
        return (remote.size == expected.size and remote.checksum == expected.checksum
                and (public_url is None or remote.content_type == expected.content_type))

    def _overwrite_cover(self, claim, save, remote, bucket, key, expected, file, public_url, attachment_id, reconcile):
        saved = claim.checkpoint
        if not remote.etag:
            return MediaResult('unknown' if reconcile else 'retry', reason='R2 固定封面缺少可比较的对象版本，无法条件覆写')
        if file is None:
            return MediaResult('retry', reason='冻结封面文件尚不可读')
        if reconcile:
            if (saved.get('phase') != 'r2_put' or saved.get('put_requested') is not True
                    or saved.get('put_replayed') is True):
                return MediaResult('unknown', reason='R2 固定封面与冻结内容不一致，等待核对后再覆写')
            if_match = saved.get('if_match')
            if not isinstance(if_match, str) or not if_match:
                return MediaResult('manual', reason='R2 固定封面首次覆写前的对象版本缺失，需人工核对。')
            if remote.etag != if_match:
                return MediaResult('manual', reason='R2 固定封面在首次覆写后已被其他写入更新，需人工核对，不自动覆盖。')
            before_write = lambda: save({'put_replayed': True})
        else:
            if saved.get('phase') in ('r2_put', 'r2_start', 'r2_complete'):
                return MediaResult('unknown', reason='R2 固定封面写入回执待核对')
            if_match = remote.etag
            before_write = lambda: save({'phase': 'r2_put'})
        try:
            save({'size': expected.size, 'checksum': expected.checksum, 'if_match': if_match})
            self.client.put(bucket, key, file, expected, before_write=before_write, if_match=if_match)
            updated = self.client.head(bucket, key)
        except (RemoteError, OSError) as exc:
            return MediaResult('unknown', reason='R2 固定封面覆写中断，需核对对象' if isinstance(exc, OSError)
                               else str(exc))
        if updated is None:
            return MediaResult('unknown', reason='R2 固定封面覆写后尚未读回对象')
        return self._verified(updated, expected, bucket, key, public_url, attachment_id, reconcile, save)

    def _reconcile(self, saved, bucket, key, expected, save, public_url, attachment_id, allow_completion):
        phase, upload_id = saved.get('phase'), saved.get('upload_id')
        try:
            if phase is None:
                return MediaResult('absent', reason='R2 检查点尚未保存写入意图，且冻结对象不可见。')
            if phase == 'r2_start' and not upload_id:
                count = self.client.multipart_candidates(bucket, key)
                return MediaResult('manual', reason=f'R2 创建回执缺失，找到 {count} 个同键候选。需从远端日志核对上传 ID，列表无法证明归属。')
            if phase not in ('r2_parts', 'r2_complete') or not upload_id:
                return MediaResult('unknown', reason='R2 稳定对象键尚无可验证成果，无法确认前次写入结果')
            remote_parts = self.client.parts(bucket, key, upload_id)
            if phase == 'r2_parts':
                return MediaResult('absent', reason='已核对分片上传会话，前次尚未请求完成对象')

            part_size = saved.get('part_size')
            etags = saved.get('etags')
            if (type(part_size) is not int or not MIN_PART_SIZE <= part_size <= 5 * 1024**3
                    or not isinstance(etags, dict) or saved.get('uploaded_bytes') != expected.size):
                return MediaResult('unknown', reason='R2 完成检查点缺少完整的分片大小、进度或 ETag。')
            count = (expected.size + part_size - 1) // part_size
            if (count > MAX_PARTS or len(remote_parts) != count or len(etags) != count
                    or any(remote_parts.get(number) != Part(etags.get(str(number)),
                                                            min(part_size, expected.size - (number - 1) * part_size))
                           for number in range(1, count + 1))):
                return MediaResult('unknown', reason='R2 同一上传会话的分片清单与冻结检查点不一致。')
            if saved.get('complete_replayed'):
                return MediaResult('unknown', reason='已补发过原上传会话的条件完成请求，等待完整对象读回。')
            if not allow_completion:
                return MediaResult('unknown', reason='已核实原上传会话和分片，可通过恢复操作确认补发一次条件完成请求。')
            # 只对同一上传 ID 和完整清单补一次带覆盖前置条件的完成请求。
            save({'complete_replayed': True})
            self.client.finish_multipart(bucket, key, upload_id, {n: part.etag for n, part in remote_parts.items()})
            remote = self.client.head(bucket, key)
            if remote is not None:
                return self._verified(remote, expected, bucket, key, public_url, attachment_id, True, save)
        except RemoteError as exc:
            return MediaResult('unknown', reason=str(exc))
        return MediaResult('unknown', reason='R2 已补发同一上传会话的条件完成请求，仍待对象读回。')

    def _multipart(self, bucket, key, info, file, saved, save):
        part_size = saved.get('part_size', self.part_size)
        count = (info.size + part_size - 1) // part_size
        upload_id = saved.get('upload_id')
        if upload_id:
            remote = self.client.parts(bucket, key, upload_id)
        else:
            save({'phase': 'r2_start', 'part_size': part_size})
            upload_id = self.client.start_multipart(bucket, key, info)
            save({'phase': 'r2_parts', 'upload_id': upload_id})
            remote = {}
        saved_etags = saved.get('etags', {})
        etags = {}
        checksum = sha256()
        for number in range(1, count + 1):
            length = min(part_size, info.size - (number - 1) * part_size)
            chunk = file.read(length)
            if len(chunk) != length:
                raise RemoteError('R2 分片上传时冻结文件不可完整读取')
            checksum.update(chunk)
            index = str(number)
            part = remote.get(number)
            # R2 单个分片的 ETag 可核对该分片的 MD5，完成后的对象 ETag 不可用于整片核验。
            if part and part.size == length and (part.etag == saved_etags.get(index)
                                                 or part.etag.strip('"') == md5(chunk, usedforsecurity=False).hexdigest()):
                etags[index] = part.etag
            else:
                save({})
                etags[index] = self.client.put_part(bucket, key, upload_id, number, chunk)
            saved_etags = {**saved_etags, index: etags[index]}
            save({'etags': saved_etags, 'uploaded_bytes': min(number * part_size, info.size)})
        if checksum.hexdigest() != info.checksum:
            raise RemoteError('冻结文件在分片上传时发生变化')
        save({'phase': 'r2_complete'})
        self.client.finish_multipart(bucket, key, upload_id, {i: etags[str(i)] for i in range(1, count + 1)})
