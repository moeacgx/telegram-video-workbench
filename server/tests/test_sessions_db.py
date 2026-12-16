"""Database-backed session storage. Skipped unless WVB_TEST_DATABASE_URL points at a disposable PostgreSQL.

    WVB_TEST_DATABASE_URL=postgresql://workbench:pw@127.0.0.1:55432/workbench_test pytest -q -m db
"""
from __future__ import annotations

import base64
import os

import pytest

from app import sessions
from app.db import connect
from app.migrate import migrate
from app.session_crypto import SessionCipher, SessionDataError, SessionKeyError

DSN = os.environ.get('WVB_TEST_DATABASE_URL')

pytestmark = pytest.mark.skipif(
    not DSN, reason='未设置 WVB_TEST_DATABASE_URL：本机没有可用的隔离 PostgreSQL，数据库用例未实跑')

USER_ID = 7200000001
BOT_ID = 7800000002


def fake_session(seed: str) -> str:
    return '1' + base64.urlsafe_b64encode((seed.encode() * 8)[:64]).decode().rstrip('=')


def key(byte: int) -> bytes:
    return bytes([byte]) * 32


@pytest.fixture(scope='module', autouse=True)
def schema():
    if DSN:
        migrate(DSN)


@pytest.fixture
def conn():
    with connect(DSN) as c:
        c.execute('DELETE FROM account_sessions')
        yield c
        c.execute('DELETE FROM account_sessions')


@pytest.fixture
def cipher():
    return SessionCipher({'v1': key(7)}, 'v1')


def test_migrate_is_idempotent():
    assert migrate(DSN) == []


def test_save_and_read_back_from_a_fresh_connection(conn, cipher):
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('user-a'))
    with connect(DSN) as other:  # another service instance reads it back
        assert sessions.load_session(other, cipher, 'user', USER_ID) == fake_session('user-a')


def test_missing_session_is_none_not_an_error(conn, cipher):
    assert sessions.load_session(conn, cipher, 'bot', BOT_ID) is None
    assert sessions.has_session(conn, 'bot', BOT_ID) is False


def test_user_and_bot_sessions_are_isolated(conn, cipher):
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('user'))
    sessions.save_session(conn, cipher, 'bot', BOT_ID, fake_session('bot'))
    assert sessions.load_session(conn, cipher, 'user', USER_ID) == fake_session('user')
    assert sessions.load_session(conn, cipher, 'bot', BOT_ID) == fake_session('bot')
    assert sessions.load_session(conn, cipher, 'user', BOT_ID) is None


def test_saving_again_replaces_the_previous_session(conn, cipher):
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('old'))
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('new'))
    assert sessions.load_session(conn, cipher, 'user', USER_ID) == fake_session('new')
    assert conn.execute('SELECT count(*) AS n FROM account_sessions').fetchone()['n'] == 1


def test_plaintext_is_nowhere_in_the_row(conn, cipher):
    session = fake_session('must-not-leak')
    sessions.save_session(conn, cipher, 'user', USER_ID, session)
    row = conn.execute('SELECT * FROM account_sessions').fetchone()
    needle = session.encode()
    for column, value in row.items():
        if isinstance(value, bytes):
            assert needle not in value, column
        elif isinstance(value, str):
            assert session not in value, column


def test_a_ciphertext_moved_to_another_account_fails(conn, cipher):
    """What someone with write access to the table would try: copy one row's payload onto another."""
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('a'))
    sessions.save_session(conn, cipher, 'user', USER_ID + 1, fake_session('b'))
    source = conn.execute(
        'SELECT key_version, nonce, ciphertext FROM account_sessions WHERE account_key = %s',
        (f'user:{USER_ID}',)).fetchone()
    with pytest.raises(Exception):  # the identity-binding CHECK refuses the move outright
        conn.execute(
            'UPDATE account_sessions SET key_version = %s, nonce = %s, ciphertext = %s WHERE account_key = %s',
            (source['key_version'], source['nonce'], source['ciphertext'], f'user:{USER_ID + 1}'))


def test_tampered_row_fails_to_open(conn, cipher):
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('a'))
    row = conn.execute('SELECT ciphertext FROM account_sessions WHERE account_key = %s', (f'user:{USER_ID}',)).fetchone()
    flipped = bytearray(row['ciphertext'])
    flipped[0] ^= 0x01
    conn.execute('UPDATE account_sessions SET ciphertext = %s WHERE account_key = %s',
                 (bytes(flipped), f'user:{USER_ID}'))
    with pytest.raises(SessionDataError):
        sessions.load_session(conn, cipher, 'user', USER_ID)


def test_reading_with_a_rotated_key_set_requires_the_old_version(conn):
    old = SessionCipher({'v1': key(7)}, 'v1')
    sessions.save_session(conn, old, 'user', USER_ID, fake_session('a'))
    rotated = SessionCipher({'v2': key(9)}, 'v2')
    with pytest.raises(SessionKeyError, match='v1'):
        sessions.load_session(conn, rotated, 'user', USER_ID)
    # has_session still answers without decrypting, so ops can see the row exists.
    assert sessions.has_session(conn, 'user', USER_ID) is True


def test_rotation_can_reencrypt_rows_one_at_a_time(conn):
    old = SessionCipher({'v1': key(7)}, 'v1')
    sessions.save_session(conn, old, 'user', USER_ID, fake_session('a'))
    sessions.save_session(conn, old, 'bot', BOT_ID, fake_session('b'))
    rotated = SessionCipher({'v1': key(7), 'v2': key(9)}, 'v2')
    plain = sessions.load_session(conn, rotated, 'user', USER_ID)
    sessions.save_session(conn, rotated, 'user', USER_ID, plain)
    assert sessions.session_versions(conn) == {'v1': 1, 'v2': 1}
    assert sessions.load_session(conn, rotated, 'bot', BOT_ID) == fake_session('b')


def test_delete_removes_only_that_account(conn, cipher):
    sessions.save_session(conn, cipher, 'user', USER_ID, fake_session('a'))
    sessions.save_session(conn, cipher, 'bot', BOT_ID, fake_session('b'))
    assert sessions.delete_session(conn, 'user', USER_ID) is True
    assert sessions.delete_session(conn, 'user', USER_ID) is False
    assert sessions.load_session(conn, cipher, 'bot', BOT_ID) == fake_session('b')
