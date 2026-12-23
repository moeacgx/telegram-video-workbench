from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from copy import deepcopy
from threading import RLock
from uuid import UUID

import pytest

from app.drafts import Draft, Route, Routes, attachment_url
from app.publish_jobs import (
    Claim, FrozenSnapshot, JobService, Original, Receipt, Settings, SnapshotKey,
    StepState, StepKey,
)
from app.publish_jobs.snapshot import freeze, validate_image_route_template


class JsonStore:
    """Store only serialized values, as a task-center adapter would."""

    def __init__(self):
        self.lock = RLock()
        self.snapshots = {}
        self.receipts = {}
        self.approvals = {}

    def approval_time(self, key):
        return self.approvals.get(key)

    @contextmanager
    def atomic(self, site, work_id):
        with self.lock:
            yield

    def get(self, key):
        value = self.snapshots.get(key)
        return FrozenSnapshot.model_validate_json(value) if value else None

    def insert(self, snapshot):
        assert snapshot.key not in self.snapshots
        self.snapshots[snapshot.key] = snapshot.model_dump_json()

    def latest(self, site, work_id):
        return max((key.version for key in self.snapshots
                    if (key.site, key.work_id) == (site, work_id)), default=None)

    def list_for_work(self, site, work_id):
        return [(key, StepState.model_validate_json(value))
                for (key, _), value in self.receipts.items()
                if (key.site, key.work_id) == (site, work_id)]

    def put(self, key, state):
        self.receipts[key, state.step] = state.model_dump_json()


def uid(n):
    return UUID(int=n)


@pytest.fixture
def sample():
    assets = ['source-one-a', 'source-two-b', 'source-one-c']
    frames = [dict(id=uid(n), episode=uid(e), asset=assets[e - 1], ms=n * 1000,
                   image=attachment_url(uid(n + 100), 'image/jpeg'))
              for n, e in [(15, 3), (11, 1), (12, 1), (13, 2), (14, 3), (16, 3)]]
    draft = Draft.model_validate(dict(id=uid(700), title='冬日外景合集', date='2026-12-06',
                                      permission='会员', fixedGalleryOrder=True, frames=frames,
                                      episodes=[dict(id=uid(i), asset=a, title=a) for i, a in enumerate(assets, 1)],
                                      cover=dict(name='海报', image=attachment_url(uid(500), 'image/png'))))
    originals = {a: Original(ref=f'cache:{a}', version='immutable-v1') for a in assets}
    settings = Settings(download_bucket='originals', bunny_library='24', image_bucket='pictures',
                        image_domain='img.example.test', shots=Route(mode='r2', directory='work', path='unused'))
    return draft, originals, settings


def confirmed(sample, store=None, *, version=7, site='test-site'):
    store = store or JsonStore()
    service = JobService(store, store)
    draft, originals, settings = sample
    snapshot = service.confirm(site, version, draft, originals, settings, metadata={'personIds': [42]})
    return service, store, snapshot


def test_confirm_freezes_once_and_preserves_two_independent_orders(sample):
    service, store, snapshot = confirmed(sample)
    draft, originals, settings = sample
    draft.title = 'edited'
    draft.episodes.reverse()
    draft.frames.reverse()
    settings.shots.path = 'someone changed the settings'
    assert service.confirm('test-site', 7, draft, {}, settings) == snapshot
    assert len(store.snapshots) == 1
    assert snapshot.title == '冬日外景合集'
    assert snapshot.source_updated_on.isoformat() == '2026-12-06'
    assert snapshot.permission == 'VIP'
    assert snapshot.metadata == {'personIds': [42]}
    assert [e.episode_id for e in snapshot.episodes] == [uid(i) for i in (1, 2, 3)]
    assert [e.asset_id for e in snapshot.episodes] == list(originals)
    assert [i.episode_id for i in snapshot.gallery] == [uid(i) for i in (3, 1, 1, 2, 3, 3)]
    assert snapshot.cover.attachment_id == uid(500) and snapshot.cover.episode_id is None
    shot = snapshot.gallery[0]
    assert shot.object_key.startswith(f'works/{draft.id}/episodes/{uid(3)}/screenshots/')
    assert shot.url == 'https://img.example.test/' + shot.object_key
    assert service.status(snapshot.key).states[0].status == 'pending'


def test_reorder_reuses_unmodified_image_and_original_keys(sample):
    service, _, old = confirmed(sample)
    draft, originals, settings = sample
    draft.episodes.reverse()
    draft.frames.reverse()
    new = service.confirm('test-site', 8, draft, originals, settings)
    assert [e.episode_id for e in new.episodes] == list(reversed([e.episode_id for e in old.episodes]))
    assert {e.episode_id: e.object_key for e in old.episodes} == {e.episode_id: e.object_key for e in new.episodes}
    assert [i.object_key for i in new.gallery] == list(reversed([i.object_key for i in old.gallery]))


@pytest.mark.parametrize('path', ['foo//bar', '../bad', '/bad', 'bad/{unknown}', 'bad/{episodeId}', 'a/%2e%2e'])
def test_upload_cover_rejects_invalid_custom_path(sample, path):
    draft, originals, settings = sample
    settings = settings.model_copy(update={'cover': Route(mode='r2', path=path)})
    with pytest.raises(ValueError):
        confirmed((draft, originals, settings))


def test_cover_and_screenshots_share_one_webp_folder(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    settings = Settings(download_bucket=None, bunny_library='24', bunny_collections={'person': '91fa'},
                        image_bucket='pictures', image_domain='img.example.test',
                        cover=Route(mode='r2', directory='work', path='unused'),
                        shots=Route(mode='r2', directory='work', path='unused'))
    key = SnapshotKey(site='test-site', work_id=draft.id, version=7)
    frozen = freeze(key, draft, originals, settings, None)
    folder = f'c-91fa/w-{draft.id}'
    assert frozen.cover.object_key == f'{folder}/cover.webp'
    shot = frozen.gallery[0]
    assert shot.object_key.startswith(f'{folder}/shot-{shot.image_id}-') and shot.object_key.endswith('.webp')

    custom = settings.model_copy(update={
        'cover': Route(mode='r2', directory='custom', path='images/posts', quality=82),
        'shots': Route(mode='r2', directory='custom', path='images/posts', quality=82)})
    prefixed = freeze(key, draft, originals, custom, None)
    assert prefixed.cover.object_key == f'images/posts/w-{draft.id}/cover.webp'
    assert prefixed.gallery[0].object_key.rsplit('/', 1)[0] == f'images/posts/w-{draft.id}'

    explicit_route = Route(mode='r2', directory='custom', path='images/{workId}', quality=82)
    validate_image_route_template(explicit_route)
    explicit = settings.model_copy(update={'cover': explicit_route, 'shots': explicit_route})
    resolved = freeze(key, draft, originals, explicit, None)
    assert resolved.cover.object_key == f'images/{draft.id}/cover.webp'
    assert resolved.gallery[0].object_key.rsplit('/', 1)[0] == f'images/{draft.id}'
    with pytest.raises(ValueError, match='episodeId'):
        validate_image_route_template(Route(mode='r2', directory='custom', path='images/{episodeId}', quality=82))
    legacy_shots = Route(mode='r2', directory='custom', path='覆盖/{episodeId}')
    validate_image_route_template(legacy_shots)
    legacy = settings.model_copy(update={'shots': legacy_shots})
    legacy_frozen = freeze(key, draft, originals, legacy, None)
    assert legacy_frozen.gallery[0].object_key.startswith(f'覆盖/{uid(3)}/w-{draft.id}/shot-')
    legacy_fixed_route = Route(mode='r2', directory='custom', path='images/posts')
    validate_image_route_template(legacy_fixed_route)
    legacy_fixed = settings.model_copy(update={'cover': legacy_fixed_route, 'shots': legacy_fixed_route})
    legacy_fixed_frozen = freeze(key, draft, originals, legacy_fixed, None)
    assert legacy_fixed_frozen.cover.object_key == f'images/posts/w-{draft.id}/cover.webp'


def test_global_image_defaults_save_accepts_work_id_prefix_with_quality(sample, monkeypatch):
    from contextlib import nullcontext
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from app.publish_api import publish_router

    draft, originals, _ = sample
    saved = []

    class Conn:
        def transaction(self):
            return nullcontext()

    class Repo:
        def image_defaults(self):
            empty = Route(mode='site', directory='work', path='')
            return 0, Routes(cover=empty, shots=empty)

        def save_image_defaults(self, revision, routes):
            assert revision == 0
            saved.append(routes)
            return 1, routes

    repo = Repo()
    settings = SimpleNamespace(service_revision=0, r2_account='a' * 32, r2_download_bucket=None,
                               r2_image_bucket='pictures', r2_image_domain='img.example.test')
    from app import r2_store
    monkeypatch.setattr(r2_store, 'lock', lambda conn: {'revision': 0})
    def authorize(request: Request):
        return None
    app = FastAPI()
    app.include_router(publish_router(settings, lambda: nullcontext(Conn()), authorize,
                                      repository=lambda conn: repo, load_originals=lambda conn, draft: originals))
    client = TestClient(app)
    route = Route(mode='r2', directory='custom', path='images/{workId}', quality=82)
    response = client.put('/api/publish/image-defaults', json={'defaultsRevision': 0,
                                                               'cover': route.model_dump(mode='json', exclude_none=True),
                                                               'shots': route.model_dump(mode='json', exclude_none=True)})
    assert response.status_code == 200, response.json()
    assert saved and saved[0].cover == route and saved[0].shots == route
    frozen_settings = Settings(download_bucket=None, bunny_library='24', image_bucket='pictures',
                               image_domain='img.example.test', cover=saved[0].cover, shots=saved[0].shots)
    frozen = freeze(SnapshotKey(site='test-site', work_id=draft.id, version=7), draft, originals, frozen_settings, None)
    assert frozen.cover.object_key == f'images/{draft.id}/cover.webp'
    assert frozen.gallery[0].object_key.rsplit('/', 1)[0] == f'images/{draft.id}'


def use(service, key, kind, subject='', **data):
    step = StepKey(kind=kind, subject=str(subject))
    claim = service.claim(key, step)
    assert claim.action == 'execute'
    service.complete(claim, Receipt(data=data))


def ready_episode(service, snapshot, episode, until='bunny_ready'):
    key, ep = snapshot.key, episode.episode_id
    original = {'size': 30, 'checksum': episode.original.checksum or 'a' * 64}
    use(service, key, 'source', ep, source_version=episode.original.version, duration_ms=60_000, **original)
    use(service, key, 'r2_original', ep, bucket=snapshot.download_bucket, object_key=episode.object_key,
        **original)
    if until != 'r2_original':
        use(service, key, 'bunny_upload', ep, library=snapshot.bunny_library, video_id=str(ep))
        use(service, key, 'bunny_ready', ep, library=snapshot.bunny_library, video_id=str(ep), status=4)


def ready_image(service, snapshot, image):
    data = dict(attachment_id=str(image.attachment_id), checksum='c' * 64)
    if image.mode == 'r2':
        data.update(bucket=image.bucket, object_key=image.object_key, url=image.url)
    use(service, snapshot.key, 'image', image.step_subject, **data)


def draft_receipt(snapshot):
    return dict(site_work_id='site-work', episode_ids={str(e.episode_id): f'ep-{e.number}' for e in snapshot.episodes},
                images=[i.step_subject for i in (snapshot.cover, *snapshot.gallery)], is_draft=True)


def register(service, snapshot, episode):
    claim = service.claim(snapshot.key, StepKey(kind='download', subject=str(episode.episode_id)))
    request = service.download_registration_input(claim)
    assert request.site_work_id == 'site-work'
    assert request.site_episode_id == f'ep-{episode.number}'
    assert request.episode_id == episode.episode_id
    assert request.object_key == episode.object_key and request.file_size_bytes == 30
    service.complete(claim, Receipt(data=dict(site_work_id=request.site_work_id, site_episode_id=request.site_episode_id,
                                              object_key=request.object_key, size=request.file_size_bytes,
                                              resource_id=f'original-{episode.number}', revision=1,
                                              draft_version=snapshot.key.version, bucket=snapshot.download_bucket,
                                              checksum=request.checksum, permission=snapshot.permission,
                                              resource_key='original', source_episode_key=str(episode.episode_id))))


def test_rebuild_service_reconciles_uncertain_bunny_without_reuploading_r2(sample):
    service, store, snapshot = confirmed(sample)
    use(service, snapshot.key, 'site_preflight', disposition='absent')
    episode = snapshot.episodes[0]
    step = StepKey(kind='bunny_upload', subject=str(episode.episode_id))
    ready_episode(service, snapshot, episode, until='r2_original')
    claim = service.claim(snapshot.key, step)
    service.checkpoint(claim, {'video_id': 'existing-id', 'offset': 15})
    claim = Claim.model_validate_json(claim.model_dump_json())
    service = JobService(store, store)
    service.abandon(claim)
    state = service.status(snapshot.key)
    assert state.by_step(step).action == 'reconcile'
    assert state.by_step(StepKey(kind='r2_original', subject=step.subject)).status == 'succeeded'
    reconciliation = service.claim(snapshot.key, step)
    assert reconciliation.action == 'reconcile'
    assert reconciliation.checkpoint == {'video_id': 'existing-id', 'offset': 15}
    with pytest.raises(ValueError):
        service.complete(claim, Receipt(data={'library': '24', 'video_id': 'late-worker'}))
    service.unresolved(reconciliation)
    assert service.status(snapshot.key).by_step(step).action == 'reconcile'
    service.confirm_absent(service.claim(snapshot.key, step))
    retry = service.claim(snapshot.key, step)
    assert retry.action == 'execute' and retry.checkpoint['video_id'] == 'existing-id'
    service.complete(retry, Receipt(data={'library': '24', 'video_id': 'existing-id'}))
    assert service.status(snapshot.key).by_step(StepKey(kind='bunny_ready', subject=step.subject)).action == 'execute'


def test_expired_leases_are_reconciled_and_cannot_be_forged_into_an_execution(sample):
    _, store, snapshot = confirmed(sample)
    now = datetime(2026, 12, 10, tzinfo=UTC)
    service = JobService(store, store, clock=lambda: now)
    use(service, snapshot.key, 'site_preflight', disposition='absent')
    episode = snapshot.episodes[0]
    ready_episode(service, snapshot, episode, until='r2_original')
    bunny = StepKey(kind='bunny_upload', subject=str(episode.episode_id))
    original_claim = service.claim(snapshot.key, bunny, lease_seconds=5)
    now += timedelta(seconds=5)
    service = JobService(store, store, clock=lambda: now)
    with pytest.raises(ValueError, match='stale or expired'):
        service.checkpoint(original_claim, {'offset': 10})
    reconcile = service.claim(snapshot.key, bunny)
    assert reconcile.action == 'reconcile'
    with pytest.raises(ValueError, match='stale or expired'):
        service.retryable(reconcile.model_copy(update={'action': 'execute'}), reason='claimed as execution')


def test_out_of_range_frame_is_blocked_before_any_r2_image_write(sample):
    service, _, snapshot = confirmed(sample)
    use(service, snapshot.key, 'site_preflight', disposition='absent')
    e = snapshot.episodes[-1]
    use(service, snapshot.key, 'source', e.episode_id, source_version=e.original.version, size=30, duration_ms=2000)
    step = StepKey(kind='image', subject=snapshot.gallery[0].step_subject)
    decision = service.status(snapshot.key).by_step(step)
    assert decision.action == 'blocked' and '15000ms' in decision.reason
    with pytest.raises(ValueError, match='15000ms'):
        service.claim(snapshot.key, step)


def test_reordered_version_verifies_and_reuses_the_previous_bunny_asset(sample):
    originals = sample[1]
    for asset, original in originals.items():
        originals[asset] = original.model_copy(update={'checksum': 'a' * 64, 'size': 30})
    service, store, old = confirmed(sample)
    use(service, old.key, 'site_preflight', disposition='absent')
    e = old.episodes[0]
    ready_episode(service, old, e, until='r2_original')
    step = StepKey(kind='bunny_upload', subject=str(e.episode_id))
    original_claim = service.claim(old.key, step)
    sample[0].episodes.reverse()
    _, _, new = confirmed(sample, store, version=8)
    use(service, new.key, 'site_preflight', disposition='absent')
    ready_episode(service, new, new.episodes[-1], until='r2_original')
    assert service.status(new.key).by_step(step).action == 'blocked'
    original_proof = {'library': '24', 'video_id': 'original-video', 'size': 30, 'checksum': 'a' * 64}
    service.complete(original_claim, Receipt(data=original_proof))
    next_claim = service.claim(new.key, step)
    assert next_claim.checkpoint['video_id'] == 'original-video'
    with pytest.raises(ValueError, match='video_id'):
        service.checkpoint(next_claim, {'video_id': 'different-video'})
    with pytest.raises(ValueError, match='video_id'):
        service.complete(next_claim, Receipt(data={**original_proof, 'video_id': 'different-video'}))
    service.complete(next_claim, Receipt(data=original_proof))


@pytest.mark.parametrize('cover_to_r2', [False, True])
def test_preparation_and_download_gate_and_ordered_site_submission(sample, cover_to_r2):
    draft, originals, settings = sample
    if cover_to_r2:
        draft.routes = Routes(cover=Route(mode='r2', path='海 报/{workId}'), shots=Route(mode='site', path=''))
    service, _, snapshot = confirmed((draft, originals, settings))
    key = snapshot.key
    publish = StepKey(kind='publish')
    site_draft = StepKey(kind='site_draft')
    use(service, key, 'site_preflight', disposition='absent')
    for e in snapshot.episodes:
        ready_episode(service, snapshot, e)
    for image in reversed(snapshot.gallery):
        ready_image(service, snapshot, image)
    assert service.status(key).by_step(site_draft).action == 'blocked'
    ready_image(service, snapshot, snapshot.cover)
    claim = service.claim(key, site_draft)
    submission = service.draft_submission(claim)
    assert [e['sourceEpisodeKey'] for e in submission.payload['episodes']] == [str(uid(n)) for n in (1, 2, 3)]
    assert submission.payload['sourceUpdatedOn'] == '2026-12-06'
    assert submission.payload['personIds'] == ['42']
    if cover_to_r2:
        assert list(submission.files) == ['screenshotFiles']
        assert submission.files['screenshotFiles'] == tuple(i.attachment_id for i in snapshot.gallery)
        assert '%E6%B5%B7%20%E6%8A%A5' in submission.payload['coverUrl']
    else:
        assert submission.files == {'coverFile': (uid(500),)}
        assert submission.payload['screenshots'] == [i.url for i in snapshot.gallery]
    with pytest.raises(ValueError):
        service.complete(claim, Receipt(data={**draft_receipt(snapshot), 'images': []}))
    proofs = [{'kind': 'url', 'value': image.url, 'url': image.url} if image.url else
              {'kind': 'sha256', 'value': 'c' * 64, 'url': f'/media/{image.step_subject}'}
              for image in (snapshot.cover, *snapshot.gallery)]
    service.complete(claim, Receipt(data={**draft_receipt(snapshot), 'draft_version': key.version,
                                         'source_updated_on_synced': True, 'image_proof': proofs}))
    assert service.status(key).by_step(StepKey(kind='download', subject=str(uid(1)))).action == 'blocked'
    service = JobService(service.snapshots, service.receipts, download_registration=True)
    for e in snapshot.episodes[:-1]:
        register(service, snapshot, e)
    assert service.status(key).by_step(publish).action == 'blocked'
    with pytest.raises(ValueError):
        service.claim(key, publish)
    register(service, snapshot, snapshot.episodes[-1])
    assert service.status(key).by_step(publish).action == 'blocked'
    use(service, key, 'site_ready', site_work_id='site-work', ready=True, draft_version=key.version)
    claim = service.claim(key, publish)
    payload = service.publish_payload(claim)
    assert payload['draftVersion'] == key.version
    assert payload['downloads'] == [{'sourceEpisodeKey': str(ep.episode_id), 'resourceId': f'original-{ep.number}',
                                    'revision': 1} for ep in snapshot.episodes]
    assert payload['images'] == [{'kind': p['kind'], 'value': p['value']} for p in proofs]
    service.complete(claim, Receipt(data={'site_work_id': 'site-work', 'url': 'https://site.example.test/work/1',
                                          'published': True, 'draft_version': key.version}))
    assert service.status(key).published


def test_unsettled_older_site_write_fences_new_version_until_reconciled(sample):
    service, store, old = confirmed(sample)
    use(service, old.key, 'site_preflight', disposition='absent')
    for e in old.episodes:
        ready_episode(service, old, e)
    for i in (old.cover, *old.gallery):
        ready_image(service, old, i)
    site_draft = StepKey(kind='site_draft')
    old_claim = service.claim(old.key, site_draft)
    _, _, new = confirmed(sample, store, version=8)
    assert service.status(new.key).by_step(site_draft).action == 'blocked'
    assert service.status(new.key).by_step(StepKey(kind='site_preflight')).action == 'blocked'
    service.abandon(old_claim)
    assert service.status(old.key).superseded
    assert service.status(new.key).by_step(site_draft).action == 'blocked'
    reconciliation = service.claim(old.key, site_draft)
    service.complete(reconciliation, Receipt(data=draft_receipt(old)))
    assert service.status(old.key).by_step(site_draft).status == 'succeeded'
    use(service, new.key, 'site_preflight', disposition='managed_draft', site_work_id='site-work')
    for e in new.episodes:
        ready_episode(service, new, e)
    for i in (new.cover, *new.gallery):
        ready_image(service, new, i)
    assert service.status(new.key).by_step(site_draft).action == 'execute'
    with pytest.raises(ValueError):
        service.claim(old.key, StepKey(kind='publish'))
    with pytest.raises(ValueError):
        confirmed(sample, store, version=6)
    _, _, another = confirmed(sample, store, version=6, site='another-site')
    assert another.key == SnapshotKey(site='another-site', work_id=old.key.work_id, version=6)


def test_original_identity_is_independent_of_selected_images_and_requires_history_checksum(sample):
    draft, originals, _ = sample
    for asset, original in originals.items():
        originals[asset] = original.model_copy(update={'checksum': 'a' * 64, 'size': 30})
    service, store, old = confirmed(sample)
    episode = old.episodes[0]
    use(service, old.key, 'site_preflight', disposition='absent')
    ready_episode(service, old, episode, until='r2_original')
    step = StepKey(kind='bunny_upload', subject=str(episode.episode_id))
    use(service, old.key, step.kind, step.subject, library='24', video_id='previous-video', size=30, checksum='a' * 64)
    old_upload = service.status(old.key).by_step(step).state
    # 模拟旧回执与冻结哈希不一致，不能借用相同目录和视频 ID。
    store.put(old.key, old_upload.model_copy(update={'receipt': Receipt(data={**old_upload.receipt.data, 'checksum': 'b' * 64})}))
    without_frames = deepcopy(draft)
    without_frames.frames.clear()
    _, _, edited = confirmed((without_frames, originals, sample[2]), store, version=8)
    assert edited.episodes[0].object_key == episode.object_key
    assert edited.episodes[0].media_revision == 'a' * 64
    use(service, edited.key, 'site_preflight', disposition='absent')
    ready_episode(service, edited, edited.episodes[0], until='r2_original')
    assert 'video_id' not in service.status(edited.key).by_step(step).state.checkpoint
    originals[episode.asset_id] = originals[episode.asset_id].model_copy(update={'checksum': 'c' * 64})
    _, _, newer = confirmed((without_frames, originals, sample[2]), store, version=9)
    assert newer.episodes[0].object_key != episode.object_key
