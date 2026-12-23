"""独立发布进程。站点写入能力经部署核验后由适配器提供。"""
from __future__ import annotations

import os
import signal
from contextlib import closing, contextmanager
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

import psycopg
from fastapi import HTTPException
from .connection_settings import ServiceStore, effective, run_checks

from .config import Settings
from .db import connect
from .migrate import MigrationError, validate_schema
from .publish_capability import PublishAccess, PublishCapability, PublishTarget, read_deployment_capabilities
from .publish_executor import LEASE_SECONDS, PublishExecutor, SiteActions
from .publish_media import BunnyStreamMediaClient, PublishMedia
from .publish_pg.repository import PostgresPublishStore
from .publish_runtime import PublishFiles, missing_album_config, missing_config, site_adapters
from .site_publish.draft import SiteCapabilities, SitePublishInputError


CAPABILITY_LOCK = 7202612013
CAPABILITY_TTL = 45


@contextmanager
def heartbeat(database_url, claim):
    done = Event()
    lost = Event()

    def renew():
        while not done.wait(LEASE_SECONDS / 3):
            try:
                with closing(connect(database_url)) as conn:
                    jobs = PostgresPublishStore(conn).job_service()
                    jobs.checkpoint(claim, {}, lease_seconds=LEASE_SECONDS)
            except ValueError:
                lost.set()
                return
            except psycopg.Error:
                print('发布租约续期遇到数据库连接问题。', flush=True)

    thread = Thread(target=renew, name='publish-lease', daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        done.set()
        thread.join()


@contextmanager
def capability_heartbeat(database_url, stop, instance_id, describe):
    done = Event()
    lost = Event()

    def renew():
        next_renewal = monotonic() + 5
        while not done.is_set():
            stopping = stop.wait(1)
            if done.is_set():
                return
            if not stopping and monotonic() < next_renewal:
                continue
            try:
                with closing(connect(database_url)) as conn:
                    repo = PostgresPublishStore(conn)
                    if stopping:
                        repo.expire_capability(instance_id)
                        return
                    if not repo.renew_capability(instance_id, describe(), CAPABILITY_TTL):
                        lost.set()
                        return
            except psycopg.Error:
                if stopping:
                    return  # 数据库不可用时由原来的期限自动失效。
            next_renewal = monotonic() + 5

    thread = Thread(target=renew, name='publish-capability', daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        done.set()
        thread.join()


def run(settings: Settings, stop: Event, *, site: SiteActions | None = None,
        capabilities: SiteCapabilities | None = None) -> None:
    if site is not None:
        return _run_version(settings, stop, site=site, capabilities=capabilities)
    services=ServiceStore(lambda:closing(connect(settings.database_url)), 'publish')
    while not stop.is_set():
        try:
            current=effective(settings,services.read(),'publish')
            _run_version(current,stop,services=services)
        except (psycopg.Error,HTTPException):
            print('发布进程等待有效服务配置。',flush=True)
            stop.wait(5)


def _run_version(settings: Settings, stop: Event, *, services=None, site: SiteActions | None = None,
        capabilities: SiteCapabilities | None = None) -> None:
    if stop.is_set():
        return
    missing = missing_config(settings)
    album_missing = missing_album_config(settings)
    target = PublishTarget.from_settings(settings)
    evidence_path = os.environ.get('WVB_SITE_PUBLICATION_EVIDENCE_FILE') or '/etc/wvb/publication-evidence/capabilities.json'
    production = site is None
    verified = read_deployment_capabilities(evidence_path, target, settings) if production else capabilities or SiteCapabilities()
    if missing:
        print('发布进程缺少视频配置：' + '、'.join(missing), flush=True)
    if album_missing:
        print('发布进程缺少相册配置：' + '、'.join(album_missing), flush=True)
    drafts = media = None
    try:
        production_site, production_drafts = site_adapters(settings, capabilities=verified)
    except SitePublishInputError:
        production_site = production_drafts = None
    if production_site is not None:
        if site is None:
            site = production_site
        drafts = production_drafts
        from .r2_resolver import client_factory
        media = PublishMedia(BunnyStreamMediaClient(settings.bunny_access_key or ''), None,
                             resolve_client=client_factory(settings))

    def capability():
        current = read_deployment_capabilities(evidence_path, target, settings) if production else verified
        if production:
            # 通用脚本接口在每次提交时读取来源并核对权限。历史接口只用于原有任务。
            ready = not missing and site is not None
            album_ready = not album_missing and site is not None
            return PublishCapability(protocol=2, target=target, configured=ready,
                                     r2_account=settings.r2_account,
                                     r2_credentials=bool(settings.r2_key_id and settings.r2_secret_key),
                                     revision=settings.service_revision, missing=tuple(missing),
                                     album_configured=album_ready, album_missing=tuple(album_missing),
                                     draft=ready, publication=ready,
                                     download=bool(ready and current.download_registration and current.draft
                                                   and current.publication and verified == current),
                                     write_fence=bool(current.write_fence and verified == current),
                                     url_routes={('site', 'r2'), ('r2', 'site'), ('r2', 'r2')} if ready else ())
        return PublishCapability(target=target, configured=not missing,
                                 r2_account=settings.r2_account if 'R2 账户 ID' not in missing else None,
                                 r2_credentials=bool(settings.r2_key_id and settings.r2_secret_key),
                                 revision=settings.service_revision, missing=tuple(missing),
                                 album_configured=not album_missing,
                                 album_missing=tuple(album_missing),
                                 draft=(not production or current.draft) and getattr(site, 'draft_enabled', False) is True,
                                 download=(not production or current.download_registration) and getattr(site, 'download_enabled', False) is True,
                                 publication=(not production or current.publication) and getattr(site, 'publication_enabled', False) is True,
                                 write_fence=current.write_fence and verified.write_fence
                                 and current.owner_key_id == verified.owner_key_id,
                                 url_routes=current.confirmed_url_routes & verified.confirmed_url_routes if drafts is not None else ())

    if PublishAccess(target, capability()).contract and not missing:
        print('站点发布合同未齐备，发布进程仅对账既有任务。', flush=True)
    while not stop.is_set():
        try:
            with closing(connect(settings.database_url)) as conn:
                if conn.execute('SELECT pg_try_advisory_lock(%s) AS owned', (CAPABILITY_LOCK,)).fetchone()['owned']:
                    validate_schema(conn)
                    repo = PostgresPublishStore(conn)
                    instance_id = uuid4()
                    repo.start_capability(instance_id, capability(), CAPABILITY_TTL)
                    try:
                        with capability_heartbeat(settings.database_url, stop, instance_id, capability) as lost:
                            _work(settings, stop, lost, repo, instance_id, target, site, drafts, media, services)
                    finally:
                        repo.expire_capability(instance_id)
                    if services is not None:
                        return
        except (psycopg.Error, MigrationError):
            print('发布进程等待可用且已迁移的 PostgreSQL。', flush=True)
        stop.wait(5)


def _work(settings, stop, lost, repo, instance_id, target, site, drafts, media, services=None):
    from .r2_resolver import valid_job
    def current():
        return services is None or services.read()[0]==settings.service_revision

    def write_allowed(snapshot):
        return (not stop.is_set() and not lost.is_set() and current()
                and valid_job(repo.conn,snapshot,settings)
                and PublishAccess(target, repo.capability(instance_id), settings.service_revision).allows(snapshot))

    def site_fence_allowed(snapshot):
        return (not stop.is_set() and not lost.is_set() and current()
                and PublishAccess(target, repo.capability(instance_id), settings.service_revision).allows_site_fence(snapshot))

    executor = None
    if media is not None:
        jobs = repo.job_service(require_publication_approval=True, require_verified_originals=True, require_verified_site_preflight=True,
                                download_registration=True, write_allowed=write_allowed, site_fence_allowed=site_fence_allowed)
        executor = PublishExecutor(jobs, PublishFiles(repo.conn, settings), media, drafts, site,
                                   lease=lambda claim: heartbeat(settings.database_url, claim))
    while not stop.is_set() and not lost.is_set():
        if not current():
            return
        if services:
            run_checks(services,settings)
            from .r2_operations import process
            process(repo.conn,settings)
        reported = repo.capability(instance_id)
        if reported is None:
            return
        ran = False
        if (reported.configured or reported.album_configured) and executor is not None:
            access = PublishAccess(target, reported, settings.service_revision)
            reconcile_only = bool(access.contract) and not access.album_configured
            for key in repo.queued(target.site, reconcile_only=reconcile_only):
                if stop.is_set() or lost.is_set():
                    return
                with repo.atomic(key.site,key.work_id):
                    frozen = repo.get(key)
                    if not frozen or not valid_job(repo.conn,frozen,settings):
                        continue
                ran = executor.run_one(key) or ran
        if not ran:
            stop.wait(5)


def main() -> None:
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        settings = Settings.from_env()
    except RuntimeError:
        print('发布进程缺少 PostgreSQL 配置。', flush=True)
        return
    run(settings, stop)


if __name__ == '__main__':
    main()
