"""Resolve once at submission. Recheck the same identities at every remote boundary."""
from uuid import UUID
from hashlib import sha256
from urllib.parse import quote

from .publish_jobs.snapshot import Settings, Storage
from .publish_runtime import freeze_settings
from .r2_store import catalog, grants, permitted

GATEWAY_DRAFT_BLOCKER = ('站点草稿需要先读取图片网址，私有桶代理图片仅在批准公开后可读。'
                         '请将对应封面或截图改为站点托管后再提交草稿，或明确选择“公开发布”。')


def require_delivery_mode(config, make_public):
    if not make_public and any(t.access == 'gateway' for t in config.image_targets.values()):
        raise ValueError(GATEWAY_DRAFT_BLOCKER)


def has_original_writer(base):
    from .db import connect
    from .r2_vault import credentials
    with connect(base.database_url) as conn:
        rows = conn.execute('''SELECT t.access,t.domain,b.name,x.credential_ref,x.cleared
            FROM r2_targets t JOIN r2_buckets b ON t.bucket_id=b.id JOIN r2_accounts a ON a.id=b.account_id
            JOIN LATERAL (SELECT credential_ref,cleared FROM r2_credential_bindings WHERE bucket_id=b.id
                AND purpose='original_write' ORDER BY revision DESC LIMIT 1) x ON true
            WHERE a.provider_account=%s AND b.name=%s''',(base.r2_account,base.r2_download_bucket)).fetchall()
    evidence = grants()
    for row in rows:
        grant = evidence.get(row['credential_ref'])
        if not row['cleared'] and permitted(grant,base.r2_account,'original_write',row):
            try:
                credentials(grant,base)
                return True
            except Exception:
                continue
    return False


def client_factory(base):
    from .db import connect
    from .image_grants import register
    from .publish_media.r2 import R2Media, S3R2Client, RemoteError
    from .r2_vault import client

    def resolve_client(snapshot,claim,save,image,part_size):
        with connect(base.database_url) as conn:
            if not valid_job(conn,snapshot,base):
                raise ValueError('冻结的存储身份无法核验。')
            target = image.storage if image else snapshot.storage
            if image is not None and target is None and snapshot.image_account and snapshot.image_bucket:
                import boto3
                from botocore.config import Config
                from .publish_media.r2 import R2Media, S3R2Client
                if not base.r2_key_id or not base.r2_secret_key:
                    raise ValueError('R2 图片上传密钥尚未配置。')
                s3 = boto3.client(
                    's3',
                    endpoint_url=f'https://{snapshot.image_account}.r2.cloudflarestorage.com',
                    region_name='auto',
                    aws_access_key_id=base.r2_key_id,
                    aws_secret_access_key=base.r2_secret_key,
                    config=Config(connect_timeout=5, read_timeout=20,
                                  retries={'total_max_attempts': 1},
                                  s3={'addressing_style': 'path'}))
                key = image.object_key
                digest = sha256(f'{snapshot.image_account}/{snapshot.image_bucket}/{key}'.encode()).hexdigest()
                return R2Media(S3R2Client(s3), part_size, identity=digest)
            target = target or historical(conn,snapshot,image)
            grant = checked(conn,target)
        key = image.object_key if image else next(ep.object_key for ep in snapshot.episodes
                                                   if str(ep.episode_id)==claim.step.subject)
        digest = sha256(f'{target.account}/{target.bucket}/{key}'.encode()).hexdigest()
        if snapshot.storage and (claim.checkpoint.get('upload_id') or claim.checkpoint.get('phase')) and not claim.checkpoint.get('storage_identity'):
            raise ValueError('分片缺少目标身份。')

        def before_public(info):
            if target.access != 'gateway':
                return
            try:
                with connect(base.database_url) as conn:
                    checked(conn,target)
                    reader = grants()[target.reader_ref]
                    register(conn,snapshot,claim,image,info,reader.validUntil)
            except Exception:
                raise RemoteError('代理图片授权待核对。') from None

        try:
            s3 = client(grant,base)
        except Exception:
            raise ValueError('冻结的 R2 凭据不可用。') from None
        return R2Media(S3R2Client(s3),part_size,identity=digest,before_public=before_public)
    return resolve_client


def target_for(view, tid, role):
    bucket = next((b for b in view['buckets'] if b['targetId']==tid), None)
    if not bucket or role not in bucket['readyFor']:
        raise ValueError('R2 目标缺少对应凭据、访问范围证明或已完成的读检查。')
    account = next(a['providerAccount'] for a in view['accounts'] if a['id']==bucket['accountId'])
    purpose = 'original_write' if role=='video' else 'image_write'
    refs, generations = bucket['proof']['bindings'], bucket['proof']['generations']
    reader = refs.get('gateway_read') if role!='video' else None
    return Storage(account=account,target_id=tid,bucket_id=bucket['id'],bucket=bucket['name'],
                   endpoint=f'https://{account}.r2.cloudflarestorage.com',domain=bucket['domain'],
                   access=bucket['access'],purpose=purpose,ref=UUID(refs[purpose]),generation=generations[purpose],
                   reader_ref=UUID(reader) if reader else None,reader_generation=generations.get('gateway_read') if reader else None)


def resolve(conn, base, key, draft, defaults, revision, intent=None):
    if intent is not None:
        if not intent.get('storage_plan'):
            raise ValueError('旧准备记录缺少可证明的存储身份，待核对。')
        config = Settings.model_validate(intent['storage_plan'])
        if config.publication_id != publication_id(key) or config.bunny_library != base.bunny_library:
            raise ValueError('准备阶段的发布身份已变化。')
        for item in (config.storage,*config.image_targets.values()):
            checked(conn,item)
    else:
        images = {}
        needs_r2 = any(((draft.routes and getattr(draft.routes,role)) or getattr(defaults,role)).mode == 'r2'
                       for role in ('cover','shots'))
        view = catalog(conn,base.service_revision) if needs_r2 else None
        if needs_r2 and (not view or view['defaultsRevision'] != revision):
            raise ValueError('请先在全局图片设置中核对并保存 R2 图片桶。')
        for role in ('cover','shots'):
            pick = (draft.routes and getattr(draft.routes,role)) or getattr(defaults,role)
            if pick.mode == 'r2':
                tid = pick.targetId
                if not tid:
                    legacy = conn.execute('SELECT image_target FROM r2_legacy').fetchone()
                    tid = legacy['image_target'] if legacy else None
                if tid:
                    images['shot' if role == 'shots' else role] = target_for(view,tid,role)
                elif not base.r2_account or not base.r2_image_bucket or not base.r2_image_domain:
                    raise ValueError('请先保存 R2 图片账户、图片桶和 HTTPS 展示域名。')
        config = freeze_settings(base,defaults,revision).model_copy(update=dict(
            storage=None, route_set_id=None, download_bucket=None, image_targets=images,
            publication_id=publication_id(key)))
    if config.download_bucket:
        if not config.storage or (config.storage.account,config.download_bucket) != (base.r2_account,base.r2_download_bucket):
            raise ValueError('站点未核验该原片账户端点及下载桶，不能按当前下载合同发布。')
        if not config.route_set_id or not conn.execute('''SELECT 1 FROM r2_route_sets WHERE id=%s AND defaults_revision=%s AND video_target=%s''',
                                                         (config.route_set_id,config.image_defaults_revision,config.storage.target_id)).fetchone():
            raise ValueError('路由版本与原片目标不匹配。')
    for target in config.image_targets.values():
        checked(conn,target)
    return config


def publication_id(key):
    return f'{key.site}/{key.work_id}/{key.version}'


def checked(conn,item):
    if not item:
        raise ValueError('缺少冻结目标。')
    row = conn.execute('''SELECT a.provider_account,b.name,t.access,t.domain FROM r2_targets t
        JOIN r2_buckets b ON b.id=t.bucket_id JOIN r2_accounts a ON a.id=b.account_id
        WHERE t.id=%s AND b.id=%s''',(item.target_id,item.bucket_id)).fetchone()
    if not row or (row['provider_account'],row['name'],row['access'],row['domain']) != (
            item.account,item.bucket,item.access,item.domain) or item.endpoint != f'https://{item.account}.r2.cloudflarestorage.com':
        raise ValueError('冻结目标身份不匹配。')
    evidence = grants()
    def bound(purpose,ref,generation):
        grant = evidence.get(ref)
        binding = conn.execute('''SELECT credential_ref,cleared FROM r2_credential_bindings
            WHERE bucket_id=%s AND purpose=%s ORDER BY revision DESC LIMIT 1''',(item.bucket_id,purpose)).fetchone()
        if (not binding or binding['cleared'] or binding['credential_ref']!=ref
                or not permitted(grant,item.account,purpose,row) or grant.generation!=generation):
            raise ValueError('冻结凭据或授权范围已发生变化。')
        return grant
    if item.access=='gateway' and item.purpose=='image_write':
        bound('gateway_read',item.reader_ref,item.reader_generation)
    return bound(item.purpose,item.ref,item.generation)


def historical(conn, snapshot, image=None):
    # A current default or an equal bucket name cannot prove historical ownership.
    purpose = 'image_write' if image else 'original_write'
    matches = [g for g in grants().values() if g.legacy and g.purpose==purpose
               and publication_id(snapshot.key) in g.historical and g.bucket==(image.bucket if image else snapshot.download_bucket)
               and g.domain==(image.domain if image else None) and g.access==('public' if image else 'private')]
    if len(matches)!=1:
        raise ValueError('历史任务缺少唯一的账户与桶归属证明。')
    grant = matches[0]
    row = conn.execute('''SELECT b.id,t.id AS target FROM r2_legacy l JOIN r2_targets t
        ON t.id=CASE WHEN %s THEN l.image_target ELSE l.original_target END JOIN r2_buckets b ON b.id=t.bucket_id
        WHERE l.provider_account=%s''',(bool(image),grant.providerAccount)).fetchone()
    if not row:
        raise ValueError('历史目标未映射。')
    return Storage(account=grant.providerAccount,target_id=row['target'],bucket_id=row['id'],bucket=grant.bucket,
        endpoint=f'https://{grant.providerAccount}.r2.cloudflarestorage.com',domain=grant.domain,access=grant.access,
        purpose=purpose,ref=grant.ref,generation=grant.generation)


def valid_job(conn,snapshot,base):
    try:
        video = None
        if snapshot.download_bucket:
            video = snapshot.storage or historical(conn,snapshot)
            if (video.account,video.bucket,video.purpose) != (base.r2_account,snapshot.download_bucket,'original_write') or video.bucket != base.r2_download_bucket:
                return False
            checked(conn,video)
            if snapshot.storage and not conn.execute('''SELECT 1 FROM r2_route_sets WHERE id=%s
                    AND defaults_revision=%s AND video_target=%s''',
                    (snapshot.route_set_id,snapshot.image_defaults_revision,video.target_id)).fetchone():
                return False
            for ep in snapshot.episodes:
                identity = f'{ep.asset_id}:{ep.original.version}'
                if ep.media_revision:
                    identity += ':' + ep.media_revision
                if ep.object_key != f'{snapshot.work_root}/episodes/{ep.episode_id}/original-{sha256(identity.encode()).hexdigest()}':
                    return False
        for image in (snapshot.cover,*snapshot.gallery):
            if image.mode != 'r2':
                continue
            if not image.object_key or any(part in ('','.','..') or any(ch in part for ch in '\\%?#') for part in image.object_key.split('/') ):
                return False
            target = image.storage
            if target is None:
                if (snapshot.image_account, snapshot.image_bucket, snapshot.image_domain) != (
                        base.r2_account, image.bucket, image.domain):
                    return False
                if image.url != 'https://' + image.domain + '/' + quote(image.object_key,safe='/'):
                    return False
                continue
            if (target.bucket,target.domain,target.purpose) != (image.bucket,image.domain,'image_write'):
                return False
            if target.access == 'public' and video is not None and (target.account,target.bucket) == (video.account,video.bucket):
                return False
            if target.access == 'public':
                if image.url != 'https://' + target.domain + '/' + quote(image.object_key,safe='/'):
                    return False
            else:
                from .image_grants import matches
                from .drafts import EXT
                if not matches(image,snapshot.key.site,snapshot.key.work_id,snapshot.key.version,
                        [ep.model_dump(mode='json') for ep in snapshot.episodes],image.step_subject,
                        next(m for m,ext in EXT.items() if ext == image.extension)):
                    return False
                if conn.execute('''SELECT 1 FROM publish_steps s WHERE s.site=%s AND s.work_id=%s AND s.version=%s
                        AND s.kind='image' AND s.subject=%s AND s.status='succeeded' AND NOT EXISTS (
                            SELECT 1 FROM r2_active_image_ids g WHERE g.opaque_id=%s)''',
                        (snapshot.key.site,snapshot.key.work_id,snapshot.key.version,image.step_subject,target.grant_id)).fetchone():
                    return False
            checked(conn,target)
        return True
    except (ValueError,KeyError,TypeError):
        return False
