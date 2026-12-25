"""相册草稿、冻结快照、无 Bunny 发布、AlbumPublication 与超时对账。"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from io import BytesIO
from hashlib import sha256
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.attachments import AttachmentStore
from app.drafts import (
    Cover, Draft, DraftPhoto, Episode, Frame, PhotoOrigin, Route, Routes, attachment_id, attachment_url,
    check_slot, from_rows, to_rows,
)
from app.publish_capability import PublishAccess, PublishCapability, PublishTarget
from app.publish_executor import PublishExecutor
from app.publish_jobs import FrozenAlbumSnapshot, JobService, Receipt, Settings as FreezeSettings, SnapshotKey, StepKey, StepState
from app.publish_jobs.service import SITE_PREFLIGHT_CONTRACT, _graph, request_digest
from app.publish_jobs.snapshot import freeze, freeze_album, resolve_album_images, snapshot_images
from app.publish_media import PublishMedia
from app.publish_runtime import missing_album_config, missing_config
from app.publish_api import publish_router
from app.site_publish.draft import HttpResponse, SiteCapabilities
from app.site_publish.album import album_body
from app.site_publish.script import ScriptSiteActions
from app.config import Settings as AppSettings
from tests.test_publish_jobs_flow import JsonStore
from tests.test_publish_media import FakeBunny, FakeR2


def uid(n):
    return UUID(int=n)


def photo_bytes(n):
    return b'\x89PNG\r\n\x1a\n' + bytes([n % 251]) * 32


def album_draft(*, people=('person-1',), photos=2, cover_index=0, published_at='2099-12-25T02:00:00Z'):
    photo_rows = [DraftPhoto(id=uid(900 + i), asset=str(uid(1000 + i)), name=f'图片 {i}',
                             image=attachment_url(uid(950 + i), 'image/png')) for i in range(photos)]
    return Draft(id=uid(800), mode='album', title='冬日相册', note='一组雪景', date='', permission='公开',
                 episodes=[], frames=[], photos=photo_rows, coverIndex=cover_index,
                 publishedAt=published_at, forceNoindex=True,
                 metadata={'personIds': list(people)})


def album_origins(draft):
    return {photo.id: PhotoOrigin(id=uuid4(), asset_id=UUID(photo.asset), attachment_id=attachment_id(photo.image),
                                  original_sha256=sha256(photo_bytes(i)).hexdigest(),
                                  original_size=len(photo_bytes(i)), source_photo_id=i)
            for i, photo in enumerate(draft.photos) if photo.image}


def image_revision(attachment: UUID, quality: int = 82) -> str:
    return sha256(f'{attachment}:{quality}:webp-2'.encode()).hexdigest()[:20]


def album_settings(**overrides):
    values = dict(bunny_library='mock-library', image_bucket='pictures', image_domain='img.example.test',
                  image_account='a' * 32, cover=Route(mode='r2', directory='work', path='unused', quality=82),
                  shots=Route(mode='r2', directory='work', path='unused', quality=82))
    values.update(overrides)
    return FreezeSettings(**values)


def test_album_slot_and_photo_draft_validation():
    draft = album_draft()
    check_slot(f'album:{draft.id}', draft)
    assert draft.mode == 'album'
    with pytest.raises(ValueError, match='相册地址'):
        check_slot(f'album:{uuid4()}', album_draft())
    video = Draft(id=uid(801), mode='collection', title='视频', permission='公开',
                  episodes=[Episode(id=uid(1), asset='v1', title='一集')])
    with pytest.raises(ValueError, match='模式'):
        check_slot(f'album:{draft.id}', video)
    with pytest.raises(ValueError, match='相册草稿不能包含视频分集'):
        Draft.model_validate({**album_draft().doc(), 'episodes': [{'id': str(uid(1)), 'asset': 'v1', 'title': '一集'}]})
    with pytest.raises(ValueError, match='封面索引'):
        album_draft(cover_index=5)


def test_album_round_trips_photos_cover_index_and_publish_options():
    draft = album_draft(cover_index=1)
    check_slot(f'album:{draft.id}', draft)
    rows = to_rows(f'album:{draft.id}', draft)
    assert [row['asset_id'] for row in rows['photos']] == [str(uid(1000)), str(uid(1001))]
    assert rows['draft']['cover_index'] == 1 and rows['draft']['force_noindex'] is True
    assert rows['draft']['published_at'].tzinfo is not None
    media_types = {attachment_id(p.image): 'image/png' for p in draft.photos}
    photos_rows = [{**row, 'position': row['position']} for row in rows['photos']]
    back = from_rows(dict(rows['draft']), [], [], media_types, photos_rows)
    back_doc, draft_doc = back.doc(), draft.doc()
    assert {k: v for k, v in back_doc.items() if k != 'publishedAt'} == {
        k: v for k, v in draft_doc.items() if k != 'publishedAt'}
    assert datetime.fromisoformat(back_doc['publishedAt'].replace('Z', '+00:00')) == datetime(
        2099, 12, 25, 2, tzinfo=UTC)
    assert [p.id for p in back.photos] == [uid(900), uid(901)]


def test_album_freeze_places_cover_webp_and_img_keys_in_one_work_folder():
    draft = album_draft(photos=3, cover_index=1)
    snapshot = freeze_album(SnapshotKey(site='site', work_id=draft.id, version=3), draft,
                            album_settings(), album_origins(draft))
    assert isinstance(snapshot, FrozenAlbumSnapshot)
    assert snapshot.source_key == f'workbench-album-{draft.id}'
    assert snapshot.person_ids == ('person-1',) and snapshot.description == '一组雪景'
    assert snapshot.published_at == '2099-12-25T02:00:00Z' and snapshot.force_noindex is True
    folder = f'albums/{draft.id}'
    cover_revision = image_revision(uid(951))
    assert snapshot.cover_index == 1 and snapshot.cover.role == 'cover'
    assert snapshot.cover.object_key == f'{folder}/c-{cover_revision[:8]}/cover.webp'
    assert snapshot.cover.url == f'https://img.example.test/{folder}/c-{cover_revision[:8]}/cover.webp'
    others = [img for i, img in enumerate(snapshot.images) if i != 1]
    assert len(others) == 2
    expected_revisions = {uid(900): image_revision(uid(950)), uid(902): image_revision(uid(952))}
    for image in others:
        assert image.object_key == f'{folder}/img-{image.image_id}-{expected_revisions[image.image_id]}.webp'
        assert image.object_key.endswith('.webp') and image.role == 'shot' and image.upload_directory == folder
    # 仅改标题/博主不改变任何图片对象键；未变图片保持稳定内容键，封面仍叫 cover.webp。
    same = freeze_album(SnapshotKey(site='site', work_id=draft.id, version=4), draft,
                        album_settings(), album_origins(draft))
    assert [img.object_key for img in same.images] == [img.object_key for img in snapshot.images]
    renamed = draft.model_copy(update={'title': '改标题的相册', 'metadata': {'personIds': ['person-2']}})
    renamed_snapshot = freeze_album(SnapshotKey(site='site', work_id=draft.id, version=5), renamed,
                                    album_settings(), album_origins(draft))
    assert [img.object_key for img in renamed_snapshot.images] == [img.object_key for img in snapshot.images]
    # 换封面使用新封面自身内容修订子目录，不会提前覆写线上旧封面。
    moved = draft.model_copy(update={'coverIndex': 0})
    changed = freeze_album(SnapshotKey(site='site', work_id=draft.id, version=4), moved,
                           album_settings(), album_origins(draft))
    assert changed.cover.object_key == f'{folder}/c-{image_revision(uid(950))[:8]}/cover.webp'
    assert changed.cover.image_id == uid(900)
    assert changed.gallery[0].object_key == f'{folder}/img-{uid(901)}-{image_revision(uid(951))}.webp'
    assert snapshot.cover.object_key not in {img.object_key for img in changed.images}
    custom = freeze_album(SnapshotKey(site='site', work_id=draft.id, version=3), draft,
                          album_settings(cover=Route(mode='r2', directory='custom', path='images/posts', quality=82)),
                          album_origins(draft))
    assert custom.cover.object_key == f'images/posts/w-{draft.id}/c-{cover_revision[:8]}/cover.webp'
    assert all(image.object_key.startswith(f'images/posts/w-{draft.id}/') for image in custom.images)


def test_album_freeze_requires_people_r2_route_and_photo_origins():
    draft = album_draft(people=())
    with pytest.raises(ValueError, match='博主'):
        freeze_album(SnapshotKey(site='site', work_id=draft.id, version=1), draft,
                     album_settings(), album_origins(album_draft()))
    with pytest.raises(ValueError, match='R2'):
        freeze_album(SnapshotKey(site='site', work_id=draft.id, version=1), album_draft(),
                     album_settings(cover=Route(mode='site', directory='work', path='covers/{workId}')),
                     album_origins(album_draft()))
    with pytest.raises(ValueError, match='Telegram 原图'):
        freeze_album(SnapshotKey(site='site', work_id=draft.id, version=1), album_draft(),
                     album_settings(), {})
    with pytest.raises(ValueError, match='200'):
        long_title = album_draft().model_copy(update={'title': '标' * 201})
        freeze_album(SnapshotKey(site='site', work_id=draft.id, version=1), long_title,
                     album_settings(), album_origins(album_draft()))


def test_album_graph_skips_bunny_and_site_draft_steps():
    draft = album_draft(photos=2)
    snapshot = freeze_album(SnapshotKey(site='site', work_id=draft.id, version=1), draft,
                            album_settings(), album_origins(draft))
    graph = _graph(snapshot)
    kinds = sorted(step.kind for step in graph)
    assert kinds == ['image', 'image', 'publish', 'site_preflight', 'site_ready']
    assert 'bunny_upload' not in kinds and 'site_draft' not in kinds and 'download' not in kinds
    assert all(step.kind != 'source' for step in graph)
    preflight = StepKey(kind='site_preflight')
    image_steps = [step for step in graph if step.kind == 'image']
    assert all(graph[step] == (preflight,) for step in image_steps)
    assert graph[StepKey(kind='site_ready')] == tuple(image_steps)
    assert graph[StepKey(kind='publish')] == (StepKey(kind='site_ready'),)


def test_album_publish_does_not_require_bunny_but_video_still_does():
    settings = AppSettings(database_url='unused', attachment_dir='/tmp/unused', site_base_url='https://site.example.test',
                           site_script_token='token', bunny_library='mock-library', bunny_access_key=None,
                           r2_account='a' * 32, r2_key_id='key', r2_secret_key='secret', r2_image_bucket='pictures',
                           r2_image_domain='img.example.test')
    assert 'Bunny 上传密钥' in missing_config(settings)
    assert missing_album_config(settings) == []
    missing_r2 = missing_album_config(AppSettings(**{**settings.__dict__, 'r2_image_bucket': None}))
    assert any('R2 图片桶' in name for name in missing_r2)
    assert not any('Bunny' in name for name in missing_r2)

    target = PublishTarget.from_settings(settings)
    worker = PublishCapability(target=target, revision=0, configured=False, draft=False, download=False,
                               publication=False, album_configured=True, album_missing=(), r2_credentials=True,
                               r2_account='a' * 32, url_routes=())
    access = PublishAccess(target, worker)
    assert access.configuration and access.album_configuration == []
    draft = album_draft(photos=2)
    snapshot = freeze_album(SnapshotKey(site='site.example.test', work_id=draft.id, version=1), draft,
                            album_settings(image_defaults_revision=0), album_origins(draft))
    assert access.allows(snapshot) is True
    assert access.snapshot_blockers(snapshot) == []


class AlbumFiles:
    def __init__(self, draft):
        self.data = {attachment_id(photo.image): photo_bytes(i) for i, photo in enumerate(draft.photos)}

    def attachment(self, attachment_id_):
        return BytesIO(self.data[attachment_id_])


class AlbumR2(FakeR2):
    def public_matches(self, url, info):
        self.probes.append(url)
        return True


class AlbumStore(JsonStore):
    def get(self, key):
        value = self.snapshots.get(key)
        if not value:
            return None
        raw = json.loads(value)
        return (FrozenAlbumSnapshot.model_validate(raw) if raw.get('kind') == 'album'
                else super().get(key))

    def reschedule(self, key, step, now, checkpoint):
        state = StepState.model_validate_json(self.receipts[key, step])
        self.put(key, state.model_copy(update={'retry_at': None, 'updated_at': now,
                                               'checkpoint': {**state.checkpoint, **checkpoint}}))

    def recheck_failed_bunny(self, key, step, now):
        raise AssertionError('album has no bunny step')

    def recheck_failed_original(self, key, step, now):
        raise AssertionError('album has no original step')


class AlbumSiteTransport:
    def __init__(self):
        self.origin = 'https://site.example.test'
        self.media = 'https://media.example.test'
        self.albums = {}
        self.publishes = []
        self.lose_after_store = False
        self.fail_before_store = False
        self.counter = 0
        self.detail_calls = 0
        self.omit_person = None
        self.override_published_at = None
        self.override_detail_published_at = None

    def __call__(self, request):
        path = urlsplit(request.full_url).path
        method = request.get_method()
        if method == 'POST' and path == '/api/script/albums/publish':
            body = json.loads(request.data)
            self.publishes.append(body)
            if self.fail_before_store:
                raise OSError('timeout before store')
            self.counter += 1
            album_id = f'album-{self.counter}'
            status = body.get('status', 'published')
            record = {'id': album_id, 'sourceKey': body['sourceKey'], 'status': status,
                      'publishedAt': ((self.override_published_at or body.get('publishedAt')
                                       or '2026-01-01T00:00:00.000Z') if status == 'published' else None),
                      'imageCount': len(body['images'])}
            self.albums[body['sourceKey']] = {'record': record, 'body': body}
            if self.lose_after_store:
                raise OSError('timeout after store')
            return HttpResponse(200, json.dumps({'code': 0, 'data': record, 'message': 'ok'}).encode())
        if method == 'GET' and path.startswith('/api/script/albums/'):
            key = unquote(path.rsplit('/', 1)[-1])
            item = self.albums.get(key)
            if item is None:
                return HttpResponse(404, json.dumps({'code': -1003, 'data': None, 'message': 'album not found'}).encode())
            return HttpResponse(200, json.dumps({'code': 0, 'data': item['record'], 'message': 'ok'}).encode())
        if method == 'GET' and path.startswith('/api/album/'):
            self.detail_calls += 1
            album_id = unquote(path.rsplit('/', 1)[-1])
            item = next((value for value in self.albums.values() if value['record']['id'] == album_id), None)
            if item is None:
                return HttpResponse(404, json.dumps({'code': -1003, 'data': None, 'message': 'album not found'}).encode())
            if item['record']['status'] != 'published':
                return HttpResponse(404, json.dumps({'code': -1003, 'data': None, 'message': 'album not found'}).encode())
            body = item['body']
            published = item['record']['publishedAt']
            if published and datetime.fromisoformat(published.replace('Z', '+00:00')) > datetime.now(UTC):
                return HttpResponse(404, json.dumps({'code': -1003, 'data': None, 'message': 'album not found'}).encode())
            encoded = lambda key: '/'.join(quote(part, safe='') for part in key.split('/'))
            detail = {'kind': 'album', 'id': album_id, 'title': body['title'], 'description': body['description'],
                      'imageCount': len(body['images']), 'forceNoindex': body['forceNoindex'],
                      'publishedAt': self.override_detail_published_at or published,
                      'images': [{'objectKey': key, 'url': self.media + '/' + encoded(key)} for key in body['images']],
                      'coverUrl': self.media + '/' + encoded(body['images'][body['coverIndex']]),
                      'people': [{'id': person} for person in body['personIds'] if person != self.omit_person]}
            return HttpResponse(200, json.dumps({'code': 0, 'data': detail, 'message': 'ok'}).encode())
        raise AssertionError(f'unexpected {method} {path}')


def album_executor(monkeypatch, transport, *, draft=None, make_public=True):
    draft = draft or album_draft(photos=2, cover_index=1)
    store = AlbumStore()
    jobs = JobService(store, store, require_publication_approval=True, require_verified_originals=True,
                      require_verified_site_preflight=True)
    snapshot = jobs.confirm('site.example.test', 1, draft, {}, album_settings(image_defaults_revision=0),
                            photo_origins=album_origins(draft), make_public=make_public)
    site = ScriptSiteActions(transport.origin, 'token', transport=transport,
                             capabilities=SiteCapabilities(draft=True, download_registration=True,
                                                           publication=True))
    monkeypatch.setattr('app.publish_media.encode_webp', lambda raw, quality: raw)
    media = PublishMedia(FakeBunny(), AlbumR2())
    executor = PublishExecutor(jobs, AlbumFiles(draft), media, None, site, lease=lambda claim: nullcontext())
    return executor, jobs, store, snapshot, draft


def step_status(jobs, key):
    return {part.state.step.kind if part.state.step.kind != 'image' else f'image:{part.state.step.subject}':
            part.state.status for part in jobs.status(key).states}


def drain(executor, key, *, stop=None):
    for _ in range(30):
        if stop and stop():
            return
        if not executor.run_one(key):
            return
    raise AssertionError('album executor did not converge')


def test_album_publication_publishes_once_and_verifies_readback(monkeypatch):
    transport = AlbumSiteTransport()
    executor, jobs, _, snapshot, draft = album_executor(monkeypatch, transport)
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is True
    assert len(transport.publishes) == 1
    body = transport.publishes[0]
    assert snapshot.make_public is True and body['status'] == 'published'
    assert body['sourceKey'] == snapshot.source_key
    assert body['title'] == '冬日相册' and body['description'] == '一组雪景'
    assert body['personIds'] == ['person-1'] and body['coverIndex'] == 1
    assert body['images'] == [img.object_key for img in snapshot.images]
    assert body['images'][1] == snapshot.cover.object_key
    assert re.fullmatch(rf'albums/{draft.id}/c-[0-9a-f]{{8}}/cover\.webp', snapshot.cover.object_key)
    assert body['publishedAt'] == '2099-12-25T02:00:00Z' and body['forceNoindex'] is True
    assert 'categories' not in body and 'tags' not in body
    publish = next(part for part in status.states if part.state.step.kind == 'publish')
    assert publish.state.receipt.data['url'] == f'https://site.example.test/album/album-1'
    kinds = {part.state.step.kind for part in status.states}
    assert kinds == {'site_preflight', 'image', 'site_ready', 'publish'}


def test_album_timeout_reconciles_without_duplicate_publish(monkeypatch):
    transport = AlbumSiteTransport()
    transport.lose_after_store = True
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert jobs.status(snapshot.key).published is False
    transport.lose_after_store = False
    state = jobs.status(snapshot.key).by_step(publish_step).state
    store.put(snapshot.key, state.model_copy(update={'retry_at': None}))
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is True and len(transport.publishes) == 1
    assert status.by_step(publish_step).action == 'skip'


def test_album_uncommitted_timeout_can_replay_once_after_recovery(monkeypatch):
    transport = AlbumSiteTransport()
    transport.fail_before_store = True
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    # 第一次对账确认站点暂无相册但请求已派发，保持 unknown 等待后续对账。
    drain(executor, snapshot.key)
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert transport.publishes
    jobs.request_recovery(snapshot.key, publish_step)
    transport.fail_before_store = False
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is True
    assert status.by_step(publish_step).state.checkpoint.get('site_replayed') is True
    assert len(transport.publishes) == 2  # 原请求 + 一次条件重放


def test_legacy_public_album_replays_without_status_in_request_body(monkeypatch):
    transport = AlbumSiteTransport()
    transport.fail_before_store = True
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    state = jobs.status(snapshot.key).by_step(publish_step).state
    legacy = album_body(snapshot)
    assert legacy.pop('status') == 'published'
    legacy_digest = request_digest(snapshot, publish_step, legacy)
    store.put(snapshot.key, state.model_copy(update={
        'checkpoint': {**state.checkpoint, 'request_digest': legacy_digest}, 'retry_at': None}))
    jobs.request_recovery(snapshot.key, publish_step)
    assert jobs.status(snapshot.key).by_step(publish_step).state.checkpoint.get('site_replay_requested') is True
    transport.fail_before_store = False
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is True
    assert len(transport.publishes) == 2
    assert transport.publishes[0].get('status') == 'published'
    assert 'status' not in transport.publishes[1]


def test_album_reconcile_does_not_replay_unmatched_digest(monkeypatch):
    transport = AlbumSiteTransport()
    transport.fail_before_store = True
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    state = jobs.status(snapshot.key).by_step(publish_step).state
    store.put(snapshot.key, state.model_copy(update={
        'checkpoint': {**state.checkpoint, 'request_digest': 'f' * 64}, 'retry_at': None}))
    jobs.request_recovery(snapshot.key, publish_step)
    drain(executor, snapshot.key)
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert len(transport.publishes) == 1


def test_mixed_video_draft_accepts_telegram_photo_frames_and_freezes_gallery(monkeypatch):
    video_asset = 'video-asset-1'
    photo = DraftPhoto(id=uid(920), asset=str(uid(1001)), name='雪景', image=attachment_url(uid(960), 'image/png'))
    episode = Episode(id=uid(10), asset=video_asset, title='正片')
    frame = Frame(id=uid(20), episode=episode.id, asset=photo.asset, ms=None, image=photo.image,
                  source='photo', photoId=photo.id, name=photo.name)
    draft = Draft(id=uid(810), title='图文视频', permission='公开', episodes=[episode], frames=[frame],
                  photos=[photo], cover=Cover(name=photo.name, image=photo.image, id=photo.id, photoId=photo.id),
                  metadata={'personIds': ['person-1']}, bunnyPersonId='person')
    check_slot('collection', draft)
    rows = to_rows('collection', draft)
    assert rows['frames'][0]['source_kind'] == 'photo'
    assert [row['asset_id'] for row in rows['photos']] == [str(uid(1001))]
    types = {attachment_id(photo.image): 'image/png'}
    back = from_rows(dict(rows['draft']), rows['episodes'], rows['frames'], types, rows['photos'])
    assert back.doc() == draft.doc()
    assert back.frames[0].source == 'photo' and back.frames[0].photoId == photo.id
    assert back.cover.photoId == photo.id
    with pytest.raises(ValueError, match='Telegram 图片须与本草稿登记'):
        Draft.model_validate({**draft.doc(), 'frames': [{**draft.doc()['frames'][0], 'asset': 'other'}]})
    # 视频冻结继续把 Telegram 图片放进既有封面/附图 R2 管道。
    from app.publish_jobs import Original
    settings = FreezeSettings(bunny_library='24', bunny_collections={'person': 'collection-1'},
                              image_bucket='pictures', image_domain='img.example.test',
                              cover=Route(mode='r2', directory='work', path='unused', quality=82),
                              shots=Route(mode='r2', directory='work', path='unused', quality=82))
    snapshot = freeze(SnapshotKey(site='site', work_id=draft.id, version=1), draft,
                      {video_asset: Original(ref=video_asset, version='intake:video-asset-1')}, settings, None)
    assert snapshot.cover.attachment_id == attachment_id(photo.image) and snapshot.cover.upload_name == 'cover.webp'
    assert snapshot.cover.object_key.startswith(f'c-collection-1/w-{draft.id}/') and snapshot.cover.object_key.endswith('/cover.webp')
    assert snapshot.gallery[0].attachment_id == attachment_id(photo.image)
    assert snapshot.gallery[0].object_key.split('/')[-1].startswith(f'shot-{frame.id}-')
    assert snapshot.gallery[0].asset_id == photo.asset

    # Telegram 图片也可以直接作为视频封面，不再重复放入图集。
    direct = Draft(id=uid(811), title='图片封面视频', permission='公开',
                   episodes=[Episode(id=uid(11), asset=video_asset, title='正片')], frames=[], photos=[photo],
                   cover=Cover(name=photo.name, image=photo.image, id=photo.id, photoId=photo.id),
                   bunnyPersonId='person')
    cover_only = freeze(SnapshotKey(site='site', work_id=direct.id, version=1), direct,
                        {video_asset: Original(ref=video_asset, version='intake:video-asset-1')}, settings, None)
    assert cover_only.cover.attachment_id == attachment_id(photo.image)
    assert cover_only.cover.upload_name == 'cover.webp' and cover_only.gallery == ()


class _One:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _PreflightConn:
    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=None):
        return _One(None)


def preflight_client(monkeypatch, draft, *, cover_route, preparation=None):
    settings = AppSettings(database_url='offline-only', attachment_dir='/tmp/unused',
                           site_base_url='https://site.example.test', site_script_token='token',
                           bunny_library='mock-library', bunny_access_key=None,
                           r2_account='a' * 32, r2_key_id='key', r2_secret_key='secret',
                           r2_image_bucket='pictures', r2_image_domain='img.example.test')
    target = PublishTarget.from_settings(settings)
    worker = PublishCapability(target=target, revision=0, configured=False, draft=False, download=False,
                               publication=False, album_configured=True, album_missing=(), r2_credentials=True,
                               r2_account='a' * 32, url_routes=())
    routes = Routes(cover=cover_route, shots=cover_route)

    class Repo:
        conn = _PreflightConn()
        from app.publish_pg.repository import PostgresPublishStore as _PG
        approve_publication = _PG.approve_publication

        @contextmanager
        def atomic(self, site, work_id):
            yield

        def capability(self, instance_id=None):
            return worker

        def saved_draft(self, key):
            return draft

        def lock_service_revision(self):
            return 0

        def image_defaults(self, *, lock=False):
            return 0, routes

        def get(self, key):
            return None

    repo = Repo()
    monkeypatch.setattr('app.publish_api.store.photo_origins', lambda conn, current, **_kw: album_origins(current))
    monkeypatch.setattr('app.publish_api.r2_resolver.valid_job', lambda *a: True)

    def authorize(request: Request):
        return None

    conn = _PreflightConn()
    app = FastAPI()
    app.include_router(publish_router(settings, lambda: nullcontext(conn), authorize, repository=lambda _: repo,
                                      load_originals=lambda conn, draft: {}, preparation=preparation,
                                      album_reader=lambda: None))
    return TestClient(app), repo


def test_album_preflight_wires_cover_webp_and_requires_r2(monkeypatch):
    draft = album_draft(photos=2, cover_index=1)
    client, _ = preflight_client(monkeypatch, draft,
                                 cover_route=Route(mode='r2', directory='work', path='unused', quality=82))
    capability = client.get('/api/publish/capability').json()
    assert capability.get('ready') is False and capability.get('albumReady') is True, capability
    assert capability['configurationMissing'] and capability['albumConfigurationMissing'] == []
    preflight = client.post(f'/api/publish/{draft.id}/1/preflight?makePublic=true').json()
    assert preflight['canQueue'] is True and preflight['blockers'] == []
    cover = next(image for image in preflight['images'] if image['id'] == 'cover')
    assert cover['position'] is None and cover['mode'] == 'r2'
    assert re.fullmatch(rf'albums/{draft.id}/c-[0-9a-f]{{8}}/cover\.webp', cover['objectKey'])
    assert any(image['objectKey'].startswith(f'albums/{draft.id}/img-{uid(900)}-') and
               image['objectKey'].endswith('.webp') for image in preflight['images'])
    assert preflight['mediaEffects']['siteDraft'] is False and preflight['mediaEffects']['bunnyUpload'] is False
    assert preflight['mediaEffects']['publicRequiresApproval'] is False
    draft_preflight = client.post(f'/api/publish/{draft.id}/1/preflight?makePublic=false').json()
    assert draft_preflight['canQueue'] is True and draft_preflight['blockers'] == []

    site_client, _ = preflight_client(
        monkeypatch, draft, cover_route=Route(mode='site', directory='work', path='covers/{workId}'))
    blocked = site_client.post(f'/api/publish/{draft.id}/1/preflight?makePublic=true').json()
    assert blocked['canQueue'] is False
    assert any('Cloudflare R2' in reason for reason in blocked['blockers'])


def test_scheduled_future_album_publish_succeeds_without_public_detail(monkeypatch):
    transport = AlbumSiteTransport()
    executor, jobs, _, snapshot, _ = album_executor(monkeypatch, transport)
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is True
    assert transport.detail_calls == 0
    assert transport.publishes[0]['publishedAt'] == '2099-12-25T02:00:00Z'


def test_scheduled_publish_time_mismatch_remains_unknown(monkeypatch):
    transport = AlbumSiteTransport()
    transport.override_published_at = '2098-01-01T00:00:00.000Z'
    executor, jobs, _, snapshot, _ = album_executor(monkeypatch, transport)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert jobs.status(snapshot.key).published is False
    drain(executor, snapshot.key)
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert jobs.status(snapshot.key).by_step(publish_step).state.status == 'unknown'
    assert transport.detail_calls == 0


def test_scheduled_future_reconcile_of_existing_album_stays_unknown(monkeypatch):
    transport = AlbumSiteTransport()
    transport.lose_after_store = True
    executor, jobs, _, snapshot, _ = album_executor(monkeypatch, transport)
    transport.albums[snapshot.source_key] = {
        'record': {'id': 'album-1', 'sourceKey': snapshot.source_key, 'status': 'published',
                   'publishedAt': '2099-01-01T00:00:00.000Z', 'imageCount': 1},
        'body': {},
    }
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    preflight = jobs.status(snapshot.key).by_step(StepKey(kind='site_preflight'))
    assert preflight.state.receipt.data['disposition'] == 'managed_album'
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    drain(executor, snapshot.key)
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert jobs.status(snapshot.key).published is False
    assert transport.detail_calls == 0


def test_scheduled_future_direct_post_of_existing_album_succeeds(monkeypatch):
    transport = AlbumSiteTransport()
    executor, jobs, _, snapshot, _ = album_executor(monkeypatch, transport)
    transport.albums[snapshot.source_key] = {
        'record': {'id': 'album-1', 'sourceKey': snapshot.source_key, 'status': 'published',
                   'publishedAt': '2099-01-01T00:00:00.000Z', 'imageCount': 1},
        'body': {},
    }
    drain(executor, snapshot.key)
    preflight = jobs.status(snapshot.key).by_step(StepKey(kind='site_preflight'))
    assert preflight.state.receipt.data['disposition'] == 'managed_album'
    assert jobs.status(snapshot.key).published is True
    assert transport.detail_calls == 0


def test_managed_album_allows_album_image_put_replay_recovery():
    draft = album_draft(photos=2, cover_index=1)
    store = AlbumStore()
    jobs = JobService(store, store, require_publication_approval=True, require_verified_originals=True,
                      require_verified_site_preflight=True)
    snapshot = jobs.confirm('site.example.test', 1, draft, {}, album_settings(image_defaults_revision=0),
                            photo_origins=album_origins(draft))
    store.put(snapshot.key, StepState(step=StepKey(kind='site_preflight'), status='succeeded',
                                      receipt=Receipt(data={'disposition': 'managed_album',
                                                            'site_work_id': 'album-old',
                                                            'read_contract': SITE_PREFLIGHT_CONTRACT})))
    image_step = StepKey(kind='image', subject='cover')
    store.put(snapshot.key, StepState(step=image_step, status='unknown', attempts=1,
                                      checkpoint={'phase': 'r2_put'}))
    jobs.request_recovery(snapshot.key, image_step)
    claim = jobs.claim(snapshot.key, image_step, lease_seconds=60)
    assert claim.checkpoint.get('put_requested') is True
    jobs.checkpoint(claim, {'put_replayed': True})
    state = jobs.status(snapshot.key).by_step(image_step).state
    assert state.checkpoint.get('put_replayed') is True


def test_album_reconcile_requires_full_people_set(monkeypatch):
    draft = album_draft(people=('person-1', 'person-2'), photos=2, cover_index=0, published_at=None)
    transport = AlbumSiteTransport()
    transport.omit_person = 'person-2'
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport, draft=draft)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    assert jobs.status(snapshot.key).published is False
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    # 证据不足时保持待对账；站点博主集合完整后才允许对账成功。
    drain(executor, snapshot.key)
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    transport.omit_person = None
    state = jobs.status(snapshot.key).by_step(publish_step).state
    store.put(snapshot.key, state.model_copy(update={'retry_at': None}))
    drain(executor, snapshot.key)
    assert jobs.status(snapshot.key).published is True


def test_album_detail_published_at_must_match_explicit_plan(monkeypatch):
    draft = album_draft(photos=2, cover_index=0, published_at='2020-01-01T00:00:00Z')
    transport = AlbumSiteTransport()
    transport.override_detail_published_at = '2020-01-02T00:00:00.000Z'
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport, draft=draft)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    assert jobs.status(snapshot.key).published is False
    transport.override_detail_published_at = None
    state = jobs.status(snapshot.key).by_step(publish_step).state
    store.put(snapshot.key, state.model_copy(update={'retry_at': None}))
    drain(executor, snapshot.key)
    assert jobs.status(snapshot.key).published is True


def test_album_recover_uses_album_capability_without_bunny(monkeypatch):
    draft = album_draft(photos=2, cover_index=0)
    snapshot = freeze_album(SnapshotKey(site='https://site.example.test', work_id=draft.id, version=1), draft,
                            album_settings(image_defaults_revision=0), album_origins(draft))
    settings = AppSettings(database_url='offline-only', attachment_dir='/tmp/unused',
                           site_base_url='https://site.example.test', site_script_token='token',
                           bunny_library='mock-library', bunny_access_key=None,
                           r2_account='a' * 32, r2_key_id='key', r2_secret_key='secret',
                           r2_image_bucket='pictures', r2_image_domain='img.example.test')
    target = PublishTarget.from_settings(settings)
    worker = PublishCapability(target=target, revision=0, configured=False, missing=('Bunny 上传密钥',),
                               draft=False, download=False, publication=False, album_configured=True,
                               album_missing=(), r2_credentials=True, r2_account='a' * 32, url_routes=())

    class Repo(AlbumStore):
        def __init__(self):
            super().__init__()
            self.snapshots[snapshot.key] = snapshot.model_dump_json()
            self.conn = _PreflightConn()

        def capability(self, instance_id=None):
            return worker

        def job_service(self, **options):
            return JobService(self, self, **options)

    repo = Repo()
    monkeypatch.setattr('app.publish_api.r2_resolver.valid_job', lambda *a: True)

    def authorize(request: Request):
        return None

    app = FastAPI()
    app.include_router(publish_router(settings, lambda: nullcontext(_PreflightConn()),
                                      authorize, repository=lambda _: repo,
                                      load_originals=lambda conn, draft: {}, album_reader=lambda: None))
    response = TestClient(app).post(
        f'/api/publish/{draft.id}/1/recover?kind=site_preflight', headers={'Authorization': 'x'})
    assert response.status_code == 404, response.text  # 配置检查已通过；缺少该步骤回执而不是 503


def album_confirm_client(monkeypatch, draft):
    from types import SimpleNamespace

    settings = AppSettings(database_url='offline-only', attachment_dir='/tmp/unused',
                           site_base_url='https://site.example.test', site_script_token='token',
                           bunny_library='mock-library', bunny_access_key=None,
                           r2_account='a' * 32, r2_key_id='key', r2_secret_key='secret',
                           r2_image_bucket='pictures', r2_image_domain='img.example.test')
    target = PublishTarget.from_settings(settings)
    worker = PublishCapability(target=target, revision=0, configured=False, draft=False, download=False,
                               publication=False, album_configured=True, album_missing=(), r2_credentials=True,
                               r2_account='a' * 32, url_routes=())
    route = Route(mode='r2', directory='work', path='unused', quality=82)
    routes = Routes(cover=route, shots=route)

    class Repo(AlbumStore):
        def __init__(self):
            super().__init__()
            self.conn = _PreflightConn()

        def capability(self, instance_id=None):
            return worker

        def saved_draft(self, key):
            return draft

        def lock_service_revision(self):
            return 0

        def image_defaults(self, *, lock=False):
            return 0, routes

        def job_service(self, **options):
            return JobService(self, self, **options)

        def confirm_saved(self, site, work_id, version, originals, settings, *, make_public=True, **options):
            key = SnapshotKey(site=site, work_id=work_id, version=version)
            prior = self.get(key)
            if prior is not None:
                return prior
            snapshot = freeze_album(key, draft, settings, album_origins(draft), make_public=make_public)
            self.insert(snapshot)
            return snapshot

    repo = Repo()
    monkeypatch.setattr('app.publish_api.store.photo_origins', lambda conn, current, **_kw: album_origins(current))
    monkeypatch.setattr('app.publish_api.store.mark_assets_submitted', lambda conn, work_id: None)
    monkeypatch.setattr('app.publish_api.r2_resolver.valid_job', lambda *a: True)

    def authorize(request: Request):
        return None

    conn = _PreflightConn()
    app = FastAPI()
    app.include_router(publish_router(settings, lambda: nullcontext(conn), authorize, repository=lambda _: repo,
                                      load_originals=lambda conn, draft: {}, preparation=SimpleNamespace(),
                                      album_reader=lambda: None))
    return TestClient(app), repo


def test_album_prepare_and_confirm_accept_draft_mode(monkeypatch):
    from types import SimpleNamespace

    draft = album_draft(photos=2, cover_index=0)
    route = Route(mode='r2', directory='work', path='unused', quality=82)
    client, _ = preflight_client(monkeypatch, draft, cover_route=route, preparation=SimpleNamespace())
    prepared = client.post(f'/api/publish/{draft.id}/1/prepare', json={
        'site': 'https://site.example.test', 'defaultsRevision': 0, 'serviceRevision': 0,
        'makePublic': False, 'retry': False})
    assert prepared.status_code == 202, prepared.text
    assert prepared.json() == {'state': 'active', 'version': 1}

    for make_public in (False, True):
        confirm_client, repo = album_confirm_client(monkeypatch, draft)
        confirmed = confirm_client.post(f'/api/publish/{draft.id}/1/confirm', json={
            'defaultsRevision': 0, 'serviceRevision': 0, 'makePublic': make_public})
        assert confirmed.status_code == 202, confirmed.text
        assert confirmed.json()['makePublic'] is make_public
        snapshot = repo.get(SnapshotKey(site='https://site.example.test', work_id=draft.id, version=1))
        assert snapshot.make_public is make_public


def test_album_snapshot_records_make_public_and_defaults_legacy_true():
    draft = album_draft(photos=2)
    key = SnapshotKey(site='site', work_id=draft.id, version=1)
    assert freeze_album(key, draft, album_settings(), album_origins(draft)).make_public is True
    private = freeze_album(key, draft, album_settings(), album_origins(draft), make_public=False)
    assert private.make_public is False
    legacy = private.model_dump(mode='json')
    legacy.pop('make_public')
    assert FrozenAlbumSnapshot.model_validate(legacy).make_public is True


def test_album_draft_publication_posts_draft_status_and_skips_public_detail(monkeypatch):
    draft = album_draft(photos=2, cover_index=1, published_at='2099-12-25T02:00:00Z')
    transport = AlbumSiteTransport()
    executor, jobs, _, snapshot, _ = album_executor(monkeypatch, transport, draft=draft, make_public=False)
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is False
    assert len(transport.publishes) == 1
    body = transport.publishes[0]
    assert body['status'] == 'draft' and 'publishedAt' not in body
    record = transport.albums[snapshot.source_key]['record']
    assert record['status'] == 'draft' and record['publishedAt'] is None
    assert transport.detail_calls == 0
    publish = status.by_step(StepKey(kind='publish'))
    assert publish.state.status == 'succeeded'
    assert publish.state.receipt.data['published'] is False
    assert publish.state.receipt.data['album_id'] == 'album-1' and 'url' not in publish.state.receipt.data


def test_album_draft_timeout_reconcile_uses_script_row_without_public_detail(monkeypatch):
    draft = album_draft(photos=2, cover_index=1, published_at='2099-12-25T02:00:00Z')
    transport = AlbumSiteTransport()
    transport.lose_after_store = True
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport, draft=draft, make_public=False)
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert jobs.status(snapshot.key).published is False
    transport.lose_after_store = False
    state = jobs.status(snapshot.key).by_step(publish_step).state
    store.put(snapshot.key, state.model_copy(update={'retry_at': None}))
    drain(executor, snapshot.key)
    status = jobs.status(snapshot.key)
    assert status.published is False
    assert status.by_step(publish_step).status == 'succeeded'
    assert status.by_step(publish_step).state.receipt.data['published'] is False
    assert transport.detail_calls == 0 and len(transport.publishes) == 1


def test_album_draft_reconcile_of_existing_album_stays_unknown(monkeypatch):
    draft = album_draft(photos=2, cover_index=1, published_at=None)
    transport = AlbumSiteTransport()
    transport.lose_after_store = True
    executor, jobs, store, snapshot, _ = album_executor(monkeypatch, transport, draft=draft, make_public=False)
    transport.albums[snapshot.source_key] = {
        'record': {'id': 'album-old', 'sourceKey': snapshot.source_key, 'status': 'draft',
                   'publishedAt': None, 'imageCount': 2},
        'body': {},
    }
    publish_step = StepKey(kind='publish')
    drain(executor, snapshot.key, stop=lambda: step_status(jobs, snapshot.key).get('publish') == 'unknown')
    preflight = jobs.status(snapshot.key).by_step(StepKey(kind='site_preflight'))
    assert preflight.state.receipt.data['disposition'] == 'managed_album'
    drain(executor, snapshot.key)
    assert step_status(jobs, snapshot.key)['publish'] == 'unknown'
    assert jobs.status(snapshot.key).published is False
    assert transport.detail_calls == 0 and len(transport.publishes) == 1


def test_effective_draft_photos_prunes_unreferenced_video_photos():
    from app.drafts import effective_draft_photos

    cover_photo = DraftPhoto(id=uid(940), asset=str(uid(1040)), image=attachment_url(uid(970), 'image/png'))
    frame_photo = DraftPhoto(id=uid(941), asset=str(uid(1041)), image=attachment_url(uid(971), 'image/png'))
    unused_photo = DraftPhoto(id=uid(942), asset=str(uid(1042)), image=attachment_url(uid(972), 'image/png'))
    episode = Episode(id=uid(30), asset='video-asset', title='正片')
    frame = Frame(id=uid(40), episode=episode.id, asset=frame_photo.asset, ms=None, image=frame_photo.image,
                  source='photo', photoId=frame_photo.id, name='附图')
    video = Draft(id=uid(820), title='图文视频', permission='公开', episodes=[episode], frames=[frame],
                  photos=[cover_photo, frame_photo, unused_photo],
                  cover=Cover(name='封面', image=cover_photo.image, id=cover_photo.id, photoId=cover_photo.id))
    assert [photo.id for photo in effective_draft_photos(video)] == [cover_photo.id, frame_photo.id]
    album = album_draft(photos=2)
    assert effective_draft_photos(album) == album.photos


def test_pending_album_photos_yield_pending_frame_in_plan_and_allow_prepare(monkeypatch):
    from types import SimpleNamespace
    from app.publish_jobs.snapshot import freeze_album, resolve_album_images

    p1 = DraftPhoto(id=uid(950), asset=str(uid(1050)), image='', name='p1.jpg')
    p2 = DraftPhoto(id=uid(951), asset=str(uid(1051)), image='', name='p2.jpg')
    draft = Draft(id=uid(325), mode='album', title='即时相册', note='备注', permission='公开',
                  photos=[p1, p2], coverIndex=1, metadata={'personIds': ['person-1']})
    route = Route(mode='r2', directory='work', path='unused', quality=82)
    valid_settings = album_settings(cover=route, shots=route)
    resolved = list(resolve_album_images(draft, valid_settings))
    assert len(resolved) == 2
    assert all(problem and problem.get('pendingFrame') is True for _, problem in resolved)
    # Missing R2 bucket/domain must still report fatal route blocker even when photos are pending.
    broken_settings = album_settings(cover=route, shots=route, image_bucket=None, image_domain=None)
    broken = list(resolve_album_images(draft, broken_settings))
    assert all(problem and not problem.get('pendingFrame') for _, problem in broken)
    # Freezing an album with pending photos must still be refused until Preparation finishes downloading them.
    with pytest.raises(ValueError):
        freeze_album(SnapshotKey(site='https://site.example.test', work_id=draft.id, version=1),
                     draft, valid_settings, None, make_public=True)

    client, _ = preflight_client(monkeypatch, draft, cover_route=route, preparation=SimpleNamespace())
    preflight = client.post(f'/api/publish/{draft.id}/1/preflight?makePublic=true').json()
    assert preflight['canQueue'] is False
    assert preflight['preparationBlockers'] == []
    assert preflight['blockers'] == ['相册图片原图等待后台拉取。']
    assert all(img['pendingFrame'] is True for img in preflight['images'])

    prepared = client.post(f'/api/publish/{draft.id}/1/prepare', json={
        'site': 'https://site.example.test', 'defaultsRevision': 0, 'serviceRevision': 0,
        'makePublic': True, 'retry': False})
    assert prepared.status_code == 202, prepared.text
    assert prepared.json() == {'state': 'active', 'version': 1}


def test_pending_video_photo_frame_and_cover_yield_pending_frame():
    from app.publish_jobs.snapshot import resolve_images

    photo = DraftPhoto(id=uid(960), asset=str(uid(1060)), image='', name='p.jpg')
    ep = Episode(id=uid(35), asset=str(uid(1061)), title='正片')
    frame = Frame(id=uid(45), episode=ep.id, asset=photo.asset, ms=None, image='',
                  source='photo', photoId=photo.id, name='p.jpg')
    draft = Draft(id=uid(326), mode='collection', title='图文待拉原图', permission='公开',
                  episodes=[ep], frames=[frame], photos=[photo],
                  cover=Cover(id=photo.id, name='p.jpg', image='', photoId=photo.id))
    route = Route(mode='r2', directory='work', path='unused', quality=82)
    resolved = list(resolve_images(draft, {}, album_settings(cover=route, shots=route)))
    assert len(resolved) == 2
    assert all(problem and problem.get('pendingFrame') is True for _, problem in resolved)


def test_preparation_prepare_photos_reuses_downloads_and_reschedules_busy(monkeypatch):
    from types import SimpleNamespace
    from app import publish_preparation as prep_mod
    from app.publish_preparation import Preparation
    from app.telegram.runtime import AccountBusy

    reused_asset = uid(1070)
    reused_att = uid(2070)
    fetch_asset = uid(1071)
    fetched_att = uid(2071)
    p_reused = DraftPhoto(id=uid(970), asset=str(reused_asset), image='', name='a.jpg')
    p_fetch = DraftPhoto(id=uid(971), asset=str(fetch_asset), image='', name='b.jpg')
    draft = Draft(id=uid(327), mode='album', title='相册', permission='公开',
                  photos=[p_reused, p_fetch], coverIndex=0)

    executed = []

    class FakeConn:
        def execute(self, sql, params=None):
            executed.append((sql, params))
            if 'FROM photo_origins' in sql:
                asset = params[0]
                return _One({'attachment_id': reused_att} if asset == reused_asset else None)
            return _One(None)

    conn = FakeConn()
    stages = []
    tg_app = SimpleNamespace(enabled=True, relay='-100123')
    monkeypatch.setattr(prep_mod.telegram_application, 'load', lambda _db: tg_app)
    monkeypatch.setattr(prep_mod, 'reader', lambda _db, _asset: nullcontext())

    fetch_calls = []

    async def ok_fetch(_db, _sources, asset, _files):
        fetch_calls.append(asset)
        return {'attachmentId': str(fetched_att)}

    monkeypatch.setattr(prep_mod, 'fetch_photo_original', ok_fetch)
    sources = SimpleNamespace(refresh=lambda _all: None)
    source_store = SimpleNamespace(all=lambda: [])
    prep = Preparation(lambda: nullcontext(conn), None, sources, source_store, SimpleNamespace(), lambda: None, lambda *a: None, files=object())
    assert prep._prepare_photos(conn, draft, (draft.id, 1), stages.append) is True
    assert fetch_calls == [fetch_asset]
    assert stages == ['拉取图片原图 1/1']
    bound_updates = [params for sql, params in executed if 'UPDATE draft_photos SET attachment_id' in sql]
    assert (reused_att, draft.id, p_reused.id) in bound_updates
    assert (fetched_att, draft.id, p_fetch.id) in bound_updates

    # AccountBusy should reschedule due without raising or failing the preparation.
    executed.clear()
    async def busy_fetch(_db, _sources, _asset, _files):
        raise AccountBusy('busy')

    monkeypatch.setattr(prep_mod, 'fetch_photo_original', busy_fetch)
    draft_busy = Draft(id=uid(328), mode='album', title='忙', permission='公开',
                       photos=[p_fetch], coverIndex=0)
    assert prep._prepare_photos(conn, draft_busy, (draft_busy.id, 1), stages.append) is False
    assert any("interval '3 seconds'" in sql for sql, _ in executed)


def test_publish_view_returns_preview_and_attachment_preview_urls(monkeypatch):
    draft = album_draft(photos=2, cover_index=1)
    client, repo = album_confirm_client(monkeypatch, draft)
    att_map = {attachment_id(p.image): 'image/png' for p in draft.photos}

    class PreviewConn(_PreflightConn):
        def execute(self, sql, params=None):
            if 'FROM attachments' in sql:
                ids = params[0]
                return [{'id': i, 'media_type': att_map[i]} for i in ids if i in att_map]
            if 'SELECT confirmed_at FROM publish_jobs' in sql:
                return _One({'confirmed_at': '2026-12-25T10:00:00Z'})
            return _One(None)

    repo.conn = PreviewConn()
    confirmed = client.post(f'/api/publish/{draft.id}/1/confirm', json={
        'defaultsRevision': 0, 'serviceRevision': 0, 'makePublic': True})
    assert confirmed.status_code == 202, confirmed.text
    body = confirmed.json()
    assert body['confirmedAt'] == '2026-12-25T10:00:00Z'
    assert body['preview']['kind'] == 'album'
    assert body['preview']['coverIndex'] == 1
    assert body['preview']['makePublic'] is True
    assert body['preview']['metadata'] == {'personIds': ['person-1']}
    assert body['preview']['imageBucket'] == 'pictures'
    assert body['preview']['imageDomain'] == 'img.example.test'
    assert all(img['previewUrl'].startswith('/api/attachments/') for img in body['images'])
    assert any(img['role'] == 'cover' for img in body['images'])


def test_local_preparations_exposes_retry_metadata_and_album_flag(monkeypatch):
    draft = album_draft(photos=1, cover_index=0)
    route = Route(mode='r2', directory='work', path='unused', quality=82)
    client, _ = preflight_client(monkeypatch, draft, cover_route=route)

    seen_sql = []

    class PrepListConn(_PreflightConn):
        def execute(self, sql, params=None):
            seen_sql.append(sql)
            if 'FROM publish_preparations' in sql:
                return SimpleNamespace(fetchall=lambda: [{
                    'slot': f'album:{draft.id}',
                    'workId': str(draft.id),
                    'site': 'https://site.example.test',
                    'defaultsRevision': 3,
                    'serviceRevision': 7,
                    'isAlbum': True,
                    'title': '测试相册',
                    'version': 1,
                    'state': 'failed',
                    'stage': '拉取图片原图 1/1',
                    'makePublic': False,
                    'error': '临时网络错误',
                    'waitingFor': None,
                    'download': None,
                }])
            return _One(None)

    # Re-create client with a connection returning the preparation row.
    from types import SimpleNamespace
    settings = AppSettings(database_url='offline-only', attachment_dir='/tmp/unused',
                           site_base_url='https://site.example.test', site_script_token='token',
                           bunny_library='mock-library', bunny_access_key=None,
                           r2_account='a' * 32, r2_key_id='key', r2_secret_key='secret',
                           r2_image_bucket='pictures', r2_image_domain='img.example.test')

    def authorize(request: Request):
        return None

    app = FastAPI()
    app.include_router(publish_router(settings, lambda: nullcontext(PrepListConn()), authorize,
                                      repository=lambda _: SimpleNamespace(), load_originals=lambda *_: {}))
    resp = TestClient(app).get('/api/publish/local-preparations?frozenSite=https://site.example.test')
    assert resp.status_code == 200, resp.text
    assert any('AS "workId"' in sql and 'AS "defaultsRevision"' in sql and 'AS "serviceRevision"' in sql and 'AS "isAlbum"' in sql for sql in seen_sql)
    item = resp.json()['items'][0]
    assert item['workId'] == str(draft.id)
    assert item['site'] == 'https://site.example.test'
    assert item['defaultsRevision'] == 3
    assert item['serviceRevision'] == 7
    assert item['isAlbum'] is True
    assert item['state'] == 'failed'


# ---------- 需要隔离 PostgreSQL 的持久化测试（未设置 WVB_TEST_DATABASE_URL 时跳过） ----------
import os

DSN = os.environ.get('WVB_TEST_DATABASE_URL')


@pytest.mark.skipif(not DSN, reason='未设置 WVB_TEST_DATABASE_URL：相册数据库用例未实跑')
def test_album_database_draft_photos_mark_submitted_and_cleanup_guard(tmp_path):
    from app import store as db_store
    from app.db import connect
    from app.library_cleanup import _pending_drafts_for
    from app.migrate import migrate

    migrate(DSN)
    with connect(DSN) as conn:
        conn.execute('DELETE FROM drafts')
        asset_id = uuid4()
        conn.execute("INSERT INTO intake_assets (id, origin, media_kind, size_bytes) VALUES (%s, 'bot_dm', 'photo', 10)",
                     (asset_id,))
    files = AttachmentStore(tmp_path / 'attachments', 1024 * 1024)
    stored = files.put(photo_bytes(1), 'image/png', None)
    with connect(DSN) as conn:
        attachment = db_store.put_attachment(conn, stored)
        conn.execute("INSERT INTO photo_origins (id, asset_id, attachment_id, original_sha256, original_size, source_photo_id) "
                     "VALUES (%s, %s, %s, %s, %s, 1)",
                     (uuid4(), asset_id, attachment['id'], stored.sha256, stored.size))
        photo = DraftPhoto(id=uid(930), asset=str(asset_id), name='图片',
                           image=attachment_url(attachment['id'], 'image/png'))
        draft = Draft(id=uuid4(), mode='album', title='数据库相册', note='', date='', permission='公开',
                      episodes=[], frames=[], photos=[photo], coverIndex=0, metadata={'personIds': ['person-1']})
        saved = db_store.save_draft(conn, f'album:{draft.id}', draft, None, require_frame_origins=True)
        assert saved[0] == 1
        assert conn.execute('SELECT count(*) AS n FROM draft_photos WHERE draft_id=%s',
                            (draft.id,)).fetchone()['n'] == 1
        loaded = db_store.load_draft(conn, f'album:{draft.id}')[2]
        assert loaded.photos[0].asset == str(asset_id)
        assert _pending_drafts_for(conn, asset_id) == [(draft.id, 1, '数据库相册')]
        db_store.mark_assets_submitted(conn, draft.id)
        assert conn.execute('SELECT submitted_at FROM intake_assets WHERE id=%s',
                            (asset_id,)).fetchone()['submitted_at']
        # 活跃发布准备占用相册图片时，素材清理必须等待发布完成。
        conn.execute("INSERT INTO publish_preparations (work_id, version, site, make_public, defaults_revision, service_revision) "
                     "VALUES (%s, 1, 'site', true, 0, 0)", (draft.id,))
        assert db_store.has_unfinished_media_use(conn, asset_id) is True
        conn.execute('DELETE FROM publish_preparations WHERE work_id=%s', (draft.id,))
        conn.execute('DELETE FROM drafts WHERE id=%s', (draft.id,))
        assert conn.execute('SELECT count(*) AS n FROM draft_photos WHERE draft_id=%s',
                            (draft.id,)).fetchone()['n'] == 0
        # 图文视频帖：视频分集与 DraftPhoto（Telegram 图片）一起被标记为已提交。
        video_asset = uuid4()
        conn.execute("INSERT INTO intake_assets (id, origin, media_kind, size_bytes) VALUES (%s, 'bot_dm', 'video', 10)",
                     (video_asset,))
        episode = Episode(id=uuid4(), asset=str(video_asset), title='正片')
        frame = Frame(id=uuid4(), episode=episode.id, asset=photo.asset, ms=None, image=photo.image,
                      source='photo', photoId=photo.id, name=photo.name)
        mixed = Draft(id=uuid4(), mode='collection', title='图文视频', permission='公开', episodes=[episode],
                      frames=[frame], photos=[photo, DraftPhoto(id=uuid4(), asset=photo.asset, name='未使用',
                                                                image=photo.image)],
                      cover=Cover(name=photo.name, image=photo.image, id=photo.id, photoId=photo.id))
        saved_mixed = db_store.save_draft(conn, f'collection:{mixed.id}', mixed, None, require_frame_origins=True)
        assert [item.id for item in saved_mixed[2].photos] == [photo.id]
        assert conn.execute('SELECT count(*) AS n FROM draft_photos WHERE draft_id=%s',
                            (mixed.id,)).fetchone()['n'] == 1
        db_store.mark_assets_submitted(conn, mixed.id)
        rows = conn.execute('SELECT id, submitted_at FROM intake_assets WHERE id = ANY(%s)',
                            ([video_asset, asset_id],)).fetchall()
        assert all(row['submitted_at'] is not None for row in rows)
        conn.execute('DELETE FROM drafts WHERE id=%s', (mixed.id,))
