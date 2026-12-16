import secrets
import pytest
from fastapi import FastAPI,HTTPException
from fastapi.testclient import TestClient
from app.config import Settings


@pytest.fixture
def flow(tmp_path,monkeypatch):
    from app.connection_settings import connection_router
    monkeypatch.setenv('WVB_SERVICE_CONFIG_KEYS','active:'+secrets.token_urlsafe(32))
    class Repo:
        state=(0,{}, {})
        def read(self):return self.state
        def save(self,revision,public,changes):
            assert revision==self.state[0]
            self.state=(revision+1,public,{**self.state[2],**changes})
    repo=Repo()
    def guard(request):
        if 'x-admin' not in request.headers: raise HTTPException(401)
    calls=[]
    app=FastAPI()
    app.include_router(connection_router(repo,guard,Settings('offline',tmp_path),probe=lambda name,cfg:calls.append(name)))
    return TestClient(app),repo,calls


url='/api/settings/connections'


def test_check_pins_saved_revision_and_missing_keyring_is_read_only(flow,monkeypatch):
    c,repo,calls=flow
    c.headers.update({'x-admin':'1'})
    payload={'revision':0,'values':{'site_base_url':'https://site.invalid','site_metadata_token':secrets.token_urlsafe()}}
    saved=c.put(url,json=payload).json()
    assert saved==c.get(url).json() and saved['revision']==1
    assert c.post(url+'/site/check?revision=0').status_code==409 and not calls
    assert c.post(url+'/site/check?revision=1').json()=={'status':'readable','revision':1}
    monkeypatch.delenv('WVB_SERVICE_CONFIG_KEYS')
    assert not c.get(url).json()['writable']
    assert c.post(url+'/site/check?revision=1').status_code==503
    assert calls==['site']


def test_private_fields_and_cas(flow,caplog):
    from app.connection_settings import effective
    c,repo,calls=flow
    for method in ('get','put','post'):
        assert c.request(method,url+('/site/check?revision=0' if method=='post' else '')).status_code==401
    c.headers.update({'x-admin':'1'})
    secret=secrets.token_urlsafe()
    data={'revision':0,'values':{'site_base_url':'https://site.invalid','site_metadata_token':secret}}
    response=c.put(url,json=data)
    assert response.status_code==200 and response.json()['configured']['site_metadata_token']
    assert secret not in str(repo.state)+response.text+c.get(url).text+caplog.text
    assert c.put(url,json=data).status_code==409
    assert c.put(url,json={'revision':1,'values':{'site_metadata_token':''}}).json()['configured']['site_metadata_token']
    assert c.post(url+'/site/check?revision=2').json()['status']=='readable' and calls==['site']
    assert effective(Settings('offline',''),repo.read(),'api').site_script_token==secret
    assert effective(Settings('offline',''),repo.read(),'publish').site_script_token is None
    assert c.put(url,json={'revision':2,'clear':['site_metadata_token']}).json()['configured']['site_metadata_token'] is False


def test_keyring_isolation_and_aad(flow,monkeypatch):
    from app.connection_settings import effective
    c,repo,_=flow
    c.headers.update({'x-admin':'1'})
    value=secrets.token_urlsafe()
    payload={'revision':0,'values':{'site_script_token':value}}
    assert c.put(url,json=payload).status_code==200
    sealed=repo.state[2]['site_script_token']
    with pytest.raises(HTTPException):effective(Settings('offline',''),(1,{}, {'bunny_access_key':sealed}),'publish')
    monkeypatch.delenv('WVB_SERVICE_CONFIG_KEYS')
    assert c.put(url,json={**payload,'revision':1}).status_code==503
    bad=c.put(url,json={'revision':1,'values':{'site_base_url':'http://'+value}})
    assert bad.status_code>=400 and value not in bad.text


def test_new_destination_cannot_inherit_previous_credentials(flow):
    c,_,_=flow
    c.headers.update({'x-admin':'1'})
    assert c.put(url,json={'revision':0,'values':{'site_base_url':'https://one.invalid',
        'site_metadata_token':secrets.token_urlsafe()}}).is_success
    result=c.put(url,json={'revision':1,'values':{'site_base_url':'https://two.invalid'}})
    assert not result.json()['configured']['site_metadata_token']


def test_read_checks_do_not_write_and_distinguish_empty(monkeypatch):
    from app.connection_settings import read_probe
    from unittest.mock import Mock
    cfg=Settings('offline','',r2_account=secrets.token_hex(16),r2_key_id=secrets.token_urlsafe(),
                 r2_secret_key=secrets.token_urlsafe(),r2_download_bucket='private',r2_image_bucket='images')
    client=Mock(spec=['head_bucket','head_object','list_objects_v2','close'])
    client.list_objects_v2.return_value={}
    assert read_probe('original',cfg,s3=client)=='empty'
    client.list_objects_v2.return_value={'Contents':[{'Key':'item'}]}
    assert read_probe('original',cfg,s3=client)=='readable'
    client.head_object.assert_called_once_with(Bucket='private',Key='item')
    with pytest.raises(ValueError):read_probe('image',cfg,s3=client)


def test_unsupported_check_rejected_before_transport():
    from app.connection_settings import read_probe
    with pytest.raises(ValueError,match='unsupported'):
        read_probe('unsupported',Settings('offline',''))
