from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .. import store
from ..bunny import list_mock_collections, read_mappings, resolve_and_bind, route_collection
from ..drafts import Routes
from ..publish_capability import PublishCapability
from ..publish_jobs import (
    FrozenAlbumSnapshot, FrozenSnapshot, JobService, Original, Receipt, Settings, SnapshotKey, StepKey, StepState,
)
from ..publish_jobs.service import SITE_PREFLIGHT_CONTRACT, _graph
from ..publish_jobs.snapshot import snapshot_images
from ..publish_runtime import require_cached_originals
from ..site_metadata import read_catalog


class PublicationUnsettled(ValueError):
    """The previous public write may still arrive; settle it before confirming a new version."""


class ImageDefaultsConflict(ValueError):
    pass


def _key(key: SnapshotKey) -> tuple[str, UUID, int]:
    return key.site, key.work_id, key.version


def _lock_id(site: str, work_id: UUID) -> int:
    # Postgres advisory locks are database-scoped; a hash collision only adds serialization.
    digest = sha256(b'wvb:publish:' + work_id.bytes + site.encode('utf-8')).digest()
    return int.from_bytes(digest[:8], signed=True)


class PostgresPublishStore:
    """Use an exclusive app.db.connect() connection per request/worker operation.

    Pass the same instance as both domain stores, preferably via job_service().
    Use confirm_saved() to freeze the server-side draft, not a client draft.
    An outer atomic() can combine local reads and confirmation on this same
    connection. Do not send requests to media or site services within atomic().
    """

    def __init__(self, conn: Connection):
        self.conn = conn
        self._work: tuple[str, UUID] | None = None

    @contextmanager
    def atomic(self, site: str, work_id: UUID) -> Iterator[None]:
        work = (site, work_id)
        if self._work is not None:
            self._require_work(*work)
            with self.conn.transaction():  # domain operations nest via savepoints
                yield
            return
        if not self.conn.autocommit or self.conn.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError('use an idle autocommit connection; compose writes inside publish atomic()')
        with self.conn.transaction():
            # Use a fresh statement snapshot after waiting for a concurrent confirmer.
            self.conn.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
            self.conn.execute('SELECT pg_advisory_xact_lock(%s::bigint)', (_lock_id(*work),))
            self._work = work
            try:
                yield
            finally:
                self._work = None

    def _require_work(self, site: str, work_id: UUID) -> None:
        if self._work != (site, work_id):
            raise RuntimeError('publish store access requires atomic() for the same site and work')

    def _clock(self) -> datetime:
        # A common lease clock across processes, sampled after waiting for the work lock.
        return self.conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']

    def job_service(self, *, download_registration: bool = False,
                    require_publication_approval: bool = False, require_verified_originals: bool = False,
                    require_verified_site_preflight: bool = False,
                    execution_blocked: bool = False,
                    write_allowed=None, site_fence_allowed=None) -> JobService:
        return JobService(self, self, download_registration=download_registration,
                          require_publication_approval=require_publication_approval,
                          require_verified_originals=require_verified_originals,
                          require_verified_site_preflight=require_verified_site_preflight,
                          execution_blocked=execution_blocked, write_allowed=write_allowed,
                          site_fence_allowed=site_fence_allowed, clock=self._clock)

    def lock_service_revision(self) -> int:
        if self._work is None:
            raise RuntimeError('locking service configuration requires a publication transaction')
        # Keep the configured destination stable until the snapshot and queue commit.
        return self.conn.execute('SELECT revision FROM service_config WHERE singleton FOR SHARE').fetchone()['revision']

    def image_defaults(self, *, lock: bool = False) -> tuple[int, Routes]:
        if lock and self._work is None:
            raise RuntimeError('locking image defaults requires a publication transaction')
        clause = ' FOR SHARE' if lock else ''
        row = self.conn.execute('SELECT revision, cover, shots FROM publish_image_defaults WHERE singleton' + clause).fetchone()
        return row['revision'], Routes.model_validate({'cover': row['cover'], 'shots': row['shots']})

    def save_image_defaults(self, revision: int, routes: Routes) -> tuple[int, Routes]:
        cover, shots = (Jsonb(route) for route in (routes.cover.model_dump(mode='json'), routes.shots.model_dump(mode='json')))
        row = self.conn.execute('''UPDATE publish_image_defaults
            SET revision = revision + CASE WHEN cover = %s AND shots = %s THEN 0 ELSE 1 END,
                cover = %s, shots = %s, route_set_id = NULL
            WHERE singleton AND revision = %s RETURNING revision''', (cover, shots, cover, shots, revision)).fetchone()
        if row is None:
            raise ImageDefaultsConflict
        return row['revision'], routes

    check_original_cache = staticmethod(require_cached_originals)

    def capability(self, instance_id: UUID | None = None) -> PublishCapability | None:
        row = self.conn.execute('''SELECT payload FROM publish_capability
            WHERE singleton AND expires_at > clock_timestamp() AND (%s::uuid IS NULL OR instance_id = %s)''',
            (instance_id, instance_id)).fetchone()
        if row is None:
            return None
        try:
            return PublishCapability.model_validate(row['payload'])
        except ValidationError:
            return None

    def start_capability(self, instance_id: UUID, capability: PublishCapability, ttl: int) -> None:
        # 只有持有专用会话锁的连接可以接管发布状态。
        self.conn.execute('''INSERT INTO publish_capability (singleton, instance_id, payload, expires_at)
            VALUES (true, %s, %s, clock_timestamp() + make_interval(secs => %s))
            ON CONFLICT (singleton) DO UPDATE SET instance_id = excluded.instance_id,
              payload = excluded.payload, expires_at = excluded.expires_at''',
            (instance_id, Jsonb(capability.model_dump(mode='json')), ttl))

    def renew_capability(self, instance_id: UUID, capability: PublishCapability, ttl: int) -> bool:
        return self.conn.execute('''UPDATE publish_capability SET payload = %s,
                expires_at = clock_timestamp() + make_interval(secs => %s)
            WHERE singleton AND instance_id = %s AND expires_at > clock_timestamp()''',
            (Jsonb(capability.model_dump(mode='json')), ttl, instance_id)
        ).rowcount == 1

    def expire_capability(self, instance_id: UUID) -> None:
        self.conn.execute('UPDATE publish_capability SET expires_at = clock_timestamp() WHERE singleton AND instance_id = %s',
                          (instance_id,))

    def saved_draft(self, key: SnapshotKey):
        self._require_work(key.site, key.work_id)
        slot = self._lock_saved_version(key)
        return store.load_draft(self.conn, slot)[2]

    def bunny_collections(self, library: str) -> dict[str, str]:
        return read_mappings(self.conn, library)

    def queued(self, site: str, *, reconcile_only: bool = False) -> list[SnapshotKey]:
        rows = self.conn.execute("""SELECT j.work_id, j.version FROM publish_jobs AS j
            WHERE j.site = %s AND EXISTS (
                SELECT 1 FROM publish_steps AS s
                WHERE (s.site, s.work_id, s.version) = (j.site, j.work_id, j.version)
                  AND (s.retry_at IS NULL OR s.retry_at <= clock_timestamp())
                  AND ((s.status = 'unknown' AND s.checkpoint->'manual_review' IS DISTINCT FROM 'true'::jsonb)
                       OR (s.status = 'running' AND s.leased_until <= clock_timestamp())
                       OR (NOT %s AND s.status IN ('pending', 'retry') AND NOT EXISTS (
                           SELECT 1 FROM publish_jobs AS newer WHERE newer.site = j.site
                             AND newer.work_id = j.work_id AND newer.version > j.version))))
            ORDER BY j.confirmed_at, j.work_id, j.version""", (site, reconcile_only)).fetchall()
        return [SnapshotKey(site=site, **row) for row in rows]

    def list_latest(self, site: str, *, after: UUID | None, limit: int) -> list[SnapshotKey]:
        rows = self.conn.execute('''SELECT work_id, max(version) AS version FROM publish_jobs
            WHERE site = %s AND (%s::uuid IS NULL OR work_id > %s::uuid)
            GROUP BY work_id ORDER BY work_id LIMIT %s''', (site, after, after, limit)).fetchall()
        return [SnapshotKey(site=site, **row) for row in rows]

    def list_latest_local(self, site: str, *, after: UUID | None, limit: int, state: str | None):
        conditions = {
            None: 'true',
            'pending': store.PENDING_PUBLISH_STEP + """ AND NOT EXISTS (
                SELECT 1 FROM publish_steps done
                WHERE (done.site,done.work_id,done.version)=(s.site,s.work_id,s.version)
                  AND done.kind='publish' AND done.status='succeeded')""",
            'failed': "s.status='failed'",
            'unknown': "s.status='unknown'",
        }
        if state=='':state=None
        if state not in conditions:
            raise ValueError('未知发布筛选状态。')
        rows=self.conn.execute('''WITH latest AS (SELECT work_id,max(version) AS version FROM publish_jobs
            WHERE site=%s GROUP BY work_id) SELECT j.work_id,j.version FROM latest j
            WHERE (%s::uuid IS NULL OR j.work_id>%s::uuid) AND EXISTS(SELECT 1 FROM publish_steps s
            WHERE s.site=%s AND s.work_id=j.work_id AND s.version=j.version AND '''+conditions[state]+''')
            ORDER BY j.work_id LIMIT %s''',(site,after,after,site,limit)).fetchall()
        return [SnapshotKey(site=site,**row) for row in rows]

    def list_versions(self, site: str, work_id: UUID, *, before: int | None, limit: int) -> list[dict]:
        self._require_work(site, work_id)
        return self.conn.execute('''SELECT j.version, j.snapshot->>'title' AS title, j.confirmed_at,
            coalesce(s.status = 'succeeded' AND (j.snapshot->'make_public' IS DISTINCT FROM 'false'::jsonb), false) AS published
            FROM publish_jobs AS j LEFT JOIN publish_steps AS s
              ON (s.site, s.work_id, s.version) = (j.site, j.work_id, j.version) AND s.kind = 'publish' AND s.subject = ''
            WHERE j.site = %s AND j.work_id = %s AND (%s::integer IS NULL OR j.version < %s)
            ORDER BY j.version DESC LIMIT %s''', (site, work_id, before, before, limit)).fetchall()

    def reschedule(self, key: SnapshotKey, step: StepKey, now: datetime, checkpoint: dict) -> None:
        self._require_work(key.site, key.work_id)
        self.conn.execute('''UPDATE publish_steps SET retry_at = NULL, updated_at = %s, checkpoint = checkpoint || %s
            WHERE (site, work_id, version) = (%s, %s, %s) AND kind = %s AND subject = %s
              AND status IN ('retry', 'unknown')''', (now, Jsonb(checkpoint), *_key(key), step.kind, step.subject))

    def recheck_failed_bunny(self, key: SnapshotKey, step: StepKey, now: datetime) -> None:
        self._require_work(key.site, key.work_id)
        self.conn.execute("""UPDATE publish_steps SET status = 'retry', retry_at = NULL, updated_at = %s
            WHERE (site, work_id, version) = (%s, %s, %s) AND kind = 'bunny_ready' AND subject = %s
              AND status = 'failed'""", (now, *_key(key), step.subject))

    def recheck_failed_original(self, key: SnapshotKey, step: StepKey, now: datetime) -> None:
        self._require_work(key.site, key.work_id)
        self.conn.execute("""UPDATE publish_steps SET status = 'retry', retry_at = NULL, updated_at = %s
            WHERE (site, work_id, version) = (%s, %s, %s) AND kind = %s AND subject = %s
              AND status = 'failed' AND checkpoint->'original_unavailable' = 'true'::jsonb""",
                          (now, *_key(key), step.kind, step.subject))

    def approve_publication(self, key: SnapshotKey, service: JobService) -> None:
        with self.atomic(key.site, key.work_id):
            status = service.status(key)
            step = status.by_step(StepKey(kind='publish'))
            if status.superseded:
                raise ValueError('当前任务已被新版本替代。')
            if status.published or status.approved_at is not None:
                return
            if not service.can_approve_publication(key):
                raise ValueError('分集下载、图片与站点就绪回执齐备后才能公开。')
            self.conn.execute('''INSERT INTO publish_approvals (site, work_id, version)
                VALUES (%s, %s, %s) ON CONFLICT DO NOTHING''', _key(key))

    def approval_time(self, key: SnapshotKey) -> datetime | None:
        self._require_work(key.site, key.work_id)
        row = self.conn.execute('''SELECT approved_at FROM publish_approvals
            WHERE (site, work_id, version) = (%s, %s, %s)''', _key(key)).fetchone()
        return row['approved_at'] if row else None

    def _lock_saved_version(self, key: SnapshotKey) -> str:
        row = self.conn.execute('SELECT slot, version FROM drafts WHERE id = %s FOR UPDATE', (key.work_id,)).fetchone()
        if row is None or row['version'] != key.version:
            raise store.Conflict(row['version'] if row else None)
        return row['slot']

    def confirm_saved(self, site: str, work_id: UUID, version: int, originals: Mapping[str, Original],
                      settings: Settings, *, metadata: Mapping | None = None,
                      bunny_directory: tuple[str, str, list[dict]] | None = None, write_allowed=None,
                      reload_originals=None, media_cache_dir=None, make_public: bool = True) -> FrozenSnapshot:
        """Return the existing job even if its draft was edited or removed later.

        Originals and mapped site metadata are trusted, version-specific inputs.
        A live caller can supply its freshly fetched (person ID, name, collections).
        The default mock library can resolve names using the local fixtures.
        A new job locks the saved draft row until snapshot, steps and pins commit.
        """
        key = SnapshotKey(site=site, work_id=work_id, version=version)
        with self.atomic(key.site, key.work_id):
            prior = self.get(key)
            if prior is not None:
                return prior
            slot = self._lock_saved_version(key)
            _, _, draft = store.load_draft(self.conn, slot)
            asset_ids = {episode.asset for episode in draft.episodes}
            asset_ids.update(photo.asset for photo in draft.photos)
            for asset_id in sorted(asset_ids):
                store.lock_media_retention(self.conn, asset_id, wait=True)
            if reload_originals is not None:
                originals = reload_originals(draft)
                self.check_original_cache(draft, originals, media_cache_dir)
            if draft.mode != 'album' and bunny_directory is None and settings.bunny_library == 'mock-library' and draft.bunnyPersonId:
                name = read_catalog(None, None).person_name(draft.bunnyPersonId)
                if name:
                    bunny_directory = (draft.bunnyPersonId, name, list_mock_collections(self.conn, settings.bunny_library))
            if bunny_directory is not None:
                person_id, name, rows = bunny_directory
                if person_id != draft.bunnyPersonId:
                    raise ValueError('Bunny 目录候选与当前草稿的路由网红不符。')
                match = resolve_and_bind(self.conn, settings.bunny_library, person_id, name, rows)
                if not match.collection_id:
                    route_collection(person_id, {})
            if draft.mode != 'album' and not draft.direct_collection(settings.bunny_library):
                mappings = self.bunny_collections(settings.bunny_library)
                route_collection(draft.bunnyPersonId, mappings)
                settings = settings.model_copy(update={'bunny_collections': mappings})
            return self.job_service(write_allowed=write_allowed).confirm(key.site, key.version, draft, originals, settings,
                                                                         metadata=metadata, origins=store.frame_origins(self.conn, draft),
                                                                         photo_origins=store.photo_origins(self.conn, draft),
                                                                         make_public=make_public)

    def get(self, key: SnapshotKey) -> FrozenSnapshot | FrozenAlbumSnapshot | None:
        self._require_work(key.site, key.work_id)
        row = self.conn.execute('SELECT snapshot FROM publish_jobs WHERE site = %s AND work_id = %s AND version = %s',
                                _key(key)).fetchone()
        if row is None:
            return None
        raw = row['snapshot']
        return FrozenAlbumSnapshot.model_validate(raw) if raw.get('kind') == 'album' else FrozenSnapshot.model_validate(raw)

    def latest(self, site: str, work_id: UUID) -> int | None:
        self._require_work(site, work_id)
        return self.conn.execute('SELECT max(version) AS latest FROM publish_jobs WHERE site = %s AND work_id = %s',
                                 (site, work_id)).fetchone()['latest']

    def insert(self, snapshot: FrozenSnapshot) -> None:
        key = snapshot.key
        self._require_work(key.site, key.work_id)
        self._lock_saved_version(key)
        # A publish request already prepared outside the DB cannot be recalled.
        # Wait for definitive reconciliation before confirming a successor, even after expiry.
        if self.conn.execute(
            "SELECT 1 FROM publish_steps WHERE site = %s AND work_id = %s AND version < %s "
            "AND kind = 'publish' AND status IN ('running', 'unknown') LIMIT 1", _key(key),
        ).fetchone() is not None:
            raise PublicationUnsettled('previous publication must settle before confirming this version')

        self.conn.execute('INSERT INTO publish_jobs (site, work_id, version, snapshot) VALUES (%s, %s, %s, %s)',
                          (*_key(key), Jsonb(snapshot.model_dump(mode='json'))))
        with self.conn.cursor() as cur:
            # Share the domain's graph so every claimable StepKey is seeded exactly once.
            cur.executemany('INSERT INTO publish_steps (site, work_id, version, kind, subject) '
                            'VALUES (%s, %s, %s, %s, %s)',
                            [(*_key(key), step.kind, step.subject) for step in _graph(snapshot)])
            attachment_ids = sorted({i.attachment_id for i in snapshot_images(snapshot)})
            cur.executemany('INSERT INTO publish_attachment_pins (site, work_id, version, attachment_id) '
                            'VALUES (%s, %s, %s, %s)', [(*_key(key), id_) for id_ in attachment_ids])
            cur.executemany('INSERT INTO publish_original_pins '
                            '(site, work_id, version, episode_id, asset_id, original_ref, source_version) '
                            'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                            [(*_key(key), e.episode_id, e.asset_id, e.original.ref, e.original.version)
                             for e in snapshot.episodes])

    def list_for_work(self, site: str, work_id: UUID) -> list[tuple[SnapshotKey, StepState]]:
        self._require_work(site, work_id)
        rows = self.conn.execute(
            'SELECT version, kind, subject, status, token, claim_action, leased_until, updated_at, attempts, '
            'retry_at, checkpoint, receipt, reason FROM publish_steps WHERE site = %s AND work_id = %s '
            'ORDER BY version, kind, subject', (site, work_id),
        )
        states = []
        for row in rows:
            key = SnapshotKey(site=site, work_id=work_id, version=row.pop('version'))
            step = StepKey(kind=row.pop('kind'), subject=row.pop('subject'))
            receipt = row.pop('receipt')
            states.append((key, StepState(step=step, receipt=None if receipt is None else Receipt(data=receipt), **row)))
        return states

    def put(self, key: SnapshotKey, state: StepState) -> None:
        self._require_work(key.site, key.work_id)
        # JobService checks ownership (token + claim action) within the same
        # transaction. SQL also fences expiration at the instant of the write:
        # a renewed/new claim stays live, and a replacement claim needs a fresh
        # attempt number and an expired lease if the previous state was running.
        cols = state.model_dump(exclude={'step', 'checkpoint', 'receipt'})
        cols.update(checkpoint=Jsonb(state.checkpoint), receipt=Jsonb(state.receipt.data) if state.receipt else None,
                    site_preflight_contract=SITE_PREFLIGHT_CONTRACT,
                    site=key.site, work_id=key.work_id, version=key.version, kind=state.step.kind,
                    subject=state.step.subject)
        updated = self.conn.execute(
            """UPDATE publish_steps AS s SET status = %(status)s, token = %(token)s,
                     claim_action = %(claim_action)s, leased_until = %(leased_until)s, updated_at = %(updated_at)s,
                     attempts = %(attempts)s, retry_at = %(retry_at)s, checkpoint = %(checkpoint)s,
                     receipt = %(receipt)s, reason = %(reason)s
               WHERE site = %(site)s AND work_id = %(work_id)s AND version = %(version)s
                 AND kind = %(kind)s AND subject = %(subject)s
                 AND (
                   (%(status)s = 'running' AND %(leased_until)s::timestamptz > clock_timestamp()
                    AND %(attempts)s = s.attempts + 1
                    AND (s.status IN ('pending', 'retry', 'unknown')
                      OR (s.status = 'succeeded' AND s.kind = 'site_preflight' AND %(claim_action)s = 'execute'
                          AND s.receipt->>'read_contract' IS DISTINCT FROM %(site_preflight_contract)s)
                      OR (s.status = 'running' AND s.leased_until <= clock_timestamp())))
                   OR (s.status = 'running' AND s.leased_until > clock_timestamp()
                       AND %(attempts)s = s.attempts
                       AND (%(status)s IN ('retry', 'unknown', 'succeeded')
                          OR (%(status)s = 'failed' AND s.kind = 'bunny_ready' AND s.claim_action = 'execute'
                            AND s.checkpoint->'status' IN ('5'::jsonb, '6'::jsonb))
                          OR (%(status)s = 'failed' AND s.kind IN ('source', 'r2_original', 'bunny_upload')
                            AND s.claim_action = 'execute' AND %(checkpoint)s::jsonb->'original_unavailable' = 'true'::jsonb)
                          OR (%(status)s = 'failed' AND s.kind IN ('site_draft', 'download', 'publish')
                            AND s.claim_action = 'reconcile')
                          OR (%(status)s = 'running' AND s.token = %(token)s AND s.claim_action = %(claim_action)s
                            AND %(leased_until)s::timestamptz > clock_timestamp())))
                 )""", cols,
        ).rowcount
        if updated != 1:
            raise ValueError('claim is stale or expired, or the step is not in the frozen queue')

    def original_is_pinned(self, ref: str, version: str) -> bool:
        """Cache retention lookup; the cache adapter owns physical retention."""
        return self.conn.execute(
            'SELECT 1 FROM publish_original_pins WHERE original_ref = %s AND source_version = %s LIMIT 1',
            (ref, version),
        ).fetchone() is not None
