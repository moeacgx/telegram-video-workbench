import assert from 'node:assert/strict';
import {setImmediate} from 'node:timers/promises';
import {test} from 'node:test';
import {TelegramQrLogin, telegramQrImage} from '../src/telegram-qr-login.ts';

const fakeUrl = 'tg://login?token=offline_mock';
const challenge = 'offline-challenge';
const twoFactor = 'password_required';
const signedIn = {status: 'signed_in', telegramId: '42'};
const expires = (seconds = 30) => new Date(Date.now() + seconds * 1000).toISOString();
const ok = value => Response.json(value);
const fail = (status, headers) => Response.json({detail: 'mock failure'}, {status, headers});
const waiting = (overrides = {}) => ok({status: 'waiting_scan', challenge, qrUrl: fakeUrl, expiresAt: expires(), ...overrides});

function mockLogin(t, ...responses) {
  t.mock.timers.enable({apis: ['Date', 'setTimeout'], now: 1_800_000_000_000});
  const calls = [];
  const saved = [];
  const qr = new TelegramQrLogin(id => saved.push(id));
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.match(path, /^\/api\/telegram\/login\/qr\//);
    assert.equal(options.method, 'POST');
    assert.equal(options.headers.Authorization, undefined);
    assert.equal(options.cache, 'no-store');
    assert.equal(options.redirect, 'error');
    assert.ok(!options.body.includes(fakeUrl));
    const step = path.split('/').at(-1);
    calls.push({step, body: JSON.parse(options.body), signal: options.signal});
    assert.ok(responses.length, `出现额外的 ${step} 请求`);
    return responses.shift()(options.signal);
  });
  const tick = async ms => {
    t.mock.timers.tick(ms);
    await setImmediate();
  };
  return {qr, calls, saved, tick};
}

test('官方格式的模拟连接串在本地编码为带白边的 GIF', t => {
  const fetch = t.mock.method(globalThis, 'fetch', () => assert.fail('编码触发了网络请求'));
  const image = telegramQrImage(fakeUrl);
  assert.match(image, /^data:image\/gif;base64,/);
  const gif = Buffer.from(image.split(',')[1], 'base64');
  assert.equal(gif.toString('ascii', 0, 6), 'GIF87a');
  assert.equal(gif.readUInt16LE(6), 222);
  assert.equal(gif.readUInt16LE(8), 222);
  assert.notEqual(image, telegramQrImage(`${fakeUrl}2`));
  assert.throws(() => telegramQrImage('https://example.invalid/qr'));
  assert.equal(fetch.mock.callCount(), 0);
});

test('扫码轮询只传挑战，成功回调只触发一次', async t => {
  const {qr, calls, saved, tick} = mockLogin(t, waiting, () => ok({status: 'waiting_scan'}), () => ok(signedIn));
  await qr.start();
  assert.match(qr.snapshot().image, /^data:image\/gif/);
  await tick(1500);
  assert.equal(qr.snapshot().phase, 'waiting_scan');
  await tick(1500);
  assert.deepEqual(qr.snapshot(), {phase: 'signed_in', telegramId: '42'});
  await tick(60_000);
  assert.deepEqual(saved, ['42']);
  assert.deepEqual(calls.map(({step, body}) => [step, body]), [
    ['start', {}], ['status', {challenge}], ['status', {challenge}],
  ]);
});

test('刷新串行取消旧挑战，忽略取消后返回的旧状态', async t => {
  let finishStatus;
  const {qr, calls, saved, tick} = mockLogin(t, waiting,
    () => new Promise(resolve => { finishStatus = resolve; }), () => ok({status: 'cancelled'}),
    () => waiting({challenge: 'offline-new-challenge'}), () => ok({status: 'cancelled'}));
  await qr.start();
  await tick(1500);
  assert.ok(await qr.cancel());
  assert.equal(calls[1].signal.aborted, true);
  await qr.start();
  finishStatus(ok(signedIn));
  await setImmediate();
  assert.equal(qr.snapshot().phase, 'waiting_scan');
  assert.deepEqual(saved, []);
  await qr.cancel();
  assert.deepEqual(calls.map(({step, body}) => [step, body]), [
    ['start', {}], ['status', {challenge}], ['cancel', {challenge}], ['start', {}],
    ['cancel', {challenge: 'offline-new-challenge'}],
  ]);
});

test('生成过程中关闭也会取消，服务端已保存时保留成功结果', async t => {
  let finishStart;
  const {qr, calls, saved} = mockLogin(t,
    () => new Promise(resolve => { finishStart = resolve; }), () => ok(signedIn));
  const starting = qr.start();
  const closing = qr.cancel();
  const closingAgain = qr.cancel();
  assert.deepEqual(qr.snapshot(), {phase: 'cancelling'});
  assert.equal(calls.length, 1);
  finishStart(waiting());
  await starting;
  assert.deepEqual(await Promise.all([closing, closingAgain]), [true, true]);
  assert.deepEqual(calls.map(call => call.step), ['start', 'cancel']);
  assert.deepEqual(saved, ['42']);
});

test('开始和两步验证各自遵守 Retry-After，过期二维码立即隐藏', async t => {
  const {qr, calls, saved, tick} = mockLogin(t,
    () => fail(429, {'Retry-After': '4'}), () => waiting({expiresAt: expires(1)}),
    () => ok({status: twoFactor, expiresAt: expires(120)}), () => fail(422),
    () => fail(429, {'Retry-After': '8'}), ...Array.from({length: 5}, (_, index) =>
      () => ok({status: twoFactor, expiresAt: expires(120-(index+1)*1.5)})), () => ok(signedIn));
  await qr.start();
  assert.equal(qr.snapshot().retryAt, Date.now() + 4000);
  await tick(3999);
  await qr.start();
  assert.equal(calls.length, 1);
  await tick(1);
  await qr.start();
  await tick(1000);
  assert.equal(qr.snapshot().phase, twoFactor);
  assert.equal(qr.snapshot().image, undefined);
  await qr.verify('rejected-offline-answer');
  assert.match(qr.snapshot().error, /拒绝/);
  await qr.verify('rate-limited-offline-answer');
  const retryAt = Date.now() + 8000;
  assert.equal(qr.snapshot().retryAt, retryAt);
  await tick(1500);
  assert.equal(qr.snapshot().retryAt, retryAt);
  await qr.verify('ignored-offline-answer');
  assert.equal(calls.length, 6);
  for(let index=0;index<4;index++)await tick(1500);
  await tick(499);
  await qr.verify('ignored-offline-answer');
  assert.equal(calls.filter(call=>call.step==='password').length, 2);
  await tick(1);
  await qr.verify('accepted-offline-answer');
  assert.deepEqual(calls.at(-1).body, {challenge, password: 'accepted-offline-answer'});
  assert.deepEqual(saved, ['42']);
});

test('验证请求中断后查询同一挑战，不重发验证密码', async t => {
  const {qr, calls, saved, tick} = mockLogin(t,
    () => ok({status: twoFactor, challenge, expiresAt: expires()}),
    () => Promise.reject(new TypeError('模拟连接中断')), () => ok(signedIn));
  await qr.start();
  await qr.verify('offline-answer');
  assert.equal(qr.snapshot().phase, 'checking');
  await tick(0);
  assert.deepEqual(calls.map(call => call.step), ['start', 'password', 'status']);
  assert.deepEqual(calls.at(-1).body, {challenge});
  assert.deepEqual(saved, ['42']);
});

test('取消失败时保留当前挑战，退避后重试完成才能开始新扫码', async t => {
  const {qr, calls, tick} = mockLogin(t, waiting,
    () => fail(429, {'Retry-After': '5'}), () => ok({status: 'cancelled'}));
  await qr.start();
  assert.equal(await qr.cancel(), false);
  assert.equal(qr.snapshot().phase, 'cancel_retry');
  assert.equal(qr.snapshot().image, undefined);
  await qr.start();
  assert.equal(await qr.cancel(), false);
  assert.equal(calls.length, 2);
  await tick(5000);
  assert.equal(await qr.cancel(), true);
  assert.deepEqual(calls.map(call => call.step), ['start', 'cancel', 'cancel']);
});

test('取消时令牌失效可重新输入令牌', async t => {
  const {qr, calls} = mockLogin(t, waiting, () => fail(401));
  await qr.start();
  assert.equal(await qr.cancel(), false);
  assert.equal(qr.snapshot().phase, 'failed');
  assert.match(qr.snapshot().error, /后台会话已过期/);
  assert.deepEqual(calls.map(call => call.step), ['start', 'cancel']);
});

test('状态查询在限时结束后停止，服务端过期时可以重新开始', async t => {
  const {qr, calls, tick} = mockLogin(t,
    () => waiting({expiresAt: expires(1)}), () => fail(429, {'Retry-After': '30'}),
    () => fail(409), () => ok({status: 'expired', challenge}));
  await qr.start();
  await tick(1000);
  assert.equal(qr.snapshot().image, undefined);
  assert.equal(qr.snapshot().phase, 'checking');
  await tick(12_000);
  assert.equal(qr.snapshot().phase, 'cancel_retry');
  await tick(60_000);
  assert.deepEqual(calls.map(call => call.step), ['start', 'status']);
  assert.equal(await qr.cancel(), true);
  await qr.start();
  assert.equal(qr.snapshot().phase, 'expired');
});

test('单次状态查询超时后退避，同一时刻只保留一次查询', async t => {
  const {qr, calls, saved, tick} = mockLogin(t, waiting,
    signal => new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason), {once: true})),
    () => ok(signedIn));
  t.mock.method(AbortSignal, 'timeout', ms => {
    const controller = new AbortController();
    setTimeout(() => controller.abort(), ms);
    return controller.signal;
  });
  await qr.start();
  await tick(1500);
  await tick(9999);
  assert.equal(calls[1].signal.aborted, false);
  assert.equal(calls.length, 2);
  await tick(1);
  assert.equal(calls[1].signal.aborted, true);
  await tick(2999);
  assert.equal(calls.length, 2);
  await tick(1);
  assert.deepEqual(calls.map(call => call.step), ['start', 'status', 'status']);
  assert.deepEqual(saved, ['42']);
});

test('第五次错误的 429 结束当前两步验证', async t => {
  const {qr, calls, tick} = mockLogin(t,
    () => ok({status: twoFactor, challenge, expiresAt: expires()}), () => fail(429));
  await qr.start();
  await qr.verify('offline-answer');
  assert.equal(qr.snapshot().phase, 'failed');
  assert.match(qr.snapshot().error, /尝试次数/);
  await tick(60_000);
  assert.equal(calls.length, 2);
});
