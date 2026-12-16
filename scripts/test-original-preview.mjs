import assert from 'node:assert/strict';
import {setImmediate} from 'node:timers/promises';
import {test} from 'node:test';
import {observeOriginalCache,observeOriginalPreview,videoFailureAction} from '../src/original-preview.ts';

const missing = () => Response.json({detail: '原片还没有缓存。'}, {
  status: 503, headers: {'X-WVB-Preview-State': 'original-missing'},
});
const cached = () => new Response(null, {status: 206});
const job = (state, error = null) => Response.json({state, error});

test('已有原片直接播放，登录失败保留服务端原因', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async path => path.endsWith('/original-cache') ? job('ready') : cached());
  const states = [];
  const {signal} = new AbortController();
  await observeOriginalPreview('a', 'read', signal, state => states.push(state));
  assert.deepEqual(states.map(state => state.kind), ['cached']);
  assert.equal(fetch.mock.callCount(), 2);
  assert.equal(fetch.mock.calls[0].arguments[0], '/api/assets/a/preview');
  assert.equal(fetch.mock.calls[0].arguments[1].headers.Range, 'bytes=0-0');

  fetch.mock.mockImplementation(async () => Response.json({detail: '请先登录。'}, {status: 401}));
  await observeOriginalPreview('a', 'read', signal, state => states.push(state));
  assert.deepEqual(states.at(-1), {kind: 'error', message: '请先登录。'});
});

test('读取保留原片失败原因，恢复后轮询同一素材直到已缓存', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const calls = [];
  const responses = [missing(), job('failed', '中转读取失败。'), job('queued'), job('claimed'), job('ready'), cached()];
  t.mock.method(globalThis, 'fetch', async (path, {method = 'GET'}) => {
    calls.push([path, method]);
    return responses.shift();
  });
  const {signal} = new AbortController();
  const states = [];
  const update = state => states.push(state);
  await observeOriginalPreview('a', 'read', signal, update);
  assert.deepEqual(states, [{kind: 'failed', message: '中转读取失败。'}]);

  const recovery = observeOriginalPreview('a', 'recover', signal, update);
  await setImmediate();
  assert.equal(states.at(-1).kind, 'queued');
  t.mock.timers.runAll();
  await setImmediate();
  assert.equal(states.at(-1).kind, 'claimed');
  t.mock.timers.runAll();
  await recovery;
  assert.equal(states.at(-1).kind, 'cached');
  assert.deepEqual(calls, [
    ['/api/assets/a/preview', 'GET'], ['/api/assets/a/original-cache', 'GET'],
    ['/api/assets/a/original-cache', 'POST'], ['/api/assets/a/original-cache', 'GET'],
    ['/api/assets/a/original-cache', 'GET'], ['/api/assets/a/preview', 'GET'],
  ]);
});

test('关闭后的迟到恢复结果与重新打开的素材隔离', async t => {
  let finishOld;
  t.mock.method(globalThis, 'fetch', async (path, {method}) => {
    if (method === 'POST') return new Promise(resolve => { finishOld = resolve; });
    return path === '/api/assets/b/preview' ? missing() : job('missing');
  });
  const old = new AbortController();
  const states = [];
  const update = state => states.push(state.kind);
  const pending = observeOriginalPreview('a', 'recover', old.signal, update);
  old.abort();
  await observeOriginalPreview('b', 'read', new AbortController().signal, update);
  finishOld(job('ready'));
  await pending;
  assert.deepEqual(states, ['missing']);
});

test('播放失败时重新核对缓存，文件仍存在时保留手动截帧所需的状态', async t => {
  const responses = [cached(), job('ready'), missing(), job('missing')];
  t.mock.method(globalThis, 'fetch', async () => responses.shift());
  const {signal} = new AbortController();
  const states = [];
  const update = state => states.push(state.kind);
  await observeOriginalPreview('a', 'playback-error', signal, update);
  await observeOriginalPreview('a', 'playback-error', signal, update);
  assert.deepEqual(states, ['playback-error', 'missing']);
});

test('远程 Range 成功时可播放，缓存未就绪或不可核验均不标为已缓存', async t => {
  const responses = [cached(), job('missing'), cached(), job('queued'), cached(), new Response(null,{status:503})];
  t.mock.method(globalThis, 'fetch', async () => responses.shift());
  const {signal} = new AbortController();
  const states = [];
  const update = state => states.push(state);
  await observeOriginalPreview('a', 'read', signal, update);
  await observeOriginalPreview('a', 'playback-error', signal, update);
  await observeOriginalPreview('a', 'read', signal, update);
  assert.deepEqual(states.map(state => [state.kind,state.canRecover]), [
    ['streamable',true],['stream-playback-error',false],['streamable',false],
  ]);
});

test('发布任务只查询原片缓存接口，保留原片未就绪和恢复后的状态', async t => {
  const responses = [job('missing'), job('ready')];
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (path, {method}) => {
    calls.push([path, method]);
    return responses.shift();
  });
  const {signal} = new AbortController();
  const states = [];
  const update = state => states.push(state.kind);
  await observeOriginalCache('a', 'read', signal, update);
  await observeOriginalCache('a', 'recover', signal, update);
  assert.deepEqual(states, ['missing', 'cached']);
  assert.deepEqual(calls, [['/api/assets/a/original-cache', 'GET'], ['/api/assets/a/original-cache', 'POST']]);
});

test('正式素材与发布页均显示同长度损坏并允许通过缓存接口恢复', async t => {
  const detail = '原片内容与核验摘要不符，请先恢复原片。';
  const responses = [Response.json({detail}, {status:409, headers:{'X-WVB-Preview-State':'original-corrupt'}}),
    job('corrupt', detail), job('ready'), cached(), job('ready')];
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (path, {method = 'GET'}) => {
    calls.push([path, method]);
    return responses.shift();
  });
  const {signal} = new AbortController();
  const states = [];
  const update = state => states.push(state);
  await observeOriginalPreview('a', 'read', signal, update);
  await observeOriginalCache('a', 'read', signal, update);
  await observeOriginalPreview('a', 'recover', signal, update);
  await observeOriginalCache('a', 'recover', signal, update);
  assert.deepEqual(states, [{kind:'corrupt',message:detail},{kind:'corrupt',message:detail},{kind:'cached'},{kind:'cached'}]);
  assert.deepEqual(calls,[['/api/assets/a/preview','GET'],['/api/assets/a/original-cache','GET'],
    ['/api/assets/a/original-cache','POST'],['/api/assets/a/preview','GET'],['/api/assets/a/original-cache','POST']]);
});

test('原片解码失败后后台准备代理，按原片时长返回可播放状态', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const calls = [];
  const states = [];
  const responses = [
    Response.json({state:'preparing',originalCached:true},{status:202}),
    Response.json({state:'ready',originalCached:true,durationMs:2450}),
  ];
  t.mock.method(globalThis,'fetch',async (path,{method})=>{
    calls.push([path,method]);
    return responses.shift();
  });
  const pending = observeOriginalPreview('a','compatibility',new AbortController().signal,state=>states.push(state));
  await setImmediate();
  assert.equal(states.at(-1).kind,'compatibility-preparing');
  t.mock.timers.runAll();
  await pending;
  assert.deepEqual(states.at(-1),{kind:'compatibility-ready',originalCached:true,durationMs:2450});
  assert.deepEqual(calls,[['/api/assets/a/preview/compatibility','POST'],['/api/assets/a/preview/compatibility','GET']]);
});

test('远程容器不兼容时允许先缓存原片，再自动准备兼容预览', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const calls = [];
  const states = [];
  const responses = [
    new Response(null,{status:415}),
    Response.json({state:'original-missing',originalCached:false}),
    job('queued'), job('ready'),
    Response.json({state:'ready',originalCached:true,durationMs:1000}),
  ];
  t.mock.method(globalThis,'fetch',async (path,{method='GET'})=>{
    calls.push([path,method]);
    return responses.shift();
  });
  const {signal}=new AbortController();
  const update=state=>states.push(state.kind);
  await observeOriginalPreview('a','read',signal,update);
  const pending=observeOriginalPreview('a','recover-compatibility',signal,update);
  await setImmediate();
  t.mock.timers.runAll();
  await pending;
  assert.deepEqual(states,['compatibility-needs-original','compatibility-cache-pending','compatibility-ready']);
  assert.deepEqual(calls,[
    ['/api/assets/a/preview','GET'], ['/api/assets/a/preview/compatibility','POST'],
    ['/api/assets/a/original-cache','POST'], ['/api/assets/a/original-cache','GET'],
    ['/api/assets/a/preview/compatibility','POST'],
  ]);
});

test('媒体网络错误可重试直放，解码或格式错误才准备兼容预览', () => {
  assert.deepEqual([1,2,3,4,undefined].map(videoFailureAction),[
    'playback-error','playback-error','compatibility','compatibility','playback-error',
  ]);
});
