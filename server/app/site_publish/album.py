"""憋佬仔独立图片相册发布与幂等对账。"""
from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

from ..publish_jobs import StepKey
from ..publish_jobs.service import SITE_PREFLIGHT_CONTRACT, SITE_WRITE_PHASES, request_digest
from ..publish_media import MediaResult
from .draft import DraftOutcomeUnknown, SitePublishInputError, _https, _identifier
from .script import replay_authorized

ALBUM_PUBLISH_PATH = '/api/script/albums/publish'


def album_status(snapshot) -> str:
    return 'published' if snapshot.make_public else 'draft'


def album_body(snapshot) -> dict:
    body = {
        'sourceKey': snapshot.source_key,
        'title': snapshot.title.strip(),
        'description': snapshot.description.strip() or None,
        'images': [image.object_key for image in snapshot.images],
        'coverIndex': snapshot.cover_index,
        'personIds': list(snapshot.person_ids),
        'forceNoindex': bool(snapshot.force_noindex),
        'status': album_status(snapshot),
    }
    if snapshot.make_public and snapshot.published_at:
        body['publishedAt'] = snapshot.published_at
    return body


def _encoded_key(key: str) -> str:
    return '/'.join(quote(part, safe='') for part in key.split('/'))


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


class AlbumPublication:
    def __init__(self, site, jobs, files=None):
        self.site = site
        self.jobs = jobs
        self.files = files

    def _source_path(self, snapshot):
        return '/api/script/albums/' + quote(snapshot.source_key, safe='')

    def _read_source(self, snapshot):
        row = self.site._read(self._source_path(snapshot), absent=frozenset({(404, 'album not found')}))
        if row is None:
            return None
        if not isinstance(row, dict) or row.get('sourceKey') != snapshot.source_key:
            raise DraftOutcomeUnknown('站点相册来源键不匹配。')
        _identifier(row.get('id'))
        return row

    def _detail(self, album_id):
        return self.site._read('/api/album/' + quote(album_id, safe=''), script=False)

    def _preflight(self, snapshot, claim=None):
        try:
            row = self._read_source(snapshot)
        except DraftOutcomeUnknown as exc:
            return MediaResult('retry', reason=str(exc))
        if row is None:
            return MediaResult.success(disposition='absent', read_contract=SITE_PREFLIGHT_CONTRACT)
        if row.get('status') not in ('published', 'draft', 'scheduled'):
            return MediaResult.success(disposition='conflict', read_contract=SITE_PREFLIGHT_CONTRACT)
        return MediaResult.success(disposition='managed_album', read_contract=SITE_PREFLIGHT_CONTRACT,
                                   site_work_id=_identifier(row.get('id')), album_status=row.get('status'),
                                   image_count=row.get('imageCount'))

    def _readiness(self, snapshot):
        try:
            row = self._read_source(snapshot)
        except DraftOutcomeUnknown as exc:
            return MediaResult('retry', reason=str(exc))
        proof = {'ready': True, 'draft_version': snapshot.key.version}
        if row is not None:
            proof['site_work_id'] = _identifier(row.get('id'))
        return MediaResult.success(**proof)

    def _publish_result(self, snapshot, result):
        if (not isinstance(result, dict) or result.get('sourceKey') != snapshot.source_key
                or result.get('status') != album_status(snapshot) or result.get('imageCount') != len(snapshot.images)):
            raise DraftOutcomeUnknown('站点相册发布回执与冻结版本不一致。')
        return _identifier(result.get('id'))

    def _verify_detail(self, snapshot, detail, album_id):
        if not isinstance(detail, dict) or detail.get('kind') != 'album' or detail.get('id') != album_id:
            raise DraftOutcomeUnknown('站点相册详情与发布回执不一致。')
        expected_description = snapshot.description.strip() or None
        images = detail.get('images')
        if (detail.get('title') != snapshot.title.strip() or detail.get('description') != expected_description
                or detail.get('imageCount') != len(snapshot.images)
                or detail.get('forceNoindex') is not bool(snapshot.force_noindex)
                or not isinstance(images, list) or len(images) != len(snapshot.images)):
            raise DraftOutcomeUnknown('站点相册标题、简介、索引或图片数量与冻结版本不符。')
        keys = [image.object_key for image in snapshot.images]
        for saved, key in zip(images, keys, strict=True):
            if not isinstance(saved, dict) or saved.get('objectKey') != key:
                raise DraftOutcomeUnknown('站点相册图片对象键或顺序与冻结版本不符。')
            url = saved.get('url')
            if not isinstance(url, str) or not url or not urlsplit(url).path.endswith('/' + _encoded_key(key)):
                raise DraftOutcomeUnknown('站点相册图片地址与对象键不符。')
        cover_url = detail.get('coverUrl')
        if (not isinstance(cover_url, str) or not cover_url
                or not urlsplit(cover_url).path.endswith('/' + _encoded_key(keys[snapshot.cover_index]))):
            raise DraftOutcomeUnknown('站点相册封面与封面索引不符。')
        people = detail.get('people')
        if not isinstance(people, list):
            raise DraftOutcomeUnknown('站点相册缺少博主信息。')
        returned = {str(person.get('id')) for person in people if isinstance(person, dict)}
        if returned != set(snapshot.person_ids):
            raise DraftOutcomeUnknown('站点相册博主集合与冻结版本不符。')
        if snapshot.published_at:
            planned = _parse_time(snapshot.published_at)
            actual = _parse_time(detail.get('publishedAt'))
            if planned is None or actual is None or actual != planned:
                raise DraftOutcomeUnknown('站点相册定时公开时间与冻结版本不符。')

    def _published(self, snapshot, album_id, *, reconcile=False, preflight_disposition=None):
        row = self._read_source(snapshot)
        if (row is None or _identifier(row.get('id')) != album_id or row.get('status') != album_status(snapshot)
                or row.get('imageCount') != len(snapshot.images)):
            raise DraftOutcomeUnknown('站点相册来源、状态或图片数量与冻结版本不符。')
        if not snapshot.make_public:
            if reconcile and preflight_disposition != 'absent':
                # 此前已有同来源相册时，草稿脚本记录无法证明新版内容已写入，保持待对账。
                raise DraftOutcomeUnknown('此前已有同来源相册，草稿写入无法证明新版内容已写入，保持待对账。')
            return MediaResult.success(published=False, draft_version=snapshot.key.version, album_id=album_id,
                                       site_work_id=album_id)
        planned = _parse_time(snapshot.published_at) if snapshot.published_at else None
        returned = _parse_time(row.get('publishedAt'))
        if snapshot.published_at is not None and (planned is None or returned is None or returned != planned):
            raise DraftOutcomeUnknown('站点相册定时公开时间与冻结版本不符。')
        if returned is not None and returned > datetime.now(UTC):
            # 定时公开尚未到期时公开详情接口不可读；脚本接口已核对来源键、ID、图片数与计划时间。
            if planned is None:
                raise DraftOutcomeUnknown('站点相册定时公开时间与冻结版本不符。')
            if reconcile and preflight_disposition != 'absent':
                # 此前已有同来源相册时，未来排期无法证明新版内容已经写入，不能把旧排期当新版成功。
                raise DraftOutcomeUnknown('此前已有同来源相册，定时公开无法证明新版内容已写入，保持待对账。')
        else:
            self._verify_detail(snapshot, self._detail(album_id), album_id)
        url = self.site.origin + '/album/' + quote(album_id, safe='')
        _https(url)
        return MediaResult.success(published=True, draft_version=snapshot.key.version, album_id=album_id,
                                   site_work_id=album_id, url=url)

    def _write(self, snapshot, claim, save):
        body = album_body(snapshot)
        digest = request_digest(snapshot, claim.step, body)
        before = lambda: save({'phase': SITE_WRITE_PHASES['publish'], 'request_digest': digest})
        result = self.site._write(ALBUM_PUBLISH_PATH, 'POST', body, before)
        album_id = self._publish_result(snapshot, result)
        return self._published(snapshot, album_id)

    def _reconcile(self, snapshot, claim, save, body, digest, receipts):
        phase = claim.checkpoint.get('phase') == SITE_WRITE_PHASES['publish']
        recorded = claim.checkpoint.get('request_digest')
        if snapshot.make_public and recorded != digest:
            # 升级前历史公开相册的请求体不含 status；摘要完全匹配旧格式时按旧请求体重放。
            legacy = {key: value for key, value in body.items() if key != 'status'}
            legacy_digest = request_digest(snapshot, claim.step, legacy)
            if recorded == legacy_digest:
                body, digest = legacy, legacy_digest
        replayable = (phase and claim.checkpoint.get('request_digest') == digest
                      and replay_authorized(claim))
        if replayable:
            try:
                result = self.site._write(
                    ALBUM_PUBLISH_PATH, 'POST', body,
                    lambda: save({'site_replayed': True, 'request_digest': digest}))
                return self._published(snapshot, self._publish_result(snapshot, result))
            except DraftOutcomeUnknown as exc:
                return MediaResult('unknown', reason=str(exc))
        try:
            row = self._read_source(snapshot)
        except DraftOutcomeUnknown as exc:
            return MediaResult('unknown', reason=str(exc))
        if row is None:
            if not phase:
                return MediaResult('absent', reason='站点请求尚未派发且相册不存在。')
            return MediaResult('unknown', reason='站点暂未返回该相册，稍后继续对账。')
        try:
            preflight = receipts.get(StepKey(kind='site_preflight'))
            disposition = preflight.data.get('disposition') if preflight is not None else None
            return self._published(snapshot, _identifier(row.get('id')), reconcile=True,
                                   preflight_disposition=disposition)
        except DraftOutcomeUnknown as exc:
            return MediaResult('unknown', reason=str(exc))

    def run(self, snapshot, claim, receipts, save):
        kind = claim.step.kind
        if kind == 'site_preflight':
            return self._preflight(snapshot, claim)
        if kind == 'site_ready':
            return self._readiness(snapshot)
        if kind != 'publish':
            raise SitePublishInputError('相册发布没有该步骤。')
        body = album_body(snapshot)
        digest = request_digest(snapshot, claim.step, body)
        if claim.action == 'reconcile':
            return self._reconcile(snapshot, claim, save, body, digest, receipts)
        return self._write(snapshot, claim, save)
