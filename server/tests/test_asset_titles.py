import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telethon import errors, types

from app.asset_fields import MemoryFieldStore
from app.asset_titles import MemoryAssetTitles, TitleWorkflow
from app.assets_api import AssetsWiring, OperatorAuth, create_assets_router, memory_stores
from app.intake import IntakeService, Media, MemoryIntakeStore, RelayEvent, SourceRef
from app.telegram.asset_title_bot import TitleBot
from app.telegram.inbox import PgInbox, relay_payload
from app.topics import Source, SourceRegistry

RELAY = -1000000000022
TOKEN = 'offline-operator-fixture'


def setup_asset(*, source=None, relay=22):
    intake = MemoryIntakeStore()
    asset = IntakeService(intake, relay_chat_id=relay).observe_relay(
        RelayEvent(relay, 9, Media('video', size_bytes=123, caption='源文\n正文'), carries=source)).asset
    return intake, asset


def test_asset_title_endpoints_check_revision_and_preserve_source_text():
    intake, asset = setup_asset()
    other = IntakeService(intake, relay_chat_id=22).observe_relay(
        RelayEvent(22, 10, Media('video', caption='另一条源文'))).asset
    app = FastAPI()
    app.include_router(create_assets_router(AssetsWiring(
        memory_stores(intake, MemoryFieldStore()), 'memory', SourceRegistry([]), OperatorAuth(TOKEN), None, {})))
    api = TestClient(app)
    path = f'/api/assets/{asset.id}/title'
    assert api.get(path).status_code == 401
    api.headers['Authorization'] = f'Bearer {TOKEN}'
    original = api.get(path).json()
    assert original['title'] == '源文' and original['revision'] == 0
    assert original['sourceText'] == '源文\n正文'

    saved = api.put(path, json={'baseRevision': 0, 'title': '新标题'})
    assert saved.status_code == 200 and saved.json()['syncState'] == 'pending'
    assert api.put(path, json={'baseRevision': 0, 'title': '过期标题'}).status_code == 409
    assert api.put(path, json={'baseRevision': 1, 'title': '禁止指定目标', 'messageId': 123}).status_code == 422
    assert api.post(path + '/retry', json={'baseRevision': 0}).status_code == 409
    items = {item['id']: item for item in api.get('/api/assets').json()['items']}
    assert items[str(asset.id)]['title'] == '新标题'
    assert items[str(asset.id)]['media']['caption'] == '源文\n正文'
    assert items[str(asset.id)]['titleSync']['syncState'] == 'pending'
    assert items[str(other.id)]['title'] == '另一条源文' and items[str(other.id)]['titleSync'] is None
    assert api.get(path).json() == saved.json()
    assert api.get(f'/api/assets/{asset.id}').json()['media']['caption'] == '源文\n正文'
    preview = api.post(f'/api/assets/{asset.id}/fields/preview', json={'fields': {'label': {'kind': 'text'}}, 'rules': [
        {'id': 'rule', 'fieldKey': 'label', 'kind': 'keyword', 'pattern': '新标题', 'input': 'current_title',
         'value': '已匹配'},
    ]})
    assert preview.json()['candidates']['label']['value'] == '已匹配'


def test_later_title_waits_for_confirmation_of_interrupted_edit():
    intake, asset = setup_asset()
    storage = MemoryAssetTitles()
    flow = TitleWorkflow(storage, intake)
    remote = message(9, '源文')
    client = bot_client(remote)

    async def scenario():
        flow.save(asset.id, 0, '甲')

        async def interrupted(*args, **kwargs):
            flow.save(asset.id, 1, '乙')
            raise asyncio.CancelledError

        client.edit_message.side_effect = interrupted
        with pytest.raises(asyncio.CancelledError):
            await TitleBot(flow, client, 7, RELAY, policy=title_policy()).process(asset.id)
        restarted = TitleWorkflow(storage, intake)
        restarted.recover(7, 22)
        assert storage.get(asset.id).state == 'needs_reconcile'
        assert storage.get(asset.id).title == '乙'
        restarted.retry(asset.id, 2)
        await TitleBot(restarted, client, 7, RELAY, policy=title_policy()).process(asset.id)
        assert client.edit_message.await_count == 1
        assert storage.get(asset.id).state == 'needs_reconcile'

        remote.raw_text = '甲'
        restarted.retry(asset.id, 2)
        replacement = TitleBot(restarted, client, 7, RELAY, policy=title_policy())
        await replacement.process(asset.id)
        client.edit_message.side_effect = None
        client.edit_message.return_value = message(9, '乙')
        await replacement.process(asset.id)
        assert client.edit_message.await_args.args[1:3] == (9, '乙')
        assert storage.get(asset.id).state == 'synced'

    asyncio.run(scenario())


@pytest.mark.parametrize('protected', [False, True])
def test_copy_requires_definite_edit_denial_and_rebinds_only_after_real_receipt(protected, monkeypatch):
    intake, asset = setup_asset()
    storage = MemoryAssetTitles()
    flow = TitleWorkflow(storage, intake)
    remote = message(9, '源文', protected=protected)
    client = bot_client(remote)
    client.edit_message.side_effect = errors.MessageAuthorRequiredError(None)

    async def scenario():
        bot = TitleBot(flow, client, 7, RELAY, policy=title_policy())
        flow.save(asset.id, 0, '新标题')
        await bot.process(asset.id)
        if protected:
            assert storage.get(asset.id).state == 'pending'
            client.send_file.assert_not_awaited()
            return

        client.send_file.side_effect = TimeoutError
        await bot.process(asset.id)
        current = storage.get(asset.id)
        assert current.state == 'needs_reconcile' and current.attempt.kind == 'copy'
        assert intake.receipts(asset.id)[0].relay == (22, 9)
        flow.save(asset.id, 1, '更新标题')
        flow.retry(asset.id, 2)
        await bot.process(asset.id)
        assert client.send_file.await_count == 1
        attempt = storage.get(asset.id).attempt
        assert flow.observe_copy(22, 82, attempt.marker, document_id=999, sender_id=7) is None
        assert flow.observe_copy(99, 82, attempt.marker, document_id=100, sender_id=7) is None
        assert flow.observe_copy(22, 82, attempt.marker, document_id=100, sender_id=8) is None
        # 授权历史补查与 Bot 实时监听均进入 PgInbox.observe。
        monkeypatch.setattr('app.telegram.inbox.PgAssetTitles', lambda _: storage)
        inbox = PgInbox(None)
        inbox.store = intake
        actual = message(82, attempt.marker)
        actual.post, actual.sender_id = True, RELAY
        payload = relay_payload(actual, Media('video', caption=attempt.marker), None)
        receipt = inbox.observe(RELAY, 82, payload)
        assert receipt.relay == (22, 82) and receipt.asset_id == asset.id
        assert inbox.observe(RELAY, 82, payload) == receipt
        assert intake.receipts(asset.id)[0].id == receipt.id

        client.get_messages.return_value = message(82, attempt.marker)
        client.edit_message.side_effect = None
        client.edit_message.return_value = message(82, '更新标题')
        await bot.process(asset.id)
        assert client.edit_message.await_args.args[1:3] == (82, '更新标题')
        assert storage.get(asset.id).synced_revision == 2
        assert intake.asset_count == 1 and intake.asset(asset.id).media.caption == '源文\n正文'

    asyncio.run(scenario())


@pytest.mark.parametrize('source,relay', [(SourceRef(22, 9), 22), (None, 31)])
def test_never_edits_a_source_post_or_a_receipt_outside_the_configured_relay(source, relay):
    intake, asset = setup_asset(source=source, relay=relay)
    flow = TitleWorkflow(MemoryAssetTitles(), intake)
    flow.save(asset.id, 0, '新标题')
    client = bot_client(message(9, '原文'))
    asyncio.run(TitleBot(flow, client, 7, RELAY, policy=title_policy()).process(asset.id))
    client.edit_message.assert_not_awaited()
    client.send_file.assert_not_awaited()


def test_definite_copy_success_uses_telegram_message_id_then_updates_caption():
    intake, asset = setup_asset()
    storage = MemoryAssetTitles()
    flow = TitleWorkflow(storage, intake)
    client = bot_client(message(9, '原文'))
    client.edit_message.side_effect = errors.ChatAdminRequiredError(None)

    async def scenario():
        async def send(_peer, _media, *, caption, parse_mode):
            assert parse_mode is None
            sent = message(345, caption)
            client.get_messages.return_value = sent
            client.edit_message.side_effect = None
            client.edit_message.return_value = message(345, '新标题')
            return sent

        client.send_file.side_effect = send
        title_bot = TitleBot(flow, client, 7, RELAY, policy=title_policy())
        flow.save(asset.id, 0, '新标题')
        await title_bot.process(asset.id)
        assert intake.receipts(asset.id)[0].relay == (22, 345)
        assert storage.get(asset.id).state == 'pending'
        await title_bot.process(asset.id)
        assert client.edit_message.await_args.args[1:3] == (345, '新标题')
        assert storage.get(asset.id).state == 'synced'

    asyncio.run(scenario())


def test_new_title_saved_during_copy_authorization_skips_the_old_revision():
    intake, asset = setup_asset()
    storage = MemoryAssetTitles()
    flow = TitleWorkflow(storage, intake)
    client = bot_client(message(9, '源文'))
    client.edit_message.side_effect = errors.MessageAuthorRequiredError(None)
    checked = 0

    async def policy(_asset):
        nonlocal checked
        checked += 1
        if checked == 2:
            flow.save(asset.id, 1, '乙')
        return {'relayChatId': '22', 'allowed': True, 'copyAllowed': True}

    async def scenario():
        flow.save(asset.id, 0, '甲')
        bot = TitleBot(flow, client, 7, RELAY, policy=policy)
        await bot.process(asset.id)
        client.send_file.assert_not_awaited()
        assert len(intake.receipts(asset.id)) == 1
        assert storage.get(asset.id).title == '乙' and storage.get(asset.id).queued
        client.edit_message.side_effect = None
        client.edit_message.return_value = message(9, '乙')
        await bot.process(asset.id)
        assert storage.get(asset.id).synced_revision == 2

    asyncio.run(scenario())


@pytest.mark.parametrize('readback', [None, 'other-chat', 'other-document'])
def test_missing_or_mismatched_relay_stays_pending_until_explicit_retry(readback):
    intake, asset = setup_asset()
    storage = MemoryAssetTitles()
    flow = TitleWorkflow(storage, intake)
    wrong = message(9, '源文') if readback else None
    if readback == 'other-chat':
        wrong.chat_id = -1000000000088
    elif readback == 'other-document':
        wrong.document.size = 901
    client = bot_client(wrong)

    async def scenario():
        bot = TitleBot(flow, client, 7, RELAY, policy=title_policy())
        flow.save(asset.id, 0, '新标题')
        await bot.process(asset.id)
        assert storage.get(asset.id).state == 'pending' and not storage.get(asset.id).queued
        client.edit_message.assert_not_awaited()
        client.send_file.assert_not_awaited()
        client.get_messages.return_value = message(9, '源文')
        client.edit_message.return_value = message(9, '新标题')
        await bot.process(asset.id)
        client.edit_message.assert_not_awaited()
        flow.retry(asset.id, 1)
        await bot.process(asset.id)
        assert storage.get(asset.id).state == 'synced'

    asyncio.run(scenario())


@pytest.mark.parametrize('blocked', ['source', 'channel', 'forward', 'posting', 'limit'])
def test_fallback_copy_requires_every_authorization_and_an_eligible_message(blocked):
    intake, asset = setup_asset()
    storage = MemoryAssetTitles()
    flow = TitleWorkflow(storage, intake)
    remote = message(9, '源文')
    client = bot_client(remote)
    client.get_entity.return_value.noforwards = blocked == 'channel'
    client.get_entity.return_value.admin_rights.post_messages = blocked != 'posting'
    if blocked == 'forward':
        remote.fwd_from = SimpleNamespace(from_id=None, channel_post=None)
    client.edit_message.side_effect = (errors.FloodWaitError(None, capture=20) if blocked == 'limit'
                                       else errors.MessageAuthorRequiredError(None))
    flow.save(asset.id, 0, '新标题')
    bot = TitleBot(flow, client, 7, RELAY, policy=title_policy(can_copy=blocked != 'source'))
    asyncio.run(bot.process(asset.id))
    client.edit_message.assert_awaited_once()
    client.send_file.assert_not_awaited()
    assert storage.get(asset.id).state == 'pending' and len(intake.receipts(asset.id)) == 1


def test_internal_policy_is_bot_only_and_requires_copy_permission_for_known_sources(monkeypatch):
    intake, asset = setup_asset(source=SourceRef(24, 6))
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_RELAY', str(RELAY))
    monkeypatch.setenv('WVB_TELEGRAM_BOT_INTERNAL_TOKEN', 'offline-bot-token-fixture')
    monkeypatch.setenv('WVB_TELEGRAM_AGENT_INTERNAL_TOKEN', 'offline-agent-token-fixture')
    auth = OperatorAuth(TOKEN)
    path = f'/internal/asset-titles/{asset.id}/policy'
    bot_headers = {'Authorization': 'Bearer offline-bot-token-fixture'}
    for allow_copy in (False, True):
        app = FastAPI()
        registry = SourceRegistry([Source('src', 'channel', '来源', 24, allow_copy_media=allow_copy)])
        app.include_router(create_assets_router(AssetsWiring(
            memory_stores(intake, MemoryFieldStore()), 'memory', registry, auth, None, {})))
        api = TestClient(app)
        assert api.get(path, headers={'Authorization': f'Bearer {TOKEN}'}).status_code == 401
        reply = api.get(path, headers=bot_headers)
        assert reply.json() == {'relayChatId': '22', 'allowed': True, 'copyAllowed': allow_copy}
        monkeypatch.setenv('WVB_TELEGRAM_RELAY', '24')
        assert api.get(path, headers=bot_headers).json()['allowed'] is False
        monkeypatch.setenv('WVB_TELEGRAM_RELAY', str(RELAY))


def message(message_id, text, *, protected=False):
    return SimpleNamespace(id=message_id, chat_id=RELAY, raw_text=text, noforwards=protected,
                           document=SimpleNamespace(id=100, size=123),
                           media=types.InputMediaDocument(types.InputDocument(100, 10, b'reference')),
                           sender_id=7, fwd_from=None)


def title_policy(*, can_copy=True):
    return AsyncMock(return_value={'relayChatId': '22', 'allowed': True, 'copyAllowed': can_copy})


def bot_client(remote):
    peer = types.InputPeerChannel(22, 777)
    return SimpleNamespace(get_input_entity=AsyncMock(return_value=peer),
                           get_entity=AsyncMock(return_value=SimpleNamespace(id=22, broadcast=True, noforwards=False,
                               admin_rights=SimpleNamespace(post_messages=True))),
                           get_messages=AsyncMock(return_value=remote), edit_message=AsyncMock(), send_file=AsyncMock())
