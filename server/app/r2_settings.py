"""Admin endpoints. Cloud credentials never cross this boundary."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import r2_store as store
from .drafts import Route
from .publish_jobs.snapshot import image_domain, validate_image_route_template


class Revision(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    serviceRevision: int = Field(strict=True, ge=0)


class Account(Revision):
    label: str = Field(min_length=1, max_length=36)
    providerAccount: str = Field(pattern='^[a-f0-9]{32}$')


class Binding(Revision):
    accountId: UUID
    bucketId: UUID | None = None
    purpose: Literal['original_write', 'image_write', 'gateway_read', 'bucket_create']
    credentialRef: UUID
    clear: StrictBool = False


class Check(Revision):
    requestId: UUID


class Bucket(Check):
    accountId: UUID
    name: str = Field(pattern='^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')
    label: str = Field(min_length=1, max_length=36)
    mode: Literal['create', 'link']
    access: Literal['private', 'public', 'gateway']
    domain: str | None = None


class BucketLabel(Revision):
    label: str = Field(min_length=1, max_length=36)


class UnregisterBucket(Revision):
    confirmed: StrictBool


class Media(Revision):
    defaultsRevision: int = Field(strict=True, ge=0)
    videoTargetId: UUID
    cover: Route
    shots: Route


def preview(view, body):
    if view['defaultsRevision'] != body.defaultsRevision:
        raise store.conflict()
    rows = []
    for role in ('video', 'cover', 'shots'):
        route = getattr(body, role, None)
        if route:
            if route.directory is None or (route.mode == 'site') != (route.targetId is None):
                raise HTTPException(422, 'INVALID_ROUTE')
            try:
                validate_image_route_template(route)
            except ValueError:
                raise HTTPException(422, 'INVALID_PATH') from None
            if route.mode == 'site':
                rows.append(dict(role=role, example='站点文件', visibility='站点托管', blockers=[]))
                continue
        target = store.require_row(view['buckets'], 'targetId', route.targetId if route else body.videoTargetId)
        gateway = target['access'] == 'gateway'
        blockers = []
        if role not in target['readyFor']:
            blockers.append('请配置该桶独立只读密钥并核验图片代理。' if gateway and route else '该桶用途不匹配或尚未核验。')
        if not route:
            example, visibility = target['name'] + '/works/…/episodes/…/original-…', '站内授权下载'
        else:
            if route.directory == 'work':
                folder = 'works/…'
            else:
                folder = route.path.replace('{workId}', '…')
                if '{workId}' not in route.path:
                    folder += '/w-…'
            name = 'cover.webp' if role == 'cover' else 'shot-….webp'
            path = f'images/…/{name}' if gateway else f'{folder}/{name}'
            example = f"https://{target['domain']}/{path}" if target['domain'] else '无图片入口'
            visibility = '仅图片代理展示' if gateway else '公开图片'
        rows.append(dict(role=role, example=example, visibility=visibility, blockers=blockers))
    return rows


def operation(row):
    return dict(requestId=row['request_id'], status=row['status'], code=row['code'])


def replay(conn, body, bucket_id=None):
    digest = hashlib.sha256(json.dumps([str(bucket_id), body.model_dump(mode='json')], sort_keys=True).encode()).hexdigest()
    prior = conn.execute('SELECT * FROM r2_operations WHERE request_id=%s', (body.requestId,)).fetchone()
    if prior and prior['digest'] != digest:
        raise HTTPException(409, 'REQUEST_CONFLICT')
    return prior, digest


def router(db, authorize, settings):
    routes = APIRouter(prefix='/api/settings/r2', dependencies=[Depends(authorize)])
    from .r2_credential_input import enabled, install
    install(routes,db)

    @contextmanager
    def session(write=None):
        with db() as conn, conn.transaction():
            try:
                service = conn.execute('SELECT revision,targets FROM service_config WHERE singleton FOR UPDATE').fetchone()
                if write is None:
                    store.import_legacy(conn, settings, service)
                if write is not None and service['revision'] != write.serviceRevision:
                    raise store.conflict()
                yield conn, service['revision']
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, 'DUPLICATE_STORAGE') from None

    @routes.get('')
    def read(request: Request):
        with session() as (conn, _):
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.post('/accounts')
    def add_account(body: Account, request: Request):
        with session(body) as (conn, _):
            conn.execute('INSERT INTO r2_accounts VALUES (%s,%s,%s)', (uuid4(), body.providerAccount, body.label))
            store.advance(conn)
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.put('/accounts/{account_id}')
    def rename(account_id: UUID, body: Account, request: Request):
        with session(body) as (conn, _):
            if not conn.execute('UPDATE r2_accounts SET label=%s WHERE id=%s AND provider_account=%s',
                                (body.label, account_id, body.providerAccount)).rowcount:
                raise HTTPException(409, 'ACCOUNT_CHANGED')
            store.advance(conn)
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.put('/bindings')
    def bind(body: Binding, request: Request):
        with session(body) as (conn, revision):
            view = store.catalog(conn, revision)
            account = store.require_row(view['accounts'], 'id', body.accountId)
            target = store.require_row(view['buckets'], 'id', body.bucketId) if body.bucketId else None
            if (body.purpose == 'bucket_create') != (target is None) or target and target['accountId'] != body.accountId:
                raise HTTPException(422, 'SCOPE_MISMATCH')
            if body.clear:
                prior = conn.execute('''SELECT credential_ref FROM r2_credential_bindings WHERE account_id=%s
                    AND bucket_id IS NOT DISTINCT FROM %s::uuid AND purpose=%s ORDER BY revision DESC LIMIT 1''',
                    (body.accountId, body.bucketId, body.purpose)).fetchone()
                if not prior or prior['credential_ref'] != body.credentialRef:
                    raise store.conflict()
            else:
                saved = conn.execute('SELECT * FROM r2_credential_refs WHERE ref=%s',(body.credentialRef,)).fetchone()
                if saved:
                    if (saved['account_id'],saved['bucket_id'],saved['purpose'])!=(body.accountId,body.bucketId,body.purpose):
                        raise HTTPException(422,'SCOPE_MISMATCH')
                    prior = conn.execute('''SELECT credential_ref,cleared FROM r2_credential_bindings WHERE account_id=%s
                        AND bucket_id IS NOT DISTINCT FROM %s::uuid AND purpose=%s ORDER BY revision DESC LIMIT 1''',
                        (body.accountId,body.bucketId,body.purpose)).fetchone()
                    if prior and not prior['cleared'] and prior['credential_ref'] != body.credentialRef:
                        grant = store.grants().get(body.credentialRef)
                        if (not store.permitted(grant,account['providerAccount'],body.purpose,target)
                                or (grant.keyFingerprint,grant.generation)!=(saved['fingerprint'],saved['generation'])):
                            raise HTTPException(422,'SCOPE_MISMATCH')
                elif not store.permitted(store.grants().get(body.credentialRef), account['providerAccount'], body.purpose, target):
                    raise HTTPException(422, 'SCOPE_MISMATCH')
            conn.execute('''INSERT INTO r2_credential_bindings(id,account_id,bucket_id,purpose,credential_ref,revision,cleared)
                VALUES (%s,%s,%s,%s,%s,%s,%s)''', (uuid4(), body.accountId, body.bucketId, body.purpose,
                                                  body.credentialRef, revision+1, body.clear))
            store.advance(conn)
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.post('/buckets', status_code=201)
    def bucket(body: Bucket, response: Response, request: Request):
        try:
            domain = image_domain((body.domain or '').removesuffix('/')) if body.access != 'private' else None
            if body.access == 'private' and body.domain:
                raise ValueError
        except ValueError:
            raise HTTPException(422, 'INVALID_DOMAIN') from None
        with session() as (conn, revision):
            prior, digest = replay(conn, body)
            if prior:
                return operation(prior)
            if revision != body.serviceRevision:
                raise store.conflict()
            view = store.catalog(conn, revision)
            account = store.require_row(view['accounts'], 'id', body.accountId)
            existing = next((b for b in view['buckets'] if (b['accountId'], b['name']) == (body.accountId, body.name)), None)
            if existing:
                if body.mode != 'link' or existing['access'] != 'private' or body.access != 'gateway':
                    raise HTTPException(409, 'DUPLICATE_BUCKET')
                conn.execute('INSERT INTO r2_targets VALUES (%s,%s,%s,%s,%s)',
                             (uuid4(), existing['id'], revision+1, body.access, domain))
            elif body.mode == 'create':
                if not account['canCreate']:
                    raise HTTPException(403, 'CREATE_TOKEN_REQUIRED')
                if domain and conn.execute('SELECT 1 FROM r2_targets WHERE domain=%s', (domain,)).fetchone():
                    raise HTTPException(409, 'DUPLICATE_DOMAIN')
                row = conn.execute('''INSERT INTO r2_operations(request_id,kind,account_id,name,revision,payload,status,digest)
                    VALUES (%s,'create',%s,%s,%s,%s,'pending',%s) RETURNING *''',
                    (body.requestId, body.accountId, body.name, revision,
                     Jsonb(dict(label=body.label, access=body.access, domain=domain)), digest)).fetchone()
                response.status_code = 202
                return operation(row)
            else:
                store.register(conn, body.accountId, body.name, body.label, body.access, domain, revision+1)
            store.advance(conn)
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.put('/buckets/{bucket_id}')
    def rename_bucket(bucket_id: UUID, body: BucketLabel, request: Request):
        with session(body) as (conn, _):
            store.require_row(store.catalog(conn, body.serviceRevision)['buckets'], 'id', bucket_id)
            conn.execute('UPDATE r2_buckets SET label=%s WHERE id=%s AND registered',
                         (body.label,bucket_id))
            store.advance(conn)
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.delete('/buckets/{bucket_id}')
    def unregister_bucket(bucket_id: UUID, body: UnregisterBucket, request: Request):
        if not body.confirmed:
            raise HTTPException(422,'CONFIRM_REQUIRED')
        with session(body) as (conn, _):
            store.require_row(store.catalog(conn, body.serviceRevision)['buckets'], 'id', bucket_id)
            if store.current_route_uses_bucket(conn,bucket_id):
                raise HTTPException(409,'BUCKET_IN_USE')
            conn.execute('UPDATE r2_buckets SET registered=false WHERE id=%s AND registered',(bucket_id,))
            store.advance(conn)
            return dict(store.describe(conn),credentialInput=enabled(request))

    @routes.post('/buckets/{bucket_id}/check', status_code=202)
    def check(bucket_id: UUID, body: Check):
        with session() as (conn, revision):
            prior, digest = replay(conn, body, bucket_id)
            if prior:
                return operation(prior)
            if revision != body.serviceRevision:
                raise store.conflict()
            target = store.require_row(store.catalog(conn, revision)['buckets'], 'id', bucket_id)
            if not any(k.endswith('_write') for k in target['proof']['bindings']):
                return dict(requestId=body.requestId, status='denied', code='SCOPE_MISMATCH')
            return operation(conn.execute('''INSERT INTO r2_operations(request_id,kind,account_id,name,revision,payload,status,digest)
                VALUES (%s,'check',%s,%s,%s,%s,'pending',%s) RETURNING *''',
                (body.requestId, target['accountId'], target['name'], revision, Jsonb(target['proof']), digest)).fetchone())

    @routes.get('/operations/{request_id}')
    def status(request_id: UUID):
        with db() as conn:
            row = conn.execute('SELECT * FROM r2_operations WHERE request_id=%s', (request_id,)).fetchone()
            if not row:
                raise HTTPException(404, 'UNKNOWN_OPERATION')
            return operation(row)

    @routes.post('/media/preview')
    def plan(body: Media):
        with session(body) as (conn, revision):
            return preview(store.catalog(conn, revision), body)

    @routes.put('/media')
    def save(body: Media, request: Request):
        with session(body) as (conn, revision):
            if any(r['blockers'] for r in preview(store.catalog(conn, revision), body)):
                raise HTTPException(422, 'TARGET_NOT_READY')
            store.save_routes(conn, body)
            return dict(store.describe(conn),credentialInput=enabled(request))

    return routes
