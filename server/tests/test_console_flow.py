"""Real HTTP routes and intake rules; only external systems and persistence are replaced."""
import secrets
from datetime import datetime,UTC
from types import SimpleNamespace
from uuid import uuid4
from fastapi.testclient import TestClient
from app import main,push_api,store
from app.admin_auth import AdminAuth,MemoryCredentialStore
from app.config import Settings
from app.assets_api import memory_stores
from app.intake.store import AssetQuery
from app.connection_settings import ServiceStore
from app.site_metadata import Catalog
from app.telegram.jobs import PgTelegramJobs
from tests.test_assets_api import World,WINTER,msg
from tests.test_publish_runtime import Repository


def test_console_flow(tmp_path,monkeypatch):
    world=World(tmp_path,monkeypatch)
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED','1')
    monkeypatch.setenv('WVB_SERVICE_CONFIG_KEYS','active:'+secrets.token_urlsafe(32))
    auth=AdminAuth(store=MemoryCredentialStore(),secret=secrets.token_urlsafe(32))
    phrase=secrets.token_urlsafe()
    auth.setup('editor',phrase)
    settings=Settings('offline',tmp_path,site_base_url='https://site.invalid',site_script_token=secrets.token_urlsafe())
    jobs={}
    repo=Repository(None)
    def execute(query,*args):
        if 'count(' in query:
            return SimpleNamespace(fetchone=lambda:{'active':0,'drafts':1})
        if 'account_sessions' in query:return [{'account_key':'user:7200000001'}]
        raise AssertionError(query)
    conn=SimpleNamespace(close=lambda:None,execute=execute)
    world.intake.conn=conn
    monkeypatch.setattr(main,'connect',lambda _:conn)
    monkeypatch.setattr(store,'schema_version',lambda _:main.latest_version())
    monkeypatch.setattr(ServiceStore,'read',lambda _:(0,{},{}))
    monkeypatch.setattr(ServiceStore,'check',lambda *_:{})
    monkeypatch.setattr(PgTelegramJobs,'claimable',lambda _,a:a=='user:7200000001')
    def enqueue(_,s,ids):
        row=dict(id=uuid4(),source_id=s.id,source_peer=s.peer,account=s.account,message_ids=ids,state='queued',results=[],error=None)
        jobs[row['id']]=row
        return row
    monkeypatch.setattr(PgTelegramJobs,'enqueue',enqueue)
    monkeypatch.setattr(PgTelegramJobs,'get',lambda _,id:jobs.get(id))
    def save(_,slot,draft,*args,**kwargs):
        repo.draft=draft
        return 1,datetime.now(UTC),draft
    monkeypatch.setattr(store,'save_draft',save)
    monkeypatch.setattr(store,'load_draft',lambda *_:(1,datetime.now(UTC),repo.draft))
    monkeypatch.setattr(push_api,'read_catalog',lambda *_:Catalog(dimensions=[dict(key=k,name=k,source='builtin',isActive=True,
        options=[dict(id=k+'-id',name=k,isActive=True)]) for k in ['category','tag']]))
    publish=main.publish_router
    monkeypatch.setattr(main,'publish_router',lambda cfg,db,guard,**kw:publish(cfg,db,guard,repository=lambda _:repo,load_originals=lambda *_:{}))
    app=main.create_app(settings,auth=auth,stores=memory_stores(world.intake,world.fields),media=world.locator)
    with TestClient(app,base_url='https://testserver') as c:
        assert c.get('/api/console/summary').status_code==401
        assert c.post('/api/auth/login',json={'username':'editor','password':phrase}).status_code==204
        source=next(s for s in c.get('/api/sources').json()['sources'] if s['id']=='g-winter')
        assert source['account']=='ready'
        result=c.post('/api/telegram/jobs',json={'source':source['id'],'ids':[10]}).json()
        row=next(iter(jobs.values()))
        world.collect(source['id'],msg(WINTER,10,caption='target'),msg(WINTER,11,caption='other'))
        asset=next(a for a in world.intake.list_assets(AssetQuery()).items if a.asset.ref.message_id==10)
        row.update(state='finished',results=[dict(messageId=10,status='sent',receipt=str(asset.delivery.id))])
        assert c.get('/api/telegram/jobs/'+result['id']).json()['state']=='finished'
        page=c.get('/api/assets',params={'source':source['id'],'batch':result['id']}).json()
        assert [a['id'] for a in page['items']]==[str(asset.asset.id)]
        metadata={d['key']+'Ids':[d['options'][0]['id']] for d in c.get('/api/push/metadata').json()['dimensions']}
        draft=dict(id=str(uuid4()),title='test',permission='公开',metadata=metadata,episodes=[dict(id=str(uuid4()),asset=str(asset.asset.id),title='clip')])
        path='/api/drafts/single:'+str(asset.asset.id)
        assert c.put(path,json={'draft':draft,'baseVersion':None}).status_code==200
        assert c.get(path).json()['draft']['metadata']==metadata
        assert c.get('/api/settings/connections').json()['writable']
        assert not c.get('/api/publish/capability').json()['ready']
        check=c.post('/api/publish/'+draft['id']+'/1/preflight').json()
        assert not check['canQueue'] and check['blockers']
        assert c.get('/api/console/summary').json()['drafts']==1


def test_console_summary_does_not_mark_album_draft_published():
    from contextlib import nullcontext
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.console_api import console_router

    queries=[]
    class Rows:
        def __init__(self,rows):self.rows=rows
        def fetchone(self):return self.rows[0] if self.rows else None
        def __iter__(self):return iter(self.rows)
    class Conn:
        def execute(self,sql,params=None):
            queries.append(sql)
            if 'SELECT count(*) FILTER(WHERE state IN' in sql:
                return Rows([{'pending':0,'reconcile':0,'failed':0}])
            if 'FROM telegram_intake_jobs ORDER BY' in sql:
                return Rows([])
            if 'FROM intake_assets WHERE media_kind' in sql:
                return Rows([{'total':0,'today':0}])
            if 'SELECT count(*) AS pending' in sql and 'FROM drafts' in sql:
                return Rows([{'pending':0}])
            if 'count(*) FILTER(WHERE pending)' in sql:
                return Rows([{'pending':0,'failed':0,'reconcile':0}])
            if "snapshot->>'title' AS title" in sql:
                return Rows([{'site':'site','work_id':uuid4(),'version':1,'title':'相册','confirmed_at':datetime.now(UTC),
                              'failed':False,'reconcile':False,'pending':False,'published':False}])
            raise AssertionError(sql)
    conn=Conn()
    app=FastAPI()
    app.include_router(console_router(lambda:nullcontext(conn),lambda request:None))
    summary=TestClient(app).get('/api/console/summary').json()
    publication=[query for query in queries if 'WITH latest AS' in query]
    assert len(publication)==2 and all('make_public' in query for query in publication)
    assert summary['sections']['publication']['status']=='ok'
    assert summary['sections']['publication']['recent'][0]['published'] is False
