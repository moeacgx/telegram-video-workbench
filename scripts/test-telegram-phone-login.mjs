import assert from 'node:assert/strict';
import {test} from 'node:test';
import {setImmediate} from 'node:timers/promises';
import {TelegramPhoneLogin,readLoginStatus,loginError} from '../src/telegram-phone-login.ts';

const ok=value=>Response.json(value);
test('service state distinguishes disabled, missing, forbidden and expired admin',async t=>{
  const responses=[ok({status:'disabled',missing:[],accounts:[]}),ok({status:'missing_config',missing:['application'],accounts:[]}),
    new Response('',{status:403}),new Response('',{status:401})];
  t.mock.method(globalThis,'fetch',async()=>responses.shift());
  assert.equal((await readLoginStatus()).status,'disabled');
  assert.equal((await readLoginStatus()).status,'missing_config');
  await assert.rejects(readLoginStatus(),/权限不足/);
  await assert.rejects(readLoginStatus(),/后台会话已过期/);
  assert.match(loginError(503),/配置/);
});
test('phone obeys successful resend wait and 429 before another request',async t=>{
  t.mock.timers.enable({apis:['Date'],now:1800000000000});
  const calls=[];
  const responses=[Response.json({status:'code_required',challenge:'offline'},{headers:{'Retry-After':'8'}}),
    Response.json({}, {status:429,headers:{'Retry-After':'20'}}),ok({status:'code_required',challenge:'next'})];
  t.mock.method(globalThis,'fetch',async(path,init)=>{calls.push(path);assert.equal(init.headers.Authorization,undefined);return responses.shift()});
  const phone=new TelegramPhoneLogin(()=>{});
  await phone.send('+10000000000');
  await phone.resend('+10000000000');
  assert.equal(calls.length,1);
  t.mock.timers.tick(8000);
  await phone.resend('+10000000000');
  assert.equal(phone.snapshot().phase,'send');
  assert.equal(phone.snapshot().retryAt,Date.now()+20000);
  await phone.send('+10000000000');
  assert.equal(calls.length,2);
  t.mock.timers.tick(20000);
  await phone.send('+10000000000');
  assert.equal(phone.snapshot().phase,'code');
});
test('closing during send discards late result and cancellation is awaited before retry',async t=>{
  let finish;
  const calls=[],saved=[];
  t.mock.method(globalThis,'fetch',async(path)=>{
    calls.push(path);
    if(calls.length===1)return new Promise(resolve=>{finish=resolve});
    return ok({status:'cancelled'});
  });
  const phone=new TelegramPhoneLogin(id=>saved.push(id));
  const send=phone.send('+10000000000');
  await phone.cancel();
  finish(ok({status:'signed_in',telegramId:'7'}));
  await send;
  assert.equal(phone.snapshot().phase,'send');
  assert.deepEqual(saved,[]);
  assert.match(calls[1],/cancel$/);
});
test('phone two factor success preserves result and invokes refresh once',async t=>{
  const responses=[ok({status:'code_required',challenge:'offline'}),ok({status:'password_required',challenge:'offline'}),ok({status:'signed_in',telegramId:'7'})];
  const saved=[];
  t.mock.method(globalThis,'fetch',async()=>responses.shift());
  const phone=new TelegramPhoneLogin(id=>saved.push(id));
  await phone.send('+10000000000');
  await phone.verify('12345');
  assert.equal(phone.snapshot().phase,'password');
  await phone.verify('offline-answer');
  assert.equal(phone.snapshot().telegramId,'7');
  await phone.cancel();
  assert.equal(phone.snapshot().phase,'signed_in');
  assert.deepEqual(saved,['7']);
});
