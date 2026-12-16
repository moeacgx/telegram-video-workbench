"""Private reader. No public TCP listener, writable credentials or arbitrary object endpoint."""
import os
from contextlib import closing
from hashlib import sha256
from uuid import UUID

from .attachments import sniff
from .db import connect
from .image_gateway import SOCKET, application, allowed_hosts
from .image_grants import MAX_BYTES, matches
from .publish_jobs.snapshot import FrozenImage
from .r2_store import grants, permitted
from .r2_vault import client


def read(host,gid):
    with connect(os.environ['WVB_DATABASE_URL']) as conn:
        row = conn.execute('SELECT * FROM r2_readable_images WHERE domain=%s AND opaque_id=%s',
                           (host,UUID(hex=gid))).fetchone()
    if not row:
        return None
    image = FrozenImage.model_validate(row['image'])
    target = image.storage
    if (not target or target.grant_id != row['opaque_id'] or target.account != row['provider_account']
            or image.bucket != row['name'] or image.domain != host or image.attachment_id != row['attachment_id']
            or not matches(image,row['site'],row['work_id'],row['version'],row['episodes'],row['subject'],row['media_type'])):
        return None
    grant = grants().get(target.reader_ref)
    if (not permitted(grant,target.account,'gateway_read',dict(name=target.bucket,access='gateway',domain=host))
            or grant.generation != target.reader_generation):
        return None
    with closing(client(grant)) as s3:
        obj = s3.get_object(Bucket=target.bucket,Key=image.object_key)
        with closing(obj['Body']) as body:
            if (obj['ContentLength'] != row['size_bytes'] or obj['ContentType'] != row['media_type']
                    or obj.get('Metadata',{}).get('sha256') != row['sha256'] or obj.get('ContentEncoding')):
                return None
            data = body.read(MAX_BYTES+1)
    if (len(data)!=row['size_bytes'] or sniff(data)!=row['media_type'] or sha256(data).hexdigest()!=row['sha256']):
        return None
    return data,row['media_type']


if __name__ == '__main__':
    import uvicorn
    if os.getenv('WVB_R2_ROLE') != 'reader':
        raise SystemExit('缺少图片只读服务配置。')
    from .r2_vault import credentials
    for host in allowed_hosts():
        approved = [g for g in grants().values() if g.domain==host and permitted(g,g.providerAccount,'gateway_read',
                    dict(name=g.bucket,access='gateway',domain=host))]
        if not approved:
            raise SystemExit('代理域名缺少有效的单桶只读证明。')
        credentials(approved[0])
    with connect(os.environ['WVB_DATABASE_URL']) as db:
        if db.execute('SELECT current_user AS role').fetchone()['role']!='wvb_image_reader':
            raise SystemExit('图片读取角色不匹配。')
    uvicorn.run(application(read),uds=SOCKET,proxy_headers=False,access_log=False,limit_concurrency=8)
