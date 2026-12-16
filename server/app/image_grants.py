"""Validate the immutable image mapping on both sides of the read boundary."""
from hashlib import sha256
from uuid import uuid5

from .drafts import EXT
from .publish_jobs.snapshot import FrozenImage, _path, image_domain

MAX_BYTES = 2 * 1024 * 1024


def matches(image: FrozenImage, site, work_id, version, episodes, subject, mime):
    target = image.storage
    if (not target or target.purpose != 'image_write' or target.access != 'gateway'
            or not target.grant_id or not target.reader_ref or not target.reader_generation
            or target.ref == target.reader_ref or image.mode != 'r2' or subject != image.step_subject
            or (target.domain, target.bucket) != (image.domain, image.bucket)
            or image_domain(target.domain) != target.domain or EXT.get(mime) != image.extension
            or target.endpoint != f'https://{target.account}.r2.cloudflarestorage.com'):
        return False
    if image.role == 'shot' and (not image.frame_id or image.frame_id != image.image_id or not image.episode_id):
        return False
    if image.frame_id:
        episode = next((e for e in episodes if e['episode_id'] == str(image.episode_id)), None)
        if not episode or episode['asset_id'] != image.asset_id:
            return False
    elif image.episode_id or image.asset_id or image.origin or image.ms is not None:
        return False
    revision = str(image.attachment_id)
    if image.ms is not None:
        if (not image.origin or not image.frame_id or image.origin.attachment_id!=image.attachment_id
                or image.origin.ms!=image.ms or str(image.origin.asset_id)!=image.asset_id
                or image.origin.original_sha256!=episode['media_revision']):
            return False
        revision = sha256(f'{image.attachment_id}:{image.asset_id}:{image.origin.original_sha256}:{image.ms}'.encode()).hexdigest()
    elif image.origin:
        return False
    if image.directory == 'work':
        suffix = 'cover' if image.role == 'cover' else f'episodes/{image.episode_id}/screenshots'
        prefix = f'works/{work_id}/{suffix}'
    elif image.directory == 'custom':
        prefix = _path(image.path_template,work_id,image.episode_id)
    else:
        return False
    key = f'images/{work_id}/{prefix}/{image.role}-{image.image_id}-{revision}.{image.extension}'
    gid = uuid5(target.reader_ref,f'{site}/{work_id}/{version}/{target.target_id}/{key}')
    return (key == image.object_key and len(key.encode()) <= 1024 and target.grant_id == gid
            and image.url == f'https://{image.domain}/images/{gid.hex}'
            and not any(ep.get('object_key') == key for ep in episodes))


def register(conn, snapshot, claim, image, info, until):
    key = snapshot.key
    if (claim.key != key or claim.step.kind != 'image' or not 0 < info.size <= MAX_BYTES
            or (image.origin and image.origin.image_sha256!=info.checksum)
            or not matches(image,key.site,key.work_id,key.version,[e.model_dump(mode='json') for e in snapshot.episodes],
                           claim.step.subject,info.content_type)):
        raise ValueError('非授权图片。')
    args = (key.site,key.work_id,key.version,claim.step.subject)
    with conn.transaction():
        row = conn.execute('''SELECT j.snapshot FROM publish_jobs j JOIN publish_approvals a USING(site,work_id,version)
            JOIN publish_steps s USING(site,work_id,version)
            JOIN publish_attachment_pins p USING(site,work_id,version) JOIN attachments f ON f.id=p.attachment_id
            WHERE j.site=%s AND j.work_id=%s AND j.version=%s AND s.kind='image' AND s.subject=%s
            AND s.status='running' AND s.token=%s AND s.leased_until>clock_timestamp()
            AND f.id=%s AND f.media_type=%s AND f.size_bytes=%s AND f.sha256=%s
            AND NOT EXISTS (SELECT 1 FROM publish_jobs n WHERE n.site=j.site AND n.work_id=j.work_id AND n.version>j.version)
            FOR UPDATE OF s''', (*args,claim.token,image.attachment_id,info.content_type,info.size,info.checksum)).fetchone()
        if not row or row['snapshot'] != snapshot.model_dump(mode='json'):
            raise ValueError('缺少图片发布授权或冻结记录。')
        conn.execute('''INSERT INTO r2_image_grants(opaque_id,site,work_id,version,subject,attachment_id,target_id,
                        object_key,sha256,size_bytes,media_type,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING''', (image.storage.grant_id,*args,image.attachment_id,image.storage.target_id,
                        image.object_key,info.checksum,info.size,info.content_type,until))
        if not conn.execute('''SELECT 1 FROM r2_image_grants WHERE opaque_id=%s AND site=%s AND work_id=%s AND version=%s
            AND subject=%s AND attachment_id=%s AND target_id=%s AND object_key=%s AND sha256=%s AND size_bytes=%s
            AND media_type=%s AND expires_at>clock_timestamp()''', (image.storage.grant_id,*args,image.attachment_id,
            image.storage.target_id,image.object_key,info.checksum,info.size,info.content_type)).fetchone():
            raise ValueError('图片登记冲突或已过期。')
