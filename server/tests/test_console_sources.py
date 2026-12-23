from types import SimpleNamespace
from contextlib import asynccontextmanager, nullcontext
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app.topics import SourceRegistry


def test_incremental_cursor_uses_verified_receipt_topic(monkeypatch):
    from app.telegram.worker_api import worker_router
    from app.topics import Source
    from uuid import uuid4
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED','1')
    job=dict(id=uuid4(),source_id='group',account='user:7',source_peer=12,state='finished',message_ids=[100,500],
             results=[dict(status='sent',messageId=n,receipt=str(uuid4())) for n in (100,500)])
    verified={item['messageId']:i for i,item in enumerate(job['results'],1)}
    def execute(query,params):
        if 'SELECT id,source_id,account,source_peer FROM telegram_intake_jobs' in query:
            return [dict(id=job['id'],source_id='group',account='user:7',source_peer=12)]
        if 'WITH recent AS' in query:
            topic=params[3]
            if topic is not None and any(value is None for value in verified.values()):
                return SimpleNamespace(fetchone=lambda: {'jobs':1,'valid':1,'items':2,'verified_items':2,
                                                         'matched':2,'last':None,'missing_topic':1})
            last=max((mid for mid,value in verified.items() if topic is None or value==topic),default=None)
            return SimpleNamespace(fetchone=lambda: {'jobs':1,'valid':1,'items':2,'verified_items':2,
                                                     'matched':2,'last':last,'missing_topic':0})
        raise AssertionError(query)
    app=FastAPI()
    registry=SourceRegistry([Source('group','group','forum',12,'user:7',True)])
    app.include_router(worker_router(lambda:nullcontext(SimpleNamespace(execute=execute)),registry,operator=lambda _:None))
    client=TestClient(app)
    route='/api/telegram/jobs?source=group&topic='
    assert client.get(route+'1').json()['lastSent']==100
    assert client.get(route+'2').json()['lastSent']==500
    assert client.get(route+'3').json()['lastSent'] is None
    verified[500]=None
    assert client.get(route+'1').json()['lastSent'] is None
    assert client.get(route+'0').status_code==422


def test_saved_dialog_scope_and_revision(monkeypatch):
    from app.telegram_sources_api import sources_router
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED','1')
    monkeypatch.setenv('WVB_TELEGRAM_RELAY','-1000000000099')
    class Dialogs:
        async def iter_dialogs(self):
            for peer in (7,99):
                yield SimpleNamespace(id=-1000000000000-peer, name='group', is_group=True, is_channel=True,
                                      entity=SimpleNamespace(forum=True))
    @asynccontextmanager
    async def open_user(db, account):
        assert account == 'user:3'
        yield Dialogs()
    class Repo:
        rows=[]
        def all(self): return self.rows
        def save(self, source, expected):
            assert expected==len(self.rows)
            self.rows=[(source,expected+1)]
    def guard(request):
        if not request.headers.get('x-test'): raise HTTPException(401)
    app=FastAPI()
    registry=SourceRegistry([])
    app.include_router(sources_router(nullcontext,registry,guard,Repo(),open_user))
    c=TestClient(app)
    url='/api/telegram/sources'
    assert c.get(url+'/dialogs?account=user:3').status_code==401
    c.headers.update({'x-test':'yes'})
    dialogs=c.get(url+'/dialogs?account=user:3').json()
    assert len(dialogs)==1 and dialogs[0]['forum']
    data=dict(account='user:3',peer=dialogs[0]['peer'],name='first',revision=0)
    assert c.put(url,json={**data,'peer':'5'}).status_code==403
    assert c.put(url,json=data).status_code==200
    assert c.put(url,json=data).status_code==409
    assert c.put(url,json={**data,'revision':1,'name':'edited'}).status_code==200
    assert registry.public()[0]['name']=='edited'
