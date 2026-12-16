"""Database-backed confirmations. Skipped unless WVB_TEST_DATABASE_URL points at a disposable PostgreSQL.

Run against an isolated instance you created for this check:
    WVB_TEST_DATABASE_URL=postgresql://workbench:pw@127.0.0.1:55432/workbench_test pytest -m db
Every test clears the drafts table; never point this at a database you care about.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime

import pytest

from app import store
from app.attachments import AttachmentStore
from app.db import connect
from app.drafts import Draft, Episode
from app.migrate import latest_version, migrate
from tests.samples import sample_draft

DSN = os.environ.get('WVB_TEST_DATABASE_URL')

pytestmark = pytest.mark.skipif(
    not DSN, reason='未设置 WVB_TEST_DATABASE_URL：本机没有可用的隔离 PostgreSQL，数据库用例未实跑')


@pytest.fixture(scope='module', autouse=True)
def schema():
    if DSN:
        migrate(DSN)


@pytest.fixture
def conn():
    with connect(DSN) as c:
        c.execute('DELETE FROM drafts')
        yield c
        c.execute('DELETE FROM drafts')


@pytest.fixture
def files(tmp_path):
    return AttachmentStore(tmp_path / 'attachments', max_bytes=2 * 1024 * 1024)


def persist_images(draft: Draft, types: dict[uuid.UUID, str], conn, files) -> Draft:
    """Store every referenced image as a real immutable attachment and point the draft at the stored ids."""
    replacements: dict[str, str] = {}
    for old_id, media in types.items():
        body = str(old_id).encode() + b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
        stored = files.put(body, media, None)
        row = store.put_attachment(conn, stored)
        old = f'/api/attachments/{old_id}.'
        new = f'/api/attachments/{row["id"]}.'
        replacements[old] = new
    text = json.dumps(draft.doc(), ensure_ascii=False)
    for old, new in replacements.items():
        text = text.replace(old, new)
    return Draft.model_validate_json(text)


def test_migrate_is_idempotent():
    assert migrate(DSN) == []  # already applied by the fixture
    with connect(DSN) as c:
        assert store.schema_version(c) == latest_version()


def test_save_and_read_back_from_a_fresh_connection(conn, files):
    draft, types = sample_draft()
    draft = persist_images(draft, types, conn, files)
    first = store.save_draft(conn, 'collection', draft, None)
    assert first[0] == 1
    with connect(DSN) as other:  # a second connection, i.e. another service instance, reads the same draft
        version, saved_at, back = store.load_draft(other, 'collection')
    assert version == 1
    assert isinstance(saved_at, datetime)
    assert back.doc() == draft.doc()
    assert [e.asset for e in back.episodes] == ['a01', 'a02', 'a03']
    assert [f.ms for f in back.frames] == [1200, 3400, 800, 0, 41_000, 99_999]
    assert back.cover.frameId is None and back.cover.name == 'poster.jpg'


def attribution(draft: Draft) -> dict:
    return {frame.id: frame.episode for frame in draft.frames}


def test_optimistic_conflict_is_reported_with_the_current_version(conn, files):
    draft, types = sample_draft()
    draft = persist_images(draft, types, conn, files)
    single = draft.model_copy(update={
        'episodes': [Episode(id=uuid.uuid4(), asset='a01', title='一集')], 'frames': [], 'cover': None})
    store.save_draft(conn, 'single:a01', single, None)
    edited = single.model_copy(update={'title': '改过的标题'})
    with pytest.raises(store.Conflict) as caught:
        store.save_draft(conn, 'single:a01', edited, None)  # stale base: the slot already holds version 1
    assert caught.value.current == 1


def test_single_and_collection_drafts_stay_isolated(conn, files):
    collection, types = sample_draft()
    collection = persist_images(collection, types, conn, files)
    single = collection.model_copy(update={
        'id': uuid.uuid4(),
        'episodes': [Episode(id=uuid.uuid4(), asset='a01', title='只看这一集')],
        'frames': [], 'cover': None, 'title': '单片：清晨的雪原'})
    store.save_draft(conn, 'collection', collection, None)
    store.save_draft(conn, 'single:a01', single, None)
    _, _, back_collection = store.load_draft(conn, 'collection')
    _, _, back_single = store.load_draft(conn, 'single:a01')
    assert len(back_collection.episodes) == 3 and len(back_collection.frames) == 6
    assert back_collection.title == collection.title
    assert len(back_single.episodes) == 1 and back_single.frames == []
    assert back_single.title == '单片：清晨的雪原'


def test_reordering_keeps_captures_bound_to_their_episode(conn, files):
    draft, types = sample_draft()
    draft = persist_images(draft, types, conn, files)
    store.save_draft(conn, 'collection', draft, None)
    _, version, _ = store.load_draft(conn, 'collection')
    moved = draft.model_copy(update={'episodes': list(reversed(draft.episodes)),
                                     'frames': list(reversed(draft.frames))})
    store.save_draft(conn, 'collection', moved, version)
    _, _, back = store.load_draft(conn, 'collection')
    assert [e.asset for e in back.episodes] == ['a03', 'a02', 'a01']
    assert [f.ms for f in back.frames] == [99_999, 41_000, 0, 800, 3400, 1200]
    by_id = {e.id: e.asset for e in back.episodes}
    for frame in back.frames:
        assert by_id[frame.episode] == frame.asset
    # Same bindings as before the move: no capture silently jumped to another episode.
    assert attribution(back) == attribution(draft)


def test_saving_a_new_work_cannot_replace_legacy_collection(conn, files):
    draft, types = sample_draft()
    draft = persist_images(draft, types, conn, files)
    store.save_draft(conn, 'collection', draft, None)
    fresh = draft.model_copy(update={'id': uuid.uuid4(), 'title': '换一批试试', 'frames': [], 'cover': None})
    with pytest.raises(store.Conflict):
        store.save_draft(conn, 'collection', fresh, 1)
    assert conn.execute('SELECT count(*) AS n FROM drafts').fetchone()['n'] == 1


def test_independent_collection_slots(conn,files):
    expected={}
    for i in (1,2):
        draft,types=sample_draft()
        draft=persist_images(draft,types,conn,files)
        slot=f'collection:{draft.id}'
        store.save_draft(conn,slot,draft,None)
        draft.episodes=draft.episodes[i:]+draft.episodes[:i]
        draft.frames=draft.frames[i:]+draft.frames[:i]
        frame=draft.frames[-i]
        draft.cover=draft.cover.model_copy(update={'frameId':frame.id,'image':frame.image})
        store.save_draft(conn,slot,draft,1)
        expected[slot]=draft.doc()
    for slot,doc in expected.items():
        version,_,restored=store.load_draft(conn,slot)
        assert version==2 and restored.doc()==doc
    assert conn.execute('SELECT count(*) AS n FROM frames').fetchone()['n'] == 0
