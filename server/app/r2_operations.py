"""One-shot remote operations. Persist intent before leaving PostgreSQL."""
import json
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
from uuid import UUID

from .db import connect
from .publish_media.r2 import NoRedirect
from .publish_jobs.snapshot import r2_bucket
from .r2_store import grants, permitted, register, advance
from .r2_vault import client, credentials


def create(conn, row, *, reconcile=False):
    if os.getenv('WVB_R2_CREATE_ENABLED') != '1' or not r2_bucket(row['name']):
        return 'denied','CREATE_DENIED'
    binding = conn.execute('''SELECT * FROM r2_credential_bindings WHERE account_id=%s AND purpose='bucket_create'
                              ORDER BY revision DESC LIMIT 1''', (row['account_id'],)).fetchone()
    grant = grants().get(binding['credential_ref']) if binding and not binding['cleared'] else None
    if not permitted(grant,row['provider_account'],'bucket_create'):
        return 'denied','CREATE_TOKEN_REQUIRED'
    if conn.execute('SELECT 1 FROM r2_buckets WHERE account_id=%s AND name=%s',
                    (row['account_id'],row['name'])).fetchone():
        return 'denied','ALREADY_REGISTERED'
    token,_ = credentials(grant)
    url = f'https://api.cloudflare.com/client/v4/accounts/{grant.providerAccount}/r2/buckets'
    request = Request(url+'/'+row['name'] if reconcile else url,method='GET' if reconcile else 'POST',
                      data=None if reconcile else json.dumps({'name':row['name']}).encode(),
                      headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open(request,timeout=15) as result:
            data = json.loads(result.read(65536))
            if data.get('success') is True and data['result']['name'] == row['name']:
                return 'created','CREATED'
    except HTTPError as exc:
        exc.close()
        if not reconcile and exc.code in (401,403):
            return 'denied','CREATE_DENIED'
    return 'unknown','RECONCILE'


def probe(conn,row,settings):
    proof = row['payload']
    target = conn.execute('''SELECT b.name,t.access,t.domain FROM r2_targets t JOIN r2_buckets b ON t.bucket_id=b.id
        WHERE t.id=%s AND b.account_id=%s AND b.name=%s''',
        (UUID(proof['targetId']),row['account_id'],row['name'])).fetchone()
    evidence, empty = grants(), None
    for purpose, ref in proof['bindings'].items():
        grant = evidence.get(UUID(ref))
        if not permitted(grant,row['provider_account'],purpose,target) or grant.generation != proof['generations'][purpose]:
            return 'denied','SCOPE_MISMATCH'
        if purpose == 'gateway_read':
            continue  # The publisher never opens the reader's vault.
        s3 = client(grant,settings)
        try:
            s3.head_bucket(Bucket=grant.bucket)
            objects = s3.list_objects_v2(Bucket=grant.bucket,MaxKeys=1).get('Contents',[])
            empty = not objects
            if objects:
                s3.head_object(Bucket=grant.bucket, Key=objects[0]['Key'])
        finally:
            s3.close()
    if empty is None:
        return 'denied','NO_WRITER'
    return ('empty' if empty else 'verified'),'READ_ONLY'


def process(conn, settings=None):
    kind = 'check' if settings else 'create'
    with conn.transaction():
        row = conn.execute('''SELECT o.*,a.provider_account,s.revision AS current FROM r2_operations o
            JOIN r2_accounts a ON a.id=o.account_id CROSS JOIN service_config s
            WHERE o.kind=%s AND ((o.status='pending' AND NOT o.dispatched) OR
                 (o.kind='create' AND o.status='unknown' AND o.code='RECONCILE' AND o.dispatched
                  AND o.updated_at<clock_timestamp()-interval '30 seconds'))
            ORDER BY o.created_at LIMIT 1 FOR UPDATE OF o SKIP LOCKED''',(kind,)).fetchone()
        if not row:
            return False
        reconcile = row['dispatched']
        code = 'CHECK_RUNNING' if settings else ('MANUAL_REVIEW' if reconcile else 'RECONCILE')
        conn.execute("""UPDATE r2_operations SET dispatched=true,status='unknown',code=%s,updated_at=now()
                        WHERE request_id=%s""",(code,row['request_id']))
    try:
        if row['current'] != row['revision'] or settings and settings.service_revision != row['revision']:
            status,code = 'failed','STALE_REVISION'
        elif settings:
            status,code = probe(conn,row,settings)
        else:
            status,code = create(conn,row,reconcile=reconcile)
    except Exception as exc:
        response = getattr(exc,'response',None)
        if settings and isinstance(response,dict) and response.get('ResponseMetadata',{}).get('HTTPStatusCode') in (401,403):
            status,code = 'denied','CHECK_DENIED'
        else:
            status,code = ('failed','CHECK_FAILED') if settings else ('unknown','RECONCILE')
    if reconcile and status!='created':
        status,code = 'unknown','MANUAL_REVIEW'
    with conn.transaction():
        if status=='created':
            current = conn.execute('SELECT revision FROM service_config WHERE singleton FOR UPDATE').fetchone()
            payload = row['payload']
            try:
                if current['revision']!=row['revision']:
                    raise ValueError
                with conn.transaction():
                    register(conn,row['account_id'],row['name'],payload['label'],payload['access'],payload['domain'],row['revision']+1)
                    advance(conn)
            except Exception:
                status,code = 'unknown','REGISTER_EXISTING'
        conn.execute('''UPDATE r2_operations SET status=%s,code=%s,updated_at=now() WHERE request_id=%s''',
                     (status,code,row['request_id']))
    return True


if __name__ == '__main__':
    if os.getenv('WVB_R2_ROLE') != 'creator' or os.getenv('WVB_R2_CREATE_ENABLED') != '1':
        raise SystemExit('建桶功能未开启。')
    with connect(os.environ['WVB_DATABASE_URL']) as db:
        if db.execute('SELECT current_user AS role').fetchone()['role'] != 'wvb_r2_creator':
            raise SystemExit('建桶数据库角色不匹配。')
        while True:
            if not process(db):
                time.sleep(3)
