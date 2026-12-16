"""单管理员口令闸门：一次设置、登录、会话、限流、改密与登出的聚焦测试。

全部用内存凭据存储，不连数据库、不连 Telegram；口令是测试里写死的假值。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import main
from app.admin_auth import AdminAuth, AttemptLimiter, MemoryCredentialStore, hash_password, verify_password
from app.config import Settings

DEAD = 'postgresql://workbench:unused:1/workbench'
PASSWORD = 'test-admin-passphrase-one'
NEW_PASSWORD = 'test-admin-passphrase-two'
SECRET = 'unit-test-signing-secret-0123456789abcdef'
SOURCES = [{'id': 'ch-north', 'kind': 'channel', 'name': '北境频道', 'peer': -10001}]


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def build(tmp_path, monkeypatch, *, secure: bool = False, clock: Clock | None = None, seeded: str | None = None):
    monkeypatch.setenv('WVB_SOURCES', json.dumps(SOURCES, ensure_ascii=False))
    monkeypatch.delenv('WVB_SOURCES_FILE', raising=False)
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '0')
    clock = clock or Clock()
    store = MemoryCredentialStore()
    if seeded is not None:
        store.initialize(USERNAME, hash_password(seeded))
    limiter = AttemptLimiter(clock=clock)
    auth = AdminAuth(store=store, secret=SECRET, secure_cookie=secure, clock=clock, limiter=limiter)
    app = main.create_app(Settings(DEAD, tmp_path / 'attachments'), auth=auth)
    return TestClient(app, base_url='https://testserver'), auth, store, clock


USERNAME = '编辑员'


def set_up(client: TestClient) -> None:
    response = client.post('/api/auth/setup', json={'username': USERNAME, 'password': PASSWORD, 'confirm': PASSWORD})
    assert response.status_code == 204, response.text
    assert client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD}).status_code == 204


def test_bootstrap_is_public_and_reports_the_first_run(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch)
    response = client.get('/api/auth/bootstrap')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {'needsSetup': True, 'authenticated': False}
    assert 'set-cookie' not in response.headers


def test_public_setup_requires_a_nonblank_username(tmp_path, monkeypatch):
    client, _, store, _ = build(tmp_path, monkeypatch)
    data = {'password': PASSWORD, 'confirm': PASSWORD}
    for extra in ({}, {'username': '  '}, {'username': 'x'*65}):
        assert client.post('/api/auth/setup', json={**data, **extra}).status_code == 422
    assert store.password_hash() is None


def test_wrong_username_and_wrong_password_are_indistinguishable(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch)
    set_up(client)
    client.cookies.clear()
    first = client.post('/api/auth/login', json={'username': 'other', 'password': PASSWORD})
    second = client.post('/api/auth/login', json={'username': USERNAME, 'password': NEW_PASSWORD})
    assert first.status_code == second.status_code == 401
    assert first.json() == second.json()
    assert client.get('/api/drafts').status_code == 401


def test_setup_creates_the_hash_once_then_requires_login(tmp_path, monkeypatch):
    client, auth, store, _ = build(tmp_path, monkeypatch)
    response = client.post('/api/auth/setup', json={'username': USERNAME, 'password': PASSWORD, 'confirm': PASSWORD})
    assert response.status_code == 204
    assert not client.cookies.get('wvb_admin')
    assert store.password_hash() != PASSWORD and store.password_hash().startswith('$2')
    assert client.get('/api/auth/bootstrap').json() == {'needsSetup': False, 'authenticated': False}
    assert client.get('/api/sources').status_code == 401

    again = client.post('/api/auth/setup', json={'username': 'other', 'password': NEW_PASSWORD, 'confirm': NEW_PASSWORD})
    assert again.status_code == 409
    assert verify_password(PASSWORD, store.password_hash())


def test_setup_is_atomic_under_concurrent_attempts(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch)
    def submit(i):
        data = {'username': f'editor{i}', 'password': PASSWORD, 'confirm': PASSWORD}
        return TestClient(client.app).post('/api/auth/setup', json=data).status_code
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(4)))
    assert sorted(results) == [204, 409, 409, 409]
    winner = f'editor{results.index(204)}'
    assert client.post('/api/auth/login', json={'username': winner, 'password': PASSWORD}).status_code == 204


def test_setup_requires_confirmation_and_leaves_no_hash(tmp_path, monkeypatch):
    client, _, store, _ = build(tmp_path, monkeypatch)
    response = client.post('/api/auth/setup', json={'username': USERNAME, 'password': PASSWORD, 'confirm': NEW_PASSWORD})
    assert response.status_code == 422
    assert store.password_hash() is None
    assert client.get('/api/auth/bootstrap').json()['needsSetup'] is True


def test_login_accepts_only_the_admin_password_with_a_generic_401(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch)
    set_up(client)
    client.cookies.clear()

    wrong_one = client.post('/api/auth/login', json={'username': USERNAME, 'password': 'not-the-password'})
    wrong_two = client.post('/api/auth/login', json={'username': USERNAME, 'password': 'not-the-password-either'})
    assert wrong_one.status_code == 401 and wrong_two.status_code == 401
    assert wrong_one.json() == wrong_two.json() == {'detail': '用户名或密码不正确。'}
    assert 'x-wvb-auth' not in wrong_one.headers or wrong_one.headers['x-wvb-auth'] == 'required'

    good = client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD})
    assert good.status_code == 204
    assert client.get('/api/auth/bootstrap').json()['authenticated'] is True


def test_login_before_setup_never_opens_the_app(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch)
    response = client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD})
    assert response.status_code == 401
    assert client.get('/api/sources').status_code == 401


@pytest.mark.parametrize('path', ['/api/sources', '/api/intake/status', '/api/drafts', '/api/assets',
                                  '/api/attachments/nope.png'])
def test_data_and_editor_endpoints_are_closed_before_login(tmp_path, monkeypatch, path):
    client, *_ = build(tmp_path, monkeypatch)
    set_up(client)
    client.cookies.clear()
    response = client.get(path)
    assert response.status_code == 401
    assert response.headers.get('x-wvb-auth') == 'required'


def test_cookie_is_httponly_strict_and_secure_when_configured(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch, secure=True)
    set_up(client)
    header = client.get('/api/auth/bootstrap').headers  # sanity: no cookie there
    assert 'set-cookie' not in header
    cookie = client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD})
    flags = cookie.headers['set-cookie'].lower().split('; ')
    assert {'httponly', 'secure', 'samesite=strict', 'path=/', 'max-age=43200'} <= set(flags)


def test_session_expires_after_twelve_hours_and_tampering_is_rejected(tmp_path, monkeypatch):
    client, auth, store, clock = build(tmp_path, monkeypatch)
    set_up(client)
    value = client.cookies.get('wvb_admin')
    assert value
    assert client.get('/api/sources').status_code == 200
    clock.advance(12 * 3600 - 1)
    assert client.get('/api/sources').status_code == 200
    clock.advance(2)
    assert client.get('/api/sources').status_code == 401

    client.cookies.clear()
    client.cookies.set('wvb_admin', value[:-2] + ('aa' if not value.endswith('aa') else 'bb'))
    assert client.get('/api/sources').status_code == 401


def test_failed_logins_are_rate_limited_per_client(tmp_path, monkeypatch):
    client, auth, _, clock = build(tmp_path, monkeypatch)
    set_up(client)
    client.cookies.clear()
    for _ in range(5):
        assert client.post('/api/auth/login', json={'username': USERNAME, 'password': 'wrong'} ).status_code == 401
    limited = client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD})
    assert limited.status_code == 429
    assert int(limited.headers['retry-after']) >= 1
    assert client.get('/api/sources').status_code == 401
    clock.advance(61)
    assert client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD}).status_code == 204


def test_proxy_client_limits_are_separate_when_explicitly_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv('WVB_AUTH_TRUST_WEB', '1')
    client, *_ = build(tmp_path, monkeypatch, seeded=PASSWORD)
    client.headers['X-Real-IP'] = '192.0.2.1'
    for _ in range(5):
        assert client.post('/api/auth/login', json={'username': USERNAME, 'password': NEW_PASSWORD}).status_code == 401
    assert client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD}).status_code == 429
    client.headers['X-Real-IP'] = '192.0.2.2'
    assert client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD}).status_code == 204


def test_password_change_requires_current_and_rotates_every_session(tmp_path, monkeypatch):
    client, auth, store, _ = build(tmp_path, monkeypatch)
    set_up(client)
    other = TestClient(client.app)
    assert other.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD}).status_code == 204

    wrong = client.post('/api/auth/password', json={'current': 'nope', 'new': NEW_PASSWORD, 'confirm': NEW_PASSWORD})
    assert wrong.status_code == 401

    changed = client.post('/api/auth/password', json={'current': PASSWORD, 'new': NEW_PASSWORD, 'confirm': NEW_PASSWORD})
    assert changed.status_code == 204
    assert client.get('/api/sources').status_code == 200
    assert other.get('/api/sources').status_code == 401
    assert verify_password(NEW_PASSWORD, store.password_hash())

    anonymous = TestClient(client.app)
    assert anonymous.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD}).status_code == 401
    assert anonymous.post('/api/auth/login', json={'username': USERNAME, 'password': NEW_PASSWORD}).status_code == 204


def test_logout_revokes_the_server_side_session(tmp_path, monkeypatch):
    client, auth, store, _ = build(tmp_path, monkeypatch)
    set_up(client)
    assert client.get('/api/sources').status_code == 200
    issued = client.cookies.get('wvb_admin')
    response = client.post('/api/auth/logout')
    assert response.status_code == 204
    assert 'max-age=0' in response.headers['set-cookie'].lower()
    client.cookies.clear()
    client.cookies.set('wvb_admin', issued)
    assert client.get('/api/sources').status_code == 401


def test_editor_files_and_proxy_check_require_login(tmp_path, monkeypatch):
    _, auth, *_ = build(tmp_path, monkeypatch)
    static = tmp_path / 'public'
    static.mkdir()
    (static / 'auth.html').write_text('login')
    (static / 'index.html').write_text('private editor')
    (static / 'preview.jpg').write_bytes(b'private')
    client = TestClient(main.create_app(Settings(DEAD, tmp_path, static_dir=static), auth=auth), base_url='https://testserver')
    assert client.get('/').text == 'login'
    for path in ['/index.html', '/preview.jpg', '/api/auth/check']:
        assert client.get(path).status_code == 401
    set_up(client)
    assert client.get('/api/auth/check').status_code == 204
    assert client.get('/').text == 'private editor'
    assert 'no-store' in client.get('/index.html').headers['cache-control']
    assert client.post('/api/auth/logout').status_code == 204
    assert client.get('/').text == 'login'


def test_all_registered_business_routes_require_login_before_parsing(tmp_path, monkeypatch):
    import re
    client, *_ = build(tmp_path, monkeypatch)
    public = {'/healthz', '/api/health', '/api/auth/bootstrap', '/api/auth/setup', '/api/auth/login'}
    failures = []
    for route in client.app.routes:
        if route.path in public or route.path.startswith('/internal/'):
            continue
        for method in route.methods:
            response = client.request(method, re.sub(r'\{[^}]+\}', 'item', route.path))
            if response.status_code != 401:
                failures.append((method, route.path, response.status_code))
    assert not failures, failures


def test_invalid_auth_payload_never_echoes_input(tmp_path, monkeypatch):
    client, *_ = build(tmp_path, monkeypatch)
    response = client.post('/api/auth/setup', json={'password': [PASSWORD]})
    assert response.status_code == 422 and PASSWORD not in response.text


def test_bootstrap_does_not_offer_setup_if_store_is_down(tmp_path, monkeypatch):
    client, _, store, _ = build(tmp_path, monkeypatch)
    def offline():
        raise main.psycopg.OperationalError()
    monkeypatch.setattr(store, 'password_hash', offline)
    assert client.get('/api/auth/bootstrap').status_code == 503


def test_stale_login_cannot_create_session_after_rotation(tmp_path, monkeypatch):
    client, _, store, _ = build(tmp_path, monkeypatch)
    set_up(client)
    old = store.password_hash()
    assert client.post('/api/auth/password', json={'current': PASSWORD, 'new': NEW_PASSWORD, 'confirm': NEW_PASSWORD}).status_code == 204
    assert not store.create_session('late', datetime.now(timezone.utc), old)


def test_passwords_and_request_bodies_are_not_logged(tmp_path, monkeypatch, caplog):
    client, *_ = build(tmp_path, monkeypatch)
    set_up(client)
    client.cookies.clear()
    with caplog.at_level(logging.DEBUG):
        client.post('/api/auth/login', json={'username': USERNAME, 'password': 'wrong-but-secret-looking-value'})
        client.post('/api/auth/login', json={'username': USERNAME, 'password': PASSWORD})
        client.post('/api/auth/password', json={'current': PASSWORD, 'new': NEW_PASSWORD, 'confirm': NEW_PASSWORD})
    assert 'wrong-but-secret-looking-value' not in caplog.text
    assert PASSWORD not in caplog.text
    assert NEW_PASSWORD not in caplog.text


def test_hashing_uses_bcrypt_with_a_per_password_salt():
    first = hash_password(PASSWORD)
    second = hash_password(PASSWORD)
    assert first.startswith('$2') and first != second
    assert verify_password(PASSWORD, first) and verify_password(PASSWORD, second)
    assert not verify_password('other', first)
    # Long passphrases must work and must not be stored in plaintext.
    long = '长口令-' * 40
    stored = hash_password(long)
    assert long not in stored and verify_password(long, stored)
