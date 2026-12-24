"""Local operational totals. Each section reports its own failure without inventing zeroes."""
from datetime import datetime,time,timedelta,timezone
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
import os

import psycopg
from fastapi import APIRouter,Request,HTTPException

from .store import CURRENT_PREPARATIONS, PENDING_DRAFTS, PENDING_PUBLISH_STEP


def console_router(db,authorize):
    router=APIRouter(prefix='/api/console')
    @router.get('/summary')
    def summary(request:Request):
        authorize(request)
        name=os.getenv('WVB_BUSINESS_TIMEZONE','Asia/Shanghai')
        try:
            zone=ZoneInfo(name)
        except (ZoneInfoNotFoundError,ValueError):
            return {'timezone':name,'error':'业务时区不可用，请检查服务端时区配置。','sections':{}}
        today=datetime.now(zone).date()
        start=datetime.combine(today,time.min,zone)
        end=datetime.combine(today+timedelta(days=1),time.min,zone)
        sections={}
        def run(key,read):
            try:
                with db() as conn:
                    sections[key]={'status':'ok',**read(conn)}
            except (psycopg.Error,HTTPException):
                sections[key]={'status':'error','message':'此板块暂时无法读取，请重试。'}
        run('videos',lambda c:dict(c.execute("SELECT count(*) AS total,count(*) FILTER(WHERE created_at >= %s AND created_at < %s) AS today "
                                           "FROM intake_assets WHERE media_kind='video' AND trashed_at IS NULL AND submitted_at IS NULL",(start,end)).fetchone()))
        run('drafts',lambda c:dict(c.execute('SELECT count(*) AS pending ' + PENDING_DRAFTS).fetchone()))
        def intake(c):
            counts=dict(c.execute("SELECT count(*) FILTER(WHERE state IN ('queued','claimed')) AS pending,"
                                  "count(*) FILTER(WHERE state='needs_reconcile') AS reconcile,"
                                  "count(*) FILTER(WHERE state='failed') AS failed FROM telegram_intake_jobs").fetchone())
            rows=c.execute("SELECT id,source_id,state,error,created_at,jsonb_array_length(message_ids) AS selected "
                           "FROM telegram_intake_jobs ORDER BY created_at DESC,id DESC LIMIT 5")
            counts['recent']=[{**dict(r),'id':str(r['id']),'url':f"#/tasks?batch={r['id']}&source={r['source_id']}"} for r in rows]
            return counts
        run('collection',intake)
        def publication(c):
            # One row per frozen site/work at its latest version, regardless of step count.
            base=f"""WITH latest AS (SELECT DISTINCT ON(site,work_id) site,work_id,version,snapshot,confirmed_at
                    FROM publish_jobs ORDER BY site,work_id,version DESC), states AS (
                    SELECT j.site,j.work_id,j.version,j.snapshot,j.confirmed_at,
                    bool_or(s.status='failed') AS failed,bool_or(s.status='unknown') AS reconcile,
                    bool_or({PENDING_PUBLISH_STEP}) AS pending,
                    bool_or(s.kind='publish' AND s.status='succeeded'
                            AND (j.snapshot->'make_public' IS DISTINCT FROM 'false'::jsonb)) AS published
                    FROM latest j JOIN publish_steps s USING(site,work_id,version)
                    GROUP BY j.site,j.work_id,j.version,j.snapshot,j.confirmed_at) """
            counts=dict(c.execute(base+""", current_versions AS (
                SELECT s.site,s.work_id,s.version,s.pending AND NOT s.published AS pending,s.failed,s.reconcile FROM states s
                UNION ALL
                SELECT p.site,p.work_id,p.version,p.state='active',p.state='failed',false
                """ + CURRENT_PREPARATIONS + """
            ), counted AS (
                SELECT DISTINCT ON (site,work_id) * FROM current_versions ORDER BY site,work_id,version DESC
            ) SELECT count(*) FILTER(WHERE pending) AS pending,count(*) FILTER(WHERE failed) AS failed,
                     count(*) FILTER(WHERE reconcile) AS reconcile FROM counted""").fetchone())
            rows=c.execute(base+"SELECT site,work_id,version,snapshot->>'title' AS title,confirmed_at,failed,reconcile,pending,published "
                           "FROM states ORDER BY confirmed_at DESC,site,work_id LIMIT 5")
            from urllib.parse import urlencode
            counts['recent']=[{**dict(r),'work_id':str(r['work_id']),'url':'#/publishing/history?'+urlencode(
                {'work':str(r['work_id']),'version':r['version'],'site':r['site']})} for r in rows]
            return counts
        run('publication',publication)
        return {'timezone':name,'from':start.isoformat(),'through':end.isoformat(),'sections':sections}
    return router
