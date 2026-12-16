"""Persistence for encrypted account sessions. The database never sees a plaintext StringSession."""
from __future__ import annotations

import uuid

import psycopg

from .session_crypto import Sealed, SessionCipher, account_key


def save_session(conn: psycopg.Connection, cipher: SessionCipher, kind: str, telegram_id: int, session: str) -> str:
    """Seal and store one session, replacing whatever was stored for the same account. Returns the key version."""
    sealed = cipher.seal(kind, telegram_id, session)
    conn.execute(
        'INSERT INTO account_sessions (id, kind, telegram_id, account_key, key_version, nonce, ciphertext) '
        'VALUES (%s, %s, %s, %s, %s, %s, %s) '
        'ON CONFLICT (kind, telegram_id) DO UPDATE SET '
        '  account_key = EXCLUDED.account_key, key_version = EXCLUDED.key_version, '
        '  nonce = EXCLUDED.nonce, ciphertext = EXCLUDED.ciphertext, updated_at = now()',
        (uuid.uuid4(), kind, telegram_id, sealed.account, sealed.key_version, sealed.nonce, sealed.ciphertext),
    )
    return sealed.key_version


def _sealed(row: dict) -> Sealed:
    return Sealed(account=row['account_key'], key_version=row['key_version'],
                  nonce=bytes(row['nonce']), ciphertext=bytes(row['ciphertext']))


def load_session(conn: psycopg.Connection, cipher: SessionCipher, kind: str, telegram_id: int) -> str | None:
    """Return the plaintext session for exactly this account, or None when nothing is stored."""
    account = account_key(kind, telegram_id)
    row = conn.execute(
        'SELECT account_key, key_version, nonce, ciphertext FROM account_sessions WHERE account_key = %s', (account,)
    ).fetchone()
    if row is None:
        return None
    return cipher.open(kind, telegram_id, _sealed(row))


def has_session(conn: psycopg.Connection, kind: str, telegram_id: int) -> bool:
    """Whether a session exists, without decrypting it (so a missing key does not hide the fact)."""
    row = conn.execute(
        'SELECT 1 AS present FROM account_sessions WHERE account_key = %s', (account_key(kind, telegram_id),)
    ).fetchone()
    return row is not None


def session_versions(conn: psycopg.Connection) -> dict[str, int]:
    """Stored row count per key version, for rotation progress. Contains no secrets."""
    rows = conn.execute('SELECT key_version, count(*) AS n FROM account_sessions GROUP BY key_version ORDER BY key_version')
    return {row['key_version']: row['n'] for row in rows}


def delete_session(conn: psycopg.Connection, kind: str, telegram_id: int) -> bool:
    cur = conn.execute('DELETE FROM account_sessions WHERE account_key = %s', (account_key(kind, telegram_id),))
    return cur.rowcount > 0
