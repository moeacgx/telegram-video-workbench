"""Per-role encrypted files. Provision offline with `python -m app.r2_vault REF`."""
import base64
import hashlib
import json
import os
import sys
from getpass import getpass
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .r2_store import grants


def fingerprint(key):
    return hashlib.sha256(key.encode()).hexdigest()


def vault(grant):
    role = {'gateway_read':'reader', 'bucket_create':'creator'}.get(grant.purpose, 'publisher')
    if grant.legacy or os.getenv('WVB_R2_ROLE') != role:
        raise ValueError('R2 凭据用途不匹配。')
    root = Path(os.environ['WVB_R2_VAULT'])
    key = base64.b64decode((root/'key').read_bytes().strip(), validate=True)
    if len(key) != 32:
        raise ValueError('R2 密钥不可用。')
    aad = json.dumps(['wvb:r2:v1',grant.providerAccount,grant.bucket,grant.purpose,grant.generation,
                      str(grant.ref),str(grant.identity),grant.access,grant.domain,grant.scope]).encode()
    return AESGCM(key), aad, root / f'{grant.ref}.{grant.generation}.sealed'


def provision(grant):
    cipher, aad, path = vault(grant)
    primary = getpass('Token or Access Key ID: ').strip()
    secret = None if grant.purpose == 'bucket_create' else getpass('Secret Access Key: ').strip()
    if not primary or fingerprint(primary) != grant.keyFingerprint or secret == '':
        raise ValueError('R2 凭据与授权证明不符。')
    nonce = os.urandom(12)
    encrypted = nonce + cipher.encrypt(nonce,json.dumps([primary,secret]).encode(),aad)
    with path.open('xb') as output:
        output.write(encrypted)


def credentials(grant, settings=None):
    if grant.legacy:
        if (grant.purpose not in ('original_write','image_write') or not settings
                or settings.r2_account != grant.providerAccount or grant.bucket != (
                    settings.r2_download_bucket if grant.purpose == 'original_write' else settings.r2_image_bucket)):
            raise ValueError('历史 R2 身份不匹配。')
        primary, secret = settings.r2_key_id, settings.r2_secret_key
    elif os.getenv('WVB_R2_PRIVATE_KEY') and not (Path(os.environ['WVB_R2_VAULT']) / f'{grant.ref}.{grant.generation}.sealed').is_file():
        from .db import connect
        from .r2_credential_input import open_fields
        with connect(os.environ['WVB_DATABASE_URL']) as conn:
            pair = open_fields(conn,grant)
        if not pair:
            raise ValueError('未找到对应的密封凭据。')
        primary, secret = pair
    else:
        cipher, aad, file = vault(grant)
        raw = file.read_bytes()
        primary, secret = json.loads(cipher.decrypt(raw[:12],raw[12:],aad))
    if not primary or fingerprint(primary) != grant.keyFingerprint or (grant.purpose != 'bucket_create' and not secret):
        raise ValueError('R2 凭据不可用。')
    return primary, secret


def client(grant, settings=None):
    import boto3
    from botocore.config import Config
    if grant.purpose == 'bucket_create':
        raise ValueError('管理凭据不能读取对象。')
    key, secret = credentials(grant, settings)
    return boto3.client('s3',endpoint_url=f'https://{grant.providerAccount}.r2.cloudflarestorage.com',
        region_name='auto',aws_access_key_id=key,aws_secret_access_key=secret,
        config=Config(connect_timeout=5,read_timeout=20,retries={'total_max_attempts':1},s3={'addressing_style':'path'}))


if __name__ == '__main__':
    provision(grants()[UUID(sys.argv[1])])
