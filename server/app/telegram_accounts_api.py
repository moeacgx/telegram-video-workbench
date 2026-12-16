"""Administrator-only local account removal. Never calls Telegram logout/delete APIs."""
from hashlib import sha256
import json

import psycopg
from fastapi import APIRouter,HTTPException,Request,Response

from .telegram.runtime import user_id
from .telegram_application import LOCK,environment


def accounts_router(db,authorize,registry,invalidate=lambda:None):
    router=APIRouter(prefix='/api/telegram/accounts')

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
        impact=dict(sources=sources,defaultAccount=default,selectedChannel=selected,jobs=jobs,originalJobs=originals)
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
                value=details(conn,row)
                if value['snapshot']!=body['snapshot']:
                    raise HTTPException(409,'账号或关联项已变化，尚未删除。请重读列表后重新确认。')
                if value['blockers']:
                    raise HTTPException(409,value['blockers'][0]['message'])
                if (value['sources'] or value['defaultAccount']) and not body['detach']:
                    raise HTTPException(409,'请明确确认解除来源绑定和默认读取选择，或先在频道与群组改绑。')
                if value['jobs'] and not body['stopQueued']:
                    raise HTTPException(409,'请明确确认停止未完成任务；待核对结果和历史回执会保留，不会再次自动投递。')
                # Retain task results, all receipts, source definitions and registered media.
                # An empty binding is intentionally unassigned, never another saved account.
                conn.execute("UPDATE telegram_intake_jobs SET state='failed',error='管理员移除本地账号并停止任务；历史结果保留，未知投递结果仍需核对。',"
                             "lease_token=NULL,lease_until=NULL WHERE account=%s AND state IN ('queued','claimed','needs_reconcile')",(account,))
                conn.execute("UPDATE console_sources SET account='',revision=revision+1 WHERE account=%s",(account,))
                if value['defaultAccount']:
                    conn.execute("UPDATE telegram_application SET relay_account='' WHERE singleton")
                # Invalidate old QR/phone challenges and in-flight settings writers.
                conn.execute('UPDATE telegram_application SET revision=revision+1 WHERE singleton')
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
