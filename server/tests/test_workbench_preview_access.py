import json
from unittest.mock import Mock

from fastapi.testclient import TestClient

from app import main
from app.admin_auth import AdminAuth, MemoryCredentialStore
from app.asset_fields import MemoryFieldStore
from app.assets_api import CacheDirLocator, memory_stores
from app.config import Settings
from app.intake import Media, MemoryIntakeStore, RelayEvent


OPERATOR = 'offline-preview-operator'
SOURCE = {'id': 'test-group', 'kind': 'group', 'name': '测试来源', 'peer': -1001234567890}


def isolate_services(monkeypatch):
    monkeypatch.setenv('WVB_SOURCES', json.dumps([SOURCE]))
    monkeypatch.delenv('WVB_SOURCES_FILE', raising=False)
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '0')
    monkeypatch.setattr(main, 'connect', Mock(side_effect=AssertionError('此用例不应连接数据库')))


def make_client(tmp_path, monkeypatch, token=OPERATOR):
    isolate_services(monkeypatch)
    auth = AdminAuth(store=MemoryCredentialStore(), secret='offline-test-session-secret-0123456789abcdef',
                     secure_cookie=False)
    return TestClient(main.create_app(Settings('offline-unused', tmp_path, operator_token=token), auth=auth))


def test_source_directory_requires_operator_cookie_or_bearer(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        denied = client.get('/api/sources')
        assert denied.status_code == 401
        assert denied.headers['x-wvb-auth'] == 'required'
        assert SOURCE['name'] not in denied.text

        bearer = client.get('/api/sources', headers={'Authorization': f'Bearer {OPERATOR}'})
        assert bearer.status_code == 200
        assert bearer.headers['cache-control'] == 'private, no-store'
        assert bearer.json()['sources'][0]['name'] == SOURCE['name']

        assert client.post('/api/session', json={'token': OPERATOR}).status_code == 204
        assert client.get('/api/sources').json() == bearer.json()


def test_source_directory_is_closed_until_the_admin_password_is_set(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, token=None) as client:
        response = client.get('/api/sources')
        assert response.status_code == 401
        assert response.headers['x-wvb-auth'] == 'setup_required'
        # 旧令牌登录入口在正式模式下不存在。
        assert client.post('/api/session', json={'token': 'anything'}).status_code == 404


def test_draft_collection_has_no_delete_route_even_with_operator_session(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        assert client.delete('/api/drafts').status_code == 401
        assert client.post('/api/session', json={'token': OPERATOR}).status_code == 204
        assert client.delete('/api/drafts').status_code == 405
        assert 'delete' not in client.app.openapi()['paths']['/api/drafts']


def test_preview_marks_only_missing_original_as_recoverable(tmp_path, monkeypatch):
    isolate_services(monkeypatch)
    intake = MemoryIntakeStore()
    asset = intake.observe_relay(RelayEvent(123, 42, Media('video'))).asset
    path = f'/api/assets/{asset.id}/preview'
    settings = Settings('offline-unused', tmp_path, operator_token=OPERATOR)
    stores = memory_stores(intake, MemoryFieldStore())
    headers = {'Authorization': f'Bearer {OPERATOR}', 'Range': 'bytes=0-0'}

    with TestClient(main.create_app(settings, stores=stores)) as client:
        unconfigured = client.get(path, headers=headers)
        assert unconfigured.status_code == 503
        assert 'x-wvb-preview-state' not in unconfigured.headers

    with TestClient(main.create_app(settings, stores=stores, media=CacheDirLocator(tmp_path))) as client:
        missing = client.get(path, headers=headers)
        assert missing.status_code == 503
        assert missing.headers['x-wvb-preview-state'] == 'original-missing'
        assert missing.headers['cache-control'] == 'private, no-store'
        (tmp_path / f'{asset.id}.mp4').write_bytes(b'preview')
        ready = client.get(path, headers=headers)
        assert ready.status_code == 206
        assert ready.content == b'p'
        assert 'x-wvb-preview-state' not in ready.headers
