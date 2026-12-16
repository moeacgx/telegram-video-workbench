from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def secure_flag() -> bool:
    raw = os.environ.get('WVB_AUTH_COOKIE_SECURE', '1')
    if raw not in ('0', '1'):
        raise RuntimeError('WVB_AUTH_COOKIE_SECURE 只接受 0（本机 HTTP）或 1（HTTPS）。')
    return raw == '1'


@dataclass(frozen=True)
class Settings:
    database_url: str
    attachment_dir: Path
    static_dir: Path | None = None
    max_attachment_bytes: int = 2 * 1024 * 1024
    # Operator token for the asset and preview endpoints. Unset keeps them closed (401), never open.
    operator_token: str | None = None
    # Admin session signing secret. Production sets WVB_AUTH_SECRET; tests may leave it unset.
    auth_secret: str | None = None
    auth_cookie_secure: bool = True
    # Server-side media cache: <asset UUID>.<ext> files that preview may stream. Unset means no preview source.
    media_cache_dir: Path | None = None
    site_base_url: str | None = None
    site_script_token: str | None = None
    bunny_library: str = 'mock-library'
    bunny_access_key: str | None = None
    publish_enabled: bool = False
    r2_account: str | None = None
    r2_key_id: str | None = None
    r2_secret_key: str | None = None
    r2_download_bucket: str | None = None
    r2_image_bucket: str | None = None
    r2_image_domain: str | None = None
    service_revision: int = 0

    @classmethod
    def from_env(cls) -> 'Settings':
        url = os.environ.get('WVB_DATABASE_URL')
        if not url:
            raise RuntimeError('WVB_DATABASE_URL 未设置：正式运行模式需要自托管 PostgreSQL 连接串（不使用 SQLite 兜底）。')
        static = os.environ.get('WVB_STATIC_DIR')
        cache = os.environ.get('WVB_MEDIA_CACHE_DIR')
        return cls(
            database_url=url,
            attachment_dir=Path(os.environ.get('WVB_ATTACHMENT_DIR', './data/attachments')),
            static_dir=Path(static) if static else None,
            operator_token=None,  # 正式运行不再读取旧令牌；只有测试会显式注入。
            auth_secret=os.environ.get('WVB_AUTH_SECRET') or None,
            auth_cookie_secure=secure_flag(),
            media_cache_dir=Path(cache) if cache else None,
            site_base_url=os.environ.get('WVB_SITE_BASE_URL') or None,
            site_script_token=os.environ.get('WVB_SITE_SCRIPT_TOKEN') or None,
            bunny_library=os.environ.get('WVB_BUNNY_LIBRARY') or 'mock-library',
            bunny_access_key=os.environ.get('WVB_BUNNY_ACCESS_KEY') or None,
            publish_enabled=os.environ.get('WVB_PUBLISH_ENABLED') == '1',
            r2_account=os.environ.get('WVB_R2_ACCOUNT') or None,
            r2_key_id=os.environ.get('WVB_R2_KEY_ID') or None,
            r2_secret_key=os.environ.get('WVB_R2_SECRET_KEY') or None,
            r2_download_bucket=os.environ.get('WVB_R2_DOWNLOAD_BUCKET') or None,
            r2_image_bucket=os.environ.get('WVB_R2_IMAGE_BUCKET') or None,
            r2_image_domain=os.environ.get('WVB_R2_IMAGE_DOMAIN') or None,
        )
