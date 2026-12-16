from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Lock
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import push_api
from app.bunny import BunnyStream, MockBunny, match_collection
from app.config import Settings
from app.main import create_app


class DirectoryDB:
    def __init__(self):
        self.lock = Lock()
        self.contending = Event()
        self.mappings = {}
        self.creations = {}

    @contextmanager
    def connect(self):
        release = False

        def execute(sql, args):
            nonlocal release
            if 'pg_advisory_lock' in sql:
                if self.lock.locked():
                    self.contending.set()
                assert self.lock.acquire(timeout=4)
                release = True
                return
            if 'pg_advisory_xact_lock' in sql:
                return
            if sql.startswith('SELECT person_id, collection_id'):
                return [{'person_id': p, 'collection_id': c} for p, c in self.mappings.items()]
            if sql.startswith('SELECT person_id, name'):
                _, person, name, _ = args
                rows = [r for p, r in self.creations.items()
                        if p == person or (r['name'] == name and r['collection_id'] is None)]
                return SimpleNamespace(fetchall=lambda: sorted(rows, key=lambda row: row['person_id'] != person))
            if sql.startswith('INSERT INTO bunny_collection_creations'):
                _, person, name, previous = args
                self.creations[person] = {'person_id': person, 'name': name, 'previous_ids': previous.obj, 'collection_id': None}
                return SimpleNamespace(fetchone=lambda: {'person_id': person})
            if sql.startswith('UPDATE bunny_collection_creations'):
                target, _, person = args
                self.creations[person]['collection_id'] = target
                return
            if sql.startswith('INSERT INTO bunny_person_collections'):
                _, person, target = args
                self.mappings[person] = target
                return
            pytest.fail(sql)

        @contextmanager
        def transaction():
            before = self.mappings.copy()
            creates = {person: row.copy() for person, row in self.creations.items()}
            try:
                yield
            except Exception:
                self.mappings, self.creations = before, creates
                raise

        try:
            yield SimpleNamespace(execute=execute, transaction=transaction)
        finally:
            if release:
                self.lock.release()


@pytest.fixture
def directory_api(monkeypatch):
    db = DirectoryDB()
    names = {'person-a': '阿禾', 'person-b': '阿禾', 'person-c': '另一人'}
    rows = []
    monkeypatch.setattr(push_api, 'read_catalog', lambda *args: SimpleNamespace(person_name=names.get))
    monkeypatch.setattr(BunnyStream, 'list_collections', lambda *args: rows.copy())
    import secrets
    config = Settings('offline-only', 'unused', bunny_access_key=secrets.token_urlsafe(), bunny_library='123',
                      site_base_url='https://site.invalid', site_script_token=secrets.token_urlsafe())
    app = FastAPI()
    app.include_router(push_api.push_router(config, db.connect, lambda: None))
    return app, db, names, rows


def test_concurrent_directory_requests_bind_a_single_creation(directory_api, monkeypatch):
    app, db, _, rows = directory_api
    started = Event()
    target = {'id': str(UUID(int=1)), 'name': '阿禾'}
    calls = []

    def create(*args):
        calls.append(args[1:])
        assert db.creations['person-a']['collection_id'] is None
        started.set()
        assert db.contending.wait(4)
        rows.append(target)
        return target

    monkeypatch.setattr(BunnyStream, 'create_collection', create)
    path = '/api/push/bunny/collections/person-a'
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as requests:
        first = requests.submit(client.post, path)
        assert started.wait(4)
        second = requests.submit(client.post, path)
        responses = [first.result(timeout=5), second.result(timeout=5)]
        assert [r.status_code for r in responses] == [200, 200]
        assert [r.json()['created'] for r in responses] == [True, False]
        assert [r.json()['collectionId'] for r in responses] == [target['id']] * 2
        rows.clear()  # 暂时读不到新目录时也不会重新创建或覆盖绑定。
        assert client.post(path).status_code == 409
    assert calls == [('123', '阿禾')] and db.mappings == {'person-a': target['id']}


@pytest.mark.parametrize('multiple_candidates', [False, True])
def test_lost_directory_receipt_uses_original_name_and_readback(directory_api, monkeypatch, multiple_candidates):
    app, db, names, rows = directory_api
    old = {'id': str(UUID(int=1)), 'name': '阿禾'}
    target = {'id': str(UUID(int=2)), 'name': '阿禾'}
    rows.append(old)
    db.mappings['person-b'] = old['id']
    calls = []

    def create(*args):
        calls.append(args[1:])
        raise TimeoutError

    monkeypatch.setattr(BunnyStream, 'create_collection', create)
    route = '/api/push/bunny/collections'
    with TestClient(app) as client:
        assert client.post(route + '/person-a').status_code == 409
        names['person-a'] = '阿禾新名'
        assert client.post(route + '/person-a').status_code == 409
        assert client.post(route + '/match/person-a').json()['candidateIds'] == []
        rows.append(target)
        assert client.put(route + '/person-c', json={'collectionId': target['id']}).status_code == 409
        if multiple_candidates:
            rows.append({'id': str(UUID(int=3)), 'name': '阿禾'})
            outcome = client.post(route + '/match/person-a').json()
            assert outcome['state'] == 'reconcile' and len(outcome['candidateIds']) == 2
            assert client.put(route + '/person-a', json={'collectionId': target['id']}).status_code == 200
        assert client.post(route + '/match/person-a').json()['collectionId'] == target['id']
        assert client.post(route + '/person-b').json()['collectionId'] == old['id']
    assert calls == [('123', '阿禾')] and db.mappings == {'person-a': target['id'], 'person-b': old['id']}


def test_exact_and_unique_match_preserves_an_explicit_binding():
    rows = [{'id': 'a', 'name': ' 阿禾 '}, {'id': 'b', 'name': '阿禾（备份）'}]
    assert match_collection('阿禾', rows, {}).state == 'matched'
    assert match_collection('阿禾', rows, {}).collection_id == 'a'
    assert match_collection('阿', rows, {}).state == 'missing'
    rows.append({'id': 'c', 'name': '阿禾'})
    assert match_collection('阿禾', rows, {}).state == 'ambiguous'
    assert match_collection('阿禾', rows, {'other-person': 'a'}).state == 'ambiguous'
    saved = match_collection('阿禾', rows, {'person': 'b'}, person_id='person')
    assert (saved.state, saved.collection_id) == ('bound', 'b')


def test_unavailable_mapping_is_not_used_and_occupied_match_is_not_stolen():
    rows = [{'id': 'a', 'name': '阿禾'}]
    assert match_collection('阿禾', rows, {'person': 'deleted'}, person_id='person').collection_id == 'a'
    assert match_collection('阿禾', rows, {'another': 'a'}).state == 'occupied'
    assert match_collection('阿禾', [], {'person': 'deleted'}, person_id='person').state == 'missing'


def test_mock_lists_seeded_and_created_rows_by_library():
    bunny = MockBunny()
    assert '阿禾' in {c['name'] for c in bunny.list_collections('library-one')}
    collection_id = bunny.create_collection('library-one', 'person-b', '小岚')
    created = {'id': collection_id, 'name': '小岚'}
    assert match_collection('小岚', bunny.list_collections('library-one', [created]), {}).collection_id == collection_id
    assert match_collection('小岚', bunny.list_collections('library-two'), {}).state == 'missing'


def test_stream_reads_all_pages_and_preserves_same_names(monkeypatch):
    bunny = BunnyStream('test-only')
    ids = ['d0000000-0000-4000-8000-000000000003', 'd0000000-0000-4000-8000-000000000004']
    pages = []

    def mock_request(library, *, query):
        assert library == '123'
        pages.append(query['page'])
        return {'totalItems': 2, 'items': [{'guid': ids[query['page'] - 1], 'name': '双同名'}]}

    monkeypatch.setattr(bunny, '_request', mock_request)
    rows = bunny.list_collections('123')
    assert pages == [1, 2] and [row['id'] for row in rows] == ids
    assert match_collection('双同名', rows, {}).state == 'ambiguous'


def test_directory_endpoint_requires_auth_and_returns_error_or_empty(tmp_path, monkeypatch):
    settings = Settings(database_url='postgresql://127.0.0.1:1/test', attachment_dir=tmp_path,
                        operator_token='mock-operator-token-only', bunny_access_key='test-only', bunny_library='123')
    attempts = []

    def simulate_fetch(self, library):
        attempts.append(library)
        if len(attempts) == 1:
            raise TimeoutError
        return []

    monkeypatch.setattr(push_api.BunnyStream, 'list_collections', simulate_fetch)
    client = TestClient(create_app(settings))
    assert client.get('/api/push/bunny/collections').status_code == 401
    assert client.post('/api/push/bunny/collections/match/person-a').status_code == 401
    assert not attempts
    assert client.post('/api/session', json={'token': settings.operator_token}).status_code == 204
    assert client.get('/api/push/bunny/collections').status_code == 502
    response = client.get('/api/push/bunny/collections')
    assert response.status_code == 200 and response.json() == {'collections': []}
