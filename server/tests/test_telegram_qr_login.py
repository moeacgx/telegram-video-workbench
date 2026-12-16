import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from telethon import errors, functions, types
from telethon.tl.custom import QRLogin

from app import telegram_qr_login
from app.session_crypto import Sealed, SessionCipher
from app.telegram_login_api import login_router


class OfflineTelegram:
    api_id = 1
    api_hash = 'offline-fixture'

    def __init__(self, server):
        self.server = server
        self.session = SimpleNamespace(save=lambda: 'offline-string-session')
        self.user = types.User(id=7, is_self=True, access_hash=42)
        self.connected = False
        self.approved = False
        self.handler = None
        self.migrated = False

    async def connect(self):
        self.connected = True

    async def qr_login(self):
        qr = QRLogin(self, [])
        await qr.recreate()
        return qr

    async def __call__(self, request):
        assert self.connected
        if isinstance(request, functions.auth.ExportLoginTokenRequest):
            if not self.approved:
                return types.auth.LoginToken(datetime.now(UTC) + self.server.token_lifetime, b'fixture')
            if self.server.migrate:
                return types.auth.LoginTokenMigrateTo(2, b'migration-fixture')
        else:
            assert isinstance(request, functions.auth.ImportLoginTokenRequest)
            assert self.approved and self.migrated and request.token == b'migration-fixture'
        if self.server.two_factor:
            raise errors.SessionPasswordNeededError(request)
        return types.auth.LoginTokenSuccess(types.auth.Authorization(user=self.user))

    async def _switch_dc(self, dc_id):
        assert dc_id == 2
        self.migrated = True

    async def _on_login(self, user):
        assert self.approved and user == self.user

    def add_event_handler(self, handler, event):
        assert event.filter(types.UpdateLoginToken())
        assert event.filter(types.UpdateConfig()) is None
        self.handler = handler

    def remove_event_handler(self, handler):
        assert self.handler is handler
        self.handler = None

    async def approve(self):
        assert self.connected and self.handler is not None
        self.approved = True
        await self.handler(types.UpdateLoginToken())

    async def sign_in(self, *, password):
        assert self.connected and self.approved and self.server.two_factor
        if self.server.signing is not None:
            self.server.signing.set()
            await self.server.release_sign_in.wait()
        if password != 'offline-answer':
            raise errors.PasswordHashInvalidError(None)
        return self.user

    async def disconnect(self):
        self.connected = False


@pytest_asyncio.fixture
async def flow(monkeypatch):
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'offline-operator')
    monkeypatch.setenv('WVB_SESSION_KEYS', 'fixture:YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE')
    monkeypatch.setenv('WVB_SESSION_KEY_ACTIVE', 'fixture')
    app = FastAPI()
    server = SimpleNamespace(clients=[], stored=[], invalidations=[], two_factor=False, migrate=False,
                             token_lifetime=timedelta(seconds=30), signing=None, release_sign_in=None,
                             storage_failure=False)

    def factory(state):
        assert state == ''
        client = OfflineTelegram(server)
        server.clients.append(client)
        return client

    def execute(_query, parameters):
        if server.storage_failure:
            raise RuntimeError('fixture-storage-error')
        server.stored.append(parameters)

    db = lambda: nullcontext(SimpleNamespace(execute=execute))
    app.include_router(login_router(db, factory, on_saved=lambda: server.invalidations.append(True)))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as http:
            async def call(step, challenge=None, *, answer=None, operator='offline-operator'):
                data = {'challenge': challenge} if challenge else {}
                if answer is not None:
                    data['password'] = answer
                response = await http.post('/api/telegram/login/qr/' + step, json=data,
                                           headers={'Authorization': f'Bearer {operator}'})
                assert response.headers.get('Cache-Control') == 'no-store'
                return response

            server.call = call
            yield server
    assert all(not client.connected and client.handler is None for client in server.clients)


async def status_when(flow, challenge, expected):
    async with asyncio.timeout(2):
        while True:
            response = await flow.call('status', challenge)
            assert response.status_code == 200
            body = response.json()
            if body['status'] == expected:
                return body
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_official_approval_writes_one_encrypted_session(flow):
    flow.migrate = True
    first, second = await asyncio.gather(flow.call('start'), flow.call('start'))
    assert first.status_code == second.status_code == 200
    start = first.json()
    assert start == second.json()
    assert start['status'] == 'waiting_scan'
    assert start['qrUrl'] == 'tg://login?token=Zml4dHVyZQ'
    assert datetime.fromisoformat(start['expiresAt']) > datetime.now(UTC)
    challenge = start['challenge']
    assert (await flow.call('status', challenge)).json() == {'status': 'waiting_scan'}
    assert flow.stored == []
    assert len(flow.clients) == 1
    await flow.clients[0].approve()
    assert await status_when(flow, challenge, 'signed_in') == {'status': 'signed_in', 'telegramId': '7'}
    assert (await flow.call('cancel', challenge)).json() == {'status': 'signed_in', 'telegramId': '7'}
    assert not flow.clients[0].connected
    assert flow.invalidations == [True]
    (_, kind, telegram_id, account, version, nonce, ciphertext), = flow.stored
    assert (kind, telegram_id, account) == ('user', 7, 'user:7')
    assert b'offline-string-session' not in ciphertext
    assert SessionCipher.from_env().open(kind, telegram_id, Sealed(account, version, nonce, ciphertext)) == 'offline-string-session'


@pytest.mark.asyncio
async def test_requires_current_operator_and_binds_challenge_to_issuing_token(flow, monkeypatch):
    assert (await flow.call('start', operator='wrong')).status_code == 401
    assert flow.clients == []
    challenge = (await flow.call('start')).json()['challenge']
    assert (await flow.call('status', challenge, operator='wrong')).status_code == 401
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'rotated-operator')
    assert (await flow.call('status', challenge)).status_code == 401
    assert (await flow.call('status', challenge, operator='rotated-operator')).status_code == 409
    await flow.clients[0].approve()
    async with asyncio.timeout(2):
        while flow.clients[0].connected:
            await asyncio.sleep(0)
    assert flow.stored == []


@pytest.mark.asyncio
async def test_cancel_is_repeatable_and_discards_late_approval(flow):
    challenge = (await flow.call('start')).json()['challenge']
    queued_approval = flow.clients[0].handler
    assert (await flow.call('cancel', challenge)).json() == {'status': 'cancelled'}
    await queued_approval(types.UpdateLoginToken())
    assert (await flow.call('cancel', challenge)).json() == {'status': 'cancelled'}
    assert (await flow.call('status', challenge)).json() == {'status': 'cancelled'}
    assert flow.clients[0].handler is None
    assert not flow.clients[0].connected
    assert flow.stored == []


@pytest.mark.asyncio
async def test_qr_expires_without_polling_and_new_qr_has_new_challenge(flow):
    flow.token_lifetime = timedelta(milliseconds=80)
    challenge = (await flow.call('start')).json()['challenge']
    async with asyncio.timeout(2):
        while flow.clients[0].connected:
            await asyncio.sleep(0.005)
    assert (await flow.call('status', challenge)).json() == {'status': 'expired'}
    assert (await flow.call('password', challenge, answer='offline-answer')).status_code == 409
    assert flow.stored == []
    flow.token_lifetime = timedelta(seconds=30)
    assert (await flow.call('start')).json()['challenge'] != challenge


@pytest.mark.asyncio
async def test_two_factor_requires_official_approval_and_rejects_replays(flow):
    flow.two_factor = flow.migrate = True
    challenge = (await flow.call('start')).json()['challenge']
    assert (await flow.call('password', challenge, answer='offline-answer')).status_code == 409
    await flow.clients[0].approve()
    await status_when(flow, challenge, 'password_required')
    assert flow.stored == []
    assert (await flow.call('password', challenge, answer='wrong')).status_code == 422
    status = await status_when(flow, challenge, 'password_required')
    assert set(status) == {'status', 'expiresAt'}
    assert datetime.fromisoformat(status['expiresAt']) > datetime.now(UTC)
    assert (await flow.call('password', challenge, answer='offline-answer')).json() == {
        'status': 'signed_in', 'telegramId': '7',
    }
    assert (await flow.call('password', challenge, answer='offline-answer')).status_code == 409
    assert len(flow.stored) == len(flow.clients) == 1


@pytest.mark.asyncio
async def test_cancel_during_two_factor_cancels_attempt_before_storage(flow):
    flow.two_factor = True
    flow.signing = asyncio.Event()
    flow.release_sign_in = asyncio.Event()
    challenge = (await flow.call('start')).json()['challenge']
    await flow.clients[0].approve()
    await status_when(flow, challenge, 'password_required')
    attempt = asyncio.create_task(flow.call('password', challenge, answer='offline-answer'))
    await asyncio.wait_for(flow.signing.wait(), 2)
    assert (await flow.call('password', challenge, answer='offline-answer')).status_code == 409
    assert (await flow.call('cancel', challenge)).json() == {'status': 'cancelled'}
    assert (await attempt).status_code == 409
    assert not flow.clients[0].connected
    assert flow.stored == []


@pytest.mark.asyncio
async def test_two_factor_deadline_disposes_of_approved_attempt(flow, monkeypatch):
    flow.two_factor = True
    monkeypatch.setattr(telegram_qr_login, 'TWO_FACTOR_SECONDS', 0.08)
    challenge = (await flow.call('start')).json()['challenge']
    await flow.clients[0].approve()
    await status_when(flow, challenge, 'password_required')
    assert await status_when(flow, challenge, 'expired') == {'status': 'expired'}
    assert (await flow.call('password', challenge, answer='offline-answer')).status_code == 409
    assert not flow.clients[0].connected
    assert flow.stored == []


@pytest.mark.asyncio
async def test_failed_storage_has_no_success_and_allows_new_challenge(flow):
    flow.storage_failure = True
    challenge = (await flow.call('start')).json()['challenge']
    await flow.clients[0].approve()
    assert await status_when(flow, challenge, 'failed') == {'status': 'failed'}
    assert flow.stored == flow.invalidations == []
    assert (await flow.call('start')).json()['challenge'] != challenge


@pytest.mark.asyncio
async def test_too_many_rejected_answers_consumes_challenge(flow):
    flow.two_factor = True
    challenge = (await flow.call('start')).json()['challenge']
    await flow.clients[0].approve()
    await status_when(flow, challenge, 'password_required')
    for _ in range(4):
        assert (await flow.call('password', challenge, answer='wrong')).status_code == 422
    assert (await flow.call('password', challenge, answer='wrong')).status_code == 429
    assert (await flow.call('password', challenge, answer='offline-answer')).status_code == 409
    assert await status_when(flow, challenge, 'failed') == {'status': 'failed'}
    assert flow.stored == []


@pytest.mark.asyncio
async def test_rejects_qr_start_when_session_encryption_is_unavailable(flow, monkeypatch):
    monkeypatch.delenv('WVB_SESSION_KEYS')
    assert (await flow.call('start')).status_code == 503
    assert flow.clients == []
