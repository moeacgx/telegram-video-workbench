from contextlib import asynccontextmanager, nullcontext
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from telethon import errors, types

from app import main
from app.agent_entry import work_original
from app.asset_fields import MemoryFieldStore
from app.assets_api import CacheDirLocator, OperatorAuth, memory_stores
from app.config import Settings
from app.intake import NewAsset, SourceRef, forward_key
from app.telegram import worker_api
from app.telegram.bot_original import BotOriginalClient
from app.bot_entry import original_app
from app.telegram.original_access import ChannelChoice, OriginalAccess
from app.telegram.originals import cache_original
from app.telegram.runtime import AccountUnavailable
from app.topics import Source, SourceRegistry
from tests.test_telegram_range_preview import AUTH, DATA, PEER, RELAY, TOKEN, Telegram, url


class DatabaseIntake:
    conn = object()

    def __init__(self, store):
        self.store = store

    def asset(self, asset_id):
        return self.store.asset(asset_id)

    def receipts(self, asset_id):
        return self.store.receipts(asset_id)


def in_process(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://offline-workbench')


@pytest.fixture
def channels(monkeypatch, tmp_path):
    from app import bot_entry
    from app.intake import Media, MemoryIntakeStore

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_RELAY', str(PEER))
    monkeypatch.setenv('WVB_TELEGRAM_ACCOUNT_ID', '7')
    monkeypatch.setenv('WVB_TELEGRAM_BOT_SOCKET', 'offline-only')
    source = Source('source', 'channel', '已授权来源', 24, 'user:8')
    monkeypatch.setattr(main, 'load_sources', lambda: [source])
    monkeypatch.setattr(main, 'connect', Mock(side_effect=AssertionError('模拟不得访问数据库')))
    registry = SourceRegistry([source])
    store = MemoryIntakeStore()
    ref = SourceRef(24, 11)
    item = store.register(NewAsset('source', Media('video', size_bytes=len(DATA)), ref=ref), 'forward', forward_key(ref))
    store.settle(item.receipt.id, 'sent', relay=(RELAY, 81))
    bot = Telegram()
    bot_peer = types.Channel(id=RELAY, title='中转', photo=types.ChatPhotoEmpty(), date=None, broadcast=True,
                             admin_rights=types.ChatAdminRights(post_messages=True))

    async def bot_entity(peer):
        assert peer == PEER
        return bot_peer

    bot.get_entity = Mock(side_effect=bot_entity)
    bot.is_connected = lambda: True
    bot.get_dialogs = Mock(side_effect=AssertionError('Bot 不得查询对话列表'))
    bot_conn = Mock()
    bot_conn.execute.return_value.fetchone.return_value = None
    monkeypatch.setattr(bot_entry, 'PgIntakeStore', lambda _: store)
    bot_app = original_app(bot, 19, lambda: nullcontext(bot_conn), SourceRegistry([]), PEER,
                           refresh_sources=lambda:[(source,1)])
    monkeypatch.setattr(BotOriginalClient, '_client', lambda _: in_process(bot_app))
    readers = []
    user = Telegram()

    @asynccontextmanager
    async def open_user(db, account):
        readers.append(account)
        if account == 'user:7':
            raise AccountUnavailable('模拟默认账号离线')
        assert account == 'user:8'
        yield user

    choice = Mock()
    choice.get.return_value = ChannelChoice()
    original_jobs = Mock()
    original_jobs.get.return_value = None
    monkeypatch.setattr(main, 'authorized_user', open_user)
    monkeypatch.setattr(main, 'PgIntakeStore', DatabaseIntake)
    monkeypatch.setattr(main, 'PgChannelChoice', lambda _: choice)
    monkeypatch.setattr(main, 'PgOriginalJobs', lambda _: original_jobs)
    settings = Settings('offline', tmp_path / 'attachments', operator_token=TOKEN, media_cache_dir=tmp_path / 'media')
    app = main.create_app(settings, stores=memory_stores(DatabaseIntake(store), MemoryFieldStore()))
    return SimpleNamespace(app=app, choice=choice, bot=bot, bot_app=bot_app, user=user, readers=readers, bot_peer=bot_peer,
                           store=store, asset=item.asset, registry=registry, cache=CacheDirLocator(settings.media_cache_dir),
                           access=OriginalAccess(None, 'user:7', BotOriginalClient('offline-only').open, open_user=open_user))


@pytest.mark.asyncio
async def test_range_uses_explicit_account_and_automatic_fallback(channels):
    c = channels
    headers = {**AUTH, 'Range': 'bytes=65771-65778'}
    async with in_process(c.app) as http:
        c.choice.get.return_value = ChannelChoice(mode='user', account='user:7')
        failed = await http.get(url(c.asset), headers=headers)
        assert failed.status_code == 503 and '用户账号' in failed.json()['detail']
        assert c.readers == ['user:7'] and c.user.calls == c.bot.calls == []
        c.readers.clear()
        c.choice.get.return_value = ChannelChoice(mode='user', account='user:8')
        picked = await http.get(url(c.asset), headers=headers)
        assert picked.status_code == 206 and picked.content == DATA[65771:65779]
        assert c.readers == ['user:8', 'user:8'] and c.bot.calls == []
        c.readers.clear()
        c.choice.get.return_value = ChannelChoice()
        automatic = await http.get(url(c.asset), headers=headers)
        assert automatic.status_code == 206 and automatic.content == picked.content
        assert not c.readers
        assert c.bot.calls == [(65536, 65536, 1)]
        assert 'x-wvb-document' not in automatic.headers and 'x-wvb-size' not in automatic.headers

        c.bot.fail_read = c.bot.read_count + 1
        fallback = await http.get(url(c.asset), headers=headers)
        assert fallback.status_code == 206 and fallback.content == picked.content
        assert c.readers == ['user:7', 'user:8']


@pytest.mark.parametrize(('failure', 'status', 'reason'), [
    ('wrong-message', 403, '定位'), ('missing-peer', 403, '定位'), ('protected', 403, '内容保护'),
    ('method', 422, '读取方法'), ('file', 422, '媒体引用'), ('cdn', 422, 'CDN'), ('membership', 403, '权限'),
])
@pytest.mark.asyncio
async def test_explicit_bot_reports_unavailable_receipts_permissions_and_limits(channels, failure, status, reason):
    c = channels
    if failure == 'wrong-message':
        c.bot.message.id = 82
    elif failure == 'missing-peer':
        c.bot.get_entity.side_effect = ValueError('没有频道定位')
    elif failure == 'protected':
        c.bot.message.noforwards = True
    elif failure == 'membership':
        c.bot_peer.left = True
    else:
        def reject(*args, **kwargs):
            exc = {'method': errors.BotMethodInvalidError(request=None),
                   'file': errors.FileReferenceExpiredError(request=None),
                   'cdn': ValueError('FileCdnRedirect 不应返回内部异常正文')}[failure]
            raise exc
        c.bot.iter_download = reject
    c.choice.get.return_value = ChannelChoice(mode='bot')
    async with in_process(c.app) as http:
        response = await http.get(url(c.asset), headers={**AUTH, 'Range': 'bytes=0-1'})
    assert response.status_code == status and reason in response.json()['detail']
    assert response.headers['cache-control'] == 'private, no-store'
    assert not c.readers and not c.bot.get_dialogs.called


@pytest.mark.parametrize('mode', ['bot', 'auto'])
@pytest.mark.asyncio
async def test_bot_worker_reads_confirmed_original_and_never_accepts_external_message_location(channels, mode):
    c = channels
    jobs = Mock()
    jobs.renew.return_value = jobs.verify.return_value = True
    jobs.frozen_identity.return_value = None
    jobs.promotion_lock.side_effect = lambda _: nullcontext(True)
    job = {'asset_id': c.asset.id, 'verified': None, 'attempts': 1}
    c.user.fail_read = 2
    await work_original(jobs, job, PEER, c.registry, c.access, ChannelChoice(mode=mode), c.cache,
                        store=c.store, fill=partial(cache_original, probe=lambda _: 1000))
    verified_path = c.cache.path(c.asset.id)
    assert verified_path.read_bytes() == DATA
    assert set(c.cache.root.iterdir()) == {verified_path, c.cache.root / '.download-quota.lock'}
    assert not c.readers
    assert jobs.verify.call_args.args[1]['channel'] == 'bot'
    assert jobs.finish.call_args.args[:2] == (job, 'ready')
    async with in_process(c.bot_app) as internal, in_process(c.app) as public:
        path = f'/internal/telegram-original/{c.asset.id}'
        assert (await internal.get(path, params={'message': 82})).headers['x-wvb-bot-error'] == 'locator'
        assert (await internal.get(f'/internal/telegram-original/{uuid4()}', params={'message': 81})).status_code == 409
        assert (await public.get(path, params={'message': 81}, headers=AUTH)).status_code == 404
        assert await BotOriginalClient('offline-only').permissions() == {'id': '19', 'canPost': True, 'canEditOthers': False}


def test_channel_settings_are_operator_only_and_do_not_expose_session_or_bot_credentials(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_RELAY', str(PEER))
    choice = Mock()
    choice.get.return_value = ChannelChoice()
    monkeypatch.setattr(worker_api, 'PgChannelChoice', lambda _: choice)
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [{'account_key': 'user:8', 'ciphertext': 'user-session-fixture'}]
    source = Source('s', 'channel', '来源', 24, 'user:8')
    readers = []

    @asynccontextmanager
    async def open_source_user(db, account):
        readers.append(account)

        async def no_messages(peer, **kwargs):
            for message in ():
                yield message

        async def get_entity(peer):
            assert isinstance(peer, types.PeerChannel) and peer.channel_id == 24
            return SimpleNamespace()

        yield SimpleNamespace(get_entity=get_entity, iter_messages=no_messages)

    app = FastAPI()
    app.include_router(worker_api.worker_router(lambda: nullcontext(conn), SourceRegistry([source]),
                                                operator=OperatorAuth(TOKEN).require, open_user=open_source_user))
    with TestClient(app) as http:
        root = '/api/telegram/settings'
        assert http.get(root).status_code == 401
        assert not conn.execute.called
        data = http.get(root, headers=AUTH)
        assert data.json()['accounts'] == ['user:8'] and not data.json()['bot']['originalConfigured']
        assert 'fixture' not in data.text and 'ciphertext' not in data.text
        route = f'{root}/original-channel'
        assert http.put(route, headers=AUTH, json={'mode': 'bot', 'token': 'invalid'}).status_code == 422
        assert http.put(route, headers=AUTH, json={'mode': 'user', 'account': 'user:9'}).status_code == 409
        assert not choice.save.called
        assert http.put(route, headers=AUTH, json={'mode': 'user', 'account': 'user:8'}).status_code == 200
        choice.save.assert_called_once_with(ChannelChoice(mode='user', account='user:8'))
        assert http.put(route, headers=AUTH, json={'mode': 'bot'}).status_code == 200
        assert http.get('/api/telegram/sources/s/history', headers=AUTH).json()['items'] == []
        assert readers == ['user:8']
