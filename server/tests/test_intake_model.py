"""收片领域模型、去重键、错误归类与 0003 迁移的离线核对（不需要数据库）。"""
from __future__ import annotations

import re
import uuid

import pytest
from telethon import errors

from app.intake import (
    Album, BotRef, IntakeConflict, Media, MemoryIntakeStore, NewAsset, RelayEvent, Sent, SourcePolicy, SourceRef,
    classify, decide, dm_key, forward_key, policy_for, relay_key, resend_key,
)
from app.migrate import MIGRATIONS_DIR, discover, latest_version
from app.topics import Source
from tests.test_intake_support import RELAY, count, store, video  # noqa: F401 — store 是夹具

MIGRATION = '0003_intake'


def sql() -> str:
    return dict((v, s) for v, _, s in discover(MIGRATIONS_DIR))[MIGRATION]


# ---- 处置矩阵 --------------------------------------------------------------------------

@pytest.mark.parametrize('outcome, allow, resent, expected', [
    ('sent', True, False, 'done'),
    ('unknown', True, False, 'reconcile'),
    ('unknown', False, True, 'reconcile'),
    ('permission_denied', True, False, 'stop_permission'),
    ('content_protected', True, False, 'stop_protected'),
    ('unsupported_form', True, False, 'resend'),
    ('unsupported_form', False, False, 'stop_unsupported'),
    ('unsupported_form', True, True, 'stop_unsupported'),
])
def test_only_an_unsupported_form_with_copy_allowed_leads_to_a_resend(outcome, allow, resent, expected):
    assert decide(outcome, allow_copy_media=allow, already_resent=resent) == expected


def test_an_unrecognised_outcome_is_an_error():
    with pytest.raises(ValueError):
        decide('failed', allow_copy_media=True)


# ---- 值对象 ----------------------------------------------------------------------------

def test_a_sent_answer_must_name_its_relay_message_and_others_must_not():
    with pytest.raises(ValueError, match='必须带中转消息 ID'):
        Sent('sent')
    with pytest.raises(ValueError, match='不能带消息 ID'):
        Sent('unknown', message_id=5)
    assert Sent('unknown', ticket='t-1').message_id is None


@pytest.mark.parametrize('build', [
    lambda: Album(77, 0),
    lambda: Album(77, 3, 2),
    lambda: Album(0, 1),
    lambda: SourceRef(0, 1),
    lambda: SourceRef(1, 1, topic_id=0),
    lambda: BotRef(1, 1, -5),
    lambda: Media(kind='photo'),
    lambda: Media(kind='video', file_name=''),
    lambda: SourcePolicy(chat_id=1, allow_copy_media=True, kind='channel', topic_id=5),
    lambda: NewAsset(origin='source', media=video()),
    lambda: NewAsset(origin='bot_dm', media=video(), album=Album(1, 1)),
])
def test_invalid_identities_are_refused(build):
    with pytest.raises(ValueError):
        build()


def test_keys_are_stable_and_match_the_database_check():
    pattern = re.search(r"dedupe_key ~ '([^']+)'", sql()).group(1)
    keys = [forward_key(SourceRef(7001, 10)), resend_key(SourceRef(7001, 10)), dm_key(BotRef(81, 4242, 3)),
            relay_key(9000, 501)]
    assert keys == ['src:7001:10:fwd', 'src:7001:10:resend', 'bot:81:4242:3', 'relay:9000:501']
    assert all(re.fullmatch(pattern, k) for k in keys)
    # 话题只是定位，不进去重键：同一条消息带不带话题都是同一个键
    assert forward_key(SourceRef(7001, 10, 5)) == forward_key(SourceRef(7001, 10))


# ---- 错误归类 --------------------------------------------------------------------------

@pytest.mark.parametrize('exc, outcome', [
    (errors.ChatForwardsRestrictedError(request=None), 'content_protected'),
    (errors.ChatAdminRequiredError(request=None), 'permission_denied'),
    (errors.UserBannedInChannelError(request=None), 'permission_denied'),
    (errors.GroupedMediaInvalidError(request=None), 'unsupported_form'),
    (errors.MessageIdInvalidError(request=None), 'unknown'),
    (errors.FloodWaitError(request=None, capture=30), 'unknown'),
    (TimeoutError('超时'), 'unknown'),
    (ConnectionResetError('断线'), 'unknown'),
])
def test_only_clear_rejections_are_classified_and_everything_else_is_unknown(exc, outcome):
    assert classify(exc) == outcome


# ---- 来源授权沿用服务端来源配置 ---------------------------------------------------------

def test_policy_comes_from_the_configured_source_and_copying_defaults_to_no():
    group = Source(id='g-winter', kind='group', name='冬日外景', peer=-1000000007001, account='user:7200000001', forum=True)
    policy = policy_for(group, topic_id=5)
    assert (policy.chat_id, policy.account, policy.kind, policy.topic_id) == (7001, 'user:7200000001', 'group', 5)
    assert policy.allow_copy_media is False  # 来源配置没写 allowCopy 就不允许下载补发
    copying = Source(id='g-cut', kind='group', name='北地剪辑', peer=7002, allow_copy_media=True)
    assert policy_for(copying).allow_copy_media is True
    channel = Source(id='ch-north', kind='channel', name='北境频道', peer=100)
    assert policy_for(channel).account is None


# ---- 存储契约：结案与归并（内存；有隔离库时也跑 PostgreSQL） -------------------------------

def test_a_delivered_receipt_is_never_downgraded_and_never_moved(store):
    reg = store.register(NewAsset(origin='source', media=video(), ref=SourceRef(7001, 10)), 'forward',
                         forward_key(SourceRef(7001, 10)))
    sent = store.settle(reg.receipt.id, 'sent', relay=(RELAY, 501))
    assert store.settle(reg.receipt.id, 'unknown', error='迟到的超时') == sent
    assert store.settle(reg.receipt.id, 'sent', relay=(RELAY, 501)) == sent
    with pytest.raises(IntakeConflict):
        store.settle(reg.receipt.id, 'sent', relay=(RELAY, 502))
    with pytest.raises(ValueError):
        store.settle(reg.receipt.id, 'sent')
    assert store.claim(reg.receipt.id) is None  # 只有 absent 能被重新占用


def test_an_observation_row_is_folded_into_the_send_receipt_that_claims_it(store):
    ref = SourceRef(7001, 10)
    new = NewAsset(origin='source', media=video(), ref=ref)
    forward = store.register(new, 'forward', forward_key(ref))
    store.settle(forward.receipt.id, 'unknown')
    resend = store.register(new, 'resend', resend_key(ref))  # 两条在途回执：观察无法判断归谁
    seen = store.observe_relay(RelayEvent(RELAY, 700, video(), carries=ref))
    assert seen.receipt.lane == 'relay' and seen.fresh
    merged = store.settle(forward.receipt.id, 'sent', relay=(RELAY, 700))
    assert merged.relay == (RELAY, 700)
    assert store.receipt(relay_key(RELAY, 700)) is None
    assert count(store, 'intake_receipts') == 2
    with pytest.raises(IntakeConflict):
        store.settle(resend.receipt.id, 'sent', relay=(RELAY, 700))  # 同一条中转消息不能被第二条回执认领


def test_a_relay_message_owned_by_another_asset_is_a_conflict(store):
    store.observe_relay(RelayEvent(RELAY, 700, video()))  # 来源不明的直接投递
    reg = store.register(NewAsset(origin='source', media=video(), ref=SourceRef(7001, 10)), 'forward',
                         forward_key(SourceRef(7001, 10)))
    with pytest.raises(IntakeConflict):
        store.settle(reg.receipt.id, 'sent', relay=(RELAY, 700))


def test_unknown_receipt_ids_are_an_error(store):
    with pytest.raises(LookupError):
        store.settle(uuid.uuid4(), 'absent')


def test_the_memory_store_is_not_shared_between_instances():
    a, b = MemoryIntakeStore(), MemoryIntakeStore()
    a.observe_relay(RelayEvent(RELAY, 700, video()))
    assert a.asset_count == 1 and b.asset_count == 0


# ---- 0003 迁移 --------------------------------------------------------------------------

def test_intake_tables_arrive_as_the_appended_0003_migration():
    versions = [v for v, _, _ in discover(MIGRATIONS_DIR)]
    assert versions[:3] == ['0001_init', '0002_account_sessions', MIGRATION]
    assert latest_version(MIGRATIONS_DIR) >= MIGRATION


def test_0003_does_not_touch_delivered_tables():
    text = sql()
    for table in ('drafts', 'episodes', 'frames', 'attachments', 'account_sessions'):
        assert f'ALTER TABLE {table}' not in text
        assert f'DROP TABLE {table}' not in text
    assert 'DROP ' not in text.upper().replace('ON DELETE', '')


def test_0003_enforces_the_three_stable_identities():
    text = ' '.join(sql().split())
    assert 'ON intake_assets (source_chat_id, source_message_id) WHERE source_chat_id IS NOT NULL' in text
    assert 'UNIQUE (bot_id, chat_id, message_id)' in text
    assert 'ON intake_receipts (relay_chat_id, relay_message_id) WHERE relay_message_id IS NOT NULL' in text
    assert 'UNIQUE (dedupe_key)' in text
    assert 'file_name' not in text.split('CREATE UNIQUE INDEX')[1]  # 文件名不进任何唯一约束
