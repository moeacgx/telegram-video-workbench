"""Authenticated encryption for StringSessions: round trip, identity isolation, and every way it must fail.

All sessions here are fictitious strings made for this test; no Telegram account is touched.
"""
from __future__ import annotations

import base64
import logging
import os

import pytest

from app.session_crypto import (
    KEY_BYTES,
    NONCE_BYTES,
    Sealed,
    SessionCipher,
    SessionDataError,
    SessionKeyError,
    account_key,
)

USER_ID = 7200000001
BOT_ID = 7800000002


def fake_session(seed: str) -> str:
    """A StringSession-shaped string (version digit + base64url payload) that no Telegram would accept."""
    payload = base64.urlsafe_b64encode((seed.encode() * 8)[:64]).decode().rstrip('=')
    return '1' + payload


def key(byte: int = 7) -> bytes:
    return bytes([byte]) * KEY_BYTES


@pytest.fixture
def cipher():
    return SessionCipher({'v1': key(7)}, 'v1')


# ---------- identity ----------

@pytest.mark.parametrize('kind,tid', [('user', USER_ID), ('bot', BOT_ID)])
def test_account_key_shape(kind, tid):
    assert account_key(kind, tid) == f'{kind}:{tid}'


@pytest.mark.parametrize('kind,tid', [('channel', 1), ('user', 0), ('user', -5), ('user', True), ('user', 1.5)])
def test_account_key_rejects_bad_identities(kind, tid):
    with pytest.raises(ValueError):
        account_key(kind, tid)


# ---------- round trip ----------

@pytest.mark.parametrize('kind,tid', [('user', USER_ID), ('bot', BOT_ID)])
def test_round_trip_returns_the_same_session(cipher, kind, tid):
    session = fake_session(f'{kind}-{tid}')
    sealed = cipher.seal(kind, tid, session)
    assert cipher.open(kind, tid, sealed) == session


def test_ciphertext_does_not_contain_the_session(cipher):
    session = fake_session('visible')
    sealed = cipher.seal('user', USER_ID, session)
    assert session.encode() not in sealed.ciphertext
    assert session not in repr(sealed)


def test_each_seal_uses_a_fresh_nonce(cipher):
    first = cipher.seal('user', USER_ID, fake_session('a'))
    second = cipher.seal('user', USER_ID, fake_session('a'))
    assert first.nonce != second.nonce
    assert first.ciphertext != second.ciphertext
    assert len(first.nonce) == NONCE_BYTES


def test_the_active_key_version_is_recorded(cipher):
    assert cipher.seal('user', USER_ID, fake_session('a')).key_version == 'v1'


# ---------- identity isolation ----------

def test_a_session_cannot_be_opened_as_another_account(cipher):
    sealed = cipher.seal('user', USER_ID, fake_session('user-a'))
    with pytest.raises(SessionDataError, match='身份不匹配'):
        cipher.open('user', USER_ID + 1, sealed)


def test_a_user_session_cannot_be_opened_as_a_bot(cipher):
    sealed = cipher.seal('user', USER_ID, fake_session('user-a'))
    with pytest.raises(SessionDataError, match='身份不匹配'):
        cipher.open('bot', USER_ID, sealed)


def test_records_with_the_same_identity_are_independent(cipher):
    a = cipher.seal('user', USER_ID, fake_session('a'))
    b = cipher.seal('user', USER_ID + 1, fake_session('b'))
    assert cipher.open('user', USER_ID, a) == fake_session('a')
    assert cipher.open('user', USER_ID + 1, b) == fake_session('b')


def test_swapping_ciphertext_between_two_accounts_fails(cipher):
    """The row-swap an attacker with write access would try: identity is bound into the tag."""
    a = cipher.seal('user', USER_ID, fake_session('a'))
    b = cipher.seal('user', USER_ID + 1, fake_session('b'))
    moved = Sealed(account=b.account, key_version=b.key_version, nonce=a.nonce, ciphertext=a.ciphertext)
    with pytest.raises(SessionDataError):
        cipher.open('user', USER_ID + 1, moved)


# ---------- failures that must be explicit ----------

def test_wrong_key_fails_instead_of_returning_garbage():
    sealed = SessionCipher({'v1': key(7)}, 'v1').seal('user', USER_ID, fake_session('a'))
    other = SessionCipher({'v1': key(8)}, 'v1')
    with pytest.raises(SessionDataError, match='解密失败'):
        other.open('user', USER_ID, sealed)


def test_altered_ciphertext_fails():
    sealed = SessionCipher({'v1': key(7)}, 'v1').seal('user', USER_ID, fake_session('a'))
    flipped = bytearray(sealed.ciphertext)
    flipped[0] ^= 0x01
    tampered = Sealed(account=sealed.account, key_version=sealed.key_version,
                      nonce=sealed.nonce, ciphertext=bytes(flipped))
    with pytest.raises(SessionDataError):
        SessionCipher({'v1': key(7)}, 'v1').open('user', USER_ID, tampered)


def test_altered_nonce_fails():
    sealed = SessionCipher({'v1': key(7)}, 'v1').seal('user', USER_ID, fake_session('a'))
    nonce = bytearray(sealed.nonce)
    nonce[0] ^= 0xFF
    tampered = Sealed(account=sealed.account, key_version=sealed.key_version,
                      nonce=bytes(nonce), ciphertext=sealed.ciphertext)
    with pytest.raises(SessionDataError):
        SessionCipher({'v1': key(7)}, 'v1').open('user', USER_ID, tampered)


def test_a_truncated_payload_fails():
    sealed = SessionCipher({'v1': key(7)}, 'v1').seal('user', USER_ID, fake_session('a'))
    short = Sealed(account=sealed.account, key_version=sealed.key_version,
                   nonce=sealed.nonce, ciphertext=sealed.ciphertext[:-1])
    with pytest.raises(SessionDataError):
        SessionCipher({'v1': key(7)}, 'v1').open('user', USER_ID, short)


def test_a_missing_key_version_is_reported_by_name_only():
    sealed = SessionCipher({'v1': key(7)}, 'v1').seal('user', USER_ID, fake_session('a'))
    rotated = SessionCipher({'v2': key(9)}, 'v2')
    with pytest.raises(SessionKeyError, match='v1'):
        rotated.open('user', USER_ID, sealed)


def test_rotation_reads_old_rows_and_writes_the_new_version():
    v1 = SessionCipher({'v1': key(7)}, 'v1')
    sealed = v1.seal('user', USER_ID, fake_session('old'))
    rotated = SessionCipher({'v1': key(7), 'v2': key(9)}, 'v2')
    assert rotated.open('user', USER_ID, sealed) == fake_session('old')
    assert rotated.seal('user', USER_ID, fake_session('new')).key_version == 'v2'


# ---------- key injection ----------

def test_keys_are_read_from_the_environment():
    env = {'WVB_SESSION_KEYS': 'v1:' + base64.urlsafe_b64encode(key(3)).decode()}
    cipher = SessionCipher.from_env(env)
    assert cipher.versions == ('v1',)
    assert cipher.active_version == 'v1'


def test_active_version_may_be_named_explicitly():
    env = {
        'WVB_SESSION_KEYS': 'v1:' + base64.urlsafe_b64encode(key(3)).decode()
                            + ',v2:' + base64.urlsafe_b64encode(key(4)).decode(),
        'WVB_SESSION_KEY_ACTIVE': 'v1',
    }
    assert SessionCipher.from_env(env).active_version == 'v1'


def test_missing_keys_are_refused_with_an_actionable_message():
    with pytest.raises(SessionKeyError, match='WVB_SESSION_KEYS'):
        SessionCipher.from_env({})


@pytest.mark.parametrize('raw,match', [
    ('v1', '冒号'),
    ('v1:' + base64.urlsafe_b64encode(bytes(16)).decode(), '32 字节'),
    ('v1:not-base64!!', 'base64'),
    ('v1:' + base64.urlsafe_b64encode(key(1)).decode() + ',v1:' + base64.urlsafe_b64encode(key(2)).decode(), '重复'),
    (',,,', '没有解析出'),
])
def test_bad_key_material_is_refused(raw, match):
    with pytest.raises(SessionKeyError, match=match):
        SessionCipher.from_env({'WVB_SESSION_KEYS': raw})


def test_an_active_version_outside_the_key_set_is_refused():
    env = {'WVB_SESSION_KEYS': 'v1:' + base64.urlsafe_b64encode(key(1)).decode(), 'WVB_SESSION_KEY_ACTIVE': 'v9'}
    with pytest.raises(SessionKeyError, match='v9'):
        SessionCipher.from_env(env)


def test_key_bytes_never_appear_in_an_error_message():
    secret = key(42)
    with pytest.raises(SessionKeyError) as caught:
        SessionCipher({'v1': secret}, 'v9')
    assert secret.hex() not in str(caught.value)
    assert base64.urlsafe_b64encode(secret).decode() not in str(caught.value)


# ---------- session text hygiene ----------

@pytest.mark.parametrize('text', ['', '   ', 'not ascii 会话', 'line\nbreak', 'has space'])
def test_implausible_session_text_is_refused(text, cipher):
    with pytest.raises(ValueError):
        cipher.seal('user', USER_ID, text)


def test_an_over_long_session_is_refused(cipher):
    with pytest.raises(ValueError, match='过长'):
        cipher.seal('user', USER_ID, '1' + 'A' * 5000)


def test_sealing_and_opening_never_log_the_session(cipher, caplog):
    session = fake_session('quiet')
    with caplog.at_level(logging.DEBUG):
        sealed = cipher.seal('user', USER_ID, session)
        assert cipher.open('user', USER_ID, sealed) == session
    assert session not in caplog.text
    assert session not in repr(sealed)


def test_a_failure_message_does_not_echo_the_session(cipher):
    session = fake_session('secret')
    sealed = cipher.seal('user', USER_ID, session)
    with pytest.raises(SessionDataError) as caught:
        cipher.open('user', USER_ID + 1, sealed)
    assert session not in str(caught.value)
