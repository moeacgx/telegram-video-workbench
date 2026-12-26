import type {ImageRoutes} from './routes';

export type StepKind='source'|'r2_original'|'bunny_upload'|'bunny_ready'|'image'|'site_preflight'|'site_draft'|'download'|'site_ready'|'publish';
export type Recovery='retry'|'reconcile';
export type PublishStep={
  kind:StepKind;subject:string;status:'pending'|'running'|'unknown'|'retry'|'failed'|'succeeded';
  attempts?:number;
  action:'execute'|'reconcile'|'blocked'|'wait'|'skip';reason:string|null;retryAt:string|null;
  originalUnavailable?:boolean;
  canFenceSiteWrite?:boolean;
  evidence?:{site_write_fence?:object;video_id?:string;site_work_id?:string;site_episode_id?:string;
    resource_id?:string;revision?:number}|null;
  recoveryAction:Recovery|null;progress:{offset?:number;uploaded_bytes?:number;size?:number;encode_progress?:number};
};
export type PublishEpisode={id:string;number:number;title:string;assetId:string;originalCacheUrl:string};
type ImageIdentity={directory?:string|null;quality?:number|null;id:string;imageId:string;position:number|null;mode:'r2'|'site';
  role?:'cover'|'shot';name?:string|null;ms?:number|null;episodeId?:string|null;assetId?:string|null;previewUrl?:string|null};
export type PublishImage=ImageIdentity & (
  |{mode:'r2';bucket:string;objectKey:string;url:string;uploadField:null;mayBeVisibleBeforePublication:true}
  |{mode:'site';bucket:null;objectKey:null;url:null;uploadField:'coverFile'|'screenshotFiles';mayBeVisibleBeforePublication:false}
);
export type PlannedImage=PublishImage|(ImageIdentity&{blocker:string;pendingFrame?:boolean});
export type PublishPreviewData={
  kind:'album'|'video';
  note:string;
  permission?:'FREE'|'VIP'|'PAY';
  price?:string|null;
  sourceUpdatedOn?:string|null;
  bunnyLibrary?:string|null;
  bunnyCollectionId?:string|null;
  metadata?:{personIds?:string[];categoryIds?:string[];tagIds?:string[];auxiliary?:Record<string,string[]>};
  publishedAt?:string|null;
  forceNoindex?:boolean;
  coverIndex?:number;
  makePublic?:boolean;
  imageBucket?:string|null;
  imageDomain?:string|null;
};
export type PublishJob={
  site?:string;readonly?:boolean;slot?:string;
  confirmedAt?:string|null;
  preview?:PublishPreviewData;
  workId:string;title:string;version:number;superseded:boolean;published:boolean;canPublish:boolean;
  makePublic?:boolean;
  defaultsRevision:number|null;
  publicApproved:boolean;workUrl:string|null;sourceDateUnsynced:boolean;configurationMissing:string[];contractBlockers:string[];routeBlockers:string[];
  steps:PublishStep[];episodes:PublishEpisode[];images:PublishImage[];
};
type ImageGroup='cover'|'gallery';
export type Preflight={
  serviceRevision:number;
  canQueue:boolean;alreadyQueued:boolean;blockers:string[];images:PlannedImage[];
  preparationBlockers?:string[];
  defaultsRevision:number|null;
  mediaEffects:{privateR2Originals:boolean;bunnyUpload:boolean;publicR2Images:ImageGroup[];siteUploadedImages:ImageGroup[];
    siteDraft:boolean;siteDownloads:boolean;publicRequiresApproval:boolean};
};
export type PublishCapability={site:string|null;enabled:boolean;serviceRevision:number;ready:boolean;configurationMissing:string[];contractBlockers:string[];
  albumReady?:boolean;albumConfigurationMissing?:string[];albumContractBlockers?:string[]};
export type Preparation={version:number;state:'idle'|'active'|'failed'|'submitted';site?:string;makePublic?:boolean;stage?:string;error?:string};
export type PendingPreparation=Preparation&{slot:string;title:string;workId?:string;site?:string;defaultsRevision?:number;serviceRevision?:number;isAlbum?:boolean;waitingFor?:string|null;
  download?:{state:'queued'|'claimed'|'ready'|'failed';downloadedBytes:number;downloadSize:number|null;
    downloadStartedAt:string|null;downloadUpdatedAt:string|null;downloadSpeedBps:number|null}|null};
export const listPreparations=(site:string,signal:AbortSignal)=>
  request<{items:PendingPreparation[]}>(`${prefix}/local-preparations?${new URLSearchParams({frozenSite:site})}`,signal);
export const readPreparation=(id:string,version:number,signal:AbortSignal)=>
  request<Preparation>(`${versionPath(id,version)}/prepare`,signal);
export const submitPreparation=(id:string,version:number,target:PublishCapability,defaultsRevision:number,makePublic:boolean,retry:boolean)=>
  request<Preparation>(`${versionPath(id,version)}/prepare`,undefined,jsonRequest('POST',{
    site:target.site,serviceRevision:target.serviceRevision,defaultsRevision,makePublic,retry,
  }));
export type PublishVersion={workId:string;version:number;title:string;confirmedAt:string;published:boolean;superseded:boolean};
type JobPage={items:PublishJob[];next:string|null};
type HistoryPage={items:PublishVersion[];next:number|null};
type PublicationAction={kind:'confirm';defaultsRevision:number;serviceRevision:number}|{kind:'public'};
export type SharedImageDefaults=ImageRoutes&{defaultsRevision:number};

const prefix='/api/publish';
const workPath=(workId:string)=>`${prefix}/${encodeURIComponent(workId)}`;
const versionPath=(workId:string,version:number)=>`${workPath(workId)}/${version}`;
const jsonRequest=(method:'POST'|'PUT',body:object):RequestInit=>({method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
const validRevision=(value:unknown):value is number=>typeof value==='number'&&Number.isSafeInteger(value)&&value>=0;

async function request<T>(path:string,signal?:AbortSignal,init?:RequestInit,allowMissing=false):Promise<T>{
  const timeout=AbortSignal.timeout(12000);
  let response:Response;
  try{
    response=await fetch(path,{...init,cache:'no-store',signal:signal?AbortSignal.any([signal,timeout]):timeout});
  }catch(error){
    if(signal?.aborted)throw error;
    throw Error('连接发布服务超时或中断，请重试。');
  }
  if(response.status===404&&allowMissing)return null as T;
  const body=await response.json().catch(()=>null);
  if(!response.ok){
    const detail=typeof body?.detail==='string'?body.detail:Array.isArray(body?.detail)
      ?body.detail.map((item:{msg?:string})=>item?.msg).filter(Boolean).join('；'):null;
    throw Error(detail||`发布服务返回 HTTP ${response.status}。`);
  }
  if(!body||typeof body!=='object')throw Error('发布服务未返回有效状态。');
  return body as T;
}

function checkJob(job:PublishJob,workId:string,version?:number){
  if(job.workId!==workId||(version!==undefined&&job.version!==version))throw Error('发布任务与请求的作品或版本不匹配。');
  return job;
}

export function listPublishJobs(after:string|null,signal?:AbortSignal,frozenSite?:string,state?:string){
  const query=new URLSearchParams({limit:'20'});
  if(after)query.set('after',after);
  if(state)query.set('state',state);
  if(frozenSite){query.set('frozenSite',frozenSite);return request<JobPage>(`${prefix}/local-records?${query}`,signal)}
  return request<JobPage>(`${prefix}?${query}`,signal);
}
export const listLocalSites=(signal?:AbortSignal)=>request<{sites:string[]}>(`${prefix}/local-sites`,signal);

export function readPublishCapability(signal?:AbortSignal){
  return request<PublishCapability>(`${prefix}/capability`,signal);
}

async function requestImageDefaults(signal?:AbortSignal,init?:RequestInit){
  const result=await request<SharedImageDefaults>(`${prefix}/image-defaults`,signal,init);
  const validRoute=(route:ImageRoutes['cover']|undefined)=>route&&(route.mode==='site'||route.mode==='r2')&&
    typeof route.path==='string'&&(route.directory==null||route.directory==='work'||route.directory==='custom')&&
    (route.quality===undefined||(Number.isInteger(route.quality)&&route.quality>=1&&route.quality<=100));
  if(!validRevision(result.defaultsRevision)||!validRoute(result.cover)||!validRoute(result.shots)){
    throw Error('发布服务未返回完整的共享图片默认值。');
  }
  return result;
}

export const readImageDefaults=(signal?:AbortSignal)=>requestImageDefaults(signal);
export const saveImageDefaults=(value:SharedImageDefaults,signal?:AbortSignal)=>requestImageDefaults(signal,jsonRequest('PUT',value));

export async function listPublishVersions(workId:string,before:number|null,signal?:AbortSignal,frozenSite?:string){
  const query=new URLSearchParams({limit:'20'});
  if(before!==null)query.set('before',String(before));
  if(frozenSite)query.set('frozenSite',frozenSite);
  const page=await request<HistoryPage>(frozenSite?`${prefix}/local-versions/${encodeURIComponent(workId)}?${query}`:`${workPath(workId)}/versions?${query}`,signal);
  if(!Array.isArray(page.items)||page.items.some(item=>item.workId!==workId||(before!==null&&item.version>=before))
    ||(page.next!==null&&page.next!==page.items.at(-1)?.version)){
    throw Error('服务器返回的发布版本与请求不匹配。');
  }
  return page;
}

export async function readPublishJob(workId:string,version?:number,signal?:AbortSignal,frozenSite?:string){
  const path=frozenSite&&version!==undefined?`${prefix}/local-records/${encodeURIComponent(workId)}/${version}?`+new URLSearchParams({frozenSite}):version===undefined?workPath(workId):versionPath(workId,version);
  const job=await request<PublishJob|null>(path,signal,undefined,version===undefined);
  return job&&checkJob(job,workId,version);
}

export async function readPreflight(workId:string,version:number,signal?:AbortSignal,makePublic=false){
  const query=makePublic===true?'?makePublic=true':'';
  const result=await request<Preflight>(`${versionPath(workId,version)}/preflight${query}`,signal,{method:'POST'});
  const effects=result.mediaEffects;
  const validGroups=(groups:ImageGroup[])=>Array.isArray(groups)&&groups.every(group=>group==='cover'||group==='gallery');
  if(typeof result.canQueue!=='boolean'||typeof result.alreadyQueued!=='boolean'
    ||!validRevision(result.serviceRevision)||(!(result.alreadyQueued&&result.defaultsRevision===null)&&!validRevision(result.defaultsRevision))
    ||!Array.isArray(result.blockers)||!result.blockers.every(reason=>typeof reason==='string')
    ||(result.preparationBlockers!==undefined&&(!Array.isArray(result.preparationBlockers)||!result.preparationBlockers.every(reason=>typeof reason==='string')))
    ||!Array.isArray(result.images)||!result.images.every(validImagePlan)
    ||(result.canQueue&&(!result.images.some(image=>image.id==='cover')||result.images.some(image=>'blocker' in image)))
    ||!effects||typeof effects.privateR2Originals!=='boolean'||typeof effects.bunnyUpload!=='boolean'
    ||typeof effects.siteDraft!=='boolean'||typeof effects.siteDownloads!=='boolean'||typeof effects.publicRequiresApproval!=='boolean'
    ||!validGroups(effects.publicR2Images)||!validGroups(effects.siteUploadedImages)){
    throw Error('发布服务未返回完整的预检结果。');
  }
  return result;
}

function validImagePlan(image:PlannedImage){
  if(!image||typeof image.id!=='string'||typeof image.imageId!=='string'
    ||(image.id==='cover'?image.position!==null:!Number.isInteger(image.position)||Number(image.position)<1)
    ||(image.mode!=='r2'&&image.mode!=='site'))return false;
  if('blocker' in image)return typeof image.blocker==='string'&&!!image.blocker;
  if(image.mode==='r2')return typeof image.bucket==='string'&&!!image.bucket&&typeof image.objectKey==='string'&&!!image.objectKey
    &&isPublicImageUrl(image.url)&&image.uploadField===null&&image.mayBeVisibleBeforePublication===true;
  return image.bucket===null&&image.objectKey===null&&image.url===null&&image.mayBeVisibleBeforePublication===false
    &&image.uploadField===(image.id==='cover'?'coverFile':'screenshotFiles');
}

export function isPublicImageUrl(value:unknown):value is string{
  if(typeof value!=='string')return false;
  try{
    const url=new URL(value);
    return url.protocol==='https:'&&!url.username&&!url.password;
  }catch{return false}
}

export function canConfirmVersion(version:number,dirty:boolean,latest:number|null,preflight:Preflight|null){
  return !dirty&&(latest===null||latest<version)&&preflight?.canQueue===true&&!preflight.alreadyQueued
    &&validRevision(preflight.defaultsRevision)&&validRevision(preflight.serviceRevision)&&preflight.blockers.length===0;
}

export async function submitPublication(workId:string,version:number,action:PublicationAction,signal?:AbortSignal){
  const init=action.kind==='confirm'?jsonRequest('POST',{defaultsRevision:action.defaultsRevision,serviceRevision:action.serviceRevision}):{method:'POST'};
  return checkJob(await request<PublishJob>(`${versionPath(workId,version)}/${action.kind}`,signal,init),workId,version);
}

export function getStepRecovery(step:PublishStep):Recovery|null{
  if(step.status==='unknown'&&step.recoveryAction==='reconcile'&&(step.action==='reconcile'||step.action==='wait'))return 'reconcile';
  if(step.status==='retry'&&step.recoveryAction==='retry'&&(step.action==='execute'||step.action==='wait'))return 'retry';
  if(step.status==='failed'&&step.recoveryAction==='retry')return 'retry';
  return null;
}

export async function requestStepRecovery(job:PublishJob,step:PublishStep,signal?:AbortSignal){
  if(!getStepRecovery(step))throw Error('当前步骤不能恢复。');
  const query=new URLSearchParams({kind:step.kind,subject:step.subject});
  const result=await request<PublishJob>(`${versionPath(job.workId,job.version)}/recover?${query}`,signal,{method:'POST'});
  return checkJob(result,job.workId,job.version);
}

export async function requestSiteWriteFence(job:PublishJob,step:PublishStep,signal?:AbortSignal){
  if(step.status!=='unknown'||step.canFenceSiteWrite!==true||!['site_draft','download','publish'].includes(step.kind)){
    throw Error('当前步骤缺少可关闭站点写入的证据。');
  }
  const query=new URLSearchParams({kind:step.kind,subject:step.subject,fenceSiteWrite:'true'});
  const result=await request<PublishJob>(`${versionPath(job.workId,job.version)}/recover?${query}`,signal,{method:'POST'});
  return checkJob(result,job.workId,job.version);
}

export type ReplaceCoverResult=PublishJob&{coverRequeued?:boolean};

export async function replacePublishedCover(
  workId:string,
  version:number,
  frozenSite:string,
  image:string,
  signal?:AbortSignal,
):Promise<ReplaceCoverResult>{
  const result=await request<ReplaceCoverResult>(
    `${versionPath(workId,version)}/replace-cover`,
    signal,
    jsonRequest('POST',{frozenSite,image}),
  );
  checkJob(result,workId,version);
  return result;
}

export function isSavedSiteDraft(job:PublishJob){
  if(job.makePublic!==undefined){
    return job.makePublic===false&&!job.published
      &&job.steps.some(step=>step.kind==='publish'&&step.status==='succeeded');
  }
  return !job.published && !job.publicApproved
    && job.steps.some(step=>step.kind==='site_ready' && step.status==='succeeded')
    && job.steps.some(step=>step.kind==='publish' && step.status==='pending' && step.attempts===0);
}

export function getJobStatus(job:PublishJob){
  if(job.published)return '已公开';
  if(job.makePublic===false&&job.steps.some(step=>step.kind==='publish'&&step.status==='succeeded'))return '已保存为站点草稿，未公开';
  if(job.steps.some(step=>step.status==='unknown'||step.action==='reconcile'))return '待对账';
  if(job.superseded)return '已由新版本替代';
  if(job.steps.some(step=>step.status==='failed'&&step.kind!=='bunny_ready'))return '发布步骤失败';
  if(job.steps.some(step=>step.status==='failed'))return 'Bunny 处理失败';
  if(job.steps.some(step=>step.status==='retry'))return '等待重试';
  if(job.publicApproved)return '已授权公开，等待回执';
  if(job.makePublic===false)return '等待保存为站点草稿';
  if(job.makePublic===true)return '等待公开发布';
  if(job.steps.some(step=>step.kind==='site_ready'&&step.status==='succeeded'))return '已保存为站点草稿，未公开';
  return '已确认入队';
}
