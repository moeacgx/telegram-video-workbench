const prefix='/api/telegram';
const maxMessageId=2_147_483_647;
export const listenChangedEvent='wvb-listen-changed';
function announceListenChanged(){if(typeof window!=='undefined')window.dispatchEvent(new Event(listenChangedEvent));}
export function batchUrl(job:IntakeJob){return '#/library?'+new URLSearchParams({batch:job.id,source:job.source})}
export function retryIds(job:IntakeJob){
  if(!['failed','finished'].includes(job.state))return [];
  const missing=new Set(job.results.filter(r=>r.status==='absent').map(r=>r.messageId));
  return job.ids.filter(id=>missing.has(id)&&!job.paused?.includes(id));
}
export type ManagedSource={id:string;account:string;name:string;peer:string;revision:number;topic?:string|null;topicName?:string|null;kind?:string;forum?:boolean};
export type DialogChoice={peer:string;name:string;kind:string;forum:boolean;username?:string;canPost?:boolean;applicationRevision?:number;topics?:{id:string;name:string}[]};
export type ListenMode='inherit'|'on'|'off';
export type ListenProgress={chat:string;topic:number;collectCursor:number;listenCursor:number;listenSeeded:boolean;
  listenInherited?:boolean;
  sourceAccount?:string;
  listenMode:ListenMode;effectiveListen:boolean;groupListen:boolean;listenError:string|null;listenCheckedAt:string|null};
type AccountProfile={account:string;phone:string|null;displayName:string|null;username:string|null};
export function accountLabel(account:string,profiles:AccountProfile[]=[]){
  if(!account)return '未绑定账号';
  const profile=profiles.find(p=>p.account===account);
  const name=profile?.displayName|| (profile?.username?'@'+profile.username:'昵称未读到');
  return `${name} · ${profile?.phone||'手机号未读到'}${!profile?.phone?` · 账号 ${account.replace(/^user:/,'')}`:''}`;
}
export const sourceApi={
  settings:(signal?:AbortSignal)=>request<{accounts:string[];accountProfiles?:AccountProfile[];relay:string|null;relayName?:string}>('/settings',signal),
  list:(signal?:AbortSignal)=>request<ManagedSource[]>('/sources',signal),
  find:(account:string,q:string,signal?:AbortSignal)=>request<DialogChoice[]>('/sources/dialogs?'+new URLSearchParams({account,q}),signal),
  resolve:(account:string,peer:string,relay=false,signal?:AbortSignal)=>request<DialogChoice>('/sources/resolve?'+new URLSearchParams({account,peer,relay:String(relay)}),signal),
  save:(data:Omit<ManagedSource,'id'>&{relay:string;applicationRevision:number})=>request<{id:string}>('/sources',undefined,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}),
  jobs:(source='',topic='',state='')=>{const q=new URLSearchParams();if(source)q.set('source',source);if(topic)q.set('topic',topic);if(state)q.set('state',state);return request<{ids:string[];lastSent:number|null}>('/jobs'+(q.size?'?'+q:''))},
  progress:(source:string,topic:string|undefined,signal?:AbortSignal)=>request<ListenProgress>('/listen/progress?'+new URLSearchParams({source,...(topic?{topic}: {})}),signal),
  chatListen:(source:string,signal?:AbortSignal)=>request<{chat:string;group:ListenProgress;topics:Record<string,ListenProgress>}>('/listen/topics?'+new URLSearchParams({source}),signal),
  listenOverview:(signal?:AbortSignal)=>request<{sources:Record<string,ListenProgress>;chats?:Record<string,{groupListen:boolean;overrides:number}>}>('/listen/overview',signal),
  setGroupListen:async(peer:string,enabled:boolean,account?:string)=>{const value=await request<ListenProgress>('/listen/group',undefined,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({peer,enabled,account})});announceListenChanged();return value},
  setTopicListen:async(peer:string,topic:number,mode:ListenMode,account?:string)=>{const value=await request<ListenProgress>('/listen/topic',undefined,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({peer,topic,mode,account})});announceListenChanged();return value},
  followGroup:async(peer:string,account?:string)=>{const value=await request<{updated:number;group:ListenProgress}>('/listen/follow-group',undefined,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({peer,account})});announceListenChanged();return value},
};

export type RangeFields={first:string;last:string;start:string;end:string};
export type HistoryRange={first?:number;last?:number;start?:string;end?:string};
export type HistoryOrder='asc'|'desc';
export type IntakeScope=HistoryRange&{topic?:number};
type HistoryQuery=HistoryRange&{source:string;topic?:string;order?:HistoryOrder};
type HistoryMedia={kind:'video'|'photo'|'document';file_name:string|null;size_bytes:number|null;duration_ms:number|null;caption:string|null};
export type HistoryItem={messageId:number;date:string;media:HistoryMedia;topicId:number|null;albumGroupId:string|null;albumCaption?:string|null;thumbnailKey?:string;removed?:boolean};
export type HistoryScan={messages:number;videos:number;media?:number;first:number|null;last:number|null;complete:boolean};
type HistoryPage={source:string;topic?:string;binding?:string;items:HistoryItem[];next:number|null;scan?:HistoryScan};

export type IntakeJob={id:string;source:string;ids:number[];state:'queued'|'claimed'|'needs_reconcile'|'failed'|'finished';error:string|null;autoListen?:boolean;
  results:{messageId:number;status:string;receipt:string|null;error:string|null}[];receipts:string[];scope?:IntakeScope|null;paused?:number[];
  binding?:string};
export type RelayCheck={last_message_id:number;checked_at:string|null;next_check_at:string;error:string|null};
export type RelayIssue={chat_id:number;message_id:number;state:string;error:string};
type PrivateGap={id:string;possible_from:string|null;through_at:string;state:'needs_resubmit'};
export type RecoveryStatus={relay:RelayCheck&{pendingEvents:number};relayIssues:RelayIssue[];privateGaps:PrivateGap[];
  privateEvents:{bot_id:number;chat_id:number;message_id:number;state:string;error:string|null}[];
  legacyPrivateReceipts:{dedupe_key:string;state:string;error:string|null}[]};

export class TelegramIntakeError extends Error{
  readonly status:number|null;
  readonly retryAfter:number|null;
  constructor(message:string,status:number|null,retryAfter:number|null=null){
    super(message);
    this.status=status;
    this.retryAfter=retryAfter;
  }
}

function messageId(value:number){return Number.isInteger(value)&&value>=1&&value<=maxMessageId}

function readMessageId(value:string){
  if(!value)return undefined;
  const id=Number(value);
  if(!/^\d+$/.test(value)||!messageId(id))throw Error('请输入 1 至 2147483647 之间的整数消息 ID。');
  return id;
}

function readLocalDate(value:string){
  if(!value)return undefined;
  const match=/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value);
  if(!match)throw Error('请输入有效的本地日期与时间。');
  const [year,month,day,hour,minute]=match.slice(1).map(Number);
  const date=new Date(value);
  if(year<1970||year>2099||date.getFullYear()!==year||date.getMonth()+1!==month||date.getDate()!==day
    ||date.getHours()!==hour||date.getMinutes()!==minute)throw Error('请输入 1970 至 2099 年间有效的本地日期与时间。');
  return date.toISOString();
}

export function historyRange(fields:RangeFields):HistoryRange{
  const first=readMessageId(fields.first),last=readMessageId(fields.last);
  const start=readLocalDate(fields.start),end=readLocalDate(fields.end);
  if(first!==undefined&&last!==undefined&&first>last)throw Error('起始消息 ID 须小于或等于截止消息 ID。');
  if(start&&end&&start>end)throw Error('起始日期须早于或等于截止日期。');
  return {...(first!==undefined?{first}:{}),...(last!==undefined?{last}:{}),...(start?{start}:{}),...(end?{end}:{})};
}

export function scopeQuery(source:string,topic:string,fields:RangeFields,account='',order:HistoryOrder='asc'){
  const query=new URLSearchParams();
  for(const [key,value] of Object.entries({source,topic,...fields,account}))if(value)query.set(key,value);
  if(order==='desc')query.set('order','desc');
  return query;
}
export function restoreScope(query:URLSearchParams){
  const fields={first:query.get('first')??'',last:query.get('last')??'',start:query.get('start')??'',end:query.get('end')??''};
  const order:HistoryOrder=query.get('order')==='desc'?'desc':'asc';
  try{return {fields,range:historyRange(fields),error:'',order}}
  catch(e){return {fields,range:null,error:(e as Error).message,order}}
}
export function topicAvailable(topic:string,forum:boolean,topics:{status:string;stale?:boolean;topics:{id:string}[]}|null){
  return !topic||!!(forum&&topics?.status==='ok'&&!topics.stale&&topics.topics.some(t=>t.id===topic));
}

export function historyCandidates(current:HistoryItem[],incoming:HistoryItem[],topic:string,order:HistoryOrder='desc'){
  const items=new Map(current.map(item=>[item.messageId,item]));
  for(const item of incoming){
    if((item.media.kind==='video'||item.media.kind==='photo')&&(!topic||String(item.topicId)===topic)){
      const previous=items.get(item.messageId);
      items.set(item.messageId,previous?{...previous,...item}:item);
    }
  }
  return [...items.values()].sort((a,b)=>order==='asc'?a.messageId-b.messageId:b.messageId-a.messageId);
}

export function historyGroups(source:string,items:HistoryItem[]){
  const groups=new Map<string,HistoryItem[]>();
  for(const item of items){
    const key=`${source}:${item.topicId??''}:${item.albumGroupId?'album:'+item.albumGroupId:'message:'+item.messageId}`;
    const members=groups.get(key)??[];
    members.push(item);groups.set(key,members);
  }
  return [...groups].map(([key,members])=>{
    members.sort((a,b)=>a.messageId-b.messageId);
    const caption=members.find(item=>item.albumCaption?.trim())?.albumCaption||members.flatMap(item=>(item.media.caption??'').split(/\r?\n/).map(line=>line.trim())).find(Boolean);
    return {key,members,title:caption||members[0].media.file_name||`视频 ${members[0].messageId}`};
  });
}

async function request<T>(path:string,signal?:AbortSignal,init?:RequestInit):Promise<T>{
  signal?.throwIfAborted();
  const timeout=AbortSignal.timeout(32_000);
  let response:Response;
  try{
    response=await fetch(`${prefix}${path}`,{...init,cache:'no-store',redirect:'error',
      signal:signal?AbortSignal.any([signal,timeout]):timeout});
  }catch{
    signal?.throwIfAborted();
    throw new TelegramIntakeError('连接 Telegram 工作台接口超时或中断。',null);
  }
  const body=await response.json().catch(()=>null);
  signal?.throwIfAborted();
  if(!response.ok){
    const detail=typeof body?.detail==='string'?body.detail:Array.isArray(body?.detail)
      ?body.detail.map((entry:{msg?:string})=>entry?.msg).filter(Boolean).join('；'):'';
    const delay=Number(response.headers.get('Retry-After'));
    const retryAfter=Number.isFinite(delay)&&delay>0?delay:null;
    const retry=retryAfter?`（约 ${retryAfter} 秒后可重试）`:'';
    throw new TelegramIntakeError(`${detail||`Telegram 工作台接口返回 HTTP ${response.status}。`}${retry}`,response.status,retryAfter);
  }
  if(!body||typeof body!=='object')throw new TelegramIntakeError('服务器未返回有效结果。',null);
  return body as T;
}

export async function readHistory(query:HistoryQuery,cursor:number|null,signal?:AbortSignal){
  const order:HistoryOrder=query.order??'desc';
  const params=new URLSearchParams({limit:'50'});
  for(const key of ['first','last','start','end'] as const){
    if(query[key]!==undefined)params.set(key,String(query[key]));
  }
  if(order==='asc')params.set('order','asc');
  if(cursor!==null)params.set(order==='asc'?'after':'before',String(cursor));
  if(query.topic)params.set('topic',query.topic);
  const page=await request<HistoryPage>(`/sources/${encodeURIComponent(query.source)}/history?${params}`,signal);
  if(page.source!==query.source||!Array.isArray(page.items))throw Error('服务端返回的历史页与当前来源不符。');
  if(page.items.some(item=>!messageId(item.messageId)||!item.media||
    !['video','photo'].includes(item.media.kind)||
    (item.thumbnailKey!==undefined&&(typeof item.thumbnailKey!=='string'||! /^[\w-]{32}$/.test(item.thumbnailKey)))||
    (item.albumGroupId!==null&&(typeof item.albumGroupId!=='string'||! /^-?\d+$/.test(item.albumGroupId)))))throw Error('历史消息或相册身份无效，请重新读取。');
  if(query.topic&&page.topic!==query.topic)throw Error('服务端未确认所选话题，本页未应用。请重新读取。');
  if(page.binding!==undefined&&!/^[0-9a-f]{64}$/.test(page.binding))throw Error('来源绑定版本无效，请重新读取历史。');
  if(page.next!==null&&(!messageId(page.next)||(cursor!==null&&(order==='asc'?page.next<=cursor:page.next>=cursor))))throw Error('服务器返回了无效的历史游标。');
  if(page.next!==null&&((query.first!==undefined&&page.next<query.first)||(query.last!==undefined&&page.next>query.last)))throw Error('历史游标超出已应用消息范围，请重新读取。');
  return page;
}

function checkJob(job:IntakeJob){
  if(!job.id||!job.source||!Array.isArray(job.ids)||!Array.isArray(job.results)||!Array.isArray(job.receipts)
    ||!['queued','claimed','needs_reconcile','failed','finished'].includes(job.state)){
    throw new TelegramIntakeError('服务器未返回有效的采集任务状态。',null);
  }
  return job;
}

export type RecollectPreview={removed:number[];unknown:number[];proof:string};
export async function previewIntake(source:string,ids:number[],scope:IntakeScope,signal:AbortSignal,binding?:string){
  const result=await request<RecollectPreview>('/jobs/preview',signal,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source,ids,scope,binding})});
  const wanted=new Set(ids),removed=new Set(result.removed);
  if(!Array.isArray(result.removed)||!Array.isArray(result.unknown)||result.removed.some(id=>!wanted.has(id))||
    result.unknown.some(id=>!removed.has(id))||(result.removed.length&&!/^\d{10}:[a-f0-9]{64}$/.test(result.proof)))throw Error('重采预检结果无效，请重新选择。');
  return result.removed.length?result:null;
}

export async function enqueueIntake(source:string,selected:number[],scope?:IntakeScope,proof?:string,binding?:string){
  const ids=[...new Set(selected)].sort((a,b)=>a-b);
  if(!ids.length||ids.some(id=>!messageId(id)))throw Error('请选择至少 1 条有效视频消息。');
  const job=checkJob(await request<IntakeJob>('/jobs',undefined,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source,ids,scope,proof,binding})}));
  if(job.source!==source||job.ids.length!==ids.length||job.ids.some((id,index)=>id!==ids[index])){
    throw new TelegramIntakeError('返回的任务与本次选择不符。',null);
  }
  return job;
}

export async function readIntakeJob(id:string,signal?:AbortSignal){
  const job=checkJob(await request<IntakeJob>(`/jobs/${encodeURIComponent(id)}`,signal));
  if(job.id!==id)throw new TelegramIntakeError('返回的任务编号与请求不符。',null);
  return job;
}

export async function readRecovery(signal?:AbortSignal){
  const data=await request<RecoveryStatus>('/recovery',signal);
  if(!data.relay||!Array.isArray(data.privateGaps)||!Array.isArray(data.privateEvents)||!Array.isArray(data.legacyPrivateReceipts)){
    throw Error('服务器未返回完整的收件补录状态。');
  }
  return {...data,relayIssues:data.relayIssues??[]};
}

export function requestRelayCheck(signal?:AbortSignal){
  return request<RelayCheck>('/recovery/relay',signal,{method:'POST'});
}

export async function acknowledgePrivateGap(id:string,signal?:AbortSignal){
  const result=await request<{state:string}>(`/recovery/private-gaps/${encodeURIComponent(id)}/acknowledge`,signal,{method:'POST'});
  if(result.state!=='acknowledged')throw Error('服务器未确认补录窗口已处理。');
}
