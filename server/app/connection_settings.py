"""Administrator connection settings. Only the owner of a role can read its ciphertext."""
import base64
from datetime import datetime, timezone
import json
import logging
import os
import re
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4
from hashlib import sha256
from contextvars import ContextVar
from dataclasses import replace
from http.client import HTTPException as ProtocolError
from urllib.error import HTTPError, URLError

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, HTTPException, Request
from psycopg.types.json import Jsonb

from .bunny import BunnyStream
from .publish_jobs.snapshot import image_domain, r2_bucket
from .publish_runtime import site_origin
from .site_metadata import read_catalog

PUBLIC = ('site_base_url','bunny_library','r2_account','r2_download_bucket','r2_image_bucket','r2_image_domain')
DIRECTORY = {'site_metadata_token':'site_script_token','bunny_directory_access_key':'bunny_access_key'}
WORKER = ('site_script_token','bunny_access_key','r2_key_id','r2_secret_key')
PRIVATE = (*DIRECTORY,*WORKER)
CHECKS = ('site','bunny','original','image')
PAIRS = {
    'site': ('site_base_url','site_metadata_token','site_script_token'),
    'bunny': ('bunny_library','bunny_directory_access_key','bunny_access_key'),
    'r2': ('r2_account','r2_key_id','r2_secret_key'),
}
SHARED = {'site_api_key':'site','bunny_api_key':'bunny'}
_check_log = logging.getLogger('uvicorn.error')


def _site_content_type(headers):
    """Return only bounded MIME categories; never retain arbitrary header text."""
    try:
        raw = (headers or {}).get('Content-Type')
        if not isinstance(raw, str) or len(raw) > 256 or any(ord(ch) < 32 and ch != '\t' for ch in raw):
            return 'unknown', 'unknown'
        mime = raw.partition(';')[0].strip().lower()
        if mime == 'application/json':
            return 'json', 'json'
        if re.fullmatch(r"application/[!#$%&'*+.^_`|~0-9a-z-]+\+json", mime):
            return 'json', 'json_suffix'
        if mime == 'text/html':
            return 'html', 'other'
        return ('other' if mime else 'unknown'), 'other' if mime else 'unknown'
    except Exception:
        return 'unknown', 'unknown'


def _site_diagnostic_headers(error):
    headers = error.headers
    if headers is None:
        return 'unknown', False, None
    try:
        response_type, _ = _site_content_type(headers)
        challenge = isinstance(headers.get('CF-Mitigated'), str) and headers.get('CF-Mitigated').strip().lower() == 'challenge'
        request_id = headers.get('CF-Ray') or headers.get('X-Request-ID')
        if not isinstance(request_id, str) or len(request_id) > 128 or not re.fullmatch(r'[A-Za-z0-9._:-]+', request_id):
            request_id = None
        return response_type, challenge, request_id
    except Exception:
        return 'unknown', False, None


def _site_host(value):
    try:
        host = (urlsplit(value).hostname or '').lower().rstrip('.')
        return host if len(host) <= 253 and re.fullmatch(r'[a-z0-9.-]+', host) else 'unknown'
    except (TypeError, ValueError):
        return 'unknown'


def _site_failure_reason(status, response_type, challenge):
    if status == 'site_scope':
        return 'known_site_scope_error'
    if status == 'site_operator':
        return 'known_site_operator_error'
    if status == 'site_grant_changed':
        return 'known_site_grant_changed_error'
    if challenge:
        return 'explicit_challenge_header'
    if response_type == 'html':
        return 'html_response_source_unknown'
    return 'source_unknown'


def conflict():
    return HTTPException(409, '设置已更新，请刷新后重新提交。')


class ServiceStore:
    def __init__(self, db, role='api'):
        self.db, self.role = db, role

    def read_targets(self):
        """发布接口只需要当前修订和公开目标，避免读取凭据。"""
        with self.db() as conn:
            row = conn.execute('SELECT revision,targets FROM service_config WHERE singleton').fetchone()
            return row['revision'], row['targets'], {}

    def read(self):
        view = 'service_directory' if self.role=='api' else 'service_publication'
        with self.db() as conn, conn.transaction():
            row = conn.execute('SELECT revision,targets FROM service_config FOR SHARE').fetchone()
            values = {r['field']: (r['sealed'] or True) if r['configured'] else None
                      for r in conn.execute(f'SELECT * FROM {view}')}
            return row['revision'], row['targets'], values

    def save(self, revision, public, changes):
        with self.db() as conn, conn.transaction():
            prior = conn.execute('SELECT targets FROM service_config WHERE singleton FOR UPDATE').fetchone()['targets']
            if prior.get('r2_download_bucket') != public.get('r2_download_bucket'):
                if conn.execute('SELECT 1 FROM r2_legacy').fetchone():
                    raise HTTPException(409, '已有历史下载任务的存储位置无法更改。')
            if not conn.execute("UPDATE service_config SET revision=revision+1,targets=%s,checks='{}' WHERE revision=%s",
                                (Jsonb(public),revision)).rowcount:
                raise conflict()
            for field,value in changes.items():
                conn.execute('INSERT INTO service_secrets(field,sealed) VALUES(%s,%s) '
                             'ON CONFLICT(field) DO UPDATE SET sealed=%s',(field,value,value))

    def check(self, revision, name=None, status=None):
        with self.db() as conn:
            if name and not conn.execute('UPDATE service_config SET checks=checks||%s WHERE revision=%s',
                                         (Jsonb({name:status}),revision)).rowcount:
                raise conflict()
            row=conn.execute('SELECT checks FROM service_config WHERE revision=%s',(revision,)).fetchone()
            return row['checks'] if row else {}

    def worker(self):
        from .publish_pg.repository import PostgresPublishStore
        with self.db() as conn:
            return PostgresPublishStore(conn).capability()


def keyring():
    keys={}
    try:
        for entry in os.environ.get('WVB_SERVICE_CONFIG_KEYS','').split(','):
            version,encoded=entry.strip().split(':',1)
            material=base64.b64decode(encoded+'='*(-len(encoded)%4),altchars=b'-_',validate=True)
            if not re.fullmatch('[a-zA-Z0-9_-]{1,32}',version) or version in keys or len(material)!=32:
                return {}
            keys[version]=AESGCM(material)
    except ValueError:
        return {}
    return keys


def crypt(field,value,*,seal):
    keys=keyring()
    aad=f'wvb:service:v1:{field.split("_")[0]}:{field}'.encode()
    try:
        if seal:
            version=next(iter(keys))
            nonce=os.urandom(12)
            return version+':'+base64.b64encode(nonce+keys[version].encrypt(nonce,value.encode(),aad)).decode()
        version,encoded=value.split(':',1)
        data=base64.b64decode(encoded,validate=True)
        return keys[version].decrypt(data[:12],data[12:],aad).decode()
    except Exception:
        raise HTTPException(503,'服务配置密钥不可用。') from None


def target_value(field,value):
    if field=='site_base_url':
        return site_origin(value) or value or ''
    if field=='bunny_library' and value=='mock-library':
        return ''
    return value or ''


def inherits(base,public,field):
    target=PAIRS[field.split('_')[0]][0]
    return target not in public or target_value(target,public[target])==target_value(target,getattr(base,target))


def configured_fields(base,public,sealed):
    result={}
    for field in PRIVATE:
        if field in sealed:
            result[field]=bool(sealed[field])
        elif field in DIRECTORY:
            result[field]=inherits(base,public,field) and bool(getattr(base,DIRECTORY[field]))
        else:
            # Compose supplies only presence bits for publisher-only environment values.
            result[field]=inherits(base,public,field) and os.getenv('WVB_HAS_'+field.upper())=='1'
    return result


def effective(base,state,role,*,directory=None):
    revision,public,sealed=state
    overrides={field:value or None for field,value in public.items() if field in PUBLIC}
    if 'bunny_library' in public:
        overrides['bunny_library']=public['bunny_library'] or 'mock-library'
    if role not in ('api','publish'):
        raise ValueError('unknown service role')
    for field in DIRECTORY if role=='api' else WORKER:
        if role=='api' and directory is not None and not field.startswith(directory+'_'):
            overrides[DIRECTORY[field]]=None
            continue
        if field in sealed:
            overrides[DIRECTORY.get(field,field)]=crypt(field,sealed[field],seal=False) if sealed[field] else None
        elif not inherits(base,public,field):
            overrides[DIRECTORY.get(field,field)]=None
    return replace(base,**overrides,service_revision=revision)


class RequestSettings:
    """Pin one effective configuration to the entire ASGI request."""
    def __init__(self, base):
        self.current=ContextVar('connection_settings',default=base)

    def __getattr__(self,name):
        return getattr(self.current.get(),name)


def validate(public):
    site=public.get('site_base_url')
    if site:
        if not site_origin(site):
            raise ValueError
        public['site_base_url']=site_origin(site)
    for field,pattern in [('bunny_library',r'[1-9][0-9]{0,18}'),('r2_account',r'[0-9a-f]{32}')]:
        if public.get(field) and not re.fullmatch(pattern,public[field]):
            raise ValueError
    for field in ['r2_download_bucket','r2_image_bucket']:
        if public.get(field) and not r2_bucket(public[field]):
            raise ValueError
    if public.get('r2_image_domain'):
        public['r2_image_domain']=image_domain(public['r2_image_domain'].removesuffix('/'))


def prepare_changes(base,previous,sealed,values,clear,replace_both):
    public=dict(previous)
    changes=dict.fromkeys(clear)
    if values.get('bunny_access_key') and not values.get('bunny_directory_access_key'):
        values = {**values, 'bunny_directory_access_key': values['bunny_access_key']}
    if 'bunny_access_key' in clear and 'bunny_directory_access_key' not in clear:
        clear = [*clear, 'bunny_directory_access_key']
        changes['bunny_directory_access_key'] = None
    configured=configured_fields(base,previous,sealed)
    for field,value in values.items():
        if not isinstance(value,str) or len(value)>4096:
            raise ValueError
        if field in PUBLIC:
            public[field]=value.strip()
        elif field not in PRIVATE and field not in SHARED:
            raise ValueError
        elif value and (field in changes or not re.fullmatch('[!-~]+',value)):
            raise ValueError
    # 仅校验编辑的连接，保护历史私有桶。
    edited={k:public[k] for k in PUBLIC if k in values}
    validate(edited)
    public.update(edited)
    if public.get('r2_image_bucket') and 'r2_image_bucket' in edited and public['r2_image_bucket'] == public.get('r2_download_bucket', base.r2_download_bucket):
        raise ValueError
    for service,(target,first,second) in PAIRS.items():
        old=target_value(target,previous.get(target,getattr(base,target)))
        new=public.get(target,old)
        moved=target in values and old!=new
        shared=values.get(service+'_api_key') if service!='r2' else None
        pair=(first,second)
        explicit=any(values.get(k) or k in clear for k in pair)
        marker=service+'_shared'
        if shared:
            if not new or explicit or (not moved and any(configured[k] for k in pair)
                                       and not previous.get(marker) and service not in replace_both):
                raise ValueError
            public[marker]=True
        elif service == 'bunny' and values.get(first) and values.get(first) == values.get(second):
            public[marker] = True
        elif moved or explicit:
            public.pop(marker,None)
        if shared or any(values.get(k) for k in pair):
            # Even a credentials-only update must not follow a future environment target.
            pinned={target:new}
            validate(pinned)
            public.update(pinned)
        for field in pair:
            value=shared or values.get(field)
            if value:
                if target in values and not new:
                    raise ValueError
                changes[field]=crypt(field,value,seal=True)
            elif moved:
                changes[field]=None
    return public,changes


def read_probe(name,cfg,*,s3=None):
    if name not in CHECKS:
        raise ValueError('unsupported check')
    if name=='site':
        if not site_origin(cfg.site_base_url) or not cfg.site_script_token:
            raise ValueError
        read_catalog(site_origin(cfg.site_base_url),cfg.site_script_token)
    elif name=='bunny':
        if not cfg.bunny_access_key or not re.fullmatch(r'[1-9][0-9]{0,18}',cfg.bunny_library):
            raise ValueError
        BunnyStream(cfg.bunny_access_key).list_collections(cfg.bunny_library)
    else:
        from .publish_capability import original_endpoint
        bucket=cfg.r2_image_bucket if name=='image' else cfg.r2_download_bucket
        if not (re.fullmatch('[0-9a-f]{32}',cfg.r2_account or '') and cfg.r2_key_id and cfg.r2_secret_key and r2_bucket(bucket)):
            raise ValueError
        if name=='image':
            image_domain(cfg.r2_image_domain)
        if s3 is None:
            from boto3 import client
            from botocore.config import Config
            s3=client('s3',endpoint_url=original_endpoint(cfg),region_name='auto',aws_access_key_id=cfg.r2_key_id,
                      aws_secret_access_key=cfg.r2_secret_key,config=Config(connect_timeout=4,read_timeout=6,retries={'total_max_attempts':1},s3={'addressing_style':'path'}))
        try:
            s3.head_bucket(Bucket=bucket)
            rows=s3.list_objects_v2(Bucket=bucket,MaxKeys=1).get('Contents',[])
            if not rows:
                return 'empty'
            s3.head_object(Bucket=bucket,Key=rows[0]['Key'])
        finally:
            s3.close()
    return 'readable'


def site_forbidden(error: HTTPError, *, details=None) -> str:
    reasons = {
        'script publish token scope rejected': 'site_scope',
        'script key operator is unavailable': 'site_operator',
        'script key operator is not authorized': 'site_operator',
        'script key operator binding is invalid': 'site_operator',
        'script key authorization changed': 'site_grant_changed',
    }
    try:
        with error:
            response_type, mime_kind = _site_content_type(error.headers)
            if details is not None:
                details['response_type'] = mime_kind
            if response_type == 'html':
                if details is not None:
                    details['unrecognized_reason'] = 'response_not_json'
                return 'site_html'
            if response_type != 'json':
                if details is not None:
                    details['unrecognized_reason'] = 'response_not_json'
                return 'forbidden'
            body = error.read(4097)
            if len(body) > 4096:
                if details is not None:
                    details['unrecognized_reason'] = 'response_too_large'
                return 'forbidden'
            if not body:
                if details is not None:
                    details['unrecognized_reason'] = 'empty_response'
                return 'forbidden'
            payload = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        if details is not None:
            details['unrecognized_reason'] = 'response_decode_failed'
        return 'forbidden'
    except (OSError, ProtocolError, ValueError, RecursionError):
        if details is not None:
            details['unrecognized_reason'] = 'response_read_or_parse_failed'
        return 'forbidden'
    except Exception:
        if details is not None:
            details['unrecognized_reason'] = 'response_read_or_parse_failed'
        return 'forbidden'
    if isinstance(payload, dict) and payload.get('code') == -1006 and payload.get('data') is None:
        message = payload.get('message')
        if isinstance(message, str):
            status = reasons.get(message)
            if status:
                if details is not None:
                    details['unrecognized_reason'] = 'known_site_error'
                return status
            if details is not None:
                details['unrecognized_reason'] = 'known_error_unmatched'
            return 'forbidden'
    if details is not None:
        details['unrecognized_reason'] = 'response_structure_unmatched'
    return 'forbidden'


def probe_failure(exc, name=None, *, site_details=None):
    if isinstance(exc,HTTPException):
        return 'key_unavailable'
    if isinstance(exc,HTTPError):
        if name == 'site' and exc.code == 403:
            return site_forbidden(exc, details=site_details)
        code=exc.code
    elif isinstance(exc,(URLError,OSError,ProtocolError)):
        return 'network'
    elif isinstance(exc,ValueError):
        return 'response'
    else:
        from botocore.exceptions import ClientError, HTTPClientError, ConnectionError as S3ConnectionError
        if isinstance(exc,(HTTPClientError,S3ConnectionError)):
            return 'network'
        if not isinstance(exc,ClientError):
            return 'failed'
        code=exc.response.get('ResponseMetadata',{}).get('HTTPStatusCode')
    return {401:'auth',403:'forbidden',404:'not_found',429:'limited'}.get(code,'response')


def r2_status(name,cfg,configured,repo):
    image=name=='image'
    bucket=cfg.r2_image_bucket if image else cfg.r2_download_bucket
    if image and not bucket and not cfg.r2_image_domain:
        return 'unused'
    if not r2_bucket(bucket):
        return 'bucket'
    if image:
        if bucket==cfg.r2_download_bucket:
            return 'same_bucket'
        try:
            domain=image_domain(cfg.r2_image_domain)
        except ValueError:
            return 'domain'
    if not re.fullmatch('[0-9a-f]{32}',cfg.r2_account or ''):
        return 'account'
    if not configured['r2_key_id'] or not configured['r2_secret_key']:
        return 'r2_keys'
    worker=repo.worker()
    if not worker:
        return 'offline'
    if worker.revision!=cfg.service_revision:
        return 'stale'
    if worker.r2_account!=cfg.r2_account:
        return 'mismatch'
    if image:
        if (bucket,domain)!=(worker.target.image_bucket,worker.target.image_domain):
            return 'mismatch'
        if bucket==worker.target.download_bucket:
            return 'same_bucket'
    elif bucket!=worker.target.download_bucket:
        return 'mismatch'
    if not worker.r2_credentials:
        return 'worker_keys'
    return 'pending'


def r2_target(name,cfg):
    # Environment-only changes can leave the service revision unchanged.
    try:
        if name=='image':
            fields=(cfg.r2_account,cfg.r2_image_bucket,image_domain(cfg.r2_image_domain))
        else:
            fields=(cfg.r2_account,cfg.r2_download_bucket)
        return sha256('\0'.join((name,*fields)).encode()).hexdigest()
    except (TypeError,ValueError):
        return None


def run_checks(repo,settings):
    for name,status in repo.check(settings.service_revision).items():
        if name in ('original','image') and isinstance(status,dict) and status.get('status')=='pending':
            try:
                if not status.get('target') or status['target']!=r2_target(name,settings):
                    result='mismatch'
                else:
                    result=read_probe(name,settings)
            except Exception as exc:
                result=probe_failure(exc)
            repo.check(settings.service_revision,name,{**status,'status':result})


def connection_router(repo,authorize,base,probe=read_probe):
    router=APIRouter(prefix='/api/settings/connections')

    def describe(revision,public,sealed,checks):
        targets={key:target_value(key,public.get(key,getattr(base,key))) for key in PUBLIC}
        configured=configured_fields(base,public,sealed)
        for name in ('original','image'):
            record=checks.get(name)
            if isinstance(record,dict):
                cfg=effective(base,(revision,public,sealed),'api',directory='')
                if record.get('target')!=r2_target(name,cfg):
                    checks[name]='mismatch'
                elif record.get('status')=='pending':
                    checks[name]=r2_status(name,cfg,configured,repo)
                else:
                    checks[name]=record.get('status','failed')
            elif record in ('pending','readable','empty','disabled'):
                checks.pop(name)  # Older results were not bound to a target.
        return dict(revision=revision,values=targets,configured=configured,writable=bool(keyring()),
                    shared={name:public.get(name+'_shared') is True for name in SHARED.values()},checks=checks)

    @router.get('')
    def read(request:Request):
        authorize(request)
        revision,public,sealed=repo.read()
        return describe(revision,public,sealed,repo.check(revision) if isinstance(repo,ServiceStore) else {})

    @router.put('')
    async def update(request:Request):
        authorize(request)
        revision,public,sealed=repo.read()
        try:
            body=await request.json()
            if not isinstance(body,dict) or type(body.get('revision')) is not int:
                raise ValueError
            if body['revision']!=revision:
                raise conflict()
            values,clear=body.get('values',{}),body.get('clear',[])
            if not isinstance(values,dict) or not isinstance(clear,list) or not set(clear)<=set(PRIVATE):
                raise ValueError
            replace_both=body.get('replaceBoth',[])
            if not isinstance(replace_both,list) or not set(replace_both)<=set(SHARED.values()):
                raise ValueError
            public,changes=prepare_changes(base,public,sealed,values,clear,replace_both)
        except (ValueError,TypeError):
            raise HTTPException(422,'检查 HTTPS 地址、库编号、账户、独立桶名和密钥格式。') from None
        if not keyring():
            raise HTTPException(503,'服务配置密钥不可用。')
        result=describe(revision+1,public,{**sealed,**changes},{})
        repo.save(revision,public,changes)
        return result

    @router.post('/{name}/check')
    def check(name:str, request:Request, revision:int):
        authorize(request)
        if name not in CHECKS:
            raise HTTPException(404)
        state=repo.read()
        if revision != state[0]:
            raise conflict()
        if not keyring():
            raise HTTPException(503,'独立服务配置密钥未就绪，当前只读。')
        started = monotonic()
        checked_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        diagnostic_id = uuid4().hex
        cfg = None
        stage = 'local_configuration'
        upstream_status = None
        response_type, challenge, request_id = 'unknown', False, None
        site_details = {}
        had_upstream_error = False
        try:
            cfg=effective(base,state,'api',directory=name)
            if name in ('original','image'):
                status=r2_status(name,cfg,configured_fields(base,state[1],state[2]),repo)
            elif name=='site' and not site_origin(cfg.site_base_url):
                status='site_url'
            elif name=='bunny' and not re.fullmatch('[1-9][0-9]{0,18}',cfg.bunny_library):
                status='library'
            elif not (cfg.site_script_token if name=='site' else cfg.bunny_access_key):
                status='directory_key'
            else:
                if name == 'site':
                    stage = 'upstream_request'
                status=probe(name,cfg) or 'readable'
        except Exception as exc:
            if name == 'site':
                if isinstance(exc, HTTPError):
                    had_upstream_error = True
                    upstream_status = exc.code if type(exc.code) is int else None
                    response_type, challenge, request_id = _site_diagnostic_headers(exc)
                    if name == 'site' and upstream_status == 403:
                        response_type, mime_kind = _site_content_type(exc.headers)
                        site_details['response_type'] = mime_kind
                    stage = 'upstream_http'
                elif isinstance(exc, (URLError, OSError, ProtocolError)):
                    stage = 'network'
                elif isinstance(exc, ValueError):
                    stage = 'response_parse'
                elif isinstance(exc, HTTPException):
                    stage = 'local_configuration'
                else:
                    stage = 'other_failure'
            status=probe_failure(exc,name,site_details=site_details if name=='site' else None)
        diagnostic = None
        if name == 'site':
            if status != 'readable':
                payload = {
                    'event': 'site_metadata_check_failure', 'diagnostic_id': diagnostic_id,
                    'timestamp': checked_at, 'duration_ms': round((monotonic() - started) * 1000),
                    'target_host': _site_host(cfg.site_base_url if cfg else base.site_base_url),
                    'method': 'GET', 'path': '/api/script/meta', 'failure_stage': stage,
                    'upstream_status': upstream_status, 'category': status,
                    'response_type': response_type, 'challenge': challenge,
                    'upstream_request_id': request_id,
                }
                if had_upstream_error and upstream_status == 403:
                    payload['unrecognized_reason'] = site_details.get('unrecognized_reason', 'unknown')
                    payload['response_mime'] = site_details.get('response_type', 'unknown')
                _check_log.info('%s', json.dumps(payload, separators=(',', ':'), sort_keys=True))
            if had_upstream_error and upstream_status == 403:
                reason = _site_failure_reason(status, response_type, challenge)
                diagnostic = {'id': diagnostic_id, 'time': checked_at, 'step': stage, 'reason': reason}
        if isinstance(repo,ServiceStore):
            record={'status':status,'target':r2_target(name,cfg)} if status in ('pending','disabled') else status
            repo.check(state[0],name,record)
        result = {'status':status,'revision':revision}
        if diagnostic is not None:
            result['diagnostic'] = diagnostic
        return result
    return router
