"""收片服务：三入口、同回执重复、相册、技术性补发、发送结果未知。

全部是合成事件，经 FakeSource / FakeBot 走一个模拟中转频道；不连 Telegram、不读任何凭据。
"""
from __future__ import annotations

import asyncio

import pytest
from telethon import errors

from app.intake import (
    Album, BotMessage, BotRef, IntakeService, IntakeUnavailable, Media, NewAsset, NotAuthorized, RelayEvent, SourceMessage, SourceRef,
    dm_key, forward_key, resend_key,
)
from tests.test_intake_support import (  # noqa: F401 — store/rig 是夹具
    ACCOUNT, BOT, OTHER, RELAY, SOURCE, Channel, FakeBot, FakeSource, count, policy, rig, store, video,
)

run = asyncio.run


def msg(message_id: int, *, chat: int = SOURCE, topic: int | None = None, album: Album | None = None,
        name: str = 'clip.mp4') -> SourceMessage:
    return SourceMessage(ref=SourceRef(chat, message_id, topic), media=video(name), album=album)


def dm(message_id: int, *, chat: int = 4242, origin: SourceRef | None = None, name: str = 'clip.mp4') -> BotMessage:
    return BotMessage(bot=BotRef(BOT, chat, message_id), media=video(name), origin=origin)


# ---- 入口一：授权来源历史 ---------------------------------------------------------------

def test_history_is_forwarded_natively_with_real_relay_ids_and_topic_location(rig):
    results = run(rig.service.collect(policy(), [msg(10, topic=5), msg(11, topic=5)]))
    assert [r.receipt.status for r in results] == ['sent', 'sent']
    assert [r.receipt.relay for r in results] == [(RELAY, 501), (RELAY, 507)]
    assert [r.receipt.lane for r in results] == ['forward', 'forward']
    assert all(r.asset.origin == 'source' and r.asset.ref.topic_id == 5 for r in results)
    assert rig.source.resend_calls == []
    assert [acct for acct, _ in rig.source.forward_calls] == [ACCOUNT, ACCOUNT]


def test_collecting_the_same_history_twice_imports_and_forwards_once(rig):
    first = run(rig.service.collect(policy(), [msg(10), msg(11)]))
    again = run(rig.service.collect(policy(), [msg(11), msg(10), msg(10)]))
    assert len(rig.source.forward_calls) == 2
    assert all(r.duplicate for r in again)
    assert {r.asset.id for r in again} == {r.asset.id for r in first}
    assert count(rig.store, 'intake_assets') == 2
    assert count(rig.store, 'intake_receipts') == 2


def test_every_source_message_is_registered_before_anything_is_forwarded(rig):
    seen: list[int] = []
    original = rig.source.forward

    async def watching(account, refs):
        seen.append(count(rig.store, 'intake_assets'))
        return await original(account, refs)

    rig.source.forward = watching
    run(rig.service.collect(policy(), [msg(10), msg(11), msg(12)]))
    assert seen == [3, 3, 3]


def test_same_named_topics_in_two_groups_stay_two_locations(rig):
    a = run(rig.service.collect(policy(SOURCE), [msg(10, chat=SOURCE, topic=5, name='第1集.mp4')]))[0]
    b = run(rig.service.collect(policy(OTHER), [msg(10, chat=OTHER, topic=5, name='第1集.mp4')]))[0]
    assert a.asset.id != b.asset.id
    assert (a.asset.ref.chat_id, a.asset.ref.topic_id) == (SOURCE, 5)
    assert (b.asset.ref.chat_id, b.asset.ref.topic_id) == (OTHER, 5)


def test_a_file_name_never_merges_two_source_messages(rig):
    results = run(rig.service.collect(policy(), [msg(10, name='同名.mp4'), msg(11, name='同名.mp4')]))
    assert len({r.asset.id for r in results}) == 2
    assert len(rig.source.forward_calls) == 2


def test_late_album_caption_fills_existing_asset_title(rig):
    ref = SourceRef(SOURCE, 31)
    first = rig.store.register(NewAsset('source', Media('video', file_name='Svip_3.mp4'), ref=ref),
                               'forward', forward_key(ref))
    updated = rig.store.register(NewAsset('source', Media('video', caption='相册作品标题'), ref=ref),
                                 'forward', forward_key(ref))
    assert updated.asset.id == first.asset.id
    assert updated.asset.media.caption == '相册作品标题'


def test_unauthorized_sources_are_refused_before_any_read_or_write(rig):
    with pytest.raises(NotAuthorized, match='不属于授权来源'):
        run(rig.service.collect(policy(SOURCE), [msg(10, chat=OTHER)]))
    with pytest.raises(NotAuthorized, match='没有授权账号'):
        run(rig.service.collect(policy(account=None), [msg(10)]))
    with pytest.raises(NotAuthorized, match='授权的话题'):
        run(rig.service.collect(policy(topic=5), [msg(10, topic=6)]))
    with pytest.raises(ValueError, match='频道消息'):
        run(rig.service.collect(policy(kind='channel'), [msg(10, topic=6)]))
    assert rig.source.forward_calls == []
    assert count(rig.store, 'intake_assets') == 0


def test_history_without_a_source_transport_is_unavailable(store):
    service = IntakeService(store, relay_chat_id=RELAY, bot=FakeBot(Channel()))
    with pytest.raises(IntakeUnavailable):
        run(service.collect(policy(), [msg(10)]))


# ---- 相册 -----------------------------------------------------------------------------

def album(index: int, size: int | None = 3, group: int = 77) -> Album:
    return Album(group, index, size)


def test_album_members_are_forwarded_together_in_album_order_with_their_own_receipts(rig):
    shuffled = [msg(23, album=album(3)), msg(21, album=album(1)), msg(22, album=album(2))]
    results = run(rig.service.collect(policy(), shuffled))
    assert rig.source.forward_calls == [(ACCOUNT, [SourceRef(SOURCE, 21), SourceRef(SOURCE, 22), SourceRef(SOURCE, 23)])]
    assert [r.asset.album.index for r in results] == [1, 2, 3]
    # 每个成员都是它自己的真实消息 ID；频道里的 ID 不连续，不能从首条推算
    assert [r.receipt.relay[1] for r in results] == [501, 507, 512]
    assert [a.ref.message_id for a in rig.store.album(SOURCE, 77)] == [21, 22, 23]


def test_a_partly_collected_album_only_forwards_the_missing_member(rig):
    run(rig.service.collect(policy(), [msg(21, album=album(1)), msg(22, album=album(2))]))
    results = run(rig.service.collect(policy(), [msg(21, album=album(1)), msg(22, album=album(2)),
                                                 msg(23, album=album(3))]))
    assert rig.source.forward_calls[-1] == (ACCOUNT, [SourceRef(SOURCE, 23)])
    assert [r.duplicate for r in results] == [True, True, False]
    assert [a.album.index for a in rig.store.album(SOURCE, 77)] == [1, 2, 3]


def test_retry_unstarted_album_members_preserves_delivered_sibling_and_receipt_ids(rig):
    members = [msg(i, album=album(i - 20)) for i in (21, 22, 23)]
    sent, = run(rig.service.collect(policy(), members[-1:]))
    held = []
    for member in members[:2]:
        new = NewAsset('source', member.media, ref=member.ref, album=member.album)
        receipt = rig.store.register(new, 'forward', forward_key(member.ref)).receipt
        held.append(rig.store.settle(receipt.id, 'unknown', error='未开始投递'))
    rig.source.lookup_error = LookupError('未开始投递，不能认领其他中转消息。')
    worker = IntakeService(rig.store, relay_chat_id=RELAY, source=rig.source, recover_pending=True)
    first = run(worker.collect(policy(), members))
    again = run(worker.collect(policy(), members))
    assert rig.source.lookup_calls == []
    assert rig.source.forward_calls == [(ACCOUNT, [members[2].ref]), (ACCOUNT, [m.ref for m in members[:2]])]
    assert [r.receipt.id for r in first] == [held[0].id, held[1].id, sent.receipt.id]
    assert all(r.receipt.status == 'sent' and r.duplicate for r in again)


def test_unverified_started_sibling_blocks_partial_album_until_it_is_confirmed(rig):
    members = [msg(i, album=album(i - 20)) for i in (21, 22, 23)]
    rig.source.forward_plan[(SOURCE, 21)] = ['unknown_delivered']
    worker = IntakeService(rig.store, relay_chat_id=RELAY, source=rig.source, recover_pending=True)
    run(worker.collect(policy(), members[:1]))
    rig.source.lookup_error = TimeoutError()
    waiting = run(worker.collect(policy(), members))
    assert waiting[0].receipt.attempt_started and waiting[0].receipt.status == 'unknown'
    assert len(rig.source.forward_calls) == 1
    rig.source.lookup_error = None
    finished = run(worker.collect(policy(), members))
    assert [refs for _, refs in rig.source.forward_calls] == [[members[0].ref], [m.ref for m in members[1:]]]
    assert all(result.receipt.status == 'sent' for result in finished)


def test_albums_and_singles_are_processed_in_history_order(rig):
    run(rig.service.collect(policy(), [msg(40), msg(32, album=album(2, 2, 88)), msg(31, album=album(1, 2, 88)),
                                       msg(5)]))
    assert [[r.message_id for r in refs] for _, refs in rig.source.forward_calls] == [[5], [31, 32], [40]]


def test_an_album_with_a_repeated_member_index_is_refused(rig):
    with pytest.raises(ValueError, match='重复的成员序号'):
        run(rig.service.collect(policy(), [msg(21, album=Album(77, 1)), msg(22, album=Album(77, 1))]))
    assert rig.source.forward_calls == []


def test_album_with_mixed_sizes_is_refused(rig):
    with pytest.raises(ValueError, match='成员数不一致'):
        run(rig.service.collect(policy(), [msg(21, album=Album(77, 1, 2)), msg(22, album=Album(77, 2, 3))]))


def test_one_album_member_failing_does_not_rewrite_the_others(rig):
    rig.source.forward_plan[(SOURCE, 22)] = ['permission_denied']
    results = run(rig.service.collect(policy(), [msg(21, album=album(1)), msg(22, album=album(2)),
                                                 msg(23, album=album(3))]))
    assert [r.receipt.status for r in results] == ['sent', 'permission_denied', 'sent']
    assert [r.receipt.relay for r in results] == [(RELAY, 501), None, (RELAY, 507)]


# ---- 技术性补发 ------------------------------------------------------------------------

def test_unsupported_form_falls_back_to_download_and_resend_when_copy_is_allowed(rig):
    rig.source.forward_plan[(SOURCE, 10)] = ['unsupported_form']
    result = run(rig.service.collect(policy(allow_copy=True), [msg(10)]))[0]
    assert rig.source.resend_calls == [(ACCOUNT, SourceRef(SOURCE, 10))]
    assert result.receipt.lane == 'resend' and result.receipt.status == 'sent'
    assert result.receipt.relay == (RELAY, 501)
    assert rig.store.receipt(forward_key(SourceRef(SOURCE, 10))).status == 'unsupported_form'
    assert count(rig.store, 'intake_assets') == 1  # 补发不是新素材


def test_unsupported_form_is_not_resent_when_the_source_forbids_copying(rig):
    rig.source.forward_plan[(SOURCE, 10)] = ['unsupported_form']
    result = run(rig.service.collect(policy(allow_copy=False), [msg(10)]))[0]
    assert rig.source.resend_calls == []
    assert result.receipt.status == 'unsupported_form' and result.decision == 'stop_unsupported'


@pytest.mark.parametrize('outcome, decision', [
    ('permission_denied', 'stop_permission'),
    ('content_protected', 'stop_protected'),
])
def test_permission_and_protection_are_recorded_apart_and_never_resent(rig, outcome, decision):
    rig.source.forward_plan[(SOURCE, 10)] = [outcome]
    result = run(rig.service.collect(policy(allow_copy=True), [msg(10)]))[0]
    assert result.receipt.status == outcome and result.decision == decision
    assert rig.source.resend_calls == []
    run(rig.service.collect(policy(allow_copy=True), [msg(10)]))
    assert len(rig.source.forward_calls) == 1 and rig.source.resend_calls == []


@pytest.mark.parametrize('exc, status', [
    (errors.ChatForwardsRestrictedError(request=None), 'content_protected'),
    (errors.ChatWriteForbiddenError(request=None), 'permission_denied'),
    (errors.ChannelPrivateError(request=None), 'permission_denied'),
    (errors.MediaInvalidError(request=None), 'unsupported_form'),
])
def test_telethon_rejections_raised_by_the_adapter_are_classified(rig, exc, status):
    rig.source.raise_before = exc
    result = run(rig.service.collect(policy(allow_copy=False), [msg(10)]))[0]
    assert result.receipt.status == status
    assert type(exc).__name__ in result.receipt.error


def test_a_resend_happens_once_even_if_it_is_also_unsupported(rig):
    rig.source.forward_plan[(SOURCE, 10)] = ['unsupported_form']
    rig.source.resend_plan[(SOURCE, 10)] = ['unsupported_form']
    result = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert result.decision == 'stop_unsupported' and result.receipt.lane == 'resend'
    run(rig.service.collect(policy(), [msg(10)]))
    assert len(rig.source.resend_calls) == 1 and len(rig.source.forward_calls) == 1


def test_a_resend_interrupted_before_it_started_is_picked_up_on_the_next_run(rig):
    rig.source.forward_plan[(SOURCE, 10)] = ['unsupported_form']
    run(rig.service.collect(policy(allow_copy=False), [msg(10)]))  # 当时没开补发
    result = run(rig.service.collect(policy(allow_copy=True), [msg(10)]))[0]  # 来源后来允许复制
    assert len(rig.source.forward_calls) == 1
    assert rig.source.resend_calls == [(ACCOUNT, SourceRef(SOURCE, 10))]
    assert result.receipt.lane == 'resend' and result.receipt.status == 'sent'


# ---- 发送结果未知 ----------------------------------------------------------------------

def test_an_unknown_forward_is_recorded_and_never_triggers_a_resend(rig):
    rig.source.raise_after = TimeoutError('等不到回执')
    result = run(rig.service.collect(policy(allow_copy=True), [msg(10)]))[0]
    assert result.receipt.status == 'unknown' and result.decision == 'reconcile'
    assert 'TimeoutError' in result.receipt.error
    assert rig.source.resend_calls == []


def test_an_unknown_forward_that_did_arrive_is_reconciled_not_sent_again(rig):
    rig.source.raise_after = TimeoutError('等不到回执')
    run(rig.service.collect(policy(), [msg(10)]))
    result = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert len(rig.source.forward_calls) == 1
    assert rig.source.lookup_calls == [(ACCOUNT, SourceRef(SOURCE, 10), forward_key(SourceRef(SOURCE, 10)))]
    assert result.receipt.status == 'sent' and result.receipt.relay == (RELAY, 501)
    assert len(rig.channel.messages) == 1


def test_an_unknown_forward_that_never_arrived_is_retried_exactly_once_after_checking(rig):
    rig.source.raise_before = ConnectionError('断线')
    run(rig.service.collect(policy(), [msg(10)]))
    second = run(rig.service.collect(policy(), [msg(10)]))[0]
    third = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert len(rig.source.lookup_calls) == 1
    assert len(rig.source.forward_calls) == 2
    assert second.receipt.status == 'sent' and not second.duplicate
    assert third.duplicate and len(rig.channel.messages) == 1


def test_when_checking_fails_the_receipt_stays_unknown_and_nothing_is_sent(rig):
    rig.source.raise_after = TimeoutError('等不到回执')
    run(rig.service.collect(policy(), [msg(10)]))
    rig.source.lookup_error = ConnectionError('查不到')
    result = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert result.receipt.status == 'unknown' and '核对失败' in result.receipt.error
    assert len(rig.source.forward_calls) == 1


def test_a_short_answer_from_the_adapter_makes_the_whole_batch_unknown(rig):
    rig.source.answer_count = 1
    results = run(rig.service.collect(policy(), [msg(21, album=album(1, 2)), msg(22, album=album(2, 2))]))
    assert [r.receipt.status for r in results] == ['unknown', 'unknown']
    assert '无法逐成员对应' in results[0].receipt.error


def test_an_unknown_resend_is_checked_before_anything_else(rig):
    rig.source.forward_plan[(SOURCE, 10)] = ['unsupported_form']
    rig.source.resend_plan[(SOURCE, 10)] = ['unknown_delivered']
    first = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert first.receipt.lane == 'resend' and first.receipt.status == 'unknown'
    second = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert len(rig.source.resend_calls) == 1
    assert second.receipt.key == resend_key(SourceRef(SOURCE, 10)) and second.receipt.status == 'sent'


def test_explicit_reconcile_needs_the_source_authorization(rig):
    rig.source.raise_after = TimeoutError('等不到回执')
    run(rig.service.collect(policy(), [msg(10)]))
    key = forward_key(SourceRef(SOURCE, 10))
    with pytest.raises(NotAuthorized):
        run(rig.service.reconcile(key))
    with pytest.raises(NotAuthorized):
        run(rig.service.reconcile(key, policy=policy(OTHER)))
    receipt = run(rig.service.reconcile(key, policy=policy()))
    assert receipt.status == 'sent' and receipt.relay == (RELAY, 501)
    assert run(rig.service.reconcile(key, policy=policy())) == receipt  # 已结案原样返回
    with pytest.raises(LookupError):
        run(rig.service.reconcile('src:1:2:fwd', policy=policy()))


# ---- 入口二：Bot 私聊 -------------------------------------------------------------------

def test_a_private_message_is_copied_by_the_bot_without_any_source_account(store):
    channel = Channel()
    bot = FakeBot(channel)
    service = IntakeService(store, relay_chat_id=RELAY, bot=bot)  # 没有来源适配器，也没有来源账号
    result = run(service.receive_dm(dm(3)))
    assert result.asset.origin == 'bot_dm' and result.asset.ref is None
    assert result.receipt.lane == 'dm' and result.receipt.status == 'sent'
    assert result.receipt.key == dm_key(BotRef(BOT, 4242, 3))
    assert bot.copy_calls == [BotRef(BOT, 4242, 3)]


def test_the_same_private_message_twice_is_one_asset_and_one_copy(rig):
    first = run(rig.service.receive_dm(dm(3)))
    again = run(rig.service.receive_dm(dm(3)))
    assert again.duplicate and again.asset.id == first.asset.id and again.receipt == first.receipt
    assert len(rig.bot.copy_calls) == 1
    assert count(rig.store, 'intake_receipts') == 1


def test_two_private_forwards_without_a_source_id_are_never_merged(rig):
    a = run(rig.service.receive_dm(dm(3, name='同名.mp4')))
    b = run(rig.service.receive_dm(dm(4, name='同名.mp4')))
    assert a.asset.id != b.asset.id
    assert len(rig.bot.copy_calls) == 2


def test_same_message_id_from_another_bot_or_chat_is_a_different_message(rig):
    run(rig.service.receive_dm(dm(3, chat=4242)))
    run(rig.service.receive_dm(dm(3, chat=4343)))
    other = BotMessage(bot=BotRef(BOT + 1, 4242, 3), media=video())
    run(rig.service.receive_dm(other))
    assert count(rig.store, 'intake_assets') == 3


def test_a_private_forward_of_a_collected_message_joins_it_without_a_second_copy(rig):
    collected = run(rig.service.collect(policy(), [msg(10, topic=5)]))[0]
    result = run(rig.service.receive_dm(dm(3, origin=SourceRef(SOURCE, 10))))
    assert result.duplicate and result.asset.id == collected.asset.id
    assert result.receipt == collected.receipt
    assert rig.bot.copy_calls == []
    assert result.asset.ref.topic_id == 5  # 来源采集记下的话题定位没被私聊覆盖


def test_collecting_a_source_already_delivered_by_private_message_does_not_forward_again(rig):
    delivered = run(rig.service.receive_dm(dm(3, origin=SourceRef(SOURCE, 10))))
    result = run(rig.service.collect(policy(), [msg(10, topic=5)]))[0]
    assert result.duplicate and result.receipt == delivered.receipt
    assert count(rig.store, 'intake_assets') == 1
    assert result.asset.ref.topic_id == 5  # 同一素材，补上了来源采集才知道的话题定位
    assert len(rig.bot.copy_calls) == 1 and rig.source.forward_calls == []


def test_an_unknown_bot_copy_is_checked_before_it_is_copied_again(rig):
    rig.bot.plan[(BOT, 4242, 3)] = ['unknown_delivered']
    first = run(rig.service.receive_dm(dm(3)))
    assert first.receipt.status == 'unknown' and first.decision == 'reconcile'
    again = run(rig.service.receive_dm(dm(3)))
    assert rig.bot.lookup_calls == [BotRef(BOT, 4242, 3)]
    assert len(rig.bot.copy_calls) == 1
    assert again.receipt.status == 'sent' and again.receipt.relay == (RELAY, 501)


def test_explicit_reconcile_of_a_bot_copy_uses_only_the_bot(store):
    channel = Channel()
    bot = FakeBot(channel)
    bot.plan[(BOT, 4242, 3)] = ['unknown_lost', 'sent']
    service = IntakeService(store, relay_chat_id=RELAY, bot=bot)
    run(service.receive_dm(dm(3)))
    receipt = run(service.reconcile(dm_key(BotRef(BOT, 4242, 3))))
    assert receipt.status == 'absent'
    retried = run(service.receive_dm(dm(3)))
    assert retried.receipt.status == 'sent' and len(bot.copy_calls) == 2


def test_private_intake_without_a_bot_transport_is_unavailable(store):
    service = IntakeService(store, relay_chat_id=RELAY, source=FakeSource(Channel()))
    with pytest.raises(IntakeUnavailable):
        run(service.receive_dm(dm(3)))


# ---- 入口三：中转频道 -------------------------------------------------------------------

def test_a_message_posted_straight_into_the_relay_channel_becomes_an_asset(rig):
    event = RelayEvent(chat_id=RELAY, message_id=880, media=video('直接投递.mp4'))
    first = rig.service.observe_relay(event)
    again = rig.service.observe_relay(event)
    assert first.asset.origin == 'relay' and first.asset.ref is None
    assert first.receipt.lane == 'relay' and first.receipt.relay == (RELAY, 880) and not first.duplicate
    assert again.duplicate and again.receipt == first.receipt
    assert count(rig.store, 'intake_assets') == 1


def test_the_relay_listener_after_the_send_receipt_adds_nothing(rig):
    sent = run(rig.service.collect(policy(), [msg(10)]))[0]
    seen = rig.service.observe_relay(RelayEvent(RELAY, 501, video(), carries=SourceRef(SOURCE, 10)))
    assert seen.duplicate and seen.receipt == sent.receipt
    assert count(rig.store, 'intake_receipts') == 1


def test_the_relay_listener_before_the_send_receipt_is_merged_into_it(rig):
    observed = []
    rig.channel.on_deliver = lambda d: observed.append(
        rig.service.observe_relay(RelayEvent(RELAY, d.message_id, video(), carries=d.ref)))
    result = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert not observed[0].duplicate and observed[0].receipt.key == forward_key(SourceRef(SOURCE, 10))
    assert result.receipt.status == 'sent' and result.receipt.relay == (RELAY, 501)
    assert count(rig.store, 'intake_receipts') == 1


def test_an_observed_delivery_is_not_undone_by_a_late_unknown_answer(rig):
    rig.channel.on_deliver = lambda d: rig.service.observe_relay(
        RelayEvent(RELAY, d.message_id, video(), carries=d.ref))
    rig.source.forward_plan[(SOURCE, 10)] = ['unknown_delivered']
    result = run(rig.service.collect(policy(), [msg(10)]))[0]
    assert result.receipt.status == 'sent' and result.receipt.relay == (RELAY, 501)
    assert rig.source.lookup_calls == [] and rig.source.resend_calls == []


def test_a_bot_copy_seen_in_the_channel_first_stops_a_second_copy(rig):
    rig.service.observe_relay(RelayEvent(RELAY, 880, video(), carries=BotRef(BOT, 4242, 3)))
    result = run(rig.service.receive_dm(dm(3)))
    assert result.duplicate and result.receipt.relay == (RELAY, 880)
    assert rig.bot.copy_calls == []
    assert count(rig.store, 'intake_assets') == 1


def test_events_from_any_other_channel_are_refused(rig):
    with pytest.raises(NotAuthorized):
        rig.service.observe_relay(RelayEvent(RELAY + 1, 880, video()))
    assert count(rig.store, 'intake_assets') == 0
