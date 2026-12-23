import assert from 'node:assert/strict';
import {test} from 'node:test';
import {
  acknowledgePrivateGap,enqueueIntake,historyCandidates,historyRange,readHistory,
  readIntakeJob,readRecovery,requestRelayCheck,
} from '../src/telegram-intake-api.ts';

const blank={first:'',last:'',start:'',end:''};
const media={kind:'video',file_name:'样片.mp4',size_bytes:123,duration_ms:800,caption:null};
const item=(messageId,topicId,kind='video')=>({messageId,topicId,date:'2026-12-12T00:00:00Z',media:{...media,kind},albumGroupId:'9223372036854775807'});

test('消息号、日期边界和带时区的上送值',()=>{
  assert.deepEqual(historyRange(blank),{});
  assert.deepEqual(historyRange({...blank,first:'2',last:'2147483647'}),{first:2,last:2147483647});
  const local='2026-12-12T13:45';
  assert.equal(historyRange({...blank,start:local}).start,new Date(local).toISOString());
  for(const range of [{first:'0'},{first:'1e2'},{last:'2147483648'},{first:'7',last:'6'},
    {start:'2099-02-30T12:00'},{end:'2100-01-01T12:00'},{start:'2026-12-13T12:00',end:local}]){
    assert.throws(()=>historyRange({...blank,...range}));
  }
});

test('空页继续使用服务端游标，话题与文档在浏览器筛选，相册成员逐条去重',async t=>{
  const response=[{source:'群/a',items:[],next:80},{source:'群/a',items:[item(79,4),item(78,8),item(77,4,'document'),item(76,4)],next:76}];
  const fetch=t.mock.method(globalThis,'fetch',async ()=>Response.json(response.shift()));
  const query={source:'群/a',first:2,last:90,topic:'4'};
  const page=await readHistory(query,null);
  assert.deepEqual(page.items,[]);
  const older=await readHistory(query,page.next);
  assert.deepEqual(fetch.mock.calls.map(call=>call.arguments[0]),[
    '/api/telegram/sources/%E7%BE%A4%2Fa/history?limit=50&first=2&last=90',
    '/api/telegram/sources/%E7%BE%A4%2Fa/history?limit=50&first=2&last=90&before=80',
  ]);
  assert.deepEqual(historyCandidates([item(79,4)],older.items,query.topic).map(value=>value.messageId),[79,76]);
  assert.deepEqual(historyCandidates([item(79,4)],older.items,query.topic,'asc').map(value=>value.messageId),[76,79]);
  assert.equal(older.items[0].albumGroupId,'9223372036854775807');
});

test('升序读取历史使用 order=asc 和 after 游标并校验递增',async t=>{
  const response=[{source:'s',items:[item(10,null)],next:10},{source:'s',items:[item(15,null)],next:null}];
  const fetch=t.mock.method(globalThis,'fetch',async ()=>Response.json(response.shift()));
  const first=await readHistory({source:'s',order:'asc',first:5,last:20},null);
  assert.deepEqual(first.items.map(v=>v.messageId),[10]);
  const second=await readHistory({source:'s',order:'asc',first:5,last:20},first.next);
  assert.deepEqual(second.items.map(v=>v.messageId),[15]);
  assert.deepEqual(fetch.mock.calls.map(call=>call.arguments[0]),[
    '/api/telegram/sources/s/history?limit=50&first=5&last=20&order=asc',
    '/api/telegram/sources/s/history?limit=50&first=5&last=20&order=asc&after=10',
  ]);
  fetch.mock.mockImplementation(async ()=>Response.json({source:'s',items:[],next:10}));
  await assert.rejects(readHistory({source:'s',order:'asc'},10),/游标/);
});

test('迟到且已取消的查询、错来源、死游标、权限和限流都不会当作空页',async t=>{
  let resolve;
  const fetch=t.mock.method(globalThis,'fetch',async ()=>new Promise(done=>{resolve=done}));
  const old=new AbortController();
  const pending=readHistory({source:'old'},null,old.signal);
  old.abort();
  resolve(Response.json({source:'old',items:[item(7,1)],next:null}));
  await assert.rejects(pending,{name:'AbortError'});
  fetch.mock.mockImplementation(async ()=>Response.json({source:'old',items:[],next:null}));
  await assert.rejects(readHistory({source:'new'},null),/来源/);
  fetch.mock.mockImplementation(async ()=>Response.json({source:'new',items:[],next:6}));
  await assert.rejects(readHistory({source:'new'},6),/游标/);
  fetch.mock.mockImplementation(async ()=>Response.json({detail:'账号无权读取。'},{status:403}));
  await assert.rejects(readHistory({source:'new'},null),/账号无权读取/);
  fetch.mock.mockImplementation(async ()=>Response.json({detail:'读取历史被限流。'},{status:429,headers:{'Retry-After':'12'}}));
  await assert.rejects(readHistory({source:'new'},null),/12 秒/);
});

test('采集提交仅含明确选中的消息，完成任务仍保留逐条失败',async t=>{
  const initial={id:'job-1',source:'group',ids:[12,88],state:'queued',results:[],receipts:[],error:null};
  const results=[{messageId:12,status:'sent',receipt:'receipt-1',error:null},
    {messageId:88,status:'content_protected',receipt:null,error:'受保护'}];
  const selected=Array.from({length:101},(_,i)=>i+1);
  const large={...initial,id:'job-2',ids:selected};
  const response=[initial,{...initial,state:'needs_reconcile'},{...initial,state:'finished',results,receipts:['receipt-1']},large];
  const fetch=t.mock.method(globalThis,'fetch',async ()=>Response.json(response.shift()));
  assert.equal((await enqueueIntake('group',[88,12,88])).state,'queued');
  assert.deepEqual(JSON.parse(fetch.mock.calls[0].arguments[1].body),{source:'group',ids:[12,88]});
  assert.equal((await readIntakeJob('job-1')).state,'needs_reconcile');
  assert.deepEqual((await readIntakeJob('job-1')).results,results);
  assert.equal((await enqueueIntake('group',[...selected].reverse())).state,'queued');
  assert.deepEqual(JSON.parse(fetch.mock.calls[3].arguments[1].body),{source:'group',ids:selected});
  await assert.rejects(enqueueIntake('group',[]),/至少 1 条/);
  assert.equal(fetch.mock.callCount(),4);
});

test('收件仅在显式请求后安排中转核对或确认补投',async t=>{
  const relay={last_message_id:12,checked_at:null,next_check_at:'2026-12-12T00:00:00Z',error:null};
  const recovery={relay:{...relay,pendingEvents:2},relayIssues:[],privateGaps:[{id:'gap-1',possible_from:null,through_at:relay.next_check_at,state:'needs_resubmit'}],
    privateEvents:[{chat_id:22,bot_id:10,message_id:8,state:'needs_resubmit',error:null}],
    legacyPrivateReceipts:[{dedupe_key:'bot:10:22:3',state:'needs_reconcile',error:null}]};
  const response=[recovery,relay,{state:'acknowledged'}];
  const fetch=t.mock.method(globalThis,'fetch',async ()=>Response.json(response.shift()));
  assert.deepEqual(await readRecovery(),recovery);
  assert.deepEqual(await requestRelayCheck(),relay);
  await acknowledgePrivateGap('gap-1');
  assert.deepEqual(fetch.mock.calls.map(({arguments:[path,init]})=>[path,init.method??'GET']),[
    ['/api/telegram/recovery','GET'],['/api/telegram/recovery/relay','POST'],
    ['/api/telegram/recovery/private-gaps/gap-1/acknowledge','POST'],
  ]);
});
