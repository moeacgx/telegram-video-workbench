from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon import errors, types

from app import agent_entry, bot_entry
from app.intake import BotRef, IntakeConflict, Media, MemoryIntakeStore, NewAsset, SourceRef, dm_key, forward_key, resend_key
from app.telegram.inbox import PgInbox
from app.topics import Source

from tests.test_telegram_runtime import AsyncItems, video


RELAY = -1000000000022
PROTECTION_CASES = [('ttl_period', '期限'), ('ttl_seconds', '期限'),
                    ('noforwards', '内容保护'), ('chat', '内容保护')]


def protected_message(message_id, flag, *, caption='不会保留的正文'):
    message = video(message_id, caption=caption)
    message.document.id, message.sender_id = 42, 110
    message.noforwards = False
    message.media = SimpleNamespace()
    if flag == 'ttl_seconds':
        message.media.ttl_seconds = 3
    elif flag == 'chat':
        message.chat = SimpleNamespace(noforwards=True)
    elif flag:
        setattr(message, flag, True)
    return message


def event_for(message, *, channel=False):
    return SimpleNamespace(message=message, id=message.id, sender_id=110, out=False,
                           is_channel=channel, is_private=not channel, chat_id=RELAY if channel else 110)


def memory_inbox(conn=None):
    inbox = PgInbox(conn or SimpleNamespace(transaction=nullcontext))
    inbox.store = MemoryIntakeStore()
    inbox.finish = Mock()
    return inbox


def test_bot_channel_observation_confirms_a_copy_with_its_persisted_ticket():
    inbox = memory_inbox()
    ref = SourceRef(24, 6)
    registered = inbox.store.register(NewAsset('source', Media('video', size_bytes=123), ref=ref),
                                      'forward', forward_key(ref))
    ticket = f'wvbsource24m6c{"1" * 16}d42b{"a" * 24}n1p1'
    inbox.store.start_delivery([registered.receipt.id], tickets={registered.receipt.id: ticket})
    inbox.store.settle(registered.receipt.id, 'unknown', error='模拟发送后回执中断')
    payload = {
        'media': {'caption': f'原始说明\n{ticket}'},
        'document_id': 42,
        'sender_id': 7,
        'own_bot_id': None,
        'post': False,
        'reply_to': False,
        'forwarded': False,
    }

    receipt = inbox.observe(RELAY, 81, payload)

    assert receipt.status == 'sent'
    assert receipt.relay == (22, 81)
    assert receipt.asset_id == registered.asset.id

    other_ref = SourceRef(24, 7)
    other = inbox.store.register(NewAsset('source', Media('video', size_bytes=123), ref=other_ref),
                                 'forward', forward_key(other_ref))
    other_ticket = f'wvbsource24m7c{"2" * 16}d42b{"b" * 24}n1p1'
    inbox.store.start_delivery([other.receipt.id], tickets={other.receipt.id: other_ticket})
    payload['media']['caption'] = other_ticket
    payload['document_id'] = 43
    with pytest.raises(IntakeConflict):
        inbox.observe(RELAY, 82, payload)
    assert inbox.store.receipt(other.receipt.key).status == 'pending'


@pytest.mark.asyncio
async def test_private_timed_photo_records_rejection_without_creating_document_asset():
    message = protected_message(30, 'ttl_seconds')
    message.document = None
    inbox = memory_inbox()
    inbox.receive = Mock()
    bot_entry.record_update(inbox, event_for(message), 7, {110}, RELAY)
    payload = inbox.receive.call_args.args[-1]
    row = dict(kind='dm', bot_id=7, chat_id=110, message_id=30, payload=payload)
    tg = SimpleNamespace(get_input_entity=AsyncMock(), send_file=AsyncMock())

    await bot_entry.deliver_dm(inbox, tg, row, {110}, RELAY)

    assert '期限' in payload['rejection']
    assert inbox.store.asset_count == 0
    inbox.finish.assert_called_once_with(row, 'done', payload['rejection'])
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(('flag', 'reason'), PROTECTION_CASES)
async def test_private_event_rejects_before_serializing_or_sending_media(monkeypatch, flag, reason):
    input_media = Mock(return_value=types.InputMediaDocument(types.InputDocument(42, 99, b'offline')))
    monkeypatch.setattr(bot_entry.utils, 'get_input_media', input_media)
    inbox = memory_inbox()
    inbox.receive = Mock()
    bot_entry.record_update(inbox, event_for(protected_message(30, flag)), 7, {110}, RELAY)
    (kind, bot, chat, message_id, payload), data = inbox.receive.call_args
    assert data.get('media_ref') is None
    input_media.assert_not_called()
    assert '不会保留的正文' not in str(payload)
    row = dict(kind=kind, bot_id=bot, chat_id=chat, message_id=message_id, payload=payload, **data)
    tg = SimpleNamespace(get_input_entity=AsyncMock(), send_file=AsyncMock())

    await bot_entry.deliver_dm(inbox, tg, row, {110}, RELAY)

    receipt = inbox.store.receipt(dm_key(BotRef(7, 110, 30)))
    assert receipt.status == 'content_protected' and reason in receipt.error
    inbox.finish.assert_called_once_with(row, 'done', receipt.error)
    tg.get_input_entity.assert_not_awaited()
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_retry_checks_ttl_in_legacy_media_reference():
    inbox = memory_inbox()
    reference = types.InputMediaDocument(types.InputDocument(42, 99, b'offline'), ttl_seconds=3)
    row = dict(kind='dm', bot_id=7, chat_id=110, message_id=30, document_id=42, media_ref=bytes(reference),
               payload=dict(media=asdict(Media('video')), relay=RELAY, origin=None, protected=False))
    tg = SimpleNamespace(get_input_entity=AsyncMock(), send_file=AsyncMock(return_value=SimpleNamespace(id=52)))

    await bot_entry.deliver_dm(inbox, tg, row, {110}, RELAY)
    await bot_entry.deliver_dm(inbox, tg, row, {110}, RELAY)

    receipt = inbox.store.receipt(dm_key(BotRef(7, 110, 30)))
    assert receipt.status == 'content_protected' and '期限' in receipt.error
    tg.get_input_entity.assert_not_awaited()
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_lost_receipt_requires_unprotected_relay_observation(monkeypatch):
    reference = types.InputMediaDocument(types.InputDocument(42, 99, b'offline'))
    monkeypatch.setattr(bot_entry.utils, 'get_input_media', lambda _: reference)
    queued = {}
    conn = SimpleNamespace(transaction=nullcontext, execute=lambda *args: SimpleNamespace(
        fetchone=lambda: queued['private']))
    inbox = memory_inbox(conn)

    def receive(kind, bot_id, chat_id, message_id, payload, **metadata):
        queued[kind] = dict(kind=kind, bot_id=bot_id, chat_id=chat_id, message_id=message_id,
                            payload=payload, **metadata)

    inbox.receive = receive
    message = protected_message(30, None, caption='普通正文')
    bot_entry.record_update(inbox, event_for(message), 7, {110}, RELAY)
    queued['private'] = queued.pop('dm')
    tg = SimpleNamespace(get_input_entity=AsyncMock(return_value='中转'),
                         send_file=AsyncMock(side_effect=TimeoutError))
    row = queued['private']
    await bot_entry.deliver_dm(inbox, tg, row, {110}, RELAY)
    key = dm_key(BotRef(7, 110, 30))
    receipt = inbox.store.receipt(key)
    assert receipt.status == 'unknown'

    caption = tg.send_file.await_args.kwargs['caption']
    protected = protected_message(51, 'ttl_period', caption=caption)
    bot_entry.record_update(inbox, event_for(protected, channel=True), 7, {110}, RELAY)
    assert inbox.observe(RELAY, 51, queued['relay']['payload']) is None
    assert inbox.store.receipt(key).status == 'unknown'

    await bot_entry.deliver_dm(inbox, tg, row, {110}, RELAY)
    ordinary = protected_message(52, None, caption=caption)
    bot_entry.record_update(inbox, event_for(ordinary, channel=True), 7, {110}, RELAY)
    assert inbox.observe(RELAY, 52, queued['relay']['payload']).relay == (22, 52)
    assert inbox.store.receipt(key).status == 'sent'
    tg.send_file.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(('flag', 'reason'), PROTECTION_CASES)
async def test_live_and_history_relay_events_reject_before_observation(monkeypatch, flag, reason):
    class Recorder:
        receive = Mock()
        relay_due = Mock(return_value={'last_message_id': 51})
        relay_page = Mock()
        relay_retry = Mock()
        drain_relay = Mock()

    recorder = Recorder()
    message = protected_message(52, flag)
    bot_entry.record_update(recorder, event_for(message, channel=True), 7, {110}, RELAY)
    live = recorder.receive.call_args.args[-1]

    @asynccontextmanager
    async def open_user(connection, account):
        yield SimpleNamespace(get_input_entity=AsyncMock(return_value='中转'),
                              iter_messages=lambda *args, **kwargs: AsyncItems([message]))

    scan_conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: {'locked': True}))
    monkeypatch.setattr(agent_entry, 'PgInbox', lambda _: recorder)
    await agent_entry.reconcile_relay(lambda: nullcontext(scan_conn), RELAY, 'user:7', open_user=open_user)
    history = recorder.relay_page.call_args.args[1][0][1]
    assert recorder.relay_page.call_args.args[2] == 52
    assert history == live
    assert '不会保留的正文' not in str(live)

    row = dict(kind='relay', bot_id=0, chat_id=RELAY, message_id=52)
    conn = SimpleNamespace(transaction=nullcontext, execute=lambda *args: SimpleNamespace(
        fetchone=lambda: {'state': 'queued', 'payload': history}))
    inbox = memory_inbox(conn)
    inbox.store.delivery_receipt_for_ticket = Mock()
    inbox.apply_relay(row)
    inbox.store.delivery_receipt_for_ticket.assert_not_called()
    assert inbox.store.asset_count == 0
    assert reason in inbox.finish.call_args.args[2]


def source_client(message, *, read_again=None, forward=None, entity=None):
    return SimpleNamespace(get_entity=AsyncMock(return_value=entity or '来源'),
                           get_input_entity=AsyncMock(return_value='中转'),
                           get_messages=AsyncMock(side_effect=lambda _, ids: [message] if isinstance(ids, list)
                                                  else read_again),
                           forward_messages=forward or AsyncMock(side_effect=errors.MediaInvalidError(None)),
                           download_media=AsyncMock(), send_file=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize(('error', 'allow_copy', 'expected'), [
    (errors.ChatForwardsRestrictedError, True, 'content_protected'),
    (errors.ChatWriteForbiddenError, True, 'permission_denied'),
    (errors.MediaInvalidError, False, 'unsupported_form'),
])
async def test_source_only_downloads_after_technical_rejection_with_copy_permission(error, allow_copy, expected):
    message = protected_message(9, None, caption='普通正文')
    tg = source_client(message, forward=AsyncMock(side_effect=error(None)))
    source = Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=allow_copy)

    result, = await agent_entry.collect_job(MemoryIntakeStore(), tg, RELAY, {'source': asdict(source), 'ids': [9]})

    assert result['status'] == expected and result['error']
    tg.forward_messages.assert_awaited_once_with('中转', [9], from_peer='来源')
    tg.get_messages.assert_awaited_once_with('来源', ids=[9])
    tg.download_media.assert_not_awaited()
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(('flag', 'reason'), PROTECTION_CASES)
async def test_source_resend_rechecks_protection_after_native_forward_rejection(flag, reason):
    normal = protected_message(9, None)
    tg = source_client(normal, read_again=protected_message(9, flag))
    task = {'source': asdict(Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)), 'ids': [9]}
    store = MemoryIntakeStore()

    first, = await agent_entry.collect_job(store, tg, RELAY, task)
    retry, = await agent_entry.collect_job(store, tg, RELAY, task)

    assert first == retry and first['status'] == 'content_protected' and reason in first['error']
    tg.forward_messages.assert_awaited_once_with('中转', [9], from_peer='来源')
    assert tg.get_messages.await_count == 3
    tg.download_media.assert_not_awaited()
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_rejects_known_protection_but_preserves_native_album_forward():
    timed, normal = protected_message(6, 'ttl_period'), protected_message(7, None)
    timed.grouped_id = normal.grouped_id = 1
    tg = source_client(normal, forward=AsyncMock(return_value=[SimpleNamespace(id=81)]))
    tg.get_messages = AsyncMock(return_value=[normal, timed])
    task = {'source': asdict(Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)), 'ids': [7, 6]}

    rejected, sent = await agent_entry.collect_job(MemoryIntakeStore(), tg, RELAY, task)

    assert rejected['status'] == 'content_protected' and '期限' in rejected['error']
    assert sent['status'] == 'sent'
    tg.forward_messages.assert_awaited_once_with('中转', [7], from_peer='来源')
    tg.download_media.assert_not_awaited()
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_chat_protection_uses_resolved_entity_when_message_has_no_chat():
    message = protected_message(9, None)
    tg = source_client(message, entity=SimpleNamespace(noforwards=True))
    task = {'source': asdict(Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)), 'ids': [9]}

    result, = await agent_entry.collect_job(MemoryIntakeStore(), tg, RELAY, task)

    assert result['status'] == 'content_protected' and '内容保护' in result['error']
    tg.forward_messages.assert_not_awaited()
    tg.download_media.assert_not_awaited()
    tg.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_resend_lost_receipt_waits_for_eligible_relay_evidence():
    normal = protected_message(9, None, caption='普通正文')
    tg = source_client(normal, read_again=normal)
    task = {'source': asdict(Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)), 'ids': [9]}
    store = MemoryIntakeStore()
    folders = []

    async def download(message, *, file):
        folder = Path(file)
        folders.append(folder)
        assert folder.is_dir()
        return str(folder / 'offline.mp4')

    tg.download_media.side_effect = download
    tg.send_file.side_effect = TimeoutError
    recovered = protected_message(82, 'ttl_seconds')

    def history(relay, *, search, limit):
        assert search == store.receipt(resend_key(SourceRef(24, 9))).ticket
        recovered.raw_text = f'普通正文\n{search}'
        return AsyncItems([recovered])

    tg.iter_messages = history
    lost, = await agent_entry.collect_job(store, tg, RELAY, task)
    blocked, = await agent_entry.collect_job(store, tg, RELAY, task)
    recovered = protected_message(83, None)
    sent, = await agent_entry.collect_job(store, tg, RELAY, task)

    assert lost['status'] == blocked['status'] == 'unknown' and '期限' in blocked['error']
    assert sent['status'] == 'sent' and store.receipt(resend_key(SourceRef(24, 9))).relay == (22, 83)
    tg.forward_messages.assert_awaited_once()
    tg.download_media.assert_awaited_once()
    tg.send_file.assert_awaited_once()
    assert all(not folder.exists() for folder in folders)
