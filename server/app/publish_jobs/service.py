"""Publish state machine; adapters execute or reconcile the claimed operation."""
from __future__ import annotations

import json
import re
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Callable, Iterable, Literal, Mapping, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, JsonValue

from ..drafts import Draft, FrameOrigin
from .snapshot import (
    Checksum, FrozenImage, FrozenModel, FrozenSnapshot, Original, PositiveInt, Settings, SnapshotKey,
    episode_cover_urls, freeze, freeze_album, is_album, snapshot_images,
)

Kind = Literal['source', 'r2_original', 'bunny_upload', 'bunny_ready', 'image', 'site_preflight',
               'site_draft', 'download', 'site_ready', 'publish']
Action = Literal['execute', 'reconcile']
SITE_WRITE_PHASES = {'site_draft': 'site_draft_post', 'download': 'site_download', 'publish': 'site_publish'}
SITE_PREFLIGHT_CONTRACT = 'workbench-source-read-v1'
_SITE_WRITES = set(SITE_WRITE_PHASES)
_REMOTE_WRITES = _SITE_WRITES | {'r2_original', 'bunny_upload'}  # plus R2 image steps
_ORIGINAL_STEPS = {'source', 'r2_original', 'bunny_upload'}


class StepKey(FrozenModel):
    kind: Kind
    subject: str = ''  # episode UUID, image UUID, 'cover', or empty for work-wide steps


class Receipt(FrozenModel):
    """Normalized, verified evidence from a trusted executor, never raw user input."""

    data: dict[str, JsonValue]


class StepState(FrozenModel):
    step: StepKey
    status: Literal['pending', 'running', 'unknown', 'retry', 'failed', 'succeeded'] = 'pending'
    token: UUID | None = None
    claim_action: Action | None = None
    leased_until: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    attempts: int = 0
    retry_at: AwareDatetime | None = None
    checkpoint: dict[str, JsonValue] = Field(default_factory=dict)
    receipt: Receipt | None = None
    reason: str | None = None


class Decision(FrozenModel):
    state: StepState
    action: Literal['execute', 'reconcile', 'blocked', 'wait', 'skip']
    reason: str | None = None

    @property
    def status(self) -> str:
        return self.state.status


class JobStatus(FrozenModel):
    key: SnapshotKey
    superseded: bool
    published: bool  # verified publication of this version, even if later superseded
    approved_at: AwareDatetime | None = None
    states: tuple[Decision, ...]

    def by_step(self, step: StepKey) -> Decision:
        for decision in self.states:
            if decision.state.step == step:
                return decision
        raise KeyError(step)


class Claim(FrozenModel):
    key: SnapshotKey
    step: StepKey
    token: UUID
    action: Action
    checkpoint: dict[str, JsonValue]


class DraftSubmission(FrozenModel):
    payload: dict[str, JsonValue]
    files: dict[str, tuple[UUID, ...]]  # attachment locators in multipart order, not bytes


class DownloadRegistration(FrozenModel):
    """冻结版本下某一集的站内绑定和私有原片证据。"""

    site_work_id: str
    site_episode_id: str
    episode_id: UUID
    resource_key: Literal['original'] = 'original'
    bucket: str
    object_key: str
    file_size_bytes: PositiveInt
    checksum: Checksum


class SnapshotStore(Protocol):
    """Both stores share this lock/transaction; no external I/O inside it.

    The adapter must serialize even the first confirm for a (site, work_id), enforce
    uniqueness of SnapshotKey, and insert the snapshot and queue job in one commit.
    Confirmation callers must read/check the requested server draft version consistently
    with that commit and arrange to pin the attachments and source versions it references.
    """

    def atomic(self, site: str, work_id: UUID) -> AbstractContextManager[None]: ...
    def get(self, key: SnapshotKey) -> FrozenSnapshot | None: ...
    def insert(self, snapshot: FrozenSnapshot) -> None: ...
    def latest(self, site: str, work_id: UUID) -> int | None: ...
    def approval_time(self, key: SnapshotKey) -> datetime | None: ...


class ReceiptStore(Protocol):
    """Read and upsert inside SnapshotStore.atomic; key is (SnapshotKey, StepKey).

    Include active/unknown writes of older versions, even with expired leases.
    Checkpoints contain locators/offsets/progress, not credentials or signed URLs.
    """

    def list_for_work(self, site: str, work_id: UUID) -> Iterable[tuple[SnapshotKey, StepState]]: ...
    def put(self, key: SnapshotKey, state: StepState) -> None: ...
    def reschedule(self, key: SnapshotKey, step: StepKey, now: datetime,
                   checkpoint: dict[str, JsonValue]) -> None: ...
    def recheck_failed_bunny(self, key: SnapshotKey, step: StepKey, now: datetime) -> None: ...
    def recheck_failed_original(self, key: SnapshotKey, step: StepKey, now: datetime) -> None: ...


def _s(kind: Kind, subject: str | UUID = '') -> StepKey:
    return StepKey(kind=kind, subject=str(subject))


def _graph(snapshot: FrozenSnapshot) -> dict[StepKey, tuple[StepKey, ...]]:
    preflight = _s('site_preflight')
    graph = {preflight: ()}
    if is_album(snapshot):
        images = []
        for image in snapshot.images:
            step = _s('image', image.step_subject)
            graph[step] = (preflight,)
            images.append(step)
        graph[_s('site_ready')] = tuple(images)
        graph[_s('publish')] = (_s('site_ready'),)
        return graph
    media = []
    downloads = []
    draft = _s('site_draft')
    for episode in snapshot.episodes:
        source, r2, upload, ready, download = (_s(kind, episode.episode_id) for kind in
                                                ('source', 'r2_original', 'bunny_upload', 'bunny_ready', 'download'))
        graph.update({source: (), upload: (preflight, source), ready: (upload,)})
        media.append(ready)
        if snapshot.download_bucket:
            graph[r2] = (preflight, source)
            media.append(r2)
            downloads.append(download)
    for image in (snapshot.cover, *snapshot.gallery):
        step = _s('image', image.step_subject)
        dependencies = (_s('source', image.episode_id),) if image.episode_id else ()
        graph[step] = (preflight, *dependencies) if image.mode == 'r2' else dependencies
        media.append(step)
    graph[draft] = (preflight, *media)
    graph.update({download: (draft,) for download in downloads})
    graph[_s('site_ready')] = tuple(downloads) or (draft,)
    graph[_s('publish')] = (_s('site_ready'),)
    return graph


def _observed(state: StepState, *, remote_write: bool, now: datetime) -> StepState:
    if state.status == 'running' and state.leased_until <= now:
        return state.model_copy(update={'status': 'unknown' if remote_write else 'retry',
                                        'token': None, 'claim_action': None, 'leased_until': None, 'reason': 'lease expired'})
    return state


def _remote_write(snapshot: FrozenSnapshot, step: StepKey) -> bool:
    return step.kind in _REMOTE_WRITES or (step.kind == 'image' and _lookup_image(snapshot, step).mode == 'r2')


def _lookup_image(snapshot: FrozenSnapshot, step: StepKey) -> FrozenImage:
    return next(image for image in snapshot_images(snapshot) if image.step_subject == step.subject)


def _lookup_episode(snapshot: FrozenSnapshot, step: StepKey):
    return next(e for e in snapshot.episodes if str(e.episode_id) == step.subject)


def _media_identity(snapshot: FrozenSnapshot, step: StepKey):
    if step.kind in ('r2_original', 'bunny_upload'):
        episode = _lookup_episode(snapshot, step)
        if step.kind == 'bunny_upload':
            return (step.kind, snapshot.bunny_library, snapshot.bunny_collection_id, episode.episode_id,
                    episode.asset_id, episode.original.version, episode.media_revision)
        return 'object', snapshot.storage.account if snapshot.storage else None, snapshot.download_bucket, episode.object_key
    if step.kind == 'image':
        image = _lookup_image(snapshot, step)
        if image.mode == 'r2':
            return 'object', image.storage.account if image.storage else None, image.bucket, image.object_key
    return None


class JobService:
    def __init__(self, snapshots: SnapshotStore, receipts: ReceiptStore, *, download_registration: bool = False,
                 require_publication_approval: bool = False, require_verified_originals: bool = False,
                 require_verified_site_preflight: bool = False,
                 execution_blocked: bool = False,
                 write_allowed: Callable[[FrozenSnapshot], bool] | None = None,
                 site_fence_allowed: Callable[[FrozenSnapshot], bool] | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.snapshots = snapshots
        self.receipts = receipts
        self.download_registration = download_registration  # enable only for verified adapters
        self.require_publication_approval = require_publication_approval
        self.require_verified_originals = require_verified_originals
        self.require_verified_site_preflight = require_verified_site_preflight
        self.execution_blocked = execution_blocked
        self.write_allowed = write_allowed
        self.site_fence_allowed = site_fence_allowed
        self.clock = clock

    def _allows_writes(self, snapshot: FrozenSnapshot) -> bool:
        return not self.execution_blocked and (self.write_allowed is None or self.write_allowed(snapshot))

    def _originals_verified(self, snapshot: FrozenSnapshot) -> bool:
        return not self.require_verified_originals or all(
            e.media_revision and e.original.checksum == e.media_revision and e.original.size is not None
            for e in snapshot.episodes)

    def confirm(self, site: str, version: int, draft: Draft, originals: Mapping[str, Original], settings: Settings,
                *, metadata: Mapping | None = None, origins: Mapping[UUID, FrameOrigin] | None = None,
                photo_origins=None, make_public: bool = True) -> FrozenSnapshot:
        key = SnapshotKey(site=site, work_id=draft.id, version=version)
        with self.snapshots.atomic(key.site, key.work_id):
            existing = self.snapshots.get(key)
            if existing is not None:
                return existing
            latest = self.snapshots.latest(key.site, key.work_id)
            if latest is not None and latest > version:
                raise ValueError('cannot confirm an older version')
            snapshot = (freeze_album(key, draft, settings, photo_origins, make_public=make_public) if draft.mode == 'album'
                        else freeze(key, draft, originals, settings, metadata, origins=origins))
            if not self._allows_writes(snapshot):
                raise ValueError('发布能力状态已变化，请重新预检。')
            self.snapshots.insert(snapshot)
            return snapshot

    def _load(self, key: SnapshotKey):
        snapshot = self.snapshots.get(key)
        if snapshot is None:
            raise KeyError(key)
        states = {(k, state.step): state for k, state in self.receipts.list_for_work(key.site, key.work_id)}
        superseded = self.snapshots.latest(key.site, key.work_id) > key.version
        return snapshot, states, superseded

    def _previous_media(self, snapshot, states):
        """Find overlapping writes and reusable Bunny IDs from older frozen inputs."""
        older_snapshots = {}
        overlapping = set()
        reusable = {}
        key = snapshot.key
        for (older, step), state in states.items():
            if older.version >= key.version or step.kind not in ('r2_original', 'image', 'bunny_upload'):
                continue
            unsettled = state.status in ('running', 'unknown')
            if not unsettled and (step.kind != 'bunny_upload' or not _done(state)):
                continue
            if older not in older_snapshots:
                older_snapshots[older] = self.snapshots.get(older)
            identity = _media_identity(older_snapshots[older], step)
            if identity is None:
                continue
            if unsettled:
                overlapping.add(identity)
                continue
            episode = _lookup_episode(older_snapshots[older], step)
            source = states.get((older, _s('source', step.subject)))
            checksum, size = episode.media_revision, episode.original.size
            evidence = state.receipt.data
            saved = state.checkpoint
            upload_proof = ((evidence.get('checksum'), evidence.get('size')) == (checksum, size)
                            or 'checksum' not in evidence and saved.get('phase') == 'bunny_tus'
                            and saved.get('video_id') == evidence.get('video_id')
                            and (saved.get('checksum'), saved.get('size'), saved.get('offset')) == (checksum, size, size))
            if (checksum and size and _done(source) and source.receipt.data.get('checksum') == checksum
                    and source.receipt.data.get('size') == size and upload_proof and evidence.get('video_id')
                    and (identity not in reusable or older.version > reusable[identity][0])):
                reusable[identity] = (older.version, evidence['video_id'], checksum, size)
        return overlapping, reusable

    def _decisions(self, snapshot, states, superseded, now, approved_at):
        key = snapshot.key
        # Hold a version fence across UNKNOWN as well as RUNNING, even after lease expiry.
        active_site_write = {pair for pair, state in states.items()
                             if state.step.kind in _SITE_WRITES and state.status in ('running', 'unknown')}
        overlapping, reusable = self._previous_media(snapshot, states)
        graph = _graph(snapshot)
        succeeded = {step for step in graph if _done(states.get((key, step)))}
        write_allowed = self._allows_writes(snapshot)
        awaiting_gateway_approval = (self.require_publication_approval and not is_album(snapshot)
                                     and approved_at is None and
                                     any(i.storage and i.storage.grant_id for i in snapshot_images(snapshot)))
        preflight = _s('site_preflight')
        conflict = (preflight in succeeded and _data(states, key, preflight)['disposition'] in ('published', 'conflict'))
        unverified = not self._originals_verified(snapshot)
        refresh_preflight = self.require_verified_site_preflight and preflight in succeeded and (
            _data(states, key, preflight).get('read_contract') != SITE_PREFLIGHT_CONTRACT)
        if refresh_preflight:
            succeeded.remove(preflight)
        for step, deps in graph.items():
            pair = (key, step)
            state = _observed(states.get(pair, StepState(step=step)), remote_write=_remote_write(snapshot, step), now=now)
            if step == preflight and refresh_preflight and not superseded:
                state = state.model_copy(update={'status': 'pending', 'receipt': None})
            if state.status == 'succeeded':
                action, reason = 'skip', None
            elif state.status == 'running' or (state.retry_at is not None and state.retry_at > now):
                action, reason = 'wait', state.reason
            elif awaiting_gateway_approval:
                action, reason = 'blocked', '代理图片需明确批准公开。仅提交站点草稿请改用站点托管图片并保存新版本。'
            elif state.status == 'unknown':
                action, reason = ('wait' if state.checkpoint.get('manual_review') is True else 'reconcile'), state.reason
            elif active_site_write - {pair} and (step.kind in _SITE_WRITES or step.kind == 'site_preflight'):
                action, reason = 'blocked', 'another site write must settle first'
            elif state.status == 'failed':
                action, reason = 'blocked', state.reason
            elif superseded:
                action, reason = 'blocked', 'superseded by a newer confirmed version'
            elif not write_allowed:
                action, reason = 'blocked', '发布配置或站点合同尚未齐备。'
            elif unverified and step.kind != 'source':
                action, reason = 'blocked', '历史版本缺少完整的原片身份。请核验每集原片后保存并确认新版本。'
            elif conflict and _remote_write(snapshot, step):
                action, reason = 'blocked', '站点已有公开作品或来源所有权冲突，外部写入已停止。'
            elif self.require_verified_site_preflight and _remote_write(snapshot, step) and preflight not in succeeded:
                action, reason = 'blocked', '远端写入前须按当前站点合同重新核验来源。'
            elif (_media_identity(snapshot, step) in overlapping or
                  ((identity := _media_identity(snapshot, step)) and identity[0]=='object'
                   and ('object', None, *identity[2:]) in overlapping)):
                action, reason = 'blocked', 'an older write for this asset must settle first'
            elif step.kind == 'download' and not self.download_registration:
                action, reason = 'blocked', 'site download registration capability not enabled'
            elif any(dep not in succeeded for dep in deps):
                action, reason = 'blocked', 'required receipts are incomplete'
            elif (step.kind == 'publish' and self.require_publication_approval and not is_album(snapshot)
                  and _data(states, key, _s('site_ready')).get('draft_version') != key.version):
                action, reason = 'blocked', '历史就绪回执缺少站点草稿版本，请保存并确认新版本。'
            elif (step.kind == 'publish' and self.require_publication_approval and not is_album(snapshot)
                  and approved_at is None):
                action, reason = 'blocked', 'operator approval is required'
            elif (problem := _frame_problem(snapshot, states, step)) is not None:
                action, reason = 'blocked', problem
            else:
                action, reason = 'execute', state.reason
                candidate = reusable.get(_media_identity(snapshot, step))
                if candidate and 'video_id' not in state.checkpoint:
                    _, video_id, checksum, size = candidate
                    state = state.model_copy(update={'checkpoint': {**state.checkpoint, 'video_id': video_id,
                                                                    'checksum': checksum, 'size': size}})
            yield Decision(state=state, action=action, reason=reason)

    def _approval(self, key):
        return self.snapshots.approval_time(key) if self.require_publication_approval else None

    def status(self, key: SnapshotKey) -> JobStatus:
        with self.snapshots.atomic(key.site, key.work_id):
            snapshot, states, superseded = self._load(key)
            approved_at = self._approval(key)
            publish_done = _done(states.get((key, _s('publish'))))
            return JobStatus(key=key, superseded=superseded, approved_at=approved_at,
                             published=publish_done and (not is_album(snapshot) or snapshot.make_public),
                             states=tuple(self._decisions(snapshot, states, superseded, self.clock(), approved_at)))

    def can_approve_publication(self, key: SnapshotKey) -> bool:
        with self.snapshots.atomic(key.site, key.work_id):
            snapshot, states, superseded = self._load(key)
            if is_album(snapshot):
                return False
            approved_at = self._approval(key)
            if superseded or approved_at is not None:
                return False
            if any(i.storage and i.storage.grant_id for i in (snapshot.cover,*snapshot.gallery)):
                return self._allows_writes(snapshot) and self._originals_verified(snapshot) and not _done(states.get((key,_s('publish'))))
            public = _s('publish')
            step = next(part for part in self._decisions(snapshot, states, False, self.clock(), None)
                        if part.state.step == public)
            if step.state.status in ('pending', 'retry'):
                return step.reason == 'operator approval is required'
            # 补批准只恢复已经有摘要、且仍可核对的本版条件重放。
            saved = step.state.checkpoint
            if (step.state.status != 'unknown' or states[(key, public)].status != 'unknown'
                    or saved.get('phase') != SITE_WRITE_PHASES['publish']
                    or not site_request_digest(saved.get('request_digest')) or saved.get('site_replayed') is True
                    or saved.get('site_fence_requested') is True
                    or not self._allows_writes(snapshot) or not self._originals_verified(snapshot)):
                return False
            ready = states.get((key, _s('site_ready')))
            draft = states.get((key, _s('site_draft')))
            if not (_done(ready) and _done(draft)):
                return False
            receipts = {step: state.receipt for (version, step), state in states.items()
                        if version == key and _done(state)}
            try:
                payload = publication_evidence(snapshot, receipts)
                _expect(ready.receipt.data, ready=True, draft_version=key.version, site_work_id=payload['siteVideoId'])
                return saved['request_digest'] == request_digest(snapshot, public, payload)
            except (KeyError, TypeError, ValueError):
                return False

    def can_fence_site_write(self, key: SnapshotKey, step: StepKey) -> bool:
        with self.snapshots.atomic(key.site, key.work_id):
            snapshot, states, _ = self._load(key)
            state = states.get((key, step))
            return bool(self.site_fence_allowed and self.site_fence_allowed(snapshot) and state
                        and state.status == 'unknown' and site_fence_identity(snapshot, state, states) is not None)

    def work_inputs(self, claim: Claim) -> tuple[FrozenSnapshot, dict[StepKey, Receipt]]:
        """读取当前领取及同版本已核验的回执，供执行和对账使用。"""
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, superseded, _, _ = self._claimed(claim)
            if superseded and claim.action == 'execute':
                raise ValueError('the claimed version was superseded')
            return snapshot, {step: state.receipt for (key, step), state in states.items()
                              if key == claim.key and _done(state)}

    def previous_site_draft(self, claim: Claim) -> dict | None:
        # 只有本工作台保存过成功回执的来源才可更新，避免覆盖站点上的其他作品。
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, states, _, _, _ = self._claimed(claim)
            versions = [(key.version, state.receipt.data) for (key, step), state in states.items()
                        if key.version < claim.key.version and step.kind == 'site_draft' and _done(state)]
            return max(versions, key=lambda row: row[0])[1] if versions else None

    def site_fence_input(self, claim: Claim) -> dict[str, JsonValue] | None:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, _, state, _ = self._claimed(claim)
            if claim.action != 'reconcile' or state.checkpoint.get('site_fence_requested') is not True:
                return None
            return site_fence_identity(snapshot, state, states)

    def claim(self, key: SnapshotKey, step: StepKey, *, lease_seconds: int = 60) -> Claim:
        if lease_seconds <= 0:
            raise ValueError('lease must be positive')
        with self.snapshots.atomic(key.site, key.work_id):
            snapshot, states, superseded = self._load(key)
            now = self.clock()
            decision = next((d for d in self._decisions(snapshot, states, superseded, now, self._approval(key))
                             if d.state.step == step), None)
            if decision is None:
                raise KeyError(step)
            if decision.action not in ('execute', 'reconcile'):
                raise ValueError(decision.reason or f'step is {decision.action}')
            token = uuid4()
            state = decision.state.model_copy(update={'status': 'running', 'token': token, 'updated_at': now,
                                                      'claim_action': decision.action,
                                                      'leased_until': now + timedelta(seconds=lease_seconds),
                                                      'retry_at': None, 'attempts': decision.state.attempts + 1})
            self.receipts.put(key, state)
            return Claim(key=key, step=step, token=token, action=decision.action, checkpoint=state.checkpoint)

    def _claimed(self, claim: Claim):
        snapshot, states, superseded = self._load(claim.key)
        state = states.get((claim.key, claim.step))
        now = self.clock()
        if (not state or state.status != 'running' or state.token != claim.token
                or state.claim_action != claim.action or state.leased_until <= now):
            raise ValueError('claim is stale or expired')
        return snapshot, states, superseded, state, now

    def checkpoint(self, claim: Claim, data: dict[str, JsonValue], *, lease_seconds: int | None = None) -> None:
        """Persist progress (e.g. parts/ETags or Bunny UUID/offset) and optionally renew the lease."""
        if lease_seconds is not None and lease_seconds <= 0:
            raise ValueError('lease must be positive')
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, superseded, state, now = self._claimed(claim)
            if superseded and claim.action == 'execute':
                raise ValueError('the claimed version was superseded')
            replay = data.get('complete_replayed') is True
            put_replay = data.get('put_replayed') is True
            site_replay = data.get('site_replayed') is True
            site_fence = data.get('site_fence_dispatched') is True
            if (claim.action == 'execute' or replay or put_replay or site_replay) and not self._allows_writes(snapshot):
                raise ValueError('发布能力已关停、过期或与冻结目标不兼容。')
            if (replay or put_replay or site_replay) and not self._originals_verified(snapshot):
                raise ValueError('历史版本缺少可写入的冻结原片身份，只能读回对账。')
            if (replay or put_replay) and self.require_verified_site_preflight:
                preflight = states.get((claim.key, _s('site_preflight')))
                dispositions = (('absent', 'managed_draft', 'managed_album') if is_album(snapshot)
                                else ('absent', 'managed_draft'))
                if (not _done(preflight) or preflight.receipt.data.get('read_contract') != SITE_PREFLIGHT_CONTRACT
                        or preflight.receipt.data.get('disposition') not in dispositions):
                    raise ValueError('条件媒体重放前须按当前站点合同重新核验来源。')
            if (claim.step.kind == 'publish' and (claim.action == 'execute' or site_replay)
                    and self.require_publication_approval and not is_album(snapshot)
                    and self._approval(claim.key) is None):
                raise ValueError('冻结版本缺少独立公开批准。')
            if replay and (
                superseded or claim.action != 'reconcile' or claim.step.kind != 'r2_original'
                or state.checkpoint.get('phase') != 'r2_complete'
                or state.checkpoint.get('completion_requested') is not True
                or state.checkpoint.get('complete_replayed') is True
            ):
                raise ValueError('R2 completion replay is not authorized for this claim')
            if put_replay and (
                superseded or claim.action != 'reconcile' or claim.step.kind not in ('r2_original', 'image')
                or not _remote_write(snapshot, claim.step) or state.checkpoint.get('phase') != 'r2_put'
                or state.checkpoint.get('put_requested') is not True or state.checkpoint.get('put_replayed') is True
            ):
                raise ValueError('R2 条件写入重放缺少可验证的原请求或操作员请求。')
            if site_replay and (
                claim.action != 'reconcile' or claim.step.kind not in _SITE_WRITES
                or superseded and claim.step.kind == 'publish'
                or state.checkpoint.get('site_fence_requested') is True
                or state.checkpoint.get('site_replay_requested') is not True
                or state.checkpoint.get('site_replayed') is True
                or any(pair != (claim.key, claim.step) and other.step.kind in _SITE_WRITES
                       and other.status in ('running', 'unknown') for pair, other in states.items())
                or state.checkpoint.get('phase') != SITE_WRITE_PHASES[claim.step.kind]
                or not site_request_digest(state.checkpoint.get('request_digest'))
                or data.get('request_digest') != state.checkpoint['request_digest']
            ):
                raise ValueError('站点条件重放缺少原请求证据或操作员请求。')
            if site_fence and (self.site_fence_allowed is None or not self.site_fence_allowed(snapshot)
                               or claim.action != 'reconcile' or claim.step.kind not in _SITE_WRITES
                               or not state.checkpoint.get('site_fence_requested')
                               or data.get('site_fence') != site_fence_identity(snapshot, state, states)):
                raise ValueError('关闭站点写入缺少与该次领取和原请求一致的证据。')
            if claim.step.kind == 'bunny_upload' and 'video_id' in data:
                _required_text(data, 'video_id')
                if 'video_id' in state.checkpoint:
                    _expect(data, video_id=state.checkpoint['video_id'])
            data = Receipt(data={**state.checkpoint, **data}).data
            until = now + timedelta(seconds=lease_seconds) if lease_seconds is not None else state.leased_until
            self.receipts.put(claim.key, state.model_copy(update={'checkpoint': data, 'leased_until': until,
                                                                'updated_at': now}))

    def request_recovery(self, key: SnapshotKey, step: StepKey, *, reconcile_only: bool = False,
                         fence_site_write: bool = False) -> None:
        """只唤醒当前失败步骤，让执行器按原状态核验或重试。"""
        with self.snapshots.atomic(key.site, key.work_id):
            snapshot, states, superseded = self._load(key)
            now = self.clock()
            current = states.get((key, step))
            if current is None:
                raise KeyError(step)
            approved_at = self._approval(key)
            decision = next(d for d in self._decisions(snapshot, states, superseded, now, approved_at) if d.state.step == step)
            status = decision.status
            if fence_site_write:
                if not self.can_fence_site_write(key, step):
                    raise ValueError('仅能关闭具有冻结身份和原派发记录的待对账站点写入。')
                self.receipts.reschedule(key, step, now, {'site_fence_requested': True,
                    'site_replay_requested': False, 'manual_review': False})
                return
            if status == 'failed' and step.kind == 'bunny_ready' and not (reconcile_only or superseded):
                if self._allows_writes(snapshot):
                    self.receipts.recheck_failed_bunny(key, step, now)
                    return
            if (status == 'failed' and current.checkpoint.get('original_unavailable') is True
                    and not (reconcile_only or superseded) and self._allows_writes(snapshot)):
                self.receipts.recheck_failed_original(key, step, now)
                return
            if (decision.action in ('blocked', 'skip') or status not in ('unknown', 'retry')
                    or status == 'retry' and (reconcile_only or superseded)):
                raise ValueError('该步骤当前无法重试或对账，请查看发布状态。')
            if current.status == 'running':
                return
            checkpoint = {}
            writes_allowed = (not reconcile_only and self._allows_writes(snapshot) and self._originals_verified(snapshot))
            if current.checkpoint.get('manual_review') is True:
                checkpoint['manual_review'] = False
            if (status == 'unknown' and step.kind == 'r2_original' and current.checkpoint.get('phase') == 'r2_complete'
                    and current.checkpoint.get('complete_replayed') is not True and writes_allowed and not superseded):
                checkpoint['completion_requested'] = True
            if (status == 'unknown' and step.kind in ('r2_original', 'image') and _remote_write(snapshot, step)
                    and current.checkpoint.get('phase') == 'r2_put' and current.checkpoint.get('put_replayed') is not True
                    and writes_allowed and not superseded):
                checkpoint['put_requested'] = True
            if (status == 'unknown' and step.kind in _SITE_WRITES
                    and current.checkpoint.get('phase') == SITE_WRITE_PHASES[step.kind]
                    and site_request_digest(current.checkpoint.get('request_digest'))
                    and current.checkpoint.get('site_fence_requested') is not True
                    and current.checkpoint.get('site_replayed') is not True and writes_allowed
                    and (step.kind != 'publish' or not superseded and (approved_at or is_album(snapshot)))):
                checkpoint['site_replay_requested'] = True
            if current.retry_at is not None or checkpoint:
                self.receipts.reschedule(key, step, now, checkpoint)

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, _, state, now = self._claimed(claim)
            _validate(snapshot, states, state, receipt.data)
            self._release(claim, state, now, 'succeeded', receipt=receipt)

    def _release(self, claim, state, now, status, **fields):
        self.receipts.put(claim.key, state.model_copy(update={'status': status, 'updated_at': now, 'token': None,
                                                            'claim_action': None, 'leased_until': None,
                                                            'reason': None, **fields}))

    def abandon(self, claim: Claim, *, reason: str = 'operation interrupted',
                retry_at: AwareDatetime | None = None) -> None:
        """Use on a lost/ambiguous result; on process death the expiry has the same effect."""
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, _, _, state, now = self._claimed(claim)
            self._release(claim, state, now, 'unknown' if _remote_write(snapshot, claim.step) else 'retry',
                          reason=reason, retry_at=retry_at)

    def unresolved(self, claim: Claim, *, reason: str = 'remote result cannot be established',
                   retry_at: AwareDatetime | None = None, manual: bool = False) -> None:
        if claim.action != 'reconcile':
            raise ValueError('a reconciliation claim is required')
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, _, _, state, now = self._claimed(claim)
            checkpoint = state.checkpoint
            if manual or any(checkpoint.get(flag) for flag in ('manual_review', 'site_replay_requested', 'put_requested')):
                checkpoint = {**checkpoint, 'manual_review': manual, 'site_replay_requested': False, 'put_requested': False}
            self._release(claim, state, now, 'unknown', reason=reason, retry_at=retry_at, checkpoint=checkpoint)

    def confirm_absent(self, claim: Claim) -> None:
        """Reconciliation proved the write did not finish AND cannot still land later.

        A resumed upload may have partial progress. Keep its checkpoint. An ambiguous
        lookup, empty search result, or expired local lease alone is not proof of absence.
        """
        if claim.action != 'reconcile':
            raise ValueError('a reconciliation claim is required')
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, _, _, state, now = self._claimed(claim)
            if claim.step.kind in _SITE_WRITES:
                if state.checkpoint.get('site_dispatch_protocol') != 1 or state.checkpoint.get('phase') is not None:
                    raise ValueError('站点历史写入缺少可验证的未派发记录。')
                cleared = {key: value for key, value in state.checkpoint.items() if key != 'site_dispatch_protocol'}
                self._release(claim, state, now, 'retry', reason='已证实站点请求尚未派发，可以继续。', checkpoint=cleared)
            else:
                self._release(claim, state, now, 'retry', reason='已证实前次写入未完成，可以继续。')

    def stop_fenced_site_write(self, claim: Claim, proof: Receipt, *, reason: str) -> None:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, _, state, now = self._claimed(claim)
            identity = site_fence_identity(snapshot, state, states)
            owner = _required_text(proof.data, 'owner_key_id')
            if (claim.action != 'reconcile' or identity is None or state.checkpoint.get('site_fence_dispatched') is not True
                    or state.checkpoint.get('site_fence') != identity
                    or identity['ownerKeyId'] is not None and identity['ownerKeyId'] != owner
                    or proof.data != {'identity': identity, 'outcome': 'fenced', 'owner_key_id': owner,
                                      'source_key': snapshot.source_key}):
                raise ValueError('站点事务屏障与原写入身份不匹配。')
            self._release(claim, state, now, 'failed', reason=reason,
                          checkpoint={**state.checkpoint, 'site_write_fenced': True, 'site_fence_verified_owner': owner})

    def stop_original_unavailable(self, claim: Claim, *, reason: str) -> None:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, _, _, state, now = self._claimed(claim)
            if claim.action != 'execute' or claim.step.kind not in _ORIGINAL_STEPS:
                raise ValueError('只能停下未派发写入的原片执行步骤。')
            self._release(claim, state, now, 'failed', reason=reason,
                          checkpoint={**state.checkpoint, 'original_unavailable': True})

    def stop_obsolete_site_write(self, claim: Claim, proof: Receipt, *, reason: str) -> None:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, states, _, state, now = self._claimed(claim)
            if claim.action != 'reconcile' or claim.step.kind not in ('download', 'publish'):
                raise ValueError('只有站点写入的对账步骤可以记录远端版本终态。')
            saved = state.checkpoint
            remote_version = _positive(proof.data, 'draft_version')
            remote_work = _required_text(proof.data, 'site_work_id')
            draft = _data(states, claim.key, _s('site_draft'))
            if (saved.get('phase') != SITE_WRITE_PHASES[claim.step.kind] or draft.get('draft_version') != claim.key.version
                    or remote_version <= claim.key.version or remote_work != draft['site_work_id']):
                raise ValueError('远端终态必须证明同一托管来源进入更高的站点版本。')
            self._release(claim, state, now, 'failed', reason=reason,
                          checkpoint={**saved, 'obsolete_site_work_id': remote_work, 'obsolete_site_version': remote_version})

    def retryable(self, claim: Claim, *, reason: str, retry_at: AwareDatetime | None = None) -> None:
        """Known retryable failure/pending read with no outstanding remote write."""
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, _, _, state, now = self._claimed(claim)
            if claim.action != 'execute':
                raise ValueError('report reconciliation as complete, unresolved, or confirmed absent')
            self._release(claim, state, now, 'retry', reason=reason, retry_at=retry_at)

    def stop_failed_bunny_processing(self, claim: Claim, *, reason: str) -> None:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            _, _, _, state, now = self._claimed(claim)
            if claim.action != 'execute' or claim.step.kind != 'bunny_ready' or state.checkpoint.get('status') not in (5, 6):
                raise ValueError('Bunny 处理失败需要已核验的远端状态。')
            self._release(claim, state, now, 'failed', reason=reason)

    def bunny_upload_input(self, claim: Claim) -> dict[str, str]:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, _, superseded, _, _ = self._claimed(claim)
            if claim.step.kind != 'bunny_upload' or claim.action != 'execute' or superseded:
                raise ValueError('a current Bunny upload execution claim is required')
            if not snapshot.bunny_collection_id:
                raise ValueError('未配置 Bunny 目录；请修正作品并重新确认。')
            episode = _lookup_episode(snapshot, claim.step)
            return {'library': snapshot.bunny_library, 'collection_id': snapshot.bunny_collection_id,
                    'episode_id': str(episode.episode_id), 'original_version': episode.original.version}

    def draft_submission(self, claim: Claim) -> DraftSubmission:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, superseded, _, _ = self._claimed(claim)
            if (claim.step.kind != 'site_draft' or (claim.action == 'execute' and superseded)
                    or (claim.action == 'reconcile' and claim.checkpoint.get('site_replay_requested') is not True)):
                raise ValueError('a current site draft execution claim is required')
            payload = _draft_payload(snapshot, states)
            files = {}
            if snapshot.cover.mode == 'site':
                files['coverFile'] = (snapshot.cover.attachment_id,)
            else:
                payload['coverUrl'] = snapshot.cover.url
            if snapshot.gallery and snapshot.gallery[0].mode == 'site':
                files['screenshotFiles'] = tuple(image.attachment_id for image in snapshot.gallery)
            elif snapshot.gallery:
                payload['screenshots'] = [image.url for image in snapshot.gallery]
            return DraftSubmission(payload=payload, files=files)

    def download_registration_input(self, claim: Claim) -> DownloadRegistration:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, superseded, _, _ = self._claimed(claim)
            if claim.step.kind != 'download' or claim.action != 'execute' or superseded or not self.download_registration:
                raise ValueError('a current download registration execution claim is required')
            return download_registration(snapshot, claim.step.subject, {
                step: states[claim.key, step].receipt for step in
                (_s('site_draft'), _s('r2_original', claim.step.subject))})

    def publish_payload(self, claim: Claim) -> dict[str, JsonValue]:
        with self.snapshots.atomic(claim.key.site, claim.key.work_id):
            snapshot, states, superseded, _, _ = self._claimed(claim)
            if claim.step.kind != 'publish' or claim.action != 'execute' or superseded:
                raise ValueError('a current publish execution claim is required')
            if is_album(snapshot):
                raise ValueError('相册发布由相册执行器构造请求。')
            if self.require_publication_approval and self._approval(claim.key) is None:
                raise ValueError('冻结版本缺少独立公开批准。')
            steps = [_s('site_draft')]
            if snapshot.download_bucket:
                steps.extend(_s('download', e.episode_id) for e in snapshot.episodes)
            return publication_evidence(snapshot, {step: states[claim.key, step].receipt for step in steps})


def _done(state: StepState | None) -> bool:
    return state is not None and state.status == 'succeeded' and state.receipt is not None


def site_request_digest(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def request_digest(snapshot, step, body):
    identity = [snapshot.key.model_dump(mode='json'), step.model_dump(mode='json'), body]
    return sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode()).hexdigest()


def site_fence_identity(snapshot, state, states) -> dict[str, JsonValue] | None:
    kind, subject = state.step.kind, state.step.subject
    saved, key = state.checkpoint, snapshot.key
    if kind not in _SITE_WRITES or saved.get('phase') != SITE_WRITE_PHASES[kind] or key.version > 2_147_483_647:
        return None
    digest = saved.get('request_digest')
    if digest is not None and not site_request_digest(digest):
        return None

    def identifier(value):
        return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) is not None

    owner = saved.get('site_owner_key_id')
    if owner is not None and not identifier(owner):
        return None
    identity = {'kind': kind, 'draftVersion': key.version, 'requestDigest': digest, 'ownerKeyId': owner}
    if kind == 'site_draft':
        # 只有记录了原始前置条件的历史请求才能认领旧草稿创建或更新。
        if not {'previous_site_work_id', 'previous_draft_version', 'previous_episode_ids'} <= saved.keys():
            return None
        work, previous, episodes = (saved[field] for field in
                                   ('previous_site_work_id', 'previous_draft_version', 'previous_episode_ids'))
        preflight = states.get((key, _s('site_preflight')))
        if not (_done(preflight) and isinstance(episodes, dict) and all(identifier(value) for value in episodes.values())):
            return None
        if previous is None:
            if work is not None or episodes or preflight.receipt.data.get('disposition') != 'absent' or owner is None:
                return None
        elif (type(previous) is not int or not 0 < previous < key.version or not identifier(work)
              or (preflight.receipt.data.get('site_work_id') != work and preflight.receipt.data.get('disposition') != 'absent')):
            return None
        return {**identity, 'siteVideoId': work, 'expectedDraftVersion': previous, 'previousEpisodes': episodes}

    draft = states.get((key, _s('site_draft')))
    if not _done(draft) or not identifier(draft.receipt.data.get('site_work_id')):
        return None
    proof = draft.receipt.data
    if type(proof.get('draft_version')) is not int or proof['draft_version'] != key.version:
        return None
    identity['siteVideoId'] = proof['site_work_id']
    if kind == 'download':
        episodes = proof.get('episode_ids')
        if (not isinstance(episodes, dict) or not identifier(episodes.get(subject))
                or all(str(episode.episode_id) != subject for episode in snapshot.episodes)):
            return None
        return {**identity, 'siteEpisodeId': episodes[subject], 'sourceEpisodeKey': subject}
    return identity


def _data(states, key, step):
    return states[key, step].receipt.data


def _frame_problem(snapshot, states, step) -> str | None:
    if step.kind == 'image':
        image = _lookup_image(snapshot, step)
        if image.ms is not None and image.ms >= _data(states, snapshot.key, _s('source', image.episode_id))['duration_ms']:
            return f'image time exceeds source duration: episode {image.episode_id} at {image.ms}ms'
    return None


def _draft_payload(snapshot, states):
    episode_covers = (
        episode_cover_urls(snapshot, snapshot.cover.url, [image.url for image in snapshot.gallery])
        if snapshot.cover.mode == 'r2' and snapshot.cover.url
        and all(image.mode == 'r2' and image.url for image in snapshot.gallery)
        else {}
    )
    payload = {
        'sourceKey': snapshot.source_key, 'sourceName': 'telegram-video-workbench',
        'draftVersion': snapshot.key.version, 'isDraft': True, 'episodesMode': 'merge',
        'title': snapshot.title, 'description': snapshot.note, 'permission': snapshot.permission,
        'sourceUpdatedOn': snapshot.source_updated_on.isoformat() if snapshot.source_updated_on else None,
        'episodes': [{
            'sourceEpisodeKey': str(e.episode_id), 'episodeNumber': e.number, 'title': e.title,
            'status': 'draft', 'bunnyVideoId': _data(states, snapshot.key, _s('bunny_ready', e.episode_id))['video_id'],
            **({'coverUrl': episode_covers[str(e.episode_id)]} if str(e.episode_id) in episode_covers else {}),
        } for e in snapshot.episodes],
        **snapshot.site_metadata,
    }
    if snapshot.cover.mode == 'site' and snapshot.cover.upload_directory:
        payload.update({'mediaStorage': 'AUTO', 'coverDirectory': snapshot.cover.upload_directory})
    if snapshot.gallery and snapshot.gallery[0].mode == 'site' and snapshot.gallery[0].upload_directory:
        payload.update({'mediaStorage': 'AUTO', 'screenshotsDirectory': snapshot.gallery[0].upload_directory})
    return payload


def download_registration(snapshot: FrozenSnapshot, subject: str, receipts: dict[StepKey, Receipt]) -> DownloadRegistration:
    binding = receipts[_s('site_draft')].data
    original = receipts[_s('r2_original', subject)].data
    return DownloadRegistration(site_work_id=binding['site_work_id'], site_episode_id=binding['episode_ids'][subject],
                                episode_id=UUID(subject), bucket=snapshot.download_bucket,
                                object_key=original['object_key'], file_size_bytes=original['size'],
                                checksum=original['checksum'])


def publication_evidence(snapshot: FrozenSnapshot, receipts: dict[StepKey, Receipt]) -> dict[str, JsonValue]:
    draft = receipts[_s('site_draft')].data
    _expect(draft, draft_version=snapshot.key.version)
    proof = draft['image_proof']
    if len(proof) != 1 + len(snapshot.gallery):
        raise ValueError('站点草稿回执缺少完整图片证据。')
    if not snapshot.download_bucket:
        return {'siteVideoId': draft['site_work_id'], 'draftVersion': snapshot.key.version, 'images': proof}
    downloads = []
    for episode in snapshot.episodes:
        subject = str(episode.episode_id)
        receipt = receipts[_s('download', subject)].data
        _expect(receipt, draft_version=snapshot.key.version)
        downloads.append({'sourceEpisodeKey': subject, 'resourceId': receipt['resource_id'],
                          'revision': receipt['revision']})
    return {'siteVideoId': draft['site_work_id'], 'draftVersion': snapshot.key.version,
            'images': [{key: row[key] for key in ('kind', 'value')} for row in proof], 'downloads': downloads}


def _expect(data, **expected):
    for field, value in expected.items():
        if type(data.get(field)) is not type(value) or data.get(field) != value:
            raise ValueError(f'receipt does not match required {field}')


def _required_text(data, field):
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'receipt requires {field}')
    return value


def _positive(data, field):
    value = data.get(field)
    if type(value) is not int or value <= 0:
        raise ValueError(f'receipt requires a positive integer {field}')
    return value


def _checksum(data):
    if not re.fullmatch('[0-9a-f]{64}', _required_text(data, 'checksum')):
        raise ValueError('receipt checksum must be SHA-256')


def _validate(snapshot, states, state, data):
    key = snapshot.key
    step = state.step
    kind = step.kind
    if kind == 'site_preflight':
        if data.get('disposition') not in ('absent', 'managed_draft', 'managed_album', 'published', 'conflict'):
            raise ValueError('site ownership and draft status must be established')
        if data['disposition'] in ('managed_draft', 'managed_album'):
            _required_text(data, 'site_work_id')
        return
    if kind == 'site_draft':
        site_id = _required_text(data, 'site_work_id')
        preflight_state = states.get((key, _s('site_preflight')))
        preflight = preflight_state.receipt.data if _done(preflight_state) else {}
        if preflight.get('disposition') == 'managed_draft' and preflight['site_work_id'] != site_id:
            raise ValueError('site draft ID changed after preflight')
        ids = data.get('episode_ids')
        if (not isinstance(ids, dict) or set(ids) != {str(e.episode_id) for e in snapshot.episodes}
                or any(not isinstance(i, str) or not i.strip() for i in ids.values())
                or len(set(ids.values())) != len(ids)):
            raise ValueError('site draft must return a distinct ID for every stable episode key')
        _expect(data, is_draft=True, images=[i.step_subject for i in (snapshot.cover, *snapshot.gallery)])
        if 'draft_version' in data:
            _expect(data, draft_version=key.version)
            if snapshot.download_bucket:
                _expect(data, source_updated_on_synced=True)
            proof = data.get('image_proof')
            if not isinstance(proof, list) or len(proof) != len(data['images']):
                raise ValueError('site draft needs an ordered image proof')
            for row, image in zip(proof, (snapshot.cover, *snapshot.gallery), strict=True):
                if not isinstance(row, dict):
                    raise ValueError('site draft image proof is invalid')
                _required_text(row, 'url')
                if snapshot.compose_cover and image.role == 'cover':
                    _expect(row, kind='composed')
                    _required_text(row, 'value')
                    _expect(state.checkpoint, composed_cover=row)
                elif image.mode == 'r2':
                    _expect(row, kind='url', value=image.url, url=image.url)
                else:
                    local = _data(states, key, _s('image', image.step_subject))
                    _expect(row, kind='sha256', value=local['checksum'])
        return
    if kind in ('site_ready', 'publish', 'download'):
        if is_album(snapshot):
            if kind == 'site_ready':
                _expect(data, ready=True, draft_version=key.version)
                return
            if kind == 'download':
                raise ValueError('相册没有逐集下载登记步骤。')
            _expect(data, published=snapshot.make_public, draft_version=key.version)
            if snapshot.make_public:
                url = urlsplit(_required_text(data, 'url'))
                if url.scheme != 'https' or not url.hostname or url.username is not None:
                    raise ValueError('publish receipt needs an HTTPS album URL')
            return
        site = _data(states, key, _s('site_draft'))
        _expect(data, site_work_id=site['site_work_id'])
        if kind == 'site_ready':
            _expect(data, ready=True)
            if 'draft_version' in site:
                _expect(data, draft_version=key.version)
            return
        if kind == 'publish':
            _expect(data, published=True)
            if 'draft_version' in site:
                _expect(data, draft_version=key.version)
            url = urlsplit(_required_text(data, 'url'))
            if url.scheme != 'https' or not url.hostname or url.username is not None:
                raise ValueError('publish receipt needs an HTTPS work URL')
            return
    if kind == 'image':
        image = _lookup_image(snapshot, step)
        _expect(data, attachment_id=str(image.attachment_id))
        _checksum(data)
        if image.origin is not None and (not image.webp_quality or image.mode == 'site'):
            _expect(data, checksum=image.origin.image_sha256)
        if (problem := _frame_problem(snapshot, states, step)) is not None:
            raise ValueError(problem)
        if image.mode == 'r2':
            _expect(data, bucket=image.bucket, object_key=image.object_key, url=image.url)
            if image.storage:
                _expect(data, storage_identity=sha256(f'{image.storage.account}/{image.bucket}/{image.object_key}'.encode()).hexdigest())
        return

    episode = _lookup_episode(snapshot, step)
    original = episode.original
    if kind == 'source':
        _expect(data, source_version=original.version)
        _positive(data, 'duration_ms')
        _positive(data, 'size')
        if original.size is not None:
            _expect(data, size=original.size)
        if original.checksum:
            _expect(data, checksum=original.checksum)
    elif kind == 'r2_original':
        source = _data(states, key, _s('source', step.subject))
        _expect(data, bucket=snapshot.download_bucket, object_key=episode.object_key, size=source['size'])
        if snapshot.storage:
            _expect(data, storage_identity=sha256(f'{snapshot.storage.account}/{snapshot.download_bucket}/{episode.object_key}'.encode()).hexdigest())
        if source.get('checksum'):
            _expect(data, checksum=source['checksum'])
    elif kind == 'bunny_upload':
        _expect(data, library=snapshot.bunny_library)
        if snapshot.bunny_collection_id is not None:
            _expect(data, collection_id=snapshot.bunny_collection_id)
        _required_text(data, 'video_id')
        if episode.media_revision is not None:
            _expect(data, checksum=episode.media_revision, size=original.size)
        if state.checkpoint.get('video_id'):
            _expect(data, video_id=state.checkpoint['video_id'])
    elif kind == 'bunny_ready':
        upload = _data(states, key, _s('bunny_upload', step.subject))
        _expect(data, library=snapshot.bunny_library, video_id=upload['video_id'], status=4)
        if snapshot.compose_cover and step.subject == str(snapshot.gallery[0].episode_id):
            _positive(data, 'width')
            _positive(data, 'height')
    elif kind == 'download':
        r2 = _data(states, key, _s('r2_original', step.subject))
        _expect(data, site_episode_id=site['episode_ids'][step.subject], object_key=episode.object_key, size=r2['size'])
        if 'draft_version' in site or 'draft_version' in data:
            _expect(data, draft_version=key.version, bucket=snapshot.download_bucket, checksum=r2['checksum'],
                    permission=snapshot.permission, resource_key='original', source_episode_key=step.subject)
            _positive(data, 'revision')
        resource = _required_text(data, 'resource_id')
        for e in snapshot.episodes:
            other = states.get((key, _s('download', e.episode_id)))
            if _done(other) and other.receipt.data['resource_id'] == resource:
                raise ValueError('original download resource is already bound to another episode')
