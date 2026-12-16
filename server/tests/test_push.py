from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app


def test_production_catalog_never_substitutes_mock(tmp_path):
    from fastapi import FastAPI
    from app.push_api import push_router
    app=FastAPI()
    app.include_router(push_router(Settings('offline',tmp_path),None,lambda:None))
    c=TestClient(app)
    assert c.get('/api/push/metadata').status_code==503
    assert c.get('/api/push/bunny/collections').status_code==503


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(Settings('postgresql://127.0.0.1:1/test', tmp_path, operator_token='sample-operator-for-tests')))


def test_catalog_requires_session_then_returns_mock_site_ids(client):
    assert client.get('/api/push/metadata').status_code == 401
    assert client.post('/api/session', json={'token': 'sample-operator-for-tests'}).status_code == 204
    response = client.get('/api/push/metadata')
    assert response.status_code == 200, response.text
    assert {d['key'] for d in response.json()['dimensions']} >= {'person', 'category', 'tag', 'playstyle', 'outfit', 'release_region'}


def test_catalog_distinguishes_empty_from_invalid_upstream():
    from app.site_metadata import parse_catalog

    assert parse_catalog({'code': 0, 'data': {'dimensions': []}}).dimensions == []
    for bad in ({'code': 403, 'data': {'dimensions': []}}, {'code': 0, 'data': {}}, {'code': 0, 'data': {'dimensions': None}}):
        with pytest.raises(ValueError):
            parse_catalog(bad)


def test_catalog_endpoint_failure_can_be_retried_and_empty_is_success(client, monkeypatch):
    from app import push_api
    from app.site_metadata import Catalog

    def fail(*args):
        raise TimeoutError('synthetic upstream failure')

    client.post('/api/session', json={'token': 'sample-operator-for-tests'})
    monkeypatch.setattr(push_api, 'read_catalog', fail)
    response = client.get('/api/push/metadata')
    assert response.status_code == 502 and '重试' in response.json()['detail']
    monkeypatch.setattr(push_api, 'read_catalog', lambda *args: Catalog(dimensions=[]))
    response = client.get('/api/push/metadata')
    assert response.status_code == 200 and response.json() == {'dimensions': []}


def test_routed_job_gates_missing_mapping_and_passes_collection_to_each_upload():
    from app.bunny import MissingCollection, MockBunny
    from app.drafts import Draft
    from app.publish_jobs import JobService, Original, Receipt, Settings, StepKey
    from tests.samples import sample_draft
    from tests.test_publish_jobs_flow import JsonStore, ready_episode, use

    draft, _ = sample_draft(with_routes=False)
    draft = Draft.model_validate({**draft.doc(), 'bunnyPersonId': 'person-a'})
    originals = {e.asset: Original(ref=e.asset, version='v1') for e in draft.episodes}
    settings = Settings(download_bucket='originals', bunny_library='sandbox')
    store = JsonStore()
    service = JobService(store, store)
    with pytest.raises(MissingCollection, match='未配置'):
        service.confirm('demo', 1, draft, originals, settings)
    bunny = MockBunny()
    collection = bunny.create_collection(settings.bunny_library, 'person-a', '阿禾')
    settings = settings.model_copy(update={'bunny_collections': {'person-a': collection}})
    snapshot = service.confirm('demo', 1, draft, originals, settings)
    use(service, snapshot.key, 'site_preflight', disposition='absent')
    for episode in snapshot.episodes:
        ready_episode(service, snapshot, episode, until='r2_original')
        claim = service.claim(snapshot.key, StepKey(kind='bunny_upload', subject=str(episode.episode_id)))
        inputs = service.bunny_upload_input(claim)
        assert inputs['collection_id'] == collection
        uploaded = bunny.upload_episode(**inputs)
        with pytest.raises(ValueError, match='collection_id'):
            service.complete(claim, Receipt(data={'library': settings.bunny_library, 'collection_id': 'elsewhere', 'video_id': uploaded['videoId']}))
        service.complete(claim, Receipt(data={'library': settings.bunny_library, 'collection_id': uploaded['collectionId'], 'video_id': uploaded['videoId']}))


def test_mock_bunny_requires_mapping_then_routes_and_reuses_explicit_directory():
    from app.bunny import MockBunny, MissingCollection, route_collection

    bunny = MockBunny()
    with pytest.raises(MissingCollection, match='未配置'):
        route_collection('person-a', {})
    collection = bunny.create_collection('sandbox', 'person-a', '阿禾')
    assert collection == bunny.create_collection('sandbox', 'person-a', '阿禾')
    destination = route_collection('person-a', {'person-a': collection})
    first = bunny.upload_episode('sandbox', destination, 'episode-1', 'original-v1')
    assert first['collectionId'] == collection
    assert first == bunny.upload_episode('sandbox', destination, 'episode-1', 'original-v1')


def test_selected_ids_round_trip_and_enter_frozen_site_submission():
    from app.drafts import Draft, from_rows, to_rows
    from app.publish_jobs.snapshot import Original, Settings, SnapshotKey, freeze
    from app.publish_jobs.service import _draft_payload, _s
    from tests.samples import sample_draft
    from types import SimpleNamespace

    draft, types = sample_draft()
    selected = {'categoryIds': ['category-snow'], 'tagIds': [], 'personIds': ['person-a'], 'auxiliary': {'release_region': ['region-local']}}
    draft = Draft.model_validate({**draft.doc(), 'metadata': {**selected, 'price': '12.30'}, 'bunnyPersonId': 'person-a',
                                  'permission': '付费', 'date': '2026-12-06'})
    rows = to_rows('collection', draft)
    restored = from_rows(rows['draft'], rows['episodes'], rows['frames'], types)
    assert restored.doc() == draft.doc()
    snapshot = freeze(SnapshotKey(site='demo', work_id=draft.id, version=1), restored,
                      {e.asset: Original(ref=e.asset, version='1') for e in draft.episodes},
                      Settings(download_bucket='private', bunny_library='mock', bunny_collections={'person-a': 'collection-a'}, image_bucket='public', image_domain='images.example.invalid'), None)
    assert snapshot.bunny_collection_id == 'collection-a'
    # 发布请求读取冻结的站点元数据与源更新日。
    states = {(snapshot.key, _s('bunny_ready', e.episode_id)): SimpleNamespace(receipt=SimpleNamespace(data={'video_id': 'mock-video'})) for e in snapshot.episodes}
    payload = _draft_payload(snapshot, states)
    assert {k: payload[k] for k in selected} == selected
    assert payload['price'] == 12.30 and payload['permission'] == 'PAY'
    assert payload['sourceUpdatedOn'] == '2026-12-06'
