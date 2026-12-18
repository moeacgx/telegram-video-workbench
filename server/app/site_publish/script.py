"""憋佬仔托管发布接口及只读对账。"""
from __future__ import annotations

import json
from http.client import HTTPException
from urllib.parse import quote
from urllib.request import Request

from ..publish_jobs import Receipt, StepKey
from ..publish_jobs.service import (
    SITE_PREFLIGHT_CONTRACT, SITE_WRITE_PHASES, download_registration, publication_evidence, request_digest, site_request_digest,
)
from ..publish_media import MediaResult
from ..site_metadata import SITE_USER_AGENT
from .draft import (
    DraftImageProof, DraftOutcomeUnknown, SiteCapabilities, SiteImage, SitePublishInputError, SiteWriteRejected,
    _https, _identifier, _send, response_data, response_envelope, site_version, write_data,
)

DRAFT_BLOCKER = '目标站点尚无托管密钥、条件草稿及有序图片查回的部署验证证据。'
DOWNLOAD_BLOCKER = '目标站点尚无逐集下载登记、查回和私有 R2 原片核验的部署验证证据。'
PUBLICATION_BLOCKER = '目标站点尚无下载目录、Bunny 播放、就绪及事务公开的部署验证证据。'


class SiteReadRejected(DraftOutcomeUnknown):
    pass


def replay_authorized(claim):
    return (claim.checkpoint.get('site_replay_requested') is True and claim.checkpoint.get('site_replayed') is not True
            and site_request_digest(claim.checkpoint.get('request_digest')))


def original_body(snapshot, registration):
    # 站端 Zod 能读到 int64，但实际签名 HEAD 使用 JavaScript 安全整数。
    if registration.file_size_bytes >= 2**53 or len(registration.object_key.encode()) > 1024:
        raise SitePublishInputError('冻结原片大小或对象键超出站点合同限制。')
    return {'draftVersion': snapshot.key.version, 'siteVideoId': registration.site_work_id,
            'siteEpisodeId': registration.site_episode_id, 'bucket': registration.bucket,
            'objectKey': registration.object_key, 'fileSizeBytes': str(registration.file_size_bytes),
            'sha256': registration.checksum}


def _require(condition, message):
    if not condition:
        raise DraftOutcomeUnknown(message)


def expected_images(snapshot, receipts):
    return tuple((image.step_subject, 'url', image.url) if image.mode == 'r2' else (
        image.step_subject, 'sha256', receipts[StepKey(kind='image', subject=image.step_subject)].data['checksum'])
        for image in (snapshot.cover, *snapshot.gallery))


class ScriptSiteActions:
    def __init__(self, origin: str, token: str, *, transport=_send, capabilities=SiteCapabilities()):
        self.origin = origin.removesuffix('/')
        self.token = token
        self.transport = transport
        self.capabilities = capabilities
        self.draft_enabled = capabilities.draft
        self.download_enabled = capabilities.download_registration
        self.publication_enabled = capabilities.publication
        self.owner_key_id = capabilities.owner_key_id

    def _request(self, path, *, script=True, method='GET', payload=None):
        headers = {'Accept': 'application/json', 'Cache-Control': 'no-cache', 'User-Agent': SITE_USER_AGENT}
        if script:
            headers['X-Script-Token'] = self.token
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        return Request(self.origin + path, data=body, headers=headers, method=method)

    def _read(self, path: str, *, script: bool = True, absent: frozenset[tuple[int, str]] = frozenset()) -> dict | None:
        try:
            response = self.transport(self._request(path, script=script))
        except (OSError, HTTPException):
            raise DraftOutcomeUnknown('站点读回请求失败。') from None
        if any(status == response.status for status, _ in absent):
            envelope = response_envelope(response)
            if (isinstance(envelope.get('message'), str) and (response.status, envelope['message']) in absent
                    and envelope == {'code': {404: -1003, 409: -1002}[response.status],
                                     'data': None, 'message': envelope['message']}):
                return None
        if response.status in (403, 409):
            raise SiteReadRejected(f'站点读回返回 HTTP {response.status}。')
        return response_data(response)

    def _write(self, path, method, payload, before_write):
        return write_data(self.transport, self._request(path, method=method, payload=payload), before_write)

    @staticmethod
    def _source_path(snapshot):
        return '/api/script/videos/' + quote(snapshot.source_key, safe='')

    def _source(self, snapshot):
        row = self._read(self._source_path(snapshot), absent=frozenset({(404, 'video not found')}))
        _require(row is None or row.get('sourceKey') == snapshot.source_key, '站点读回的来源键不匹配。')
        return row

    def preflight(self, snapshot):
        if not self.draft_enabled:
            return MediaResult('retry', reason=DRAFT_BLOCKER)

        def verified(disposition, **proof):
            return MediaResult.success(disposition=disposition, read_contract=SITE_PREFLIGHT_CONTRACT, **proof)

        try:
            row = self._source(snapshot)
            if row is None:
                return verified('absent')
            owned = row.get('ownedByCaller') is True and row.get('sourceName') == 'telegram-video-workbench'
            version = row.get('draftVersion')
            status = row.get('status')
            if status in ('published', 'scheduled'):
                if owned and status == 'published' and site_version(version):
                    return verified('published', site_work_id=_identifier(row.get('id')), draft_version=version)
                return verified('published')
            if not owned or status != 'draft' or not site_version(version):
                return verified('conflict')
            if version > snapshot.key.version:
                return verified('conflict', site_work_id=_identifier(row.get('id')), draft_version=version)
            rows = row.get('episodes')
            _require(isinstance(rows, list) and all(isinstance(ep, dict) and
                     isinstance(ep.get('sourceEpisodeKey'), str) and ep.get('scriptManaged') is True and
                     ep.get('autoGeneratedRoot') is False and ep.get('status') == 'draft' for ep in rows),
                     '上一版的稳定分集绑定无法核验。')
            bindings = {ep['sourceEpisodeKey']: _identifier(ep.get('id')) for ep in rows}
            _require(len(bindings) == len(rows) == len(set(bindings.values())), '上一版的稳定分集绑定有重复。')
            return verified('managed_draft', site_work_id=_identifier(row.get('id')), draft_version=version, episode_ids=bindings)
        except SiteReadRejected:
            return verified('conflict')
        except DraftOutcomeUnknown as exc:
            return MediaResult('retry', reason=str(exc))

    def _verify_work(self, snapshot, receipts, row, status):
        _require(row is not None and row.get('ownedByCaller') is True and row.get('status') == status and
                 row.get('sourceKey') == snapshot.source_key and row.get('sourceName') == 'telegram-video-workbench' and
                 site_version(row.get('draftVersion')) and row['draftVersion'] == snapshot.key.version,
                 '站点未证实同一托管密钥和冻结版本下的作品状态。')
        work_id = _identifier(row.get('id'))
        metadata = snapshot.site_metadata
        price = row.get('price')
        _require(row.get('title') == snapshot.title.strip() and (row.get('description') or '') == snapshot.note.strip() and
                 row.get('permission') == snapshot.permission and not isinstance(price, bool) and price == metadata.get('price') and
                 'sourceUpdatedOn' in row and row['sourceUpdatedOn'] == (snapshot.source_updated_on.isoformat()
                                                                        if snapshot.source_updated_on else None),
                 '站点作品字段与冻结版本不符。')
        for field, ids in metadata.items():
            if field == 'auxiliary':
                actual = row.get(field)
                _require(isinstance(actual, dict) and all(isinstance(actual.get(key, []), list) and
                         sorted(actual.get(key, [])) == sorted(set(values)) for key, values in ids.items()), '站点附属元数据不符。')
            elif field.endswith('Ids'):
                _require(isinstance(row.get(field), list) and set(row[field]) == set(ids), '站点元数据 ID 不符。')

        rows = row.get('episodes')
        _require(isinstance(rows, list) and len(rows) == len(snapshot.episodes), '站点分集数量与冻结版本不符。')
        bindings = {}
        for episode, saved in zip(snapshot.episodes, rows, strict=True):
            subject = str(episode.episode_id)
            bunny = receipts[StepKey(kind='bunny_ready', subject=subject)].data['video_id']
            _require(isinstance(saved, dict) and saved.get('sourceEpisodeKey') == subject and saved.get('episodeNumber') == episode.number and
                     type(saved.get('episodeNumber')) is int and saved.get('title') == episode.title.strip() and
                     saved.get('bunnyVideoId') == bunny and saved.get('status') == status and
                     saved.get('scriptManaged') is True and saved.get('autoGeneratedRoot') is False,
                     '站点分集身份、集序或 Bunny 视频与冻结版本不符。')
            bindings[subject] = _identifier(saved.get('id'))
        _require(len(set(bindings.values())) == len(bindings), '站点分集 ID 重复。')

        expected = expected_images(snapshot, receipts)
        images = row.get('images')
        _require(isinstance(images, list) and len(images) == len(expected), '站点图片数与冻结版本不符。')
        proof = []
        for saved, (_, kind, value) in zip(images, expected, strict=True):
            _require(isinstance(saved, dict) and saved.get('kind') == kind and saved.get('value') == value,
                     '站点图片内容标识或顺序与冻结版本不符。')
            url = saved.get('url')
            _require(isinstance(url, str) and 0 < len(url) <= 2048 and self._valid_image_url(url) and
                     (kind != 'url' or url == value), '站点图片存储地址无法核验。')
            proof.append(SiteImage(kind=kind, value=value, url=url))
        _require(row.get('coverUrl') == proof[0].url and row.get('screenshots') == [img.url for img in proof[1:]],
                 '站点存储地址与海报或有序图集不符。')
        return bindings, DraftImageProof(source_key=snapshot.source_key, site_work_id=work_id,
                                         draft_version=snapshot.key.version, images=tuple(proof))

    @staticmethod
    def _valid_image_url(url):
        if any(c.isspace() or ord(c) < 32 for c in url) or '\\' in url:
            return False
        if url.startswith('/') and not url.startswith('//'):
            return True
        try:
            _https(url)
            return True
        except SitePublishInputError:
            return False

    def draft_readback(self, snapshot, receipts):
        row = self._source(snapshot)
        return None if row is None else self._verify_work(snapshot, receipts, row, 'draft')

    def _original_path(self, snapshot, registration):
        return f'{self._source_path(snapshot)}/episodes/{registration.episode_id}/download-resources/original'

    def _original_readback(self, snapshot, registration):
        return self._read(self._original_path(snapshot, registration), absent=frozenset({
            (404, 'workbench original is not registered'), (409, 'workbench original belongs to an earlier draft version'),
        }))

    def _original_receipt(self, snapshot, registration, row):
        body = original_body(snapshot, registration)
        _require(row is not None and all(row.get(key) == value for key, value in body.items()) and
                 site_version(row.get('draftVersion')) and site_version(row.get('revision')) and
                 row.get('permission') == snapshot.permission and row.get('resourceKey') == 'original' and
                 row.get('sourceEpisodeKey') == str(registration.episode_id), '站点原片回执与冻结版本或对象证据不符。')
        return MediaResult.success(site_work_id=registration.site_work_id, site_episode_id=registration.site_episode_id,
                                   source_episode_key=str(registration.episode_id), bucket=registration.bucket,
                                   object_key=registration.object_key, size=int(row['fileSizeBytes']), checksum=registration.checksum,
                                   permission=snapshot.permission, resource_key='original', resource_id=_identifier(row.get('resourceId')),
                                   revision=row['revision'], draft_version=snapshot.key.version)

    def download(self, snapshot, registration, receipts, *, before_write):
        if not self.download_enabled:
            return MediaResult('retry', reason=DOWNLOAD_BLOCKER)
        draft = receipts[StepKey(kind='site_draft')].data
        if draft.get('draft_version') != snapshot.key.version:
            return MediaResult('retry', reason='此历史草稿缺少站点版本证明，请保存并确认新版本。')
        path = self._original_path(snapshot, registration)
        row = self._write(path, 'PUT', original_body(snapshot, registration), before_write)
        return self._original_receipt(snapshot, registration, row)

    def _work_proof(self, snapshot, receipts, row, status):
        bindings, proof = self._verify_work(snapshot, receipts, row, status)
        draft = receipts[StepKey(kind='site_draft')].data
        _require(proof.site_work_id == draft['site_work_id'] and bindings == draft['episode_ids'] and
                 [image.model_dump() for image in proof.images] == draft['image_proof'],
                 '站点作品、分集或图片读回与已保存的草稿回执不符。')
        return proof

    def readiness(self, snapshot, receipts, *, before_write=lambda: None):
        if not (self.download_enabled and self.publication_enabled):
            return MediaResult('retry', reason=PUBLICATION_BLOCKER)
        try:
            payload = publication_evidence(snapshot, receipts)
            row = self._write(self._source_path(snapshot) + '/readiness', 'POST', payload, before_write)
            self._work_proof(snapshot, receipts, row, 'draft')
            _require(row.get('ready') is True and row.get('published') is False, '站点未证实草稿已就绪。')
        except (DraftOutcomeUnknown, ValueError, KeyError, TypeError) as exc:
            return MediaResult('retry', reason=str(exc) if isinstance(exc, (DraftOutcomeUnknown, SitePublishInputError))
                               else '缺少本版草稿或逐集原片证据。')
        return MediaResult.success(site_work_id=payload['siteVideoId'], ready=True, draft_version=snapshot.key.version)

    def publish(self, snapshot, payload, receipts, *, before_write):
        if not self.publication_enabled:
            return MediaResult('retry', reason=PUBLICATION_BLOCKER)
        _require(payload == publication_evidence(snapshot, receipts), '事务公开的请求证据与冻结回执不符。')
        row = self._write(self._source_path(snapshot) + '/publish', 'POST', payload, before_write)
        proof = self._work_proof(snapshot, receipts, row, 'published')
        _require(row.get('ready') is True and row.get('published') is True and type(row.get('replayed')) is bool,
                 '站点未返回可验证的事务公开结果。')
        return self._visitor_readback(snapshot, receipts, proof)

    def fence_write(self, snapshot, identity, *, before_write) -> MediaResult | None:
        if not self.capabilities.write_fence:
            return MediaResult('manual', reason='该部署尚未验证站点写入屏障。')
        try:
            proof = self._write(self._source_path(snapshot) + '/write-fence', 'POST', identity, before_write)
            _require(proof.get('sourceKey') == snapshot.source_key and proof.get('ownedByCaller') is True and
                     json.dumps(proof.get('identity'), sort_keys=True) == json.dumps(identity, sort_keys=True),
                     '站点事务屏障的所有权、版本或派发身份不匹配。')
            owner = _identifier(proof.get('ownerKeyId'))
            _require(not (identity['ownerKeyId'] or self.owner_key_id) or
                     all(owner == expected_owner for expected_owner in (identity['ownerKeyId'], self.owner_key_id)
                         if expected_owner), '站点事务屏障不属于冻结的托管密钥。')
            if proof.get('outcome') == 'readback_required':
                return None
            _require(proof.get('outcome') == 'fenced', '站点未证实写入已关闭。')
            return MediaResult('fenced', Receipt(data={'identity': identity, 'outcome': 'fenced',
                                                       'owner_key_id': owner, 'source_key': snapshot.source_key}),
                               '站端已持久关闭本版对应写入。可保存并确认新版本。')
        except (DraftOutcomeUnknown, SiteWriteRejected) as exc:
            return MediaResult('manual', reason=f'关闭站点写入仍待核对。{exc}')

    def reconcile(self, snapshot, claim, receipts, *, before_replay=lambda _: None):
        phase = SITE_WRITE_PHASES[claim.step.kind]
        try:
            draft = receipts[StepKey(kind='site_draft')].data
            row = self._source(snapshot)
            if (claim.checkpoint.get('phase') == phase and site_version(draft.get('draft_version'))
                    and draft['draft_version'] == snapshot.key.version
                    and self.superseded_on_site(snapshot, row, draft['site_work_id'])):
                return MediaResult('obsolete', Receipt(data={'site_work_id': _identifier(row['id']),
                                                             'draft_version': row['draftVersion']}),
                                   '同一托管作品已进入更高的站点版本，旧请求无法再提交。')
            if claim.step.kind == 'download':
                registration = download_registration(snapshot, claim.step.subject, receipts)
                _require(row is not None and row.get('ownedByCaller') is True and
                         row.get('sourceName') == 'telegram-video-workbench' and row.get('id') == registration.site_work_id
                         and site_version(row.get('draftVersion')) and row['draftVersion'] == snapshot.key.version,
                         '站点未证实逐集原片属于同一托管作品和冻结版本。')
                original = self._original_readback(snapshot, registration)
                if original is not None:
                    return self._original_receipt(snapshot, registration, original)
                self._work_proof(snapshot, receipts, row, 'draft')
                body = original_body(snapshot, registration)
                write = lambda fence: self.download(snapshot, registration, receipts, before_write=fence)
            else:
                if row is not None and row.get('status') == 'published':
                    return self._public_readback(snapshot, receipts, row)
                self._work_proof(snapshot, receipts, row, 'draft')
                body = publication_evidence(snapshot, receipts)
                self._verify_originals(snapshot, receipts)
                write = lambda fence: self.publish(snapshot, body, receipts, before_write=fence)
            digest = request_digest(snapshot, claim.step, body)
            if (claim.checkpoint.get('phase') == phase and claim.checkpoint.get('request_digest') == digest
                    and claim.checkpoint.get('site_fence_requested') is not True and replay_authorized(claim)):
                return write(lambda: before_replay(digest))
            return MediaResult('manual', reason='站点仍处于原写入条件。可通过恢复核对同一请求，条件重放最多一次。'
                               if claim.checkpoint.get('request_digest') == digest
                               and claim.checkpoint.get('site_replayed') is not True
                               else '站点暂无可验证结果。可继续查回，或明确请求站端关闭本版对应写入。')
        except SiteWriteRejected as exc:
            return MediaResult('unknown', reason=f'站点拒绝本次条件重放，前次写入仍待核对。{exc}')
        except (KeyError, TypeError):
            return MediaResult('unknown', reason='缺少冻结版本的站点、图片或下载回执。')
        except (DraftOutcomeUnknown, ValueError) as exc:
            return MediaResult('unknown', reason=str(exc))

    @staticmethod
    def superseded_on_site(snapshot, row, expected_id):
        return (row is not None and row.get('ownedByCaller') is True and row.get('sourceKey') == snapshot.source_key
                and row.get('sourceName') == 'telegram-video-workbench' and row.get('status') in ('draft', 'published')
                and site_version(row.get('draftVersion')) and row['draftVersion'] > snapshot.key.version
                and (expected_id is None or row.get('id') == expected_id))

    def _public_readback(self, snapshot, receipts, row):
        payload = publication_evidence(snapshot, receipts)
        ready = receipts[StepKey(kind='site_ready')].data
        _require(ready.get('ready') is True and ready.get('site_work_id') == payload['siteVideoId'] and
                 ready.get('draft_version') == snapshot.key.version, '冻结版本缺少匹配的站点就绪回执。')
        proof = self._work_proof(snapshot, receipts, row, 'published')
        self._verify_originals(snapshot, receipts)
        return self._visitor_readback(snapshot, receipts, proof)

    def _verify_originals(self, snapshot, receipts):
        for episode in snapshot.episodes:
            subject = str(episode.episode_id)
            registration = download_registration(snapshot, subject, receipts)
            current = self._original_receipt(snapshot, registration, self._original_readback(snapshot, registration))
            _require(current.receipt == receipts[StepKey(kind='download', subject=subject)], '已登记原片修订与公开前回执不符。')

    def _visitor_readback(self, snapshot, receipts, proof):
        work_path = quote(proof.site_work_id, safe='')
        detail = self._read('/api/video/' + work_path, script=False)
        ids = receipts[StepKey(kind='site_draft')].data['episode_ids']
        catalog = detail.get('episodes') if detail else None
        _require(detail and detail.get('id') == proof.site_work_id and detail.get('status') == 'published' and
                 detail.get('title') == snapshot.title.strip() and detail.get('permission') == snapshot.permission and
                 (detail.get('description') or '') == snapshot.note.strip() and detail.get('coverUrl') == proof.images[0].url and
                 detail.get('screenshots') == [image.url for image in proof.images[1:]] and isinstance(catalog, list) and
                 len(catalog) == len(snapshot.episodes) and
                 all(isinstance(row, dict) and type(row.get('episodeNumber')) is int for row in catalog) and
                 {row['episodeNumber']: row.get('id') for row in catalog} ==
                 {ep.number: ids[str(ep.episode_id)] for ep in snapshot.episodes}, '访客详情未证实冻结作品、图片顺序和分集已公开。')
        url = self.origin + '/video/' + work_path
        _https(url)
        return MediaResult.success(site_work_id=proof.site_work_id, published=True, url=url, draft_version=snapshot.key.version)
