"""Versioned migration discovery and drift detection (no database needed)."""
from __future__ import annotations

import pytest
import os
import uuid
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.migrate import MIGRATIONS_DIR, MigrationError, discover, latest_version, migrate, validate_schema


@pytest.mark.db
def test_empty_schema_migrates_and_missing_column_is_detected():
    dsn = os.getenv('WVB_TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('WVB_TEST_DATABASE_URL not set')
    schema = f'wvb_migrate_{uuid.uuid4().hex}'
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        try:
            isolated = make_conninfo(dsn, options=f'-c search_path={schema}')
            assert migrate(isolated) == [version for version, _, _ in discover()]
            assert migrate(isolated) == []
            with psycopg.connect(isolated, autocommit=True) as conn:
                assert 'frames' in validate_schema(conn)
                conn.execute('ALTER TABLE frames DROP COLUMN ms')
                with pytest.raises(MigrationError, match=r'frames\.ms'):
                    validate_schema(conn)
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def write(directory, name, sql):
    (directory / name).write_text(sql, encoding='utf-8')


def test_shipped_migrations_are_ordered_and_named_correctly():
    found = discover(MIGRATIONS_DIR)
    assert found, '至少要有一个迁移'
    assert [v for v, _, _ in found] == sorted(v for v, _, _ in found)
    assert all(sql.strip() for _, _, sql in found)
    assert latest_version(MIGRATIONS_DIR) == found[-1][0]


def test_0001_is_untouched_so_delivered_drafts_and_cover_rows_keep_their_shape():
    checksums = {version: checksum for version, checksum, _ in discover(MIGRATIONS_DIR)}
    assert checksums['0001_init'] == '48ebc0dc65b4de9a43bd98e86994c2dfb9458e5e2f51b1c6cbc5aba02bb1aa6f'


def test_session_storage_arrives_as_an_appended_migration():
    versions = [version for version, _, _ in discover(MIGRATIONS_DIR)]
    assert '0002_account_sessions' in versions
    sql = dict((v, s) for v, _, s in discover(MIGRATIONS_DIR))['0002_account_sessions']
    for table in ('drafts', 'episodes', 'frames', 'attachments'):
        assert f'ALTER TABLE {table}' not in sql
        assert f'DROP TABLE {table}' not in sql


def test_original_evidence_view_exposes_only_successful_source_and_minimal_permissions():
    migrations = {version: sql for version, _, sql in discover()}
    statement = migrations['0021_original_recovery_evidence']
    assert "s.kind = 'source' AND s.subject = p.episode_id::text AND s.status = 'succeeded'" in statement
    assert 'REVOKE ALL ON original_recovery_evidence FROM PUBLIC;' in statement
    assert 'REVOKE ALL ON original_recovery_evidence FROM wvb_bot;' in statement
    assert [line.strip() for line in statement.splitlines() if line.strip().startswith('GRANT ')] == [
        'GRANT SELECT ON original_recovery_evidence TO wvb_api;',
        'GRANT SELECT ON original_recovery_evidence TO wvb_agent;',
        'GRANT SELECT ON original_recovery_evidence TO wvb_publish;',
        'GRANT SELECT (asset_id, verified) ON telegram_original_jobs TO wvb_publish;',
    ]


def test_checksum_changes_when_a_file_changes(tmp_path):
    write(tmp_path, '0001_init.sql', 'CREATE TABLE a (id int);')
    first = discover(tmp_path)[0][1]
    write(tmp_path, '0001_init.sql', 'CREATE TABLE a (id bigint);')
    assert discover(tmp_path)[0][1] != first


def test_bad_file_names_are_refused(tmp_path):
    write(tmp_path, 'init.sql', 'SELECT 1;')
    with pytest.raises(MigrationError, match='文件名不合规'):
        discover(tmp_path)


def test_duplicate_numbers_are_refused(tmp_path):
    write(tmp_path, '0001_a.sql', 'SELECT 1;')
    write(tmp_path, '0001_b.sql', 'SELECT 2;')
    with pytest.raises(MigrationError, match='序号重复'):
        discover(tmp_path)


def test_an_empty_directory_is_an_error(tmp_path):
    with pytest.raises(MigrationError, match='没有迁移文件'):
        discover(tmp_path)
