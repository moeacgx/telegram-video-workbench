"""Topic collection progress and automatic listen collection.

For a forum supergroup, topic_id=0 stores the group-wide listen switch and
per-topic rows store override mode: inherit / on / off. Listening never
re-scans history on first enable: a new listen cursor is seeded to the latest
message in that scope, matching TGClone's separate history/listen progress.
"""
from __future__ import annotations

import logging
import os
import time
import asyncio
from datetime import timedelta
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from telethon import errors, types

from ..intake import raw_chat_id
from ..intake.store import collection_key
from ..topics import ORDINARY_CHAT_OFFSET, Source, SourceRegistry, is_ordinary_group, ordinary_group
from .history import ALBUM_TAIL_LIMIT
from .runtime import (
    AccountBusy, AccountUnavailable, SOURCE_READ_DENIED, SourceDenied, authorized_user, resolve_source,
    source_topic, user_id,
)
from .worker_api import media_for

MAX_MESSAGE_ID = 2**31 - 1
DEFAULT_BATCH = 50
Mode = Literal['inherit', 'on', 'off']
log = logging.getLogger(__name__)
_flood_until: dict[str, float] = {}
_flood_checked: dict[str, float] = {}
_poll_cursors: dict[str, int] = {}


def flood_wait_remaining(account: str, *, db=None) -> float:
    now = time.monotonic()
    remaining = max(0.0, _flood_until.get(account, 0.0) - now)
    if remaining > 0:
        return remaining
    if db is not None and now - _flood_checked.get(account, 0.0) >= 2.0:
        _flood_checked[account] = now
        try:
            with db() as conn:
                row = conn.execute(
                    'SELECT EXTRACT(EPOCH FROM (blocked_until - clock_timestamp())) AS seconds '
                    'FROM telegram_flood_waits WHERE account_key=%s', (account,)).fetchone()
            if row and row['seconds'] is not None:
                deadline = now + max(0.0, float(row['seconds']))
                _flood_until[account] = max(_flood_until.get(account, 0.0), deadline)
        except Exception:
            pass
    return max(0.0, _flood_until.get(account, 0.0) - time.monotonic())


def record_flood_wait(account: str, seconds: int | float | None, *, db=None) -> None:
    delay = max(1.0, float(seconds or 0))
    _flood_until[account] = max(_flood_until.get(account, 0.0), time.monotonic() + delay)
    if db is not None:
        try:
            with db() as conn, conn.transaction():
                conn.execute(
                    'INSERT INTO telegram_flood_waits (account_key, blocked_until) '
                    'VALUES (%s, clock_timestamp() + make_interval(secs => %s)) '
                    'ON CONFLICT (account_key) DO UPDATE SET '
                    'blocked_until = GREATEST(telegram_flood_waits.blocked_until, EXCLUDED.blocked_until), '
                    'updated_at = clock_timestamp()',
                    (account, delay))
        except Exception:
            pass


def parse_peer(peer: str | int) -> int:
    try:
        value = int(peer)
    except (TypeError, ValueError):
        raise HTTPException(422, '来源群组标识无效。') from None
    if not (-(2**63) <= value < 2**63) or value == 0:
        raise HTTPException(422, '来源群组标识无效。')
    return raw_chat_id(value)


def verify_source_forum(peer, source: Source) -> None:
    """Reject stale source settings when Telegram changed the chat's forum type.

    A non-forum binding for a group that later enabled topics must not read the
    group as one flat chat, because it would ignore per-topic listen switches.
    """
    if not isinstance(peer, (types.Chat, types.Channel)):
        return
    actual = isinstance(peer, types.Channel) and bool(getattr(peer, 'forum', False))
    if actual != bool(source.forum):
        raise SourceDenied('来源的论坛类型已变更，请重新配置该来源。')


def current_relay_chat() -> int | None:
    try:
        from ..telegram_application import get
        raw = get().relay
        return raw_chat_id(int(raw)) if raw else None
    except (ValueError, TypeError):
        return None


async def latest_message_id(db, source: Source, topic: int = 0, *, open_user=authorized_user) -> int | None:
    if not user_id(source.account):
        raise HTTPException(409, '该来源绑定的 Telegram 账号尚未登录。')
    remaining = flood_wait_remaining(source.account, db=db)
    if remaining > 0:
        raise HTTPException(429, '该账号正在等待 Telegram 限流恢复，请稍后重试。',
                            headers={'Retry-After': str(max(1, int(remaining) + 1))})
    try:
        async with asyncio.timeout(20), open_user(db, source.account) as tg:
            peer = await resolve_source(tg, source)
            verify_source_forum(peer, source)
            kwargs = {'limit': 1}
            if topic > 0:
                kwargs['reply_to'] = topic
            async for message in tg.iter_messages(peer, **kwargs):
                return int(message.id) if message is not None else None
            return None
    except errors.FloodWaitError as exc:
        record_flood_wait(source.account, exc.seconds, db=db)
        raise HTTPException(429, '读取监听起始边界被 Telegram 限流，请稍后重试。',
                            headers={'Retry-After': str(max(1, int(exc.seconds or 0)))}) from None
    except (AccountBusy, AccountUnavailable) as exc:
        raise HTTPException(409, str(exc)) from None
    except (SourceDenied, *SOURCE_READ_DENIED):
        raise HTTPException(403, '当前账号没有读取该来源的权限。') from None
    except (errors.RPCError, TimeoutError, OSError):
        raise HTTPException(502, '暂时无法确认监听起始边界，请稍后重试。') from None


async def latest_topic_ids(db, source: Source, topics: list[int], *,
                           open_user=authorized_user) -> dict[int, int | None]:
    if not user_id(source.account):
        raise HTTPException(409, '该来源绑定的 Telegram 账号尚未登录。')
    remaining = flood_wait_remaining(source.account, db=db)
    if remaining > 0:
        raise HTTPException(429, '该账号正在等待 Telegram 限流恢复，请稍后重试。',
                            headers={'Retry-After': str(max(1, int(remaining) + 1))})
    try:
        async with asyncio.timeout(25), open_user(db, source.account) as tg:
            peer = await resolve_source(tg, source)
            verify_source_forum(peer, source)
            values = {}
            for topic in topics:
                values[int(topic)] = None
                async for message in tg.iter_messages(peer, limit=1, reply_to=int(topic)):
                    if message is not None:
                        values[int(topic)] = int(message.id)
                    break
            return values
    except errors.FloodWaitError as exc:
        record_flood_wait(source.account, exc.seconds, db=db)
        raise HTTPException(429, '读取监听起始边界被 Telegram 限流，请稍后重试。',
                            headers={'Retry-After': str(max(1, int(exc.seconds or 0)))}) from None
    except (AccountBusy, AccountUnavailable) as exc:
        raise HTTPException(409, str(exc)) from None
    except (SourceDenied, *SOURCE_READ_DENIED):
        raise HTTPException(403, '当前账号没有读取该来源的权限。') from None
    except (errors.RPCError, TimeoutError, OSError):
        raise HTTPException(502, '暂时无法确认监听起始边界，请稍后重试。') from None


def scope_chat(source: Source) -> int:
    return listen_chat_id(source.kind, source.forum, source.peer)


LISTEN_ORDINARY_OFFSET = ORDINARY_CHAT_OFFSET


def listen_chat_id(kind: str, forum: bool, peer: int | str) -> int:
    raw = raw_chat_id(int(peer))
    return raw + LISTEN_ORDINARY_OFFSET if ordinary_group(kind, forum, peer) else raw


def raw_scope_chat(source: Source) -> int:
    return raw_chat_id(int(source.peer))


def raw_lock_chat(chat: int) -> int:
    return chat - LISTEN_ORDINARY_OFFSET if chat >= LISTEN_ORDINARY_OFFSET else chat


def worker_chat_id(snapshot: dict | None, source_peer: int | str) -> int:
    snapshot = snapshot or {}
    kind = snapshot.get('kind')
    peer = int(source_peer)
    if kind not in ('channel', 'group'):
        kind = 'channel' if peer <= -1_000_000_000_001 else 'group'
    return listen_chat_id(kind, bool(snapshot.get('forum')), peer)


def blocked_message_ids(conn, chat: int, raw_chat: int, ids, *, account: str = '',
                        exclude_job=None) -> set[int]:
    """Active task messages that belong to the same chat type and account scope."""
    from .jobs import peer_markers
    wanted = {int(value) for value in ids}
    if not wanted:
        return set()
    ordered = sorted(wanted)
    rows = conn.execute(
        'SELECT j.id, j.source_peer, j.account, j.source_snapshot, '
        '  ARRAY(SELECT DISTINCT m::bigint FROM jsonb_array_elements_text(j.message_ids) m '
        '        WHERE m::bigint = ANY(%s)) AS matched '
        'FROM telegram_intake_jobs j '
        "WHERE j.state IN ('queued','claimed','needs_reconcile') "
        'AND j.source_peer::text = ANY(%s) '
        'AND (%s::uuid IS NULL OR j.id <> %s::uuid) '
        'AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(j.message_ids) m '
        '            WHERE m::bigint = ANY(%s))',
        (ordered, peer_markers(raw_chat), exclude_job, exclude_job, ordered)).fetchall()
    blocked = set()
    for row in rows:
        if worker_chat_id(row.get('source_snapshot'), row['source_peer']) != chat:
            continue
        if account and row.get('account') != account:
            continue
        for value in row.get('matched') or []:
            try:
                message_id = int(value)
            except (TypeError, ValueError):
                continue
            if message_id in wanted:
                blocked.add(message_id)
    return blocked


def raw_topic_scope(raw) -> int:
    if raw is None or str(raw) in ('', 'all'):
        return 0
    try:
        topic = int(raw)
    except (TypeError, ValueError):
        return 0
    return topic if 0 < topic <= MAX_MESSAGE_ID and str(topic) == str(raw) else 0


def topic_scope(source: Source) -> int:
    return raw_topic_scope(source.topic_id)


def collect_topic(snapshot: dict) -> int:
    topic = raw_topic_scope(snapshot.get('topic_id'))
    if topic:
        return topic
    return raw_topic_scope((snapshot.get('intake_scope') or {}).get('topic'))


def _default_mode(topic: int) -> Mode:
    return 'inherit' if topic > 0 else 'off'


def _ensure_row(conn, chat: int, topic: int, account: str | None = None) -> None:
    if account is None:
        inherited = conn.execute(
            "SELECT source_account FROM telegram_listen_progress "
            "WHERE chat_id = %s AND source_account <> '' LIMIT 1", (chat,)).fetchone()
        account = (inherited.get('source_account') if inherited else '') or ''
    conn.execute(
        'INSERT INTO telegram_listen_progress(chat_id, topic_id, mode, source_account) VALUES (%s, %s, %s, %s) '
        'ON CONFLICT (chat_id, topic_id) DO NOTHING',
        (chat, topic, _default_mode(topic), account),
    )


def _get_row(conn, chat: int, topic: int):
    return conn.execute(
        'SELECT mode, listen_cursor, listen_seeded, catchup_until, deferred, collect_cursor, listen_error, '
        'listen_checked_at, source_account, listen_epoch, listen_seed_at, listen_seed_id, revision, '
        'listen_inherited '
        'FROM telegram_listen_progress WHERE chat_id = %s AND topic_id = %s',
        (chat, topic),
    ).fetchone()


def _format(chat: int, topic: int, row, group) -> dict:
    group_on = bool(group and group['mode'] == 'on')
    inherited = False
    if topic > 0:
        mode = row['mode'] if row else 'inherit'
        effective = mode == 'on' or (mode == 'inherit' and group_on)
        cursor_row = row if row is not None else (group if mode == 'inherit' and effective else None)
        inherited = ((row is None and effective and group_on)
                     or bool(row is not None and row.get('listen_inherited')))
        display_mode: str = mode
    else:
        effective = group_on
        cursor_row = group
        display_mode = 'on' if group_on else 'off'
    return {
        'chat': str(chat),
        'topic': topic,
        'collectCursor': int(row['collect_cursor'] or 0) if row else 0,
        'listenCursor': int(cursor_row['listen_cursor'] or 0) if cursor_row else 0,
        'listenSeeded': bool(cursor_row and cursor_row['listen_seeded']),
        'listenInherited': inherited,
        'listenMode': display_mode,
        'effectiveListen': effective,
        'groupListen': group_on,
        'sourceAccount': (cursor_row.get('source_account') or '') if cursor_row else '',
        'listenError': cursor_row['listen_error'] if cursor_row else None,
        'listenCheckedAt': (cursor_row['listen_checked_at'].isoformat()
                            if cursor_row and cursor_row['listen_checked_at'] else None),
    }


def progress_for_scope(conn, chat: int, topic: int) -> dict:
    group = _get_row(conn, chat, 0)
    row = _get_row(conn, chat, topic) if topic > 0 else group
    return _format(chat, topic, row, group)


def _progress_summary_rows(conn, chats: list[int]) -> dict[tuple[int, int], dict]:
    if not chats:
        return {}
    return {(row['chat_id'], row['topic_id']): row for row in conn.execute(
        'SELECT chat_id, topic_id, mode, listen_cursor, listen_seeded, collect_cursor, '
        'listen_error, listen_checked_at, source_account, listen_inherited '
        'FROM telegram_listen_progress WHERE chat_id = ANY(%s)', (chats,)).fetchall()}


def _summarize_sources(sources: list[Source], rows: dict[tuple[int, int], dict]) -> dict[str, dict]:
    result = {}
    for source in sources:
        chat, topic = scope_chat(source), topic_scope(source)
        group = rows.get((chat, 0))
        row = rows.get((chat, topic)) if topic > 0 else group
        result[source.id] = _format(chat, topic, row, group)
    return result


def summary_for_sources(conn, sources: list[Source]) -> dict[str, dict]:
    chats = sorted({scope_chat(source) for source in sources})
    return _summarize_sources(sources, _progress_summary_rows(conn, chats))


def set_group_enabled(conn, chat: int, enabled: bool, account: str = '',
                      seed_id: int | None = None,
                      topic_seed_ids: dict[int, int | None] | None = None) -> None:
    _lock_config(conn, chat)
    ensure_listen_account(conn, chat, account)
    previous = _get_row(conn, chat, 0)
    was_on = bool(previous and previous['mode'] == 'on')
    _ensure_row(conn, chat, 0, account=account)
    transition = bool(enabled) != was_on
    epoch_sql = ', listen_epoch = listen_epoch + 1' if transition else ''
    enabled_at = (conn.execute("SELECT date_trunc('second', clock_timestamp()) AS t").fetchone()['t']
                  if transition and enabled else None)
    seed_sql = ''
    params = ['on' if enabled else 'off']
    if transition and enabled:
        seed_sql = ', listen_seed_at = %s, listen_seed_id = %s'
        params.extend([enabled_at, int(seed_id) if seed_id else None])
    elif transition:
        seed_sql = ', listen_seed_at = NULL, listen_seed_id = NULL'
    params.append(chat)
    conn.execute(
        "UPDATE telegram_listen_progress SET mode = %s" + epoch_sql + seed_sql +
        ", revision = revision + 1, updated_at = clock_timestamp() "
        "WHERE chat_id = %s AND topic_id = 0",
        tuple(params),
    )
    if transition:
        conn.execute(
            'UPDATE telegram_listen_progress SET listen_epoch = listen_epoch + 1, '
            'listen_seed_at = %s, listen_seed_id = %s, '
            'revision = revision + 1, updated_at = clock_timestamp() '
            "WHERE chat_id = %s AND topic_id > 0 AND mode = 'inherit'",
            (enabled_at, int(seed_id) if seed_id else None, chat),
        )
        for topic, value in (topic_seed_ids or {}).items():
            _ensure_row(conn, chat, int(topic), account=account)
            conn.execute(
                'UPDATE telegram_listen_progress SET listen_seed_at = %s, listen_seed_id = %s, '
                'listen_seeded = false, revision = revision + 1, updated_at = clock_timestamp() '
                "WHERE chat_id = %s AND topic_id = %s AND mode = 'inherit'",
                (enabled_at, int(value) if value else None, chat, int(topic)),
            )
    if enabled and not was_on:
        conn.execute(
            'UPDATE telegram_listen_progress SET listen_seeded = false, catchup_until = 0, '
            'catchup_latest = 0, revision = revision + 1, updated_at = clock_timestamp() '
            "WHERE chat_id = %s AND (topic_id = 0 OR (topic_id > 0 AND mode = 'inherit'))",
            (chat,),
        )


def set_topic_mode(conn, chat: int, topic: int, mode: Mode, account: str = '',
                   seed_id: int | None = None) -> None:
    _lock_config(conn, chat)
    ensure_listen_account(conn, chat, account)
    previous = _get_row(conn, chat, topic)
    group = _get_row(conn, chat, 0)
    group_on = bool(group and group['mode'] == 'on')
    previous_mode = previous['mode'] if previous else 'inherit'
    was_effective = previous_mode == 'on' or (previous_mode == 'inherit' and group_on)
    now_effective = mode == 'on' or (mode == 'inherit' and group_on)
    _ensure_row(conn, chat, topic, account=account)
    epoch_sql = ', listen_epoch = listen_epoch + 1' if was_effective != now_effective else ''
    seed_params = []
    if not was_effective and now_effective:
        epoch_sql += ", listen_seed_at = date_trunc('second', clock_timestamp()), listen_seed_id = %s"
        seed_params.append(int(seed_id) if seed_id else None)
    elif was_effective and not now_effective:
        epoch_sql += ', listen_seed_at = NULL, listen_seed_id = NULL'
    conn.execute(
        'UPDATE telegram_listen_progress SET mode = %s' + epoch_sql +
        ', revision = revision + 1, updated_at = clock_timestamp() '
        'WHERE chat_id = %s AND topic_id = %s',
        (mode, *seed_params, chat, topic),
    )
    if was_effective and now_effective and group and (
            group.get('listen_seed_at') is not None or group.get('listen_seed_id') is not None):
        conn.execute(
            'UPDATE telegram_listen_progress SET '
            'listen_seed_at = CASE WHEN listen_seed_at IS NULL AND listen_seed_id IS NULL THEN %s ELSE listen_seed_at END, '
            'listen_seed_id = CASE WHEN listen_seed_id IS NULL AND listen_seed_at IS NULL THEN %s ELSE listen_seed_id END, '
            'updated_at = clock_timestamp() '
            'WHERE chat_id = %s AND topic_id = %s AND listen_seed_at IS NULL AND listen_seed_id IS NULL',
            (group.get('listen_seed_at'), group.get('listen_seed_id'), chat, topic),
        )
    if not was_effective and now_effective:
        conn.execute(
            'UPDATE telegram_listen_progress SET listen_seeded = false, listen_inherited = false, '
            'revision = revision + 1, '
            'updated_at = clock_timestamp() '
            'WHERE chat_id = %s AND topic_id = %s',
            (chat, topic),
        )
    elif (was_effective and now_effective and group_on and group and group['listen_seeded']
          and previous_mode != 'on' and previous is None):
        row = _get_row(conn, chat, topic)
        if row and not row['listen_seeded']:
            conn.execute(
                'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                'listen_seeded = true, listen_inherited = true, revision = revision + 1, '
                'updated_at = clock_timestamp() '
                'WHERE chat_id = %s AND topic_id = %s',
                (int(group['listen_cursor'] or 0), chat, topic),
            )


def follow_group(conn, chat: int, account: str = '', seed_id: int | None = None,
                 topic_seed_ids: dict[int, int | None] | None = None) -> int:
    _lock_config(conn, chat)
    ensure_listen_account(conn, chat, account)
    updated = 0
    group = _get_row(conn, chat, 0)
    group_on = bool(group and group['mode'] == 'on')
    for (row_chat, topic), row in sorted(_all_rows(conn, [chat]).items()):
        if row_chat != chat or topic <= 0 or row['mode'] == 'inherit':
            continue
        updated += 1
        epoch_sql = (', listen_epoch = listen_epoch + 1'
                     if (row['mode'] == 'on') != group_on else '')
        topic_seeds = topic_seed_ids or {}
        own_seed = topic in topic_seeds
        seed_sql = (", listen_seed_at = date_trunc('second', clock_timestamp()), listen_seed_id = %s"
                    if row['mode'] == 'off' and group_on else
                    ', listen_seed_at = NULL, listen_seed_id = NULL'
                    if row['mode'] == 'on' and not group_on else '')
        row_seed = topic_seeds[topic] if own_seed else seed_id
        seed_params = ([int(row_seed) if row_seed else None]
                       if row['mode'] == 'off' and group_on else [])
        inherited = bool(row['mode'] == 'off' and group_on and not own_seed)
        if row['mode'] == 'off':
            conn.execute(
                "UPDATE telegram_listen_progress SET mode = 'inherit', listen_seeded = false, "
                "listen_inherited = %s" + epoch_sql + seed_sql +
                ', '
                'revision = revision + 1, updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
                (inherited, *seed_params, chat, topic),
            )
        else:
            conn.execute(
                "UPDATE telegram_listen_progress SET mode = 'inherit', listen_inherited = false"
                + epoch_sql + seed_sql +
                ', revision = revision + 1, '
                'updated_at = clock_timestamp() '
                'WHERE chat_id = %s AND topic_id = %s',
                (*seed_params, chat, topic),
            )
    return updated


def touch_collect_cursors(conn, chat: int, updates: dict[int, int],
                          account: str | None = None) -> None:
    filtered = {int(topic): int(message_id) for topic, message_id in updates.items()
                if int(message_id) > 0}
    if not filtered:
        return
    _lock_config(conn, chat)
    rows_before = _all_rows(conn, [chat])
    missing = [topic for topic in sorted(filtered) if (chat, topic) not in rows_before]
    inherited = account or next(
        (row.get('source_account') or '' for row in rows_before.values()
         if row.get('source_account')), '')
    if missing:
        conn.execute(
            'INSERT INTO telegram_listen_progress(chat_id, topic_id, mode, source_account) '
            "SELECT %s, topic_id, CASE WHEN topic_id=0 THEN 'off' ELSE 'inherit' END, %s "
            'FROM unnest(%s::bigint[]) AS t(topic_id) ON CONFLICT (chat_id, topic_id) DO NOTHING',
            (chat, inherited or '', missing),
        )
    if account:
        conn.execute(
            'UPDATE telegram_listen_progress SET source_account = %s '
            "WHERE chat_id = %s AND topic_id = ANY(%s) AND source_account = ''",
            (account, chat, sorted(filtered)),
        )
    new_topics = [topic for topic in filtered if topic > 0 and (chat, topic) not in rows_before]
    if new_topics:
        group = _get_row(conn, chat, 0)
        if group and group['listen_seeded'] and group['mode'] == 'on':
            conn.execute(
                'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                'listen_seeded = true, listen_inherited = true, updated_at = clock_timestamp() '
                "WHERE chat_id = %s AND topic_id = ANY(%s) AND mode = 'inherit' AND NOT listen_seeded",
                (int(group['listen_cursor'] or 0), chat, new_topics),
            )
    topics = sorted(filtered)
    conn.execute(
        'UPDATE telegram_listen_progress p SET collect_cursor = GREATEST(p.collect_cursor, v.message_id), '
        'updated_at = clock_timestamp() '
        'FROM unnest(%s::bigint[], %s::bigint[]) AS v(topic_id, message_id) '
        'WHERE p.chat_id = %s AND p.topic_id = v.topic_id',
        (topics, [filtered[topic] for topic in topics], chat),
    )


def touch_collect_cursor(conn, chat: int, topic: int, message_id: int, account: str | None = None) -> None:
    touch_collect_cursors(conn, chat, {topic: message_id}, account=account)


def _all_rows(conn, chats: list[int]) -> dict[tuple[int, int], dict]:
    if not chats:
        return {}
    return {(row['chat_id'], row['topic_id']): row for row in conn.execute(
        'SELECT chat_id, topic_id, mode, listen_cursor, listen_seeded, catchup_until, deferred, collect_cursor, '
        'listen_error, listen_checked_at, source_account, listen_epoch, listen_seed_at, revision, listen_inherited '
        'FROM telegram_listen_progress WHERE chat_id = ANY(%s)',
        (chats,),
    ).fetchall()}


def _hydrate_inherited_topic(conn, rows, chat: int, topic: int, group_row) -> None:
    if topic <= 0 or (chat, topic) in rows:
        return
    if group_row and group_row['mode'] == 'on' and group_row['listen_seeded']:
        _ensure_row(conn, chat, topic)
        conn.execute(
            'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
            'listen_seeded = true, listen_inherited = true, updated_at = clock_timestamp() '
            'WHERE chat_id = %s AND topic_id = %s',
            (int(group_row['listen_cursor'] or 0), chat, topic),
        )
        rows[(chat, topic)] = _get_row(conn, chat, topic)


def _listen_key(chat: int) -> str:
    return f'wvb-listen-config:{chat}'


def _lock_config(conn, chat: int) -> None:
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (_listen_key(chat),))


def _try_lock_config(conn, chat: int) -> bool:
    return conn.execute(
        'SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
        (_listen_key(chat),)).fetchone()['locked']


def lock_listen_config_shared(conn, chat: int) -> None:
    """Hold the listen-switch lock shared until the caller's transaction commits."""
    conn.execute('SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))', (_listen_key(chat),))


def listen_epochs(rows, chat: int, topic: int) -> tuple[int, int]:
    group = rows.get((chat, 0)) or {}
    group_epoch = int(group.get('listen_epoch') or 0)
    row = rows.get((chat, topic)) if topic > 0 else None
    topic_epoch = int(row.get('listen_epoch') or 0) if row else 0
    return group_epoch, topic_epoch


def auto_listen_current(conn, snapshot: dict, source_peer: int | str) -> bool:
    """Whether an automatic job still belongs to the active listen cycle."""
    snapshot = snapshot or {}
    job_chat = worker_chat_id(snapshot, source_peer)
    group = conn.execute(
        'SELECT mode, listen_epoch FROM telegram_listen_progress WHERE chat_id=%s AND topic_id=0',
        (job_chat,)).fetchone()
    group_on = bool(group and group['mode'] == 'on')
    group_epoch = int(group.get('listen_epoch') or 0) if group else 0
    listen_topic = int(snapshot.get('listen_topic') or 0)
    if listen_topic <= 0:
        return group_on and group_epoch == int(snapshot.get('listen_group_epoch') or 0)
    topic = conn.execute(
        'SELECT mode, listen_epoch FROM telegram_listen_progress WHERE chat_id=%s AND topic_id=%s',
        (job_chat, listen_topic)).fetchone()
    mode = topic['mode'] if topic else 'inherit'
    if not (mode == 'on' or (mode == 'inherit' and group_on)):
        return False
    if topic is None:
        return (group_epoch == int(snapshot.get('listen_group_epoch') or 0)
                and int(snapshot.get('listen_topic_epoch') or 0) == 0)
    return int(topic.get('listen_epoch') or 0) == int(snapshot.get('listen_topic_epoch') or 0)


def entry_listen_current(rows, chat: int, entry: dict) -> bool:
    topic = int(entry.get('topic') or 0)
    group = rows.get((chat, 0))
    group_on = bool(group and group['mode'] == 'on')
    group_epoch = int(group.get('listen_epoch') or 0) if group else 0
    if topic <= 0:
        return group_on and group_epoch == int(entry.get('group_epoch') or 0)
    row = rows.get((chat, topic))
    mode = row['mode'] if row else 'inherit'
    if not (mode == 'on' or (mode == 'inherit' and group_on)):
        return False
    if row is None:
        return (group_epoch == int(entry.get('group_epoch') or 0)
                and int(entry.get('topic_epoch') or 0) == 0)
    return int(row.get('listen_epoch') or 0) == int(entry.get('topic_epoch') or 0)


def deferred_account_accepts(entry: dict, *, account: str, chat_ordinary: bool,
                             effective_sources, owner_sessions: set[str]) -> bool:
    owner = entry.get('account')
    if chat_ordinary:
        return owner in (None, account) and int(entry.get('topic') or 0) == 0
    if owner in (None, account):
        return True
    if owner not in owner_sessions:
        return False
    topic = int(entry.get('topic') or 0)
    for item in effective_sources:
        if item.account != owner:
            continue
        if topic > 0:
            if item.can_have_topics and topic_scope(item) in (0, topic):
                return False
        elif not item.can_have_topics or topic_scope(item) == 0:
            return False
    return True


def reset_listen_state(conn, chat: int, *, reset_collect: bool = False, account: str | None = None) -> None:
    """Disable listening and clear automatic state when a chat loses its last valid binding."""
    _mark_deferred_for_reset(conn, chat)
    collect = ', collect_cursor = 0' if reset_collect else ''
    source_account = ', source_account = %s' if account is not None else ''
    params = ([account] if account is not None else []) + [int(chat)]
    conn.execute(
        "UPDATE telegram_listen_progress SET "
        "mode = CASE WHEN topic_id = 0 THEN 'off' ELSE 'inherit' END, "
        "listen_cursor = 0, listen_seeded = false, listen_inherited = false, catchup_until = 0, catchup_latest = 0, "
        "tail_album = '{}'::jsonb, deferred = '[]'::jsonb, listen_checked_at = clock_timestamp(), "
        'listen_error = NULL, listen_epoch = listen_epoch + 1, listen_seed_at = NULL, listen_seed_id = NULL, '
        'revision = revision + 1' + collect + source_account +
        ', updated_at = clock_timestamp() WHERE chat_id = %s',
        tuple(params),
    )


def reset_listen_scope(conn, chat: int, topic: int) -> None:
    """Reset one topic/group scope that no longer has an authorized source."""
    _lock_config(conn, chat)
    _mark_deferred_for_reset(conn, chat, topic)
    conn.execute(
        "UPDATE telegram_listen_progress SET mode = 'off', listen_cursor = 0, "
        'listen_seeded = false, listen_inherited = false, catchup_until = 0, catchup_latest = 0, '
        "deferred = '[]'::jsonb, listen_error = NULL, listen_epoch = listen_epoch + 1, "
        'listen_seed_at = NULL, listen_seed_id = NULL, revision = revision + 1, '
        'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
        (chat, topic),
    )


def settle_cancelled_deferred(conn, entries, *, kept_ids=None) -> None:
    """Settle only never-started pending receipts from discarded auto entries."""
    kept_ids = kept_ids or set()
    from ..intake import PgIntakeStore
    from .jobs import peer_markers
    store = PgIntakeStore(conn)
    for row_chat, entry in entries:
        entry_account = str(entry.get('account') or '')
        ids = [int(value) for value in (entry.get('ids') or [])
               if (int(row_chat), entry_account, int(value)) not in kept_ids]
        if not ids:
            continue
        ordinary = row_chat >= LISTEN_ORDINARY_OFFSET
        asset_account = entry_account if ordinary else ''
        raw_chat = raw_lock_chat(row_chat)
        pending = conn.execute(
            "SELECT r.id, r.lane, a.source_message_id FROM intake_receipts r "
            "JOIN intake_assets a ON a.id=r.asset_id "
            "WHERE NOT a.retired AND a.source_chat_id=%s "
            "AND a.source_account=%s AND a.source_message_id=ANY(%s) "
            "AND r.lane IN ('forward','resend') AND r.status='pending' "
            "AND NOT r.attempt_started AND r.ticket IS NULL AND r.relay_chat_id IS NULL "
            "AND r.relay_message_id IS NULL",
            (raw_chat, asset_account, ids),
        ).fetchall()
        blocked = blocked_message_ids(conn, row_chat, raw_chat, ids, account=asset_account)
        for pending_row in pending:
            if int(pending_row['source_message_id']) in blocked:
                continue
            try:
                store.settle_unstarted(pending_row['id'],
                                       'absent', error='自动监听已关闭，未发送。')
            except Exception:
                pass


def mark_deferred_jobs_for_cleanup(conn, entries) -> None:
    """Hand orphaned deferred entries to the Agent for receipt settlement."""
    for row_chat, entry in entries:
        job_id = entry.get('job_id')
        if not job_id:
            continue
        ids = sorted(int(value) for value in (entry.get('ids') or []))
        if not ids:
            continue
        source_id = str(entry.get('source') or '')
        account = str(entry.get('account') or '')
        jobs = conn.execute(
            "SELECT id FROM telegram_intake_jobs WHERE id=%s AND account=%s "
            "AND COALESCE(source_snapshot->>'auto_listen','false')='true' "
            "AND message_ids @> %s::jsonb AND (%s='' OR source_id=%s)",
            (job_id, account, json.dumps(ids), source_id, source_id)).fetchall()
        for job in jobs:
            conn.execute(
                "UPDATE telegram_intake_jobs SET source_snapshot = "
                "COALESCE(source_snapshot, '{}'::jsonb) || '{\"auto_cleanup\": true}'::jsonb "
                "WHERE id=%s", (job['id'],))


def _mark_deferred_for_reset(conn, chat: int, topic: int | None = None) -> None:
    """Hand deferred automatic jobs to cleanup before their entries are cleared."""
    sql = ('SELECT chat_id, deferred FROM telegram_listen_progress '
           'WHERE chat_id = %s AND jsonb_array_length(deferred) > 0')
    params = [int(chat)]
    if topic is not None:
        sql += ' AND topic_id = %s'
        params.append(int(topic))
    entries = []
    for row in conn.execute(sql, tuple(params)).fetchall():
        entries.extend((int(row['chat_id']), entry) for entry in (row.get('deferred') or []))
    if entries:
        mark_deferred_jobs_for_cleanup(conn, entries)


def ensure_listen_account(conn, chat: int, account: str | None) -> bool:
    if not account:
        return False
    _lock_config(conn, chat)
    rows = conn.execute(
        'SELECT source_account FROM telegram_listen_progress WHERE chat_id = %s', (chat,)).fetchall()
    if not rows:
        return False
    if any((row.get('source_account') or '') != account for row in rows):
        reset_listen_state(conn, chat, reset_collect=True, account=account)
        return True
    return False


def _config_marker(conn, chat: int, topic: int):
    group = _get_row(conn, chat, 0)
    row = group if topic == 0 else _get_row(conn, chat, topic)
    return (group.get('revision') if group else None,
            row.get('revision') if row else None)


def _try_listen_lock(conn, chat: int, *, collection: bool = True) -> bool:
    if not conn.execute(
            'SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
            (_listen_key(chat),),
    ).fetchone()['locked']:
        return False
    if collection and not conn.execute(
            'SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,0)) AS locked',
            (collection_key(raw_lock_chat(chat)),),
    ).fetchone()['locked']:
        return False
    return True


def _binding_current(conn, source: Source, fixed_ids: set[str] | None = None) -> bool:
    if fixed_ids is not None and source.id in fixed_ids:
        # Deployment-managed sources are authoritative over any stale web row
        # that reused the same source id before it moved into WVB_SOURCES.
        return True
    row = conn.execute(
        'SELECT kind, peer, account, forum, topic_id FROM console_sources WHERE id=%s',
        (source.id,),
    ).fetchone()
    if row is None:
        return fixed_ids is None
    return (row['kind'] == source.kind and row['peer'] == source.peer
            and row['account'] == source.account and bool(row['forum']) == bool(source.forum)
            and row['topic_id'] == source.topic_id)


def _save_listen(connection, chat: int, topic: int, *, cursor: int, seeded: bool) -> None:
    with connection() as conn, conn.transaction():
        _ensure_row(conn, chat, topic)
        conn.execute(
            'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s, '
            'CASE WHEN catchup_until > 0 AND %s >= catchup_until THEN catchup_latest ELSE 0 END), '
            'listen_seeded = %s, listen_inherited = false, '
            'catchup_until = CASE WHEN %s >= catchup_until THEN 0 ELSE catchup_until END, '
            'catchup_latest = CASE WHEN %s >= catchup_until THEN 0 ELSE catchup_latest END, '
            'listen_checked_at = clock_timestamp(), listen_error = NULL, updated_at = clock_timestamp() '
            'WHERE chat_id = %s AND topic_id = %s',
            (int(cursor), int(cursor), bool(seeded), int(cursor), int(cursor), chat, topic),
        )


def _save_listen_topics(connection, chat: int, cursors: dict[int, int]) -> None:
    if not cursors:
        return
    with connection() as conn, conn.transaction():
        for topic, cursor in sorted(cursors.items()):
            if topic <= 0:
                continue
            _ensure_row(conn, chat, topic)
            conn.execute(
                'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                'listen_seeded = true, listen_inherited = false, '
                'listen_checked_at = clock_timestamp(), listen_error = NULL, '
                'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
                (int(cursor), chat, topic),
            )


def _write_listen_error(conn, source: Source, message: str, topic: int | None) -> None:
    chat = scope_chat(source)
    if topic is None:
        topic = topic_scope(source)
    existing = _get_row(conn, chat, topic) if topic > 0 else None
    _ensure_row(conn, chat, topic)
    if topic > 0 and existing is None:
        group = _get_row(conn, chat, 0)
        if group and group['mode'] == 'on' and group['listen_seeded']:
            conn.execute(
                'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                'listen_seeded = true, listen_inherited = true, updated_at = clock_timestamp() '
                'WHERE chat_id = %s AND topic_id = %s',
                (int(group['listen_cursor'] or 0), chat, topic))
    if is_ordinary_group(source) and source.account:
        conn.execute('UPDATE telegram_listen_progress SET source_account = %s '
                     "WHERE chat_id = %s AND source_account = ''",
                     (source.account, chat))
    conn.execute(
        'UPDATE telegram_listen_progress SET listen_error = %s, '
        'listen_checked_at = clock_timestamp(), updated_at = clock_timestamp() '
        'WHERE chat_id = %s AND topic_id = %s',
        (message[:500], chat, topic),
    )


def record_listen_errors(connection, entries, message: str) -> None:
    """Persist a batch of listen errors using one transaction for this account."""
    if not entries:
        return
    try:
        with connection() as conn, conn.transaction():
            for source, topic in entries:
                _write_listen_error(conn, source, message, topic)
    except Exception:  # noqa: BLE001 - error recording must not stop other topics
        log.exception('Failed to persist listen errors')


def record_listen_error(connection, source: Source, message: str, *, topic: int | None = None) -> None:
    record_listen_errors(connection, [(source, topic)], message)


def listen_interval() -> float:
    raw = os.getenv('WVB_TELEGRAM_LISTEN_INTERVAL_SEC', '30')
    try:
        value = float(raw)
    except ValueError:
        value = 30.0
    return max(5.0, min(value, 3600.0))


def listen_batch() -> int:
    raw = os.getenv('WVB_TELEGRAM_LISTEN_BATCH', str(DEFAULT_BATCH))
    try:
        value = int(raw)
    except ValueError:
        value = DEFAULT_BATCH
    return max(1, min(value, 100))


async def poll_source(connection, tg, source: Source, info: dict, *, batch: int, peers: dict,
                      media=media_for, off_topics: set[int] | None = None,
                      target_topic: int | None = None,
                      fixed_ids: set[str] | None = None) -> int:
    chat = scope_chat(source)
    raw_chat = raw_scope_chat(source)
    configured_topic = topic_scope(source)
    topic = configured_topic if target_topic is None else target_topic
    if configured_topic > 0 and topic != configured_topic:
        raise ValueError('监听话题超出固定来源绑定范围。')
    if topic > 0 and not source.can_have_topics:
        raise ValueError('该来源没有论坛话题。')
    track_topics = topic == 0 and source.can_have_topics
    off_topics = off_topics or set()
    peer = peers.get(source.peer)
    if peer is None:
        peer = await resolve_source(tg, source)
        verify_source_forum(peer, source)
        peers[source.peer] = peer
    else:
        verify_source_forum(peer, source)
    cursor = int(info.get('listenCursor') or 0)
    catchup_until = int(info.get('_catchup_until') or 0)
    seed_id = None
    seed_at = None
    inherited_seed = False
    if not info.get('listenSeeded'):
        with connection() as conn:
            marker = _config_marker(conn, chat, topic)
            seed_row = _get_row(conn, chat, topic) if topic > 0 else _get_row(conn, chat, 0)
            own_seed_at = seed_row.get('listen_seed_at') if seed_row else None
            own_seed_id = seed_row.get('listen_seed_id') if seed_row else None
            seed_at, seed_id = own_seed_at, own_seed_id
            if topic > 0 and (seed_row is None
                              or (seed_at is None and seed_row.get('mode') == 'inherit')):
                group_seed = _get_row(conn, chat, 0)
                if group_seed:
                    if group_seed.get('listen_seed_at') is not None:
                        seed_at = group_seed['listen_seed_at']
                    if seed_id is None and group_seed.get('listen_seed_id') is not None:
                        seed_id = group_seed['listen_seed_id']
            inherited_seed = (
                bool(topic > 0 and seed_row is not None and seed_row.get('listen_inherited')
                     and not seed_row.get('listen_seeded'))
                or (topic > 0 and (seed_at, seed_id) != (own_seed_at, own_seed_id)
                    and (seed_at is not None or seed_id is not None))
            )
        latest = 0
        latest_group = None
        latest_group_min = 0
        latest_topic = topic
        latest_message = None
        kwargs = {'limit': 1}
        if topic > 0:
            kwargs['reply_to'] = topic
        async for message in tg.iter_messages(peer, **kwargs):
            if message is not None:
                latest = int(message.id)
                latest_group = getattr(message, 'grouped_id', None)
                latest_message = message
                break
        if latest_group:
            latest_group_min = latest
            member_kwargs = {'max_id': latest + 1, 'limit': ALBUM_TAIL_LIMIT, 'reverse': False}
            if topic > 0:
                member_kwargs['reply_to'] = topic
            async for member in tg.iter_messages(peer, **member_kwargs):
                if member is None or getattr(member, 'grouped_id', None) != latest_group:
                    break
                latest_group_min = min(latest_group_min, int(member.id))
        computed_seed = latest
        latest_date = getattr(latest_message, 'date', None) if latest_message is not None else None
        seed_second = seed_at.replace(microsecond=0) if seed_at is not None else None
        boundary_group = None
        boundary_message = None
        if seed_id is not None:
            computed_seed = int(seed_id)
            if latest > computed_seed:
                getter = getattr(tg, 'get_messages', None)
                if getter is not None:
                    found = await getter(peer, ids=computed_seed)
                    if isinstance(found, list):
                        found = found[0] if found else None
                    if found is not None and int(getattr(found, 'id', 0) or 0) == computed_seed:
                        boundary_message = found
                        boundary_group = getattr(found, 'grouped_id', None)
        elif seed_second is not None and latest_date is not None and latest_date >= seed_second:
            boundary_kwargs = {'limit': 1, 'offset_date': seed_second}
            if topic > 0:
                boundary_kwargs['reply_to'] = topic
            computed_seed = 0
            async for previous_message in tg.iter_messages(peer, **boundary_kwargs):
                if previous_message is not None:
                    computed_seed = int(previous_message.id)
                    boundary_message = previous_message
                    boundary_group = getattr(previous_message, 'grouped_id', None)
                    break
        with connection() as conn, conn.transaction():
            if not _try_listen_lock(conn, chat, collection=False):
                return 0
            if not _binding_current(conn, source, fixed_ids):
                return 0
            group = _get_row(conn, chat, 0)
            current = group if topic == 0 else _get_row(conn, chat, topic)
            if _config_marker(conn, chat, topic) != marker:
                return 0
            group_on = bool(group and group['mode'] == 'on')
            if topic == 0:
                if not group_on:
                    return 0
            else:
                mode = current['mode'] if current else 'inherit'
                if not (mode == 'on' or (mode == 'inherit' and group_on)):
                    return 0
            if current and current['listen_seeded']:
                return 0
            _ensure_row(conn, chat, topic)
            seed_cursor = computed_seed
            new_catchup = 0
            if topic > 0:
                raced_group = 0
                if current is None and group and group['listen_seeded'] and group['mode'] == 'on':
                    group_cursor = int(group['listen_cursor'] or 0)
                    if group_cursor > latest:
                        # A concurrent group scan advanced past the topic
                        # snapshot while this topic was not ready yet.
                        raced_group = group_cursor
                    else:
                        seed_cursor = group_cursor
                bound = max(latest, raced_group)
                if seed_cursor < bound:
                    new_catchup = bound
            conn.execute(
                'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                'listen_seeded = true, listen_inherited = %s, listen_seed_at = NULL, '
                'catchup_until = CASE WHEN %s >= catchup_until THEN %s '
                'ELSE GREATEST(catchup_until, %s) END, '
                'listen_checked_at = clock_timestamp(), listen_error = NULL, updated_at = clock_timestamp() '
                'WHERE chat_id = %s AND topic_id = %s',
                (seed_cursor, bool(inherited_seed), seed_cursor, new_catchup, new_catchup, chat, topic),
            )
            if topic == 0 and source.can_have_topics:
                conn.execute(
                    'UPDATE telegram_listen_progress SET catchup_until = GREATEST(catchup_until, %s), '
                    "updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id > 0 "
                    "AND listen_seeded AND mode <> 'off' AND listen_cursor < %s",
                    (latest, chat, latest),
                )
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                    "listen_seeded = true, listen_inherited = true, updated_at = clock_timestamp() WHERE chat_id = %s "
                    "AND topic_id > 0 AND NOT listen_seeded AND mode = 'inherit' "
                    'AND (listen_seed_at IS NULL OR listen_seed_at = %s) '
                    'AND (listen_seed_id IS NULL OR listen_seed_id = %s)',
                    (seed_cursor, chat, seed_at, seed_id),
                )
            markers = {}
            if latest_group and latest_group_min <= seed_cursor:
                markers[int(latest_group)] = latest_message
            if boundary_group is not None and latest > seed_cursor:
                markers.setdefault(int(boundary_group), boundary_message)
            for marker_group, marker_message in markers.items():
                seed_scope = ('group' if topic == 0 and source.can_have_topics
                              else 'topic' if topic > 0 else 'chat')
                seed_topic = (int(source_topic(source, marker_message) or 0)
                              if seed_scope == 'group' else latest_topic)
                # A topic that was already listening gets catch-up to `latest`.
                # Its new album must not be mistaken for group-creation history
                # and skipped by the seed marker.
                pending_catchup = False
                if seed_scope == 'group' and seed_topic > 0:
                    target = conn.execute(
                        'SELECT mode, listen_cursor, listen_seeded, catchup_until '
                        'FROM telegram_listen_progress WHERE chat_id = %s AND topic_id = %s',
                        (chat, seed_topic)).fetchone()
                    pending_catchup = bool(
                        target and (
                            target['mode'] == 'on'
                            or (target['mode'] != 'off' and target['listen_seeded']
                                and int(target['listen_cursor'] or 0) < latest
                                and int(target['catchup_until'] or 0) >= latest)))
                if not pending_catchup:
                    _ensure_row(conn, chat, 0)
                    prefix = f'seed:{seed_scope}:{seed_topic}:'
                    state_row = conn.execute(
                        'SELECT tail_album FROM telegram_listen_progress '
                        'WHERE chat_id = %s AND topic_id = 0 FOR UPDATE', (chat,)).fetchone()
                    state = dict((state_row.get('tail_album') if state_row else None) or {})
                    now_ts = time.time()
                    state = {name: value for name, value in state.items()
                             if not name.startswith(prefix)
                             or (isinstance(value, dict)
                                 and int(value.get('cutoff') or 0) >= seed_cursor)}
                    state[f'seed:{seed_scope}:{seed_topic}:{marker_group}'] = {
                        'ids': [], 'ts': now_ts, 'cutoff': latest}
                    conn.execute(
                        'UPDATE telegram_listen_progress SET tail_album = %s::jsonb, '
                        'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = 0',
                        (json.dumps(state), chat),
                    )
        return 0

    messages = []
    tail = None
    last_grouped = None
    kwargs = {'min_id': cursor, 'reverse': True, 'limit': batch + ALBUM_TAIL_LIMIT}
    if catchup_until:
        kwargs['max_id'] = catchup_until + 1
    if topic > 0:
        kwargs['reply_to'] = topic
    exhausted = True
    async for message in tg.iter_messages(peer, **kwargs):
        if message is None or int(message.id) <= cursor:
            continue
        grouped = getattr(message, 'grouped_id', None)
        if len(messages) >= batch:
            if tail is None:
                tail = last_grouped
                if not tail:
                    exhausted = False
                    break
            if grouped != tail or len(messages) >= batch + ALBUM_TAIL_LIMIT:
                exhausted = False
                break
        messages.append(message)
        last_grouped = grouped
    if messages and exhausted and getattr(messages[-1], 'grouped_id', None):
        tail_group = messages[-1].grouped_id
        for _ in range(2):
            await asyncio.sleep(0.5)
            newest = max(int(item.id) for item in messages)
            remaining = ALBUM_TAIL_LIMIT - sum(
                1 for item in messages if getattr(item, 'grouped_id', None) == tail_group)
            if remaining <= 0:
                break
            extra_kwargs = {'min_id': newest, 'reverse': True, 'limit': remaining}
            if topic > 0:
                extra_kwargs['reply_to'] = topic
            extras = []
            async for message in tg.iter_messages(peer, **extra_kwargs):
                if message is None:
                    continue
                if getattr(message, 'grouped_id', None) != tail_group:
                    break
                extras.append(message)
            if not extras:
                break
            messages.extend(extras)
            if len(messages) >= batch + ALBUM_TAIL_LIMIT:
                break
    tail_info = None
    if messages and exhausted and getattr(messages[-1], 'grouped_id', None):
        tail_group = messages[-1].grouped_id
        start = len(messages) - 1
        while start > 0 and getattr(messages[start - 1], 'grouped_id', None) == tail_group:
            start -= 1
        tail_messages = messages[start:]
        tail_topic = source_topic(source, tail_messages[-1]) if track_topics else topic
        tail_topic = int(tail_topic) if tail_topic is not None else 0
        cutoff = int(messages[start - 1].id) if start > 0 else cursor
        scan_scope = 'group' if track_topics else f'topic:{topic}'
        tail_info = (f'{scan_scope}:{tail_topic}:{tail_group}',
                     sorted({int(item.id) for item in tail_messages}), cutoff)
    partial_album = None
    if track_topics and cursor and messages and getattr(messages[0], 'grouped_id', None):
        first_group = messages[0].grouped_id
        async for probe in tg.iter_messages(peer, max_id=cursor + 1, limit=1):
            if probe is not None and getattr(probe, 'grouped_id', None) == first_group:
                partial_album = first_group
            break
    if not messages:
        with connection() as conn, conn.transaction():
            if not _try_listen_lock(conn, chat):
                return 0
            if not _binding_current(conn, source, fixed_ids):
                return 0
            rows = _all_rows(conn, [chat])
            group_row = rows.get((chat, 0))
            group_on = bool(group_row and group_row['mode'] == 'on')
            _hydrate_inherited_topic(conn, rows, chat, topic, group_row)
            current = group_row if track_topics else rows.get((chat, topic))
            if (not current or not current['listen_seeded']
                    or int(current['listen_cursor'] or 0) != cursor):
                return 0
            if catchup_until and int(current.get('catchup_until') or 0) != catchup_until:
                return 0
            if track_topics:
                if not group_on:
                    return 0
            else:
                mode = current['mode']
                if not (mode == 'on' or (mode == 'inherit' and group_on)):
                    return 0
            _ensure_row(conn, chat, topic)
            if catchup_until:
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, catchup_latest), '
                    'listen_seeded = true, catchup_until = 0, catchup_latest = 0, '
                    'listen_checked_at = clock_timestamp(), listen_error = NULL, updated_at = clock_timestamp() '
                    'WHERE chat_id = %s AND topic_id = %s',
                    (chat, topic),
                )
            else:
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_seeded = true, catchup_until = 0, '
                    'catchup_latest = 0, listen_checked_at = clock_timestamp(), listen_error = NULL, '
                    'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
                    (chat, topic),
                )
        return 0

    last_id = max(int(message.id) for message in messages)
    with connection() as conn, conn.transaction():
        if not _try_listen_lock(conn, chat):
            return 0
        if not _binding_current(conn, source, fixed_ids):
            return 0
        rows = _all_rows(conn, [chat])
        group_row = rows.get((chat, 0))
        group_on = bool(group_row and group_row['mode'] == 'on')
        _hydrate_inherited_topic(conn, rows, chat, topic, group_row)
        current = group_row if track_topics else rows.get((chat, topic))
        if (not current or not current['listen_seeded']
                or int(current['listen_cursor'] or 0) != cursor):
            return 0
        if catchup_until and int(current.get('catchup_until') or 0) != catchup_until:
            return 0
        tail_cutoff = None
        if tail_info:
            key, tail_ids, cutoff = tail_info
            _ensure_row(conn, chat, 0)
            state_row = conn.execute(
                'SELECT tail_album FROM telegram_listen_progress '
                'WHERE chat_id = %s AND topic_id = 0 FOR UPDATE', (chat,)).fetchone()
            state = dict((state_row.get('tail_album') if state_row else None) or {})
            now_ts = time.time()
            state = {name: value for name, value in state.items()
                     if name == key or name.startswith('seed:')
                     or (isinstance(value, dict)
                         and float(value.get('ts') or 0) > now_ts - 3600)}
            prior = state.get(key)
            if prior and sorted(int(x) for x in prior.get('ids') or []) == tail_ids:
                state.pop(key, None)
            else:
                state[key] = {'ids': tail_ids, 'ts': now_ts}
                tail_cutoff = cutoff
            conn.execute(
                'UPDATE telegram_listen_progress SET tail_album = %s::jsonb, '
                'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = 0',
                (json.dumps(state), chat),
            )

        def still_enabled(scope: int) -> bool:
            if source.can_have_topics and scope > 0:
                row = rows.get((chat, scope))
                mode = row['mode'] if row else 'inherit'
                return mode == 'on' or (mode == 'inherit' and group_on)
            return group_on

        def topic_ready(scope: int) -> bool:
            row = rows.get((chat, scope))
            return row is None or bool(row['listen_seeded'])

        if track_topics:
            if not group_on:
                return 0
        elif not still_enabled(topic):
            return 0
        topic_cursors = {
            int(t): int(row['listen_cursor'] or 0)
            for (row_chat, t), row in rows.items()
            if row_chat == chat and t > 0 and row['listen_seeded']
        }
        pending_catchups = {
            int(t) for (row_chat, t), row in rows.items()
            if row_chat == chat and t > 0 and row.get('mode') != 'off'
            and int(row.get('catchup_until') or 0) > int(row.get('listen_cursor') or 0)
        }
        seed_skips: set[str] = set()
        skipped_seed: set[str] = set()
        album_row = conn.execute(
            'SELECT tail_album FROM telegram_listen_progress '
            'WHERE chat_id = %s AND topic_id = 0', (chat,)).fetchone()
        if album_row:
            for name, value in dict((album_row.get('tail_album') if album_row else None) or {}).items():
                if not name.startswith('seed:') or not isinstance(value, dict):
                    continue
                seed_skips.add(name)
        units: dict[tuple, list[int]] = {}
        for message in messages:
            mid = int(message.id)
            if tail_cutoff is not None and mid > tail_cutoff:
                continue
            if track_topics:
                actual = source_topic(source, message)
                if (not still_enabled(actual) or not topic_ready(actual)
                        or mid <= topic_cursors.get(actual, 0)
                        or (partial_album is not None and getattr(message, 'grouped_id', None) == partial_album
                            and actual in pending_catchups)):
                    continue
            elif topic > 0 and source.can_have_topics and source_topic(source, message) != topic:
                continue
            item = media(message)
            if item is None or item.kind not in ('video', 'photo'):
                continue
            actual_topic = source_topic(source, message) if track_topics else topic
            grouped = getattr(message, 'grouped_id', None)
            if grouped is not None:
                if track_topics:
                    if (f'seed:group:{actual_topic}:{int(grouped)}' in seed_skips
                            or f'seed:topic:{actual_topic}:{int(grouped)}' in seed_skips):
                        skipped_seed.update(
                            name for name in (f'seed:group:{actual_topic}:{int(grouped)}',
                                              f'seed:topic:{actual_topic}:{int(grouped)}')
                            if name in seed_skips)
                        continue
                elif topic > 0:
                    seed_key = f'seed:topic:{topic}:{int(grouped)}'
                    group_marker = f'seed:group:{topic}:{int(grouped)}'
                    if seed_key in seed_skips or group_marker in seed_skips:
                        skipped_seed.update(name for name in (seed_key, group_marker)
                                            if name in seed_skips)
                        continue
                else:
                    seed_key = f'seed:chat:0:{int(grouped)}'
                    if seed_key in seed_skips:
                        skipped_seed.add(seed_key)
                        continue
            key = (actual_topic, ('album', grouped) if grouped else ('msg', mid))
            units.setdefault(key, []).append(mid)
        ordered_units = sorted(
            ((key[0], sorted(set(ids))) for key, ids in units.items()),
            key=lambda item: item[1][0],
        )
        topic_last_scanned = {}
        for unit_topic, ids in ordered_units:
            if unit_topic > 0 and ids:
                topic_last_scanned[unit_topic] = max(
                    topic_last_scanned.get(unit_topic, 0), max(ids))
        from .jobs import PgTelegramJobs, busy_message_info
        from .jobs import lock_collection_submit
        lock_collection_submit(conn, raw_chat)
        candidate_ids = sorted({int(mid) for ids in units.values() for mid in ids})
        if candidate_ids:
            busy, manual_active = busy_message_info(
                conn, chat, ids=candidate_ids,
                account=source.account if is_ordinary_group(source) else None)
        else:
            busy, manual_active = set(), set()
        existing = set()
        if candidate_ids:
            existing_account = (source.account or '') if is_ordinary_group(source) else ''
            existing = {int(row['source_message_id']) for row in conn.execute(
                'SELECT a.source_message_id FROM intake_assets a '
                'WHERE (a.source_chat_id=%s OR (a.source_conflict AND %s = ANY(a.source_conflict_chats))) '
                'AND NOT a.retired '
                "AND (a.source_account=%s OR (%s <> '' AND a.source_account='user:0') OR a.source_conflict) "
                "AND a.source_message_id=ANY(%s) AND (a.source_account='user:0' OR a.trashed_at IS NOT NULL OR EXISTS ("
                "SELECT 1 FROM intake_receipts r WHERE r.asset_id=a.id AND r.status='sent') OR a.source_conflict)",
                (raw_chat, raw_chat, existing_account, existing_account, candidate_ids)).fetchall()}
        jobs = PgTelegramJobs(conn)
        accepted = 0
        base_time = conn.execute('SELECT clock_timestamp() AS t').fetchone()['t']
        position = 0
        cursor_target = tail_cutoff if tail_cutoff is not None else last_id
        deferred_updates: dict[int, list[dict]] = {}

        def defer_unit(target_topic: int, unit_topic: int, ids: list[int]) -> None:
            _ensure_row(conn, chat, target_topic)
            row = rows.get((chat, target_topic))
            if row is None:
                row = _get_row(conn, chat, target_topic)
                rows[(chat, target_topic)] = row
            if track_topics and not row['listen_seeded']:
                actual_topic_cursor = (topic_last_scanned.get(target_topic)
                                       if target_topic > 0 else None)
                topic_cursor = (actual_topic_cursor if actual_topic_cursor is not None
                                else cursor_target)
                inherited_topic = target_topic > 0 and actual_topic_cursor is None
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                    'listen_seeded = true, listen_inherited = %s, updated_at = clock_timestamp() '
                    'WHERE chat_id = %s AND topic_id = %s',
                    (topic_cursor, inherited_topic, chat, target_topic),
                )
                row['listen_seeded'] = True
                row['listen_cursor'] = max(int(row['listen_cursor'] or 0), topic_cursor)
                row['listen_inherited'] = inherited_topic
            entries = list(row.get('deferred') or [])
            unit_ids = sorted(set(ids))
            group_epoch, topic_epoch = listen_epochs(rows, chat, unit_topic)
            if not any(entry.get('account') == source.account
                       and sorted(int(x) for x in (entry.get('ids') or [])) == unit_ids
                       and int(entry.get('group_epoch') or 0) == group_epoch
                       and int(entry.get('topic_epoch') or 0) == topic_epoch
                       for entry in entries):
                entries.append({'source': source.id, 'account': source.account,
                                'topic': int(unit_topic), 'ids': unit_ids,
                                'group_epoch': group_epoch, 'topic_epoch': topic_epoch})
                row['deferred'] = entries
                deferred_updates[target_topic] = entries

        for unit_topic, ids in ordered_units:
            if source.can_have_topics and unit_topic > 0 and not still_enabled(unit_topic):
                continue
            ids = [message_id for message_id in ids if message_id not in existing]
            if not ids:
                continue
            busy_ids = [message_id for message_id in ids if message_id in busy]
            if busy_ids:
                if any(message_id in manual_active for message_id in busy_ids) or len(busy_ids) < len(ids):
                    target_topic = unit_topic if track_topics and unit_topic > 0 else topic
                    defer_unit(target_topic, unit_topic, ids)
                continue
            ids = sorted(set(ids))
            group_epoch, topic_epoch = listen_epochs(rows, chat, unit_topic)
            jobs.enqueue(source, ids, auto_listen=True, listen_topic=unit_topic,
                         listen_group_epoch=group_epoch, listen_topic_epoch=topic_epoch,
                         created_at=base_time + timedelta(microseconds=position))
            position += 1
            accepted += 1
        for target_topic, entries in deferred_updates.items():
            conn.execute(
                'UPDATE telegram_listen_progress SET deferred = %s::jsonb, updated_at = clock_timestamp() '
                'WHERE chat_id = %s AND topic_id = %s',
                (json.dumps(entries), chat, target_topic),
            )
        if track_topics:
            per_topic_last: dict[int, int] = {}
            for message in messages:
                mid = int(message.id)
                if mid > cursor_target:
                    continue
                actual = source_topic(source, message)
                if (not still_enabled(actual) or not topic_ready(actual)
                        or mid <= topic_cursors.get(actual, 0)
                        or (partial_album is not None and getattr(message, 'grouped_id', None) == partial_album
                            and actual in pending_catchups)):
                    continue
                per_topic_last[actual] = max(per_topic_last.get(actual, 0), mid)
            for unit_topic, cursor_value in per_topic_last.items():
                if not still_enabled(unit_topic):
                    continue
                _ensure_row(conn, chat, unit_topic)
                if unit_topic in pending_catchups:
                    conn.execute(
                        'UPDATE telegram_listen_progress SET catchup_latest = GREATEST(catchup_latest, %s), '
                        'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
                        (int(cursor_value), chat, unit_topic),
                    )
                    continue
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s), '
                    'listen_seeded = true, listen_inherited = false, '
                    'listen_checked_at = clock_timestamp(), listen_error = NULL, '
                    'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
                    (int(cursor_value), chat, unit_topic),
                )
        _ensure_row(conn, chat, topic)
        conn.execute(
            'UPDATE telegram_listen_progress SET listen_cursor = GREATEST(listen_cursor, %s, '
            'CASE WHEN catchup_until > 0 AND GREATEST(listen_cursor, %s) >= catchup_until '
            'THEN catchup_latest ELSE 0 END), '
            'listen_seeded = true, listen_inherited = false, '
            'catchup_until = CASE WHEN GREATEST(listen_cursor, %s) >= catchup_until THEN 0 ELSE catchup_until END, '
            'catchup_latest = CASE WHEN GREATEST(listen_cursor, %s) >= catchup_until THEN 0 ELSE catchup_latest END, '
            'listen_checked_at = clock_timestamp(), listen_error = NULL, updated_at = clock_timestamp() '
            'WHERE chat_id = %s AND topic_id = %s',
            (cursor_target, cursor_target, cursor_target, cursor_target, chat, topic),
        )
        if seed_skips:
            _ensure_row(conn, chat, 0)
            album_row = conn.execute(
                'SELECT tail_album FROM telegram_listen_progress '
                'WHERE chat_id = %s AND topic_id = 0 FOR UPDATE', (chat,)).fetchone()
            state = dict((album_row.get('tail_album') if album_row else None) or {})
            changed = False
            prefix = ('seed:group:' if track_topics else
                      f'seed:topic:{topic}:' if topic > 0 else 'seed:chat:')
            for name, value in list(state.items()):
                if not name.startswith('seed:') or not isinstance(value, dict):
                    continue
                cutoff = int(value.get('cutoff') or 0)
                if name in skipped_seed:
                    if cutoff < cursor_target:
                        state[name] = {**value, 'cutoff': cursor_target}
                        changed = True
                elif name.startswith(prefix) and cutoff < cursor_target:
                    state.pop(name, None)
                    changed = True
            if changed:
                conn.execute(
                    'UPDATE telegram_listen_progress SET tail_album = %s::jsonb, '
                    'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = 0',
                    (json.dumps(state), chat),
                )
    return 1 if accepted else 0


def flush_deferred(connection, account: str, registry: SourceRegistry, *, chats: set[int] | None = None) -> int:
    sources = [source for source in registry.all()
               if source.account == account and user_id(source.account) and source.kind in ('channel', 'group')]
    if not sources:
        return 0
    by_chat: dict[int, list[Source]] = {}
    for source in sources:
        by_chat.setdefault(scope_chat(source), []).append(source)
    if chats is not None:
        by_chat = {chat: values for chat, values in by_chat.items() if chat in chats}
        if not by_chat:
            return 0
    from .jobs import PgTelegramJobs, busy_message_info
    fixed_ids = {source.id for source in registry.fixed}
    total = 0
    for chat, chat_sources in by_chat.items():
        with connection() as conn, conn.transaction():
            if not _try_listen_lock(conn, chat):
                continue
            all_sources = [source for source in registry.all()
                           if scope_chat(source) == chat and user_id(source.account)]
            rows_db = conn.execute(
                'SELECT id,kind,name,peer,account,forum,topic_id,topic_name FROM console_sources '
                'WHERE peer = ANY(%s)',
                (sorted({source.peer for source in all_sources}),),
            ).fetchall()
            by_id = {row['id']: row for row in rows_db}

            def effective(source: Source) -> Source:
                if source.id in fixed_ids:
                    return source
                row = by_id.get(source.id)
                if row is None:
                    return source
                return Source(row['id'], row['kind'], row['name'], row['peer'], row['account'], row['forum'],
                              allow_copy_media=source.allow_copy_media,
                              topic_id=row['topic_id'], topic_name=row['topic_name'])

            effective_sources = [effective(source) for source in all_sources]
            chat_sources = [source for source in effective_sources if source.account == account]
            if not chat_sources:
                continue
            if any(source.can_have_topics for source in effective_sources):
                chat_sources = [source for source in chat_sources if source.can_have_topics]
                if not chat_sources:
                    continue
            chat_ordinary = any(is_ordinary_group(source) for source in effective_sources)
            raw_chat = raw_chat_id(int(chat_sources[0].peer))
            owner_sessions = {row['account_key'] for row in conn.execute(
                "SELECT account_key FROM account_sessions WHERE kind='user'").fetchall()}

            def accepts(entry: dict) -> bool:
                return deferred_account_accepts(
                    entry, account=account, chat_ordinary=chat_ordinary,
                    effective_sources=effective_sources, owner_sessions=owner_sessions)

            from .jobs import lock_collection_submit
            lock_collection_submit(conn, raw_chat)
            rows = _all_rows(conn, [chat])
            if not any(row.get('deferred') for row in rows.values()):
                continue
            group_row = rows.get((chat, 0))
            group_on = bool(group_row and group_row['mode'] == 'on')

            def enabled(topic: int) -> bool:
                if topic <= 0:
                    return group_on
                row = rows.get((chat, topic))
                mode = row['mode'] if row else 'inherit'
                return mode == 'on' or (mode == 'inherit' and group_on)

            deferred_ids = []
            for (row_chat, _), row in rows.items():
                if row_chat != chat:
                    continue
                for entry in row.get('deferred') or []:
                    if accepts(entry) and entry_listen_current(rows, chat, entry):
                        deferred_ids.extend(int(x) for x in entry.get('ids') or [])
            busy, _ = (busy_message_info(conn, chat, ids=deferred_ids,
                                         account=account if chat_ordinary else None)
                       if deferred_ids else (set(), set()))
            existing = set()
            if deferred_ids:
                deferred_account = account if chat_ordinary else ''
                existing = {int(row['source_message_id']) for row in conn.execute(
                    'SELECT a.source_message_id FROM intake_assets a '
                    'WHERE (a.source_chat_id=%s OR (a.source_conflict AND %s = ANY(a.source_conflict_chats))) '
                    'AND NOT a.retired '
                    "AND (a.source_account=%s OR (%s <> '' AND a.source_account='user:0') OR a.source_conflict) "
                    "AND a.source_message_id=ANY(%s) AND (a.source_account='user:0' OR a.trashed_at IS NOT NULL OR EXISTS ("
                    "SELECT 1 FROM intake_receipts r WHERE r.asset_id=a.id AND r.status='sent') OR a.source_conflict)",
                    (raw_chat, raw_chat, deferred_account, deferred_account, deferred_ids)).fetchall()}
            jobs = PgTelegramJobs(conn)
            base_time = None
            position = 0
            removed_entries = []
            for (row_chat, row_topic), row in sorted(rows.items()):
                if row_chat != chat or not row.get('deferred'):
                    continue
                remaining = []
                changed = False
                for entry in row['deferred']:
                    not_before = entry.get('not_before')
                    if not_before is not None:
                        try:
                            if float(not_before) > time.time():
                                remaining.append(entry)
                                continue
                        except (TypeError, ValueError):
                            pass
                    if chat_ordinary and (entry.get('account') not in (None, account)
                                          or int(entry.get('topic') or 0) > 0):
                        changed = True
                        removed_entries.append(entry)
                        continue
                    if not accepts(entry):
                        remaining.append(entry)
                        continue
                    if not entry_listen_current(rows, chat, entry):
                        changed = True
                        removed_entries.append(entry)
                        continue
                    original_ids = [int(x) for x in entry.get('ids') or []]
                    if not original_ids:
                        changed = True
                        continue
                    ids = [message_id for message_id in original_ids if message_id not in existing]
                    if not ids:
                        changed = True
                        continue
                    if any(message_id in busy for message_id in ids):
                        if ids != original_ids:
                            remaining.append({**entry, 'ids': ids})
                            changed = True
                        else:
                            remaining.append(entry)
                        continue
                    topic = int(entry.get('topic') or 0)
                    if not enabled(topic):
                        remaining.append(entry)
                        continue
                    source = next((item for item in chat_sources if item.id == entry.get('source')), None)
                    if source is None:
                        wide = next((item for item in chat_sources if topic_scope(item) == 0), None)
                        source = next((item for item in chat_sources if topic > 0 and topic_scope(item) == topic),
                                      None) or wide
                    if source is not None and source.can_have_topics and topic == 0:
                        # A group-wide deferral predates a non-forum -> forum
                        # conversion; its messages must be re-read per topic.
                        changed = True
                        removed_entries.append(entry)
                        mark_deferred_jobs_for_cleanup(conn, [(chat, entry)])
                        continue
                    if (source is None or (topic > 0 and not source.can_have_topics)
                            or (source.can_have_topics and topic > 0 and topic_scope(source) not in (0, topic))):
                        remaining.append(entry)
                        continue
                    if base_time is None:
                        base_time = conn.execute('SELECT clock_timestamp() AS t').fetchone()['t']
                    group_epoch, topic_epoch = listen_epochs(rows, chat, topic)
                    jobs.enqueue(source, ids, auto_listen=True, listen_topic=topic,
                                 listen_group_epoch=group_epoch, listen_topic_epoch=topic_epoch,
                                 created_at=base_time + timedelta(microseconds=position))
                    position += 1
                    total += 1
                    busy.update(ids)
                    changed = True
                if changed:
                    row['deferred'] = remaining
                    conn.execute(
                        'UPDATE telegram_listen_progress SET deferred=%s::jsonb, updated_at=clock_timestamp() '
                        'WHERE chat_id=%s AND topic_id=%s',
                        (json.dumps(remaining), chat, row_topic),
                    )
            if removed_entries:
                kept_ids = {
                    (chat, str(entry.get('account') or ''), int(message_id))
                    for row in rows.values()
                    for entry in (row.get('deferred') or [])
                    for message_id in (entry.get('ids') or [])
                }
                settle_cancelled_deferred(
                    conn, [(chat, entry) for entry in removed_entries], kept_ids=kept_ids)
    return total


async def poll_account(connection, account: str, registry: SourceRegistry, *, relay: int | None = None, stop=None,
                       batch: int | None = None, open_user=authorized_user, media=media_for) -> int:
    relay_chat = raw_chat_id(int(relay)) if relay is not None else None
    sources = [source for source in registry.all()
               if source.account == account and user_id(source.account) and source.kind in ('channel', 'group')
               and (relay_chat is None or scope_chat(source) != relay_chat)]
    if not sources:
        return 0
    if flood_wait_remaining(account, db=connection) > 0:
        return 0
    by_chat: dict[int, list[Source]] = {}
    for source in sources:
        by_chat.setdefault(scope_chat(source), []).append(source)
    tasks: list[tuple[Source, dict, int, set[int]]] = []
    with connection() as conn, conn.transaction():
        candidates = {int(row['chat_id']) for row in conn.execute(
            'SELECT DISTINCT chat_id FROM telegram_listen_progress '
            "WHERE chat_id = ANY(%s) AND (mode = 'on' OR jsonb_array_length(deferred) > 0)",
            (sorted(by_chat),)).fetchall()}
        by_chat = {chat: values for chat, values in by_chat.items() if chat in candidates}
        if not by_chat:
            return 0
        valid_by_chat: dict[int, list[Source]] = {}
        valid_sources: list[Source] = []
        fixed_ids = {source.id for source in registry.fixed}
        for chat, chat_sources in sorted(by_chat.items()):
            if not _try_lock_config(conn, chat):
                continue
            filtered = []
            for source in chat_sources:
                if not _binding_current(conn, source, fixed_ids):
                    continue
                if is_ordinary_group(source):
                    ensure_listen_account(conn, chat, source.account)
                filtered.append(source)
            if not filtered:
                continue
            valid_by_chat[chat] = filtered
            valid_sources.extend(filtered)
        by_chat = valid_by_chat
        sources = valid_sources
        if not by_chat:
            return 0
        rows = _all_rows(conn, sorted(by_chat))
        all_sources = [source for source in registry.all() if user_id(source.account)]
        db_rows = conn.execute(
            'SELECT id,kind,name,peer,account,forum,topic_id,topic_name FROM console_sources').fetchall()
        by_id = {row['id']: row for row in db_rows}

        def effective(source: Source) -> Source:
            if source.id in fixed_ids:
                return source
            row = by_id.get(source.id)
            if row is None:
                return source
            return Source(row['id'], row['kind'], row['name'], row['peer'], row['account'], row['forum'],
                          allow_copy_media=source.allow_copy_media,
                          topic_id=row['topic_id'], topic_name=row['topic_name'])

        effective_by_chat: dict[int, list[Source]] = {}
        for source in all_sources:
            effective_by_chat.setdefault(scope_chat(source), []).append(effective(source))
        owner_sessions = {row['account_key'] for row in conn.execute(
            "SELECT account_key FROM account_sessions WHERE kind='user'").fetchall()}
        removed_entries = []
        for (row_chat, row_topic), row in list(rows.items()):
            entries = row.get('deferred') or []
            if not entries:
                continue
            kept = [entry for entry in entries if entry_listen_current(rows, row_chat, entry)]
            if len(kept) != len(entries):
                row['deferred'] = kept
                removed_entries.extend((row_chat, entry) for entry in entries if entry not in kept)
                conn.execute(
                    'UPDATE telegram_listen_progress SET deferred=%s::jsonb, updated_at=clock_timestamp() '
                    'WHERE chat_id=%s AND topic_id=%s',
                    (json.dumps(kept), row_chat, row_topic),
                )
        if removed_entries:
            kept_ids = {
                (row_chat, str(entry.get('account') or ''), int(message_id))
                for (row_chat, _), row in rows.items()
                for entry in (row.get('deferred') or [])
                for message_id in (entry.get('ids') or [])
            }
            settle_cancelled_deferred(conn, removed_entries, kept_ids=kept_ids)

        def actionable_deferred(chat: int) -> bool:
            chat_sources_all = effective_by_chat.get(chat, [])
            chat_ordinary = any(is_ordinary_group(source) for source in chat_sources_all)
            for (row_chat, _), row in rows.items():
                if row_chat == chat:
                    for entry in row.get('deferred') or []:
                        if (entry_listen_current(rows, chat, entry)
                                and deferred_account_accepts(
                                    entry, account=account, chat_ordinary=chat_ordinary,
                                    effective_sources=chat_sources_all, owner_sessions=owner_sessions)):
                            return True
            return False

        deferred_chats = {chat for chat in by_chat if actionable_deferred(chat)}
        for chat, chat_sources in by_chat.items():
            group_row = rows.get((chat, 0))
            group_on = bool(group_row and group_row['mode'] == 'on')
            forum = any(source.can_have_topics for source in chat_sources)
            if forum:
                chat_sources = [source for source in chat_sources if source.can_have_topics]
                if not chat_sources:
                    continue
            wide = next((source for source in chat_sources if topic_scope(source) == 0), None)
            if not forum:
                if group_on and wide is not None:
                    tasks.append((wide, progress_for_scope(conn, chat, 0), 0, set()))
                continue
            off_topics = {topic for (row_chat, topic), row in rows.items()
                          if row_chat == chat and topic > 0 and row['mode'] == 'off'}
            if group_on:
                if wide is not None:
                    group_info = progress_for_scope(conn, chat, 0)
                    group_ready = bool(group_row and group_row.get('listen_seeded'))
                    catchups = []
                    for (row_chat, topic), row in sorted(rows.items()):
                        if (row_chat != chat or topic <= 0 or not row['listen_seeded']
                                or row['mode'] == 'off'):
                            continue
                        until = int(row.get('catchup_until') or 0)
                        if until <= int(row['listen_cursor'] or 0):
                            continue
                        match = next((source for source in chat_sources if topic_scope(source) == topic), None)
                        catchup = progress_for_scope(conn, chat, topic)
                        catchup['_catchup_until'] = until
                        catchups.append((match or wide, catchup, topic, set()))
                    tasks.append((wide, group_info, 0, off_topics))
                    if group_ready:
                        seeds = []
                        for (row_chat, topic), row in sorted(rows.items()):
                            if (row_chat != chat or topic <= 0 or row['listen_seeded']
                                    or row['mode'] == 'off'
                                    or not (row['mode'] == 'on' or (row['mode'] == 'inherit' and group_on))):
                                continue
                            match = next((source for source in chat_sources if topic_scope(source) == topic), None)
                            seeds.append((match or wide, progress_for_scope(conn, chat, topic), topic, set()))
                        tasks.extend(seeds)
                    # Catch-up tasks are capped at their saved boundary and retry
                    # independently; the group scan continues for newer messages.
                    tasks.extend(catchups)
                else:
                    for source in chat_sources:
                        target = topic_scope(source)
                        if target <= 0:
                            continue
                        row = rows.get((chat, target))
                        if row and row['mode'] == 'off':
                            continue
                        tasks.append((source, progress_for_scope(conn, chat, target), target, set()))
                continue
            overrides = sorted({topic for (row_chat, topic), row in rows.items()
                                if row_chat == chat and topic > 0 and row['mode'] == 'on'})
            for topic in overrides:
                match = next((source for source in chat_sources if topic_scope(source) == topic), None)
                if match is not None:
                    tasks.append((match, progress_for_scope(conn, chat, topic), topic, set()))
                elif wide is not None:
                    tasks.append((wide, progress_for_scope(conn, chat, topic), topic, set()))
    if not tasks and not deferred_chats:
        return 0
    enqueued = 0
    limit = listen_batch() if batch is None else max(1, int(batch))
    from .jobs import renew_claimable
    cursor = _poll_cursors.get(account, 0) % len(tasks) if tasks else 0
    ordered_tasks = (tasks[cursor:] + tasks[:cursor]) if tasks else []
    processed = 0

    async def report_error(message: str) -> None:
        entries = []
        seen = set()
        if tasks:
            for source, _, target_topic, _ in tasks:
                key = (source.id, target_topic)
                if key not in seen:
                    seen.add(key)
                    entries.append((source, target_topic))
        else:
            for source in sources:
                target = topic_scope(source)
                key = (source.id, target)
                if key not in seen:
                    seen.add(key)
                    entries.append((source, target))
        if entries:
            await asyncio.to_thread(record_listen_errors, connection, entries, message)

    try:
        async with open_user(connection, account) as tg:
            with connection() as conn:
                renew_claimable(conn, [account])
            deadline = time.monotonic() + 45
            if deferred_chats:
                enqueued += flush_deferred(connection, account, registry, chats=deferred_chats)
            if not tasks:
                return enqueued
            peers = {}
            for source, info, target_topic, off_topics in ordered_tasks:
                if stop is not None and stop.is_set():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                processed += 1
                try:
                    async with asyncio.timeout(min(remaining, 15.0)):
                        enqueued += await poll_source(connection, tg, source, info, batch=limit, peers=peers,
                                                      media=media, off_topics=off_topics,
                                                      target_topic=target_topic, fixed_ids=fixed_ids)
                except TimeoutError:
                    await asyncio.to_thread(record_listen_error, connection, source,
                                            'Telegram 监听读取超时。', topic=target_topic)
                    if remaining <= 15.0:
                        processed -= 1
                        break
                except (SourceDenied, *SOURCE_READ_DENIED):
                    await asyncio.to_thread(record_listen_error, connection, source,
                                            '当前账号没有读取该来源的权限。', topic=target_topic)
                except errors.FloodWaitError as exc:
                    await asyncio.to_thread(record_flood_wait, account, exc.seconds, db=connection)
                    await asyncio.to_thread(record_listen_error, connection, source,
                                            f'Telegram 限流，请等待 {exc.seconds} 秒。',
                                            topic=target_topic)
                    _poll_cursors[account] = (cursor + processed) % len(tasks)
                    return enqueued
                except (errors.RPCError, OSError, ValueError) as exc:
                    await asyncio.to_thread(record_listen_error, connection, source,
                                            f'{type(exc).__name__}: {exc}', topic=target_topic)
    except errors.FloodWaitError as exc:
        await asyncio.to_thread(record_flood_wait, account, exc.seconds, db=connection)
        await report_error(f'Telegram 限流，请等待 {exc.seconds} 秒。')
        return enqueued
    except (AccountBusy, AccountUnavailable) as exc:
        await report_error(str(exc))
        return enqueued
    except (errors.RPCError, TimeoutError, OSError) as exc:
        await report_error(f'{type(exc).__name__}: {exc}')
        return enqueued
    if tasks:
        _poll_cursors[account] = (cursor + processed) % len(tasks)
    return enqueued


class GroupListenBody(BaseModel):
    peer: str
    enabled: bool
    account: str | None = None


class TopicListenBody(BaseModel):
    peer: str
    topic: int = Field(ge=1, le=MAX_MESSAGE_ID)
    mode: Mode
    account: str | None = None


class FollowGroupBody(BaseModel):
    peer: str
    account: str | None = None


def listen_router(db, registry: SourceRegistry, authorize, open_user=authorized_user):
    router = APIRouter(prefix='/api/telegram/listen')

    def known_chat(peer: str, *, forum: bool = False, topic: int | None = None) -> int:
        parse_peer(peer)
        try:
            value = int(peer)
        except (TypeError, ValueError):
            raise HTTPException(422, '来源群组标识无效。') from None
        sources = [source for source in registry.all() if int(source.peer) == value]
        if not sources and value > 0:
            sources = [source for source in registry.all()
                       if raw_scope_chat(source) == value and not is_ordinary_group(source)]
        if not sources:
            raise HTTPException(404, '没有这个已配置来源。')
        scope_ids = {scope_chat(source) for source in sources}
        if len(scope_ids) != 1:
            raise HTTPException(409, '来源标识存在歧义，请重新读取来源后重试。')
        chat = next(iter(scope_ids))
        if chat == current_relay_chat():
            raise HTTPException(422, '中转频道不能作为监听来源。')
        if forum and not any(source.can_have_topics for source in sources):
            raise HTTPException(422, '该来源没有论坛话题，不能单独设置话题监听。')
        if topic is not None and not any(topic_scope(source) in (0, topic) for source in sources):
            raise HTTPException(422, '该话题没有已配置的固定来源，不能单独设置监听。')
        return chat

    def chat_account(chat: int) -> str:
        ordinary = next((source for source in registry.all()
                         if scope_chat(source) == chat and is_ordinary_group(source)), None)
        return ordinary.account if ordinary is not None and ordinary.account else ''

    async def latest_seed(chat: int, topic: int, account: str | None) -> int | None:
        candidates = [source for source in registry.all()
                      if scope_chat(source) == chat and source.account == account and user_id(source.account)]
        source = next((item for item in candidates
                       if topic == 0 or topic_scope(item) in (0, topic)), None)
        if source is None:
            return None
        return await latest_message_id(db, source, topic, open_user=open_user)

    def require_binding(conn, chat: int, account: str | None = None, topic: int | None = None) -> None:
        _lock_config(conn, chat)
        sources = [source for source in registry.all() if scope_chat(source) == chat]
        fixed_ids = {source.id for source in registry.fixed}
        ordinary = next((source for source in sources if is_ordinary_group(source)), None)
        if ordinary is not None:
            if (not account or account != ordinary.account
                    or not _binding_current(conn, ordinary, fixed_ids)):
                raise HTTPException(409, '来源绑定已变化，请重新读取来源后重试。')
            ensure_listen_account(conn, chat, ordinary.account)
            return

        def current(source: Source) -> bool:
            if source.id in fixed_ids:
                return True
            row = conn.execute(
                'SELECT kind, peer, account, forum, topic_id FROM console_sources WHERE id=%s',
                (source.id,)).fetchone()
            if row is None:
                return False
            return (row['kind'] == source.kind and row['peer'] == source.peer
                    and row['account'] == source.account
                    and bool(row['forum']) == bool(source.forum)
                    and row['topic_id'] == source.topic_id)

        def covers(source: Source) -> bool:
            if topic is None or source.topic_id in (None, '', 'all'):
                return True
            return topic is not None and str(source.topic_id) == str(topic)

        if not account or not any(source.account == account and covers(source) and current(source)
                                  for source in sources):
            raise HTTPException(409, '来源绑定已变化，请重新读取来源后重试。')

    def progress_signature(conn, chat: int):
        return tuple(
            (int(row['topic_id']), row['mode'], int(row['revision']), int(row['listen_epoch']))
            for row in conn.execute(
                'SELECT topic_id, mode, revision, listen_epoch FROM telegram_listen_progress '
                'WHERE chat_id = %s ORDER BY topic_id', (chat,)).fetchall()
        )

    @router.get('/overview')
    def overview(request: Request):
        authorize(request)
        relay_chat = current_relay_chat()
        sources = [source for source in registry.all()
                   if relay_chat is None or scope_chat(source) != relay_chat]
        ordinary_by_chat: dict[int, Source] = {}
        for source in sources:
            chat = scope_chat(source)
            if chat not in ordinary_by_chat and is_ordinary_group(source):
                ordinary_by_chat[chat] = source
        chats = sorted({scope_chat(source) for source in sources})
        fixed_ids = {source.id for source in registry.fixed}
        with db() as conn, conn.transaction():
            for chat in chats:
                ordinary = ordinary_by_chat.get(chat)
                account = ordinary.account if ordinary is not None and ordinary.account else ''
                if account:
                    _lock_config(conn, chat)
                    if ordinary is not None and _binding_current(conn, ordinary, fixed_ids):
                        ensure_listen_account(conn, chat, account)
            rows = _progress_summary_rows(conn, chats)
            summary = _summarize_sources(sources, rows)
            chat_summary = {str(chat): {'groupListen': False, 'overrides': 0} for chat in chats}
            for (row_chat, topic), row in rows.items():
                entry = chat_summary.get(str(row_chat))
                if entry is None:
                    continue
                if topic == 0 and row['mode'] == 'on':
                    entry['groupListen'] = True
                elif topic > 0 and row['mode'] in ('on', 'off'):
                    entry['overrides'] += 1
            return {'sources': summary, 'chats': chat_summary}

    @router.get('/progress')
    def progress(request: Request, source: str, topic: int | None = Query(default=None, ge=1, le=MAX_MESSAGE_ID)):
        authorize(request)
        configured = registry.get(source)
        if configured is None:
            raise HTTPException(404, '没有这个已配置来源。')
        if scope_chat(configured) == current_relay_chat():
            raise HTTPException(422, '中转频道不能作为监听来源。')
        if topic is not None and not configured.can_have_topics:
            raise HTTPException(422, '该来源没有论坛话题。')
        bound = str(configured.topic_id) if configured.topic_id not in (None, '', 'all') else None
        if bound and topic is not None and str(topic) != bound:
            raise HTTPException(422, '话题与当前来源绑定不符，请重新选择来源。')
        scope = topic if topic is not None else topic_scope(configured)
        with db() as conn, conn.transaction():
            if is_ordinary_group(configured):
                _lock_config(conn, scope_chat(configured))
                fixed_ids = {source.id for source in registry.fixed}
                if _binding_current(conn, configured, fixed_ids):
                    ensure_listen_account(conn, scope_chat(configured), configured.account)
            return progress_for_scope(conn, scope_chat(configured), scope)

    @router.get('/topics')
    def topic_progress(request: Request, source: str):
        authorize(request)
        configured = registry.get(source)
        if configured is None:
            raise HTTPException(404, '没有这个已配置来源。')
        chat = scope_chat(configured)
        if chat == current_relay_chat():
            raise HTTPException(422, '中转频道不能作为监听来源。')
        with db() as conn, conn.transaction():
            if is_ordinary_group(configured):
                _lock_config(conn, chat)
                fixed_ids = {source.id for source in registry.fixed}
                if _binding_current(conn, configured, fixed_ids):
                    ensure_listen_account(conn, chat, configured.account)
            rows = _all_rows(conn, [chat])
            group_row = rows.get((chat, 0))
            group = _format(chat, 0, group_row, group_row)
            if not configured.can_have_topics:
                return {'chat': str(chat), 'group': group, 'topics': {}}
            return {'chat': str(chat), 'group': group,
                    'topics': {str(topic): _format(chat, topic, row, group_row)
                               for (row_chat, topic), row in sorted(rows.items())
                               if row_chat == chat and topic > 0}}

    @router.put('/group')
    async def update_group(request: Request, body: GroupListenBody):
        authorize(request)
        chat = known_chat(body.peer)
        with db() as conn, conn.transaction():
            _lock_config(conn, chat)
            previous = _get_row(conn, chat, 0)
            rows = _all_rows(conn, [chat])
            sessions = {row['account_key'] for row in conn.execute(
                "SELECT account_key FROM account_sessions WHERE kind='user'").fetchall()}
            signature = progress_signature(conn, chat)
        turning_on = body.enabled and not (previous and previous['mode'] == 'on')
        seed_id = None
        topic_seed_ids = None
        if turning_on:
            try:
                async with asyncio.timeout(20):
                    all_sources = [source for source in registry.all()
                                   if scope_chat(source) == chat and user_id(source.account)]
                    active_sources = [source for source in all_sources if source.account in sessions]
                    if not active_sources:
                        raise HTTPException(409, '来源绑定的账号尚未登录，请先登录后再开启全局监听。')
                    forum_chat = any(source.can_have_topics for source in all_sources)
                    wide = next((source for source in active_sources
                                 if topic_scope(source) == 0
                                 and (source.can_have_topics or not forum_chat)), None)
                    if wide is not None:
                        seed_id = await latest_seed(chat, 0, wide.account)
                    else:
                        by_account = {}
                        for topic in sorted({topic_scope(source) for source in all_sources
                                             if topic_scope(source) > 0}):
                            row = rows.get((chat, topic))
                            if row and row['mode'] in ('off', 'on'):
                                continue
                            source = next((item for item in active_sources if topic_scope(item) == topic), None)
                            if source is None:
                                raise HTTPException(409, '受影响话题的绑定账号未登录，请先登录后再开启全局监听。')
                            by_account.setdefault(source.account, (source, []))[1].append(topic)
                        topic_seed_ids = {}
                        for _, (source, topics) in by_account.items():
                            values = await latest_topic_ids(db, source, topics, open_user=open_user)
                            topic_seed_ids.update(values)
            except TimeoutError:
                raise HTTPException(504, '读取监听起始边界超时，请稍后重新读取监听状态。') from None
        with db() as conn, conn.transaction():
            _lock_config(conn, chat)
            if progress_signature(conn, chat) != signature:
                raise HTTPException(409, '监听配置已变化，请重新读取后再试。')
            require_binding(conn, chat, body.account)
            set_group_enabled(conn, chat, body.enabled, account=chat_account(chat), seed_id=seed_id,
                              topic_seed_ids=topic_seed_ids)
            return progress_for_scope(conn, chat, 0)

    @router.put('/topic')
    async def update_topic(request: Request, body: TopicListenBody):
        authorize(request)
        chat = known_chat(body.peer, forum=True, topic=body.topic)
        with db() as conn, conn.transaction():
            _lock_config(conn, chat)
            group = _get_row(conn, chat, 0)
            previous = _get_row(conn, chat, body.topic)
            signature = progress_signature(conn, chat)
        group_on = bool(group and group['mode'] == 'on')
        previous_mode = previous['mode'] if previous else 'inherit'
        was_effective = previous_mode == 'on' or (previous_mode == 'inherit' and group_on)
        now_effective = body.mode == 'on' or (body.mode == 'inherit' and group_on)
        seed_id = None
        if now_effective and not was_effective:
            try:
                async with asyncio.timeout(20):
                    seed_id = await latest_seed(chat, body.topic, body.account)
            except TimeoutError:
                raise HTTPException(504, '读取监听起始边界超时，请稍后重新读取监听状态。') from None
        with db() as conn, conn.transaction():
            _lock_config(conn, chat)
            if progress_signature(conn, chat) != signature:
                raise HTTPException(409, '监听配置已变化，请重新读取后再试。')
            require_binding(conn, chat, body.account, body.topic)
            set_topic_mode(conn, chat, body.topic, body.mode, account=chat_account(chat), seed_id=seed_id)
            return progress_for_scope(conn, chat, body.topic)

    @router.post('/follow-group')
    async def follow(request: Request, body: FollowGroupBody):
        authorize(request)
        chat = known_chat(body.peer)
        with db() as conn, conn.transaction():
            _lock_config(conn, chat)
            group = _get_row(conn, chat, 0)
            rows = _all_rows(conn, [chat])
            signature = progress_signature(conn, chat)
        group_on = bool(group and group['mode'] == 'on')
        off_topics = sorted(topic for (row_chat, topic), row in rows.items()
                            if row_chat == chat and topic > 0 and row['mode'] == 'off')
        seed_id = None
        topic_seed_ids = None
        if group_on and off_topics:
            try:
                async with asyncio.timeout(20):
                    fixed_ids = {source.id for source in registry.fixed}
                    with db() as conn:
                        all_sources = [source for source in registry.all()
                                       if scope_chat(source) == chat and user_id(source.account)
                                       and _binding_current(conn, source, fixed_ids)]
                    own_sources = [source for source in all_sources
                                   if source.account == body.account]
                    wide = next((source for source in own_sources if topic_scope(source) == 0), None)
                    if wide is None:
                        wide = next((source for source in all_sources if topic_scope(source) == 0), None)
                    if wide is not None:
                        seed_id = await latest_seed(chat, 0, wide.account)
                    else:
                        topic_seed_ids = {}
                        by_account = {}
                        for topic in off_topics:
                            match = next((source for source in own_sources
                                          if topic_scope(source) == topic), None)
                            if match is None:
                                match = next((source for source in all_sources
                                              if topic_scope(source) == topic), None)
                            if match is not None:
                                by_account.setdefault(match.account, (match, []))[1].append(topic)
                        for _, (match, topics) in by_account.items():
                            values = await latest_topic_ids(db, match, topics, open_user=open_user)
                            topic_seed_ids.update(values)
            except TimeoutError:
                raise HTTPException(504, '读取监听起始边界超时，请稍后重新读取监听状态。') from None
        with db() as conn, conn.transaction():
            _lock_config(conn, chat)
            if progress_signature(conn, chat) != signature:
                raise HTTPException(409, '监听配置已变化，请重新读取后再试。')
            require_binding(conn, chat, body.account)
            updated = follow_group(conn, chat, account=chat_account(chat), seed_id=seed_id,
                                   topic_seed_ids=topic_seed_ids)
            return {'updated': updated, 'group': progress_for_scope(conn, chat, 0)}

    return router
