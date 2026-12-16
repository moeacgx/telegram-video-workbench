"""Offline administrator login boundaries using the existing simulated Telegram client."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import telegram_login_api as api
from app.admin_auth import AdminAuth, MemoryCredentialStore, create_auth_router, hash_password


@pytest.fixture
def admin_flow(monkeypatch):
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_API_ID', '1')
    monkeypatch.setenv('WVB_TELEGRAM_API_HASH', 'offline-fixture')
    monkeypatch.delenv('WVB_TELEGRAM_OPERATOR_TOKEN', raising=False)
    monkeypatch.setattr(api, 'SessionCipher', SimpleNamespace(from_env=lambda: 'offline-cipher'))
    saved = []
    monkeypatch.setattr(api, 'save_session', lambda *args: saved.append(True))
    store = MemoryCredentialStore()
    store.initialize('editor', hash_password('offline-admin-passphrase'))
    auth = AdminAuth(store=store, secret='a' * 48, secure_cookie=True)
    clients = []
    accounts = []
    connection = SimpleNamespace(execute=lambda *args: [{'account_key': key} for key in accounts])
    def factory(state):
        tg = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(),
                             session=SimpleNamespace(save=lambda: 'offline-session'),
                             send_code_request=AsyncMock(return_value=SimpleNamespace(phone_code_hash='offline-code')),
                             sign_in=AsyncMock(return_value=SimpleNamespace(id=7, bot=False)))
        clients.append(tg)
        return tg
    app = FastAPI()
    app.include_router(create_auth_router(auth))
    app.include_router(api.login_router(lambda: nullcontext(connection), factory,
                                       authorize_owner=auth.session_owner, owner_valid=auth.session_active,
                                       sources=lambda: [SimpleNamespace(account='user:7')]))
    with TestClient(app, base_url='https://testserver') as http:
        def sign_in(c=http):
            assert c.post('/api/auth/login', json={'username':'editor','password':'offline-admin-passphrase'}).status_code == 204
        yield SimpleNamespace(http=http, app=app, sign_in=sign_in, clients=clients, saved=saved,
                              accounts=accounts, auth=auth)


def test_status_and_both_login_methods_require_admin(admin_flow):
    f = admin_flow
    assert f.http.get('/api/telegram/login/status').status_code == 401
    for path in ('send', 'qr/start'):
        assert f.http.post('/api/telegram/login/'+path, json={'phone':'+10000000000'}).status_code == 401
    assert not f.clients


def test_readiness_distinguishes_disabled_missing_and_saved_accounts(admin_flow, monkeypatch):
    f = admin_flow
    f.sign_in()
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '0')
    assert f.http.get('/api/telegram/login/status').json()['status'] == 'disabled'
    assert f.http.post('/api/telegram/login/send', json={'phone':'+10000000000'}).status_code == 503
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.delenv('WVB_TELEGRAM_API_HASH')
    status = f.http.get('/api/telegram/login/status')
    assert status.json()['status'] == 'missing_config'
    assert status.json()['missing'] == ['application']
    assert f.http.post('/api/telegram/login/qr/start', json={}).status_code == 503
    assert not f.clients
    monkeypatch.setenv('WVB_TELEGRAM_API_HASH', 'offline-fixture')
    f.accounts.extend(['user:7','user:8'])
    body = f.http.get('/api/telegram/login/status').json()
    assert body == {'status':'ready','missing':[], 'accounts':[
        {'telegramId':'7','sourceBound':True}, {'telegramId':'8','sourceBound':False}]}
    assert 'offline-fixture' not in str(body) and 'offline-cipher' not in str(body)
    assert status.headers['cache-control'] == 'no-store'


def test_admin_phone_success_rejects_other_session_and_cancelled_challenge(admin_flow):
    f = admin_flow
    f.sign_in()
    sent = f.http.post('/api/telegram/login/send', json={'phone':'+10000000000'})
    assert sent.status_code == 200
    assert int(sent.headers['retry-after']) > 0
    challenge = sent.json()['challenge']
    with TestClient(f.app, base_url='https://testserver') as other:
        f.sign_in(other)
        assert other.post('/api/telegram/login/code', json={'challenge':challenge,'code':'12345'}).status_code == 409
    limited = f.http.post('/api/telegram/login/send', json={'phone':'+10000000000'})
    assert limited.status_code == 429 and int(limited.headers['retry-after']) > 0
    assert f.http.post('/api/telegram/login/cancel', json={'challenge':challenge}).json() == {'status':'cancelled'}
    assert f.http.post('/api/telegram/login/code', json={'challenge':challenge,'code':'12345'}).status_code == 409
    assert not f.saved


def test_phone_success_and_expired_admin_cookie(admin_flow):
    f = admin_flow
    f.sign_in()
    challenge = f.http.post('/api/telegram/login/send', json={'phone':'+10000000000'}).json()['challenge']
    assert f.http.post('/api/telegram/login/code', json={'challenge':challenge,'code':'12345'}).json() == {'status':'signed_in','telegramId':'7'}
    assert f.saved == [True]
    assert f.http.post('/api/auth/logout').status_code == 204
    assert f.http.get('/api/telegram/login/status').status_code == 401


def test_status_permission_denied_is_distinct(admin_flow, monkeypatch):
    # A restricted caller cannot obtain service configuration or create clients.
    f = admin_flow
    monkeypatch.setattr(f.auth, 'require', lambda _: (_ for _ in ()).throw(HTTPException(403, 'Forbidden')))
    f.sign_in()
    assert f.http.get('/api/telegram/login/status').status_code == 403
    assert not f.clients
