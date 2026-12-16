"""字段存储契约：同一修订原子保存、补丁在锁内用最新状态计算、人工清空的编码；以及 0005 迁移的静态核对。

进程内存储总是跑；设置 WVB_TEST_DATABASE_URL（一次性 PostgreSQL）时再对 PgFieldStore 跑一遍。
"""
from __future__ import annotations

import os
import uuid

import pytest

from app.asset_fields import (
    FieldSet, MemoryFieldStore, PgFieldStore, RevisionConflict, check_key, evidence_from_json, evidence_to_json,
    value_from_json,
)
from app.field_rules import Evidence, FieldState
from app.intake import MemoryIntakeStore, NewAsset, PgIntakeStore, SourceRef, forward_key
from app.migrate import MIGRATIONS_DIR, discover, latest_version
from tests.test_intake_support import video

DSN = os.environ.get('WVB_TEST_DATABASE_URL')


@pytest.fixture(params=['memory', pytest.param('pg', marks=pytest.mark.skipif(
    not DSN, reason='未设置 WVB_TEST_DATABASE_URL：PostgreSQL 字段存储用例未实跑'))])
def stores(request):
    if request.param == 'memory':
        yield MemoryIntakeStore(), MemoryFieldStore()
        return
    from app.db import connect
    from app.migrate import migrate
    migrate(DSN)
    with connect(DSN) as conn:
        for table in ('asset_fields', 'asset_field_sets', 'intake_receipts', 'intake_bot_messages', 'intake_assets'):
            conn.execute(f'DELETE FROM {table}')
        yield PgIntakeStore(conn), PgFieldStore(conn)


def asset_id(intake) -> uuid.UUID:
    ref = SourceRef(7001, 10)
    return intake.register(NewAsset(origin='source', media=video(), ref=ref), 'forward', forward_key(ref)).asset.id


def test_an_untouched_asset_starts_at_revision_zero(stores):
    intake, fields = stores
    assert fields.load(asset_id(intake)) == FieldSet(0, {})


def test_commit_checks_the_revision_before_computing(stores):
    intake, fields = stores
    aid = asset_id(intake)
    saved, patch = fields.commit(aid, 0, lambda current: {'category': FieldState(('snow',))})
    assert saved.revision == 1 and patch == {'category': FieldState(('snow',))}
    called = []
    with pytest.raises(RevisionConflict) as caught:
        fields.commit(aid, 0, lambda current: called.append(1) or {})
    assert caught.value.current == 1 and called == []


def test_the_patch_is_computed_from_the_stored_locks(stores):
    intake, fields = stores
    aid = asset_id(intake)
    fields.commit(aid, 0, lambda current: {'category': FieldState(None, locked=True)})  # 人工清空

    def rules(current: FieldSet):
        return {k: FieldState(('snow',)) for k in ('category', 'tag') if not current.fields.get(k, FieldState(None)).locked}

    saved, patch = fields.commit(aid, 1, rules)
    assert set(patch) == {'tag'}
    assert saved.fields['category'] == FieldState(None, locked=True)
    assert fields.load(aid).fields == saved.fields


def test_an_empty_patch_keeps_the_revision(stores):
    intake, fields = stores
    aid = asset_id(intake)
    saved, patch = fields.commit(aid, 0, lambda current: {})
    assert saved.revision == 0 and patch == {}


def test_evidence_and_values_round_trip():
    evidence = (Evidence('day', 'source_text', 'g-winter', None, '2026年12月06日更新', (9, 22)),)
    assert evidence_from_json(evidence_to_json(evidence)) == evidence
    assert value_from_json(['a', 'b']) == ('a', 'b') and value_from_json(None) is None
    with pytest.raises(ValueError):
        value_from_json([1])
    with pytest.raises(ValueError):
        check_key('Category')


def test_fields_arrive_as_0005_and_leave_0004_for_the_publish_queue():
    versions = [v for v, _, _ in discover(MIGRATIONS_DIR)]
    assert '0005_asset_fields' in versions and latest_version(MIGRATIONS_DIR) >= '0005_asset_fields'
    assert [v for v in versions if v.startswith('0004')] == ['0004_publish_queue']
    sql = dict((v, s) for v, _, s in discover(MIGRATIONS_DIR))['0005_asset_fields']
    for table in ('drafts', 'episodes', 'frames', 'attachments', 'account_sessions', 'intake_assets',
                  'intake_receipts', 'intake_bot_messages'):
        assert f'ALTER TABLE {table}' not in sql and f'DROP TABLE {table}' not in sql
    assert 'REFERENCES intake_assets (id)' in sql
