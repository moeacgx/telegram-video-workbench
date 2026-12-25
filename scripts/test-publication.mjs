import assert from 'node:assert/strict';
import {test} from 'node:test';
import {
  canConfirmVersion, getJobStatus, getStepRecovery, isSavedSiteDraft, listPublishJobs, listPublishVersions, readPreflight,
  readPublishCapability, readPublishJob, readImageDefaults, requestSiteWriteFence, requestStepRecovery, saveImageDefaults,
  submitPublication, submitPreparation,
} from '../src/publication-api.ts';

const effects = {privateR2Originals: true, bunnyUpload: true, publicR2Images: ['gallery'], siteUploadedImages: ['cover'],
  siteDraft: true, siteDownloads: true, publicRequiresApproval: true};
const defaultsRevision = 3;
const cover = {id: 'cover', imageId: 'cover-a', position: null, mode: 'site', bucket: null, objectKey: null, url: null,
  uploadField: 'coverFile', mayBeVisibleBeforePublication: false};
const shot = {id: 'shot-a', imageId: 'shot-a', position: 1, mode: 'r2', bucket: 'public-images',
  objectKey: 'gallery/雪.jpg', url: 'https://images.example.test/gallery/%E9%9B%AA.jpg', uploadField: null,
  mayBeVisibleBeforePublication: true};
const blocked = {canQueue: false, alreadyQueued: false, defaultsRevision, serviceRevision:7, blockers: ['缺少站点逐集下载合同。'], images: [cover, shot], mediaEffects: effects};
const allowed = {...blocked, canQueue: true, blockers: []};
const step = {kind: 'r2_original', subject: '分集 1', status: 'unknown', action: 'wait', recoveryAction: 'reconcile'};
const job = {workId: 'work-a', version: 7, title: '已确认草稿', published: false, canPublish: false,
  publicApproved: false, superseded: false, steps: [step]};

test('关闭站点写入需要服务端许可，操作员只发送版本、步骤和分集', async t => {
  const download = {...step, kind: 'download', canFenceSiteWrite: true};
  const response = {...job, steps: [download]};
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(response));
  await assert.rejects(requestSiteWriteFence(job, {...download, canFenceSiteWrite: false}), /缺少可关闭/);
  await assert.rejects(requestSiteWriteFence(job, {...download, status: 'succeeded'}), /缺少可关闭/);
  await assert.rejects(requestSiteWriteFence(job, {...step, canFenceSiteWrite: true}), /缺少可关闭/);
  assert.equal(fetch.mock.callCount(), 0);
  assert.deepEqual(await requestSiteWriteFence(job, download), response);
  const [path, init] = fetch.mock.calls[0].arguments;
  const request = new URL(path, 'https://fixture.invalid');
  assert.equal(request.pathname, '/api/publish/work-a/7/recover');
  assert.deepEqual(Object.fromEntries(request.searchParams), {kind: 'download', subject: step.subject, fenceSiteWrite: 'true'});
  assert.equal(init.method, 'POST');
  assert.equal(init.body, undefined);
});

test('确认发送预检返回的共享修订，阻断结果关闭确认', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    requests.push([path, init.method, init.body ? JSON.parse(init.body) : undefined]);
    return Response.json(path.endsWith('preflight') ? blocked : job);
  });
  const preflight = await readPreflight('work-a', 7);
  assert.deepEqual(preflight, blocked);
  assert.equal(canConfirmVersion(7, false, null, preflight), false);
  assert.equal(canConfirmVersion(7, false, null, null), false);
  assert.equal(canConfirmVersion(7, true, null, allowed), false);
  assert.equal(canConfirmVersion(7, false, 7, allowed), false);
  assert.equal(canConfirmVersion(7, false, 8, allowed), false);
  assert.equal(canConfirmVersion(7, false, 6, {...allowed, blockers: blocked.blockers}), false);
  assert.equal(canConfirmVersion(7, false, 6, {...allowed, alreadyQueued: true}), false);
  assert.equal(canConfirmVersion(7, false, 6, allowed), true);
  await submitPublication('work-a', 7, {kind: 'confirm', defaultsRevision: preflight.defaultsRevision,serviceRevision:preflight.serviceRevision});
  assert.deepEqual(requests, [
    ['/api/publish/work-a/7/preflight', 'POST', undefined],
    ['/api/publish/work-a/7/confirm', 'POST', {defaultsRevision,serviceRevision:7}],
  ]);
});

test('预检保留逐图顺序、混合上传字段和服务端地址，目标缺失保持阻断', async t => {
  const second = {...shot, id: 'shot-b', imageId: 'shot-b', position: 2, objectKey: 'gallery/b.jpg',
    url: 'https://images.example.test/gallery/b.jpg'};
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({...allowed, images: [cover, shot, second]}));
  assert.deepEqual((await readPreflight('work-a', 7)).images, [cover, shot, second]);

  const blocker = {id: shot.id, imageId: shot.imageId, position: shot.position, mode: shot.mode, blocker: '图片缺少源版本。'};
  fetch.mock.mockImplementation(async () => Response.json({...blocked, images: [cover, blocker]}));
  assert.deepEqual((await readPreflight('work-a', 7)).images, [cover, blocker]);
  for (const image of [blocker, {...shot, bucket: null}, {...shot, url: 'javascript:void(0)'}]) {
    fetch.mock.mockImplementation(async () => Response.json({...allowed, images: [cover, image]}));
    await assert.rejects(readPreflight('work-a', 7), /未返回完整的预检/);
  }
});

test('预检字段不完整或服务器拒绝时保留错误，HTTP 成功码不足以放行', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({canQueue: true, blockers: []}));
  await assert.rejects(readPreflight('work-a', 7), /未返回完整的预检/);
  fetch.mock.mockImplementation(async () => Response.json({...allowed, defaultsRevision: null}));
  await assert.rejects(readPreflight('work-a', 7), /未返回完整的预检/);
  fetch.mock.mockImplementation(async () => Response.json({detail: '草稿版本已变化，请重新加载。'}, {status: 409}));
  await assert.rejects(readPreflight('work-a', 7), /草稿版本已变化/);
});

test('共享图片设置读写绑定同一服务器修订，并报告冲突', async t => {
  const route = {mode: 'site', path: '', directory: 'work'};
  const current = {defaultsRevision: 0, cover: route, shots: route};
  const edited = {...current, shots: {mode: 'r2', path: 'shots/{workId}', directory: 'custom'}};
  const fetch = t.mock.method(globalThis, 'fetch', async (_path, init) =>
    Response.json(init.method === 'PUT' ? {...edited, defaultsRevision: 1} : current));
  assert.deepEqual(await readImageDefaults(), current);
  assert.deepEqual(await saveImageDefaults(edited), {...edited, defaultsRevision: 1});
  const [path, init] = fetch.mock.calls.at(-1).arguments;
  assert.equal(path, '/api/publish/image-defaults');
  assert.deepEqual(JSON.parse(init.body), edited);
  fetch.mock.mockImplementation(async () => Response.json({detail: '共享图片默认值已变更。'}, {status: 409}));
  await assert.rejects(saveImageDefaults(edited), /共享图片默认值已变更/);
});

test('待对账恢复只提交步骤定位，不提交回执，响应仍显示待对账', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(job));
  assert.equal(getStepRecovery(step), 'reconcile');
  assert.equal(getStepRecovery({...step, recoveryAction: 'retry'}), null);
  assert.equal(getStepRecovery({...step, status: 'running'}), null);
  assert.equal(getStepRecovery({...step, status: 'retry', recoveryAction: 'retry'}), 'retry');
  assert.equal(getStepRecovery({...step, action: 'blocked'}), null);
  await assert.rejects(requestStepRecovery(job, {...step, recoveryAction: 'retry'}), /不能恢复/);
  const result = await requestStepRecovery(job, step);
  const [path, init] = fetch.mock.calls[0].arguments;
  const url = new URL(path, 'https://offline.invalid');
  assert.equal(url.pathname, '/api/publish/work-a/7/recover');
  assert.deepEqual(Object.fromEntries(url.searchParams), {kind: 'r2_original', subject: '分集 1'});
  assert.equal(init.method, 'POST');
  assert.equal(init.body, undefined);
  assert.equal(result.steps[0].status, 'unknown');
  assert.equal(getJobStatus(result), '待对账');
  assert.equal(getJobStatus({...result, publicApproved: true}), '待对账');
  assert.equal(getJobStatus({...job, steps: [], publicApproved: true}), '已授权公开，等待回执');
});

test('Bunny 处理失败可重新核验，保留独立的待对账状态', () => {
  const failed = {...step, kind: 'bunny_ready', status: 'failed', action: 'blocked', recoveryAction: 'retry'};
  assert.equal(getStepRecovery(failed), 'retry');
  assert.equal(getStepRecovery({...failed, recoveryAction: null}), null);
  assert.equal(getJobStatus({...job, steps: [failed]}), 'Bunny 处理失败');
  assert.equal(getJobStatus({...job, steps: [failed, step]}), '待对账');
  for (const kind of ['source', 'r2_original', 'bunny_upload']) {
    const original = {...failed, kind, originalUnavailable: true};
    assert.equal(getStepRecovery(original), 'retry');
    assert.equal(getJobStatus({...job, steps: [original]}), '发布步骤失败');
  }
});

test('相册站点草稿任务显示站点草稿文案，提交准备可显式传 makePublic false', async t => {
  const ready = {kind: 'site_ready', subject: '', status: 'succeeded', action: 'skip', recoveryAction: null};
  const queued = {kind: 'publish', subject: '', status: 'pending', action: 'execute', recoveryAction: null};
  const publish = {...queued, status: 'succeeded', action: 'skip'};
  const pendingDraft = {...job, published: false, publicApproved: false, makePublic: false, steps: [ready, queued]};
  assert.equal(isSavedSiteDraft(pendingDraft), false);
  assert.equal(getJobStatus(pendingDraft), '等待保存为站点草稿');
  const albumDraft = {...pendingDraft, steps: [ready, publish]};
  assert.equal(isSavedSiteDraft(albumDraft), true);
  assert.equal(getJobStatus(albumDraft), '已保存为站点草稿，未公开');
  const pendingPublic = {...pendingDraft, makePublic: true};
  assert.equal(isSavedSiteDraft(pendingPublic), false);
  assert.equal(getJobStatus(pendingPublic), '等待公开发布');
  assert.equal(getJobStatus({...pendingPublic, published: true, steps: [ready, publish]}), '已公开');
  const videoDraft = {...job, published: false, publicApproved: false, steps: [ready, {...queued, attempts: 0}]};
  assert.equal(isSavedSiteDraft(videoDraft), true);
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    requests.push([path, JSON.parse(init.body)]);
    return Response.json({state: 'active', version: 1});
  });
  const target = {site: 'https://site.example.test', serviceRevision: 0, defaultsRevision: 0};
  assert.deepEqual(await submitPreparation('album-1', 1, target, 0, false, false), {state: 'active', version: 1});
  assert.deepEqual(requests, [['/api/publish/album-1/1/prepare', {
    site: 'https://site.example.test', serviceRevision: 0, defaultsRevision: 0, makePublic: false, retry: false,
  }]]);
});

test('跨作品使用游标分页，选中详情固定工作与版本，只有最新版本查询将 404 视作空', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({items: [job], next: 'work-b'}));
  assert.deepEqual(await listPublishJobs('work-a'), {items: [job], next: 'work-b'});
  assert.equal(fetch.mock.calls[0].arguments[0], '/api/publish?limit=20&after=work-a');
  fetch.mock.mockImplementation(async () => Response.json({...job, version: 8}));
  assert.equal((await readPublishJob('work-a')).version, 8);
  await assert.rejects(readPublishJob('work-a', 7), /版本不匹配/);
  assert.equal(fetch.mock.calls.at(-1).arguments[0], '/api/publish/work-a/7');
  fetch.mock.mockImplementation(async () => Response.json({detail: '这个版本尚未提交发布。'}, {status: 404}));
  assert.equal(await readPublishJob('work-a'), null);
  await assert.rejects(readPublishJob('work-a', 7), /尚未提交发布/);
});

test('能力过期后仍可用版本游标读取同一作品的历史', async t => {
  const expired = {site: 'https://site.example.test', ready: false,
    configurationMissing: ['发布进程离线或能力状态已过期。'], contractBlockers: [], confirmedUrlRoutes: []};
  const v7 = {workId: 'work-a', title: job.title, version: 7, confirmedAt: '2026-12-12T01:00:00Z', published: false, superseded: false};
  const v6 = {...v7, version: 6, superseded: true};
  const paths = [];
  t.mock.method(globalThis, 'fetch', async path => {
    paths.push(path);
    if (path.endsWith('/capability')) return Response.json(expired);
    if (path.endsWith('&before=7')) return Response.json({items: [v6], next: null});
    if (path.endsWith('&before=6')) return Response.json({items: [{...v6, workId: 'work-b'}], next: null});
    return Response.json({items: [v7], next: 7});
  });
  assert.deepEqual(await readPublishCapability(), expired);
  const first = await listPublishVersions('work-a', null);
  const earlier = await listPublishVersions('work-a', first.next);
  assert.deepEqual(earlier, {items: [v6], next: null});
  await assert.rejects(listPublishVersions('work-a', 6), /发布版本与请求不匹配/);
  assert.deepEqual(paths.slice(0, 3), ['/api/publish/capability', '/api/publish/work-a/versions?limit=20',
    '/api/publish/work-a/versions?limit=20&before=7']);
});

test('相册与图文待拉取 Telegram 图片即时入稿，保存时不尝试上传空图', async t => {
  const {build} = await import('esbuild');
  const {createRequire} = await import('node:module');
  const loadTs = async entry => {
    const {outputFiles} = await build({
      entryPoints: [entry], bundle: true, platform: 'node', packages: 'external',
      write: false, format: 'cjs', loader: {'.webm': 'empty', '.jpg': 'empty', '.css': 'empty'},
      define: {'import.meta.env.DEV': 'false'},
    });
    const mod = {exports: {}};
    Function('require', 'module', outputFiles[0].text)(createRequire(import.meta.url), mod);
    return mod.exports;
  };
  const {pendingPhotosFromItems, mergePhotos} = await loadTs('src/album-photos.ts');
  const {withAttachments} = await loadTs('src/persist.ts');

  const items = [
    {id: 'asset-p1', title: '第一张.jpg'},
    {id: 'asset-p2', title: '第二张.jpg'},
  ];
  const pending = pendingPhotosFromItems(items);
  assert.equal(pending.length, 2);
  assert.deepEqual(pending.map(p => ({asset: p.asset, image: p.image, name: p.name})), [
    {asset: 'asset-p1', image: '', name: '第一张.jpg'},
    {asset: 'asset-p2', image: '', name: '第二张.jpg'},
  ]);
  const epId = crypto.randomUUID();
  const baseDraft = {
    id: crypto.randomUUID(),
    mode: 'collection',
    title: '图文测试',
    note: '',
    date: '',
    permission: '公开',
    episodes: [{id: epId, asset: 'asset-v1', title: '正片'}],
    frames: [],
    photos: [pending[0]],
    cover: null,
  };
  const {draft: merged, added} = mergePhotos(baseDraft, pending);
  assert.equal(added, 1);
  assert.equal(merged.photos.length, 2);
  assert.equal(merged.photos[0].id, pending[0].id);
  assert.equal(merged.frames[0].photoId, pending[1].id);
  assert.equal(merged.cover.frameId, merged.frames[0].id);
  assert.equal(merged.cover.image, '');

  let uploadCalls = 0;
  t.mock.method(globalThis, 'fetch', async () => {
    uploadCalls += 1;
    return Response.json({url: '/api/attachments/should-not-happen.jpg'});
  });
  // Also test direct Telegram photo cover (photoId set, image empty)
  const directCoverDraft = {...merged, cover: {id: pending[0].id, name: '第一张.jpg', image: '', photoId: pending[0].id}};
  const saved = await withAttachments(directCoverDraft);
  assert.equal(uploadCalls, 0);
  assert.equal(saved.cover.image, '');
  assert.equal(saved.photos[0].image, '');
});

test('发布记录详情和准备任务列表保留只读预览与重试所需字段', async t => {
  const {listPreparations} = await import('../src/publication-api.ts');
  const richJob = {
    ...job,
    confirmedAt: '2026-12-25T10:00:00Z',
    preview: {kind: 'album', note: '相册备注', metadata: {personIds: ['p-1']}, coverIndex: 0, makePublic: true},
    images: [{
      id: 'cover', role: 'cover', name: 'cover.webp', mode: 'r2', position: null,
      url: 'https://img.example.test/albums/a/cover.webp', previewUrl: '/api/attachments/att-1.png',
    }],
  };
  t.mock.method(globalThis, 'fetch', async path => {
    if (path.startsWith('/api/publish/local-preparations')) {
      return Response.json({items: [{
        slot: 'album:w1', workId: 'w1', site: 'https://site.example.test',
        defaultsRevision: 2, serviceRevision: 5, isAlbum: true,
        title: '失败相册', version: 1, state: 'failed', stage: '拉取图片原图 1/2',
        makePublic: false, error: '超时', waitingFor: null,
      }]});
    }
    return Response.json(richJob);
  });
  const loaded = await readPublishJob('work-a', 7);
  assert.equal(loaded.confirmedAt, '2026-12-25T10:00:00Z');
  assert.equal(loaded.preview.kind, 'album');
  assert.equal(loaded.images[0].previewUrl, '/api/attachments/att-1.png');
  const preps = await listPreparations('https://site.example.test');
  assert.equal(preps.items[0].workId, 'w1');
  assert.equal(preps.items[0].defaultsRevision, 2);
  assert.equal(preps.items[0].serviceRevision, 5);
  assert.equal(preps.items[0].isAlbum, true);
});
