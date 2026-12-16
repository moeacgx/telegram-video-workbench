import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from app.drafts import Draft, DraftSiteMetadata, from_rows, to_rows
from app.publish_capability import PublishTarget, SiteDeploymentEvidence, original_endpoint, read_deployment_capabilities
from app.publish_executor import PublishExecutor
from app.publish_jobs import FrozenSnapshot, StepKey
from app.publish_media import PublishMedia
from app.publish_runtime import site_adapters
from app.site_publish import HttpResponse, SiteCapabilities
from app.site_publish.draft import DraftOutcomeUnknown
from tests.test_publish_jobs_flow import sample
from tests.test_publish_media import digest
from tests.test_publish_runtime import AUTH, Bunny, Files, R2, Repository, api_settings, drain, offline_api, save_defaults
from tests.test_site_publish_draft import multipart


class ContractTransport:
    """从工作台实际 HTTP 请求构造站点测试状态，响应按站点投影。"""

    def __init__(self):
        self.work = None
        self.downloads = {}
        self.requests = []
        self.schema_inputs = []
        self.lose_draft = False
        self.lose_original = False
        self.lose_publish = False
        self.block_last_original = True
        self.catalog_enabled = True
        self.bunny_ready = True
        self.drop_before_commit = set()
        self.write_count = dict(draft=0, original=0, publish=0)
        self.fences = {}
        self.owner = 'managed-owner'
        self.fence_proof_patch = {}
        self.lose_fence = False

    def maybe_drop(self, operation):
        if operation in self.drop_before_commit:
            self.drop_before_commit.remove(operation)
            raise TimeoutError('模拟请求派发后服务端未提交')

    def __call__(self, request):
        path = unquote(urlsplit(request.full_url).path)
        method = request.get_method()
        self.requests.append((method, path))
        if path == '/api/video/site-work':
            assert request.get_header('X-script-token') is None
            return self.response(self.work if self.work and self.work['status'] == 'published' else None)
        assert request.get_header('X-script-token') == api_settings().site_script_token
        if path == '/api/script/videos/draft':
            assert method == 'POST'
            if request.get_header('Content-type') == 'application/json':
                draft, files = json.loads(request.data), []
            else:
                assert request.get_header('Content-length') == str(len(request.data))
                assert 0 < len(request.data) <= 16 * 1024 * 1024
                payload_part, *files = multipart(request)
                assert payload_part[:2] == ('payload', None)
                draft = json.loads(payload_part[2])
            self.schema_inputs.append(('draft', draft))
            assert request.get_header('X-workbench-expected-site-video-id') == (self.work['id'] if self.work else None)
            return self.save_draft(draft, files)
        source, *rest = path.removeprefix('/api/script/videos/').split('/')
        if rest == ['write-fence']:
            assert method == 'POST'
            return self.fence(source, json.loads(request.data))
        if not self.work:
            return self.missing('video not found' if not rest else 'workbench video not found')
        assert source == self.work['sourceKey']
        if not rest:
            assert method == 'GET' and request.data is None
            return self.response(self.work)
        if rest[0] == 'episodes':
            _, episode_key, collection, resource = rest
            assert (collection, resource) == ('download-resources', 'original')
            if method == 'GET':
                assert request.data is None
                row = self.downloads.get(episode_key)
                if row is None:
                    return self.missing('workbench original is not registered')
                if row['draftVersion'] < self.work['draftVersion']:
                    return HttpResponse(409, b'{"code":-1002,"data":null,"message":"workbench original belongs to an earlier draft version"}')
                return self.response(row)
            assert method == 'PUT'
            original = json.loads(request.data)
            self.schema_inputs.append(('original', original))
            return self.save_original(episode_key, original)
        assert method == 'POST' and rest in (['readiness'], ['publish'])
        proof = json.loads(request.data)
        self.schema_inputs.append(('publish', proof))
        return self.check_and_publish(proof, publish=rest == ['publish'])

    @staticmethod
    def response(data, status=200):
        return HttpResponse(status if data is not None else 404,
                            json.dumps({'code': 0 if data is not None and status == 200 else -1002,
                                        'data': data, 'message': 'ok'}).encode())

    @staticmethod
    def missing(message):
        return HttpResponse(404, json.dumps({'code': -1003, 'data': None, 'message': message}).encode())

    def fence(self, source, identity):
        key = (identity['kind'], identity['draftVersion'], identity.get('sourceEpisodeKey', ''))
        if (identity['ownerKeyId'] not in (None, self.owner) or self.work and not self.work['ownedByCaller']):
            return self.response({}, 403)
        outcome = 'fenced'
        previous = self.fences.get(key)
        if previous is not None and previous != identity:
            return self.response({}, 409)
        if previous is None:
            applied = (self.work and self.work['draftVersion'] == identity['draftVersion'] and (
                key[0] == 'site_draft' or (key[0] == 'publish' and self.work['status'] == 'published')
                or (self.downloads.get(key[2], {}).get('draftVersion') == key[1])))
            if applied:
                outcome = 'readback_required'
            else:
                self.fences[key] = identity
        if self.lose_fence:
            self.lose_fence = False
            raise TimeoutError('模拟屏障提交后响应丢失')
        return self.response({'sourceKey': source, 'ownedByCaller': True, 'ownerKeyId': self.owner,
                              'identity': identity, 'outcome': outcome, **self.fence_proof_patch})

    def save_draft(self, draft, files):
        self.maybe_drop('draft')
        expected = self.work['draftVersion'] if self.work is not None else None
        assert draft['expectedDraftVersion'] == expected
        assert expected is None or expected < draft['draftVersion']
        covers = [body for field, _, body in files if field == 'coverFile']
        shots = [body for field, _, body in files if field == 'screenshotFiles']
        assert len(files) == len(covers) + len(shots) and len(covers) <= 1
        assert bool(covers) != bool(draft.get('coverUrl')) and (not shots or 'screenshots' not in draft)

        def file_proof(raw):
            checksum = digest(raw)
            return {'kind': 'sha256', 'url': f'/media/{checksum}', 'value': checksum}

        def url_proof(url):
            return {'kind': 'url', 'url': url, 'value': url}

        images = [file_proof(covers[0]) if covers else url_proof(draft['coverUrl'])]
        images.extend([file_proof(raw) for raw in shots] if shots else [url_proof(url) for url in draft.get('screenshots', [])])
        episodes = [{**episode, 'id': f'site-{episode["sourceEpisodeKey"]}', 'scriptManaged': True,
                     'autoGeneratedRoot': False} for episode in draft['episodes']]
        data = {key: draft[key] for key in ('sourceKey', 'sourceName', 'title', 'description', 'permission', 'sourceUpdatedOn')}
        data.update(id='site-work', status='draft', price=draft.get('price'), coverUrl=images[0]['url'],
                    screenshots=[image['url'] for image in images[1:]])
        self.work = {**data, 'data': data, 'ownedByCaller': True, 'draftVersion': draft['draftVersion'],
                     'images': images, 'episodes': episodes}
        self.write_count['draft'] += 1
        if self.lose_draft:
            self.lose_draft = False
            raise TimeoutError('模拟草稿响应丢失')
        return self.response(self.work)

    def save_original(self, episode_key, original):
        self.maybe_drop('original')
        episode = next(row for row in self.work['episodes'] if row['sourceEpisodeKey'] == episode_key)
        assert original['siteVideoId'] == self.work['id'] and original['siteEpisodeId'] == episode['id']
        assert original['draftVersion'] == self.work['draftVersion']
        assert original['bucket'] == 'originals'
        work_id = self.work['sourceKey'].removeprefix('workbench:')
        assert original['objectKey'].startswith(f'works/{work_id}/episodes/{episode_key}/original-')
        assert original['fileSizeBytes'].isdigit() and int(original['fileSizeBytes']) > 0
        assert len(original['sha256']) == 64
        if self.block_last_original and episode is self.work['episodes'][-1]:
            return HttpResponse(409, b'{"code":-1002,"data":null,"message":"original does not belong to the configured bucket and episode"}')
        previous = self.downloads.get(episode_key)
        revision = previous['revision'] + 1 if previous else 1
        row = {**original, 'sourceEpisodeKey': episode_key, 'permission': self.work['permission'],
               'resourceKey': 'original', 'resourceId': f'original-{episode_key}', 'revision': revision}
        self.downloads[episode_key] = row
        self.write_count['original'] += 1
        if self.lose_original:
            self.lose_original = False
            raise TimeoutError('模拟原片回执丢失')
        return self.response(row)

    def check_and_publish(self, evidence, *, publish):
        assert evidence['siteVideoId'] == self.work['id'] and evidence['draftVersion'] == self.work['draftVersion']
        assert evidence['images'] == [{key: image[key] for key in ('kind', 'value')} for image in self.work['images']]
        episodes = self.work['episodes']
        assert evidence['downloads'] == [
            {'sourceEpisodeKey': ep['sourceEpisodeKey'], 'resourceId': row['resourceId'], 'revision': row['revision']}
            for ep in episodes for row in [self.downloads[ep['sourceEpisodeKey']]]
            if row['draftVersion'] == self.work['draftVersion']]
        if not self.catalog_enabled or not self.bunny_ready or len(evidence['downloads']) != len(episodes):
            return self.response({}, 409)
        if publish:
            self.maybe_drop('publish')
            assert self.work['status'] == 'draft'
            self.work['status'] = self.work['data']['status'] = 'published'
            for episode in episodes:
                episode['status'] = 'published'
            self.write_count['publish'] += 1
            if self.lose_publish:
                self.lose_publish = False
                raise TimeoutError('模拟公开回执丢失')
        return self.response({**self.work, 'ready': True, 'published': publish, 'replayed': False})


_SCHEMA_CHECK = r"""
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { registerHooks, createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { join } from 'node:path'
const dependency = createRequire(pathToFileURL(join(process.argv[2], 'package.json')))
const zod = pathToFileURL(dependency.resolve('zod')).href
registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === 'zod') return nextResolve(zod, context)
  if (specifier === './script-schemas') return nextResolve(specifier + '.ts', context)
  return nextResolve(specifier, context)
}})
const schema = await import(pathToFileURL(join(process.argv[1], 'server/utils/script-workbench-contract.ts')))
const schemas = { draft: schema.workbenchDraftSchema, original: schema.workbenchOriginalSchema,
  publish: schema.workbenchPublishSchema, 'write-fence': schema.workbenchWriteFenceSchema }
const seen = new Set()
for (const [kind, data] of JSON.parse(readFileSync(0, 'utf8'))) {
  assert.ok(schemas[kind].safeParse(data).success, kind)
  seen.add(kind)
}
assert.deepEqual([...seen].sort(), process.argv.slice(3).sort())
"""


def validate_site_schemas(inputs, kinds=('draft', 'original', 'publish')):
    site_tree = os.environ.get('WVB_TEST_SITE_TREE')
    if not site_tree:
        return
    dependencies = os.environ.get('WVB_TEST_SITE_DEPS', site_tree)
    run = subprocess.run(['node', '--input-type=module', '-e', _SCHEMA_CHECK, site_tree, dependencies, *kinds],
                         input=json.dumps(inputs, ensure_ascii=True), text=True, capture_output=True, timeout=10)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize('cover_mode,shots_mode', [('site', 'r2'), ('r2', 'site')])
@pytest.mark.parametrize('lose_publish', [False, True])
def test_production_adapters_publish_versioned_mix_with_read_only_recovery(sample, cover_mode, shots_mode, lose_publish):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    draft.permission = '付费'
    draft.metadata = DraftSiteMetadata(price='12.30')
    repo = Repository(draft)
    config = api_settings()
    routes = frozenset({(cover_mode, shots_mode)})
    capabilities = SiteCapabilities(routes, draft=True, download_registration=True, publication=True)
    http = ContractTransport()
    http.lose_draft = http.lose_original = True
    http.lose_publish = lose_publish
    bunny, r2 = Bunny(), R2()
    bunny.encoding = False

    def runtime():
        site, drafts = site_adapters(config, capabilities=capabilities, transport=http)
        jobs = repo.job_service(download_registration=True, require_publication_approval=True)
        return jobs, PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), drafts, site)

    defaults = {role: {'mode': mode, 'directory': 'work', 'path': ''}
                for role, mode in (('cover', cover_mode), ('shots', shots_mode))}
    with offline_api(config, repo, originals, routes=routes) as api:
        route = f'/api/publish/{draft.id}/7'
        revision = save_defaults(api, **defaults)
        first = api.post(route + '/confirm', headers=AUTH, json=revision)
        assert first.status_code == 202
        assert api.post(route + '/confirm', headers=AUTH).json() == first.json()
        key, = repo.snapshots
        frozen = repo.get(key)
        assert len(frozen.episodes) == 3 and len(frozen.gallery) == 6
        draft.metadata = DraftSiteMetadata(price='99.99')

        jobs, executor = runtime()
        drain(executor, key)
        assert jobs.status(key).by_step(StepKey(kind='site_draft')).status == 'unknown'
        assert http.write_count == dict(draft=1, original=0, publish=0)
        recovered_at = len(http.requests)
        repo.now += timedelta(minutes=1)
        jobs, executor = runtime()
        drain(executor, key)
        assert http.requests[recovered_at][0] == 'GET'
        assert len(http.work['images']) == 7 and http.work['price'] == 12.30
        assert http.work['sourceUpdatedOn'] == '2026-12-06'
        assert [image['url'] for image in http.work['images'][1:]] == http.work['screenshots']
        for image, proof in zip((frozen.cover, *frozen.gallery), http.work['images'], strict=True):
            expected = image.url or digest(Files().attachment(image.attachment_id).read())
            assert proof['value'] == expected and proof['kind'] == ('url' if image.url else 'sha256')
        assert http.write_count == dict(draft=1, original=1, publish=0)
        assert api.post(route + '/public', headers=AUTH).status_code == 409

        repo.now += timedelta(minutes=1)
        jobs, executor = runtime()
        drain(executor, key)
        assert len(http.downloads) == 2 and http.write_count['original'] == 2
        assert all(item[1].split('/')[-1] != 'readiness' for item in http.requests)
        assert api.post(route + '/public', headers=AUTH).status_code == 409
        assert not api.get(route, headers=AUTH).json()['sourceDateUnsynced']
        http.block_last_original = False
        http.catalog_enabled = False
        repo.now += timedelta(minutes=1)
        drain(executor, key)
        assert len(http.downloads) == 3
        assert api.post(route + '/public', headers=AUTH).status_code == 409
        http.catalog_enabled = True
        http.bunny_ready = False
        repo.now += timedelta(minutes=1)
        drain(executor, key)
        assert not api.get(route, headers=AUTH).json()['canPublish']
        http.bunny_ready = True
        repo.now += timedelta(minutes=1)
        drain(executor, key)
        assert api.get(route, headers=AUTH).json()['canPublish'] and http.work['status'] == 'draft'

        step = StepKey(kind='site_ready')
        current = jobs.status(key).by_step(step).state
        legacy = current.receipt.model_copy(update={'data': {'ready': True, 'site_work_id': http.work['id']}})
        repo.put(key, current.model_copy(update={'receipt': legacy}))
        assert not api.get(route, headers=AUTH).json()['canPublish']
        assert api.post(route + '/public', headers=AUTH).status_code == 409
        repo.put(key, current)

        assert api.post(route + '/public', headers=AUTH).json()['publicApproved']
        assert api.post(route + '/public', headers=AUTH).json()['publicApproved']
        drain(executor, key)
        if lose_publish:
            assert jobs.status(key).by_step(StepKey(kind='publish')).status == 'unknown'
            assert http.write_count['publish'] == 1
            repo.now += timedelta(minutes=1)
            recovered_at = len(http.requests)
            subject = str(frozen.episodes[1].episode_id)
            http.downloads[subject]['revision'] += 1
            jobs, executor = runtime()
            drain(executor, key)
            assert not jobs.status(key).published
            http.downloads[subject]['revision'] -= 1
            repo.now += timedelta(minutes=1)
            drain(executor, key)
            assert all(method == 'GET' for method, _ in http.requests[recovered_at:])
        assert api.get(route, headers=AUTH).json()['published']
        assert http.write_count == dict(draft=1, original=3, publish=1)
    validate_site_schemas(http.schema_inputs)


def test_update_uses_previous_site_version_and_preserves_existing_episode_ids(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    config = api_settings()
    repo = Repository(draft)
    http = ContractTransport()
    http.block_last_original = False
    bunny, r2 = Bunny(), R2()
    bunny.encoding = False
    site, drafts = site_adapters(config, capabilities=SiteCapabilities(draft=True, download_registration=True, publication=True),
                                transport=http)
    jobs = repo.job_service(download_registration=True, require_publication_approval=True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), drafts, site)
    with offline_api(config, repo, originals) as api:
        for version in (7, 8):
            assert api.post(f'/api/publish/{draft.id}/{version}/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
            key = next(key for key in repo.snapshots if key.version == version)
            drain(executor, key)
            bindings = {ep['sourceEpisodeKey']: (ep['id'], ep['bunnyVideoId']) for ep in http.work['episodes']}
            if version == 7:
                first_bindings = bindings
                draft.title = '新版作品'
                draft.date = ''
                draft.episodes.reverse()
            else:
                assert bindings == first_bindings
                assert http.work['sourceUpdatedOn'] is None
                assert list(bindings) == list(reversed(first_bindings))
                assert all(row['revision'] == 2 and row['draftVersion'] == 8 for row in http.downloads.values())
    assert [body['expectedDraftVersion'] for kind, body in http.schema_inputs if kind == 'draft'] == [None, 7]
    validate_site_schemas(http.schema_inputs)


def test_pay_requires_price_and_keeps_old_snapshot_readable(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    draft.permission = '付费'
    repo = Repository(draft)
    with offline_api(api_settings(), repo, originals) as api:
        route = f'/api/publish/{draft.id}/7'
        assert any('价格' in reason for reason in api.post(route + '/preflight', headers=AUTH).json()['blockers'])
        assert api.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 422
        draft.metadata = DraftSiteMetadata(price='9.90')
        rows = to_rows('collection', draft)
        types = {row['image_attachment_id']: 'image/jpeg' for row in rows['frames']}
        types[rows['draft']['cover_attachment_id']] = 'image/png'
        assert from_rows(rows['draft'], rows['episodes'], rows['frames'], types).metadata == draft.metadata
        assert api.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        old_json = repo.get(key).model_dump(mode='json', exclude={'price'})
        old = FrozenSnapshot.model_validate(old_json)
        assert old.price is None
        repo.snapshots[key] = old.model_dump_json()
        data = api.get(route, headers=AUTH).json()
        assert data['sourceDateUnsynced'] and not data['canPublish']
        assert any('价格' in reason for reason in data['routeBlockers'])


def test_capability_rejects_previous_credential_revision():
    from app.publish_capability import PublishAccess,PublishCapability
    settings=api_settings()
    target=PublishTarget.from_settings(settings)
    worker=PublishCapability(target=target, configured=True,draft=True,download=True,publication=True,url_routes=[])
    assert PublishAccess(True,target,worker,revision=1).configuration
    assert not PublishAccess(True,target,worker,revision=0).configuration


def test_default_adapters_send_nothing_and_deployment_evidence_is_target_bound():
    settings = api_settings()
    target = PublishTarget.from_settings(settings)
    site, drafts = site_adapters(settings, transport=lambda _: pytest.fail('默认配置不应发送请求'))
    assert not site.draft_enabled and not site.download_enabled and not site.publication_enabled
    assert site.capabilities == drafts.capabilities == read_deployment_capabilities(None, target, settings)
    evidence = SiteDeploymentEvidence(contract='workbench-publication-248', target=target,
                                      script_token_sha256=digest(settings.site_script_token.encode()),
                                      original_endpoint=original_endpoint(settings),
                                      valid_until=datetime.now(UTC) + timedelta(minutes=5),
                                      draft='验收记录中的条件草稿及只读查回',
                                      image_routes=[(('site', 'r2'), '验收记录中的上传封面与 URL 截图')])
    verified = evidence.capabilities(target, settings)
    assert verified.draft and not verified.download_registration and not verified.publication
    assert verified.confirmed_url_routes == {('site', 'r2')}
    assert evidence.capabilities(target.model_copy(update={'download_bucket': 'other-bucket'}), settings) == SiteCapabilities()
    for field in ('site','bunny_library','image_bucket','image_domain'):
        assert not evidence.capabilities(target.model_copy(update={field:'other'}),settings).draft
    for field in ('original_endpoint','script_token_sha256'):
        assert not evidence.model_copy(update={field:'mismatch'}).capabilities(target,settings).draft
    bad = evidence.model_copy(update={'valid_until': datetime.now(UTC) - timedelta(seconds=1)})
    assert bad.capabilities(target, settings) == SiteCapabilities()


def test_legacy_owned_lookup_and_cross_key_are_never_treated_as_create_or_update():
    from tests.test_site_publish_draft import sample as snapshots
    snapshot, _ = snapshots()
    capabilities = SiteCapabilities(draft=True)
    for status, body, expected in [
        (200, {'sourceKey': snapshot.source_key, 'status': 'draft'}, 'conflict'),
        (200, {'sourceKey': snapshot.source_key, 'status': 'published'}, 'published'),
        (200, {'sourceKey': snapshot.source_key, 'status': 'draft', 'ownedByCaller': True, 'draftVersion': 99}, 'conflict'),
        (403, {}, 'conflict'),
        (404, None, 'absent'),
    ]:
        site, _ = site_adapters(api_settings(), capabilities=capabilities,
                                transport=lambda request: (ContractTransport.missing('video not found') if status == 404
                                                           else ContractTransport.response(body, status)))
        result = site.preflight(snapshot)
        assert (result.receipt.data['disposition'] if result.receipt else None) == expected


@pytest.mark.parametrize(('operation', 'kind'), [('draft', 'site_draft'), ('original', 'download'), ('publish', 'publish')])
def test_uncommitted_site_write_replays_exact_request_only_after_operator_recovery(sample, operation, kind):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    http = ContractTransport()
    http.block_last_original = False
    http.drop_before_commit.add(operation)
    settings = api_settings()
    bunny = Bunny()
    bunny.encoding = False
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True, download_registration=True,
                                                                         publication=True), transport=http)
    jobs = repo.job_service(download_registration=True, require_publication_approval=True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), drafts, site)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(settings, repo, originals) as client:
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        if operation == 'publish':
            assert client.post(route + '/public', headers=AUTH).status_code == 202
            drain(executor, key)
        subject = str(repo.get(key).episodes[0].episode_id) if kind == 'download' else ''
        step = StepKey(kind=kind, subject=subject)
        assert jobs.status(key).by_step(step).status == 'unknown'
        assert http.write_count[operation] == 0
        repo.now += timedelta(minutes=1)
        drain(executor, key)
        part = jobs.status(key).by_step(step)
        assert part.action == 'wait' and part.state.checkpoint.get('manual_review') is True
        assert http.write_count[operation] == 0
        assert client.post(route + '/recover', headers=AUTH,
                           params={'kind': kind, 'subject': subject}).status_code == 202
        drain(executor, key)
        part = jobs.status(key).by_step(step)
        assert part.status == 'succeeded' and part.state.checkpoint.get('site_replayed') is True
        assert http.write_count[operation] == (3 if kind == 'download' else 1)
        payloads = [body for category, body in http.schema_inputs if category == operation]
        assert payloads[0] == payloads[1]


def test_foreign_site_owner_blocks_all_remote_media_before_first_write(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    bunny, r2 = Bunny(), R2()
    requests = []

    def reject(request):
        assert request.get_method() == 'GET'
        assert request.get_header('X-script-token') == settings.site_script_token
        requests.append(request)
        return ContractTransport.response({}, 403)

    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True), transport=reject)
    jobs = repo.job_service()
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), drafts, site)
    with offline_api(settings, repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        assert len(requests) == 1 and not bunny.routes and not r2.writes
        status = jobs.status(key)
        assert status.by_step(StepKey(kind='site_preflight')).state.receipt.data['disposition'] == 'conflict'
        assert status.by_step(StepKey(kind='site_draft')).action == 'blocked'


@pytest.mark.parametrize('response', [
    HttpResponse(404, b'<html>404</html>'), HttpResponse(404, b'{}'),
    HttpResponse(404, b'{"code":-1003,"code":-1003,"data":null,"message":"video not found"}'),
    HttpResponse(404, b'{"code":-1003,"data":{},"message":"video not found"}'),
    ContractTransport.missing('workbench original is not registered'),
    ContractTransport.missing('record not found'),
])
def test_unverified_site_404_blocks_all_media_and_draft_writes(sample, response):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    bunny, r2 = Bunny(), R2()
    requests = []

    def missing(request):
        requests.append(request.get_method())
        return response

    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True), transport=missing)
    jobs = repo.job_service()
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), drafts, site)
    with offline_api(settings, repo, originals, routes=(('r2', 'r2'),)) as client:
        save_defaults(client, cover={'mode': 'r2', 'directory': 'work', 'path': ''},
                      shots={'mode': 'r2', 'directory': 'work', 'path': ''})
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 1}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        assert requests == ['GET'] and not bunny.routes and not r2.writes
        assert jobs.status(key).by_step(StepKey(kind='site_preflight')).status == 'retry'
        assert jobs.status(key).by_step(StepKey(kind='site_draft')).action == 'blocked'


def test_unverified_historical_preflight_is_refreshed_before_remote_writes(sample):
    from app.publish_jobs.service import SITE_PREFLIGHT_CONTRACT
    from tests.test_publish_jobs_flow import use
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    bunny, r2 = Bunny(), R2()
    response = HttpResponse(404, b'not found')
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True), transport=lambda _: response)
    jobs = repo.job_service(require_verified_site_preflight=True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), drafts, site)
    preflight = StepKey(kind='site_preflight')
    with offline_api(settings, repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        use(repo.job_service(), key, preflight.kind, disposition='absent')
        drain(executor, key)
        assert jobs.status(key).by_step(preflight).status == 'retry'
        assert not bunny.routes and not r2.writes
        response = ContractTransport.missing('video not found')
        repo.now += timedelta(minutes=1)
        assert executor.run_one(key) is True
        receipt = jobs.status(key).by_step(preflight).state.receipt
        assert receipt.data == {'disposition': 'absent', 'read_contract': SITE_PREFLIGHT_CONTRACT}


def test_draft_write_rechecks_site_ownership_after_media_is_ready(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    settings = api_settings()
    bunny, r2 = Bunny(), R2()
    bunny.encoding = False
    reads = []

    def change_owner(request):
        assert request.get_method() == 'GET'
        reads.append(request.full_url)
        return ContractTransport.response({}, 403) if r2.writes else ContractTransport.missing('video not found')

    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True), transport=change_owner)
    jobs = repo.job_service()
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, r2), drafts, site)
    with offline_api(settings, repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        assert len(reads) == 2 and len(bunny.routes) == 3 and r2.writes
        status = jobs.status(key).by_step(StepKey(kind='site_draft'))
        assert status.status == 'retry' and '所有权冲突' in status.reason
        assert 'phase' not in status.state.checkpoint


def test_verified_newer_site_version_settles_old_uncertain_download(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    http = ContractTransport()
    http.block_last_original = False
    http.drop_before_commit.add('original')
    settings = api_settings()
    bunny = Bunny()
    bunny.encoding = False
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True, download_registration=True,
                                                                         publication=True), transport=http)
    jobs = repo.job_service(download_registration=True, require_publication_approval=True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), drafts, site)
    with offline_api(settings, repo, originals) as client:
        assert client.post(f'/api/publish/{draft.id}/7/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        snapshot = repo.get(key)
        step = StepKey(kind='download', subject=str(snapshot.episodes[0].episode_id))
        assert jobs.status(key).by_step(step).status == 'unknown'
        http.work['draftVersion'] = 8
        repo.now += timedelta(minutes=1)
        executor._execute(jobs.claim(key, step))
        assert jobs.status(key).by_step(step).status == 'failed'
        status = client.get(f'/api/publish/{draft.id}/7', headers=AUTH).json()
        part = next(part for part in status['steps'] if part['kind'] == step.kind and part['subject'] == step.subject)
        assert part['evidence'] == {'site_work_id': 'site-work', 'obsolete_site_version': 8}
        assert http.write_count['original'] == 0
        assert client.post(f'/api/publish/{draft.id}/8/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        newer = next(candidate for candidate in repo.snapshots if candidate.version == 8)
        assert jobs.status(newer).by_step(StepKey(kind='site_preflight')).action == 'execute'


@pytest.mark.parametrize(('operation', 'kind', 'legacy_digest'), [
    ('draft', 'site_draft', False), ('original', 'download', True), ('publish', 'publish', True),
])
def test_operator_fences_unsettled_write_only_after_trusted_terminal_proof(sample, operation, kind, legacy_digest):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    http = ContractTransport()
    http.block_last_original = False
    http.drop_before_commit.add(operation)
    settings = api_settings()
    bunny = Bunny()
    bunny.encoding = False
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True, download_registration=True,
        publication=True, write_fence=True, owner_key_id=http.owner), transport=http)
    jobs = repo.job_service(download_registration=True, require_publication_approval=True, site_fence_allowed=lambda _: True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), drafts, site)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(settings, repo, originals) as client:
        repo.reported = repo.reported.model_copy(update={'write_fence': True})
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        if kind == 'publish':
            assert client.post(route + '/public', headers=AUTH).status_code == 202
            drain(executor, key)
        step = StepKey(kind=kind, subject=str(repo.get(key).episodes[0].episode_id) if kind == 'download' else '')
        state = jobs.status(key).by_step(step).state
        assert state.status == 'unknown'
        if legacy_digest:
            checkpoint = {k: v for k, v in state.checkpoint.items()
                          if k not in ('request_digest', 'site_owner_key_id', 'site_dispatch_protocol')}
            repo.put(key, state.model_copy(update={'checkpoint': checkpoint}))

        params = {'kind': kind, 'subject': step.subject}
        if not legacy_digest:
            http.drop_before_commit.add(operation)
        assert client.post(route + '/recover', headers=AUTH, params=params).status_code == 202
        drain(executor, key)
        if not legacy_digest:
            assert jobs.status(key).by_step(step).state.checkpoint['site_replayed'] is True
            repo.now += timedelta(minutes=1)
            drain(executor, key)
        assert jobs.status(key).by_step(step).status == 'unknown'
        assert http.write_count[operation] == 0 and not http.fences
        before = client.get(route, headers=AUTH).json()
        part = next(part for part in before['steps'] if (part['kind'], part['subject']) == (kind, step.subject))
        assert part['canFenceSiteWrite'] is True

        http.lose_fence = True
        assert client.post(route + '/recover', headers=AUTH, params={**params, 'fenceSiteWrite': True}).status_code == 202
        drain(executor, key)
        assert http.fences and jobs.status(key).by_step(step).status == 'unknown'
        http.fence_proof_patch = {'ownedByCaller': False}
        assert client.post(route + '/recover', headers=AUTH, params={**params, 'fenceSiteWrite': True}).status_code == 202
        drain(executor, key)
        assert jobs.status(key).by_step(step).status == 'unknown'
        http.fence_proof_patch = {'identity': {**next(iter(http.fences.values())), 'draftVersion': 8}}
        assert client.post(route + '/recover', headers=AUTH, params={**params, 'fenceSiteWrite': True}).status_code == 202
        drain(executor, key)
        assert jobs.status(key).by_step(step).status == 'unknown'
        http.fence_proof_patch = {}
        assert client.post(route + '/recover', headers=AUTH, params={**params, 'fenceSiteWrite': True}).status_code == 202
        drain(executor, key)
        state = jobs.status(key).by_step(step).state
        assert state.status == 'failed' and state.checkpoint['site_write_fenced'] is True
        assert state.checkpoint['site_fence_verified_owner'] == http.owner
        validate_site_schemas([('write-fence', state.checkpoint['site_fence'])], kinds=('write-fence',))
        if kind == 'download':
            assert step.subject not in http.downloads
        else:
            assert http.write_count[operation] == 0
            if kind == 'publish':
                assert sum(method == 'POST' and path.endswith('/publish') for method, path in http.requests) == 1
            else:
                assert len([entry for entry in http.schema_inputs if entry[0] == operation]) == 2


def test_fence_endpoint_routes_committed_draft_to_verified_readback(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    http = ContractTransport()
    http.lose_draft = True
    bunny = Bunny()
    bunny.encoding = False
    settings = api_settings()
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True, write_fence=True,
        owner_key_id=http.owner), transport=http)
    jobs = repo.job_service(site_fence_allowed=lambda _: True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), drafts, site)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(settings, repo, originals) as client:
        repo.reported = repo.reported.model_copy(update={'write_fence': True})
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        step = StepKey(kind='site_draft')
        assert jobs.status(key).by_step(step).status == 'unknown'
        assert client.post(route + '/recover', headers=AUTH, params={'kind': step.kind, 'fenceSiteWrite': True}).status_code == 202
        drain(executor, key)
        assert jobs.status(key).by_step(step).status == 'succeeded'
        assert not http.fences and http.write_count['draft'] == 1


def test_unknown_legacy_creation_without_owner_cannot_use_absence_as_proof(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    http = ContractTransport()
    http.drop_before_commit.add('draft')
    bunny = Bunny()
    bunny.encoding = False
    settings = api_settings()
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True, write_fence=True), transport=http)
    jobs = repo.job_service(site_fence_allowed=lambda _: True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), drafts, site)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(settings, repo, originals) as client:
        repo.reported = repo.reported.model_copy(update={'write_fence': True})
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        step = StepKey(kind='site_draft')
        state = jobs.status(key).by_step(step).state
        repo.put(key, state.model_copy(update={'checkpoint': {}}))
        repo.now += timedelta(minutes=1)
        drain(executor, key)
        assert jobs.status(key).by_step(step).status == 'unknown'
        assert client.post(route + '/recover', headers=AUTH, params={'kind': step.kind, 'fenceSiteWrite': True}).status_code == 409
        assert not http.fences and len(http.schema_inputs) == 1


def test_legacy_publication_requires_independent_approval_before_conditional_replay(sample):
    draft, originals, _ = sample
    draft.bunnyPersonId = 'person'
    repo = Repository(draft)
    http = ContractTransport()
    http.block_last_original = False
    http.drop_before_commit.add('publish')
    bunny = Bunny()
    bunny.encoding = False
    settings = api_settings()
    site, drafts = site_adapters(settings, capabilities=SiteCapabilities(draft=True, download_registration=True,
        publication=True), transport=http)
    jobs = repo.job_service(download_registration=True, require_publication_approval=True, require_verified_originals=True)
    executor = PublishExecutor(jobs, Files(), PublishMedia(bunny, R2()), drafts, site)
    route = f'/api/publish/{draft.id}/7'
    with offline_api(settings, repo, originals) as client:
        assert client.post(route + '/confirm', headers=AUTH, json={'serviceRevision': 0, 'defaultsRevision': 0}).status_code == 202
        key, = repo.snapshots
        drain(executor, key)
        assert client.post(route + '/public', headers=AUTH).status_code == 202
        drain(executor, key)
        public = StepKey(kind='publish')
        state = jobs.status(key).by_step(public).state
        del repo.approvals[key]  # 模拟独立批准表上线前的派发记录。
        checkpoint = {**state.checkpoint, 'operator_approved': True}
        repo.put(key, state.model_copy(update={'checkpoint': {**checkpoint, 'request_digest': 'a' * 64}}))
        assert client.post(route + '/public', headers=AUTH).status_code == 409
        repo.put(key, state.model_copy(update={'checkpoint': checkpoint}))
        assert client.post(route + '/recover', headers=AUTH, params={'kind': 'publish'}).status_code == 202
        repo.now += timedelta(minutes=1)
        drain(executor, key)
        assert http.write_count['publish'] == 0
        assert client.get(route, headers=AUTH).json()['canPublish'] is True
        assert client.post(route + '/public', headers=AUTH).status_code == 202
        assert http.write_count['publish'] == 0
        assert client.post(route + '/recover', headers=AUTH, params={'kind': 'publish'}).status_code == 202
        drain(executor, key)
        assert jobs.status(key).published and http.write_count['publish'] == 1


@pytest.mark.parametrize(('status', 'code', 'message', 'allows_absence'), [
    (404, -1003, 'workbench original is not registered', True),
    (404, -1003, 'workbench video not found', False),
    (404, -1003, 'video not found', False),
    (409, -1002, 'workbench original belongs to an earlier draft version', True),
    (409, -1002, 'concurrent update conflict; refresh and retry', False),
    (409, -1002, 'workbench original is missing or belongs to a different draft version or permission', False),
])
def test_download_missing_requires_its_own_endpoint_contract(status, code, message, allows_absence):
    from types import SimpleNamespace
    from tests.test_site_publish_draft import sample as snapshots
    snapshot, _ = snapshots()

    def transport(request):
        assert request.get_method() == 'GET' and request.full_url.endswith('/download-resources/original')
        return HttpResponse(status, json.dumps({'code': code, 'data': None, 'message': message}).encode())

    site, _ = site_adapters(api_settings(), transport=transport)
    inputs = (snapshot, SimpleNamespace(episode_id=snapshot.episodes[0].episode_id))
    if allows_absence:
        assert site._original_readback(*inputs) is None
    else:
        with pytest.raises(DraftOutcomeUnknown):
            site._original_readback(*inputs)
