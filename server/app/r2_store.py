"""存储目标、用途授权与默认路由。管理进程只读取授权证明，不接触对象凭据。"""
from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .connection_settings import conflict
from .publish_jobs.snapshot import image_domain, r2_bucket


class Grant(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    ref: UUID
    providerAccount: str = Field(pattern='^[0-9a-f]{32}$')
    purpose: Literal['bucket_create', 'original_write', 'image_write', 'gateway_read']
    bucket: str | None = None
    access: Literal['private', 'gateway', 'public'] | None = None
    domain: str | None = None
    identity: UUID
    generation: int = Field(gt=0)
    scope: Literal['Workers R2 Storage Write', 'Object Read Only', 'Object Read & Write']
    verified: bool
    keyFingerprint: str = Field(pattern='^[0-9a-f]{64}$')
    privateConfirmed: bool = False
    domainConfirmed: bool = False
    tlsConfirmed: bool = False
    isolatedReader: bool = False
    legacy: bool = False
    historical: tuple[str, ...] = ()
    validUntil: AwareDatetime


def grants():
    path = os.getenv('WVB_R2_GRANTS_FILE')
    if not path:
        return {}
    try:
        with Path(path).open('rb') as source:
            raw = source.read(262145)
        if len(raw) > 262144:
            return {}
        entries = TypeAdapter(list[Grant]).validate_json(raw)
    except (OSError, ValidationError):
        return {}
    result = {entry.ref: entry for entry in entries if entry.validUntil > datetime.now(UTC) and entry.verified}
    if len({entry.ref for entry in entries}) != len(entries):
        return {}
    for entry in result.values():
        if entry.purpose in ('gateway_read', 'bucket_create') and any(
                (other.identity == entry.identity or other.keyFingerprint == entry.keyFingerprint)
                and other.ref != entry.ref for other in entries):
            return {}
    return result


def permitted(grant, account, purpose, target=None):
    if not grant or grant.purpose != purpose or grant.providerAccount != account:
        return False
    if purpose == 'bucket_create':
        return grant.scope == 'Workers R2 Storage Write' and not grant.legacy and not any((target, grant.bucket, grant.domain, grant.access))
    if purpose == 'gateway_read':
        if grant.legacy or grant.scope != 'Object Read Only':
            return False
    elif grant.scope != 'Object Read & Write':
        return False
    if not target or (grant.bucket, grant.access, grant.domain) != (target['name'], target['access'], target['domain']):
        return False
    if grant.access != 'public' and not grant.privateConfirmed:
        return False
    if purpose != 'original_write' and (not grant.domainConfirmed or not grant.tlsConfirmed or not grant.domain):
        return False
    if purpose == 'gateway_read' and not grant.isolatedReader:
        return False
    return target['access'] in {'gateway_read': ('gateway',), 'original_write': ('private', 'gateway'),
                                'image_write': ('public', 'gateway')}[purpose]


def lock(conn, revision=None):
    mode = ' FOR UPDATE' if revision is not None else ' FOR SHARE'
    row = conn.execute('SELECT revision,targets FROM service_config WHERE singleton' + mode).fetchone()
    if revision is not None and revision != row['revision']:
        raise conflict()
    return row


def advance(conn):
    conn.execute("UPDATE service_config SET revision=revision+1, checks='{}' WHERE singleton")


def register(conn, account_id, name, label, access, domain, revision):
    existing = conn.execute('SELECT id,registered FROM r2_buckets WHERE account_id=%s AND name=%s FOR UPDATE',
                            (account_id,name)).fetchone()
    if existing:
        bucket_id = existing['id']
        conn.execute('UPDATE r2_buckets SET label=%s,registered=true WHERE id=%s',(label,bucket_id))
        current = conn.execute('''SELECT id,access,domain FROM r2_targets WHERE bucket_id=%s
                                  ORDER BY revision DESC LIMIT 1''',(bucket_id,)).fetchone()
        if current and (current['access'],current['domain']) == (access,domain):
            return current['id']
    else:
        bucket_id = uuid4()
        conn.execute('INSERT INTO r2_buckets(id,account_id,name,label) VALUES (%s,%s,%s,%s)',
                     (bucket_id, account_id, name, label))
    target_id = uuid4()
    conn.execute('INSERT INTO r2_targets(id,bucket_id,revision,access,domain) VALUES (%s,%s,%s,%s,%s)',
                 (target_id, bucket_id, revision, access, domain))
    return target_id


def current_route_uses_bucket(conn, bucket_id):
    row = conn.execute('''SELECT
        EXISTS(SELECT 1 FROM publish_image_defaults d
          JOIN r2_route_sets r ON r.id=d.route_set_id
          JOIN r2_targets t ON t.bucket_id=%s AND (
            t.id=r.video_target OR t.id::text=r.cover->>'targetId' OR t.id::text=r.shots->>'targetId')
          WHERE d.singleton)
        OR EXISTS(SELECT 1 FROM publish_image_defaults d CROSS JOIN r2_legacy l
          JOIN r2_targets t ON t.bucket_id=%s AND t.id IN (l.original_target,l.image_target)
          WHERE d.singleton AND d.route_set_id IS NULL) AS used''',(bucket_id,bucket_id)).fetchone()
    return bool(row['used'])


def complete_legacy(conn, legacy, revision):
    """Only fill never-bound purposes. A tombstone or an explicit choice always wins."""
    evidence = grants()
    if not evidence:
        return False
    changed = False
    for purpose, tid in (('original_write', legacy['original_target']), ('image_write', legacy['image_target'])):
        if not tid:
            continue
        target = conn.execute('''SELECT b.id,b.account_id,b.name,t.access,t.domain FROM r2_targets t
            JOIN r2_buckets b ON b.id=t.bucket_id JOIN r2_accounts a ON a.id=b.account_id
            WHERE t.id=%s AND a.provider_account=%s
            AND NOT EXISTS (SELECT 1 FROM r2_credential_bindings WHERE bucket_id=b.id AND purpose=%s)
            AND NOT EXISTS (SELECT 1 FROM r2_targets newer WHERE newer.bucket_id=b.id AND newer.revision>t.revision)''',
            (tid,legacy['provider_account'],purpose)).fetchone()
        if not target:
            continue
        matches = [g for g in evidence.values() if g.legacy and permitted(g,legacy['provider_account'],purpose,target)]
        if len(matches)==1:
            conn.execute('''INSERT INTO r2_credential_bindings(id,account_id,bucket_id,purpose,credential_ref,revision)
                VALUES (%s,%s,%s,%s,%s,%s)''', (uuid4(),target['account_id'],target['id'],purpose,matches[0].ref,revision+1))
            changed = True
    if changed:
        advance(conn)
    return changed


def import_legacy(conn, base, service):
    """Called with the service singleton locked. No secret reads, no job rewrites."""
    legacy = conn.execute('SELECT * FROM r2_legacy').fetchone()
    if legacy:
        if complete_legacy(conn,legacy,service['revision']):
            service['revision'] += 1
        return
    def value(name):
        return service['targets'].get(name, getattr(base, name)) or None
    account, revision = value('r2_account'), service['revision']
    video, pictures = r2_bucket(value('r2_download_bucket')), r2_bucket(value('r2_image_bucket'))
    try:
        domain = image_domain((value('r2_image_domain') or '').removesuffix('/'))
    except ValueError:
        domain = None
    mapped = {}
    if re.fullmatch('[0-9a-f]{32}', account or ''):
        conn.execute('INSERT INTO r2_accounts VALUES (%s,%s,%s) ON CONFLICT DO NOTHING', (uuid4(), account, '原 R2 账户'))
        aid = conn.execute('SELECT id FROM r2_accounts WHERE provider_account=%s', (account,)).fetchone()['id']
        for purpose, name, access, host in [('original_write', video, 'private', None), ('image_write', pictures, 'public', domain)]:
            if not name or (access == 'public' and (not host or name == video)):
                continue
            if conn.execute('SELECT 1 FROM r2_buckets WHERE account_id=%s AND name=%s', (aid,name)).fetchone():
                continue
            if host and conn.execute('SELECT 1 FROM r2_targets WHERE domain=%s', (host,)).fetchone():
                continue
            target = register(conn, aid, name, name[:36], access, host, revision)
            mapped[purpose] = target
            matches = [g for g in grants().values() if g.legacy and permitted(g,account,purpose,
                       dict(name=name,access=access,domain=host))]
            if len(matches)==1:
                conn.execute('''INSERT INTO r2_credential_bindings(id,account_id,bucket_id,purpose,credential_ref,revision)
                    SELECT %s,%s,bucket_id,%s,%s,%s FROM r2_targets WHERE id=%s''',
                    (uuid4(),aid,purpose,matches[0].ref,revision,target))
    if not mapped:
        return
    conn.execute('''INSERT INTO r2_legacy(provider_account,original_target,image_target,imported_revision)
        VALUES (%s,%s,%s,%s)''', (account,mapped.get('original_write'),mapped.get('image_write'),revision))
    if 'original_write' not in mapped:
        return
    defaults = conn.execute('SELECT * FROM publish_image_defaults WHERE singleton FOR UPDATE').fetchone()
    if defaults['route_set_id']:
        return
    for role in ('cover','shots'):
        route = defaults[role]
        route['directory'] = route.get('directory') or 'custom'
        if route['mode']=='r2':
            if 'image_write' not in mapped:
                return
            route['targetId'] = str(mapped['image_write'])
    rid = uuid4()
    conn.execute('INSERT INTO r2_route_sets VALUES (%s,%s,%s,%s,%s)',
                 (rid,defaults['revision'],mapped['original_write'],Jsonb(defaults['cover']),Jsonb(defaults['shots'])))
    conn.execute('UPDATE publish_image_defaults SET route_set_id=%s,cover=%s,shots=%s WHERE singleton',
                 (rid,Jsonb(defaults['cover']),Jsonb(defaults['shots'])))


def catalog(conn, revision):
    evidence = grants()
    bindings = conn.execute('''SELECT DISTINCT ON (account_id,bucket_id,purpose) * FROM r2_credential_bindings
                               ORDER BY account_id,bucket_id,purpose,revision DESC''').fetchall()
    by_key = {(row['account_id'], row['bucket_id'], row['purpose']): row for row in bindings if not row['cleared']}
    accounts = []
    for row in conn.execute('SELECT * FROM r2_accounts ORDER BY label,id'):
        binding = by_key.get((row['id'], None, 'bucket_create'))
        allowed = bool(binding and permitted(evidence.get(binding['credential_ref']), row['provider_account'], 'bucket_create'))
        accounts.append(dict(id=row['id'], providerAccount=row['provider_account'], label=row['label'],
                             managementConfigured=bool(binding), canCreate=allowed and os.getenv('WVB_R2_CREATE_ENABLED') == '1'))
    buckets = []
    rows = conn.execute('''SELECT DISTINCT ON (b.id) b.*,a.provider_account,t.id AS target,t.access,t.domain,
        c.status,c.payload FROM r2_buckets b JOIN r2_accounts a ON a.id=b.account_id JOIN r2_targets t ON t.bucket_id=b.id
        LEFT JOIN LATERAL (SELECT status,payload FROM r2_operations WHERE kind='check' AND account_id=b.account_id
          AND name=b.name ORDER BY created_at DESC LIMIT 1) c ON true WHERE b.registered ORDER BY b.id,t.revision DESC''').fetchall()
    for row in rows:
        refs = {}
        for purpose in ('original_write', 'image_write', 'gateway_read'):
            binding = by_key.get((row['account_id'], row['id'], purpose))
            if binding and permitted(evidence.get(binding['credential_ref']), row['provider_account'], purpose, row):
                refs[purpose] = str(binding['credential_ref'])
        proof = {'targetId': str(row['target']), 'bindings': refs,
                 'generations': {k:evidence[UUID(v)].generation for k,v in refs.items()}}
        checked = row['status'] in ('verified', 'empty') and row['payload'] == proof
        gateway = checked and 'gateway_read' in refs and 'image_write' in refs
        ready = ['video'] if checked and 'original_write' in refs else []
        if checked and 'image_write' in refs and (row['access'] == 'public' or gateway):
            ready.extend(['cover', 'shots'])
        buckets.append(dict(id=row['id'], accountId=row['account_id'], targetId=row['target'], label=row['label'],
                            name=row['name'], access=row['access'], domain=row['domain'], originalWrite='original_write' in refs,
                            imageWrite='image_write' in refs, gatewayReadConfigured='gateway_read' in refs,
                            gatewayReady=gateway, readyFor=ready, uses=[], proof=proof))
    defaults = conn.execute('''SELECT d.revision,d.cover,d.shots,r.video_target FROM publish_image_defaults d
        LEFT JOIN r2_route_sets r ON r.id=d.route_set_id WHERE d.singleton''').fetchone()
    media = None
    if defaults['video_target']:
        media = dict(serviceRevision=revision, defaultsRevision=defaults['revision'], videoTargetId=defaults['video_target'],
                     cover=defaults['cover'], shots=defaults['shots'])
        for bucket in buckets:
            if conn.execute('SELECT 1 FROM r2_targets WHERE id=%s AND bucket_id=%s',
                            (media['videoTargetId'],bucket['id'])).fetchone():
                bucket['uses'].append('video')
            for role in ('cover', 'shots'):
                if media[role].get('targetId') and conn.execute('SELECT 1 FROM r2_targets WHERE id=%s AND bucket_id=%s',
                            (media[role]['targetId'],bucket['id'])).fetchone():
                    bucket['uses'].append(role)
    return dict(serviceRevision=revision, defaultsRevision=defaults['revision'], accounts=accounts, buckets=buckets,
                media=media, blockers=[])


def describe(conn):
    service = lock(conn)
    view = catalog(conn, service['revision'])
    for bucket in view['buckets']:
        bucket.pop('proof')
        if bucket['uses'] and not set(bucket['uses']).issubset(bucket['readyFor']):
            view['blockers'].append(f"{bucket['label']} 的已保存去向仍保留，请补齐用途凭据、授权证明并重新核验。")
    if not view['media']:
        view['blockers'].append('尚未切换至多桶去向，现有连接与共享图片默认值保持不变。')
    return view


def save_routes(conn, body):
    row = conn.execute('SELECT revision FROM publish_image_defaults WHERE singleton FOR UPDATE').fetchone()
    if row['revision'] != body.defaultsRevision:
        raise conflict()
    route_id = uuid4()
    images = [Jsonb(image.model_dump(mode='json', exclude_none=True)) for image in (body.cover, body.shots)]
    conn.execute('''INSERT INTO r2_route_sets(id,defaults_revision,video_target,cover,shots) VALUES (%s,%s,%s,%s,%s)''',
                 (route_id, row['revision']+1, body.videoTargetId, *images))
    conn.execute('''UPDATE publish_image_defaults SET revision=revision+1,route_set_id=%s,cover=%s,shots=%s WHERE singleton''',
                 (route_id, *images))


def require_row(rows, field, value):
    row = next((item for item in rows if item[field] == value), None)
    if not row:
        raise HTTPException(404, '未找到存储目标。')
    return row
