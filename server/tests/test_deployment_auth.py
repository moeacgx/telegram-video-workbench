import asyncio
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.assets_api import OperatorAuth
from app import main
from app.config import Settings
from app.telegram import worker_api
from app.topics import Source, SourceRegistry


@pytest.mark.parametrize(('mode', 'secure'), [('0', False), ('1', True)])
def test_operator_cookie_uses_explicit_deployment_mode(monkeypatch, mode, secure):
    monkeypatch.setenv('WVB_OPERATOR_COOKIE_SECURE', mode)
    auth = OperatorAuth('offline-operator-fixture')
    app = FastAPI()

    @app.post('/api/session')
    def login(request: Request):
        response = Response(status_code=204)
        auth.set_cookie(response, request)
        return response

    @app.get('/api/session')
    def session(request: Request):
        return auth.authenticated(request)

    protocol = 'http' if secure else 'https'
    with TestClient(app) as client:
        response = client.post('/api/session', headers={
            'Forwarded': f'proto={protocol}', 'X-Forwarded-Proto': protocol,
        })
        assert client.get('/api/session', headers={'Cookie': b'wvb_operator=\xff'}).json() is False
        assert client.get('/api/session').json() is (not secure)
        assert client.get('https://testserver/api/session').json() is True
    flags = response.headers['set-cookie'].lower().split('; ')
    assert ('secure' in flags) is secure
    assert {'httponly', 'samesite=strict', 'path=/api'} <= set(flags)


def test_operator_cookie_rejects_an_invalid_mode(monkeypatch):
    monkeypatch.setenv('WVB_OPERATOR_COOKIE_SECURE', 'true')
    with pytest.raises(RuntimeError, match='WVB_OPERATOR_COOKIE_SECURE'):
        OperatorAuth('offline-operator-fixture')


@pytest.fixture
def worker_client(monkeypatch):
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_AGENT_INTERNAL_TOKEN', 'offline-agent-fixture')
    monkeypatch.setenv('WVB_TELEGRAM_BOT_INTERNAL_TOKEN', 'offline-bot-fixture')
    monkeypatch.setenv('WVB_TELEGRAM_INTERNAL_TOKEN', 'offline-legacy-fixture')

    def db():
        pytest.fail('授权拒绝与心跳不得访问数据库')

    app = FastAPI()
    app.include_router(worker_api.worker_router(db, SourceRegistry([])))
    with TestClient(app) as client:
        yield client


def post(client, action, token, data):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    return client.post(f'/internal/telegram/{action}', headers=headers, json=data)


@pytest.mark.parametrize('action', ['claim', 'renew', 'finish'])
def test_bot_cannot_use_agent_actions(worker_client, action):
    assert post(worker_client, action, 'offline-bot-fixture', {'role': 'agent'}).status_code == 403


@pytest.mark.parametrize('role', ['agent', 'bot'])
def test_heartbeat_is_tied_to_the_authenticated_role(worker_client, role):
    token = f'offline-{role}-fixture'
    assert post(worker_client, 'heartbeat', token, {'role': role}).json() == {'ok': True}
    other = 'bot' if role == 'agent' else 'agent'
    assert post(worker_client, 'heartbeat', token, {'role': other}).status_code == 403
    assert post(worker_client, 'heartbeat', token, {'role': other, 'ready': True}).status_code == 403


def test_ready_heartbeat_and_expiry_on_formal_intake_status(tmp_path, monkeypatch):
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_AGENT_INTERNAL_TOKEN', 'offline-agent-fixture')
    monkeypatch.setenv('WVB_TELEGRAM_BOT_INTERNAL_TOKEN', 'offline-bot-fixture')
    monkeypatch.setattr(main, 'load_sources', lambda: [Source('one', 'channel', '来源一', -10001, 'user:10'),
                                                     Source('two', 'channel', '来源二', -10002, 'user:11')])
    monkeypatch.setattr(main.store, 'schema_version', lambda conn: main.latest_version())
    seen = {}
    accounts = set()
    now = datetime(2026, 12, 12, tzinfo=UTC)

    class Connection:
        def execute(self, sql, args):
            if sql.startswith('INSERT INTO telegram_worker_presence'):
                seen[args[0]] = now
            elif 'FROM telegram_worker_presence' in sql:
                return [{'role': role, 'seen_at': timestamp, 'online': now - timestamp < timedelta(seconds=args[0])}
                        for role, timestamp in seen.items()]
            elif 'FROM telegram_agent_accounts' in sql:
                assert args == (['user:10', 'user:11'],)
                return [{'account': account} for account in accounts]
            else:
                pytest.fail(sql)

        def close(self):
            pass

    monkeypatch.setattr(main, 'connect', lambda _: Connection())
    token = 'offline-deploy-operator-token'
    with TestClient(main.create_app(Settings('offline-only', tmp_path, operator_token=token))) as client:
        assert client.post('/api/session', json={'token': token}).status_code == 204
        status = '/api/intake/status'
        assert client.get(status).json()['transports']['bot'] == 'offline'
        assert post(client, 'heartbeat', 'offline-agent-fixture', {'role': 'agent'}).status_code == 200
        assert not seen
        assert post(client, 'heartbeat', 'offline-agent-fixture', {'role': 'agent', 'ready': 'true'}).status_code == 422
        for role in ('agent', 'bot'):
            assert post(client, 'heartbeat', f'offline-{role}-fixture', {'role': role, 'ready': True}).status_code == 200
        active = client.get(status)
        assert active.headers['cache-control'] == 'no-store'
        assert active.json()['transports'] == {'source': 'no_accounts', 'bot': 'online', 'topics': 'telethon'}
        assert set(active.json()['workerLastSeenAt']) == {'source', 'bot'}
        accounts.add('user:10')
        assert client.get(status).json()['transports']['source'] == 'partial'
        accounts.add('user:11')
        assert client.get(status).json()['transports']['source'] == 'online'
        now += timedelta(seconds=90)
        assert client.get(status).json()['transports'] == {'source': 'offline', 'bot': 'offline', 'topics': 'telethon'}


@pytest.mark.parametrize('token', [None, 'offline-wrong-fixture', 'offline-legacy-fixture'])
def test_worker_rejects_missing_wrong_or_legacy_token(worker_client, token):
    assert post(worker_client, 'claim', token, {}).status_code == 401


def test_worker_rejects_unconfigured_or_reused_tokens(worker_client, monkeypatch):
    monkeypatch.delenv('WVB_TELEGRAM_AGENT_INTERNAL_TOKEN')
    assert post(worker_client, 'claim', 'offline-bot-fixture', {}).status_code == 503
    monkeypatch.delenv('WVB_TELEGRAM_BOT_INTERNAL_TOKEN')
    assert post(worker_client, 'heartbeat', 'offline-legacy-fixture', {'role': 'bot'}).status_code == 503
    for role in ('AGENT', 'BOT'):
        monkeypatch.setenv(f'WVB_TELEGRAM_{role}_INTERNAL_TOKEN', 'offline-shared-fixture')
    assert post(worker_client, 'heartbeat', 'offline-shared-fixture', {'role': 'agent'}).status_code == 503


def test_worker_rejects_an_operator_token_reused_as_internal(worker_client, monkeypatch):
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'offline-agent-fixture')
    assert post(worker_client, 'claim', 'offline-agent-fixture', {}).status_code == 503


def test_worker_rejects_unknown_actions_and_a_disabled_telegram(worker_client, monkeypatch):
    assert post(worker_client, 'unknown', 'offline-bot-fixture', {}).status_code == 404
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '0')
    assert post(worker_client, 'heartbeat', 'offline-bot-fixture', {'role': 'bot'}).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['agent', 'bot'])
@pytest.mark.parametrize('token', ['', 'offline-client-fixture'])
async def test_worker_reports_failed_authentication_without_starting_work(monkeypatch, capsys, role, token):
    key = f'WVB_TELEGRAM_{role.upper()}_INTERNAL_TOKEN'
    monkeypatch.setenv(key, token)
    stop = asyncio.Event()
    attempted = []

    async def denied(action, payload, *, role):
        attempted.append((action, payload, role))
        stop.set()
        raise HTTPError('http://api:8787', 401, 'Unauthorized', {}, None)

    monkeypatch.setattr(worker_api, 'call', denied)
    assert not await worker_api.wait_for_worker_auth(stop, role)
    output = capsys.readouterr().out
    if token:
        assert attempted == [('heartbeat', {'role': role}, role)]
        assert 'HTTP 401' in output and token not in output
    else:
        assert not attempted and key in output
