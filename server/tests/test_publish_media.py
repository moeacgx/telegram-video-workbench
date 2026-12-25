import json
from email.message import Message
from hashlib import md5, sha256
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest

from app.drafts import Draft, Route, attachment_url
from app.publish_jobs import Claim, JobService, Original, Receipt, Settings, StepKey
from app.publish_media import BunnyStreamMediaClient, BunnyVideo, ObjectInfo, Part, PublishMedia, RemoteError, S3R2Client
from tests.test_publish_jobs_flow import JsonStore, use


def uid(number):
    return UUID(int=number)


def digest(data):
    return sha256(data).hexdigest()


PNG = b'\x89PNG\r\n\x1a\ncover'
JPEG = b'\xff\xd8\xffshot'


class FakeBunny:
    def __init__(self):
        self.videos = {}
        self.routes = []
        self.uploads = {}
        self.write_offsets = []
        self.fail_create = None
        self.lose_patch = False
        self.drop_patch = False

    def get_video(self, library, video_id):
        return self.videos.get(video_id)

    def find_videos(self, library, collection, title):
        return [v for v in self.videos.values() if (v.library, v.collection_id, v.title) == (library, collection, title)]

    def create_video(self, library, collection, title):
        video = BunnyVideo(str(uuid4()), library, collection, title, 0)
        self.routes.append((library, collection, title))
        if self.fail_create != 'absent':
            self.videos[video.video_id] = video
        if self.fail_create:
            raise RemoteError('创建回执丢失')
        return video

    def new_upload(self, library, video_id, size):
        url = f'https://video.bunnycdn.com/tusupload/{video_id}'
        self.uploads[url] = bytearray()
        return url

    def upload_offset(self, library, video_id, url, size):
        return len(self.uploads[url])

    def upload_chunk(self, library, video_id, url, offset, chunk):
        self.write_offsets.append((video_id, offset))
        assert len(self.uploads[url]) == offset
        if self.drop_patch:
            raise RemoteError('末块结果不可见')
        self.uploads[url].extend(chunk)
        if self.lose_patch:
            self.lose_patch = False
            raise RemoteError('分块回执丢失')
        return len(self.uploads[url])


class FakeR2:
    def __init__(self):
        self.objects = {}
        self.writes = []
        self.probes = []
        self.public = {}
        self.lose_put = False

    def head(self, bucket, key):
        return self.objects.get((bucket, key))

    def put(self, bucket, key, file, info, *, before_write=lambda: None, if_match=None):
        assert digest(file.read()) == info.checksum
        before_write()
        current = self.objects.get((bucket, key))
        if if_match is None:
            assert current is None
            etag = f'"{len(self.writes) + 1}"'
        else:
            assert current is not None and current.etag == if_match
            etag = f'"{len(self.writes) + 1}"'
        self.writes.append((bucket, key))
        self.objects[bucket, key] = ObjectInfo(info.size, info.checksum, info.content_type, etag)
        if self.lose_put:
            raise RemoteError('对象写入回执丢失')

    def public_matches(self, url, info):
        self.probes.append(url)
        return self.public.get(url) == info


class FakeMultipartR2(FakeR2):
    def __init__(self):
        super().__init__()
        self.uploads = {}
        self.part_writes = []
        self.completions = []
        self.lose_part = None
        self.lose_finish = None

    def start_multipart(self, bucket, key, info):
        assert (bucket, key) not in self.uploads
        self.uploads[bucket, key] = (info, {})
        return '上传-1'

    def parts(self, bucket, key, upload_id):
        assert upload_id == '上传-1'
        return self.uploads[bucket, key][1].copy()

    def multipart_candidates(self, bucket, key):
        return int((bucket, key) in self.uploads)

    def put_part(self, bucket, key, upload_id, number, chunk):
        self.part_writes.append(number)
        etag = '"' + md5(chunk, usedforsecurity=False).hexdigest() + '"'
        self.uploads[bucket, key][1][number] = Part(etag, len(chunk))
        if number == self.lose_part:
            self.lose_part = None
            raise RemoteError('分片回执丢失')
        return etag

    def finish_multipart(self, bucket, key, upload_id, parts):
        self.completions.append(upload_id)
        info, stored = self.uploads[bucket, key]
        assert parts == {number: part.etag for number, part in stored.items()}
        if self.lose_finish != 'absent':
            self.objects[bucket, key] = info
        if self.lose_finish:
            raise RemoteError('分片完成回执丢失')


@pytest.fixture
def job():
    draft = Draft.model_validate(dict(
        id=uid(700), title='冬日外景合集', permission='公开', bunnyPersonId='42', fixedGalleryOrder=True,
        episodes=[dict(id=uid(n), asset=f'asset-{n}', title=f'第 {n} 集') for n in (3, 1, 2)],
        cover=dict(name='海报', image=attachment_url(uid(500), 'image/png')),
        frames=[dict(id=uid(43), episode=uid(3), asset='asset-3', ms=100,
                     image=attachment_url(uid(503), 'image/jpeg'))],
    ))
    originals = {e.asset: Original(ref=e.asset, version='immutable-v1') for e in draft.episodes}
    settings = Settings(download_bucket='originals', bunny_library='24', bunny_collections={'42': str(uid(42))},
                        image_bucket='images', image_domain='img.example.test',
                        shots=Route(mode='r2', directory='work', path='unused'))
    store = JsonStore()
    queue = JobService(store, store)
    snapshot = queue.confirm('example', 1, draft, originals, settings)
    use(queue, snapshot.key, 'site_preflight', disposition='absent')
    return queue, snapshot, draft, originals, settings


def claim_for(snapshot, kind, subject, action='execute', checkpoint=None):
    return Claim(key=snapshot.key, step=StepKey(kind=kind, subject=str(subject)), token=uuid4(),
                 action=action, checkpoint=checkpoint or {})


def test_three_episodes_use_frozen_order_routes_and_original_keys(job):
    queue, snapshot, draft, originals, settings = job
    bunny, r2 = FakeBunny(), FakeR2()
    media = PublishMedia(bunny, r2)
    receipts = {}
    for e in snapshot.episodes:
        asset = e.asset_id.encode()
        source = Receipt(data=dict(source_version=e.original.version, size=len(asset), checksum=digest(asset), duration_ms=1000))
        queue.complete(queue.claim(snapshot.key, StepKey(kind='source', subject=str(e.episode_id))), source)
        for kind in ('r2_original', 'bunny_upload'):
            claim = queue.claim(snapshot.key, StepKey(kind=kind, subject=str(e.episode_id)))
            result = media.run(snapshot, claim, lambda data: queue.checkpoint(claim, data), file=BytesIO(asset),
                               source_receipt=source)
            assert result.status == 'succeeded'
            queue.complete(claim, result.receipt)
        receipts[e.episode_id] = result.receipt
        video_id = result.receipt.data['video_id']
        video = bunny.videos[video_id]
        ready = queue.claim(snapshot.key, StepKey(kind='bunny_ready', subject=str(e.episode_id)))
        assert media.run(snapshot, ready, lambda data: queue.checkpoint(ready, data), upload_receipt=result.receipt).status == 'retry'
        bunny.videos[video_id] = BunnyVideo(video_id, video.library, video.collection_id, video.title, 4, 100)
        ready_result = media.run(snapshot, ready, lambda data: queue.checkpoint(ready, data), upload_receipt=result.receipt)
        queue.complete(ready, ready_result.receipt)

    assert [e.episode_id for e in snapshot.episodes] == [uid(3), uid(1), uid(2)]
    assert r2.writes == [('originals', e.object_key) for e in snapshot.episodes]
    assert [r[:2] for r in bunny.routes] == [('24', str(uid(42)))] * 3
    assert len(set(bunny.routes)) == 3
    draft.episodes.reverse()
    draft.episodes[0].title = '修改标题'
    reordered = queue.confirm('example', 2, draft, originals, settings)
    for e in reordered.episodes:
        claim = claim_for(reordered, 'bunny_upload', e.episode_id)
        result = media.run(reordered, claim, lambda _: None, file=BytesIO(e.asset_id.encode()))
        assert result.receipt.data['video_id'] == receipts[e.episode_id].data['video_id']
    assert len(bunny.routes) == 3


def test_r2_routes_only_frozen_images_and_probes_the_frozen_url(job):
    queue, snapshot, draft, originals, settings = job
    bunny, r2 = FakeBunny(), FakeR2()
    media = PublishMedia(bunny, r2)
    cover = claim_for(snapshot, 'image', 'cover')
    assert media.run(snapshot, cover, lambda _: None, file=BytesIO(PNG)).receipt.data['checksum'] == digest(PNG)
    shot = snapshot.gallery[0]
    claim = claim_for(snapshot, 'image', shot.step_subject)
    assert media.run(snapshot, claim, lambda _: None, file=BytesIO(JPEG)).status == 'retry'
    assert r2.writes == [('images', shot.object_key)]
    assert r2.probes == [shot.url]
    r2.public[shot.url] = r2.objects['images', shot.object_key]
    assert media.run(snapshot, claim, lambda _: None, file=BytesIO(JPEG)).receipt.data['url'] == shot.url
    assert len(r2.writes) == 1

    settings = settings.model_copy(update={'cover': Route(mode='r2', directory='custom', path='封面/{workId}'),
                                           'shots': Route(mode='site', path='')})
    second = queue.confirm('example', 2, draft, originals, settings)
    assert second.cover.url.startswith('https://img.example.test/%E5%B0%81%E9%9D%A2/')
    r2.public[second.cover.url] = ObjectInfo(len(PNG), digest(PNG), 'image/png')
    result = media.run(second, claim_for(second, 'image', 'cover'), lambda _: None, file=BytesIO(PNG))
    assert result.receipt.data['object_key'] == second.cover.object_key
    assert r2.writes[-1] == ('images', second.cover.object_key)
    media.run(second, claim_for(second, 'image', shot.step_subject), lambda _: None, file=BytesIO(JPEG))
    assert len(r2.writes) == 2


@pytest.mark.parametrize('remote_result', ['visible', 'absent'])
def test_lost_bunny_create_receipt_looks_up_exact_identity_without_another_post(job, remote_result):
    _, snapshot, *_ = job
    bunny = FakeBunny()
    bunny.fail_create = remote_result
    media = PublishMedia(bunny, FakeR2())
    episode = snapshot.episodes[0].episode_id
    checkpoint = {}
    result = media.run(snapshot, claim_for(snapshot, 'bunny_upload', episode), checkpoint.update, file=BytesIO(b'video'))
    assert result.status == 'unknown'
    claim = claim_for(snapshot, 'bunny_upload', episode, 'reconcile', checkpoint)
    result = media.run(snapshot, claim, checkpoint.update)
    assert result.status == ('absent' if remote_result == 'visible' else 'manual')
    assert len(bunny.routes) == 1 and bunny.uploads == {}
    if remote_result == 'visible':
        assert checkpoint['video_id'] in bunny.videos
        result = media.run(snapshot, claim_for(snapshot, 'bunny_upload', episode, checkpoint=checkpoint),
                           checkpoint.update, file=BytesIO(b'video'))
        assert result.receipt.data['video_id'] == checkpoint['video_id']
        assert len(bunny.routes) == 1


def test_r2_lost_put_is_verified_by_stable_key_and_checksum(job):
    _, snapshot, *_ = job
    r2 = FakeR2()
    r2.lose_put = True
    media = PublishMedia(FakeBunny(), r2)
    e = snapshot.episodes[0]
    checkpoint = {}
    result = media.run(snapshot, claim_for(snapshot, 'r2_original', e.episode_id), checkpoint.update, file=BytesIO(b'video'))
    assert result.status == 'unknown'
    assert 'uploaded_bytes' not in checkpoint
    claim = claim_for(snapshot, 'r2_original', e.episode_id, 'reconcile', checkpoint)
    assert media.run(snapshot, claim, checkpoint.update).status == 'succeeded'
    assert checkpoint['uploaded_bytes'] == checkpoint['size'] == len(b'video')
    r2.objects[snapshot.download_bucket, e.object_key] = ObjectInfo(5, digest(b'wrong'), 'application/octet-stream')
    assert media.run(snapshot, claim, checkpoint.update).status == 'unknown'
    r2.objects.clear()
    assert media.run(snapshot, claim, checkpoint.update).status == 'manual'
    assert len(r2.writes) == 1


def test_r2_lost_conditional_put_can_retry_once_with_same_frozen_hash(job):
    _, snapshot, *_ = job
    episode = snapshot.episodes[0]
    r2 = FakeR2()
    media = PublishMedia(FakeBunny(), r2)
    checkpoint = {'phase': 'r2_put', 'size': 5, 'checksum': digest(b'video'), 'put_requested': True}
    claim = claim_for(snapshot, 'r2_original', episode.episode_id, 'reconcile', checkpoint)
    assert media.run(snapshot, claim, checkpoint.update, file=BytesIO(b'wrong')).status == 'manual'
    assert not r2.writes and not checkpoint.get('put_replayed')
    assert media.run(snapshot, claim, checkpoint.update, file=BytesIO(b'video')).status == 'succeeded'
    assert checkpoint['put_replayed'] is True
    r2.objects.clear()
    claim = claim_for(snapshot, 'r2_original', episode.episode_id, 'reconcile', checkpoint)
    assert media.run(snapshot, claim, checkpoint.update, file=BytesIO(b'video')).status == 'manual'
    assert len(r2.writes) == 1


def test_media_declines_a_wrong_frozen_route_or_source_checksum(job):
    _, snapshot, *_ = job
    bunny, r2 = FakeBunny(), FakeR2()
    media = PublishMedia(bunny, r2)
    e = snapshot.episodes[0]
    source = Receipt(data=dict(source_version=e.original.version, size=5, checksum=digest(b'video')))
    for kind in ('r2_original', 'bunny_upload'):
        claim = claim_for(snapshot, kind, e.episode_id)
        result = media.run(snapshot, claim, lambda _: None, file=BytesIO(b'wrong'), source_receipt=source)
        assert result.status == 'failed'
    assert r2.writes == bunny.routes == []

    video_id = str(uid(55))
    bunny.videos[video_id] = BunnyVideo(video_id, '24', str(uid(71)), '同库其他目录', 4)
    upload = claim_for(snapshot, 'bunny_upload', e.episode_id, checkpoint={'video_id': video_id})
    assert media.run(snapshot, upload, lambda _: None, file=BytesIO(b'video')).status == 'unknown'
    ready = claim_for(snapshot, 'bunny_ready', e.episode_id)
    receipt = Receipt(data=dict(library='24', collection_id=snapshot.bunny_collection_id, video_id=video_id))
    assert media.run(snapshot, ready, lambda _: None, upload_receipt=receipt).status == 'retry'


def test_bunny_resume_uses_saved_video_and_offset_in_queue(job):
    queue, snapshot, *_ = job
    e = snapshot.episodes[0]
    subject = str(e.episode_id)
    payload = b'abcdefghij'
    source = Receipt(data=dict(source_version=e.original.version, size=len(payload), checksum=digest(payload), duration_ms=1000))
    queue.complete(queue.claim(snapshot.key, StepKey(kind='source', subject=subject)), source)
    step = StepKey(kind='bunny_upload', subject=subject)
    bunny = FakeBunny()
    bunny.lose_patch = True
    media = PublishMedia(bunny, FakeR2(), bunny_chunk_size=4)

    def run(claim, file=None):
        return media.run(snapshot, claim, lambda data: queue.checkpoint(claim, data), file=file, source_receipt=source)

    initial = queue.claim(snapshot.key, step)
    result = run(initial, BytesIO(payload))
    assert result.status == 'unknown'
    queue.abandon(initial, reason=result.reason)
    reconcile = queue.claim(snapshot.key, step)
    assert reconcile.action == 'reconcile'
    assert run(reconcile).status == 'absent'
    queue.confirm_absent(reconcile)
    retry = queue.claim(snapshot.key, step)
    assert retry.checkpoint['offset'] == 4
    assert run(retry, BytesIO(b'0123456789')).status == 'failed'
    finished = run(retry, BytesIO(payload))
    queue.complete(retry, finished.receipt)
    video_id = finished.receipt.data['video_id']
    assert bunny.write_offsets == [(video_id, offset) for offset in (0, 4, 8)]
    assert list(bunny.uploads.values()) == [payload]
    assert len(bunny.routes) == 1


@pytest.mark.parametrize('landed', [True, False])
@pytest.mark.parametrize('status', [0, 5, 6])
def test_bunny_reconcile_final_chunk_never_opens_another_upload(job, landed, status):
    _, snapshot, *_ = job
    bunny = FakeBunny()
    bunny.lose_patch = landed
    bunny.drop_patch = not landed
    media = PublishMedia(bunny, FakeR2())
    subject = snapshot.episodes[0].episode_id
    saved = {}
    execute = claim_for(snapshot, 'bunny_upload', subject)
    assert media.run(snapshot, execute, saved.update, file=BytesIO(b'final')).status == 'unknown'
    video = bunny.videos[saved['video_id']]
    bunny.videos[video.video_id] = BunnyVideo(video.video_id, video.library, video.collection_id, video.title, status)
    reconcile = claim_for(snapshot, 'bunny_upload', subject, 'reconcile', saved)
    assert media.run(snapshot, reconcile, saved.update).status == ('succeeded' if landed else 'manual')
    assert len(bunny.routes) == len(bunny.uploads) == len(bunny.write_offsets) == 1


@pytest.mark.parametrize('completion', ['visible', 'absent', 'mismatch'])
def test_r2_multipart_resumes_with_etags_and_reconciles_an_uncertain_completion(job, completion):
    _, snapshot, *_ = job
    subject = snapshot.episodes[0].episode_id
    part_size = 5 * 1024**2
    payload = b'a' * part_size + b'b' * part_size + b'c'
    r2 = FakeMultipartR2()
    r2.lose_part = 2
    r2.lose_finish = 'absent' if completion == 'mismatch' else completion
    media = PublishMedia(FakeBunny(), r2, r2_part_size=part_size)
    saved = {}

    def run(action, body=None):
        claim = claim_for(snapshot, 'r2_original', subject, action, saved)
        return media.run(snapshot, claim, saved.update, file=body)

    assert run('execute', BytesIO(payload)).status == 'unknown'
    assert list(saved['etags']) == ['1']
    assert run('reconcile').status == 'absent'
    assert run('execute', BytesIO(payload)).status == 'unknown'
    assert r2.part_writes == [1, 2, 3]
    result = run('reconcile')
    assert r2.completions == ['上传-1']
    assert result.status == ('succeeded' if completion == 'visible' else 'unknown')
    if completion == 'absent':
        saved['completion_requested'] = True
        assert run('reconcile').status == 'unknown'
        assert run('reconcile').status == 'unknown'
        assert saved['complete_replayed'] is True
        assert r2.completions == ['上传-1', '上传-1']
        assert r2.part_writes == [1, 2, 3]
    if completion == 'mismatch':
        saved['completion_requested'] = True
        r2.uploads[snapshot.download_bucket, snapshot.episodes[0].object_key][1][1] = Part('wrong', part_size)
        assert run('reconcile').status == 'unknown'
        assert r2.completions == ['上传-1'] and 'complete_replayed' not in saved
    if result.receipt:
        assert result.receipt.data['checksum'] == digest(payload)


def test_r2_lost_upload_id_reports_exact_key_candidates_without_adopting_one(job):
    _, snapshot, *_ = job
    episode = snapshot.episodes[0]
    body = b'x' * (5 * 1024**2 + 1)
    r2 = FakeMultipartR2()
    r2.start_multipart(snapshot.download_bucket, episode.object_key, ObjectInfo(len(body), digest(body), 'application/octet-stream'))
    saved = {'phase': 'r2_start', 'size': len(body), 'checksum': digest(body), 'part_size': 5 * 1024**2}
    claim = claim_for(snapshot, 'r2_original', episode.episode_id, 'reconcile', saved)
    result = PublishMedia(FakeBunny(), r2).run(snapshot, claim, saved.update)
    assert result.status == 'manual' and '1 个同键候选' in result.reason
    assert 'upload_id' not in saved and not r2.completions and not r2.part_writes


def test_fixed_cover_webp_overwrites_different_content_and_reuses_same_content():
    draft = Draft.model_validate(dict(
        id=uid(700), title='封面覆写', permission='公开',
        episodes=[dict(id=uid(1), asset='asset-1', title='第 1 集')],
        cover=dict(name='旧封面', image=attachment_url(uid(501), 'image/webp')),
    ))
    originals = {'asset-1': Original(ref='asset-1', version='v1')}
    settings = Settings(download_bucket=None, bunny_library='24', image_bucket='images', image_domain='img.example.test',
                        cover=Route(mode='r2', directory='work', path=''),
                        shots=Route(mode='r2', directory='work', path=''))
    store = JsonStore()
    queue = JobService(store, store)
    r2 = FakeR2()
    media = PublishMedia(FakeBunny(), r2)
    cover_v1 = b'RIFF\x00\x00\x00\x00WEBPcover-v1'
    cover_v2 = b'RIFF\x00\x00\x00\x00WEBPcover-v2'
    first = queue.confirm('example', 1, draft, originals, settings)
    assert first.cover.object_key == f'works/{draft.id}/cover.webp'
    r2.public[first.cover.url] = ObjectInfo(len(cover_v1), digest(cover_v1), 'image/webp')
    assert media.run(first, claim_for(first, 'image', 'cover'), lambda _: None,
                     file=BytesIO(cover_v1)).status == 'succeeded'
    assert r2.objects['images', first.cover.object_key].etag == '"1"'

    draft.cover = draft.cover.model_copy(update={'name': '新封面', 'image': attachment_url(uid(502), 'image/webp')})
    second = queue.confirm('example', 2, draft, originals, settings)
    assert second.cover.object_key == first.cover.object_key
    r2.public[second.cover.url] = ObjectInfo(len(cover_v2), digest(cover_v2), 'image/webp')
    result = media.run(second, claim_for(second, 'image', 'cover'), lambda _: None, file=BytesIO(cover_v2))
    assert result.status == 'succeeded' and result.receipt.data['checksum'] == digest(cover_v2)
    assert r2.objects['images', second.cover.object_key].checksum == digest(cover_v2)
    assert r2.objects['images', second.cover.object_key].etag == '"2"'
    assert r2.writes == [('images', first.cover.object_key), ('images', second.cover.object_key)]

    third = queue.confirm('example', 3, draft, originals, settings)
    assert media.run(third, claim_for(third, 'image', 'cover'), lambda _: None,
                     file=BytesIO(cover_v2)).status == 'succeeded'
    assert len(r2.writes) == 2


def test_fixed_cover_overwrite_reconcile_never_replaces_newer_remote_content():
    draft = Draft.model_validate(dict(
        id=uid(701), title='封面冲突', permission='公开',
        episodes=[dict(id=uid(1), asset='asset-1', title='第 1 集')],
        cover=dict(name='封面', image=attachment_url(uid(511), 'image/webp')),
    ))
    originals = {'asset-1': Original(ref='asset-1', version='v1')}
    settings = Settings(download_bucket=None, bunny_library='24', image_bucket='images', image_domain='img.example.test',
                        cover=Route(mode='r2', directory='work', path=''),
                        shots=Route(mode='r2', directory='work', path=''))
    store = JsonStore()
    queue = JobService(store, store)

    class ConflictR2(FakeR2):
        allow_overwrite = False

        def put(self, bucket, key, file, info, *, before_write=lambda: None, if_match=None):
            if if_match is not None and not self.allow_overwrite:
                before_write()
                raise RemoteError('R2 put_object 调用结果无法确认（HTTP 412）')
            return super().put(bucket, key, file, info, before_write=before_write, if_match=if_match)

    r2 = ConflictR2()
    media = PublishMedia(FakeBunny(), r2)
    old = b'RIFF\x00\x00\x00\x00WEBPold-cover'
    new = b'RIFF\x00\x00\x00\x00WEBPnew-cover'
    other = b'RIFF\x00\x00\x00\x00WEBPother-write'
    snapshot = queue.confirm('example', 1, draft, originals, settings)
    key = snapshot.cover.object_key
    r2.objects['images', key] = ObjectInfo(len(old), digest(old), 'image/webp', '"old"')
    r2.public[snapshot.cover.url] = ObjectInfo(len(new), digest(new), 'image/webp')
    saved = {}
    first = media.run(snapshot, claim_for(snapshot, 'image', 'cover'), saved.update, file=BytesIO(new))
    assert first.status == 'unknown' and saved['if_match'] == '"old"' and saved['phase'] == 'r2_put'
    assert r2.writes == []

    r2.objects['images', key] = ObjectInfo(len(other), digest(other), 'image/webp', '"other"')
    reconcile = claim_for(snapshot, 'image', 'cover', 'reconcile', {**saved, 'put_requested': True})
    result = media.run(snapshot, reconcile, lambda _: None, file=BytesIO(new))
    assert result.status == 'manual' and '不自动覆盖' in result.reason
    assert r2.objects['images', key].checksum == digest(other) and r2.writes == []

    r2.allow_overwrite = True
    r2.objects['images', key] = ObjectInfo(len(old), digest(old), 'image/webp', '"old"')
    replay = claim_for(snapshot, 'image', 'cover', 'reconcile', {**saved, 'put_requested': True})
    state = {**saved, 'put_requested': True}
    result = media.run(snapshot, replay, state.update, file=BytesIO(new))
    assert result.status == 'succeeded' and result.receipt.data['checksum'] == digest(new)
    assert r2.objects['images', key].checksum == digest(new)
    assert state.get('put_replayed') is True and r2.writes == [('images', key)]


class HttpResponse(BytesIO):
    def __init__(self, body=b'', status=200, **headers):
        super().__init__(body)
        self.status = status
        self.headers = Message()
        for key, value in headers.items():
            self.headers[key.replace('_', '-')] = value


def test_bunny_http_client_uses_exact_collection_and_tus_protocol():
    collection, guid = str(uid(11)), str(uid(12))
    title = 'workbench-test'
    row = dict(videoLibraryId=24, guid=guid, collectionId=collection, title=title, status=0)
    requests = []

    def open_request(request, *, timeout):
        requests.append(request)
        url = urlsplit(request.full_url)
        method = request.get_method()
        assert url.hostname == 'video.bunnycdn.com'
        if url.path.endswith('/videos'):
            assert request.get_header('Accesskey') == 'fake-key'
            if method == 'GET':
                assert parse_qs(url.query) == {'search': [title], 'collection': [collection], 'page': ['1'], 'itemsPerPage': ['100']}
                other_rows = [dict(row, guid=str(uid(3)), title=title + '-other'),
                              dict(row, guid=str(uid(4)), collectionId=str(uid(5)))]
                return HttpResponse(json.dumps(dict(items=[*other_rows, row], totalItems=3)).encode())
            assert json.loads(request.data) == {'title': title, 'collectionId': collection}
            return HttpResponse(json.dumps(row).encode())
        assert request.get_header('Authorizationexpire') == '3601'
        assert request.get_header('Authorizationsignature') == digest(f'24fake-key3601{guid}'.encode())
        if method == 'POST':
            assert request.get_header('Upload-length') == '5'
            return HttpResponse(status=201, Location=f'/tusupload/{guid}')
        if method == 'HEAD':
            return HttpResponse(status=204, Upload_Length='5', Upload_Offset='2')
        assert method == 'PATCH' and request.get_header('Upload-offset') == '2' and request.data == b'345'
        return HttpResponse(status=204, Upload_Offset='5')

    client = BunnyStreamMediaClient('fake-key', open_request=open_request, clock=lambda: 1)
    video, = client.find_videos('24', collection, title)
    assert client.create_video('24', collection, title) == video
    url = client.new_upload('24', guid, 5)
    assert client.upload_offset('24', guid, url, 5) == 2
    assert client.upload_chunk('24', guid, url, 2, b'345') == 5
    with pytest.raises(RemoteError):
        client.upload_offset('24', guid, 'https://outside.example.test/tusupload/id', 5)
    assert len(requests) == 5


def test_r2_s3_client_uses_conditional_writes_and_verifies_public_bytes():
    class FakeS3:
        def __init__(self):
            self.puts = []
            self.completions = []

        def put_object(self, **kwargs):
            self.puts.append(kwargs)

        def head_object(self, *, Bucket, Key):
            saved = self.puts[-1]
            assert (saved['Bucket'], saved['Key']) == (Bucket, Key)
            return {**saved, 'ETag': '此值不是 SHA-256'}

        def list_parts(self, *, Bucket, Key, UploadId, PartNumberMarker=None):
            if PartNumberMarker is None:
                return dict(IsTruncated=True, NextPartNumberMarker='1', Parts=[dict(PartNumber=1, Size=5, ETag='first')])
            assert PartNumberMarker == '1'
            return dict(IsTruncated=False, Parts=[dict(PartNumber=2, Size=1, ETag='second')])

        def complete_multipart_upload(self, **kwargs):
            self.completions.append(kwargs)

    sdk = FakeS3()

    def open_request(request, *, timeout):
        from app.site_metadata import SITE_USER_AGENT
        assert request.full_url == 'https://img.example.test/frozen.png'
        assert request.get_header('Accept-encoding') == 'identity'
        assert request.get_header('User-agent') == SITE_USER_AGENT
        return HttpResponse(PNG, Content_Type='image/png')

    client = S3R2Client(sdk, open_request=open_request)
    info = ObjectInfo(len(PNG), digest(PNG), 'image/png')
    client.put('images', 'frozen.png', BytesIO(PNG), info)
    assert sdk.puts[0]['IfNoneMatch'] == '*'
    assert sdk.puts[0]['ContentMD5']
    assert client.head('images', 'frozen.png') == info
    assert client.public_matches('https://img.example.test/frozen.png', info)
    assert not client.public_matches('https://img.example.test/frozen.png', ObjectInfo(len(PNG), digest(b'bad'), 'image/png'))
    client.put('images', 'frozen.png', BytesIO(PNG), info, if_match='"old-etag"')
    assert sdk.puts[1]['IfMatch'] == '"old-etag"' and 'IfNoneMatch' not in sdk.puts[1]
    assert client.parts('images', 'frozen.png', 'upload') == {1: Part('first', 5), 2: Part('second', 1)}
    client.finish_multipart('images', 'frozen.png', 'upload', {2: 'second', 1: 'first'})
    assert sdk.completions[0]['IfNoneMatch'] == '*'
    assert sdk.completions[0]['MultipartUpload']['Parts'] == [dict(PartNumber=1, ETag='first'), dict(PartNumber=2, ETag='second')]


def test_encode_webp_writes_valid_riff_size_header():
    import shutil
    import struct
    import subprocess
    from app.publish_media._common import encode_webp

    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg not available')
    # Generate a real 16x16 JPEG via ffmpeg and convert to WebP.
    jpg = subprocess.check_output(
        ['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=16x16:d=1',
         '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'mjpeg', 'pipe:1'])
    webp = encode_webp(jpg, 82)
    assert webp[:4] == b'RIFF' and webp[8:12] == b'WEBP'
    riff_size = struct.unpack('<I', webp[4:8])[0]
    assert riff_size > 0 and riff_size == len(webp) - 8
    decoded = subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-f', 'webp_pipe', '-i', 'pipe:0', '-frames:v', '1', '-f', 'null', '-'],
        input=webp, capture_output=True)
    assert decoded.returncode == 0, decoded.stderr.decode(errors='replace')
