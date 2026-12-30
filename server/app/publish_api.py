"""操作员确认已保存的作品版本、查看逐步状态和授权最终公开。"""
from __future__ import annotations

from typing import Annotated
from uuid import UUID
import base64
import re

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import store
from . import r2_resolver
from . import telegram_application
from .attachments import AttachmentError, IntegrityError
from psycopg.types.json import Jsonb
from .bunny import route_collection
from .drafts import Route, Routes, attachment_url
from .publish_capability import PublishAccess, PublishTarget
from .publish_jobs import SnapshotKey, StepKey
from .publish_jobs.service import Kind
from .publish_jobs.snapshot import (
    is_album, price_blocker, resolve_album_images, resolve_images, snapshot_images, validate_image_route_template,
)
from .publish_pg.repository import ImageDefaultsConflict, PostgresPublishStore, PublicationUnsettled
from .publish_runtime import OriginalPending, originals_for
from .site_publish.draft import MAX_SITE_VERSION


class ImageRevision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    defaultsRevision: Annotated[int, Field(strict=True, ge=0, le=9007199254740991)]


class ConfirmVersion(ImageRevision):
    serviceRevision: Annotated[int, Field(strict=True, ge=0, le=9007199254740991)] | None = None
    makePublic: StrictBool | None = None


class PreparationRequest(ConfirmVersion):
    makePublic: StrictBool
    site: str
    retry: StrictBool = False


class ImageDefaultsUpdate(ImageRevision):
    cover: Route
    shots: Route


class ReplaceCoverRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    frozenSite: str = Field(min_length=1, max_length=255)
    image: str = Field(min_length=32, max_length=3_200_000)


_DATA_URL_RE = re.compile(r'^data:(image/(?:webp|jpeg|png));base64,([A-Za-z0-9+/=]+)$')


def publish_router(settings, db, authorize, *, repository=PostgresPublishStore, load_originals=originals_for,
                   preparation=None, album_reader=None, files=None):
    router = APIRouter(prefix='/api/publish', dependencies=[Depends(authorize)])

    def telegram_read_problem():
        if album_reader is not None:
            return album_reader()
        try:
            app = telegram_application.load(db)
        except Exception:
            return '无法读取 Telegram 应用配置，暂时不能读取相册原图。'
        if not app.enabled or not app.relay:
            return '请先启用 Telegram 并配置中转频道，用于读取相册原图。'
        return None

    def site():
        target = PublishTarget.from_settings(settings)
        if target.site is None:
            raise HTTPException(503, '缺少有效的站点 HTTPS 地址。')
        return target.site

    def access(repo):
        target = PublishTarget.from_settings(settings)
        return PublishAccess(target, repo.capability(),
                             revision=settings.service_revision,r2_account=settings.r2_account)

    def service(repo, *, current=None):
        return repo.job_service(download_registration=True, require_publication_approval=True,
                                require_verified_originals=True, require_verified_site_preflight=True,
                                write_allowed=lambda snapshot: (current if current is not None else access(repo)).allows(snapshot)
                                and r2_resolver.valid_job(repo.conn,snapshot,settings),
                                site_fence_allowed=lambda snapshot: (current if current is not None else access(repo)).allows_site_fence(snapshot))

    def image_view(image, attachment_types=None):
        uploaded = image.mode == 'site'
        media_type = (attachment_types or {}).get(image.attachment_id)
        preview_url = attachment_url(image.attachment_id, media_type) if media_type else image.url
        return {'id': image.step_subject, 'imageId': str(image.image_id), 'position': image.position, 'mode': image.mode,
                'role': image.role, 'name': image.name, 'ms': image.ms,
                'episodeId': str(image.episode_id) if image.episode_id else None,
                'assetId': image.asset_id,
                'previewUrl': preview_url,
                'bucket': image.bucket, 'objectKey': image.object_key, 'url': image.url,
                'directory': image.upload_directory, 'quality': image.webp_quality,
                'frameOrigin': image.origin.model_dump(mode='json') if image.origin else None,
                'uploadField': ('coverFile' if image.role == 'cover' else 'screenshotFiles') if uploaded else None,
                'mayBeVisibleBeforePublication': not uploaded}

    def preview_result(current, images, *, defaults_revision, has_episodes, use_originals,
                       route_blockers, draft_blockers=(), pending=(), frozen=False, album=False):
        configuration = current.album_configuration if album else current.configuration
        contract = current.album_contract if album else current.contract
        blockers = list(dict.fromkeys((*configuration, *contract, *route_blockers, *draft_blockers)))
        reasons = list(dict.fromkeys((*blockers, *pending)))
        groups = {mode: list(dict.fromkeys('cover' if image['id'] == 'cover' else 'gallery'
                                          for image in images if image['mode'] == mode)) for mode in ('site', 'r2')}
        return {'canQueue': not (frozen or reasons), 'alreadyQueued': frozen, 'blockers': reasons, 'images': images,
                'preparationBlockers': blockers,
                'defaultsRevision': defaults_revision, 'serviceRevision': current.revision,
                 'mediaEffects': {'privateR2Originals': use_originals, 'bunnyUpload': has_episodes,
                                 'publicR2Images': groups['r2'], 'siteUploadedImages': groups['site'],
                                  'siteDraft': not album, 'siteDownloads': use_originals,
                                  'publicRequiresApproval': not album}}

    def plan(repo, conn, draft, config, current):
        if draft.mode == 'album':
            return album_plan(conn, draft, config, current)
        images, targets, reasons, pending = [], [], [], []
        originals = {}
        try:
            originals = load_originals(conn, draft)
            repo.check_original_cache(draft, originals, settings.media_cache_dir)
        except OriginalPending as exc:
            pending.append(str(exc))
        except ValueError as exc:
            reasons.append(str(exc))
        try:
            origins = store.frame_origins(conn, draft)
        except ValueError as exc:
            reasons.append(str(exc))
            origins = {}
        try:
            store.photo_origins(conn, draft, allow_pending=True)
        except ValueError as exc:
            reasons.append(str(exc))
        if any(not photo.image for photo in draft.photos):
            if problem := telegram_read_problem():
                reasons.append(problem)
        if draft.compose_cover:
            if problem := draft.compose_cover_problem():
                reasons.append(problem)
        elif draft.autoCover is not None:
            if not draft.frames:
                reasons.append('开启后台自动合成封面时，请至少添加 1 个截图时间点或截图。')
            else:
                pending.append('封面已配置为后台截帧后自动合成。')
        elif not draft.cover:
            reasons.append('请先保存作品封面。')
        if problem := price_blocker(draft.permission, draft.metadata.price if draft.metadata else None):
            reasons.append(problem)
        if draft.mode != 'single' and any(not episode.title.strip() for episode in draft.episodes):
            reasons.append('请为每一集保存标题。')
        try:
            if draft.bunny_route:
                draft.direct_collection(config.bunny_library)
            elif not draft.bunnyPersonId:
                reasons.append('请在「发布选项」选择 Bunny 合集。')
            elif config.bunny_library != 'mock-library':
                collections = repo.bunny_collections(config.bunny_library)
                route_collection(draft.bunnyPersonId, collections)
                config = config.model_copy(update={'bunny_collections': collections})
        except ValueError as exc:
            reasons.append(str(exc))
        for image, problem in resolve_images(draft, originals, config, origins, awaiting_originals=bool(pending)):
            if problem is not None:
                images.append(problem)
                if problem.get('pendingFrame'):
                    pending.append(problem['blocker'])
                else:
                    reasons.append(problem['blocker'])
            else:
                targets.append(image)
                images.append(image_view(image))
        default_cover_mode = draft.routes.cover.mode if draft.routes and draft.routes.cover else config.cover.mode
        cover = next((image['mode'] for image in images if image['id'] == 'cover'), default_cover_mode)
        gallery = next((image['mode'] for image in images if image['id'] != 'cover'), 'site')
        route_blockers = current.image_blockers(tuple(targets), (cover, gallery))
        return originals, images, route_blockers, reasons, pending

    def album_plan(conn, draft, config, current):
        images, targets, reasons, pending = [], [], [], []
        origins = {}
        try:
            origins = store.photo_origins(conn, draft, allow_pending=True)
        except ValueError as exc:
            reasons.append(str(exc))
        if not draft.photos:
            reasons.append('相册至少需要一张图片。')
        if len(draft.photos) > 500:
            reasons.append('相册最多支持 500 张图片。')
        if not draft.title.strip():
            reasons.append('请填写相册标题。')
        elif len(draft.title.strip()) > 200:
            reasons.append('相册标题最多 200 个字符。')
        if len(draft.note.strip()) > 20000:
            reasons.append('相册简介最多 20000 个字符。')
        person_ids = [str(person) for person in (draft.metadata.personIds if draft.metadata else ()) or ()]
        if not person_ids:
            reasons.append('请至少选择一位博主。')
        elif len(set(person_ids)) > 50:
            reasons.append('相册最多选择 50 位博主。')
        if problem := telegram_read_problem():
            reasons.append(problem)
        cover_index = draft.coverIndex if draft.coverIndex is not None else 0
        if draft.photos and cover_index >= len(draft.photos):
            reasons.append('封面索引超出图片列表范围。')
        if draft.photos:
            for index, (image, problem) in enumerate(resolve_album_images(draft, config)):
                if problem is not None:
                    images.append(problem)
                    if problem.get('pendingFrame'):
                        pending.append(problem['blocker'])
                    else:
                        reasons.append(problem['blocker'])
                    continue
                photo = draft.photos[index]
                origin = origins.get(photo.id)
                if origin is None or origin.attachment_id != image.attachment_id or str(origin.asset_id) != photo.asset:
                    problem = {'id': image.step_subject, 'imageId': str(image.image_id),
                               'position': image.position, 'mode': image.mode,
                               'blocker': '图片尚未通过 Telegram 原图接口拉取并登记为附件。'}
                    images.append(problem)
                    reasons.append(problem['blocker'])
                    continue
                targets.append(image)
                images.append(image_view(image))
        route_blockers = current.image_blockers(tuple(targets), ('r2', 'r2'), album=True) if targets else []
        return {}, images, route_blockers, reasons, pending

    def defaults_view(revision, routes):
        return {'defaultsRevision': revision, **routes.model_dump(mode='json', exclude_none=True)}

    def view(repo, key, *, readonly=False):
        try:
            with repo.atomic(key.site, key.work_id):
                current = access(repo)
                jobs = service(repo, current=current)
                status = jobs.status(key)
                can_publish = jobs.can_approve_publication(key)
                fenceable = {part.state.step for part in status.states if part.status == 'unknown'
                             and jobs.can_fence_site_write(key, part.state.step)}
                snapshot = repo.get(key)
        except KeyError:
            raise HTTPException(404, '这个版本尚未提交发布。') from None
        album = is_album(snapshot)
        public = status.by_step(StepKey(kind='publish'))
        draft_state = None if album else status.by_step(StepKey(kind='site_draft')).state
        draft_evidence = draft_state.receipt.data if draft_state and draft_state.receipt else {}
        configuration = current.album_configuration if album else current.configuration
        contract = current.album_contract if album else current.contract
        route_blockers = current.snapshot_blockers(snapshot)
        if not r2_resolver.valid_job(repo.conn,snapshot,settings):
            route_blockers.append('冻结的 R2 账户、桶或授权身份待核对。')

        def recovery(part):
            if configuration:
                return None
            if part.status == 'unknown' and part.action in ('reconcile', 'wait'):
                return 'reconcile'
            if (part.status == 'retry' and not (contract or route_blockers or status.superseded)
                    and part.action in ('execute', 'wait')):
                return 'retry'
            if (part.status == 'failed' and (part.state.step.kind == 'bunny_ready'
                                            or part.state.checkpoint.get('original_unavailable') is True)
                    and not (contract or route_blockers or status.superseded)):
                return 'retry'
            return None

        def progress(state):
            values = {field: state.checkpoint[field] for field in
                      ('offset', 'uploaded_bytes', 'size', 'encode_progress') if field in state.checkpoint}
            if state.step.kind == 'r2_original' and state.receipt is not None:
                size = state.receipt.data['size']
                values.update(size=size, uploaded_bytes=size)
            return values

        def evidence(state):
            if state.checkpoint.get('site_write_fenced') is True:
                return {'site_write_fence': state.checkpoint['site_fence'],
                        'site_fence_owner_key_id': state.checkpoint['site_fence_verified_owner']}
            if state.checkpoint.get('obsolete_site_version'):
                return {'site_work_id': state.checkpoint['obsolete_site_work_id'],
                        'obsolete_site_version': state.checkpoint['obsolete_site_version']}
            if state.receipt:
                return {field: value for field, value in state.receipt.data.items()
                        if field in ('site_work_id', 'album_id', 'site_episode_id', 'resource_id', 'video_id', 'size',
                                     'duration_ms', 'ready', 'draft_version', 'revision', 'disposition')}
            return None

        all_images = snapshot_images(snapshot)
        att_ids = list({img.attachment_id for img in all_images})
        att_types = {}
        confirmed_at = None
        if getattr(repo, 'conn', None) is not None:
            if att_ids:
                res = repo.conn.execute('SELECT id, media_type FROM attachments WHERE id = ANY(%s)', (att_ids,))
                rows = res.fetchall() if hasattr(res, 'fetchall') else (res if isinstance(res, list) else [])
                att_types = {r['id']: r['media_type'] for r in rows}
            job_row = repo.conn.execute(
                'SELECT confirmed_at FROM publish_jobs WHERE site=%s AND work_id=%s AND version=%s',
                (key.site, key.work_id, key.version)).fetchone()
            confirmed_at = job_row['confirmed_at'] if isinstance(job_row, dict) else None
        if album:
            preview = {
                'kind': 'album',
                'note': snapshot.description,
                'metadata': {'personIds': list(snapshot.person_ids)},
                'publishedAt': snapshot.published_at,
                'forceNoindex': snapshot.force_noindex,
                'coverIndex': snapshot.cover_index,
                'makePublic': snapshot.make_public,
                'imageBucket': snapshot.image_bucket,
                'imageDomain': snapshot.image_domain,
            }
        else:
            preview = {
                'kind': 'video',
                'note': snapshot.note,
                'permission': snapshot.permission,
                'price': str(snapshot.price) if snapshot.price is not None else None,
                'sourceUpdatedOn': snapshot.source_updated_on.isoformat() if snapshot.source_updated_on else None,
                'bunnyLibrary': snapshot.bunny_library,
                'bunnyCollectionId': snapshot.bunny_collection_id,
                'metadata': snapshot.metadata,
                'makePublic': status.approved_at is not None,
                'imageBucket': snapshot.image_bucket,
                'imageDomain': snapshot.image_domain,
            }

        images = [image_view(image, att_types) for image in all_images]
        if not album and snapshot.compose_cover and snapshot.cover.frame_id is not None:
            proof = draft_evidence.get('image_proof')
            url = proof[0]['url'] if proof else None
            if url and url.startswith('/'):
                url = key.site + url
            images[0].update(previewUrl=url, directory=None, quality=None)
        return {
            'workId': str(key.work_id), 'version': key.version, 'title': snapshot.title,'site':key.site,'readonly':readonly,
            'confirmedAt': confirmed_at,
            'defaultsRevision': snapshot.image_defaults_revision,
            'preview': preview,
            'episodes': [{'id': str(ep.episode_id), 'number': ep.number, 'title': ep.title,
                          'assetId': ep.asset_id, 'originalCacheUrl': f'/api/assets/{ep.asset_id}/original-cache'}
                         for ep in snapshot.episodes],
            'images': images,
            'superseded': status.superseded, 'published': status.published,
            'workUrl': public.state.receipt.data['url'] if status.published else None,
            'sourceDateUnsynced': (getattr(snapshot, 'source_updated_on', None) is not None
                                   and draft_evidence.get('source_updated_on_synced') is not True),
            'configurationMissing': configuration,
            'contractBlockers': contract,
            'routeBlockers': route_blockers,
            'canPublish': can_publish and not readonly,
            'publicApproved': status.approved_at is not None,
            'publicApprovedAt': status.approved_at,
            'steps': [{
                'kind': part.state.step.kind, 'subject': part.state.step.subject,
                'status': part.state.status, 'action': part.action, 'reason': part.reason,
                'updatedAt': part.state.updated_at,
                'retryAt': part.state.retry_at, 'attempts': part.state.attempts,
                'recoveryAction': None if readonly else recovery(part),
                'canFenceSiteWrite': not readonly and part.state.step in fenceable,
                'originalUnavailable': part.state.status == 'failed' and part.state.checkpoint.get('original_unavailable') is True,
                'progress': progress(part.state),
                'evidence': evidence(part.state),
            } for part in status.states],
            **({'makePublic': snapshot.make_public} if album else {}),
        }

    @router.get('/local-sites')
    def local_sites():
        with db() as conn:
            return {'sites':[r['site'] for r in conn.execute('SELECT site FROM publish_jobs UNION SELECT site FROM publish_preparations ORDER BY site')]}

    @router.get('/local-preparations')
    def local_preparations(frozenSite: str):
        with db() as conn:
            rows = conn.execute('''SELECT d.slot,d.title,p.work_id::text AS "workId",p.site,
                                          p.defaults_revision AS "defaultsRevision",
                                          p.service_revision AS "serviceRevision",
                                          starts_with(d.slot, 'album:') AS "isAlbum",
                                          p.state,p.stage,p.version,p.error,p.make_public AS "makePublic",
                                          p.waiting_for::text AS "waitingFor",
                                          (SELECT jsonb_build_object(
                                              'state', j.state,
                                              'downloadedBytes', j.downloaded_bytes,
                                              'downloadSize', j.downloaded_size,
                                              'downloadStartedAt', j.download_started_at,
                                              'downloadUpdatedAt', j.download_updated_at,
                                              'downloadSpeedBps', j.download_speed_bps
                                           )
                                             FROM telegram_original_jobs j WHERE j.asset_id=p.waiting_for) AS "download"
                                   ''' + store.CURRENT_PREPARATIONS +
                                ' AND p.site=%s ORDER BY p.due DESC', (frozenSite,))
            return {'items': rows.fetchall()}

    @router.get('/local-records')
    def local_records(frozenSite:str,after:UUID|None=None,limit:int=Query(20,ge=1,le=50),state:str|None=None):
        if state not in (None,'','pending','failed','unknown'):
            raise HTTPException(422,'未知发布筛选状态。')
        with db() as conn:
            repo=repository(conn)
            keys=repo.list_latest_local(frozenSite,after=after,limit=limit+1,state=state)
            items=[view(repo,key,readonly=True) for key in keys[:limit]]
            if items:
                slots = {(str(row['id']),row['version']):row['slot'] for row in conn.execute(
                    'SELECT id,version,slot FROM drafts WHERE id = ANY(%s)', ([key.work_id for key in keys[:limit]],))}
                for item in items:
                    item['slot'] = slots.get((item['workId'],item['version']))
        return {'items':items,'next':str(keys[limit-1].work_id) if len(keys)>limit else None}

    @router.get('/local-records/{work_id}/{version}')
    def local_record(work_id:UUID,version:int,frozenSite:str):
        if version<1:raise HTTPException(422,'版本必须大于零。')
        with db() as conn:
            return view(repository(conn),SnapshotKey(site=frozenSite,work_id=work_id,version=version),readonly=True)

    @router.get('/local-versions/{work_id}')
    def local_versions(work_id:UUID,frozenSite:str,before:int|None=None,limit:int=Query(20,ge=1,le=50)):
        with db() as conn:
            repo=repository(conn)
            with repo.atomic(frozenSite,work_id):
                rows=repo.list_versions(frozenSite,work_id,before=before,limit=limit+1)
                latest=repo.latest(frozenSite,work_id)
        return {'items':[{'workId':str(work_id),'version':r['version'],'title':r['title'],'confirmedAt':r['confirmed_at'],
                          'published':r['published'],'superseded':r['version']!=latest} for r in rows[:limit]],
                'next':rows[limit-1]['version'] if len(rows)>limit else None}

    @router.get('')
    def list_jobs(response: Response, after: UUID | None = None, limit: int = Query(20, ge=1, le=50)):
        response.headers['Cache-Control'] = 'private, no-store'
        target = site()
        with db() as conn:
            repo = repository(conn)
            keys = repo.list_latest(target, after=after, limit=limit + 1)
            items = [view(repo, key) for key in keys[:limit]]
        return {'items': items, 'next': str(keys[limit - 1].work_id) if len(keys) > limit else None}

    @router.get('/capability')
    def capability(response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        with db() as conn:
            current = access(repository(conn))
        ready = not (current.configuration or current.contract)
        album_missing = [*current.album_configuration, *current.album_contract]
        if problem := telegram_read_problem():
            album_missing.append(problem)
        return {'site': current.target.site, 'enabled': True, 'serviceRevision': current.revision, 'ready': ready, 'configurationMissing': current.configuration,
                'contractBlockers': current.contract, 'confirmedUrlRoutes': current.confirmed_url_routes,
                'albumReady': not album_missing, 'albumConfigurationMissing': album_missing,
                'albumContractBlockers': current.album_contract}

    @router.get('/image-defaults')
    def read_image_defaults(response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        with db() as conn:
            return defaults_view(*repository(conn).image_defaults())

    @router.put('/image-defaults')
    def save_image_defaults(body: ImageDefaultsUpdate, response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        try:
            for route in (body.cover, body.shots):
                validate_image_route_template(route)
            routes = Routes(cover=body.cover, shots=body.shots)
            with db() as conn, conn.transaction():
                repo = repository(conn)
                if any(route.mode == 'r2' for route in (body.cover, body.shots)):
                    from .r2_store import lock
                    if lock(conn)['revision'] != settings.service_revision:
                        raise HTTPException(409, '连接已更新，请重新加载图片设置。')
                    for route, role in ((body.cover, 'cover'), (body.shots, 'shots')):
                        if route.mode != 'r2':
                            continue
                        if route.targetId:
                            from .r2_store import catalog
                            r2_resolver.target_for(catalog(conn, settings.service_revision), route.targetId, role)
                        else:
                            r2_resolver.image_connection(settings)
                return defaults_view(*repo.save_image_defaults(body.defaultsRevision, routes))
        except ImageDefaultsConflict:
            raise HTTPException(409, '共享图片默认值已变更，请读取最新配置后再保存。') from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.get('/{work_id}')
    def latest(work_id: UUID, response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        target = site()
        with db() as conn:
            repo = repository(conn)
            with repo.atomic(target, work_id):
                version = repo.latest(target, work_id)
                if version is None:
                    raise HTTPException(404, '这个作品尚未提交发布。')
                return view(repo, SnapshotKey(site=target, work_id=work_id, version=version))

    @router.get('/{work_id}/versions')
    def versions(work_id: UUID, response: Response, before: int | None = Query(None, ge=1, le=2147483647),
                 limit: int = Query(20, ge=1, le=50)):
        response.headers['Cache-Control'] = 'private, no-store'
        origin = site()
        with db() as conn:
            repo = repository(conn)
            with repo.atomic(origin, work_id):
                rows = repo.list_versions(origin, work_id, before=before, limit=limit + 1)
                newest = repo.latest(origin, work_id)
        return {'items': [{'workId': str(work_id), 'version': row['version'], 'title': row['title'],
                           'confirmedAt': row['confirmed_at'], 'published': row['published'],
                           'superseded': row['version'] != newest} for row in rows[:limit]],
                'next': rows[limit - 1]['version'] if len(rows) > limit else None}

    @router.get('/{work_id}/{version}')
    def get_version(work_id: UUID, response: Response, version: int = Path(ge=1)):
        response.headers['Cache-Control'] = 'private, no-store'
        key = SnapshotKey(site=site(), work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            return view(repo, key)

    @router.post('/{work_id}/{version}/preflight')
    def read_preflight(work_id: UUID, response: Response, version: int = Path(ge=1, le=MAX_SITE_VERSION),
                       makePublic: bool = False):
        response.headers['Cache-Control'] = 'private, no-store'
        key = SnapshotKey(site=site(), work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            try:
                with repo.atomic(key.site, key.work_id):
                    current = access(repo)
                    snapshot = repo.get(key)
                    if snapshot is not None:
                        blockers = current.snapshot_blockers(snapshot)
                        if not r2_resolver.valid_job(conn,snapshot,settings):
                            blockers.append('冻结的 R2 身份待核对。')
                        album = is_album(snapshot)
                        return preview_result(current, [image_view(image) for image in snapshot_images(snapshot)],
                                              defaults_revision=snapshot.image_defaults_revision,
                                              has_episodes=bool(snapshot.episodes), use_originals=bool(snapshot.download_bucket),
                                              frozen=True, route_blockers=blockers, album=album)
                    draft = repo.saved_draft(key)
                    album = draft.mode == 'album'
                    repo.lock_service_revision()
                    revision, defaults = repo.image_defaults(lock=True)
                    intent = conn.execute('SELECT * FROM publish_preparations WHERE work_id=%s AND version=%s',
                                          (work_id,version)).fetchone()
                    try:
                        config = r2_resolver.resolve(conn,settings,key,draft,defaults,revision,intent)
                        r2_resolver.require_delivery_mode(config, intent['make_public'] if intent else makePublic)
                    except ValueError as exc:
                        return preview_result(current, [], has_episodes=bool(draft.episodes), use_originals=False,
                                              defaults_revision=revision,
                                              route_blockers=[str(exc)], album=album)
                    _, images, route_blockers, reasons, pending = plan(repo, conn, draft, config, current)
                    return preview_result(current, images, has_episodes=bool(draft.episodes),
                                          use_originals=bool(config.download_bucket),
                                          defaults_revision=revision, route_blockers=route_blockers, draft_blockers=reasons,
                                          pending=pending, album=album)
            except store.Conflict:
                raise HTTPException(409, '草稿版本已变化，请重新加载。') from None

    @router.get('/{work_id}/{version}/prepare')
    def preparation_status(work_id: UUID, version: int):
        with db() as conn:
            row = conn.execute('''SELECT state,stage,error,make_public AS "makePublic",site,version
                                  FROM publish_preparations WHERE work_id=%s AND version=%s''', (work_id, version)).fetchone()
            if row:
                return row
            legacy = conn.execute('''SELECT j.site,j.version,'submitted' AS state,'已交给发布队列' AS stage,
                                     a.work_id IS NOT NULL AS "makePublic" FROM publish_jobs j
                                     LEFT JOIN publish_approvals a USING(site,work_id,version)
                                     WHERE j.work_id=%s AND j.version=%s AND j.site=%s''',
                                  (work_id, version, PublishTarget.from_settings(settings).site)).fetchone()
            return legacy or {'state': 'idle', 'version': version}

    @router.post('/{work_id}/{version}/prepare', status_code=202)
    def enqueue_preparation(work_id: UUID, body: PreparationRequest, version: int = Path(ge=1, le=MAX_SITE_VERSION)):
        if preparation is None or body.site != site():
            raise HTTPException(409, '发布目标不可用或已变更，请重新核对。')
        key = SnapshotKey(site=body.site, work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            with repo.atomic(key.site, work_id):
                try:
                    draft = repo.saved_draft(key)
                except store.Conflict:
                    raise HTTPException(409, '草稿版本已变化，请重新加载。') from None
                album = draft.mode == 'album'
                make_public = body.makePublic
                prior = conn.execute('SELECT * FROM publish_preparations WHERE work_id=%s AND version=%s FOR UPDATE',
                                     (work_id, version)).fetchone()
                if prior:
                    if prior['site'] != key.site or prior['make_public'] != make_public:
                        raise HTTPException(409, '本版已按其他方式提交，请核对任务。')
                    if prior['state'] != 'failed' or not body.retry:
                        return {'state': prior['state'], 'version': version}
                if repo.get(key) is not None:
                    raise HTTPException(409, '此版本已进入发布队列，请查看发布任务。')
                if conn.execute('SELECT 1 FROM drafts d WHERE d.id=%s AND ' + store.DRAFT_HAS_REMOVED_ASSET,
                                (work_id,)).fetchone():
                    raise HTTPException(409, '素材已移除，请在素材库重新选片。')
                current = access(repo)
                configuration = current.album_configuration if album else current.configuration
                contract = current.album_contract if album else current.contract
                if configuration or contract:
                    raise HTTPException(503, ' '.join((*configuration, *contract)))
                service_revision = repo.lock_service_revision()
                revision, defaults = repo.image_defaults(lock=True)
                if (body.serviceRevision != current.revision or service_revision != current.revision
                        or body.defaultsRevision != revision or (prior and prior['service_revision'] != current.revision)):
                    raise HTTPException(409, '发布配置已变更，请核对后保存新版本。')
                if not album:
                    if problem := draft.compose_cover_problem():
                        raise HTTPException(422, problem)
                    has_cover_or_auto = bool(draft.cover) or bool(draft.autoCover and draft.frames)
                    if not has_cover_or_auto or (draft.mode != 'single' and not draft.mergeEpisodes and any(not ep.title.strip() for ep in draft.episodes)):
                        raise HTTPException(422, '请填写合集分集标题并选择封面（或开启后台自动合成封面）。')
                    if not draft.bunny_route and not draft.bunnyPersonId:
                        raise HTTPException(422, '请在「发布选项」选择 Bunny 合集。')
                    if problem := price_blocker(draft.permission, draft.metadata.price if draft.metadata else None):
                        raise HTTPException(422, problem)
                try:
                    if not album:
                        draft.direct_collection(settings.bunny_library)
                    config = r2_resolver.resolve(conn,settings,key,draft,defaults,revision,prior)
                    r2_resolver.require_delivery_mode(config,make_public)
                except ValueError as exc:
                    raise HTTPException(409,str(exc)) from None
                if album:
                    _, _, blockers, reasons, _ = plan(repo, conn, draft, config, current)
                    if blockers:
                        raise HTTPException(503, ' '.join(blockers))
                    if reasons:
                        raise HTTPException(422, ' '.join(dict.fromkeys(reasons)))
                conn.execute('''INSERT INTO publish_preparations(work_id,version,site,make_public,defaults_revision,service_revision,storage_plan)
                                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (work_id,version) DO UPDATE SET
                                state='active',stage='等待重试',error=NULL,waiting_for=NULL,waiting_since=NULL,due=now()
                                WHERE publish_preparations.state='failed' ''',
                             (work_id, version, key.site, make_public, revision, current.revision,Jsonb(config.model_dump(mode='json'))))
                store.mark_assets_submitted(conn,work_id)
        return {'state': 'active', 'version': version}

    def freeze_version(work_id, body, version, prepared=None):
        key = SnapshotKey(site=site(), work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            with repo.atomic(key.site, key.work_id):
                intent = conn.execute('SELECT * FROM publish_preparations WHERE work_id=%s AND version=%s FOR UPDATE',
                                      (work_id, version)).fetchone()
                if prepared is not None and (not intent or intent['state'] != 'active' or intent['site'] != key.site):
                    raise HTTPException(409, '后台处理任务或发布目标已变更。')
                if repo.get(key) is None:
                    if intent and prepared is None:
                        raise HTTPException(409, '本版已提交后台处理，请在原任务中继续。')
                    try:
                        draft = repo.saved_draft(key)
                    except store.Conflict:
                        raise HTTPException(409, '草稿版本已变化，或上一版公开仍待对账。') from None
                    album = draft.mode == 'album'
                    current = access(repo)
                    configuration = current.album_configuration if album else current.configuration
                    contract = current.album_contract if album else current.contract
                    if configuration or contract:
                        raise HTTPException(503, ' '.join((*configuration, *contract)))
                    if (body is None or body.serviceRevision != current.revision
                            or repo.lock_service_revision() != current.revision):
                        raise HTTPException(409, '服务配置已变化或缺少修订，请重新预检并核对发布目标。')
                    if album:
                        explicit = body.makePublic if body is not None else (
                            intent['make_public'] if intent is not None else None)
                        if explicit is not True and explicit is not False:
                            raise HTTPException(422, '图片相册请明确选择公开发布或保存为站点草稿。')
                        if intent is not None and explicit != intent['make_public']:
                            raise HTTPException(409, '本版已按其他方式提交，请核对任务。')
                        make_public = explicit
                    else:
                        make_public = bool(intent and intent['make_public'])
                    try:
                        revision, defaults = repo.image_defaults(lock=True)
                        if intent is None and body.defaultsRevision != revision:
                            raise HTTPException(409, '请重新预检共享图片默认值，核对图片去向后再确认。')
                        config = r2_resolver.resolve(conn,settings,key,draft,defaults,revision,intent)
                        r2_resolver.require_delivery_mode(config, make_public)
                        if not album and draft.mergeEpisodes and len(draft.episodes) >= 2:
                            raise ValueError('勾选「合并为单集发布」的作品需通过后台处理完成视频拼接。')
                        if not album and any(not frame.image or (prepared is not None and frame.source not in ('upload', 'photo') and not frame.originId) for frame in draft.frames):
                            raise ValueError('仍有待截帧时间点，请提交后台处理。')
                        originals, _, blockers, reasons, pending = plan(repo, conn, draft, config, current)
                        if blockers:
                            raise HTTPException(503, ' '.join(blockers))
                        if reasons or pending:
                            raise ValueError(' '.join(dict.fromkeys([*reasons, *pending])))
                        repo.confirm_saved(key.site, work_id, version, originals, config,
                                           reload_originals=lambda saved: load_originals(conn, saved),
                                           media_cache_dir=settings.media_cache_dir,
                                           make_public=make_public,
                                           write_allowed=lambda snapshot: access(repo).allows(snapshot)
                                            and r2_resolver.valid_job(conn,snapshot,settings))
                        store.mark_assets_submitted(conn,work_id)
                    except (store.Conflict, PublicationUnsettled):
                        raise HTTPException(409, '草稿版本已变化，或上一版公开仍待对账。') from None
                    except ValueError as exc:
                        raise HTTPException(422, str(exc)) from None
                    if prepared is not None:
                        # The operator chose this exact version and destination at submission.
                        # JobService still gates the final write on all readiness receipts.
                        if not album and intent['make_public']:
                            conn.execute('INSERT INTO publish_approvals(site,work_id,version) VALUES (%s,%s,%s)',
                                         (key.site, work_id, version))
                        conn.execute("UPDATE publish_preparations SET state='submitted',stage='已交给发布队列' WHERE work_id=%s AND version=%s",
                                     (work_id, version))
                        return
                elif prepared is not None:
                    raise HTTPException(409, '本版已有发布任务，请核对任务状态。')
                return view(repo, key)

    if preparation is not None:
        def finish(row):
            freeze_version(row['work_id'], ConfirmVersion(defaultsRevision=row['defaults_revision'],
                           serviceRevision=row['service_revision'], makePublic=row['make_public']),
                           row['version'], prepared=row)
        preparation.finish = finish

    @router.post('/{work_id}/{version}/confirm', status_code=202)
    def confirm(work_id: UUID, body: ConfirmVersion | None = None, version: int = Path(ge=1, le=MAX_SITE_VERSION)):
        return freeze_version(work_id, body, version)

    @router.post('/{work_id}/{version}/public', status_code=202)
    def authorize_publication(work_id: UUID, version: int = Path(ge=1)):
        key = SnapshotKey(site=site(), work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            jobs = service(repo)
            try:
                with repo.atomic(key.site, key.work_id):
                    current = access(repo)
                    if current.configuration or current.contract:
                        raise HTTPException(409, ' '.join((*current.configuration, *current.contract)))
                    snapshot = repo.get(key)
                    if snapshot is None:
                        raise KeyError(key)
                    blockers = current.snapshot_blockers(snapshot)
                    if blockers:
                        raise HTTPException(409, ' '.join(blockers))
                    repo.approve_publication(key, jobs)
            except KeyError:
                raise HTTPException(404, '这个版本尚未提交发布。') from None
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            return view(repo, key)

    @router.post('/{work_id}/{version}/recover', status_code=202)
    def recover(work_id: UUID, kind: Kind, subject: str = Query('', max_length=128), version: int = Path(ge=1),
                fenceSiteWrite: bool = Query(False)):
        key = SnapshotKey(site=site(), work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            with repo.atomic(key.site, key.work_id):
                snapshot = repo.get(key)
            if snapshot is None:
                raise HTTPException(404, '这个版本尚未提交发布。')
            current = access(repo)
            configuration = current.album_configuration if is_album(snapshot) else current.configuration
            if configuration:
                raise HTTPException(503, ' '.join(configuration))
            jobs = service(repo)
            try:
                jobs.request_recovery(key, StepKey(kind=kind, subject=subject), reconcile_only=bool(current.contract),
                                      fence_site_write=fenceSiteWrite)
            except KeyError:
                raise HTTPException(404, '未找到这个发布步骤。') from None
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            return view(repo, key)

    @router.post('/{work_id}/{version}/replace-cover')
    def replace_cover(work_id: UUID, body: ReplaceCoverRequest, response: Response,
                      version: int = Path(ge=1, le=MAX_SITE_VERSION)):
        response.headers['Cache-Control'] = 'private, no-store'
        if files is None:
            raise HTTPException(503, '附件存储未配置，暂时无法替换封面。')
        match = _DATA_URL_RE.match(body.image.strip())
        if not match:
            raise HTTPException(422, '封面图片须为有效的 WebP、JPEG 或 PNG data URL。')
        media_type = match.group(1)
        try:
            raw = base64.b64decode(match.group(2), validate=True)
        except ValueError:
            raise HTTPException(422, '封面图片 Base64 编码无效。') from None
        try:
            stored = files.check(raw, media_type, None)
        except AttachmentError as exc:
            raise HTTPException(422, str(exc)) from None
        key = SnapshotKey(site=body.frozenSite.strip(), work_id=work_id, version=version)
        with db() as conn:
            repo = repository(conn)
            with repo.atomic(key.site, key.work_id):
                snapshot = repo.get(key)
                if snapshot is None:
                    raise HTTPException(404, '未找到对应的发布记录。')
                if is_album(snapshot):
                    raise HTTPException(422, '图片相册请直接在相册编辑台调整封面。')
                cover_step = conn.execute(
                    "SELECT status FROM publish_steps WHERE site=%s AND work_id=%s AND version=%s AND kind='image' AND subject='cover' FOR UPDATE",
                    (key.site, key.work_id, key.version),
                ).fetchone()
                if cover_step and cover_step['status'] == 'running':
                    raise HTTPException(409, '封面正在上传中，请稍候再替换。')
                try:
                    files.write(stored, raw)
                except IntegrityError as exc:
                    raise HTTPException(500, str(exc)) from None
                att = store.put_attachment(conn, stored)
                conn.execute('INSERT INTO editor_image_uploads(attachment_id) VALUES (%s) ON CONFLICT DO NOTHING', (att['id'],))
                updated_cover = snapshot.cover.model_copy(update={
                    'attachment_id': att['id'],
                    'watermark': None,
                    'frame_id': None,
                    'episode_id': None,
                    'asset_id': None,
                    'ms': None,
                    'origin': None,
                    'name': '自动合成封面.webp',
                })
                # 只替换封面，防止新版本的默认字段改变历史快照的其他内容。
                conn.execute(
                    """UPDATE publish_jobs SET snapshot = jsonb_set(snapshot, '{cover}', %s)
                       WHERE site = %s AND work_id = %s AND version = %s""",
                    (Jsonb(updated_cover.model_dump(mode='json')), key.site, key.work_id, key.version),
                )
                conn.execute(
                    'INSERT INTO publish_attachment_pins (site, work_id, version, attachment_id) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING',
                    (key.site, key.work_id, key.version, att['id']),
                )
                conn.execute(
                    """UPDATE drafts
                       SET cover_kind = 'upload',
                           cover_attachment_id = %s,
                           cover_frame_id = NULL,
                           cover_photo_id = NULL,
                           cover_synthesized = true
                       WHERE id = %s AND version = %s""",
                    (att['id'], key.work_id, key.version),
                )
                requeued = False
                is_fixed_r2_cover = (
                    updated_cover.mode == 'r2'
                    and bool(updated_cover.object_key)
                    and updated_cover.object_key.rsplit('/', 1)[-1] == 'cover.webp'
                )
                latest_version = repo.latest(key.site, key.work_id)
                if cover_step and is_fixed_r2_cover and latest_version == key.version:
                    conn.execute(
                        """UPDATE publish_steps
                           SET status = 'pending',
                               token = NULL,
                               claim_action = NULL,
                               leased_until = NULL,
                               updated_at = clock_timestamp(),
                               attempts = 0,
                               retry_at = NULL,
                               checkpoint = '{}'::jsonb,
                               receipt = NULL,
                               reason = NULL
                           WHERE site = %s AND work_id = %s AND version = %s
                             AND kind = 'image' AND subject = 'cover'""",
                        (key.site, key.work_id, key.version),
                    )
                    requeued = True
            result = view(repo, key, readonly=True)
            result['coverRequeued'] = requeued
            return result

    return router
