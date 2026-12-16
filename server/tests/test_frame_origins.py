from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import assets_api, main, store
from app.config import Settings
from app.drafts import Cover, Draft, Episode, Frame, FrameOrigin, attachment_url
from app.publish_jobs import Claim, StepKey
from app.publish_jobs.snapshot import Original, Settings as FreezeSettings, SnapshotKey, freeze
from app.publish_media import PublishMedia
from tests.test_assets_api import TOKEN, WINTER, World, msg


def test_offline_server_capture_persists_both_hashes_and_detects_change(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.collect('g-winter', msg(WINTER, 9))
    world.login()
    asset_id = world.assets()[0]['id']
    original = world.cache / f'{asset_id}.mp4'
    original.write_bytes(b'original')
    jpg = b'\xff\xd8\xfffixture'
    attachment_id = uuid4()
    origin_id = uuid4()
    conn = Mock()
    conn.transaction.return_value = nullcontext()
    monkeypatch.setattr(main, 'PgIntakeStore', lambda _: world.intake)
    monkeypatch.setattr(main, 'PgFieldStore', lambda _: world.fields)
    monkeypatch.setattr(main, 'connect', lambda _: conn)
    monkeypatch.setattr(store, 'schema_version', lambda _: main.latest_version())
    monkeypatch.setattr(store, 'put_attachment', lambda _, stored: {
        'id': attachment_id, 'sha256': stored.sha256, 'media_type': stored.media_type,
    })
    record = Mock(return_value=Mock(id=origin_id))
    monkeypatch.setattr(store, 'put_frame_origin', record)
    monkeypatch.setattr(assets_api, 'frame_jpeg', lambda path, ms: jpg)
    monkeypatch.setattr(main, 'enabled', lambda: False)
    config = Settings('offline-unused', tmp_path / 'attachments', operator_token=TOKEN)
    with TestClient(main.create_app(config, media=world.locator)) as client:
        url = f'/api/assets/{asset_id}/frame?ms=400'
        assert client.post(url).status_code == 401
        record.assert_not_called()
        response = client.post(url, headers={'Authorization': f'Bearer {TOKEN}'})
        assert response.status_code == 200
        assert response.content == jpg
        assert response.headers['x-wvb-frame-origin'] == str(origin_id)
        assert response.headers['content-location'] == attachment_url(attachment_id, 'image/jpeg')
        assert record.call_args.kwargs == {
            'asset_id': UUID(asset_id),
            'original_sha256': sha256(b'original').hexdigest(), 'original_size': 8, 'ms': 400,
            'attachment': {'id': attachment_id, 'sha256': sha256(jpg).hexdigest(), 'media_type': 'image/jpeg'},
        }

        def replace(path, ms):
            path.write_bytes(b'changed original')
            return jpg

        monkeypatch.setattr(assets_api, 'frame_jpeg', replace)
        assert client.post(url, headers={'Authorization': f'Bearer {TOKEN}'}).status_code == 409
        assert record.call_count == 1


def test_offline_freeze_pins_captured_version_and_keeps_legacy_and_uploaded_images_unverified():
    asset_id, episode_id, attachment_id, origin_id = (uuid4() for _ in range(4))
    image = attachment_url(attachment_id, 'image/jpeg')
    version = f'intake:{asset_id}'
    origin = FrameOrigin(id=origin_id, asset_id=asset_id, original_version=version, original_sha256='a' * 64,
                         original_size=101, ms=400, attachment_id=attachment_id, image_sha256='b' * 64)
    frame = Frame(id=uuid4(), episode=episode_id, asset=str(asset_id), ms=400, image=image, originId=origin_id)
    legacy = frame.model_copy(update={'id': uuid4(), 'ms': 600, 'originId': None})
    draft = Draft(id=uuid4(), title='样本', permission='公开',
                  episodes=[Episode(id=episode_id, asset=str(asset_id), title='视频')],
                  frames=[frame, legacy], cover=Cover(name='手传海报', image=image))
    key = SnapshotKey(site='demo', work_id=draft.id, version=3)
    originals = {str(asset_id): Original(ref=str(asset_id), version=version)}
    settings = FreezeSettings(download_bucket='private-originals', bunny_library='demo')

    snapshot = freeze(key, draft, originals, settings, None, origins={origin_id: origin})
    assert snapshot.gallery[0].origin == origin
    assert snapshot.cover.origin is snapshot.gallery[1].origin is None
    assert snapshot.episodes[0].original.checksum == origin.original_sha256
    assert snapshot.episodes[0].original.size == origin.original_size
    assert snapshot.episodes[0].media_revision == origin.original_sha256
    legacy_draft = draft.model_copy(update={'frames': [legacy]})
    legacy_snapshot = freeze(key, legacy_draft, originals, settings, None)
    assert legacy_snapshot.episodes[0].object_key != snapshot.episodes[0].object_key

    claim = Claim(key=key, step=StepKey(kind='image', subject=str(frame.id)), token=uuid4(), action='execute', checkpoint={})
    media = PublishMedia(Mock(), Mock())
    result = media.run(snapshot, claim, pytest.fail, file=BytesIO(b'\xff\xd8\xfftampered'))
    assert result.status == 'retry'

    draft.cover = Cover(name='截图封面', image=image, frameId=frame.id)
    assert freeze(key, draft, originals, settings, None, origins={origin_id: origin}).cover.origin == origin

    with pytest.raises(ValueError, match='原片版本已变化'):
        changed = {str(asset_id): originals[str(asset_id)].model_copy(update={'checksum': 'c' * 64})}
        freeze(key, draft, changed, settings, None, origins={origin_id: origin})

    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [origin.model_dump()]
    assert store.frame_origins(conn, draft) == {origin.id: origin}
    frame.ms += 1
    with pytest.raises(ValueError, match='与服务端截帧记录不符'):
        store.frame_origins(conn, draft)


def test_offline_save_accepts_unchanged_legacy_and_rejects_unattributed_new_screenshot(monkeypatch):
    from tests.samples import sample_draft

    draft, _ = sample_draft()
    previous = [{key: row[key] for key in ('id', 'asset_id', 'ms', 'image_attachment_id')}
                for row in store.to_rows('collection', draft)['frames']]
    conn = Mock()
    conn.transaction.return_value = nullcontext()
    conn.cursor.return_value = nullcontext(Mock())
    conn.execute.return_value.fetchone.return_value = {'id': draft.id, 'version': 1}
    conn.execute.return_value.fetchall.return_value = previous
    saved = (2, None, draft)
    monkeypatch.setattr(store, 'load_draft', lambda *_: saved)

    draft.frames.reverse()
    assert store.save_draft(conn, 'collection', draft, 1, require_frame_origins=True) == saved

    draft.frames[0].ms += 1
    conn.execute.reset_mock()
    with pytest.raises(ValueError, match='新增或修改的截图'):
        store.save_draft(conn, 'collection', draft, 1, require_frame_origins=True)
    assert all(call.args[0].startswith('SELECT ') for call in conn.execute.call_args_list)
