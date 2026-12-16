"""Versioned SQL migrations, run as an independent one-shot step before the API starts.

Usage: WVB_DATABASE_URL=... python -m app.migrate
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / 'migrations'
LOCK_ID = 7202612012  # pg_advisory_lock key shared by every migrator of this app
NAME = re.compile(r'^(\d{4})_[a-z0-9_]+\.sql$')


class MigrationError(RuntimeError):
    pass


def discover(directory: Path = MIGRATIONS_DIR) -> list[tuple[str, str, str]]:
    """Return (version, sha256, sql) for every migration file, in order."""
    found: list[tuple[str, str, str]] = []
    for path in sorted(directory.iterdir()):
        if path.suffix != '.sql':
            continue
        if not NAME.match(path.name):
            raise MigrationError(f'迁移文件名不合规：{path.name}（应为 NNNN_name.sql）')
        raw = path.read_bytes()
        found.append((path.stem, hashlib.sha256(raw).hexdigest(), raw.decode('utf-8')))
    numbers = [v[:4] for v, _, _ in found]
    if len(set(numbers)) != len(numbers):
        raise MigrationError('迁移序号重复')
    if not found:
        raise MigrationError(f'{directory} 下没有迁移文件')
    return found


def latest_version(directory: Path = MIGRATIONS_DIR) -> str:
    return discover(directory)[-1][0]


def validate_schema(conn: psycopg.Connection, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Check every migrated table and column exists after migrations have run."""
    expected: dict[str, set[str]] = {}
    expected['schema_migrations'] = {'version', 'checksum', 'applied_at'}
    for _, _, sql in discover(directory):
        for match in re.finditer(r'CREATE TABLE\s+(\w+)\s*\((.*?)\);', sql, re.IGNORECASE | re.DOTALL):
            table, body = match.groups()
            columns = expected.setdefault(table.lower(), set())
            for line in body.splitlines():
                column = re.match(r'\s*(\w+)\s+(?:uuid|text|integer|bigint|boolean|date|jsonb|timestamptz|char)\b', line, re.I)
                if column:
                    columns.add(column.group(1).lower())
        for table, column in re.findall(r'ALTER TABLE\s+(\w+)\s+ADD COLUMN\s+(\w+)', sql, re.I):
            expected.setdefault(table.lower(), set()).add(column.lower())
        for table in re.findall(r'^DROP TABLE\s+(\w+)\s*;', sql, re.I | re.M):
            expected.pop(table.lower(), None)
    missing: list[str] = []
    for table, columns in expected.items():
        with conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(
            'SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s',
            (table,),
            ).fetchall()
        actual = {row['column_name'] for row in rows}
        if not actual:
            missing.append(f'{table} (table missing)')
        else:
            missing.extend(f'{table}.{column}' for column in sorted(columns - actual))
    if 'retired' in expected.get('intake_assets', set()):
        for name in ('intake_assets_source_message', 'intake_source_generation',
                     'telegram_intake_jobs_confirmation_hash_key', 'intake_receipts_key'):
            if not conn.execute('SELECT 1 FROM pg_index WHERE indexrelid=to_regclass(%s) AND indisunique AND indisvalid',
                                (name,)).fetchone():
                missing.append(name + ' (unique index missing)')
    if missing:
        raise MigrationError('schema 不完整，缺少：' + ', '.join(missing))
    return sorted(expected)


def migrate(dsn: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    applied: list[str] = []
    migrations = discover(directory)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        conn.execute('SELECT pg_advisory_lock(%s)', (LOCK_ID,))
        try:
            conn.execute(
                'CREATE TABLE IF NOT EXISTS schema_migrations ('
                ' version text PRIMARY KEY,'
                ' checksum char(64) NOT NULL,'
                ' applied_at timestamptz NOT NULL DEFAULT now())'
            )
            done = {row[0]: row[1] for row in conn.execute('SELECT version, checksum FROM schema_migrations')}
            for version, checksum, sql in migrations:
                if version in done:
                    if done[version] != checksum:
                        raise MigrationError(f'已执行的迁移 {version} 被改动（校验值不一致）；请新增迁移，不要修改旧文件。')
                    continue
                with conn.transaction():
                    conn.execute(sql)
                    conn.execute('INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)', (version, checksum))
                applied.append(version)
            validate_schema(conn, directory)
        finally:
            conn.execute('SELECT pg_advisory_unlock(%s)', (LOCK_ID,))
    return applied


def main() -> int:
    dsn = os.environ.get('WVB_DATABASE_URL')
    if not dsn:
        print('WVB_DATABASE_URL 未设置', file=sys.stderr)
        return 2
    try:
        applied = migrate(dsn)
    except (MigrationError, psycopg.Error) as exc:
        print(f'迁移失败：{exc}', file=sys.stderr)
        return 1
    print('已执行迁移：' + ', '.join(applied) if applied else '数据库已是最新版本')
    return 0


if __name__ == '__main__':
    sys.exit(main())
