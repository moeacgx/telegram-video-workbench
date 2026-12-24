"""Re-run against an explicitly disposable PostgreSQL using WVB_TEST_DATABASE_URL.

Each run creates and drops its own schema. Reconnection proves DB persistence,
not a PostgreSQL server restart or any actual remote media call.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg import sql

from app import store
from app.db import connect
from app.drafts import Draft, Route, Routes, attachment_url
from app.migrate import discover
from app.publish_capability import PublishCapability, PublishTarget
from app.publish_jobs import Original, Receipt, Settings, SnapshotKey, StepKey
from app.publish_pg import PostgresPublishStore, PublicationUnsettled
from app.publish_pg.repository import ImageDefaultsConflict


def test_0017_binds_independent_approval_to_version_and_restricts_runtime_roles():
    migrations = {version: statement for version, _, statement in discover()}
    statement = migrations['0017_publication_approval']
    assert 'FOREIGN KEY (site, work_id, version) REFERENCES publish_jobs ON DELETE RESTRICT' in statement
    assert 'approved_at timestamptz NOT NULL DEFAULT clock_timestamp()' in statement
    assert 'REVOKE ALL ON publish_approvals FROM PUBLIC' in statement
    assert 'GRANT INSERT (site, work_id, version) ON publish_approvals TO wvb_api;' in statement
    assert [line.strip() for line in statement.splitlines() if line.strip().startswith('GRANT')
            and 'wvb_publish' in line] == ['GRANT SELECT ON publish_approvals TO wvb_publish;']
    assert 'publish_steps' not in statement


def test_0018_and_0019_grant_publish_only_schema_visibility():
    migrations = {version: statement for version, _, statement in discover()}
    for version, table, columns in (
            ('0018_asset_rule_catalog', 'asset_rule_catalog', 'revision, configuration'),
            ('0019_publish_image_defaults', 'publish_image_defaults', 'revision, cover, shots')):
        grants = [line.strip() for line in migrations[version].splitlines() if line.strip().startswith('GRANT')]
        assert grants == [f'GRANT SELECT ON {table} TO wvb_api;',
                          f'GRANT UPDATE ({columns}) ON {table} TO wvb_api;',
                          f'GRANT REFERENCES ON {table} TO wvb_publish;']


@pytest.fixture
def database():
    dsn = os.environ.get('WVB_TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('WVB_TEST_DATABASE_URL was not set to a disposable PostgreSQL')
    schema = sql.Identifier(f'wvb_publish_test_{uuid4().hex}')

    @contextmanager
    def scoped_connection():
        with connect(dsn) as conn:
            conn.execute(sql.SQL('SET search_path TO {}').format(schema))
            conn.execute("SET statement_timeout = '10s'")
            yield conn

    with connect(dsn) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(schema))
        try:
            with scoped_connection() as conn, conn.transaction():
                for _, _, migration in discover():
                    conn.execute(migration)
            yield scoped_connection
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(schema))


@pytest.fixture
def sample(database):
    with database() as conn:
        images = [uuid4() for _ in range(3)]
        for image in images:
            conn.execute('INSERT INTO attachments (id, sha256, size_bytes, media_type, storage_key) '
                         "VALUES (%s, %s, 20, 'image/png', %s)",
                         (image, sha256(image.bytes).hexdigest(), str(image)))
        episodes = [dict(id=uuid4(), asset=f'a{i}', title=f'ep {i}') for i in (1, 2)]
        frames = [dict(id=uuid4(), episode=e['id'], asset=e['asset'], ms=20,
                       image=attachment_url(image, 'image/png'))
                  for e, image in zip(reversed(episodes), images[:2], strict=True)]
        draft = Draft(id=uuid4(), title='样例作品', date='2026-12-06', permission='公开', bunnyPersonId='person-a',
                      episodes=episodes, frames=frames,
                      cover={'name': '海报', 'image': attachment_url(images[-1], 'image/png')})
        store.save_draft(conn, 'collection', draft, None)
        conn.execute("INSERT INTO bunny_person_collections VALUES ('b1', 'person-a', 'test-collection')")
        originals = {e.asset: Original(ref=f'cache:{e.asset}', version='v1', size=30) for e in draft.episodes}
        return draft, originals, Settings(download_bucket='originals', bunny_library='b1')


def test_image_defaults_persist_and_reject_stale_write(database):
    with database() as conn:
        repo = PostgresPublishStore(conn)
        revision, initial = repo.image_defaults()
        assert revision == 0 and initial.cover.mode == initial.shots.mode == 'site'
    cover = Route(mode='r2', path='covers/{workId}', directory='custom')
    changed = Routes(cover=cover, shots=initial.shots)
    with database() as conn:
        repo = PostgresPublishStore(conn)
        assert repo.save_image_defaults(revision, changed) == (1, changed)
    with database() as conn:
        repo = PostgresPublishStore(conn)
        with repo.atomic('https://site.example.test', uuid4()):
            assert repo.image_defaults(lock=True) == (1, changed)
        with pytest.raises(ImageDefaultsConflict):
            repo.save_image_defaults(revision, initial)
        assert repo.save_image_defaults(1, changed) == (1, changed)


def test_capability_fences_replaced_and_expired_instances_and_keeps_history(database, sample):
    draft, originals, settings = sample
    site = 'https://site.example.test'
    target = PublishTarget(site=site, bunny_library='b1', download_bucket='originals', image_bucket=None, image_domain=None)
    capability = PublishCapability(target=target, configured=True, draft=True, download=True, publication=True, url_routes=[])
    first, second = uuid4(), uuid4()
    with database() as conn:
        repo = PostgresPublishStore(conn)
        repo.confirm_saved(site, draft.id, 1, originals, settings)
        repo.start_capability(first, capability, 45)
    with database() as conn:
        repo = PostgresPublishStore(conn)
        assert repo.capability(first) == repo.capability() == capability
        repo.start_capability(second, capability, 45)
        assert not repo.renew_capability(first, capability, 45)
        repo.expire_capability(first)
        assert repo.capability(first) is None and repo.capability(second) == capability
        repo.expire_capability(second)
        assert not repo.renew_capability(second, capability, 45)
        assert repo.capability() is None
        with repo.atomic(site, draft.id):
            row, = repo.list_versions(site, draft.id, before=None, limit=1)
            assert (row['version'], row['title'], row['published']) == (1, draft.title, False)
            assert repo.list_versions(site, draft.id, before=1, limit=1) == []


def test_list_versions_keeps_album_draft_unpublished(database):
    site = 'https://site.example.test'
    album, video = uuid4(), uuid4()
    with database() as conn:
        for work, snapshot in (
            (album, {'kind': 'album', 'make_public': False}),
            (video, {'kind': 'video'}),
        ):
            conn.execute('INSERT INTO publish_jobs (site, work_id, version, snapshot) VALUES (%s, %s, 1, %s)',
                         (site, work, Jsonb({'key': {'site': site, 'work_id': str(work), 'version': 1},
                                             'title': '作品', **snapshot})))
            conn.execute("INSERT INTO publish_steps (site, work_id, version, kind, subject, status, receipt) "
                         "VALUES (%s, %s, 1, 'publish', '', 'succeeded', %s)",
                         (site, work, Jsonb({'published': True})))
        repo = PostgresPublishStore(conn)
        with repo.atomic(site, album):
            assert repo.list_versions(site, album, before=None, limit=1)[0]['published'] is False
        with repo.atomic(site, video):
            assert repo.list_versions(site, video, before=None, limit=1)[0]['published'] is True


def test_confirmation_is_idempotent_after_edit_and_pins_independent_orders(database, sample):
    draft, originals, settings = sample
    with database() as conn:
        frozen = PostgresPublishStore(conn).confirm_saved('site', draft.id, 1, originals, settings)
        draft.title = 'edited'
        draft.episodes.reverse()
        draft.frames.reverse()
        store.save_draft(conn, 'collection', draft, 1)

    with database() as conn:
        repo = PostgresPublishStore(conn)
        assert repo.confirm_saved('site', draft.id, 1, {}, Settings(download_bucket='changed', bunny_library='b2')) == frozen
        assert [e.episode_id for e in frozen.episodes] == [e.id for e in reversed(draft.episodes)]
        assert [i.image_id for i in frozen.gallery] == [f.id for f in reversed(draft.frames)]
        assert frozen.gallery[0].episode_id == frozen.episodes[1].episode_id
        assert conn.execute('SELECT count(*) AS n FROM publish_jobs').fetchone()['n'] == 1
        with repo.atomic('site', draft.id):
            assert len(repo.list_for_work('site', draft.id)) == 17
        assert all(d.status == 'pending' for d in repo.job_service().status(frozen.key).states)
        assert conn.execute('SELECT count(*) AS n FROM publish_original_pins').fetchone()['n'] == 2
        original = frozen.episodes[0].original
        assert repo.original_is_pinned(original.ref, original.version)
        assert not repo.original_is_pinned(original.ref, 'different-version')
        with pytest.raises(psycopg.errors.RaiseException, match='immutable'):
            conn.execute("UPDATE publish_jobs SET snapshot = jsonb_set(snapshot, '{title}', '\"edited\"')")
        store.delete_all(conn)
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute('DELETE FROM attachments WHERE id = %s', (frozen.cover.attachment_id,))
        assert repo.confirm_saved('site', draft.id, 1, {}, settings) == frozen


def test_concurrent_first_confirmation_creates_one_job_and_one_step_set(database, sample):
    draft, originals, settings = sample
    start = Barrier(2, timeout=10)

    def confirm(title):
        with database() as conn:
            repo = PostgresPublishStore(conn)
            start.wait()
            return repo.confirm_saved('site', draft.id, 1, originals, settings.model_copy(update={'download_bucket': title}))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(confirm, ('lib-one', 'lib-two'))
    assert first == second
    with database() as conn:
        assert conn.execute('SELECT count(*) AS n FROM publish_jobs').fetchone()['n'] == 1
        assert conn.execute('SELECT count(*) AS n FROM publish_steps').fetchone()['n'] == 17


def test_failed_confirmation_rolls_back_snapshot_steps_and_pins(database, sample):
    draft, originals, settings = sample
    key = SnapshotKey(site='site', work_id=draft.id, version=1)
    with database() as conn:
        repo = PostgresPublishStore(conn)
        with pytest.raises(store.Conflict) as error:
            repo.confirm_saved('site', draft.id, 2, originals, settings)
        assert error.value.current == 1
        with pytest.raises(RuntimeError, match='forced rollback'):
            with repo.atomic('site', draft.id):
                repo.confirm_saved('site', draft.id, 1, originals, settings)
                raise RuntimeError('forced rollback')
    with database() as conn:
        repo = PostgresPublishStore(conn)
        with repo.atomic('site', draft.id):
            assert repo.get(key) is None
            assert repo.list_for_work('site', draft.id) == []
        for count in conn.execute('SELECT (SELECT count(*) FROM publish_attachment_pins) AS images, '
                                  '(SELECT count(*) FROM publish_original_pins) AS originals'):
            assert count == {'images': 0, 'originals': 0}


def test_submitted_assets_leave_library_while_remaining_available_to_workers(database):
    from app.intake import PgIntakeStore
    from app.intake.store import AssetQuery

    with database() as conn:
        assets = [uuid4(), uuid4()]
        for asset_id in assets:
            conn.execute("INSERT INTO intake_assets (id, origin, media_kind) VALUES (%s, 'relay', 'video')",
                         (asset_id,))
        intake = PgIntakeStore(conn)
        assert intake.list_assets(AssetQuery()).active_count == 2
        work_id=uuid4()
        conn.execute("INSERT INTO drafts (id,slot,version,title,permission) VALUES (%s,%s,1,'作品','公开')",
                     (work_id,f'single:{assets[0]}'))
        conn.execute("INSERT INTO episodes (id,draft_id,asset_id,title,position) VALUES (%s,%s,%s,'分集',0)",
                     (uuid4(),work_id,str(assets[0])))
        store.mark_assets_submitted(conn,work_id)
        store.mark_assets_submitted(conn,work_id)
        page = intake.list_assets(AssetQuery())
        assert [item.asset.id for item in page.items] == [assets[1]]
        assert page.active_count == 1
        assert intake.asset(assets[0]) is not None
        assert not intake.asset(assets[0]).trashed


def use(service, key, kind, subject='', **evidence):
    claim = service.claim(key, StepKey(kind=kind, subject=str(subject)))
    assert claim.action == 'execute'
    service.complete(claim, Receipt(data=evidence))


def test_reconnect_reloads_receipt_checkpoint_and_rejects_expired_owner(database, sample):
    draft, originals, settings = sample
    with database() as conn:
        repo = PostgresPublishStore(conn)
        snap = repo.confirm_saved('site', draft.id, 1, originals, settings)
        e = snap.episodes[0]
        r2 = StepKey(kind='r2_original', subject=str(e.episode_id))
        bunny = StepKey(kind='bunny_upload', subject=r2.subject)
        svc = repo.job_service()
        use(svc, snap.key, 'site_preflight', disposition='absent')
        use(svc, snap.key, 'source', e.episode_id, source_version=e.original.version, size=30, duration_ms=1000)
        use(svc, snap.key, 'r2_original', e.episode_id, size=30, bucket=snap.download_bucket, object_key=e.object_key)
        first = svc.claim(snap.key, bunny)
        old_until = svc.status(snap.key).by_step(bunny).state.leased_until
        svc.checkpoint(first, {'video_id': 'test-bunny', 'offset': 20}, lease_seconds=120)
        assert svc.status(snap.key).by_step(bunny).state.leased_until > old_until
        # Advance the stored deadline without sleeping or changing the database clock.
        conn.execute("UPDATE publish_steps SET leased_until = clock_timestamp() - interval '1 second' WHERE token = %s",
                     (first.token,))
    with database() as conn:
        svc = PostgresPublishStore(conn).job_service()
        status = svc.status(snap.key)
        assert status.by_step(r2).action == 'skip'
        assert status.by_step(r2).state.receipt.data['object_key'] == e.object_key
        with pytest.raises(ValueError, match='stale or expired'):
            svc.checkpoint(first, {'offset': 25}, lease_seconds=60)
        second = svc.claim(snap.key, bunny)
        assert second.token != first.token and second.action == 'reconcile'
        assert second.checkpoint == {'video_id': 'test-bunny', 'offset': 20}
        with pytest.raises(ValueError, match='stale or expired'):
            svc.complete(first, Receipt(data={'video_id': 'test-bunny', 'library': settings.bunny_library, 'collection_id': snap.bunny_collection_id}))
        svc.complete(second, Receipt(data={'video_id': 'test-bunny', 'library': settings.bunny_library, 'collection_id': snap.bunny_collection_id}))
    with database() as conn:
        status = PostgresPublishStore(conn).job_service().status(snap.key)
        assert status.by_step(bunny).state.attempts == 2
        assert status.by_step(bunny).state.receipt.data['video_id'] == 'test-bunny'


def test_missing_download_and_newer_confirmation_gate_publication(database, sample):
    draft, originals, settings = sample
    publish = StepKey(kind='publish')
    with database() as conn:
        repo = PostgresPublishStore(conn)
        snap = repo.confirm_saved('site', draft.id, 1, originals, settings)
        svc = repo.job_service(download_registration=True, require_publication_approval=True)
        assert repo.queued('site') == [snap.key]
        use(svc, snap.key, 'site_preflight', disposition='absent')
        for e in snap.episodes:
            use(svc, snap.key, 'source', e.episode_id, source_version=e.original.version, size=30, duration_ms=1000)
            use(svc, snap.key, 'r2_original', e.episode_id, size=30, bucket=snap.download_bucket, object_key=e.object_key)
            use(svc, snap.key, 'bunny_upload', e.episode_id, library=snap.bunny_library, video_id=str(e.episode_id), collection_id=snap.bunny_collection_id)
            use(svc, snap.key, 'bunny_ready', e.episode_id, library=snap.bunny_library, video_id=str(e.episode_id), status=4)
        for image in (snap.cover, *snap.gallery):
            use(svc, snap.key, 'image', image.step_subject, attachment_id=str(image.attachment_id), checksum='a' * 64)
        ids = {str(e.episode_id): f'ep-{e.number}' for e in snap.episodes}
        use(svc, snap.key, 'site_draft', site_work_id='web-work', is_draft=True, episode_ids=ids,
            images=[i.step_subject for i in (snap.cover, *snap.gallery)])
        assert svc.status(snap.key).by_step(publish).action == 'blocked'
        for e in snap.episodes:
            use(svc, snap.key, 'download', e.episode_id, site_work_id='web-work',
                site_episode_id=ids[str(e.episode_id)], size=30, object_key=e.object_key, resource_id=f'dl-{e.number}')
        use(svc, snap.key, 'site_ready', site_work_id='web-work', ready=True, draft_version=snap.key.version)
        assert svc.status(snap.key).by_step(publish).action == 'blocked'
        repo.approve_publication(snap.key, svc)
        approved_at = svc.status(snap.key).approved_at
        assert approved_at is not None
        repo.approve_publication(snap.key, svc)
        assert svc.status(snap.key).approved_at == approved_at
        in_flight = svc.claim(snap.key, publish)
        store.save_draft(conn, 'collection', draft, 1)
        with pytest.raises(PublicationUnsettled):
            repo.confirm_saved('site', draft.id, 2, originals, settings)
        svc.checkpoint(in_flight, {'site_dispatch_protocol': 1})
        svc.abandon(in_flight)

    with database() as conn:
        repo = PostgresPublishStore(conn)
        svc = repo.job_service(download_registration=True, require_publication_approval=True)
        with pytest.raises(PublicationUnsettled):
            repo.confirm_saved('site', draft.id, 2, originals, settings)
        reconcile = svc.claim(snap.key, publish)
        assert reconcile.action == 'reconcile'
        with pytest.raises(ValueError, match='execution claim'):
            svc.publish_payload(reconcile)
        svc.confirm_absent(reconcile)
        assert repo.confirm_saved('site', draft.id, 2, originals, settings).key.version == 2
        with pytest.raises(ValueError, match='superseded'):
            svc.claim(snap.key, publish)


def test_historical_preflight_can_be_replaced_by_current_read_contract(database, sample):
    from app.publish_jobs.service import SITE_PREFLIGHT_CONTRACT
    draft, originals, settings = sample
    with database() as conn:
        repo = PostgresPublishStore(conn)
        snap = repo.confirm_saved('site', draft.id, 1, originals, settings)
        preflight = StepKey(kind='site_preflight')
        use(repo.job_service(), snap.key, preflight.kind, disposition='absent')
        jobs = repo.job_service(require_verified_site_preflight=True)
        claim = jobs.claim(snap.key, preflight)
        jobs.complete(claim, Receipt(data={'disposition': 'absent', 'read_contract': SITE_PREFLIGHT_CONTRACT}))
        state = jobs.status(snap.key).by_step(preflight).state
        assert state.attempts == 2 and state.receipt.data['read_contract'] == SITE_PREFLIGHT_CONTRACT
