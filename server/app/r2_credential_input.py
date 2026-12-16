"""Write-only credential envelopes. The HTTP process has recipient public keys only."""
import base64
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, Request
from psycopg.types.json import Jsonb

from .publish_runtime import site_origin

ROLES = {'bucket_create':'creator','gateway_read':'reader','original_write':'publisher','image_write':'publisher'}
VIEWS = {'creator':'r2_creator_credentials','reader':'r2_reader_credentials','publisher':'r2_writer_credentials'}
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=b'wvb-r2-v1')


def public_keys():
    folder = Path(os.environ['WVB_R2_PUBLIC_KEYS'])
    keys = {}
    for role in VIEWS:
        path = folder / (role+'.pem')
        if path.is_file():
            key = serialization.load_pem_public_key(path.read_bytes())
            if not isinstance(key,rsa.RSAPublicKey) or key.key_size<2048 or any(
                    k.public_numbers()==key.public_numbers() for k in keys.values()):
                raise ValueError
            keys[role] = key
    return keys


def enabled(request):
    origin = os.getenv('WVB_R2_ADMIN_ORIGIN','')
    if not origin or site_origin(origin)!=origin or os.getenv('WVB_R2_CREDENTIAL_INPUT')!='1':
        return False
    if request.url.scheme != 'https':
        # A TLS terminator must overwrite this header and the API must be private.
        marker = os.getenv('WVB_R2_EDGE_MARKER','')
        if len(marker)<32 or request.headers.getlist('x-wvb-r2-edge')!=[marker]:
            return False
    try:
        return bool(public_keys())
    except Exception:
        return False


def aad(ref,account,bucket,purpose,generation,field):
    return json.dumps(['wvb:r2:v1',str(ref),str(account),str(bucket),purpose,generation,field]).encode()


def encode(value):
    return base64.b64encode(value).decode('ascii')


def install(router,db):
    @router.put('/accounts/{account_id}/credentials')
    async def store_credential(account_id: UUID,request: Request):
        if (not enabled(request) or not getattr(request.state,'admin_verified',False)
                or request.headers.getlist('origin') != [os.getenv('WVB_R2_ADMIN_ORIGIN')]
                or request.headers.get('sec-fetch-site')!='same-origin'
                or request.headers.get('content-type','').split(';')[0]!='application/json'):
            raise HTTPException(403,'CREDENTIAL_INPUT_DISABLED')
        try:
            if not 0<int(request.headers.get('content-length','0'))<=16384:
                raise ValueError
            body = await request.json()
            purpose,revision = body['purpose'],body['serviceRevision']
            role = ROLES[purpose]
            fields = ('token',) if role=='creator' else ('keyId','secretKey')
            bucket = None if role=='creator' else UUID(body['bucketId'])
            if (type(revision)!=int or set(body)!={'serviceRevision','purpose',*fields} | ({'bucketId'} if bucket else set())
                    or any(not isinstance(body[k],str) or not body[k].isascii() or not body[k].isprintable()
                           or not body[k].strip() or body[k]!=body[k].strip() for k in fields)):
                raise ValueError
        except Exception:
            raise HTTPException(422,'INVALID_CREDENTIAL') from None
        try:
            with db() as conn, conn.transaction():
                current = conn.execute('SELECT revision FROM service_config WHERE singleton FOR UPDATE').fetchone()
                if revision!=current['revision']:
                    raise HTTPException(409,'STALE_REVISION')
                if not conn.execute('SELECT 1 FROM r2_accounts WHERE id=%s',(account_id,)).fetchone():
                    raise HTTPException(404,'UNKNOWN_ACCOUNT')
                if bucket and not conn.execute('''SELECT 1 FROM r2_buckets b JOIN r2_targets t ON b.id=t.bucket_id
                     WHERE b.id=%s AND b.account_id=%s AND b.registered AND t.access=ANY(%s)''',(bucket,account_id,
                     {'gateway_read':['gateway'],'original_write':['private','gateway'],'image_write':['public','gateway']}[purpose])).fetchone():
                    raise HTTPException(422,'SCOPE_MISMATCH')
                fp = hashlib.sha256(body[fields[0]].encode()).hexdigest()
                if conn.execute('''SELECT 1 FROM r2_credential_refs WHERE fingerprint=%s AND
                    (purpose IN ('gateway_read','bucket_create') OR %s OR account_id<>%s)
                    AND (purpose<>%s OR bucket_id IS DISTINCT FROM %s::uuid OR account_id<>%s)''',
                    (fp,role!='publisher',account_id,purpose,bucket,account_id)).fetchone():
                    raise HTTPException(422,'WRITE_KEY_REUSED')
                from .r2_store import grants
                if any(g.keyFingerprint==fp and (g.purpose!=purpose or role=='reader') and
                       (role!='publisher' or g.purpose=='gateway_read') for g in grants().values()):
                    raise HTTPException(422,'WRITE_KEY_REUSED')
                ref,generation = uuid4(),revision+1
                key = AESGCM.generate_key(bit_length=256)
                cipher = AESGCM(key)
                sealed = {}
                for field in fields:
                    nonce = os.urandom(12)
                    sealed[field] = encode(nonce+cipher.encrypt(nonce,body[field].encode(),
                                             aad(ref,account_id,bucket,purpose,generation,field)))
                wrapped = encode(public_keys()[role].encrypt(key,OAEP))
                conn.execute('INSERT INTO r2_sealed_credentials VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
                             (ref,account_id,bucket,purpose,generation,fp,wrapped,Jsonb(sealed)))
                conn.execute("UPDATE service_config SET revision=revision+1,checks='{}' WHERE singleton")
                return dict(serviceRevision=generation,credentialRef=ref,configured=True)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503,'CREDENTIAL_STORE_UNAVAILABLE') from None


def open_fields(conn,grant):
    role = ROLES[grant.purpose]
    if role!=os.getenv('WVB_R2_ROLE'):
        raise ValueError('用途不匹配。')
    row = conn.execute(f'SELECT * FROM {VIEWS[role]} WHERE ref=%s',(grant.ref,)).fetchone()
    if not row:
        return None
    if (row['generation'],row['purpose'],row['fingerprint'])!=(grant.generation,grant.purpose,grant.keyFingerprint):
        raise ValueError('凭据证明不匹配。')
    private = serialization.load_pem_private_key(Path(os.environ['WVB_R2_PRIVATE_KEY']).read_bytes(), None)
    cipher = AESGCM(private.decrypt(base64.b64decode(row['wrapped_key']),OAEP))
    def field(name):
        raw = base64.b64decode(row['fields'][name])
        return cipher.decrypt(raw[:12],raw[12:],aad(grant.ref,row['account_id'],row['bucket_id'],grant.purpose,
                                                   row['generation'],name)).decode()
    return (field('token'),None) if role=='creator' else (field('keyId'),field('secretKey'))
