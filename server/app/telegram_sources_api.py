import asyncio
import os

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from telethon import errors,types,utils

from .telegram.originals import relay_channel
from .telegram.runtime import authorized_user, enabled, user_id, AccountBusy, AccountUnavailable, SourceDenied
from .topics import Source,collect,TelethonTopicFetcher,TopicError,RateLimited,is_ordinary_group,source_chat_key
from .telegram_application import get,LOCK


def changed():
    return HTTPException(409, '来源已变更，请刷新后重试。')


class SourceStore:
    def __init__(self, db):
        self.db = db

    def all(self):
        with self.db() as conn:
            return [(Source(row['id'], row['kind'], row['name'], row['peer'], row['account'], row['forum'],
                            topic_id=row['topic_id'],topic_name=row['topic_name']), row['revision'])
                    for row in conn.execute('SELECT * FROM console_sources ORDER BY id')]

    def save(self, source, expected):
        with self.db() as conn:
            if expected:
                result = conn.execute('UPDATE console_sources SET name=%s,account=%s,forum=%s,topic_id=%s,topic_name=%s,revision=revision+1 '
                                      'WHERE id=%s AND peer=%s AND revision=%s',
                                      (source.name, source.account, source.forum,source.topic_id,source.topic_name, source.id, source.peer, expected))
            else:
                result = conn.execute('INSERT INTO console_sources(id,kind,name,peer,account,forum,topic_id,topic_name) '
                                      'VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                                      (source.id, source.kind, source.name, source.peer, source.account, source.forum,source.topic_id,source.topic_name))
            if not result.rowcount:
                raise changed()


class Selection(BaseModel):
    account: str
    peer: str = Field(pattern=r'^-?[1-9][0-9]{0,18}$')
    name: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=0)
    topic: str | None = None
    relay: str | None = None
    applicationRevision: int | None = None


def sources_router(db, registry, authorize, repo=None, open_user=authorized_user, invalidate=lambda: None):
    router = APIRouter(prefix='/api/telegram/sources')
    repo = repo or SourceStore(db)

    def flood_guard(account):
        from .telegram.listen import flood_wait_remaining
        remaining = flood_wait_remaining(account, db=db)
        if remaining > 0:
            raise HTTPException(429, '该账号正在等待 Telegram 限流恢复，请稍后重试。',
                                headers={'Retry-After': str(max(1, int(remaining) + 1))})

    def record_flood(account, seconds):
        from .telegram.listen import record_flood_wait
        record_flood_wait(account, seconds, db=db)

    async def choices(account, query='', match=None, offset=0, paged=False):
        if not enabled() or not user_id(account):
            raise HTTPException(409, '请先登录 Telegram 用户账号。')
        flood_guard(account)
        rows = []
        skipped = 0
        try:
            async with asyncio.timeout(25), open_user(db, account) as tg:
                async for d in tg.iter_dialogs():
                    if not (d.is_group or d.is_channel) or getattr(d.entity, 'left', False):
                        continue
                    if query.casefold() not in f"{d.name or ''} {getattr(d.entity, 'username', '') or ''} {d.id}".casefold():
                        continue
                    if match and str(d.id) != match:
                        continue
                    if skipped < offset:
                        skipped += 1
                        continue
                    rows.append(dict(peer=str(d.id), name=d.name, kind='group' if d.is_group else 'channel',
                                     username=getattr(d.entity,'username',None),forum=bool(getattr(d.entity, 'forum', False))))
                    if match or len(rows) == (101 if paged else 100):
                        break
        except errors.FloodWaitError as exc:
            record_flood(account, exc.seconds)
            raise HTTPException(429, 'Telegram 限流。', headers={'Retry-After':str(exc.seconds)}) from None
        except (AccountBusy, AccountUnavailable) as exc:
            raise HTTPException(409, str(exc)) from None
        except SourceDenied:
            raise HTTPException(403, '账号无权读取该来源。') from None
        except (errors.RPCError, TimeoutError, OSError):
            raise HTTPException(502, '读取频道与群组失败。') from None
        if paged:
            return dict(items=rows[:100],next=offset+100 if len(rows)>100 else None)
        return rows

    @router.get('/dialogs')
    async def dialogs(request: Request, account: str, q: str = ''):
        authorize(request)
        return await choices(account, q)

    @router.get('/dialogs-page')
    async def dialogs_page(request: Request, account: str, q: str = '', offset: int = 0):
        authorize(request)
        if offset < 0:
            raise HTTPException(422, '分页位置无效。')
        return await choices(account, q, offset=offset, paged=True)

    async def resolve(account, peer, relay=False):
        import re
        if not enabled() or not user_id(account):
            raise HTTPException(409,'请先启用应用并登录个人账号。')
        flood_guard(account)
        if not re.fullmatch(r'-?[1-9][0-9]{0,18}',peer) or abs(int(peer))>=2**63:
            raise HTTPException(422,'请输入有效群或频道 ID。')
        try:
            async with asyncio.timeout(25),open_user(db,account) as tg:
                try:
                    entity=await tg.get_entity(types.PeerChannel(int(peer)) if int(peer)>0 else int(peer))
                except ValueError:
                    await tg.get_dialogs()
                    entity=await tg.get_entity(types.PeerChannel(int(peer)) if int(peer)>0 else int(peer))
                if not isinstance(entity,(types.Chat,types.Channel)) or getattr(entity,'left',False) or getattr(entity,'deactivated',False):
                    raise HTTPException(403,'该账号无法读取指定群或频道。')
                # An explicit permission query verifies membership rather than trusting an entity-cache hit.
                permissions=await tg.get_permissions(entity,'me')
                if permissions is None or getattr(permissions,'is_banned',False):
                    raise HTTPException(403,'未能确认当前账号的读取权限。')
                channel=isinstance(entity,types.Channel) and bool(entity.broadcast)
                can_post=channel and bool(getattr(entity,'creator',False) or getattr(getattr(entity,'admin_rights',None),'post_messages',False))
                result=dict(peer=str(utils.get_peer_id(entity)),name=entity.title,kind='channel' if channel else 'group',
                            username=getattr(entity,'username',None),forum=bool(getattr(entity,'forum',False)),canPost=can_post,
                            applicationRevision=get().revision,topics=[])
                if relay:
                    if not can_post:
                        raise HTTPException(403,'中转必须是当前账号可发帖的频道。')
                elif result['forum']:
                    source=Source('resolve','group',entity.title,int(result['peer']),account,True)
                    topics=await collect(TelethonTopicFetcher(tg,entity),source)
                    result['topics']=[t.as_dict(source.peer) for t in topics]
                return result
        except HTTPException:
            raise
        except errors.FloodWaitError as exc:
            record_flood(account, exc.seconds)
            raise HTTPException(429,'Telegram 限流，请稍后重读。',headers={'Retry-After':str(exc.seconds)}) from None
        except RateLimited as exc:
            record_flood(account, exc.retry_after or 0)
            raise HTTPException(429, str(exc.message), headers={
                'Retry-After': str(max(1, int(exc.retry_after or 1)))}) from None
        except (AccountBusy,AccountUnavailable) as exc:
            raise HTTPException(409,str(exc)) from None
        except (ValueError,errors.ChannelPrivateError,errors.ChatAdminRequiredError,errors.UserNotParticipantError,errors.PeerIdInvalidError):
            raise HTTPException(403,'未找到可访问的群或频道，请检查 ID 与账号权限。') from None
        except (TopicError,errors.RPCError,TimeoutError,OSError):
            raise HTTPException(502,'名称或话题读取失败，请重读；未选择全群。') from None

    @router.get('/resolve')
    async def resolve_id(request:Request,account:str,peer:str,relay:bool=False):
        authorize(request)
        return await resolve(account,peer,relay)

    @router.get('')
    def managed(request: Request):
        authorize(request)
        return [dict(id=s.id, peer=str(s.peer), account=s.account, name=s.name, revision=v,
                     topic=s.topic_id,topicName=s.topic_name,kind=s.kind,forum=s.forum) for s,v in repo.all()]

    @router.put('')
    async def save(request: Request, body: Selection):
        authorize(request)
        if body.topic is not None and body.topic!='all' and (not body.topic.isascii() or not body.topic.isdecimal() or not 0<int(body.topic)<=2**31-1):
            raise HTTPException(422,'话题 ID 无效。')
        resolved=await resolve(body.account,body.peer)
        rows=[resolved]
        if not body.name.strip():
            raise HTTPException(422, '请填写来源名称。')
        peer = int(resolved['peer'])
        identity = source_chat_key(rows[0]['kind'], rows[0]['forum'], peer)
        key = f'tg-{identity}'+(f'-topic-{body.topic}' if body.topic and body.topic!='all' else '')
        def topic_scope(value):
            return 'all' if value in (None, '', 'all') else str(value)
        existing=next((s for s,_ in repo.all() if s.peer==peer and s.kind==rows[0]['kind']
                       and topic_scope(s.topic_id)==topic_scope(body.topic)),None)
        if existing:key=existing.id
        topic_name=None
        if resolved['forum']:
            if body.topic=='all':
                topic_name='群内全部话题'
            else:
                found=next((t for t in resolved['topics'] if t['id']==body.topic),None)
                if not found:
                    raise HTTPException(422,'请明确选择已读取的话题或群内全部话题。')
                topic_name=found['name']
        elif body.topic:
            raise HTTPException(422,'该来源没有论坛话题。')
        if body.applicationRevision!=get().revision:
            raise changed()
        relay=await resolve(body.account,body.relay or get().relay,True)
        if relay['peer']==resolved['peer']:
            raise HTTPException(422,'来源和中转不能是同一频道。')
        if any(source_chat_key(s.kind, s.forum, s.peer) == identity for s in registry.fixed):
            raise HTTPException(409, '该来源由部署配置管理。')
        prior = next(((s,v) for s,v in repo.all() if s.id == key), None)
        fixed_id_collision = any(s.id == key for s in registry.fixed)
        if fixed_id_collision or (prior is not None and (
                prior[0].peer != peer or prior[0].kind != rows[0]['kind'])):
            taken = {s.id for s, _ in repo.all()} | {s.id for s in registry.fixed}
            base, index = key, 2
            while f'{base}-{index}' in taken:
                index += 1
            key = f'{base}-{index}'
            prior = None
        if (prior[1] if prior else 0) != body.revision:
            raise changed()
        source = Source(key, rows[0]['kind'],resolved['name'], peer, body.account, rows[0]['forum'],topic_id=body.topic,topic_name=topic_name)
        from .telegram.listen import (
            latest_message_id, listen_chat_id, mark_deferred_jobs_for_cleanup, reset_listen_state,
        )
        source_chat = listen_chat_id(source.kind, source.forum, source.peer)
        wildcard = body.topic in (None, '', 'all')
        fixed_topic = bool(body.topic and body.topic != 'all')
        with db() as conn:
            group_row = conn.execute(
                'SELECT mode FROM telegram_listen_progress WHERE chat_id=%s AND topic_id=0',
                (source_chat,)).fetchone()
            group_on_pre = bool(group_row and group_row['mode'] == 'on')
            sessions = {row['account_key'] for row in conn.execute(
                "SELECT account_key FROM account_sessions WHERE kind='user'").fetchall()}
            progress_account = next(
                (row['source_account'] for row in conn.execute(
                    'SELECT source_account FROM telegram_listen_progress '
                    "WHERE chat_id=%s AND source_account <> '' LIMIT 1",
                    (source_chat,)).fetchall()), '')
            ordinary_rebind = (is_ordinary_group(source)
                               and (prior is None or prior[0].account != body.account)
                               and progress_account != body.account)
            prior_active = bool(prior is not None and prior[0].account
                                and prior[0].account in sessions)
            new_fixed = bool(fixed_topic and (
                not prior_active or prior[0].topic_id != body.topic))
            had_wildcard_pre = (
                (prior is not None and bool(prior[0].account) and prior[0].account in sessions
                 and prior[0].topic_id in (None, '', 'all'))
                or bool(conn.execute(
                    "SELECT 1 FROM console_sources cs WHERE cs.id<>%s AND cs.kind=%s AND cs.peer=%s "
                    "AND cs.forum=%s AND cs.account <> '' AND EXISTS ("
                    "SELECT 1 FROM account_sessions a WHERE a.kind='user' AND a.account_key=cs.account) "
                    "AND (cs.topic_id IS NULL OR cs.topic_id='' OR cs.topic_id='all') LIMIT 1",
                    (key, source.kind, source.peer, source.forum)).fetchone())
                or any(source_chat_key(s.kind, s.forum, s.peer) == identity
                       and s.topic_id in (None, '', 'all') and s.id != key and s.account in sessions
                       for s in registry.fixed))
            covered_before_topics = set()
            if wildcard:
                for existing in conn.execute(
                        "SELECT topic_id FROM console_sources cs "
                        "WHERE cs.id<>%s AND cs.kind=%s AND cs.peer=%s AND cs.forum=%s "
                        "AND cs.account <> '' AND cs.topic_id IS NOT NULL "
                        "AND cs.topic_id NOT IN ('', 'all') AND EXISTS ("
                        "SELECT 1 FROM account_sessions a WHERE a.kind='user' AND a.account_key=cs.account)",
                        (key, source.kind, source.peer, source.forum)).fetchall():
                    covered_before_topics.add(int(existing['topic_id']))
                for fixed in registry.fixed:
                    if (fixed.id != key and source_chat_key(fixed.kind, fixed.forum, fixed.peer) == identity
                            and fixed.account in sessions and fixed.topic_id not in (None, '', 'all')):
                        covered_before_topics.add(int(fixed.topic_id))
        reset_seed_id = None
        topic_seed_id = None
        if group_on_pre and wildcard and not had_wildcard_pre:
            reset_seed_id = await latest_message_id(db, source, 0, open_user=open_user)
        if group_on_pre and new_fixed and not had_wildcard_pre:
            topic_seed_id = await latest_message_id(db, source, int(body.topic), open_user=open_user)
        with db() as conn,conn.transaction():
            # Live workers hold a shared session lock. Never retarget them in place.
            owned=conn.execute('SELECT pg_try_advisory_xact_lock(%s) AS owned',(LOCK,)).fetchone()['owned']
            old_relay=str(relay_channel(int(get().relay))) if get().relay else ''
            if not owned and relay['peer']!=old_relay:
                raise HTTPException(409,'采集进程使用中，不能修改中转目标。请停用应用并等待进程退出后修改。')
            conn.execute('SELECT revision FROM telegram_application WHERE singleton FOR UPDATE')
            from .telegram_application import load
            # Use this transaction for the revision check and immutable-target guard.
            from contextlib import nullcontext
            live=load(lambda:nullcontext(conn))
            if live.revision!=body.applicationRevision:
                raise changed()
            if not conn.execute("SELECT 1 FROM account_sessions WHERE kind='user' AND account_key=%s",(body.account,)).fetchone():
                raise HTTPException(409,'该账号已移除，请重新登录或选择其他账号。')
            live_relay=str(relay_channel(int(live.relay))) if live.relay else ''
            if relay['peer']!=live_relay:
                used=conn.execute('SELECT EXISTS(SELECT 1 FROM intake_assets) OR EXISTS(SELECT 1 FROM telegram_intake_jobs) AS used').fetchone()['used']
                if used:
                    raise HTTPException(409,'已有素材或采集任务绑定中转目标，不能直接更换以免破坏旧回执。')
                conn.execute('UPDATE telegram_application SET relay=%s,relay_name=%s,relay_account=%s,revision=revision+1 WHERE singleton',
                             (relay['peer'],relay['name'],body.account))
            elif not live.relay_name or live.relay_account!=body.account:
                conn.execute('UPDATE telegram_application SET relay=%s,relay_name=%s,relay_account=%s,revision=revision+1 WHERE singleton',
                             (relay['peer'],relay['name'],body.account))
            listen_chats = {source_chat}
            if prior is not None:
                listen_chats.add(listen_chat_id(prior[0].kind, prior[0].forum, prior[0].peer))
            for chat in sorted(listen_chats):
                conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                             (f'wvb-listen-config:{chat}',))
            sessions = {row['account_key'] for row in conn.execute(
                "SELECT account_key FROM account_sessions WHERE kind='user'").fetchall()}
            had_wildcard = (
                prior is not None and bool(prior[0].account) and prior[0].account in sessions
                and prior[0].topic_id in (None, '', 'all')
            ) or bool(conn.execute(
                "SELECT 1 FROM console_sources cs WHERE cs.id<>%s AND cs.kind=%s AND cs.peer=%s "
                "AND cs.forum=%s AND cs.account <> '' AND EXISTS ("
                "SELECT 1 FROM account_sessions a WHERE a.kind='user' AND a.account_key=cs.account) "
                "AND (cs.topic_id IS NULL OR cs.topic_id='' OR cs.topic_id='all') LIMIT 1",
                (key, source.kind, source.peer, source.forum),
            ).fetchone()) or any(
                source_chat_key(s.kind, s.forum, s.peer) == identity
                and s.topic_id in (None, '', 'all') and s.id != key
                and bool(conn.execute("SELECT 1 FROM account_sessions WHERE kind='user' AND account_key=%s",
                                      (s.account,)).fetchone())
                for s in registry.fixed)
            SourceStore(lambda:nullcontext(conn)).save(source,body.revision)
            if ordinary_rebind:
                old_entries = []
                for progress in conn.execute(
                        'SELECT deferred FROM telegram_listen_progress '
                        'WHERE chat_id=%s AND jsonb_array_length(deferred) > 0',
                        (source_chat,)).fetchall():
                    old_entries.extend((source_chat, entry) for entry in progress['deferred'] or [])
                mark_deferred_jobs_for_cleanup(conn, old_entries)
                reset_listen_state(conn, source_chat, reset_collect=True, account=body.account)
            if wildcard and not had_wildcard:
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_seeded = false, '
                    "listen_seed_at = date_trunc('second', clock_timestamp()), "
                    'listen_seed_id = %s, '
                    'catchup_until = 0, catchup_latest = 0, listen_epoch = listen_epoch + 1, '
                    'revision = revision + 1, updated_at = clock_timestamp() '
                    "WHERE chat_id = %s AND topic_id = 0 AND mode = 'on'",
                    (reset_seed_id, source_chat),
                )
                conn.execute(
                    'UPDATE telegram_listen_progress SET listen_seeded = false, '
                    'listen_seed_at = (SELECT g.listen_seed_at FROM telegram_listen_progress g '
                    '                  WHERE g.chat_id = %s AND g.topic_id = 0), '
                    'listen_seed_id = %s, listen_inherited = false, catchup_until = 0, catchup_latest = 0, '
                    'listen_epoch = listen_epoch + 1, revision = revision + 1, updated_at = clock_timestamp() '
                    "WHERE chat_id = %s AND topic_id > 0 AND mode = 'inherit' "
                    'AND NOT (topic_id = ANY(%s::bigint[]))',
                    (source_chat, reset_seed_id, source_chat, sorted(covered_before_topics)))
            if new_fixed:
                row_account = body.account if is_ordinary_group(source) else ''
                if had_wildcard:
                    conn.execute(
                        "INSERT INTO telegram_listen_progress "
                        "(chat_id, topic_id, mode, listen_seeded, listen_cursor, listen_seed_at, listen_seed_id, "
                        " catchup_until, catchup_latest, source_account, listen_inherited) "
                        "SELECT g.chat_id, %s, 'inherit', g.listen_seeded, g.listen_cursor, g.listen_seed_at, "
                        "       g.listen_seed_id, "
                        "       g.catchup_until, g.catchup_latest, %s, g.listen_seeded "
                        "FROM telegram_listen_progress g "
                        "WHERE g.chat_id = %s AND g.topic_id = 0 AND g.mode = 'on' "
                        'AND NOT EXISTS (SELECT 1 FROM telegram_listen_progress '
                        'WHERE chat_id = %s AND topic_id = %s)',
                        (int(body.topic), row_account, source_chat, source_chat, int(body.topic)))
                else:
                    old_entries = []
                    for progress in conn.execute(
                            'SELECT chat_id, deferred FROM telegram_listen_progress '
                            'WHERE chat_id=%s AND topic_id=%s AND jsonb_array_length(deferred) > 0',
                            (source_chat, int(body.topic))).fetchall():
                        old_entries.extend((source_chat, entry)
                                           for entry in (progress['deferred'] or []))
                    if old_entries:
                        mark_deferred_jobs_for_cleanup(conn, old_entries)
                    conn.execute(
                        'UPDATE telegram_listen_progress SET mode=%s, listen_seeded=false, '
                        'listen_cursor=0, listen_seed_at=date_trunc(\'second\', clock_timestamp()), '
                        'listen_seed_id=%s, listen_inherited=false, catchup_until=0, catchup_latest=0, '
                        "listen_error=NULL, deferred='[]'::jsonb, listen_epoch=listen_epoch+1, "
                        'revision=revision+1, updated_at=clock_timestamp() '
                        'WHERE chat_id=%s AND topic_id=%s',
                        ('inherit', topic_seed_id, source_chat, int(body.topic)))
                    conn.execute(
                        "INSERT INTO telegram_listen_progress "
                        "(chat_id, topic_id, mode, listen_seeded, listen_cursor, listen_seed_at, listen_seed_id, "
                        " catchup_until, catchup_latest, source_account) "
                        "SELECT %s, %s, 'inherit', false, 0, date_trunc('second', clock_timestamp()), %s, "
                        "       0, 0, %s "
                        "WHERE EXISTS (SELECT 1 FROM telegram_listen_progress "
                        "WHERE chat_id = %s AND topic_id = 0 AND mode = 'on') "
                        'AND NOT EXISTS (SELECT 1 FROM telegram_listen_progress '
                        'WHERE chat_id = %s AND topic_id = %s)',
                        (source_chat, int(body.topic), topic_seed_id, row_account,
                         source_chat, source_chat, int(body.topic)))
        registry.refresh(repo.all())
        invalidate()
        return {'id':key, 'revision':body.revision+1}

    return router
