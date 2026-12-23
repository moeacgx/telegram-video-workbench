"""Read-only Telegram forum-topic adapter for sources the server has authorized.

The server decides which account may read which source: the client never supplies a peer, an
account, or a session. A topic's identity is the pair (group, message_thread_id); two groups may
both have a topic called 雪景 and they stay separate.

Channels never have topics. A permission error is an error, never an empty list, and it drops
whatever this process had cached for that group so stale data cannot outlive the permission.

`TopicFetcher` is the only Telegram-facing seam. Tests drive it with synthetic paged responses;
`TelethonTopicFetcher` is the production implementation and is never constructed by the tests.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from .telegram.runtime import AccountBusy, AccountUnavailable, SourceDenied, resolve_source

Status = Literal['ok', 'empty', 'no_account', 'no_permission', 'rate_limited', 'error']
SourceKind = Literal['channel', 'group']

DEFAULT_LIMIT = 100
MAX_PAGES = 20
CACHE_TTL_SECONDS = 300
SOURCES_VAR = 'WVB_SOURCES'
SOURCES_FILE_VAR = 'WVB_SOURCES_FILE'
ORDINARY_CHAT_OFFSET = 1 << 62


class SourceConfigError(RuntimeError):
    """The server-side source list is unusable, so nothing can be served."""


@dataclass(frozen=True)
class Source:
    id: str
    kind: SourceKind
    name: str
    peer: int
    account: str | None = None  # e.g. 'user:7200000001'; None means no account is wired up
    forum: bool = False
    # Whether intake may download and re-send this source's media when a native forward is not supported.
    # Off unless the config says so explicitly (`"allowCopy": true`).
    allow_copy_media: bool = False
    topic_id: str | None = None
    topic_name: str | None = None

    @property
    def can_have_topics(self) -> bool:
        return self.kind == 'group' and self.forum

    @property
    def group_id(self) -> int:
        return self.peer


def ordinary_group(kind: str, forum: bool, peer: int | str | None) -> bool:
    """Telegram basic groups have per-account message ID spaces."""
    try:
        value = int(peer) if peer is not None else 0
    except (TypeError, ValueError):
        return False
    if kind != 'group' or forum or value >= 0:
        return False
    from telethon import types, utils
    _, peer_type = utils.resolve_id(value)
    return peer_type is types.PeerChat


def is_ordinary_group(source: Source) -> bool:
    return ordinary_group(source.kind, source.forum, source.peer)


def raw_peer_id(peer: int) -> int:
    value = int(peer)
    if value >= 0:
        return value
    if value <= -1_000_000_000_001:
        return -value - 1_000_000_000_000
    return -value


def source_chat_key(kind: str, forum: bool, peer: int | str) -> int:
    """Canonical chat identity: ordinary groups use their own ID namespace."""
    value = int(peer)
    raw = raw_peer_id(value)
    return raw + ORDINARY_CHAT_OFFSET if ordinary_group(kind, forum, value) else raw


def asset_chat_key(chat_id: int, account: str | None) -> int:
    raw = int(chat_id)
    return raw + ORDINARY_CHAT_OFFSET if account else raw


@dataclass(frozen=True)
class ForumTopic:
    """One topic. `id` is Telegram's message_thread_id and never changes when a topic is renamed."""

    id: int
    name: str
    pinned: bool = False
    closed: bool = False
    activity: int = 0

    def as_dict(self, group_id: int) -> dict:
        return {'id': str(self.id), 'groupId': str(group_id), 'name': self.name,
                'pinned': self.pinned, 'closed': self.closed}


@dataclass(frozen=True)
class Cursor:
    """Where the next page starts. Telegram pages forum topics by last activity, not by index."""

    offset_date: int = 0
    offset_id: int = 0
    offset_topic: int = 0


@dataclass(frozen=True)
class Page:
    topics: Sequence[ForumTopic]
    next: Cursor | None


class TopicError(Exception):
    """A typed fetch failure, so the caller can say what actually went wrong."""

    status: Status = 'error'

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


class NoPermission(TopicError):
    status = 'no_permission'


class NoAccount(TopicError):
    status = 'no_account'


class NotForum(TopicError):
    status = 'empty'


class RateLimited(TopicError):
    status = 'rate_limited'


@dataclass
class TopicResult:
    status: Status
    topics: list[ForumTopic] = field(default_factory=list)
    message: str = ''
    stale: bool = False
    retry_after: int | None = None
    fetched_at: float | None = None

    def as_dict(self, source: Source) -> dict:
        body = {
            'sourceId': source.id,
            'groupId': str(source.group_id),
            'status': self.status,
            'message': self.message,
            'stale': self.stale,
            'topics': [t.as_dict(source.group_id) for t in self.topics],
        }
        if self.retry_after is not None:
            body['retryAfter'] = self.retry_after
        if self.fetched_at is not None:
            body['fetchedAt'] = int(self.fetched_at)
        return body


class TopicFetcher(Protocol):
    async def page(self, source: Source, cursor: Cursor | None, limit: int) -> Page:
        """One page of topics. Raises NoPermission / RateLimited / TopicError."""


# ---------------------------------------------------------------- paging


def dedupe(pages: Sequence[Sequence[ForumTopic]]) -> list[ForumTopic]:
    """Flatten pages keeping first-seen order; a topic repeated across pages appears once."""
    seen: set[int] = set()
    out: list[ForumTopic] = []
    for page in pages:
        for topic in page:
            if topic.id in seen:
                continue
            seen.add(topic.id)
            out.append(topic)
    return out


def sort_topics(topics: Sequence[ForumTopic]) -> list[ForumTopic]:
    return sorted(topics, key=lambda t: (not t.pinned, -t.activity, t.id))


async def collect(fetcher: TopicFetcher, source: Source, *, limit: int = DEFAULT_LIMIT,
                  max_pages: int = MAX_PAGES) -> list[ForumTopic]:
    """Read every page, deduplicating. A page that only repeats earlier topics ends the walk."""
    collected: list[ForumTopic] = []
    seen: set[int] = set()
    cursor: Cursor | None = None
    for _ in range(max_pages):
        page = await fetcher.page(source, cursor, limit)
        fresh = [t for t in page.topics if t.id not in seen]
        for topic in fresh:
            seen.add(topic.id)
            collected.append(topic)
        if page.next is None or page.next == cursor or (page.topics and not fresh):
            break
        cursor = page.next
    return sort_topics(collected)


# ---------------------------------------------------------------- service


@dataclass(frozen=True)
class _Cached:
    topics: list[ForumTopic]
    fetched_at: float


class TopicService:
    """Per-group cache with a refresh window. Permission loss evicts the group outright."""

    def __init__(self, fetcher: TopicFetcher | None = None, *, ttl: float = CACHE_TTL_SECONDS,
                 clock: Callable[[], float] = time.time,
                 read: Callable[[Source], Awaitable[list[ForumTopic]]] | None = None):
        async def read_pages(source):
            return await collect(fetcher, source)

        self._read = read or read_pages
        self._ttl = ttl
        self._clock = clock
        self._cache: dict[tuple[int, str], _Cached] = {}
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._generation = 0

    def clear(self, group_id: int | None = None) -> None:
        self._generation += 1
        if group_id is None:
            self._cache.clear()
        else:
            for key in list(self._cache):
                if key[0] == group_id:
                    del self._cache[key]

    async def topics(self, source: Source, *, refresh: bool = False) -> TopicResult:
        if source.kind == 'channel':
            return TopicResult('empty', message='频道没有论坛话题。')
        if not source.forum:
            return TopicResult('empty', message='该群没有开启论坛话题。')
        if not source.account:
            # No authorized account means no read: say so instead of showing an empty group.
            return TopicResult('no_account', message='服务端尚未登记可读取该群的账号，暂时无法列出话题。')

        key = (source.group_id, source.account)
        cached = self._cache.get(key)
        if not refresh and cached and self._clock() - cached.fetched_at < self._ttl:
            return TopicResult('ok' if cached.topics else 'empty', list(cached.topics),
                               '已缓存' if cached.topics else '该群没有开放论坛话题。', fetched_at=cached.fetched_at)

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if not refresh and cached and self._clock() - cached.fetched_at < self._ttl:
                return TopicResult('ok' if cached.topics else 'empty', list(cached.topics),
                                   '已缓存' if cached.topics else '该群没有开放论坛话题。', fetched_at=cached.fetched_at)
            try:
                generation = self._generation
                topics = await self._read(source)
            except (NoPermission, NoAccount, NotForum) as exc:
                self._cache.pop(key, None)
                return TopicResult(exc.status, message=exc.message)
            except RateLimited as exc:
                return self._keep_or_fail(source, 'rate_limited', exc)
            except TopicError as exc:
                return self._keep_or_fail(source, 'error', exc)

            if generation != self._generation:
                return TopicResult('no_account', message='账号或来源已变化，请重新读取。')
            fetched_at = self._clock()
            self._cache[key] = _Cached(topics, fetched_at)
            if not topics:
                return TopicResult('empty', message='该群没有开放论坛话题。', fetched_at=fetched_at)
            return TopicResult('ok', topics, fetched_at=fetched_at)

    def _keep_or_fail(self, source: Source, status: Status, exc: TopicError) -> TopicResult:
        """A transient failure keeps the last good list but marks it stale; it never pretends to be fresh."""
        cached = self._cache.get((source.group_id, source.account))
        if cached:
            return TopicResult(status, list(cached.topics), exc.message, stale=True,
                               retry_after=exc.retry_after, fetched_at=cached.fetched_at)
        return TopicResult(status, message=exc.message, retry_after=exc.retry_after)


# ---------------------------------------------------------------- sources


def _source_from_json(raw: object, index: int) -> Source:
    if not isinstance(raw, dict):
        raise SourceConfigError(f'来源配置第 {index + 1} 项不是对象')
    try:
        kind = raw['kind']
        if kind not in ('channel', 'group'):
            raise SourceConfigError(f'来源 {raw.get("id")!r} 的 kind 须为 channel 或 group')
        allow_copy = raw.get('allowCopy', False)
        if not isinstance(allow_copy, bool):
            raise SourceConfigError(f'来源 {raw.get("id")!r} 的 allowCopy 须为 true 或 false')
        forum = bool(raw.get('forum', False))
        peer = int(raw['peer'])
        if kind == 'group' and not forum and peer > 0:
            # A positive integer cannot distinguish a basic group (types.Chat)
            # from a non-forum supergroup (types.Channel). Both trade message
            # IDs differently, so ordinary groups must use their negative
            # marked ID (`-<chat_id>`) explicitly in deployment config.
            raise SourceConfigError(
                f'来源 {raw.get("id")!r} 的群组 peer 须使用负数标记 ID'
                '（普通群 -群ID，超级群 -100…），不能使用正整数原始 ID')
        source = Source(
            id=str(raw['id']), kind=kind, name=str(raw.get('name') or raw['id']),
            peer=peer, account=(str(raw['account']) if raw.get('account') else None),
            forum=forum, allow_copy_media=allow_copy,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SourceConfigError(f'来源配置第 {index + 1} 项不完整：{exc}') from None
    if not source.id or len(source.id) > 64:
        raise SourceConfigError('来源 ID 须为 1-64 个字符')
    return source


def load_sources(env: Mapping[str, str] | None = None, *, base: Path | None = None) -> list[Source]:
    """Read the authorized source list from WVB_SOURCES (inline JSON) or WVB_SOURCES_FILE."""
    env = os.environ if env is None else env
    inline = (env.get(SOURCES_VAR) or '').strip()
    path = (env.get(SOURCES_FILE_VAR) or '').strip()
    if not inline and not path:
        return []
    try:
        if inline:
            raw = json.loads(inline)
        else:
            file = Path(path)
            if base is not None and not file.is_absolute():
                file = base / file
            raw = json.loads(file.read_text(encoding='utf-8'))
    except json.JSONDecodeError as exc:
        raise SourceConfigError(f'来源配置不是合法 JSON：{exc.msg}') from None
    except OSError as exc:
        raise SourceConfigError(f'无法读取来源配置：{exc.strerror or exc}') from None
    if not isinstance(raw, list):
        raise SourceConfigError('来源配置须为数组')
    sources = [_source_from_json(item, i) for i, item in enumerate(raw)]
    ids = [s.id for s in sources]
    if len(set(ids)) != len(ids):
        raise SourceConfigError('来源 ID 重复')
    ordinary_accounts: dict[int, str] = {}
    for source in sources:
        if is_ordinary_group(source):
            chat = source.peer if source.peer > 0 else -source.peer
            account = source.account or ''
            previous = ordinary_accounts.get(chat)
            if previous is not None and previous != account:
                raise SourceConfigError('同一普通群只能绑定一个读取账号')
            ordinary_accounts[chat] = account
    return sources


class SourceRegistry:
    def __init__(self, sources: Sequence[Source]):
        self.fixed = tuple(sources)
        self._sources = {s.id: s for s in sources}

    def refresh(self, rows):
        sources = {s.id:s for s in self.fixed}
        peers = {source_chat_key(s.kind, s.forum, s.peer) for s in self.fixed}
        for source, _ in rows:
            if source_chat_key(source.kind, source.forum, source.peer) not in peers:
                sources.setdefault(source.id, source)
        self._sources = sources

    def get(self, source_id: str) -> Source | None:
        return self._sources.get(source_id)

    def all(self) -> list[Source]:
        return list(self._sources.values())

    def public(self) -> list[dict]:
        """What the client may know: identity, kind, name, and whether topics can be read."""
        return [{'id': s.id, 'kind': s.kind, 'name': s.name,
                 'topics': 'forum' if (s.kind == 'group' and s.forum) else 'none',
                 'account': 'ready' if s.account else 'missing',
                  'allowCopy': s.allow_copy_media,'topicId':s.topic_id,'topicName':s.topic_name,'peer':str(s.peer)}
                for s in self._sources.values()]


# ---------------------------------------------------------------- telethon


class TelethonTopicFetcher:
    """Real reader. Only constructed by the server when a logged-in client exists.

    Uses messages.GetForumTopics (Telethon >= 1.36; this project pins 1.42.0). The Bot API cannot
    list topics, so this must run on an authorized *user* account.
    """

    def __init__(self, client, peer):
        self._client = client
        self._peer = peer

    async def page(self, source: Source, cursor: Cursor | None, limit: int) -> Page:
        from telethon import errors
        from telethon.tl.functions.messages import GetForumTopicsRequest

        cursor = cursor or Cursor()
        try:
            result = await self._client(GetForumTopicsRequest(
                peer=self._peer, q='', offset_date=cursor.offset_date,
                offset_id=cursor.offset_id, offset_topic=cursor.offset_topic, limit=limit))
        except errors.FloodWaitError as exc:
            raise RateLimited(f'读取话题被限流，请等待 {exc.seconds} 秒后重试。', retry_after=exc.seconds) from None
        except (errors.ChannelPrivateError, errors.ChatAdminRequiredError, errors.ChannelInvalidError,
                errors.UserNotParticipantError, errors.UserBannedInChannelError):
            raise NoPermission('当前账号没有读取该群话题的权限。') from None
        except errors.ChannelForumMissingError:
            raise NotForum('该群没有开启论坛话题。') from None
        except (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError):
            raise NoAccount('Telegram 用户会话已失效，请重新登录。') from None
        except errors.RPCError as exc:
            raise TopicError(f'读取话题失败：{type(exc).__name__}.') from None

        activity = {m.id: int(m.date.timestamp()) for m in getattr(result, 'messages', []) if getattr(m, 'date', None)}
        rows = [t for t in result.topics if getattr(t, 'title', None) and not getattr(t, 'hidden', False)]
        topics = [ForumTopic(t.id, t.title, bool(getattr(t, 'pinned', False)), bool(getattr(t, 'closed', False)),
                             activity.get(getattr(t, 'top_message', 0), 0)) for t in rows]
        next_cursor = None
        if len(result.topics) >= limit:
            last = result.topics[-1]
            top = getattr(last, 'top_message', 0)
            created = int(last.date.timestamp()) if getattr(last, 'date', None) else 0
            by_creation = getattr(result, 'order_by_create_date', False)
            next_cursor = Cursor(created if by_creation else activity.get(top, created), 0 if by_creation else top, last.id)
        return Page(topics, next_cursor)


async def read_telegram_topics(source, user, *, db=None):
    from fastapi import HTTPException
    from telethon import errors

    if db is not None:
        from .telegram.listen import flood_wait_remaining
        remaining = flood_wait_remaining(source.account, db=db)
        if remaining > 0:
            raise RateLimited('该账号正在等待 Telegram 限流恢复，请稍后重试。',
                              retry_after=max(1, int(remaining) + 1))
    try:
        async with asyncio.timeout(25), user(source.account) as tg:
            group = await resolve_source(tg, source)
            if not getattr(group, 'megagroup', False) or not getattr(group, 'forum', False):
                raise NotForum('该群没有开启论坛话题。')
            return await collect(TelethonTopicFetcher(tg, group), source)
    except AccountUnavailable as exc:
        raise NoAccount(str(exc)) from None
    except SourceDenied as exc:
        raise NoPermission(str(exc)) from None
    except errors.FloodWaitError as exc:
        if db is not None:
            from .telegram.listen import record_flood_wait
            record_flood_wait(source.account, exc.seconds, db=db)
        raise RateLimited(f'读取话题被限流，请等待 {exc.seconds} 秒后重试。', retry_after=exc.seconds) from None
    except RateLimited as exc:
        if db is not None and source.account:
            from .telegram.listen import record_flood_wait
            record_flood_wait(source.account, exc.retry_after or 0, db=db)
        raise
    except AccountBusy as exc:
        raise TopicError(str(exc)) from None
    except (HTTPException, errors.RPCError, TimeoutError, OSError):
        raise TopicError('暂时无法读取 Telegram 话题，请稍后重试。') from None
