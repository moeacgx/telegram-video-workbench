import asyncio
import os

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from telethon import errors,types,utils

from .intake import raw_chat_id
from .telegram.originals import relay_channel
from .telegram.runtime import authorized_user, enabled, user_id, AccountBusy, AccountUnavailable, SourceDenied
from .topics import Source,collect,TelethonTopicFetcher,TopicError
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

    async def choices(account, query='', match=None, offset=0, paged=False):
        if not enabled() or not user_id(account):
            raise HTTPException(409, '请先登录 Telegram 用户账号。')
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
            raise HTTPException(429,'Telegram 限流，请稍后重读。',headers={'Retry-After':str(exc.seconds)}) from None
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
        key = f'tg-{raw_chat_id(peer)}'+(f'-topic-{body.topic}' if body.topic and body.topic!='all' else '')
        existing=next((s for s,_ in repo.all() if s.peer==peer and s.topic_id==body.topic),None)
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
        if any(s.id == key or raw_chat_id(s.peer) == raw_chat_id(peer) for s in registry.fixed):
            raise HTTPException(409, '该来源由部署配置管理。')
        prior = next(((s,v) for s,v in repo.all() if s.id == key), None)
        if (prior[1] if prior else 0) != body.revision:
            raise changed()
        source = Source(key, rows[0]['kind'],resolved['name'], peer, body.account, rows[0]['forum'],topic_id=body.topic,topic_name=topic_name)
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
            SourceStore(lambda:nullcontext(conn)).save(source,body.revision)
        registry.refresh(repo.all())
        invalidate()
        return {'id':key, 'revision':body.revision+1}

    return router
