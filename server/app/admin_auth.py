"""单管理员口令闸门：一次性设置、登录、签名会话 Cookie 与在线改密。

设计要点：
- 数据库里只存口令的 bcrypt 哈希（先做 SHA-256 预哈希，避开 bcrypt 的 72 字节上限），
  任何地方都不落明文口令，也不写日志。
- 会话是服务端记录 + 带 HMAC 签名的 HttpOnly Cookie；登出和改密都能真正吊销。
- 首次运行没有哈希时只开放 bootstrap/setup/login，设置完成即永久关闭 setup。
- 口令验证按客户端限速（默认 5 次 / 60 秒），超限返回 429 与 Retry-After。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import math
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Protocol

import bcrypt
import psycopg
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .db import connect

logger = logging.getLogger(__name__)

COOKIE = 'wvb_admin'
AUTH_HEADER = 'X-WVB-Auth'
SESSION_TTL = 12 * 60 * 60
MIN_PASSWORD = 8
MAX_PASSWORD = 200
MIN_SECRET = 32


# ---- 口令哈希 ------------------------------------------------------------------------

def _prehash(password: str) -> bytes:
    return base64.b64encode(hashlib.sha256(password.encode('utf-8')).digest())


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_prehash(password), bcrypt.gensalt(rounds=12)).decode('ascii')


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        return bcrypt.checkpw(_prehash(password), stored.encode('ascii'))
    except (ValueError, TypeError):
        return False


def check_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise HTTPException(422, f'口令至少 {MIN_PASSWORD} 个字符，请换一个更长的。')
    if len(password) > MAX_PASSWORD:
        raise HTTPException(422, f'口令最多 {MAX_PASSWORD} 个字符。')
    if not password.strip():
        raise HTTPException(422, '口令不能全是空白。')


# ---- 凭据存储 ------------------------------------------------------------------------

class CredentialStore(Protocol):
    def password_hash(self) -> str | None: ...
    def username(self) -> str | None: ...
    def initialize(self, username: str, digest: str) -> bool: ...
    def rotate(self, expected: str, replacement: str) -> bool: ...
    def create_session(self, sid: str, expires_at: datetime, expected: str) -> bool: ...
    def session_valid(self, sid: str, now: datetime) -> bool: ...
    def revoke(self, sid: str) -> None: ...


class MemoryCredentialStore:
    """进程内存储：离线测试与本地样机用，绝不用作正式运行。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._username: str | None = None
        self._hash: str | None = None
        self._sessions: dict[str, datetime] = {}

    def password_hash(self) -> str | None:
        with self._lock:
            return self._hash

    def username(self) -> str | None:
        with self._lock:
            return self._username

    def initialize(self, username: str, digest: str) -> bool:
        with self._lock:
            if self._hash is not None:
                return False
            self._username = username
            self._hash = digest
            return True

    def rotate(self, expected: str, replacement: str) -> bool:
        with self._lock:
            if self._hash != expected:
                return False
            self._hash = replacement
            self._sessions.clear()
            return True

    def create_session(self, sid: str, expires_at: datetime, expected: str) -> bool:
        with self._lock:
            if self._hash != expected:
                return False
            self._sessions[sid] = expires_at
            return True

    def session_valid(self, sid: str, now: datetime) -> bool:
        with self._lock:
            expires = self._sessions.get(sid)
            return expires is not None and expires > now

    def revoke(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(sid, None)

class PgCredentialStore:
    """PostgreSQL 单管理员存储。每次操作独立连接，写入是原子的。"""

    def __init__(self, dsn: str):
        self._dsn = dsn

    def password_hash(self) -> str | None:
        with connect(self._dsn) as conn:
            row = conn.execute('SELECT pw_hash FROM admin_credentials WHERE id = 1').fetchone()
        return row['pw_hash'] if row else None

    def username(self) -> str | None:
        with connect(self._dsn) as conn:
            row = conn.execute('SELECT username FROM admin_credentials WHERE id = 1').fetchone()
        return row['username'] if row else None

    def initialize(self, username: str, digest: str) -> bool:
        with connect(self._dsn) as conn:
            row = conn.execute('INSERT INTO admin_credentials (id, username, pw_hash) VALUES (1, %s, %s) '
                               'ON CONFLICT (id) DO NOTHING RETURNING id', (username, digest)).fetchone()
        return row is not None

    def rotate(self, expected: str, replacement: str) -> bool:
        with connect(self._dsn) as conn, conn.transaction():
            row = conn.execute('UPDATE admin_credentials SET pw_hash = %s, updated_at = now()'
                               ' WHERE id = 1 AND pw_hash = %s RETURNING id', (replacement, expected)).fetchone()
            if not row:
                return False
            conn.execute('DELETE FROM admin_sessions')
            return True

    def create_session(self, sid: str, expires_at: datetime, expected: str) -> bool:
        with connect(self._dsn) as conn, conn.transaction():
            # Hold the credential row until insert commits so rotation cannot miss a concurrent login.
            if not conn.execute('SELECT id FROM admin_credentials WHERE id = 1 AND pw_hash = %s FOR SHARE',
                                (expected,)).fetchone():
                return False
            conn.execute('DELETE FROM admin_sessions WHERE expires_at <= now()')
            conn.execute('INSERT INTO admin_sessions (sid, expires_at) VALUES (%s, %s)', (sid, expires_at))
            return True

    def session_valid(self, sid: str, now: datetime) -> bool:
        with connect(self._dsn) as conn:
            row = conn.execute('SELECT 1 FROM admin_sessions WHERE sid = %s AND expires_at > %s',
                               (sid, now)).fetchone()
        return row is not None

    def revoke(self, sid: str) -> None:
        with connect(self._dsn) as conn:
            conn.execute('DELETE FROM admin_sessions WHERE sid = %s', (sid,))

# ---- 登录限速 ------------------------------------------------------------------------

class AttemptLimiter:
    """按客户端计数，窗口内失败次数用尽后短暂拒绝；上限有界，避免被刷爆内存。"""

    def __init__(self, limit: int = 5, window: float = 60.0, clock: Callable[[], float] = time.time,
                 max_clients: int = 4096):
        self.limit, self.window, self.clock, self.max_clients = limit, window, clock, max_clients
        self._lock = threading.Lock()
        self._attempts: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        attempts = [stamp for stamp in self._attempts.get(key, []) if now - stamp < self.window]
        if attempts:
            self._attempts[key] = attempts
        else:
            self._attempts.pop(key, None)
        return attempts

    def reserve(self, key: str) -> None:
        now = self.clock()
        with self._lock:
            attempts = self._recent(key, now)
            if len(attempts) >= self.limit:
                retry = max(1, math.ceil(attempts[0] + self.window - now))
                raise HTTPException(429, '尝试次数过多，请稍后再试。', headers={'Retry-After': str(retry)})
            if len(self._attempts) >= self.max_clients and key not in self._attempts:
                self._attempts.pop(next(iter(self._attempts)))
            self._attempts.setdefault(key, []).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)


# ---- 闸门 ----------------------------------------------------------------------------

class AdminAuth:
    def __init__(self, *, store: CredentialStore, secret: str | None, secure_cookie: bool = True,
                 clock: Callable[[], float] = time.time, limiter: AttemptLimiter | None = None):
        secret = (secret or '').strip()
        if secret and len(secret) < MIN_SECRET:
            raise RuntimeError(f'WVB_AUTH_SECRET 至少 {MIN_SECRET} 个字符（会话签名密钥）。')
        self._ephemeral = not secret
        # 没有配置签名密钥时用一次性的随机值：会话重启即失效，但绝不退回固定密钥。
        self._secret = (secret or secrets.token_urlsafe(32)).encode('utf-8')
        self._store = store
        self._secure = secure_cookie
        self._trust_web = os.getenv('WVB_AUTH_TRUST_WEB') == '1'
        self.clock = clock
        self.limiter = limiter or AttemptLimiter(clock=clock)
        if self._ephemeral:
            logger.warning('WVB_AUTH_SECRET 未设置：本次启动使用临时会话密钥，重启后需要重新登录。')

    # -- 状态 --
    def _hash(self) -> str | None:
        try:
            return self._store.password_hash()
        except psycopg.Error:
            raise HTTPException(503, '暂时无法读取管理员状态，请稍后重试。') from None

    @property
    def configured(self) -> bool:
        return self._hash() is not None

    def sign_field_preview(self, digest: bytes) -> str:
        return hmac.new(self._secret, b'wvb-field-preview-v1\x00' + digest, hashlib.sha256).hexdigest()

    # -- Cookie --
    def _sign(self, sid: str, issued: int) -> str:
        return hmac.new(self._secret, f'v1.{sid}.{issued}'.encode(), hashlib.sha256).hexdigest()

    def _read(self, request: Request) -> tuple[str, int] | None:
        value = request.cookies.get(COOKIE)
        if not value:
            return None
        parts = value.split('.')
        if len(parts) != 4 or parts[0] != 'v1':
            return None
        _, sid, raw_issued, signature = parts
        try:
            issued = int(raw_issued)
        except ValueError:
            return None
        if not signature.isascii() or not hmac.compare_digest(signature, self._sign(sid, issued)):
            return None
        if issued + SESSION_TTL <= int(self.clock()):
            return None
        return sid, issued

    def authenticated(self, request: Request) -> bool:
        session = self._read(request)
        if session is None:
            return False
        try:
            return self._store.session_valid(session[0], datetime.fromtimestamp(self.clock(), timezone.utc))
        except psycopg.Error:
            return False

    def session_owner(self, request: Request) -> bytes:
        self.require(request)
        session = self._read(request)
        if session is None or not self._store.session_valid(session[0], datetime.fromtimestamp(self.clock(), timezone.utc)):
            raise HTTPException(401, '请先登录。', headers={AUTH_HEADER: 'required'})
        return b'A' + session[0].encode('ascii')

    def session_active(self, owner: bytes) -> bool:
        if not owner.startswith(b'A'):
            return False
        try:
            sid = owner[1:].decode('ascii')
            return self._store.session_valid(sid, datetime.fromtimestamp(self.clock(), timezone.utc))
        except (UnicodeDecodeError, psycopg.Error):
            return False

    def require(self, request: Request) -> None:
        if getattr(request.state, 'admin_verified', False) or self.authenticated(request):
            request.state.admin_verified = True
            return
        if not self.configured:
            raise HTTPException(401, '还没有设置管理员口令，请先完成首次设置。', headers={AUTH_HEADER: 'setup_required'})
        raise HTTPException(401, '请先登录。', headers={AUTH_HEADER: 'required'})

    def issue(self, response: Response, expected: str) -> None:
        sid = secrets.token_urlsafe(32)
        now = int(self.clock())
        if not self._store.create_session(sid, datetime.fromtimestamp(now + SESSION_TTL, timezone.utc), expected):
            raise HTTPException(401, '请重新登录。', headers={AUTH_HEADER: 'required'})
        response.set_cookie(COOKIE, f'v1.{sid}.{now}.{self._sign(sid, now)}', httponly=True,
                            samesite='strict', path='/', max_age=SESSION_TTL, secure=self._secure)

    # -- 设置 / 登录 / 登出 / 改密 --
    def require_setup(self, _request: Request) -> None:
        if self.configured:
            raise HTTPException(409, '管理员已创建，请直接登录。')

    def setup(self, username: str, password: str) -> None:
        username = username.strip()
        if not username or not username.isprintable():
            raise HTTPException(422, '请填写有效的用户名。')
        check_policy(password)
        if not self._store.initialize(username, hash_password(password)):
            raise HTTPException(409, '管理员已创建，请直接登录。')

    def login(self, username: str, password: str) -> str:
        stored = self._hash()
        matches = hmac.compare_digest(username.strip().encode(), (self._store.username() or '').encode())
        if not stored or not verify_password(password, stored) or not matches:
            raise HTTPException(401, '用户名或密码不正确。')
        return stored

    def change(self, current: str, new: str) -> str:
        stored = self._hash()
        if not stored or not verify_password(current, stored):
            raise HTTPException(401, '当前密码不正确。')
        check_policy(new)
        replacement = hash_password(new)
        if not self._store.rotate(stored, replacement):
            raise HTTPException(401, '请重新登录。', headers={AUTH_HEADER: 'required'})
        return replacement

    def logout(self, request: Request) -> None:
        session = self._read(request)
        if session is not None:
            self._store.revoke(session[0])

    def client_key(self, request: Request) -> str:
        if self._trust_web:
            try:
                return str(ipaddress.ip_address(request.headers.get('x-real-ip', '')))
            except ValueError:
                pass
        return request.client.host if request.client else 'unknown'


class AuthGate:
    """生产只认管理员会话；测试注入的旧操作员令牌仅作为兼容通道。"""

    def __init__(self, admin: AdminAuth, legacy=None):
        self.admin = admin
        self._legacy = legacy

    @property
    def configured(self) -> bool:
        return self._legacy is not None and self._legacy.configured or self.admin.configured

    def authenticated(self, request: Request) -> bool:
        if self._legacy is not None and self._legacy.authenticated(request):
            return True
        return self.admin.authenticated(request)

    def require(self, request: Request) -> None:
        if self._legacy is not None:
            return self._legacy.require(request)
        self.admin.require(request)

    def session_owner(self, request: Request) -> bytes:
        if self.admin.authenticated(request):
            return self.admin.session_owner(request)
        if self._legacy is not None and self._legacy.authenticated(request):
            from .telegram_qr_login import operator_fingerprint
            bearer = request.headers.get('authorization', '')
            token = bearer[7:].strip() if bearer.lower().startswith('bearer ') else ''
            return b'L' + operator_fingerprint(token)
        self.require(request)
        raise HTTPException(401, '请先登录。', headers={AUTH_HEADER: 'required'})

    def session_active(self, owner: bytes) -> bool:
        if owner.startswith(b'L'):
            if self._legacy is None:
                return False
            from .telegram_qr_login import operator_fingerprint
            token = getattr(self._legacy, '_token', None)
            return bool(token) and secrets.compare_digest(owner[1:], operator_fingerprint(token))
        return self.admin.session_active(owner)

    def sign_field_preview(self, digest: bytes) -> str:
        return self.admin.sign_field_preview(digest)


# ---- HTTP 路由 -----------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class LoginIn(_Strict):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD)


class SetupIn(LoginIn):
    confirm: str = Field(min_length=1, max_length=MAX_PASSWORD)


class ChangeIn(_Strict):
    current: str = Field(min_length=1, max_length=MAX_PASSWORD)
    new: str = Field(min_length=1, max_length=MAX_PASSWORD)
    confirm: str = Field(min_length=1, max_length=MAX_PASSWORD)


NO_STORE = {'Cache-Control': 'no-store'}


def create_auth_router(auth: AdminAuth) -> APIRouter:
    router = APIRouter()

    @router.get('/api/auth/bootstrap')
    def bootstrap(request: Request, response: Response):
        configured = auth.configured
        response.headers.update(NO_STORE)
        return {'needsSetup': not configured, 'authenticated': configured and auth.authenticated(request)}

    @router.get('/api/auth/check', status_code=204)
    def check(request: Request):
        auth.require(request)
        return Response(status_code=204, headers=NO_STORE)

    @router.post('/api/auth/setup', status_code=204)
    def setup(body: SetupIn):
        if body.password != body.confirm:
            raise HTTPException(422, '两次输入的口令不一致。')
        auth.setup(body.username, body.password)
        return Response(status_code=204, headers=NO_STORE)

    @router.post('/api/auth/login', status_code=204)
    def login(body: LoginIn, request: Request):
        key = auth.client_key(request)
        auth.limiter.reserve(key)
        stored = auth.login(body.username, body.password)
        auth.limiter.reset(key)
        response = Response(status_code=204)
        auth.issue(response, stored)
        return response

    @router.post('/api/auth/logout', status_code=204)
    def logout(request: Request):
        auth.require(request)
        auth.logout(request)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path='/', secure=auth._secure, httponly=True, samesite='strict')
        return response

    @router.post('/api/auth/password', status_code=204)
    def change(body: ChangeIn, request: Request):
        auth.require(request)
        key = auth.client_key(request)
        if body.new != body.confirm:
            raise HTTPException(422, '两次输入的新口令不一致。')
        auth.limiter.reserve(key)
        stored = auth.change(body.current, body.new)
        auth.limiter.reset(key)
        response = Response(status_code=204)
        auth.issue(response, stored)
        return response

    return router
