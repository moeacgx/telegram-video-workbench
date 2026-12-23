"""Administrator-only local account removal. Never calls Telegram logout/delete APIs."""
from hashlib import sha256
import json

import psycopg
from psycopg.errors import LockNotAvailable
from psycopg.types.json import Jsonb
from fastapi import APIRouter,HTTPException,Request,Response

from .intake import raw_chat_id
from .telegram.jobs import PgTelegramJobs
from .telegram.listen import (
    listen_chat_id, mark_deferred_jobs_for_cleanup, raw_topic_scope,
    reset_listen_scope, reset_listen_state,
)
from .telegram.runtime import user_id
from .telegram_application import LOCK,environment


def accounts_router(db,authorize,registry,invalidate=lambda:None):
    router=APIRouter(prefix='/api/telegram/accounts')

    def removal_chats(conn,account):
        chats={listen_chat_id(r['kind'],bool(r['forum']),r['peer']) for r in conn.execute(
            'SELECT peer,kind,forum FROM console_sources WHERE account=%s',(account,)).fetchall()}
        chats.update(listen_chat_id(s.kind,s.forum,s.peer) for s in registry.fixed if s.account==account)
        chats.update(int(r['chat_id']) for r in conn.execute(
            'SELECT DISTINCT chat_id FROM telegram_listen_progress p '
            "CROSS JOIN LATERAL jsonb_array_elements(p.deferred) entry "
            "WHERE entry->>'account'=%s",(account,)).fetchall())
        return chats

    def bound_chats(conn,account,chats):
        sessions={row['account_key'] for row in conn.execute(
            "SELECT account_key FROM account_sessions WHERE kind='user' AND account_key <> %s",
            (account,)).fetchall()}
        bound=set()
        for source_row in conn.execute(
                "SELECT peer,kind,forum,account FROM console_sources WHERE account <> '' AND account <> %s",
                (account,)).fetchall():
            chat_id=listen_chat_id(source_row['kind'],bool(source_row['forum']),source_row['peer'])
            if chat_id in chats and source_row['account'] in sessions:
                bound.add(chat_id)
        for source in registry.fixed:
            if source.account != account and source.account in sessions:
                chat_id=listen_chat_id(source.kind,source.forum,source.peer)
                if chat_id in chats:
                    bound.add(chat_id)
        return bound

    def remaining_bindings(conn, account):
        sessions={row['account_key'] for row in conn.execute(
            "SELECT account_key FROM account_sessions WHERE kind='user' AND account_key <> %s",
            (account,)).fetchall()}
        bindings=[]
        for source_row in conn.execute(
                "SELECT peer,kind,forum,account,topic_id FROM console_sources "
                "WHERE account <> '' AND account <> %s", (account,)).fetchall():
            if source_row['account'] in sessions:
                bindings.append((listen_chat_id(source_row['kind'], bool(source_row['forum']),
                                                source_row['peer']),
                                 raw_topic_scope(source_row['topic_id'])))
        for source in registry.fixed:
            if source.account != account and source.account in sessions:
                bindings.append((listen_chat_id(source.kind, source.forum, source.peer),
                                 raw_topic_scope(source.topic_id)))
        return bindings

    def reset_scope_targets(conn, account, affected):
        by_chat = {}
        for chat_id, topic in remaining_bindings(conn, account):
            by_chat.setdefault(chat_id, set()).add(topic)
        whole, topics = set(), set()
        for chat_id in sorted(affected):
            available = by_chat.get(chat_id)
            if not available:
                whole.add(chat_id)
                continue
            for row in conn.execute(
                    'SELECT topic_id FROM telegram_listen_progress '
                    'WHERE chat_id=%s AND topic_id > 0', (chat_id,)).fetchall():
                topic = int(row['topic_id'])
                if not any(value == 0 or value == topic for value in available):
                    topics.add((chat_id, topic))
        return whole, topics

    def details(conn,row):
        account=row['account_key']
        sources=[dict(id=r['id'],name=r['name'],revision=r['revision'],fixed=False,
                      peer=str(r['peer']),kind=r['kind'],topic=r['topic_id'],topicName=r['topic_name'])
                 for r in conn.execute('SELECT id,name,revision,peer,kind,topic_id,topic_name FROM console_sources WHERE account=%s ORDER BY id',(account,))]
        sources.extend(dict(id=s.id,name=s.name,revision=0,fixed=True,peer=str(s.peer),kind=s.kind,
                            topic=s.topic_id,topicName=s.topic_name) for s in registry.fixed if s.account==account)
        app=conn.execute('SELECT revision,relay_account FROM telegram_application WHERE singleton').fetchone()
        default=(app['relay_account'] if app['relay_account'] is not None else environment().relay_account)==account
        choice=conn.execute('SELECT mode,account FROM telegram_original_channel WHERE singleton').fetchone()
        selected=bool(choice and choice['mode']=='user' and choice['account']==account)
        jobs=[dict(id=str(r['id']),state=r['state'],active=r['active']) for r in conn.execute(
            "SELECT id,state,COALESCE(state='claimed' AND lease_until>clock_timestamp(),false) AS active "
            "FROM telegram_intake_jobs WHERE account=%s AND state IN ('queued','claimed','needs_reconcile') ORDER BY id",(account,))]
        # Original jobs do not pin an account column. A configured candidate cannot be
        # removed while these jobs could be using it, even before acquiring its session.
        original_candidate=selected or ((not choice or choice['mode']=='auto') and (sources or default))
        originals=(conn.execute("SELECT count(*) AS n FROM telegram_original_jobs WHERE state='claimed' "
                                "AND lease_until>clock_timestamp()").fetchone()['n'] if original_candidate else 0)
        affected=removal_chats(conn,account)
        reset_chats, reset_topics=reset_scope_targets(conn,account,affected)
        chat_names = {}
        for name_row in conn.execute(
                'SELECT name,kind,forum,peer FROM console_sources').fetchall():
            chat_names.setdefault(
                listen_chat_id(name_row['kind'],bool(name_row['forum']),name_row['peer']),set()
            ).add(name_row['name'])
        for source in registry.fixed:
            chat_names.setdefault(listen_chat_id(source.kind,source.forum,source.peer),set()).add(source.name)
        chat_labels = {chat_id: '、'.join(sorted(names)) if names else f'聊天 {chat_id}'
                       for chat_id, names in chat_names.items()}
        label_counts = {}
        for label in chat_labels.values():
            label_counts[label] = label_counts.get(label, 0) + 1
        listen_rows=[]
        if affected:
            for progress in conn.execute(
                    'SELECT chat_id,topic_id,mode,revision FROM telegram_listen_progress '
                    'WHERE chat_id = ANY(%s) ORDER BY chat_id,topic_id',
                    (sorted(affected),)).fetchall():
                chat_id, topic_id = int(progress['chat_id']), int(progress['topic_id'])
                if chat_id in reset_chats or (chat_id, topic_id) in reset_topics:
                    chat_label = chat_labels.get(chat_id, f'聊天 {chat_id}')
                    if label_counts.get(chat_label, 0) > 1:
                        chat_label = f'{chat_label}（{chat_id}）'
                    listen_rows.append(dict(chat=str(chat_id), topic=topic_id,
                                            chatName=chat_label,
                                            mode=progress['mode'], revision=int(progress['revision'])))
        listen_signature=sha256(json.dumps(listen_rows,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        listen_reset=[]
        for item in listen_rows:
            if int(item['chat']) in reset_chats:
                target='off' if item['topic']==0 else 'inherit'
            else:
                target='off'
            if item['mode']!=target:
                listen_reset.append({**item,'resetTo':target})
        deferred=0
        cleared_entries=[]
        progress_rows = (conn.execute(
            'SELECT chat_id,topic_id,deferred FROM telegram_listen_progress '
            'WHERE chat_id = ANY(%s) AND jsonb_array_length(deferred) > 0',
            (sorted(affected),)).fetchall() if affected else [])
        for progress in progress_rows:
            for entry in progress['deferred']:
                if (entry.get('account')==account or int(progress['chat_id']) in reset_chats
                        or (int(progress['chat_id']), int(progress['topic_id'])) in reset_topics):
                    ids=sorted(int(x) for x in (entry.get('ids') or []))
                    deferred+=len(ids)
                    cleared_entries.append([int(progress['chat_id']),int(progress['topic_id']),
                                            entry.get('source') or '',entry.get('account') or '',
                                            int(entry.get('topic') or 0),ids])
        cleared_entries.sort()
        deferred_signature=sha256(json.dumps(cleared_entries,separators=(',',':')).encode()).hexdigest()
        impact=dict(sources=sources,defaultAccount=default,selectedChannel=selected,jobs=jobs,
                    deferred=int(deferred),deferredSignature=deferred_signature,originalJobs=originals,
                    listenReset=listen_reset,listenSignature=listen_signature)
        snapshot=sha256(json.dumps([str(row['updated_at']),app['revision'],impact],sort_keys=True).encode()).hexdigest()
        blockers=[]
        if any(s['fixed'] for s in sources):
            blockers.append(dict(message='该账号绑定部署管理的来源，请先由部署管理员解绑或改绑这些来源。',href='#/settings/operations',label='查看运行配置'))
        if selected:
            blockers.append(dict(message='原片通道明确指定了此账号，请先在下方改选自动或其他可用通道并保存。',href='#/telegram/accounts?settings=original',label='修改原片通道'))
        if any(j['active'] for j in jobs):
            blockers.append(dict(message='存在执行中的采集任务，请先等待完成，或暂停应用并等领取租约结束后重读。',href='#/settings/connections',label='暂停应用'))
        if originals:
            blockers.append(dict(message='存在执行中的原片读取任务，请先等待完成；需要暂停时可到服务连接停用应用。',href='#/settings/connections',label='暂停应用'))
        return dict(account=account,phone=row['phone'],displayName=row['display_name'],username=row['username'],
                    sessionStatus=row['session_status'],checkedAt=row['session_checked_at'],snapshot=snapshot,
                    **impact,blockers=blockers)

    @router.get('')
    def listing(request:Request,response:Response):
        authorize(request)
        response.headers['Cache-Control']='private, no-store'
        # This list reads only local display and observation fields, never Telegram or secrets.
        with db() as conn,conn.transaction():
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return {'accounts':[details(conn,row) for row in conn.execute(
                "SELECT account_key,phone,display_name,username,session_status,session_checked_at,updated_at "
                "FROM account_sessions WHERE kind='user' ORDER BY telegram_id")]}

    @router.post('/remove')
    async def remove(request:Request,response:Response):
        authorize(request)
        response.headers['Cache-Control']='private, no-store'
        try:
            body=await request.json()
            if (not isinstance(body,dict) or set(body)!={'account','snapshot','detach','stopQueued'} or
                not user_id(body['account']) or not isinstance(body['snapshot'],str) or
                type(body['detach']) is not bool or type(body['stopQueued']) is not bool):raise ValueError
        except (ValueError,TypeError,KeyError):
            raise HTTPException(422,'请重新读取账号并确认移除范围。') from None
        account=body['account']
        try:
            with db() as conn,conn.transaction():
                # Share the configuration guard with workers. Only this account's active
                # session/claim blocks removal, so an unrelated Bot need not be stopped.
                conn.execute('SELECT pg_advisory_xact_lock_shared(%s)',(LOCK,))
                if not conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                                    ('wvb-telegram-session:'+account,)).fetchone()['locked']:
                    raise HTTPException(409,'该账号仍有读取或登录操作，请等待退出后重试。')
                conn.execute('SELECT revision FROM telegram_application WHERE singleton FOR UPDATE')
                # Serialize with explicit original-channel changes.
                conn.execute('LOCK TABLE telegram_original_channel IN SHARE ROW EXCLUSIVE MODE')
                row=conn.execute("SELECT account_key,phone,display_name,username,session_status,session_checked_at,updated_at "
                                 "FROM account_sessions WHERE kind='user' AND account_key=%s FOR UPDATE",(account,)).fetchone()
                if not row:raise HTTPException(404,'本地账号已不存在，请重读列表。')
                try:
                    conn.execute("SELECT id FROM telegram_intake_jobs WHERE account=%s "
                                 "AND state IN ('queued','claimed','needs_reconcile') FOR UPDATE NOWAIT",
                                 (account,)).fetchall()
                except LockNotAvailable:
                    raise HTTPException(409,'采集任务正在收尾，请稍后重试。') from None
                affected_chats=removal_chats(conn,account)
                for chat_id in sorted(affected_chats):
                    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                                 (f'wvb-listen-config:{chat_id}',))
                value=details(conn,row)
                if value['snapshot']!=body['snapshot']:
                    raise HTTPException(409,'账号或关联项已变化，尚未删除。请重读列表后重新确认。')
                if value['blockers']:
                    raise HTTPException(409,value['blockers'][0]['message'])
                if (value['sources'] or value['defaultAccount']) and not body['detach']:
                    raise HTTPException(409,'请明确确认解除来源绑定和默认读取选择，或先在频道与群组改绑。')
                if (value['jobs'] or value['deferred']) and not body['stopQueued']:
                    raise HTTPException(409,'请明确确认停止未完成任务和延迟监听补发；待核对结果和历史回执会保留，不会再次自动投递。')
                # Retain task results, all receipts, source definitions and registered media.
                # An empty binding is intentionally unassigned, never another saved account.
                active_jobs=conn.execute(
                    "SELECT id,source_id,account,source_peer,message_ids,source_snapshot,results,paused_ids,available_at "
                    "FROM telegram_intake_jobs WHERE account=%s "
                    "AND state IN ('queued','claimed','needs_reconcile')",(account,)).fetchall()
                job_helper=PgTelegramJobs(conn)
                for job in active_jobs:
                    if (job.get('source_snapshot') or {}).get('auto_listen'):
                        continue
                    job_helper.refresh_failed_results(job,recover_missing=True)
                    if job.get('results'):
                        conn.execute('UPDATE telegram_intake_jobs SET results=%s::jsonb WHERE id=%s',
                                     (Jsonb(job['results']),job['id']))
                        job_helper.advance_collect_cursors(job,registry=registry)
                conn.execute(
                    "UPDATE telegram_intake_jobs SET state='failed',"
                    "error='管理员移除本地账号并停止任务；历史结果保留，未知投递结果仍需核对。',"
                    "source_snapshot = CASE WHEN COALESCE(source_snapshot->>'auto_listen','false')='true' "
                    "THEN COALESCE(source_snapshot,'{}'::jsonb) || '{\"auto_cleanup\": true}'::jsonb "
                    "ELSE source_snapshot END, "
                    "lease_token=NULL,lease_until=NULL "
                    "WHERE account=%s AND state IN ('queued','claimed','needs_reconcile')", (account,))
                conn.execute("UPDATE console_sources SET account='',revision=revision+1 WHERE account=%s",(account,))
                # Removed accounts must not leave deferred listener work for
                # another account to deliver automatically.
                reset_chats, reset_topics = reset_scope_targets(conn, account, affected_chats)
                cancelled = []
                if affected_chats:
                    for progress in conn.execute(
                            'SELECT chat_id,topic_id,deferred FROM telegram_listen_progress '
                            'WHERE chat_id=ANY(%s) AND jsonb_array_length(deferred) > 0',
                            (sorted(affected_chats),)).fetchall():
                        chat_id, row_topic = int(progress['chat_id']), int(progress['topic_id'])
                        scope_reset = (chat_id in reset_chats
                                       or (chat_id, row_topic) in reset_topics)
                        for entry in progress['deferred'] or []:
                            if scope_reset or entry.get('account') == account:
                                cancelled.append((chat_id, entry))
                    conn.execute(
                        "UPDATE telegram_listen_progress SET deferred = COALESCE(("
                        ' SELECT jsonb_agg(entry) FROM jsonb_array_elements(deferred) entry'
                        " WHERE COALESCE(entry->>'account','') <> %s), '[]'::jsonb),"
                        ' updated_at=clock_timestamp()'
                        " WHERE chat_id = ANY(%s) AND deferred @> jsonb_build_array("
                        "jsonb_build_object('account', %s::text))",
                        (account, sorted(affected_chats), account))
                if value['defaultAccount']:
                    conn.execute("UPDATE telegram_application SET relay_account='' WHERE singleton")
                # Invalidate old QR/phone challenges and in-flight settings writers.
                conn.execute('UPDATE telegram_application SET revision=revision+1 WHERE singleton')
                for chat_id in sorted(reset_chats):
                    reset_listen_state(conn, chat_id)
                for chat_id, topic in sorted(reset_topics):
                    reset_listen_scope(conn, chat_id, topic)
                if cancelled:
                    mark_deferred_jobs_for_cleanup(conn, cancelled)
                conn.execute('DELETE FROM telegram_agent_accounts WHERE account=%s',(account,))
                conn.execute("DELETE FROM account_sessions WHERE kind='user' AND account_key=%s",(account,))
        except (psycopg.OperationalError,psycopg.InterfaceError):
            raise HTTPException(503,'数据库连接中断，移除结果尚未确认。请重读账号列表后再操作。') from None
        except psycopg.Error:
            raise HTTPException(503,'本地账号移除未完成，事务已回滚。请检查数据库迁移和权限后重读。') from None
        # Source lists are reloaded from the database by middleware on the next request.
        # Clear topic caches immediately without performing another fallible database write.
        invalidate()
        return {'removed':True}

    return router
