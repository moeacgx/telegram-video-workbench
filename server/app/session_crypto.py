"""Authenticated encryption for Telegram StringSessions.

AES-256-GCM from `cryptography` (the maintained library). The key material is injected per
deployment and never stored here; each sealed value records the key version that produced it so
keys can be rotated one account at a time. The account identity is the associated data, so a
ciphertext copied onto another account fails to open instead of decrypting into the wrong login.

Nothing in this module logs or returns the session text except `open`, which hands it to the
caller that needs it for a Telegram client. Error messages never contain key bytes or session text.
"""
from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Mapping
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32  # AES-256
NONCE_BYTES = 12  # GCM standard nonce length
TAG_BYTES = 16
MAX_SESSION_BYTES = 4096
AAD_PREFIX = b'winter-workbench/session/v1:'
KEYS_VAR = 'WVB_SESSION_KEYS'
ACTIVE_VAR = 'WVB_SESSION_KEY_ACTIVE'
KINDS = ('user', 'bot')


class SessionKeyError(RuntimeError):
    """The injected key material is missing or unusable, so no session can be sealed or opened."""


class SessionDataError(RuntimeError):
    """A stored session cannot be opened: wrong key, wrong identity, or altered data."""


def account_key(kind: str, telegram_id: int) -> str:
    """The identity a session is bound to. Used as row key and as AES-GCM associated data."""
    if kind not in KINDS:
        raise ValueError('会话类型须为 user 或 bot')
    if not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0:
        raise ValueError('账号 ID 须为正整数')
    return f'{kind}:{telegram_id}'


def _check_session_text(text: str) -> bytes:
    if not isinstance(text, str) or not text.strip():
        raise ValueError('会话内容为空')
    if len(text) > MAX_SESSION_BYTES:
        raise ValueError('会话内容过长，超过单条会话的合理上限')
    if not text.isascii() or any(ch in text for ch in '\r\n\t '):
        raise ValueError('会话内容含非 ASCII 字符、空白或换行，不是 Telegram StringSession')
    return text.encode('ascii')


@dataclass(frozen=True)
class Sealed:
    """What goes into the database. Contains no recoverable plaintext."""

    account: str
    key_version: str
    nonce: bytes
    ciphertext: bytes

    def __repr__(self) -> str:  # keeps the payload out of incidental logging
        return f'Sealed(account={self.account!r}, key_version={self.key_version!r}, bytes={len(self.ciphertext)})'


def _decode_key(version: str, material: str) -> tuple[str, bytes]:
    version = version.strip()
    if not version or len(version) > 32 or not all(ch.isalnum() or ch in '_.-' for ch in version):
        raise SessionKeyError('密钥版本名不合规（应为 1-32 位字母、数字、下划线、点或横线）')
    raw = material.strip()
    if raw.startswith('base64:'):
        raw = raw[len('base64:'):]
    padded = raw + '=' * (-len(raw) % 4)
    try:
        key = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        try:
            key = base64.b64decode(padded)
        except (binascii.Error, ValueError):
            raise SessionKeyError(f'密钥版本 {version} 不是合法的 base64') from None
    if len(key) != KEY_BYTES:
        raise SessionKeyError(f'密钥版本 {version} 解码后为 {len(key)} 字节，AES-256-GCM 需要 {KEY_BYTES} 字节')
    return version, key


class SessionCipher:
    """Seal and open StringSessions with a versioned key set."""

    def __init__(self, keys: Mapping[str, bytes], active: str | None = None):
        if not keys:
            raise SessionKeyError('没有可用的会话密钥')
        for version, key in keys.items():
            if not isinstance(key, bytes) or len(key) != KEY_BYTES:
                raise SessionKeyError(f'密钥版本 {version} 必须是 {KEY_BYTES} 字节')
        self._keys = dict(keys)
        self._active = active or next(reversed(self._keys))
        if self._active not in self._keys:
            raise SessionKeyError(f'活动密钥版本 {self._active} 不在已注入的密钥中')

    @property
    def active_version(self) -> str:
        return self._active

    @property
    def versions(self) -> tuple[str, ...]:
        return tuple(self._keys)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> 'SessionCipher':
        """Read `WVB_SESSION_KEYS` (`v1:<base64>,v2:<base64>`) and `WVB_SESSION_KEY_ACTIVE`."""
        env = os.environ if env is None else env
        raw = (env.get(KEYS_VAR) or '').strip()
        if not raw:
            raise SessionKeyError(
                f'{KEYS_VAR} 未设置：没有会话密钥，无法保存或读取 Telegram 会话。'
                '请注入形如 v1:<base64 的 32 字节密钥> 的密钥串（可用新生成的随机密钥替代）。'
            )
        keys: dict[str, bytes] = {}
        for entry in raw.replace(';', ',').split(','):
            entry = entry.strip()
            if not entry:
                continue
            if ':' not in entry:
                raise SessionKeyError(f'{KEYS_VAR} 的每一项须为 版本:base64（缺少冒号）')
            version, material = entry.split(':', 1)
            name, key = _decode_key(version, material)
            if name in keys:
                raise SessionKeyError(f'密钥版本 {name} 重复')
            keys[name] = key
        if not keys:
            raise SessionKeyError(f'{KEYS_VAR} 没有解析出任何密钥')
        active = (env.get(ACTIVE_VAR) or '').strip() or None
        return cls(keys, active)

    def _key(self, version: str) -> bytes:
        key = self._keys.get(version)
        if key is None:
            raise SessionKeyError(
                f'缺少密钥版本 {version}：无法解密该会话，请把对应版本的密钥注入 {KEYS_VAR}；本次未读取任何内容')
        return key

    @staticmethod
    def _aad(account: str) -> bytes:
        return AAD_PREFIX + account.encode('ascii')

    def seal(self, kind: str, telegram_id: int, session: str) -> Sealed:
        account = account_key(kind, telegram_id)
        plaintext = _check_session_text(session)
        version = self._active
        nonce = os.urandom(NONCE_BYTES)
        ciphertext = AESGCM(self._key(version)).encrypt(nonce, plaintext, self._aad(account))
        return Sealed(account=account, key_version=version, nonce=nonce, ciphertext=ciphertext)

    def open(self, kind: str, telegram_id: int, sealed: Sealed) -> str:
        account = account_key(kind, telegram_id)
        if sealed.account != account:
            raise SessionDataError(f'会话与账号身份不匹配：记录属于 {sealed.account}，请求的是 {account}；本次未读取任何内容')
        key = self._key(sealed.key_version)
        try:
            plaintext = AESGCM(key).decrypt(sealed.nonce, sealed.ciphertext, self._aad(account))
        except InvalidTag:
            raise SessionDataError('会话解密失败：密钥与记录不匹配或数据已被改动；本次未读取任何内容') from None
        return plaintext.decode('ascii')
