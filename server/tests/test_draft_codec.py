"""Payload shape, row mapping and the confirmations the owner asked for (round trip, isolation, ordering)."""
from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from app.drafts import (
    Cover,
    Draft,
    Episode,
    Frame,
    Route,
    Routes,
    attachment_id,
    attachment_url,
    check_slot,
    from_rows,
    to_rows,
)
from tests.samples import sample_draft


def round_trip(draft: Draft, types: dict[uuid.UUID, str], *, reverse_positions: bool = False) -> Draft:
    """to_rows → (rows as the database would hand them back) → from_rows."""
    rows = to_rows('collection', draft)
    episodes = [dict(r) for r in rows['episodes']]
    frames = [dict(r) for r in rows['frames']]
    if reverse_positions:  # position is what ordering depends on; the insert order must not matter
        episodes.reverse()
        frames.reverse()
    return from_rows(dict(rows['draft']), episodes, frames, types)


def test_round_trip_keeps_every_confirmed_field():
    draft, types = sample_draft()
    back = round_trip(draft, types)
    assert back.doc() == draft.doc()


def test_two_collections_round_trip_independent_slots_and_covers():
    saved = {}
    for i in (1, 2):
        draft, types = sample_draft()
        slot = f'collection:{draft.id}'
        check_slot(slot, draft)
        with pytest.raises(ValueError):
            check_slot(f'collection:{uuid.uuid4()}', draft)
        draft.episodes = draft.episodes[i:] + draft.episodes[:i]
        draft.frames = draft.frames[-i:] + draft.frames[:-i]
        frame = draft.frames[i+1]
        draft.cover = Cover(name=f'{i}', frameId=frame.id, image=frame.image)
        saved[slot] = (draft.doc(), to_rows(slot, draft), types)
    assert len(saved) == 2
    for slot, (expected, rows, types) in saved.items():
        assert rows['draft']['slot'] == slot
        assert from_rows(rows['draft'], rows['episodes'], rows['frames'], types).doc() == expected


def test_round_trip_preserves_six_frames_on_the_original_timeline():
    draft, types = sample_draft()
    back = round_trip(draft, types)
    per_episode = {e.title: 0 for e in back.episodes}
    titles = {e.id: e.title for e in back.episodes}
    for frame in back.frames:
        per_episode[titles[frame.episode]] += 1
    assert list(per_episode.values()) == [2, 1, 3]
    assert [f.ms for f in back.frames] == [1200, 3400, 800, 0, 41_000, 99_999]
    assert all(isinstance(f.ms, int) for f in back.frames)


def test_uploaded_poster_survives_as_an_attachment_reference():
    draft, types = sample_draft()
    back = round_trip(draft, types)
    assert back.cover is not None
    assert back.cover.frameId is None
    assert back.cover.name == 'poster.jpg'
    assert back.cover.id == draft.cover.id
    # Stored as an id, never as inline bytes.
    assert attachment_id(back.cover.image) == attachment_id(draft.cover.image)


def test_frame_cover_takes_its_image_from_that_frame():
    draft, types = sample_draft()
    frame = draft.frames[4]
    draft = draft.model_copy(update={'cover': Cover(name='frame.png', image=frame.image, frameId=frame.id)})
    back = round_trip(draft, types)
    assert back.cover.frameId == frame.id
    assert back.cover.image == frame.image
    assert back.cover.id == draft.cover.id
    # The rows record the frame as the cover source, not a separate attachment.
    rows = to_rows('collection', back)
    assert rows['draft']['cover_kind'] == 'frame'
    assert rows['draft']['cover_frame_id'] == frame.id
    assert rows['draft']['cover_attachment_id'] is None


def test_routes_keep_site_r2_and_the_directory_choice():
    draft, types = sample_draft()
    back = round_trip(draft, types)
    assert back.routes.cover.mode == 'r2'
    assert back.routes.cover.directory == 'custom'
    assert back.routes.shots.mode == 'site'
    # An unset directory stays absent, which the client reads as the legacy 'custom' default.
    assert 'directory' not in back.routes.shots.model_dump(exclude_none=True)


def test_drafts_without_routes_stay_without_routes():
    draft, types = sample_draft(with_routes=False)
    back = round_trip(draft, types)
    assert back.routes is None
    assert 'routes' not in back.doc()


def test_ordering_does_not_depend_on_row_insert_order():
    draft, types = sample_draft()
    assert round_trip(draft, types, reverse_positions=True).doc() == draft.doc()


def test_episode_order_and_gallery_order_move_independently():
    draft, types = sample_draft()
    episodes = list(reversed(draft.episodes))
    frames = [draft.frames[5], *draft.frames[:5]]  # gallery order changed, episode order too
    moved = draft.model_copy(update={'episodes': episodes, 'frames': frames})
    back = round_trip(moved, types)
    assert [e.asset for e in back.episodes] == ['a03', 'a02', 'a01']
    assert [f.ms for f in back.frames] == [99_999, 1200, 3400, 800, 0, 41_000]
    # Every capture is still bound to the episode it came from.
    by_id = {e.id: e.asset for e in draft.episodes}
    for frame in back.frames:
        assert by_id[frame.episode] == frame.asset


@pytest.mark.parametrize('slot', ['collection', 'single:a01'])
def test_slot_rules(slot):
    draft, _ = sample_draft()
    if slot == 'single:a01':
        draft = draft.model_copy(update={'episodes': [Episode(id=uuid.uuid4(), asset='a01', title='第一集')],
                                         'frames': [], 'cover': None})
    check_slot(slot, draft)


def test_single_slot_rejects_a_foreign_episode():
    draft, _ = sample_draft()
    with pytest.raises(ValueError, match='单片草稿'):
        check_slot('single:a09', draft)


@pytest.mark.parametrize('slot', ['draft', 'single:', 'single:a 1', 'collection:x'])
def test_slot_rules_reject_unknown_slots(slot):
    draft, _ = sample_draft()
    with pytest.raises(ValueError):
        check_slot(slot, draft)


def test_inline_data_url_is_refused():
    draft, types = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['image'] = 'data:image/png;base64,iVBORw0KGgo='
    with pytest.raises(ValidationError, match='data URL'):
        Draft.model_validate(payload)


def test_blank_title_is_refused():
    draft, _ = sample_draft()
    payload = draft.doc() | {'title': '   '}
    with pytest.raises(ValidationError, match='标题不能为空'):
        Draft.model_validate(payload)


def test_frame_pointing_at_another_draft_is_refused():
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['episode'] = str(uuid.uuid4())
    with pytest.raises(ValidationError, match='不存在的分集'):
        Draft.model_validate(payload)


def test_frame_asset_must_match_its_episode():
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['asset'] = 'a02'
    with pytest.raises(ValidationError, match='素材与所属分集不一致'):
        Draft.model_validate(payload)


def test_cover_frame_must_be_one_of_this_drafts_frames():
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['cover'] = {'name': 'x.png', 'image': payload['frames'][0]['image'], 'frameId': str(uuid.uuid4())}
    with pytest.raises(ValidationError, match='封面引用的截图不在本草稿中'):
        Draft.model_validate(payload)


def test_unknown_fields_are_refused_so_a_typo_cannot_be_silently_dropped():
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['timecode'] = '00:01.200'
    with pytest.raises(ValidationError):
        Draft.model_validate(payload)


@pytest.mark.parametrize('ms', [-1, 2**53])
def test_frame_points_require_nonnegative_safe_integer_ms(ms):
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['ms'] = ms
    with pytest.raises(ValidationError):
        Draft.model_validate(payload)


def test_fractional_milliseconds_are_refused():
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['ms'] = 1200.5
    with pytest.raises(ValidationError):
        Draft.model_validate(payload)


def test_deferred_telegram_photo_round_trips_with_empty_image_and_photo_id():
    from app.drafts import DraftPhoto

    work_id = uuid.uuid4()
    ep_id = uuid.uuid4()
    photo_id = uuid.uuid4()
    frame_id = uuid.uuid4()
    cover_id = uuid.uuid4()
    photo_asset = str(uuid.uuid4())
    video_draft = Draft(
        id=work_id,
        mode='collection',
        title='待拉原图图文帖',
        permission='公开',
        episodes=[Episode(id=ep_id, asset=str(uuid.uuid4()), title='正片')],
        frames=[Frame(id=frame_id, episode=ep_id, asset=photo_asset, ms=None, image='',
                      source='photo', photoId=photo_id, name='p1.jpg')],
        photos=[DraftPhoto(id=photo_id, asset=photo_asset, image='', name='p1.jpg')],
        cover=Cover(id=cover_id, name='p1.jpg', image='', photoId=photo_id),
    )
    rows = to_rows(f'collection:{work_id}', video_draft)
    assert rows['draft']['cover_kind'] == 'upload'
    assert rows['draft']['cover_attachment_id'] is None
    assert rows['draft']['cover_photo_id'] == photo_id
    assert rows['frames'][0]['image_attachment_id'] is None
    assert rows['frames'][0]['photo_id'] == photo_id
    assert rows['photos'][0]['attachment_id'] is None

    reconstructed = from_rows(rows['draft'], rows['episodes'], rows['frames'], {}, rows['photos'])
    assert reconstructed.photos[0].image == ''
    assert reconstructed.frames[0].source == 'photo'
    assert reconstructed.frames[0].photoId == photo_id
    assert reconstructed.frames[0].image == ''
    assert reconstructed.cover is not None
    assert reconstructed.cover.photoId == photo_id
    assert reconstructed.cover.image == ''

    album_id = uuid.uuid4()
    album = Draft(
        id=album_id,
        mode='album',
        title='待拉原图相册',
        permission='公开',
        photos=[DraftPhoto(id=photo_id, asset=photo_asset, image='', name='a1.jpg')],
        coverIndex=0,
    )
    album_rows = to_rows(f'album:{album_id}', album)
    assert album_rows['photos'][0]['attachment_id'] is None
    album_back = from_rows(album_rows['draft'], album_rows['episodes'], album_rows['frames'], {}, album_rows['photos'])
    assert album_back.mode == 'album'
    assert album_back.photos[0].id == photo_id
    assert album_back.photos[0].image == ''
