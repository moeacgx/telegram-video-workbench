"""从既有队列领取一步，调用适配器，再按证据回写状态。"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from hashlib import sha256
from typing import BinaryIO, Callable, Protocol
from uuid import UUID

from .publish_jobs import Claim, DownloadRegistration, FrozenEpisode, FrozenSnapshot, Receipt, StepKey
from .publish_jobs.service import SITE_WRITE_PHASES, request_digest
from .publish_jobs.snapshot import is_album
from .publish_media import MediaResult, PublishMedia
from .publish_runtime import OriginalUnavailable, source_receipt_identity
from .site_publish.draft import (
    DraftImageProof, DraftOutcomeUnknown, DraftWriteResult, SiteDraftAdapter, SitePublishInputError, SiteWriteRejected,
)
from .site_publish.script import expected_images, original_body, replay_authorized

LEASE_SECONDS = 90


class LeaseLost(RuntimeError):
    pass


class Files(Protocol):
    def source(self, episode: FrozenEpisode) -> Receipt: ...
    def original(self, episode: FrozenEpisode, *, source_receipt: Receipt | None) -> BinaryIO: ...
    def attachment(self, attachment_id: UUID) -> BinaryIO: ...


class SiteActions(Protocol):
    """由目标部署验证的合同。缺少证据时返回等待或待对账。"""

    draft_enabled: bool
    download_enabled: bool
    publication_enabled: bool

    def preflight(self, snapshot: FrozenSnapshot) -> MediaResult: ...

    def draft_readback(self, snapshot: FrozenSnapshot,
                       receipts: dict[StepKey, Receipt]) -> tuple[dict[str, str], DraftImageProof] | None:
        """仅返回已核对所有权、本版内容及同组分集的真实读回。"""
        ...

    def download(self, snapshot: FrozenSnapshot, registration: DownloadRegistration,
                 receipts: dict[StepKey, Receipt], *, before_write: Callable[[], None]) -> MediaResult:
        """按稳定资源键对账再登记，核验实际分集、原片对象及大小。"""
        ...

    def readiness(self, snapshot: FrozenSnapshot, receipts: dict[StepKey, Receipt], *,
                  before_write: Callable[[], None]) -> MediaResult:
        """读回草稿状态、稳定分集绑定、图片图序及每集下载登记。"""
        ...

    def publish(self, snapshot: FrozenSnapshot, payload: dict, receipts: dict[StepKey, Receipt],
                *, before_write: Callable[[], None]) -> MediaResult: ...

    def reconcile(self, snapshot: FrozenSnapshot, claim: Claim, receipts: dict[StepKey, Receipt], *,
                  before_replay: Callable[[str], None]) -> MediaResult:
        """先核对远端状态，原请求满足重放条件时通过回调检查租约和权限。"""
        ...

    def fence_write(self, snapshot: FrozenSnapshot, identity: dict, *, before_write: Callable[[], None]) -> MediaResult | None: ...


class PublishExecutor:
    def __init__(self, jobs, files: Files, media: PublishMedia, drafts: SiteDraftAdapter,
                 site: SiteActions | None = None, *, lease=lambda _: nullcontext()):
        self.jobs = jobs
        self.files = files
        self.media = media
        self.drafts = drafts
        self.site = site
        self.lease = lease

    def run_one(self, key) -> bool:
        status = self.jobs.status(key)
        for decision in status.states:
            if decision.action not in ('execute', 'reconcile'):
                continue
            try:
                claim = self.jobs.claim(key, decision.state.step, lease_seconds=LEASE_SECONDS)
            except ValueError:
                continue  # 另一个进程先领取，或版本已替换。
            with self.lease(claim) as lost:
                self._execute(claim, lost)
            return True
        return False

    def _execute(self, claim: Claim, lost=None) -> None:
        def save(data):
            if lost is not None and lost.is_set():
                raise LeaseLost
            try:
                self.jobs.checkpoint(claim, data, lease_seconds=LEASE_SECONDS)
            except ValueError:
                raise LeaseLost from None

        try:
            snapshot, receipts = self.jobs.work_inputs(claim)
            outcome = self._run(snapshot, claim, receipts, save)
            if lost is not None and lost.is_set():
                return
            if outcome.status == 'succeeded' and outcome.receipt is not None:
                self.jobs.complete(claim, outcome.receipt)
                return
        except LeaseLost:
            return  # 过期领取由队列接管，当前进程停止其余写入。
        except SiteWriteRejected as exc:
            outcome = MediaResult('retry' if exc.confirmed else 'unknown', reason=str(exc))
        except SitePublishInputError as exc:
            outcome = MediaResult('retry', reason=str(exc))
        except DraftOutcomeUnknown as exc:
            outcome = MediaResult('unknown', reason=str(exc))
        except OriginalUnavailable as exc:
            outcome = MediaResult('manual' if claim.action == 'reconcile' else 'failed', reason=str(exc))
        except FileNotFoundError:
            outcome = (MediaResult('failed', reason='冻结原片缓存已失效，请恢复原片后重试发布步骤。')
                       if claim.step.kind in ('source', 'r2_original', 'bunny_upload') else
                       MediaResult('retry', reason='等待冻结图片附件可读。'))
        except (KeyError, TypeError, ValueError, OSError):
            outcome = MediaResult('unknown', reason='步骤完整性或回执核验未通过。')

        reason = outcome.reason or '等待可核验结果。'
        retry_at = self.jobs.clock() + timedelta(seconds=30)
        try:
            if claim.action == 'reconcile':
                if outcome.status == 'absent':
                    self.jobs.confirm_absent(claim)
                elif outcome.status == 'fenced' and outcome.receipt is not None:
                    self.jobs.stop_fenced_site_write(claim, outcome.receipt, reason=reason)
                elif outcome.status == 'obsolete' and outcome.receipt is not None:
                    self.jobs.stop_obsolete_site_write(claim, outcome.receipt, reason=reason)
                else:
                    manual = outcome.status == 'manual'
                    self.jobs.unresolved(claim, reason=reason, retry_at=None if manual else retry_at, manual=manual)
            elif outcome.status == 'retry':
                self.jobs.retryable(claim, reason=reason, retry_at=retry_at)
            elif outcome.status == 'failed':
                if claim.step.kind == 'bunny_ready':
                    self.jobs.stop_failed_bunny_processing(claim, reason=reason)
                else:
                    self.jobs.stop_original_unavailable(claim, reason=reason)
            else:
                self.jobs.abandon(claim, reason=reason, retry_at=retry_at)
        except ValueError:
            # 失去租约后保留当前领取者的写入。
            return

    def _run(self, snapshot, claim, receipts, save) -> MediaResult:
        kind, subject = claim.step.kind, claim.step.subject
        if kind in ('source', 'r2_original', 'bunny_upload', 'bunny_ready'):
            episode = next(ep for ep in snapshot.episodes if str(ep.episode_id) == subject)
            if kind == 'source':
                return MediaResult('succeeded', self.files.source(episode))
            if kind == 'bunny_ready':
                upload = receipts[StepKey(kind='bunny_upload', subject=subject)]
                return self.media.run(snapshot, claim, save, upload_receipt=upload)
            source = receipts.get(StepKey(kind='source', subject=subject))
            if claim.action == 'reconcile':
                source_receipt_identity(episode, source)
            with self._media_file(claim, lambda: self.files.original(episode, source_receipt=source)) as file:
                return self.media.run(snapshot, claim, save, source_receipt=source, file=file)
        if kind == 'image':
            image = next(img for img in (snapshot.cover, *snapshot.gallery) if img.step_subject == subject)
            with self._media_file(claim, lambda: self.files.attachment(image.attachment_id)) as file:
                stamp_bytes = None
                if file is not None and image.watermark is not None:
                    with self.files.attachment(image.watermark.stamp_attachment_id) as stamp_file:
                        stamp_bytes = stamp_file.read()
                return self.media.run(snapshot, claim, save, file=file, stamp_bytes=stamp_bytes)
        if self.site is None:
            return MediaResult('retry', reason='待确认站点的草稿读回、图片图序、分集下载登记和最终公开合同。')
        if kind in SITE_WRITE_PHASES:
            if claim.action == 'execute':
                save({'site_dispatch_protocol': 1, 'site_owner_key_id': getattr(self.site, 'owner_key_id', None),
                      **({'phase': None, 'request_digest': None} if claim.checkpoint.get('phase') is not None else {})})
            elif claim.checkpoint.get('site_dispatch_protocol') == 1 and claim.checkpoint.get('phase') is None:
                return MediaResult('absent', reason='本站点请求已核对为尚未派发。')
            elif claim.checkpoint.get('site_fence_requested') is True:
                identity = self.jobs.site_fence_input(claim)
                if identity is None:
                    return MediaResult('manual', reason='历史站点写入缺少可核验的派发范围，须继续查回原始记录。')
                result = self.site.fence_write(snapshot, identity, before_write=lambda: save({
                    'site_fence_dispatched': True, 'site_fence': identity,
                }))
                if result is not None:
                    return result
        if is_album(snapshot):
            from .site_publish.album import AlbumPublication
            return AlbumPublication(self.site, self.jobs, self.files).run(snapshot, claim, receipts, save)
        if not snapshot.download_bucket:
            from .site_publish.video import VideoPublication
            publisher = VideoPublication(self.site, self.jobs, self.files)
            return publisher.run(snapshot, claim, receipts, save)
        if kind == 'site_draft':
            return self._draft(snapshot, claim, receipts, save)
        if claim.action == 'reconcile':
            return self.site.reconcile(snapshot, claim, receipts, before_replay=lambda digest: save({
                'site_replayed': True, 'request_digest': digest}))
        if kind == 'site_preflight':
            return self.site.preflight(snapshot)
        if kind == 'download':
            registration = self.jobs.download_registration_input(claim)
            digest = request_digest(snapshot, claim.step, original_body(snapshot, registration))
            return self.site.download(snapshot, registration, receipts,
                                      before_write=lambda: save({'phase': SITE_WRITE_PHASES[kind], 'request_digest': digest}))
        if kind == 'site_ready':
            return self.site.readiness(snapshot, receipts, before_write=lambda: save({}))
        ready = self.site.readiness(snapshot, receipts, before_write=lambda: save({}))
        known_id = receipts[StepKey(kind='site_draft')].data['site_work_id']
        if (ready.status != 'succeeded' or ready.receipt is None or ready.receipt.data.get('ready') is not True
                or ready.receipt.data.get('site_work_id') != known_id):
            return MediaResult('retry', reason='公开前的站点复核未通过，请核对图片、分集和下载登记。')
        if not self.site.publication_enabled:
            return MediaResult('retry', reason='待确认站点最终公开合同。')
        payload = self.jobs.publish_payload(claim)
        digest = request_digest(snapshot, claim.step, payload)
        return self.site.publish(snapshot, payload, receipts, before_write=lambda: save({
            'phase': SITE_WRITE_PHASES[kind], 'request_digest': digest}))

    @staticmethod
    def _media_file(claim, open_file):
        if claim.action == 'execute':
            return open_file()
        if claim.checkpoint.get('put_requested') is True:
            try:
                return open_file()
            except FileNotFoundError:
                pass  # 缓存缺失时仍然可以进行只读对账。
        return nullcontext()

    def _draft(self, snapshot, claim, receipts, save) -> MediaResult:
        preflight_receipt = receipts.get(StepKey(kind='site_preflight'))
        preflight = preflight_receipt.data if preflight_receipt else {}
        expected_id = claim.checkpoint.get('site_work_id') or claim.checkpoint.get('previous_site_work_id') or preflight.get('site_work_id')
        images = expected_images(snapshot, receipts)
        previous_bindings = claim.checkpoint.get('previous_episode_ids', preflight.get('episode_ids', {}))
        proposed = None
        observed = None
        if claim.action == 'execute':
            latest = self.site.preflight(snapshot)
            if latest.status != 'succeeded' or latest.receipt is None:
                return MediaResult('retry', reason=latest.reason or '站点草稿写入前尚未核对来源键。')
            latest_data = latest.receipt.data
            disposition = latest_data.get('disposition')
            expected_version = latest_data.get('draft_version')
            if disposition == 'managed_draft':
                if ((expected_id and latest_data.get('site_work_id') != expected_id)
                        or type(expected_version) is not int or expected_version > snapshot.key.version
                        or (preflight.get('draft_version') or 0) > expected_version):
                    return MediaResult('retry', reason='站点草稿作品 ID 或版本与先前查回不符。')
                expected_id = latest_data['site_work_id']
                latest_bindings = latest_data['episode_ids']
                if any(latest_bindings[key] != previous_bindings[key] for key in latest_bindings.keys() & previous_bindings.keys()):
                    return MediaResult('retry', reason='站点草稿分集 ID 与先前查回不符。')
                previous_bindings = latest_bindings
            elif disposition != 'absent' or expected_id:
                return MediaResult('retry', reason='站点已有公开作品或来源所有权冲突。')

            if expected_version != snapshot.key.version:
                proposed = self._write_draft(snapshot, claim, images, expected_id, expected_version, previous_bindings, save)
        else:
            try:
                observed = self.site.draft_readback(snapshot, receipts)
            except DraftOutcomeUnknown:
                pass
            if observed is None:
                latest = self.site.preflight(snapshot)
                if latest.status != 'succeeded' or latest.receipt is None:
                    return MediaResult('unknown', reason=latest.reason or '站点草稿暂不可读。')
                current = latest.receipt.data
                version = current.get('draft_version')
                if type(version) is int and version > snapshot.key.version:
                    return MediaResult('manual', reason='站点已有更高版本。请核对原托管来源并关闭旧草稿写入，以防来源重建后迟到的请求提交。')
                if claim.checkpoint.get('site_work_id') or version == snapshot.key.version:
                    return MediaResult('unknown', reason='站点草稿已有同版记录或提交回执，等待完整内容读回。')
                old_id = claim.checkpoint.get('previous_site_work_id')
                old_version = claim.checkpoint.get('previous_draft_version')
                condition = (claim.checkpoint.get('phase') == SITE_WRITE_PHASES['site_draft'] and
                             'previous_site_work_id' in claim.checkpoint and 'previous_draft_version' in claim.checkpoint and
                             (current['disposition'] == 'absent' if old_id is None and old_version is None else
                             current['disposition'] == 'managed_draft' and current.get('site_work_id') == old_id
                             and version == old_version and current.get('episode_ids') == previous_bindings))
                if condition and replay_authorized(claim):
                    proposed = self._write_draft(snapshot, claim, images, old_id, old_version, previous_bindings, save)
                else:
                    return MediaResult('manual', reason='草稿写入仍待对账。已记录完整原请求时可条件重放一次，或明确请求站端关闭本版草稿写入。')

        if proposed is not None:
            expected_id = proposed.site_work_id
            save({'site_work_id': expected_id, 'episode_ids': proposed.episode_ids})
        if observed is None:
            observed = self.site.draft_readback(snapshot, receipts)
        if observed is None:
            raise DraftOutcomeUnknown('尚无法读回站点草稿')
        bindings, proof = observed
        keys = tuple(str(episode.episode_id) for episode in snapshot.episodes)
        expected_bindings = proposed.episode_ids if proposed else claim.checkpoint.get('episode_ids')
        if (set(bindings) != set(keys) or (expected_id and proof.site_work_id != expected_id)
                or any(bindings[key] != previous_bindings[key] for key in bindings.keys() & previous_bindings.keys())
                or (expected_bindings is not None and bindings != expected_bindings)):
            raise DraftOutcomeUnknown('站点草稿或分集绑定读回不符')
        verified = DraftWriteResult(key=snapshot.key, source_key=snapshot.source_key, site_work_id=proof.site_work_id,
                                    episode_bindings=tuple((key, bindings[key]) for key in keys), expected_images=images)
        return MediaResult('succeeded', verified.verified_receipt(proof))

    def _write_draft(self, snapshot, claim, images, expected_id, expected_version, previous_bindings, save):
        submission = self.jobs.draft_submission(claim)
        evidence = {'previous_site_work_id': expected_id, 'previous_draft_version': expected_version,
                    'previous_episode_ids': previous_bindings}
        digest = request_digest(snapshot, claim.step, {**evidence, 'payload': submission.payload, 'images': images})
        if claim.action == 'reconcile':
            if digest != claim.checkpoint.get('request_digest'):
                raise DraftOutcomeUnknown('冻结草稿的内容或上一版条件与原始请求不一致。')
            before_write = lambda: save({'site_replayed': True, 'request_digest': digest})
        else:
            before_write = lambda: save({'phase': SITE_WRITE_PHASES['site_draft'], 'request_digest': digest, **evidence})
        by_id = {image.attachment_id: value for image, (_, _, value)
                 in zip((snapshot.cover, *snapshot.gallery), images, strict=True) if image.mode == 'site'}

        def read_attachment(attachment_id):
            with self.files.attachment(attachment_id) as file:
                data = file.read()
            if sha256(data).hexdigest() != by_id[attachment_id]:
                raise SitePublishInputError('附件内容与冻结版本的图片回执不符。')
            return data

        return self.drafts.write_draft(snapshot, submission, read_attachment, expected_site_work_id=expected_id,
                                       expected_draft_version=expected_version, before_write=before_write)
