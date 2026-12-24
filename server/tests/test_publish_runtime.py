from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.config import Settings
from app.drafts import Route, Routes
from app.main import create_app
from app.publish_api import publish_router
from app.publish_capability import PublishAccess, PublishCapability, PublishTarget
from app import publish_entry
from app import publish_runtime
from app.publish_executor import PublishExecutor
from app.publish_jobs import JobService, Original, Receipt, StepKey
from app.publish_jobs.service import SITE_PREFLIGHT_CONTRACT
from app.publish_media import MediaResult, PublishMedia
from app.publish_pg.repository import ImageDefaultsConflict, PostgresPublishStore
from app.site_publish import DraftImageProof
from app.site_publish.draft import SiteImage
from tests.test_publish_jobs_flow import JsonStore, sample, use
from tests.test_publish_media import FakeBunny, FakeR2, digest
from tests.test_site_publish_draft import FakeHTTP, adapter, attachment_bytes, multipart


AUTH = {'Authorization': 'Bearer local-test-token'}


class Repository(JsonStore):
    def __init__(self, draft):
        super().__init__()
        self.draft = draft
        self.conn = self
        self.now = datetime(2026, 12, 12, tzinfo=UTC)
        self.confirm_count = 0
        self.reported = None
        self.expires = None
        site_route = Route(mode='site', path='', directory='work')
        self.defaults = (0, Routes(cover=site_route, shots=site_route))

    def image_defaults(self, *, lock=False):
        return self.defaults

    def lock_service_revision(self):
        return getattr(self, 'boundary_revision', self.reported.revision)

    def save_image_defaults(self, revision, routes):
        current, saved = self.defaults
        if revision != current:
            raise ImageDefaultsConflict
        self.defaults = (current + (saved != routes), routes)
        return self.defaults

    def check_original_cache(self, draft, originals, media_cache_dir):
        pass

    def capability(self, instance_id=None):
        return self.reported if self.expires is not None and self.now < self.expires else None

    def bunny_collections(self, library):
        return {'person': 'collection'}

    def job_service(self, **options):
        return JobService(self, self, clock=lambda: self.now, **options)

    def saved_draft(self, key):
        assert key.work_id == self.draft.id
        return self.draft

    def confirm_saved(self, site, work_id, version, originals, settings, *, write_allowed=None, reload_originals=None,
                      media_cache_dir=None, make_public=True):
        self.confirm_count += 1
        if reload_originals is not None:
            originals = reload_originals(self.draft)
            self.check_original_cache(self.draft, originals, media_cache_dir)
        settings = settings.model_copy(update={'bunny_collections': self.bunny_collections(settings.bunny_library)})
        return self.job_service(write_allowed=write_allowed).confirm(site, version, self.draft, originals, settings,
                                                                     make_public=make_public)

    approve_publication = PostgresPublishStore.approve_publication

    def execute(self, statement, identity):
        assert 'INSERT INTO publish_approvals' in statement
        site, work_id, version = identity
        key = next(k for k in self.snapshots if (k.site, k.work_id, k.version) == (site, work_id, version))
        self.approvals.setdefault(key, self.now)

    def reschedule(self, key, step, now, checkpoint):
        state = self.job_service().status(key).by_step(step).state
        self.put(key, state.model_copy(update={'retry_at': None, 'updated_at': now,
                                               'checkpoint': {**state.checkpoint, **checkpoint}}))

    def recheck_failed_bunny(self, key, step, now):
        state = self.job_service().status(key).by_step(step).state
        assert state.status == 'failed' and step.kind == 'bunny_ready'
        self.put(key, state.model_copy(update={'status': 'retry', 'retry_at': None, 'updated_at': now}))

    def recheck_failed_original(self, key, step, now):
        state = self.job_service().status(key).by_step(step).state
        assert state.status == 'failed' and state.checkpoint['original_unavailable'] is True
        self.put(key, state.model_copy(update={'status': 'retry', 'retry_at': None, 'updated_at': now}))

    def list_latest(self, site, *, after, limit):
        versions = {key.work_id: self.latest(site, key.work_id) for key in self.snapshots
                    if key.site == site and (after is None or key.work_id > after)}
        from app.publish_jobs import SnapshotKey
        return [SnapshotKey(site=site, work_id=work, version=version)
                for work, version in sorted(versions.items())][:limit]

    def list_versions(self, site, work_id, *, before, limit):
        keys = sorted((key for key in self.snapshots if key.site == site and key.work_id == work_id
                       and (before is None or key.version < before)), key=lambda key: key.version, reverse=True)
        return [{'version': key.version, 'title': self.get(key).title, 'confirmed_at': self.now,
                 'published': self.job_service().status(key).published} for key in keys[:limit]]


class Files:
    missing_image = None

    def source(self, episode):
        data = episode.asset_id.encode()
        return Receipt(data={'source_version': episode.original.version, 'size': len(data),
                             'duration_ms': 60_000, 'checksum': digest(data)})

    def original(self, episode, *, source_receipt):
        assert source_receipt == self.source(episode)
        return BytesIO(episode.asset_id.encode())

    def attachment(self, attachment_id):
        if attachment_id == self.missing_image:
            raise FileNotFoundError('附件暂不可读')
        if attachment_id.int == 500:
            return BytesIO(attachment_bytes(attachment_id))
        return BytesIO(b'\xff\xd8\xff' + str(attachment_id).encode())


class Bunny(FakeBunny):
    encoding = True

    def get_video(self, library, video_id):
        video = super().get_video(library, video_id)
        if video and any(url.endswith(video_id) and data for url, data in self.uploads.items()):
            return replace(video, status=3 if self.encoding else 4, progress=59 if self.encoding else 100)
        return video


class R2(FakeR2):
    def public_matches(self, url, info):
        self.probes.append(url)
        return self.objects.get(('pictures', url.split('/', 3)[-1])) == info


class Site:
    draft_enabled = True
    download_enabled = True
    publication_enabled = True

    def __init__(self, snapshot):
        self.http = FakeHTTP(snapshot)
        self.bindings = {row['sourceEpisodeKey']: row['id'] for row in self.http.data['episodes']}
        self.confirm_draft_read = True
        self.last_download_missing = True
        self.downloads = []
        self.publishes = []
        self.lose_publication_receipt = False
        self.publication_readback = False

    def preflight(self, snapshot):
        if self.http.calls:
            return MediaResult.success(disposition='managed_draft', read_contract=SITE_PREFLIGHT_CONTRACT,
                                       site_work_id=self.http.data['data']['id'],
                                       draft_version=snapshot.key.version, episode_ids=self.bindings)
        return MediaResult.success(disposition='absent', read_contract=SITE_PREFLIGHT_CONTRACT)

    def draft_readback(self, snapshot, receipts):
        if not self.confirm_draft_read:
            return None
        images = tuple(SiteImage(kind='url', value=image.url, url=image.url) if image.url else
                       SiteImage(kind='sha256', value=digest(Files().attachment(image.attachment_id).read()),
                                 url=f'/media/{image.step_subject}') for image in (snapshot.cover, *snapshot.gallery))
        return self.bindings, DraftImageProof(source_key=snapshot.source_key, site_work_id=self.http.data['data']['id'],
                                              draft_version=snapshot.key.version, images=images)

    def download(self, snapshot, registration, receipts, *, before_write):
        if self.last_download_missing and registration.episode_id == snapshot.episodes[-1].episode_id:
            return MediaResult('retry', reason='模拟站点暂未确认最后一集登记。')
        assert registration.site_episode_id == self.bindings[str(registration.episode_id)]
        before_write()
        self.downloads.append(registration)
        return MediaResult.success(site_work_id=registration.site_work_id, site_episode_id=registration.site_episode_id,
                                   object_key=registration.object_key, size=registration.file_size_bytes,
                                   resource_id=f'resource-{registration.site_episode_id}', draft_version=snapshot.key.version,
                                   source_episode_key=str(registration.episode_id), bucket=registration.bucket,
                                   checksum=registration.checksum, permission=snapshot.permission, resource_key='original', revision=1)

    def readiness(self, snapshot, receipts, *, before_write):
        before_write()
        assert len({row.site_episode_id for row in self.downloads}) == len(snapshot.episodes)
        assert all(StepKey(kind='image', subject=image.step_subject) in receipts
                   for image in (snapshot.cover, *snapshot.gallery))
        return MediaResult.success(site_work_id=self.http.data['data']['id'], ready=True, draft_version=snapshot.key.version)

    def publish(self, snapshot, payload, receipts, *, before_write):
        before_write()
        self.publishes.append(payload)
        if self.lose_publication_receipt:
            return MediaResult('unknown', reason='公开回执丢失。')
        return MediaResult.success(site_work_id=self.http.data['data']['id'], published=True,
                                   url='https://site.example.test/video/work', draft_version=snapshot.key.version)

    def reconcile(self, snapshot, claim, receipts, *, before_replay):
        if claim.step.kind == 'publish' and self.publication_readback:
            assert len(self.publishes) == 1
            return MediaResult.success(site_work_id=self.http.data['data']['id'], published=True,
                                       url='https://site.example.test/video/work', draft_version=snapshot.key.version)
        return MediaResult('unknown', reason='等待真实读回。')


def api_settings():
    return Settings(database_url='offline-only', attachment_dir='unused', media_cache_dir='unused',
                    site_base_url='https://site.example.test', site_script_token='test',
                    bunny_library='24', bunny_access_key='test', r2_account='a' * 32, r2_key_id='test',
                    r2_secret_key='test', r2_download_bucket='originals', r2_image_bucket='pictures',
                    r2_image_domain='img.example.test', operator_token='local-test-token')


def offline_api(settings, repo, originals, *, capabilities=True, routes=(('site', 'r2'), ('r2', 'site')),
                load_originals=None):
    def authorize(request: Request):
        if request.headers.get('authorization') != AUTH['Authorization']:
            raise HTTPException(401, '请登录。')

    app = FastAPI()
    repo.reported = PublishCapability(target=PublishTarget.from_settings(settings), revision=settings.service_revision, configured=True, draft=capabilities,
                                     download=capabilities, publication=capabilities, url_routes=routes)
    repo.expires = repo.now + timedelta(days=1)
    settings = replace(settings, bunny_access_key=None, r2_account=None, r2_key_id=None, r2_secret_key=None,
                       site_script_token=None)
    verified = {asset: original.model_copy(update={'size': len(asset.encode()), 'checksum': digest(asset.encode())})
                for asset, original in originals.items()}
    app.include_router(publish_router(settings, lambda: nullcontext(None), authorize, repository=lambda conn: repo,
                                      load_originals=load_originals or (lambda conn, draft: verified)))
    return TestClient(app)


def save_defaults(client, **overrides):
    path = '/api/publish/image-defaults'
    current = client.get(path, headers=AUTH).json()
    response = client.put(path, headers=AUTH, json={**current, **overrides})
    assert response.status_code == 200, response.json()
    return {'serviceRevision': 0, 'defaultsRevision': response.json()['defaultsRevision']}


def drain(executor, key):
    for _ in range(40):
        if not executor.run_one(key):
            return
    pytest.fail('发布器对同一轮可执行的队列没有收敛')


@pytest.mark.parametrize('missing_draft_receipt', [False, True])
def test_three_episodes_keep_frozen_receipts_and_require_final_operator_approval(sample, missing_draft_receipt):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    draft.episodes.reverse()
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as client:
        route = f'/api/publish/{draft.id}'
        confirm = route + '/7/confirm'
        publish = route + '/7/public'
        assert client.post(confirm).status_code == 401
        revision = save_defaults(client, shots={'mode': 'r2', 'directory': 'work', 'path': ''})
        first = client.post(confirm, headers=AUTH, json=revision)
        assert first.status_code == 202
        assert client.post(publish, headers=AUTH).status_code == 409
        key, = repo.snapshots
        snapshot = repo.get(key)
        assert len(snapshot.gallery) == 6 and snapshot.cover.mode == 'site'
        assert [e.episode_id for e in snapshot.episodes] == [episode.id for episode in draft.episodes]
        assert [img.image_id for img in snapshot.gallery] == [frame.id for frame in draft.frames]
        previous = first.json()
        draft.title = '后续编辑'
        repeated = client.post(confirm, headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0})
        assert repeated.json() == previous and repo.confirm_count == 1

        bunny, r2, site = Bunny(), R2(), Site(snapshot)
        if missing_draft_receipt:
            original_rows = site.http.data['episodes'][:]
            site.http.data['episodes'].pop()
            site.confirm_draft_read = False
            site.lose_publication_receipt = True
        site_drafts = adapter(site.http, 'site', 'r2')
        jobs = repo.job_service(download_registration=True, require_publication_approval=True)
        drain(PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), site_drafts, site), key)
        writes = tuple(r2.writes)
        assert len(writes) == 9 and len(bunny.routes) == 3 and not site.http.calls
        assert all(step.state.checkpoint['encode_progress'] == 59 for step in jobs.status(key).states
                   if step.state.step.kind == 'bunny_ready')

        repo.now += timedelta(minutes=1)
        bunny.encoding = False
        # 固定持久化回执，换新的运行实例接续已完成步骤。
        recovered = repo.job_service(download_registration=True, require_publication_approval=True)
        for row in site.http.data['episodes']:
            row['bunnyVideoId'] = recovered.status(key).by_step(
                StepKey(kind='bunny_upload', subject=row['sourceEpisodeKey'])).state.receipt.data['video_id']
        executor = PublishExecutor(recovered, Files(), PublishMedia(bunny, r2), site_drafts, site)
        drain(executor, key)
        assert tuple(r2.writes) == writes and len(bunny.routes) == 3
        request, = site.http.calls
        payload_part, cover_part = multipart(request)
        assert payload_part[0] == 'payload' and cover_part[0] == 'coverFile'
        assert len(r2.probes) == 6
        if missing_draft_receipt:
            assert recovered.status(key).by_step(StepKey(kind='site_draft')).status == 'unknown'
            assert client.post(publish, headers=AUTH).status_code == 409
            assert not site.downloads
            repo.now += timedelta(minutes=1)
            drain(executor, key)
            assert len(site.http.calls) == 1
            site.http.data['episodes'] = original_rows
            site.confirm_draft_read = True
            repo.now += timedelta(minutes=1)
            drain(executor, key)
        assert set(site.bindings.values()) > {d.site_episode_id for d in site.downloads}
        assert len(site.downloads) == 2 and not site.publishes and len(site.http.calls) == 1
        assert client.get(route, headers=AUTH).json()['canPublish'] is False

        repo.now += timedelta(minutes=1)
        site.last_download_missing = False
        drain(executor, key)
        status = client.get(route, headers=AUTH).json()
        assert status['canPublish'] and not status['published'] and not status['sourceDateUnsynced']
        for episode in status['episodes']:
            receipts={s['kind']:s['evidence'] for s in status['steps'] if s['subject']==episode['id']}
            assert receipts['bunny_ready']['video_id']==receipts['bunny_upload']['video_id']
            assert receipts['download']['site_episode_id']==site.bindings[episode['id']]
            assert receipts['download']['resource_id']=='resource-'+site.bindings[episode['id']]
            assert receipts['download']['site_work_id']==site.http.data['data']['id']
        assert not site.publishes
        legacy = recovered.status(key).by_step(StepKey(kind='publish')).state
        repo.put(key, legacy.model_copy(update={'checkpoint': {'operator_approved': True}}))
        assert client.get(route, headers=AUTH).json()['publicApproved'] is False
        assert recovered.status(key).by_step(legacy.step).action == 'blocked'
        assert client.post(publish, headers=AUTH).json()['publicApproved']
        assert datetime.fromisoformat(client.get(route, headers=AUTH).json()['publicApprovedAt']) == repo.now
        assert client.post(publish, headers=AUTH).json()['publicApproved']
        drain(executor, key)
        published, = site.publishes
        assert published['draftVersion'] == snapshot.key.version
        assert [e['sourceEpisodeKey'] for e in published['downloads']] == [str(e.episode_id) for e in snapshot.episodes]
        if site.lose_publication_receipt:
            assert not client.get(route, headers=AUTH).json()['published']
            repo.now += timedelta(minutes=1)
            site.publication_readback = True
            drain(executor, key)
            assert len(site.publishes) == 1
        assert client.get(route, headers=AUTH).json()['published']


def test_missing_config_at_production_endpoint_does_not_open_database(sample):
    draft, _, _ = sample
    settings = replace(api_settings(), site_base_url=None, r2_key_id=None)
    with TestClient(create_app(settings)) as client:
        route = f'/api/publish/{draft.id}/7/confirm'
        assert client.post(route).status_code == 401
        response = client.post(route, headers=AUTH)
    assert response.status_code == 503
    assert '站点 HTTPS 地址' in response.json()['detail'] and '密钥' not in response.json()['detail']


def test_preflight_cannot_confirm_other_ready_service_or_race_commit(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId='person'
    repo=Repository(draft)
    route=f'/api/publish/{draft.id}/7'
    with offline_api(replace(api_settings(),service_revision=4),repo,originals) as c:
        a=c.post(route+'/preflight',headers=AUTH).json()
        assert a['canQueue'] and a['serviceRevision']==4
    with offline_api(replace(api_settings(),site_base_url='https://b.invalid',service_revision=5),repo,originals) as c:
        b=c.post(route+'/preflight',headers=AUTH).json()
        assert b['canQueue'] and b['defaultsRevision']==a['defaultsRevision']
        assert c.post(route+'/confirm',headers=AUTH,json={'defaultsRevision':b['defaultsRevision']}).status_code==409
        body={'defaultsRevision':a['defaultsRevision'],'serviceRevision':a['serviceRevision']}
        result=c.post(route+'/confirm',headers=AUTH,json=body)
        assert result.status_code==409 and '重新预检' in result.text
        body['serviceRevision']=b['serviceRevision']
        repo.boundary_revision=6
        assert c.post(route+'/confirm',headers=AUTH,json=body).status_code==409
        assert not repo.snapshots and repo.confirm_count==0
        repo.boundary_revision=5
        assert c.post(route+'/confirm',headers=AUTH,json=body).status_code==202
        assert repo.confirm_count==1


def test_preflight_shows_exact_targets_and_requires_worker_verified_route(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    route = f'/api/publish/{draft.id}/7'
    defaults = {'shots': {'mode': 'r2', 'directory': 'custom', 'path': '截图/{episodeId}'}}
    with offline_api(settings, repo, originals, routes=()) as client:
        revision = save_defaults(client, **defaults)
        preview = client.post(route + '/preflight', headers=AUTH).json()
        assert not preview['canQueue'] and any('图片组合' in reason for reason in preview['blockers'])
        assert preview['images'][0]['uploadField'] == 'coverFile'
        assert preview['images'][1]['bucket'] == 'pictures'
        assert preview['images'][1]['objectKey'].startswith('截图/')
        assert '/%E6%88%AA%E5%9B%BE/' in preview['images'][1]['url']
        assert client.post(route + '/confirm', json=revision, headers=AUTH).status_code == 503
        assert not repo.snapshots and repo.confirm_count == 0
    with offline_api(settings, repo, originals) as client:
        assert client.post(route + '/confirm', json=revision, headers=AUTH).status_code == 202
        key, = repo.snapshots
        snapshot = repo.get(key)
        assert [img['objectKey'] for img in preview['images']] == [img.object_key for img in (snapshot.cover, *snapshot.gallery)]


def test_unknown_site_contract_blocks_queue_and_describes_side_effects(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals, capabilities=False) as client:
        route = f'/api/publish/{draft.id}'
        revision = save_defaults(client, shots={'mode': 'r2', 'directory': 'work', 'path': ''})
        preview = client.post(route + '/7/preflight', headers=AUTH).json()
        assert preview['canQueue'] is False
        assert any('有序' in reason for reason in preview['blockers'])
        assert any('逐集下载' in reason for reason in preview['blockers'])
        assert preview['mediaEffects']['publicR2Images'] == ['gallery']
        assert preview['mediaEffects']['privateR2Originals'] and preview['mediaEffects']['bunnyUpload']
        assert client.post(route + '/7/confirm', headers=AUTH, json=revision).status_code == 503
        assert not repo.snapshots and client.post(route + '/7/public', headers=AUTH).status_code == 409


def test_upload_stops_after_original_claim_expires(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
    key, = repo.snapshots
    first = repo.get(key).episodes[0]
    step = StepKey(kind='bunny_upload', subject=str(first.episode_id))
    jobs = repo.job_service()
    use(jobs, key, 'site_preflight', disposition='absent')
    jobs.complete(jobs.claim(key, StepKey(kind='source', subject=step.subject)), Files().source(first))

    class BunnyWithExpiredLease(Bunny):
        def upload_offset(self, *args):
            repo.now += timedelta(minutes=2)
            return super().upload_offset(*args)

    bunny = BunnyWithExpiredLease()
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), adapter(FakeHTTP(repo.get(key))))
    executor._execute(jobs.claim(key, step))
    assert all(not data for data in bunny.uploads.values())
    assert jobs.status(key).by_step(step).status == 'unknown'


def test_lost_heartbeat_stops_write_even_when_database_clock_has_not_advanced(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
    key, = repo.snapshots
    first = repo.get(key).episodes[0]
    step = StepKey(kind='r2_original', subject=str(first.episode_id))
    jobs = repo.job_service()
    use(jobs, key, 'site_preflight', disposition='absent')
    jobs.complete(jobs.claim(key, StepKey(kind='source', subject=step.subject)), Files().source(first))
    lost = Event()

    class R2WithLostLease(R2):
        def head(self, *args):
            lost.set()
            return super().head(*args)

    r2 = R2WithLostLease()
    executor = PublishExecutor(jobs, Files(), PublishMedia(Bunny(), r2), adapter(FakeHTTP(repo.get(key))))
    executor._execute(jobs.claim(key, step), lost)
    assert not r2.writes


def test_recover_only_wakes_unknown_and_returns_saved_status(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
    key, = repo.snapshots
    first = repo.get(key).episodes[0]
    jobs = repo.job_service()
    use(jobs, key, 'site_preflight', disposition='absent')
    source = StepKey(kind='source', subject=str(first.episode_id))
    jobs.complete(jobs.claim(key, source), Files().source(first))
    original = StepKey(kind='r2_original', subject=source.subject)
    claim = jobs.claim(key, original)
    jobs.checkpoint(claim, {'phase': 'r2_complete', 'uploaded_bytes': 2, 'size': len(first.asset_id)})
    jobs.abandon(claim, reason='等待可信回执', retry_at=repo.now + timedelta(minutes=1))
    route = f'/api/publish/{draft.id}/7'
    with offline_api(api_settings(), repo, originals, capabilities=False) as client:
        assert client.post(route + '/recover', params={'kind': 'r2_original', 'subject': original.subject}).status_code == 401
        assert client.post(route + '/recover', params={'kind': 'source', 'subject': original.subject}, headers=AUTH).status_code == 409
        wake = client.post(route + '/recover', params={'kind': 'r2_original', 'subject': original.subject},
                           headers=AUTH, json={'receipt': {'size': 999}})
        assert wake.status_code == 202
        status = client.get(route, headers=AUTH).json()
        assert status == client.get('/api/publish', headers=AUTH).json()['items'][0]
        row = next(row for row in status['steps'] if row['kind'] == original.kind and row['subject'] == original.subject)
        assert row['status'] == 'unknown' and row['action'] == 'reconcile' and row['retryAt'] is None
        assert row['progress'] == {'uploaded_bytes': 2, 'size': len(first.asset_id)}
        assert row['recoveryAction'] == 'reconcile'
        assert all(step['action'] != 'execute' for step in status['steps'])
        assert status['episodes'][0]['originalCacheUrl'] == f'/api/assets/{first.asset_id}/original-cache'
    assert 'completion_requested' not in jobs.status(key).by_step(original).state.checkpoint
    with offline_api(api_settings(), repo, originals) as client:
        assert client.post(route + '/recover', params={'kind': 'r2_original', 'subject': original.subject},
                           headers=AUTH).status_code == 202
    claim = jobs.claim(key, original)
    assert claim.checkpoint['completion_requested'] is True
    jobs.checkpoint(claim, {'complete_replayed': True})
    with pytest.raises(ValueError, match='not authorized'):
        jobs.checkpoint(claim, {'complete_replayed': True})


@pytest.mark.parametrize('failure_status', [5, 6])
def test_bunny_processing_failure_stops_polling_and_only_rechecks_the_same_video(sample, failure_status):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(api_settings(), repo, originals) as client:
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        snapshot = repo.get(key)
        subject = str(snapshot.episodes[0].episode_id)
        step = StepKey(kind='bunny_ready', subject=subject)
        jobs = repo.job_service()
        use(jobs, key, 'site_preflight', disposition='absent')

        class FailedBunny(Bunny):
            remote_status = failure_status

            def get_video(self, library, video_id):
                video = super().get_video(library, video_id)
                return replace(video, status=self.remote_status) if video else None

        bunny = FailedBunny()
        r2 = R2()
        executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), adapter(FakeHTTP(snapshot)))
        drain(executor, key)
        failed = jobs.status(key).by_step(step)
        assert (failed.status, failed.action, failed.state.retry_at) == ('failed', 'blocked', None)
        saved = client.get(route, headers=AUTH).json()['steps']
        projected = next(row for row in saved if row['kind'] == 'bunny_ready' and row['subject'] == subject)
        assert projected['recoveryAction'] == 'retry' and '处理失败' in projected['reason']
        progress = next(row['progress'] for row in saved if row['kind'] == 'r2_original' and row['subject'] == subject)
        size = len(snapshot.episodes[0].asset_id.encode())
        assert progress == {'size': size, 'uploaded_bytes': size}
        repo.now += timedelta(minutes=5)
        assert not executor.run_one(key)
        writes = bunny.write_offsets.copy(), bunny.routes.copy(), r2.writes.copy()
        assert client.post(route + '/recover', params={'kind': step.kind, 'subject': subject}, headers=AUTH).status_code == 202
        bunny.remote_status = 4
        assert executor.run_one(key)
        assert jobs.status(key).by_step(step).status == 'succeeded'
        assert (bunny.write_offsets, bunny.routes, r2.writes) == writes


def test_missing_gallery_attachment_blocks_site_draft(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
    key, = repo.snapshots
    snap = repo.get(key)
    bunny, site, files = Bunny(), Site(snap), Files()
    bunny.encoding = False
    files.missing_image = snap.gallery[-1].attachment_id
    jobs = repo.job_service(download_registration=True, require_publication_approval=True)
    drain(PublishExecutor(jobs, files, PublishMedia(bunny, R2()), adapter(site.http, 'site', 'site'), site), key)
    assert jobs.status(key).by_step(StepKey(kind='site_draft')).action == 'blocked'
    assert not site.http.calls and not site.downloads and not site.publishes


@pytest.mark.parametrize('failure', ['expired', 'incompatible', 'different_site', 'different_library'])
def test_unavailable_capability_keeps_history_readable_and_blocks_new_writes(sample, failure):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    route = f'/api/publish/{draft.id}'
    with offline_api(settings, repo, originals) as client:
        for version in (6, 7):
            assert client.post(f'{route}/{version}/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
    with offline_api(settings, repo, originals) as client:
        if failure == 'expired':
            repo.now = repo.expires
        elif failure == 'incompatible':
            repo.reported = repo.reported.model_copy(update={'draft': False})
        elif failure in ('different_site', 'different_library'):
            field, value = ('site', 'https://other.example.test') if failure == 'different_site' else ('bunny_library', '23')
            repo.reported = repo.reported.model_copy(update={'target': repo.reported.target.model_copy(update={field: value})})
        assert not client.post(f'{route}/8/preflight', headers=AUTH).json()['canQueue']
        assert client.post(f'{route}/8/confirm', headers=AUTH).status_code == 503
        assert client.post(f'{route}/7/public', headers=AUTH).status_code == 409
        assert client.get(f'{route}/versions').status_code == 401
        capability = client.get('/api/publish/capability', headers=AUTH).json()
        assert not capability['ready'] and not capability['confirmedUrlRoutes']
        page = client.get(f'{route}/versions?limit=1', headers=AUTH).json()
        assert page['next'] == 7 and page['items'][0]['version'] == 7
        status = client.get(f'{route}/7', headers=AUTH).json()
        assert not status['canPublish']
        assert {'execute'}.isdisjoint(step['action'] for step in status['steps'])
        page = client.get(f'{route}/versions?before=7', headers=AUTH).json()
        assert page['next'] is None and page['items'][0]['version'] == 6 and page['items'][0]['superseded']
        assert len(repo.snapshots) == 2


def test_freeze_uses_existing_routes_for_preflight_after_defaults_change(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(api_settings(), repo, originals) as client:
        path = '/api/publish/image-defaults'
        initial = client.get(path, headers=AUTH).json()
        assert client.get(path).status_code == 401
        assert client.put(path, json=initial).status_code == 401
        assert client.put(path, headers=AUTH, json={**initial, 'cover': {'mode': 'r2', 'path': '../x'}}).status_code == 422
        assert client.post(route + '/confirm', headers=AUTH).status_code == 409
        before = client.post(route + '/preflight', headers=AUTH).json()
        revision = save_defaults(client, cover={'mode': 'r2', 'directory': 'work', 'path': ''})
        assert revision == {'serviceRevision': 0, 'defaultsRevision': 1}
        assert client.put(path, headers=AUTH, json=initial).status_code == 409
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': before['defaultsRevision']}).status_code == 409
        first = client.post(route + '/preflight', headers=AUTH).json()
        assert first['canQueue'] and first['images'][0]['mode'] == 'r2'
        assert first['images'][1]['uploadField'] == 'screenshotFiles'
        assert not repo.snapshots
        assert save_defaults(client) == revision
        assert client.post(route + '/confirm', json=revision, headers=AUTH).status_code == 202
        assert save_defaults(client, cover=initial['cover']) == {'serviceRevision': 0, 'defaultsRevision': 2}
        assert client.post(route + '/confirm', json=revision, headers=AUTH).status_code == 202
        saved = client.post(route + '/preflight', headers=AUTH).json()
        assert saved['alreadyQueued'] and not saved['canQueue'] and saved['images'] == first['images']
        assert saved['defaultsRevision'] == 1
        assert client.get(route, headers=AUTH).json()['defaultsRevision'] == 1
        key, = repo.snapshots
        current = repo.get(key)
        old_payload = current.model_dump(mode='json', exclude={'image_defaults_revision'})
        assert type(current).model_validate(old_payload).image_defaults_revision is None
        draft.routes = Routes(shots=Route(mode='r2', path='override/{episodeId}'))
        new_route = route.removesuffix('/7') + '/8'
        preview = client.post(new_route + '/preflight', headers=AUTH).json()
        assert preview['images'][0]['mode'] == 'site' and preview['images'][1]['objectKey'].startswith('override/')
        assert client.post(new_route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 2}).json()['images'] == preview['images']


def test_preflight_and_confirmation_share_missing_original_cache_blocker(sample, monkeypatch):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)

    def missing_cache(*_):
        raise ValueError('第 1 集的已核验原片缓存当前不可读。')

    monkeypatch.setattr(repo, 'check_original_cache', missing_cache)
    with offline_api(api_settings(), repo, originals) as client:
        route = f'/api/publish/{draft.id}/7'
        preview = client.post(route + '/preflight', headers=AUTH).json()
        assert not preview['canQueue'] and len(preview['images']) == len(draft.frames) + 1
        confirmed = client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': preview['defaultsRevision']})
        assert confirmed.status_code == 422 and confirmed.json()['detail'] in preview['blockers']
        assert not repo.snapshots


@pytest.mark.parametrize('failure', ['expired', 'route_removed', 'worker_replaced'])
def test_worker_gate_is_checked_again_after_claim_before_media_write(sample, failure):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    with offline_api(settings, repo, originals) as client:
        revision = save_defaults(client, cover={'mode': 'r2', 'directory': 'work', 'path': ''})
        assert client.post(f'/api/publish/{draft.id}/7/confirm', json=revision, headers=AUTH).status_code == 202
    key, = repo.snapshots
    snap = repo.get(key)
    episode = snap.episodes[0]
    step = StepKey(kind='r2_original', subject=str(episode.episode_id))
    jobs = repo.job_service(write_allowed=lambda snap: PublishAccess(
        PublishTarget.from_settings(settings), repo.capability()).allows(snap))
    use(jobs, key, 'site_preflight', disposition='absent')
    jobs.complete(jobs.claim(key, StepKey(kind='source', subject=step.subject)), Files().source(episode))

    class R2WithRevokedCapability(R2):
        def head(self, *args):
            if failure == 'expired':
                repo.expires = repo.now
            elif failure == 'route_removed':
                repo.reported = repo.reported.model_copy(update={'url_routes': frozenset()})
            else:
                repo.reported = None
            return super().head(*args)

    r2 = R2WithRevokedCapability()
    executor = PublishExecutor(jobs, Files(), PublishMedia(Bunny(), r2), adapter(FakeHTTP(snap)))
    executor._execute(jobs.claim(key, step))
    assert not r2.writes


def test_database_capability_read_is_fenced_and_invalid_payload_fails_closed():
    conn = Mock()
    instance_id = uuid4()
    row = conn.execute.return_value.fetchone
    status = PublishCapability(target=PublishTarget.from_settings(api_settings()), configured=True, draft=True,
                               download=True, publication=True, url_routes=[])
    row.return_value = {'payload': status.model_dump(mode='json')}
    store = PostgresPublishStore(conn)
    assert store.capability(instance_id) == status
    sql, bindings = conn.execute.call_args.args
    assert 'expires_at > clock_timestamp()' in sql and bindings == (instance_id, instance_id)
    assert 'instance_id = %s' in sql
    row.return_value = {'payload': {**row.return_value['payload'], 'protocol': 2}}
    assert store.capability() is None


def test_shutdown_revokes_capability_while_worker_can_still_be_finishing_a_request(monkeypatch):
    stop, revoked = Event(), Event()
    instance_id = uuid4()
    conn = Mock()
    repo = Mock()

    def expire(owner):
        assert owner == instance_id
        revoked.set()

    repo.expire_capability.side_effect = expire
    monkeypatch.setattr(publish_entry, 'connect', lambda _: conn)
    monkeypatch.setattr(publish_entry, 'PostgresPublishStore', lambda _: repo)
    with publish_entry.capability_heartbeat('offline-only', stop, instance_id, Mock()) as lost:
        stop.set()
        assert revoked.wait(2)
        assert not lost.is_set() and not repo.renew_capability.called
    conn.close.assert_called_once_with()


def test_unconfigured_image_bucket_blocks_r2_route_and_preserves_site_targets(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    route = f'/api/publish/{draft.id}/7'
    invalid = replace(api_settings(), r2_image_bucket='originals')
    with offline_api(invalid, repo, originals) as client:
        revision = save_defaults(client, shots={'mode': 'r2', 'directory': 'work', 'path': ''})
        preview = client.post(route + '/preflight', headers=AUTH).json()
        assert not preview['canQueue'] and preview['images'][0]['uploadField'] == 'coverFile'
        assert all('blocker' in row for row in preview['images'][1:])
        assert client.post(route + '/confirm', json=revision, headers=AUTH).status_code == 422
        revision = save_defaults(client, shots={'mode': 'site', 'directory': 'work', 'path': ''})
        assert client.post(route + '/confirm', json=revision, headers=AUTH).status_code == 202


def test_approved_worker_publication_stops_if_capability_expires_during_readback(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    route = f'/api/publish/{draft.id}/7'
    with offline_api(settings, repo, originals) as api:
        assert api.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        snapshot = repo.get(key)
        fake_site = Site(snapshot)
        fake_site.last_download_missing = False
        bunny = Bunny()
        bunny.encoding = False
        jobs = repo.job_service(download_registration=True, require_publication_approval=True,
                                write_allowed=lambda snap: PublishAccess(repo.reported.target,
                                                                         repo.capability()).allows(snap))
        use(jobs, key, 'site_preflight', disposition='absent', read_contract=SITE_PREFLIGHT_CONTRACT)
        executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), adapter(fake_site.http), fake_site)
        for ep in snapshot.episodes:
            step = StepKey(kind='bunny_upload', subject=str(ep.episode_id))
            jobs.complete(jobs.claim(key, StepKey(kind='source', subject=step.subject)), Files().source(ep))
            executor._execute(jobs.claim(key, step))
            for row in fake_site.http.data['episodes']:
                if row['sourceEpisodeKey'] == step.subject:
                    row['bunnyVideoId'] = jobs.status(key).by_step(step).state.receipt.data['video_id']
        drain(executor, key)
        assert api.post(route + '/public', headers=AUTH).status_code == 202
        readback = fake_site.readiness

        def expire_on_readback(snap, receipts, *, before_write):
            result = readback(snap, receipts, before_write=before_write)
            repo.expires = repo.now
            return result

        fake_site.readiness = expire_on_readback
        assert executor.run_one(key)
        assert not fake_site.publishes
        assert not api.get(route, headers=AUTH).json()['published']


def test_confirmation_requires_ready_verified_original_and_existing_cache(tmp_path, monkeypatch):
    asset = SimpleNamespace(id=uuid4())
    draft = SimpleNamespace(episodes=[SimpleNamespace(asset=str(asset.id))])
    verified = {'size': 5, 'checksum': digest(b'video')}
    state = {'state': 'failed', 'verified': verified}
    monkeypatch.setattr(publish_runtime, 'PgIntakeStore', lambda conn: SimpleNamespace(asset=lambda _: asset))
    monkeypatch.setattr(publish_runtime, 'PgOriginalJobs', lambda conn: SimpleNamespace(
        get=lambda _: state, frozen_identity=lambda _: None))
    with pytest.raises(ValueError, match='第 1 集原片缓存恢复失败'):
        publish_runtime.originals_for(None, draft)
    state['state'] = 'queued'
    with pytest.raises(ValueError, match='第 1 集原片等待缓存'):
        publish_runtime.originals_for(None, draft)
    state['state'] = 'ready'
    originals = publish_runtime.originals_for(None, draft)
    assert originals[str(asset.id)].checksum == verified['checksum']
    with pytest.raises(ValueError, match='已核验原片缓存当前不可读'):
        publish_runtime.require_cached_originals(draft, originals, tmp_path)
    (tmp_path / f'{asset.id}.mp4').write_bytes(b'video')
    publish_runtime.require_cached_originals(draft, originals, tmp_path)


def test_production_preflight_and_confirmation_verify_bytes_and_frozen_history(sample, tmp_path, monkeypatch):
    draft, _, _ = sample
    draft.bunnyPersonId = 'person'
    draft.frames.clear()
    assets = {str(asset_id): SimpleNamespace(id=asset_id) for asset_id in (uuid4(), uuid4(), uuid4())}
    evidence = {'size': 5, 'checksum': digest(b'video')}
    current = {asset: dict(evidence) for asset in assets}
    first, *_ = assets
    current[first].pop('checksum')  # 升级前只保存了大小，成功源回执补足可信摘要。
    frozen = dict(evidence)
    monkeypatch.setattr(publish_runtime, 'PgIntakeStore', lambda conn: SimpleNamespace(asset=lambda key: assets[str(key)]))
    monkeypatch.setattr(publish_runtime, 'PgOriginalJobs', lambda conn: SimpleNamespace(
        get=lambda key: {'state': 'ready', 'verified': current[str(key)]},
        frozen_identity=lambda key: frozen if str(key) == first else None))
    for episode, asset in zip(draft.episodes, assets, strict=True):
        episode.asset = asset
        (tmp_path / f'{asset}.mp4').write_bytes(b'video')
    damaged = tmp_path / f'{first}.mp4'
    repo = Repository(draft)
    repo.check_original_cache = PostgresPublishStore.check_original_cache
    settings = replace(api_settings(), media_cache_dir=tmp_path)
    change_during_confirm = False

    def load(conn, saved):
        if change_during_confirm and repo.confirm_count:
            damaged.write_bytes(b'other')
        return publish_runtime.originals_for(conn, saved)

    with offline_api(settings, repo, {}, load_originals=load) as client:
        route = f'/api/publish/{draft.id}/7'
        body = {'serviceRevision': 0, 'defaultsRevision': 0}
        assert client.post(route + '/preflight', headers=AUTH).json()['canQueue']
        damaged.write_bytes(b'other')
        preview = client.post(route + '/preflight', headers=AUTH).json()
        assert not preview['canQueue'] and any('第 1 集' in reason and '摘要' in reason for reason in preview['blockers'])
        assert client.post(route + '/confirm', headers=AUTH, json=body).status_code == 422
        damaged.write_bytes(b'video')
        current[first]['checksum'] = digest(b'other')
        preview = client.post(route + '/preflight', headers=AUTH).json()
        assert not preview['canQueue'] and any('冻结身份不一致' in reason for reason in preview['blockers'])
        assert client.post(route + '/confirm', headers=AUTH, json=body).status_code == 422
        current[first].pop('checksum')
        change_during_confirm = True
        assert client.post(route + '/confirm', headers=AUTH, json=body).status_code == 422
        assert not repo.snapshots
        change_during_confirm = False
        damaged.write_bytes(b'video')
        assert client.post(route + '/confirm', headers=AUTH, json=body).status_code == 202
        snapshot, = map(repo.get, repo.snapshots)
        assert snapshot.episodes[0].original.checksum == evidence['checksum']


@pytest.mark.parametrize('kind', ['r2_original', 'bunny_upload'])
def test_publish_worker_recovers_original_and_uploads_verified_bytes(sample, tmp_path, monkeypatch, kind):
    draft, _, _ = sample
    draft.bunnyPersonId = 'person'
    draft.frames.clear()
    assets = [str(uuid4()) for _ in draft.episodes]
    for episode, asset in zip(draft.episodes, assets, strict=True):
        episode.asset = asset
        (tmp_path / f'{asset}.mp4').write_bytes(asset.encode())
    originals = {asset: Original(ref=asset, version=f'intake:{asset}') for asset in assets}
    settings = replace(api_settings(), media_cache_dir=tmp_path, attachment_dir=tmp_path / 'attachments')
    repo = Repository(draft)
    files = publish_runtime.PublishFiles(None, settings)
    monkeypatch.setattr(publish_runtime, 'video_timeline_ms', lambda _: 1000)
    with offline_api(settings, repo, originals) as client:
        route = f'/api/publish/{draft.id}/7'
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        snapshot = repo.get(key)
        episode = snapshot.episodes[0]
        subject = str(episode.episode_id)
        step = StepKey(kind=kind, subject=subject)
        jobs = repo.job_service(require_verified_originals=True)
        use(jobs, key, 'site_preflight', disposition='absent')
        r2, bunny = R2(), Bunny()
        executor = PublishExecutor(jobs, files, PublishMedia(bunny, r2), adapter(FakeHTTP(snapshot)))
        assert executor.run_one(key)
        source_step = StepKey(kind='source', subject=subject)
        source = jobs.status(key).by_step(source_step).state
        assert source.status == 'succeeded'
        path = tmp_path / f'{episode.asset_id}.mp4'
        body = path.read_bytes()
        checked = []
        verify = publish_runtime.OriginalContent.hash_reader

        def track(original, handle):
            checked.append(handle)
            return verify(original, handle)

        monkeypatch.setattr(publish_runtime.OriginalContent, 'hash_reader', track)
        actual_upload = executor.media.run

        def upload(*args, **kwargs):
            assert kwargs['file'] is checked[-1] and kwargs['file'].tell() == 0
            assert kwargs['source_receipt'] == source.receipt
            return actual_upload(*args, **kwargs)

        monkeypatch.setattr(executor.media, 'run', upload)
        params = {'kind': kind, 'subject': subject}
        damaged = b'x' * len(body)
        cases = [({}, damaged), ({'checksum': None}, body), ({'checksum': digest(damaged)}, body),
                 ({'source_version': 'wrong'}, body), ({'size': len(body) + 1}, body)]
        for changed_receipt, content in cases:
            path.write_bytes(content)
            jobs.receipts.put(key, source.model_copy(update={'receipt': Receipt(data={**source.receipt.data, **changed_receipt})}))
            executor._execute(jobs.claim(key, step))
            state = next(row for row in client.get(route, headers=AUTH).json()['steps']
                         if (row['kind'], row['subject']) == (kind, subject))
            assert state['status'] == 'failed' and state['originalUnavailable'] and state['recoveryAction'] == 'retry'
            assert not r2.writes and not bunny.uploads and not bunny.videos
            assert client.post(route + '/recover', headers=AUTH, params=params).status_code == 202
        jobs.receipts.put(key, source)
        executor._execute(jobs.claim(key, step))
        assert jobs.status(key).by_step(step).status == 'succeeded'
        assert all(handle.closed for handle in checked)
        if kind == 'bunny_upload':
            assert list(bunny.uploads.values()) == [body]
        else:
            assert r2.objects['originals', episode.object_key].checksum == digest(body)


def test_worker_uses_trusted_legacy_evidence_without_enabling_legacy_writes(sample, tmp_path, monkeypatch):
    draft, _, config = sample
    draft.frames.clear()
    draft.bunnyPersonId = 'person'
    originals = {}
    for episode in draft.episodes:
        episode.asset = str(uuid4())
        originals[episode.asset] = Original(ref=episode.asset, version=f'intake:{episode.asset}')
        (tmp_path / f'{episode.asset}.mp4').write_bytes(b'video')
    repo = Repository(draft)
    config = config.model_copy(update={'bunny_collections': {'person': 'collection'}})
    snapshot = repo.job_service().confirm('https://site.example.test', 7, draft, originals, config)
    episode = snapshot.episodes[0]
    step = StepKey(kind='source', subject=str(episode.episode_id))
    evidence = {}
    monkeypatch.setattr(publish_runtime, 'PgOriginalJobs', lambda _: SimpleNamespace(
        frozen_identity=lambda _: {'size': 5}, verification=lambda _: evidence))
    monkeypatch.setattr(publish_runtime, 'video_timeline_ms', lambda _: 1000)
    settings = replace(api_settings(), media_cache_dir=tmp_path, attachment_dir=tmp_path / 'attachments')
    jobs = repo.job_service(require_verified_originals=True)
    bunny, r2 = Bunny(), R2()
    executor = PublishExecutor(jobs, publish_runtime.PublishFiles(None, settings), PublishMedia(bunny, r2),
                               adapter(FakeHTTP(snapshot)))
    with offline_api(settings, repo, originals) as client:
        assert executor.run_one(snapshot.key)
        state = jobs.status(snapshot.key).by_step(step).state
        assert state.status == 'failed' and '可信' in state.reason
        evidence['checksum'] = digest(b'video')
        path = f'/api/publish/{draft.id}/7/recover'
        assert client.post(path, headers=AUTH, params={'kind': step.kind, 'subject': step.subject}).status_code == 202
        assert executor.run_one(snapshot.key)
        state = jobs.status(snapshot.key).by_step(step).state
        assert state.status == 'succeeded' and state.receipt.data['checksum'] == evidence['checksum']
        assert jobs.status(snapshot.key).by_step(StepKey(kind='r2_original', subject=step.subject)).action == 'blocked'
        assert not r2.writes and not bunny.uploads and not bunny.videos


def test_missing_original_stops_until_operator_recovers_from_cache(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as client:
        route = f'/api/publish/{draft.id}/7'
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        snapshot = repo.get(key)
        step = StepKey(kind='source', subject=str(snapshot.episodes[0].episode_id))
        jobs = repo.job_service()
        use(jobs, key, 'site_preflight', disposition='absent')
        r2 = R2()

        class MissingFiles(Files):
            def source(self, episode):
                raise publish_runtime.OriginalUnavailable('请恢复原片缓存。')

        executor = PublishExecutor(jobs, MissingFiles(), PublishMedia(Bunny(), r2), adapter(FakeHTTP(snapshot)))
        executor._execute(jobs.claim(key, step))
        repo.now += timedelta(days=1)
        status = jobs.status(key).by_step(step)
        assert status.status == 'failed' and status.action == 'blocked' and status.state.retry_at is None
        assert not r2.writes
        repo.expires = repo.now + timedelta(days=1)
        failed = next(p for p in client.get(route, headers=AUTH).json()['steps']
                      if p['kind'] == 'source' and p['subject'] == step.subject)
        assert failed['originalUnavailable'] and failed['recoveryAction'] == 'retry'
        recovered = client.post(route + '/recover', params={'kind': 'source', 'subject': step.subject}, headers=AUTH)
        assert recovered.status_code == 202
        executor.files = Files()
        executor._execute(jobs.claim(key, step))
        assert jobs.status(key).by_step(step).status == 'succeeded'
