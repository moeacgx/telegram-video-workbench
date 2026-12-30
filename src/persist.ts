import type {Draft,Topic} from './model';
import {draftKey,restore,storageKey} from './model';

/**
 * Two run modes, decided once at startup:
 * - 'local': the offline file:// prototype. Drafts live in this browser's localStorage and the UI says so.
 * - 'server': served by FastAPI. Drafts and images are saved only through the API; a failed request is a
 *   failed save. Browser storage is never used as a silent fallback or reported as a server save.
 */
export type Mode={kind:'local'}|{kind:'server';ok:true}|{kind:'server';ok:false;reason:string};
export type Slot='collection'|`collection:${string}`|`single:${string}`|`album:${string}`;
export type DraftTarget={kind:'single';id:string}|{kind:'collection';id?:string}|{kind:'album';id:string};
export const slotOf=(single:string|null,workId?:string):Slot=>single?`single:${single}`:workId?`collection:${workId}`:'collection';
export function targetForSlot(slot:string|null):DraftTarget|null{
  if(slot==='collection')return {kind:'collection'};
  if(slot&&/^collection:[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(slot))return {kind:'collection',id:slot.slice(11)};
  if(slot&&/^single:[A-Za-z0-9_-]{1,64}$/.test(slot))return {kind:'single',id:slot.slice(7)};
  if(slot&&/^album:[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(slot))return {kind:'album',id:slot.slice(6)};
  return null;
}

/** Offline draft storage keyed by the same slot the server API uses. */
export const slotKey=(slot:string)=>slot==='collection'?storageKey:`${storageKey}:${slot}`;
export function readSlotDraft(slot:string):Draft|null{
  try{return JSON.parse(localStorage.getItem(slotKey(slot))||'null')}catch{return null}
}
export function writeSlotDraft(slot:string,draft:Draft){localStorage.setItem(slotKey(slot),JSON.stringify(draft))}
export function removeSlotDraft(slot:string){localStorage.removeItem(slotKey(slot))}

export class SaveError extends Error{
  constructor(message:string,readonly status:number|null,readonly currentVersion?:number|null,readonly retryAfter?:number|null){super(message)}
}

export async function detectMode():Promise<Mode>{
  if(location.protocol==='file:')return {kind:'local'};
  try{
    const res=await fetch('/api/health',{cache:'no-store'});
    const body=await res.json().catch(()=>null);
    if(body?.mode!=='server'){
      if(import.meta.env.DEV&&(res.ok||res.status===404||res.status===405))return {kind:'local'};
      return {kind:'server',ok:false,reason:`健康检查返回 HTTP ${res.status}`};
    }
    if(res.ok)return {kind:'server',ok:true};
    return {kind:'server',ok:false,reason:body.database==='unavailable'?'数据库不可用':`数据库结构版本 ${body.schema??'未初始化'}，需要 ${body.expectedSchema}`};
  }catch{
    return {kind:'server',ok:false,reason:'无法连接服务器'};
  }
}

async function detail(res:Response){
  const body=await res.json().catch(()=>null);
  const text=typeof body?.detail==='string'?body.detail:Array.isArray(body?.detail)?body.detail.map((d:{msg?:string})=>d.msg).join('；'):'';
  return {text:text||`服务器返回 ${res.status}`,body};
}

async function request(input:string,init?:RequestInit){
  try{return await fetch(input,init)}
  catch{throw new SaveError('无法连接服务器：本次未保存，编辑内容仍在页面中。',null)}
}

/* ---------------- attachments ---------------- */
const uploaded=new Map<string,string>(); // data URL -> /api/attachments/<id>.<ext>

async function sha256Hex(bytes:ArrayBuffer){
  const digest=await crypto.subtle.digest('SHA-256',bytes);
  return [...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');
}
function dataUrlBytes(url:string){
  const m=/^data:(image\/(?:jpeg|png|webp));base64,(.*)$/.exec(url);
  if(!m)throw new SaveError('图片格式无法上传（只支持 JPG、PNG、WebP）。',null);
  const bin=atob(m[2]);const bytes=new Uint8Array(bin.length);
  for(let i=0;i<bin.length;i++)bytes[i]=bin.charCodeAt(i);
  return {type:m[1],bytes};
}
export async function uploadImage(image:string):Promise<string>{
  if(image.startsWith('/api/attachments/'))return image;
  const cached=uploaded.get(image);if(cached)return cached;
  const {type,bytes}=dataUrlBytes(image);
  const sha=await sha256Hex(bytes.buffer as ArrayBuffer);
  const res=await request('/api/attachments',{method:'POST',headers:{'content-type':type,'x-content-sha256':sha},body:bytes});
  if(!res.ok)throw new SaveError(`图片上传失败：${(await detail(res)).text}`,res.status);
  const body=await res.json();
  if(body.sha256!==sha)throw new SaveError('服务器记录的图片校验值与本地不一致，本次未保存。',res.status);
  uploaded.set(image,body.url);
  return body.url;
}

/** Replace every embedded image with an immutable attachment reference. Frame covers reuse the frame's image. */
export async function withAttachments(draft:Draft):Promise<Draft>{
  draft=pruneUnusedPhotos(draft);
  const frames=[];
  for(const f of draft.frames)frames.push({...f,image:f.image?await uploadImage(f.image):''});
  let cover=draft.cover;
  if(cover){
    const source=cover.frameId?frames.find(f=>f.id===cover!.frameId):null;
    cover={...cover,image:source?source.image:(cover.image?await uploadImage(cover.image):'')};
  }
  const photos=[];
  for(const photo of draft.photos??[])photos.push({...photo,image:photo.image?await uploadImage(photo.image):''});
  let autoCover=draft.autoCover;
  if(autoCover&&autoCover.layout!=='split'){
    autoCover={
      ...autoCover,
      ...(autoCover.overlayUrl?{overlayUrl:await uploadImage(autoCover.overlayUrl)}:{}),
      ...(autoCover.underHeroWatermarkUrl?{underHeroWatermarkUrl:await uploadImage(autoCover.underHeroWatermarkUrl)}:{}),
    };
  }
  return {...draft,frames,cover,...(draft.photos?{photos}:{}),...(autoCover!==undefined?{autoCover}:{})};
}

/** 视频草稿只保留被 photo frames 或封面实际引用的 Telegram 图片，避免未使用图片被提交。 */
export function pruneUnusedPhotos(draft:Draft):Draft{
  if(draft.mode==='album')return draft;
  const used=new Set<string>();
  for(const frame of draft.frames??[])if(frame.source==='photo'&&frame.photoId)used.add(frame.photoId);
  if(draft.cover?.photoId)used.add(draft.cover.photoId);
  const photos=(draft.photos??[]).filter(photo=>used.has(photo.id));
  if(!draft.photos||photos.length===draft.photos.length)return draft;
  return {...draft,photos};
}

/* ---------------- Telegram photo originals ---------------- */
export type PhotoOriginal={id:string;attachmentId:string;assetId:string;url:string;sha256:string;size:number;mediaType:string};
export async function fetchPhotoOriginal(assetId:string):Promise<PhotoOriginal>{
  let res:Response;
  try{
    res=await fetch(`/api/assets/${encodeURIComponent(assetId)}/photo`,{method:'POST',cache:'no-store'});
  }catch{
    throw new SaveError('无法连接服务器，请稍后重试。',null);
  }
  if(!res.ok){
    const raw=res.headers.get('retry-after'),seconds=raw&&/^\d+$/.test(raw.trim())?Number(raw.trim()):null;
    throw new SaveError((await detail(res)).text,res.status,undefined,seconds);
  }
  const body=await res.json().catch(()=>null);
  if(!body||typeof body.id!=='string'||typeof body.url!=='string'||!body.url.startsWith('/api/attachments/')){
    throw new SaveError('服务器返回的图片原图信息不完整。',res.status);
  }
  return body as PhotoOriginal;
}

/* ---------------- drafts ---------------- */
export type Saved={draft:Draft;version:number;savedAt:string};
const normalizeDraft=(draft:Draft):Draft=>({...draft,episodes:draft.episodes??[],frames:draft.frames??[],photos:draft.photos??[]});

export async function loadServerDraft(slot:Slot):Promise<Saved|null>{
  const res=await request(`/api/drafts/${encodeURIComponent(slot)}`,{cache:'no-store'});
  if(res.status===404)return null;
  if(!res.ok)throw new SaveError(`读取服务器草稿失败：${(await detail(res)).text}`,res.status);
  const body=await res.json();
  return {draft:normalizeDraft(body.draft),version:body.version,savedAt:body.savedAt};
}

export async function listServerDrafts():Promise<Map<string,{version:number;title:string}>>{
  const res=await request('/api/drafts',{cache:'no-store'});
  if(!res.ok)throw new SaveError(`读取服务器草稿列表失败：${(await detail(res)).text}`,res.status);
  const body=await res.json();
  return new Map((body.drafts as {slot:string;version:number;title?:string}[]).map(d=>[d.slot,{version:d.version,title:d.title??''}]));
}

export async function saveServerDraft(slot:Slot,draft:Draft,baseVersion:number|null):Promise<Saved>{
  const payload=await withAttachments(draft);
  const res=await request(`/api/drafts/${encodeURIComponent(slot)}`,{
    method:'PUT',headers:{'content-type':'application/json'},
    body:JSON.stringify({baseVersion,draft:payload}),
  });
  if(!res.ok){
    const {text,body}=await detail(res);
    throw new SaveError(`保存失败：${text}`,res.status,body?.currentVersion);
  }
  const body=await res.json();
  return {draft:normalizeDraft(body.draft),version:body.version,savedAt:body.savedAt};
}

export async function deleteServerDraft(slot:Slot,draftId:string,version:number):Promise<void>{
  const params=new URLSearchParams({draftId,version:String(version)});
  const res=await request(`/api/drafts/${encodeURIComponent(slot)}?${params}`,{method:'DELETE'});
  if(res.status===404)return;
  if(!res.ok)throw new SaveError(`删除草稿失败：${(await detail(res)).text}`,res.status);
}

/* ---------------- sources & forum topics ---------------- */
/** What the server lets the client know about a source: identity and whether topics can be read. */
export type ServerSource={id:string;kind:'channel'|'group';name:string;topics:'forum'|'none';account:'ready'|'missing';topicId?:string|null;topicName?:string|null;peer?:string};
/**
 * The server answers with a typed status for every outcome. An empty group, a group without an
 * authorized account, a lost permission and a transient failure are four different things and the
 * UI must be able to tell them apart; a permission error is never turned into an empty list here.
 */
export type TopicFetchStatus='ok'|'empty'|'no_account'|'no_permission'|'rate_limited'|'error';
export type TopicFetch={status:TopicFetchStatus;topics:Topic[];message:string;stale:boolean;retryAfter?:number};

export async function listSources():Promise<ServerSource[]>{
  const res=await request('/api/sources',{cache:'no-store'});
  if(!res.ok)throw new SaveError(`读取来源配置失败：${(await detail(res)).text}`,res.status);
  const body=await res.json();
  if(!Array.isArray(body.sources))throw new SaveError('服务器未返回有效的授权来源列表。',res.status);
  return body.sources.map((s:ServerSource)=>({id:String(s.id),kind:s.kind,name:String(s.name),topics:s.topics,
    account:s.account,topicId:s.topicId??null,topicName:s.topicName??null,peer:s.peer}));
}

export async function loadServerTopics(sourceId:string,refresh=false,signal?:AbortSignal):Promise<TopicFetch>{
  const path=`/api/sources/${encodeURIComponent(sourceId)}/topics${refresh?'?refresh=true':''}`;
  const timeout=AbortSignal.timeout(32_000);
  const res=await fetch(path,{cache:'no-store',signal:signal?AbortSignal.any([signal,timeout]):timeout})
    .catch(()=>{throw new SaveError('连接服务器超时或中断，暂时无法读取话题。',null)});
  // Error statuses carry a typed body too, so read it before deciding anything from res.ok.
  const body=await res.json().catch(()=>null);
  if(!body||typeof body.status!=='string')throw new SaveError(
    typeof body?.detail==='string'?body.detail:`读取话题失败（HTTP ${res.status}）。`,res.status);
  if(body.sourceId!==sourceId||!Array.isArray(body.topics))throw new SaveError('服务器返回的话题列表与当前来源不符。',res.status);
  const topics=body.topics.map((t:{id:string|number;groupId:string|number;name:string;pinned?:boolean})=>({
    id:String(t.id),groupId:String(t.groupId),name:String(t.name),pinned:!!t.pinned}));
  return {status:body.status,topics,message:String(body.message??''),stale:!!body.stale,
    ...(typeof body.retryAfter==='number'?{retryAfter:body.retryAfter}:{})};
}

/* ---------------- registered assets (formal mode) ---------------- */
/** One asset the server registered from intake. Nothing here is a sample: no bundled clip stands in for it. */
export type ServerAsset={
  cacheState?:'ready'|'missing'|'queued'|'claimed'|'failed'|'unavailable';
  id:string;origin:'source'|'bot_dm'|'relay'|'merged';title:string;
  titleSync?:import('./asset-title-state').AssetTitleSync|null;
  sourceId:string|null;sourceName:string|null;sourceKind:'channel'|'group'|null;groupId:string|null;topicId:string|null;
  topicName:string|null;messageId:number|null;
  album:{groupId:string;index:number;size:number|null;key?:string|null}|null;
  media:{kind:string;fileName:string|null;sizeBytes:number|null;durationMs:number|null;caption:string|null};
  receivedAt:string|null;
  delivery:{status:string;lane:string;relay:{chatId:string;messageId:number}|null}|null;
};
export type AssetFilter={dimension:'all'|'channel'|'group';source?:string;topic?:string;batch?:string;q?:string;received?:string};
export type LibraryCounts={active:number};
/** The session may expire while the editor is open. */
export type AssetPage={status:'ok';items:ServerAsset[];next:string|null;counts?:LibraryCounts}
  |{status:'auth_required'|'auth_not_configured'|'error';message:string};

const authState=(res:Response)=>res.headers.get('x-wvb-auth')==='not_configured'?'auth_not_configured' as const:'auth_required' as const;

// 旧草稿可能引用其他分页里的素材。分批补读，读不到的分集保留未知时长。
export async function loadDraftAssets(ids:string[],signal:AbortSignal){
  const items:ServerAsset[]=[];
  const batchSize=6;
  for(let start=0;start<ids.length&&!signal.aborted;start+=batchSize){
    const batch=ids.slice(start,start+batchSize);
    await Promise.allSettled(batch.map(async id=>{
      const res=await fetch('/api/assets/'+encodeURIComponent(id),{cache:'no-store',signal});
      if(!res.ok)return;
      const item:ServerAsset=await res.json();
      if(item?.id===id&&item.media)items.push(item);
    }));
  }
  return items;
}

export async function listAssets(filter:AssetFilter,cursor:string|null=null,signal?:AbortSignal):Promise<AssetPage>{
  const q=new URLSearchParams({dimension:filter.dimension,limit:'60',keepAlbums:'true'});
  if(filter.source)q.set('source',filter.source);
  if(filter.topic)q.set('topic',filter.topic);
  if(filter.batch)q.set('batch',filter.batch);
  if(filter.q)q.set('q',filter.q);
  if(filter.received)q.set('received',filter.received);
  if(cursor)q.set('cursor',cursor);
  let res:Response;
  try{res=await fetch(`/api/assets?${q}`,{cache:'no-store',signal})}
  catch{return {status:'error',message:'无法连接服务器，素材列表没有读到。'}}
  if(res.status===401)return {status:authState(res),message:(await detail(res)).text};
  if(!res.ok)return {status:'error',message:`读取素材失败：${(await detail(res)).text}`};
  const body=await res.json().catch(()=>null);
  if(!Array.isArray(body?.items))return {status:'error',message:'服务器未返回有效的素材列表。'};
  return {status:'ok',items:body.items as ServerAsset[],next:body.next??null,counts:body.counts};
}

/** What actually feeds the grid and the player right now, so the UI can say "未接入" instead of guessing. */
export type IntakeStatus={store:'postgres'|'memory';sources:{configured:number;channels:number;groups:number;withAccount:number;allowCopy:number};
  transports:{source:string;bot:string;topics:string};workerLastSeenAt?:Partial<Record<'source'|'bot',string>>;
  preview:string;auth:'configured'|'not_configured'};
export async function readIntakeStatus():Promise<IntakeStatus>{
  const res=await request('/api/intake/status',{cache:'no-store'});
  if(!res.ok)throw new SaveError(`读取收片状态失败：${(await detail(res)).text}`,res.status);
  return res.json();
}

/* ---------------- offline prototype ---------------- */
export function saveLocalDraft(single:string|null,draft:Draft){localStorage.setItem(draftKey(single),JSON.stringify(draft))}
export {restore as loadLocalDraft};
