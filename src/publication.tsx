import {useEffect,useMemo,useRef,useState} from 'react';
import {Eye,ImagePlus,Sparkles} from 'lucide-react';
import type {Draft,Frame} from './model';
import {originalCachePath,observeOriginalCache,type CacheState} from './original-cache';
import {canConfirmVersion,getJobStatus,getStepRecovery,isPublicImageUrl,isSavedSiteDraft,listPublishJobs,listLocalSites,
  readPreflight,readPublishCapability,readPublishJob,replacePublishedCover,requestSiteWriteFence,requestStepRecovery,submitPreparation,submitPublication} from './publication-api';
import type {PlannedImage,Preflight,PublishCapability,PublishEpisode,PublishImage,PublishJob,PublishStep,StepKind} from './publication-api';
import {Button,Modal} from './ui';
import {useSyncExternalStore} from 'react';
import {publicationSelection,resolveRoute,subscribeRoute,writeRoute} from './app-routes';
import {listPreparations,type PendingPreparation} from './publication-api';
import {PreparationError,PublishedRecordPreview} from './submission-preview';
import {buildCoverVariables} from './cover-maker';
import {CoverMakerModal} from './cover-maker-modal';

const stepNames:Record<StepKind,string>={source:'核验素材',r2_original:'R2 原片',bunny_upload:'Bunny 上传',bunny_ready:'Bunny 播放',
  image:'图片核验',site_preflight:'站点来源核对',site_draft:'站点草稿与图片',download:'下载登记',
  site_ready:'站点就绪核验',publish:'最终公开'};
const reasons:Record<string,string>={
  'required receipts are incomplete':'等待前置回执',
  'site download registration capability not enabled':'待确认站点分集下载登记合同',
  'operator approval is required':'等待操作员确认公开',
  'another site write must settle first':'等待先前的站点写入对账',
  'superseded by a newer confirmed version':'已由新版本替代',
  'an older write for this asset must settle first':'等待旧版媒体写入对账',
  'published update or ownership conflict requires an explicit site workflow':'站点已有公开作品或来源所有权冲突',
  'lease expired':'上次执行中断，等待恢复',
};
const message=(error:unknown)=>error instanceof Error?error.message:'操作未完成，请重试。';
const formatRetry=(date:string)=>new Date(date).toLocaleString('zh-CN',{hour12:false});
const formatBytes=(value:number)=>{
  if(value<1024)return `${value} B`;
  const units=['B','KB','MB','GB','TB'];
  let amount=value;
  let unit=0;
  while(amount>=1024&&unit<units.length-1){amount/=1024;unit++}
  return `${amount.toFixed(amount>=100||unit===1?0:1)} ${units[unit]}`;
};
const formatSpeed=(value:number|null|undefined)=>value&&value>0?`${formatBytes(value)}/秒`:'速度计算中';
const imageLabel=(image:PlannedImage)=>image.position===null?'主封面':`截图 ${image.position}`;

function StepLine({step,label,disabled,onRecover,onFence,originalReady=false}:{step:PublishStep;label?:string;disabled:boolean;
  onRecover:(step:PublishStep)=>void;onFence?:(step:PublishStep)=>void;originalReady?:boolean}){
  const recovery=getStepRecovery(step);
  const [confirmFence,setConfirmFence]=useState(false);
  const button=recovery==='reconcile'?'请求对账':step.status==='failed'&&step.kind==='bunny_ready'?'重新核验转码':'重试步骤';
  const status=step.evidence?.site_write_fence?'站点写入已关闭':step.status==='succeeded'?'已核验':step.status==='unknown'?'待对账':step.status==='running'?'进行中':step.status==='failed'?'处理失败':
    step.status==='retry'?'等待重试':step.action==='execute'?'已排队':step.action==='blocked'?'受阻':'等待';
  const {uploaded_bytes,offset,size,encode_progress:encoding}=step.progress;
  const bytes=uploaded_bytes??offset;
  return <li className="publish-step">
    <span><strong>{label??stepNames[step.kind]}</strong> · {status}</span>
    {step.evidence?.video_id&&<small>Bunny 视频 ID <code>{step.evidence.video_id}</code></small>}
    {step.evidence?.site_work_id&&<small>站点作品 ID <code>{step.evidence.site_work_id}</code></small>}
    {step.evidence?.site_episode_id&&<small>登记分集 ID <code>{step.evidence.site_episode_id}</code></small>}
    {step.evidence?.resource_id&&<small>下载资源 ID <code>{step.evidence.resource_id}</code>
      {step.evidence.revision!=null&&` · 登记修订 ${step.evidence.revision}`}</small>}
    {bytes!=null&&<small>{bytes.toLocaleString()}{size!=null&&` / ${size.toLocaleString()}`} 字节</small>}
    {encoding!=null&&<small>转码 {encoding}%</small>}
    {step.reason&&<small>{reasons[step.reason]??step.reason}</small>}
    {step.retryAt&&step.status!=='succeeded'&&<small>下次尝试 {formatRetry(step.retryAt)}</small>}
    {step.originalUnavailable&&!originalReady&&<small>原片缓存核验完成后可重试此步骤。</small>}
    {recovery&&<Button className="small" disabled={disabled||!!step.originalUnavailable&&!originalReady} onClick={()=>onRecover(step)}
      aria-label={`${button} ${label??stepNames[step.kind]}`}>
      {button}
    </Button>}
    {step.canFenceSiteWrite&&onFence&&(confirmFence?<div className="push-line">
      <p>站点将核对本次写入。已提交的结果进入查回，尚未提交的请求在站点关闭后无法继续写入。</p>
      <Button className="small" variant="primary" disabled={disabled} onClick={()=>{setConfirmFence(false);onFence(step)}}>确认关闭本版写入</Button>
      <Button className="small" onClick={()=>setConfirmFence(false)}>取消</Button>
    </div>:<Button className="small" disabled={disabled} onClick={()=>setConfirmFence(true)}>关闭本版写入</Button>)}
  </li>;
}

function useCacheStatus(asset:string|null){
  const [state,setState]=useState<CacheState>({kind:'checking'});
  const [request,start]=useState<{action:'read'|'recover'}>({action:'read'});
  useEffect(()=>{
    if(!asset){if(request.action==='recover')start({action:'read'});return}
    const abort=new AbortController();
    setState({kind:request.action==='recover'?'requesting':'checking'});
    void observeOriginalCache(asset,request.action,abort.signal,setState);
    return ()=>abort.abort();
  },[asset,request]);
  return {state,start:(action:'read'|'recover')=>start({action})};
}

function OriginalCache({state,start,disabled}:ReturnType<typeof useCacheStatus>&{disabled:boolean}){
  const {kind}=state;
  const labels:Record<string,string>={checking:'正在检查原片缓存…',requesting:'正在请求恢复原片…',cached:'已缓存',
    missing:'原片未缓存',queued:'正在等待下载',claimed:'正在下载或核验原片',failed:'缓存失败',blocked:'原片恢复受阻',
    corrupt:'缓存已损坏',unverified:'缺少核验证据',error:'暂时无法检查原片'};
  const damaged=kind==='corrupt'||kind==='unverified';
  return <div className="publish-cache">
    <p role={damaged||kind==='blocked'||kind==='failed'||kind==='error'?'alert':'status'}>{labels[kind]} {state.message}</p>
    {(damaged||kind==='failed'||kind==='missing')&&<Button className="small" disabled={disabled} onClick={()=>start('recover')}>
      {damaged?'重新获取原片':kind==='failed'?'重试原片缓存':'恢复原片缓存'}
    </Button>}
    <Button className="small" disabled={disabled||kind==='checking'||kind==='requesting'} onClick={()=>start('read')}>重查原片状态</Button>
  </div>;
}

export function EpisodeSteps({episode,steps,disabled,onRecover,onFence}:{episode:PublishEpisode;steps:PublishStep[];disabled:boolean;
  onRecover:(step:PublishStep)=>void;onFence:(step:PublishStep)=>void}){
  const [open,setOpen]=useState(false);
  const source=steps.find(step=>step.kind==='source');
  const needsCache=steps.some(step=>step.originalUnavailable);
  const cacheId=open&&needsCache&&episode.assetId&&episode.originalCacheUrl===originalCachePath(episode.assetId)?episode.assetId:null;
  const {state,start}=useCacheStatus(cacheId);
  const unsettled=steps.some(step=>step.status==='unknown');
  const failedBunny=steps.some(step=>step.kind==='bunny_ready'&&step.status==='failed');
  const failedOriginal=steps.some(step=>step.originalUnavailable);
  return <details onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>第 {episode.number} 集 · {episode.title}{failedOriginal?' · 原片待恢复':source?.status!=='succeeded'&&' · 原片待核验'}{unsettled&&' · 待对账'}{failedBunny&&' · Bunny 处理失败'}</summary>
    {open&&needsCache&&(cacheId
      ?<OriginalCache {...{state,start,disabled}}/>
      :<p>服务端尚未提供此分集的原片缓存入口。</p>)}
    <ul>{steps.map(step=><StepLine key={step.kind} {...{step,disabled,onRecover,onFence}} originalReady={!!cacheId&&state.kind==='cached'}/>)}</ul>
  </details>;
}

function ImageTarget({image,verified=false}:{image:PlannedImage;verified?:boolean}){
  return <>
    <strong>{imageLabel(image)}</strong><span>{image.mode==='r2'?'公开 R2':'站点上传'}</span>
    {'blocker' in image?<p role="alert">{image.blocker}</p>:image.mode==='r2'?<>
      <p>图片桶 <code>{image.bucket}</code></p>
      <p>对象键 <code>{image.objectKey}</code></p>
      <p>公开地址 <code>{image.url}</code></p>
      {verified&&isPublicImageUrl(image.url)&&<p><a href={image.url} target="_blank" rel="noreferrer">查看已核验图片</a></p>}
    </>:<p>站点图片目录 <code>{image.directory??'站点默认'}</code>{image.quality&&' · WebP '+image.quality}</p>}
  </>;
}

function ImageSteps({images,steps,disabled,onRecover}:{images:PublishImage[];steps:PublishStep[];disabled:boolean;onRecover:(step:PublishStep)=>void}){
  const verified=steps.filter(step=>step.status==='succeeded').length;
  const unsettled=steps.filter(step=>step.status==='unknown').length;
  return <details>
    <summary>封面与图集 · {verified} / {images.length} 张已核验{unsettled>0&&` · ${unsettled} 张待对账`}</summary>
    <ol className="route-list">{images.map(image=>{
      const step=steps.find(part=>part.subject===image.id);
      return <li key={image.id} data-mode={image.mode}>
        <ImageTarget image={image} verified={step?.status==='succeeded'}/>
        {step&&<ul><StepLine {...{step,disabled,onRecover}} label={`${imageLabel(image)}核验`}/></ul>}
      </li>;
    })}</ol>
  </details>;
}

function ProductionPreflight({workId,version,latest,disabled,onConfirm}:{workId:string;version:number;
  latest:number|null;disabled:boolean;onConfirm:(defaultsRevision:number,serviceRevision:number)=>void}){
  const [preflight,setPreflight]=useState<Preflight|null>(null);
  const [error,setError]=useState('');
  const [retry,setRetry]=useState(0);
  const lastRevision=useRef<string|null>(null);
  const [changed,setChanged]=useState(false);
  useEffect(()=>{
    const abort=new AbortController();
    let timer:number|undefined;
    async function read(){
      try{
        const result=await readPreflight(workId,version,abort.signal);
        if(!abort.signal.aborted){
          const revision=`${result.serviceRevision}:${result.defaultsRevision}`;
          if(!result.alreadyQueued&&lastRevision.current!==null&&lastRevision.current!==revision){
            setChanged(true);
            setPreflight(null);
            return;
          }
          lastRevision.current=revision;
          setPreflight(result);setError('');
        }
      }catch(e){
        if(!abort.signal.aborted){setPreflight(null);setError(message(e))}
      }finally{
        if(!abort.signal.aborted)timer=window.setTimeout(read,5000);
      }
    }
    void read();
    return ()=>{abort.abort();window.clearTimeout(timer)};
  },[workId,version,retry]);

  const effects=preflight?.mediaEffects;
  const allowed=canConfirmVersion(version,false,latest,preflight);
  const refresh=()=>{lastRevision.current=null;setChanged(false);setPreflight(null);setError('');setRetry(n=>n+1)};
  return <section aria-label="站点草稿预检">
    <h3>第 {version} 版站点草稿预检</h3>
    <p>此处只确认站点草稿。要公开发布，请在编辑器选择「公开发布」并单独确认。</p>
    {(error||preflight?.blockers.length)?<div className="actions"><a href="#/settings/site">检查站点连接</a><a href="#/settings/stream">检查视频库</a><a href="#/settings/r2">检查 R2 图片连接</a><a href="#/settings/media">检查图片设置</a></div>:null}
    {preflight?.defaultsRevision!=null&&<p>服务配置修订 {preflight.serviceRevision} · 共享图片默认值修订 {preflight.defaultsRevision}</p>}
    {changed&&<div className="push-line"><p role="status">服务配置或图片默认值已更新，请重新预检并核对发布目标。</p>
      <Button disabled={disabled} onClick={refresh}>重新预检</Button></div>}
    {error&&!changed&&<div className="push-line"><p role="alert">无法完成预检。{error}</p><Button disabled={disabled} onClick={refresh}>重试预检</Button></div>}
    {!preflight&&!error&&!changed&&<p role="status">正在读取服务器预检…</p>}
    {preflight&&!allowed&&<div role="alert">
      <strong>{preflight.alreadyQueued?'该版本已确认入队':'暂不能确认入队'}</strong>
      {preflight.blockers.length>0&&<ul className="publish-checklist">{preflight.blockers.map((reason,i)=><li key={`${i}:${reason}`}>{reason}</li>)}</ul>}
    </div>}
    {effects&&<div className="publish-effects">
      <h4>服务器预检的图片去向</h4>
      {preflight.images.length?<ol className="route-list">{preflight.images.map(image=><li key={image.id} data-mode={image.mode}>
        <ImageTarget image={image}/>
      </li>)}</ol>:<p>当前版本没有图片目标。</p>}
      <h4>确认入队后的写入</h4>
      <ul className="publish-checklist">
        {effects.bunnyUpload&&<li>为各集上传 Bunny 播放源，转码就绪前禁止公开。</li>}
        {preflight.images.some(image=>!('blocker' in image)&&image.mayBeVisibleBeforePublication)&&
          <li>公开 R2 图片写入后，可在作品公开前通过图片地址访问。</li>}
        {effects.siteDraft&&<li>写入站点草稿{effects.siteUploadedImages.length>0&&'并上传所选图片'}。</li>}
        {effects.publicRequiresApproval&&<li>作品公开需要操作员另行确认。</li>}
      </ul>
    </div>}
    <div><Button variant="primary" disabled={disabled||!allowed} onClick={()=>{
      if(allowed&&preflight?.defaultsRevision!=null)onConfirm(preflight.defaultsRevision,preflight.serviceRevision);
    }}>确认第 {version} 版站点草稿并入队</Button></div>
  </section>;
}

type SavedDraft={version:number|null;dirty:boolean};
type JobPanelProps={workId:string;fixedVersion?:number;savedDraft?:SavedDraft;frozenSite?:string};

export function JobPanel({workId,fixedVersion,savedDraft,frozenSite}:JobPanelProps){
  const [job,setJob]=useState<PublishJob|null>(null);
  const [loaded,setLoaded]=useState(false);
  const [loadError,setLoadError]=useState('');
  const [problem,setProblem]=useState('');
  const [notice,setNotice]=useState('');
  const [pending,setPending]=useState(false);
  const [review,setReview]=useState<number|null>(null);
  const [previewOpen,setPreviewOpen]=useState(false);
  const [refresh,setRefresh]=useState(0);
  const reading=useRef<AbortController|null>(null);
  const writing=useRef<AbortController|null>(null);

  useEffect(()=>()=>writing.current?.abort(),[]);
  useEffect(()=>{
    const abort=new AbortController();
    reading.current=abort;
    let timer:number|undefined;
    async function read(){
      try{
        const value=await readPublishJob(workId,fixedVersion,abort.signal,frozenSite);
        if(!abort.signal.aborted){setJob(value);setLoadError('')}
      }catch(e){
        if(!abort.signal.aborted)setLoadError(message(e));
      }finally{
        if(!abort.signal.aborted){setLoaded(true);timer=window.setTimeout(read,5000)}
      }
    }
    void read();
    abort.signal.addEventListener('abort',()=>window.clearTimeout(timer),{once:true});
    return ()=>abort.abort();
  },[workId,fixedVersion,refresh,frozenSite]);

  async function mutate(run:(signal:AbortSignal)=>Promise<PublishJob>,feedback:string){
    if(writing.current||loadError)return;
    reading.current?.abort();
    const abort=new AbortController();
    writing.current=abort;
    setPending(true);setProblem('');setNotice('');
    try{
      const value=await run(abort.signal);
      if(!abort.signal.aborted){setJob(value);setReview(null);setNotice(feedback)}
    }catch(e){
      if(!abort.signal.aborted){setProblem(message(e));setLoaded(false)}
    }finally{
      if(!abort.signal.aborted){
        writing.current=null;setPending(false);setRefresh(n=>n+1);
      }
    }
  }

  const recover=(step:PublishStep)=>{
    if(!job)return;
    const recovery=getStepRecovery(step);
    if(!recovery)return;
    void mutate(signal=>requestStepRecovery(job,step,signal),recovery==='reconcile'?'已请求对账，等待服务器核验回执。':'已请求重试，等待发布进程处理。');
  };
  const fence=(step:PublishStep)=>{
    if(job)void mutate(signal=>requestSiteWriteFence(job,step,signal),'已请求关闭本版站点写入，等待站点核验。');
  };
  const blocked=pending||!loaded||!!loadError||!!frozenSite;
  const savedVersion=savedDraft?.version??null;
  const canPreflight=loaded&&!loadError&&savedDraft&&!savedDraft.dirty&&savedVersion!==null&&(!job||job.version<savedVersion);
  const canPublish=job?.canPublish&&!job.publicApproved&&!job.published&&!job.superseded;
  const awaitingPublicWrite=job?.steps.some(step=>step.kind==='publish'&&step.status==='unknown');
  const jobStatus=job&&getJobStatus(job);
  const blockers=job&&[...job.configurationMissing,...job.contractBlockers,...job.routeBlockers];
  const draftSaved=job&&isSavedSiteDraft(job);

  return <div className="push-form">
    {!loaded&&<p role="status">正在读取发布任务…</p>}
    {loadError&&<div className="push-line"><p role="alert">无法刷新发布任务。{loadError}</p><Button disabled={pending} onClick={()=>setRefresh(n=>n+1)}>重试读取</Button></div>}
    {problem&&<p role="alert">{problem}</p>}
    {pending&&<p role="status">正在提交操作…</p>}
    {notice&&<p role="status">{notice}</p>}
    {savedDraft&&(savedDraft.dirty||savedVersion===null)&&<p>保存编辑内容后可预检并确认该版本。</p>}
    {savedVersion!==null&&job&&job.version>savedVersion&&<p role="alert">服务器已确认更新的版本。请刷新页面并读回当前草稿后再操作。</p>}
    {canPreflight&&<ProductionPreflight key={savedVersion} workId={workId} version={savedVersion}
      latest={job?.version??null} disabled={blocked}
      onConfirm={(defaultsRevision,serviceRevision)=>void mutate(signal=>submitPublication(workId,savedVersion,{kind:'confirm',defaultsRevision,serviceRevision},signal),'服务器已确认入队。')}/>}
    {loaded&&!loadError&&!job&&<p>这个作品尚未提交发布。</p>}
    {job&&<section aria-label="已确认任务详情">
      <h3>{job.title}</h3>
      <p role="status">{jobStatus}{job.superseded&&jobStatus!=='已由新版本替代'&&' · 已由新版本替代'}</p>
      {job.defaultsRevision!=null&&job.defaultsRevision>0&&<p>提交时的图片设置版本 {job.defaultsRevision}</p>}
      {!!blockers?.length&&<ul className="publish-checklist" role="alert">
        {blockers.map((reason,i)=><li key={`${i}:${reason}`}>{reason}</li>)}
      </ul>}
      {job.sourceDateUnsynced&&<p>源内容更新日已保存在工作台。</p>}
      <div className="push-line">
        <Button className="small" onClick={()=>setPreviewOpen(true)}><Eye size={13}/>发布预览</Button>
        {job.published&&job.workUrl&&<a href={job.workUrl} target="_blank" rel="noreferrer">打开站点作品</a>}
      </div>
      <Modal open={previewOpen} onOpenChange={setPreviewOpen} className="submission-review" label="发布预览"
        description={`${job.preview?.kind==='album'?'图片相册':'视频作品'} · ${jobStatus}`}>
        {previewOpen&&<PublishedRecordPreview job={job} close={()=>setPreviewOpen(false)}/>}
      </Modal>
      {job.episodes.map(episode=><EpisodeSteps key={`${job.version}:${episode.id}`} episode={episode}
        steps={job.steps.filter(step=>step.subject===episode.id&&step.kind!=='image')} disabled={blocked} onRecover={recover} onFence={fence}/>)}
      {job.images.length>0&&<ImageSteps key={job.version} images={job.images} steps={job.steps.filter(step=>step.kind==='image')}
        disabled={blocked} onRecover={recover}/>}
      <ul>{job.steps.filter(step=>!step.subject&&!(draftSaved&&job.makePublic===undefined&&step.kind==='publish')).map(step=>
        <StepLine key={`${job.version}:${step.kind}`} step={step} label={job.makePublic===false&&step.kind==='publish'?'保存为站点草稿':undefined}
          disabled={blocked} onRecover={recover} onFence={fence}/>)}</ul>
      {canPublish&&(review===job.version?<div className="push-line">
        <p>{awaitingPublicWrite
          ?'补录批准后，可通过「请求对账」核验原公开请求。'
          :`将授权公开「${job.title}」。`}</p>
        <Button variant="primary" disabled={blocked} onClick={()=>void mutate(signal=>submitPublication(job.workId,job.version,{kind:'public'},signal),'服务器已收到公开授权。')}>{awaitingPublicWrite?'确认补录批准':'确认公开'}</Button>
        <Button disabled={pending} onClick={()=>setReview(null)}>取消</Button>
      </div>:<div><Button disabled={blocked} onClick={()=>setReview(job.version)}>{awaitingPublicWrite?'补录公开授权':'公开作品'}</Button></div>)}
    </section>}
  </div>;
}

function WorkPublication({workId,fixedVersion,savedDraft}:JobPanelProps){
  return <JobPanel {...{workId,fixedVersion,savedDraft}}/>;
}

export function Publication({draft,version,dirty,busy}:{draft:Draft;version:number|null;dirty:boolean;busy:boolean}){
  return <Modal label="发布任务" description="查看已保存版本的服务器预检、图片去向和确认后的执行状态。"
    trigger={<Button disabled={busy}>发布任务</Button>}>
    <WorkPublication key={draft.id} workId={draft.id} savedDraft={{version,dirty}}/>
  </Modal>;
}

export function PublishBlockers({capability}:{capability:PublishCapability}){
  const {configurationMissing,contractBlockers}=capability;
  return <>
    {!capability.site&&!configurationMissing.length&&<p>请在「服务连接」中配置站点 HTTPS 地址。</p>}
    <ul className="publish-checklist">{[...configurationMissing,...contractBlockers].map(reason=><li key={reason}>{reason}</li>)}</ul>
    {configurationMissing.some(reason=>reason.includes('Bunny 上传密钥'))&&<p>请到「服务连接 → Bunny Stream」填写并保存当前视频库的 API Key，用于视频上传。</p>}
    {!!contractBlockers.length&&<p>请核对站点发布验收记录、目标站点及有效期。</p>}
  </>;
}

export function CapabilityNotice(){
  const [capability,setCapability]=useState<PublishCapability|null>(null);
  const [error,setError]=useState('');
  useEffect(()=>{
    const abort=new AbortController();
    let timer:number|undefined;
    async function read(){
      try{
        const value=await readPublishCapability(abort.signal);
        if(!abort.signal.aborted){setCapability(value);setError('')}
      }catch(e){
        if(!abort.signal.aborted){setCapability(null);setError(message(e))}
      }finally{
        if(!abort.signal.aborted)timer=window.setTimeout(read,5000);
      }
    }
    void read();
    return ()=>{abort.abort();window.clearTimeout(timer)};
  },[]);
  if(error)return <p role="alert">无法读取当前发布能力。{error}</p>;
  if(!capability)return <p role="status">正在读取发布能力…</p>;
  if(capability.ready)return <p role="status">发布进程已就绪。提交后会核对站点权限、Bunny 视频和图片去向。</p>;
  return <div role="status"><PublishBlockers capability={capability}/></div>;
}

export function PublishQueue({history=false}:{history?:boolean}={}){
  const [items,setItems]=useState<PublishJob[]>([]);
  const [preparing,setPreparing]=useState<PendingPreparation[]>([]);
  const [next,setNext]=useState<string|null>(null);
  const hash=useSyncExternalStore(subscribeRoute,()=>location.hash);
  const current=publicationSelection(resolveRoute(hash).query);
  const frozenSite=resolveRoute(hash).query.get('site')??'';
  const stateFilter=resolveRoute(hash).query.get('state')??'';
  const [sites,setSites]=useState<string[]>([]);
  const setCurrent=(value:typeof current)=>{const q=new URLSearchParams(frozenSite?{site:frozenSite}:{});if(stateFilter)q.set('state',stateFilter);if(value){q.set('work',value.workId);q.set('version',String(value.version))}writeRoute(history?'publishing/history':'publishing/queue',q)};
  const [loading,setLoading]=useState(true);
  const [error,setError]=useState('');
  const [previewJob,setPreviewJob]=useState<PublishJob|null>(null);
  const [remakeJob,setRemakeJob]=useState<PublishJob|null>(null);
  const [replacingCover,setReplacingCover]=useState(false);
  const [replaceNotice,setReplaceNotice]=useState('');
  const [replaceError,setReplaceError]=useState('');
  const [retryingPrep,setRetryingPrep]=useState('');
  const [retryPrepError,setRetryPrepError]=useState('');
  const request=useRef<AbortController|null>(null);

  const remakeFrames=useMemo<Frame[]>(()=>{
    if(!remakeJob)return [];
    return remakeJob.images
      .filter(img=>img.role==='shot'&&(img.previewUrl||img.url))
      .map(img=>({
        id:img.imageId||img.id,
        episode:img.episodeId||remakeJob.episodes[0]?.id||'',
        asset:img.assetId||remakeJob.episodes[0]?.assetId||'',
        ms:img.ms??null,
        image:img.previewUrl||img.url||'',
        source:img.ms==null?'upload':'frame',
        name:img.name||(img.position!=null?`截图 #${img.position}`:undefined),
      }));
  },[remakeJob]);

  const remakeCurrentCover=useMemo<Draft['cover']>(()=>{
    if(!remakeJob)return null;
    const coverImg=remakeJob.images.find(img=>img.role==='cover'||img.id==='cover');
    const src=coverImg?.previewUrl||coverImg?.url||'';
    if(!src)return null;
    return {name:coverImg?.name||'当前封面',image:src,synthesized:true};
  },[remakeJob]);

  const remakeVars=useMemo(()=>{
    const title=remakeJob?.title||'';
    const epCount=Math.max(1,remakeJob?.episodes.length||1);
    return buildCoverVariables({
      title,
      author:'',
      month:'',
      date:remakeJob?.preview?.sourceUpdatedOn||'',
      durationText:'',
      episodeCount:epCount,
      single:epCount<=1,
      people:[],
      outfits:[],
      playstyles:[],
      categories:[],
      tags:[],
    });
  },[remakeJob]);

  async function handleReplaceCover(result:{dataUrl:string;name:string;bytes:number}){
    if(!remakeJob||replacingCover)return;
    const siteKey=remakeJob.site??frozenSite;
    if(!siteKey){setReplaceError('缺少目标站点信息，无法替换封面。');return}
    setReplacingCover(true);setReplaceError('');setReplaceNotice('');
    try{
      const updated=await replacePublishedCover(remakeJob.workId,remakeJob.version,siteKey,result.dataUrl);
      setItems(prev=>prev.map(it=>it.workId===updated.workId&&it.version===updated.version?{...it,...updated}:it));
      setPreviewJob(prev=>prev&&prev.workId===updated.workId&&prev.version===updated.version?{...prev,...updated}:prev);
      setRemakeJob(null);
      setReplaceNotice(updated.coverRequeued
        ?`已替换「${updated.title}」封面，并排入后台自动覆盖线上 R2 封面（无需重传视频）。`
        :`已更新「${updated.title}」在发布记录中的封面。`);
    }catch(e){
      setReplaceError(`替换封面失败：${message(e)}`);
    }finally{
      setReplacingCover(false);
    }
  }

  useEffect(()=>{
    const abort=new AbortController();
    listLocalSites(abort.signal).then(result=>{
      if(abort.signal.aborted)return;setSites(result.sites);
      if(!frozenSite&&result.sites.length){const q=resolveRoute(location.hash).query;q.set('site',result.sites[0]);writeRoute(history?'publishing/history':'publishing/queue',q)}
      if(!result.sites.length){setItems([]);setLoading(false)}
    }).catch(e=>{if(!abort.signal.aborted){setError(message(e));setLoading(false)}});
    return()=>abort.abort();
  },[]);
  useEffect(()=>{
    setPreparing([]);
    if(!frozenSite){setItems([]);setNext(null);return}
    void load(null);
    return ()=>request.current?.abort();
  },[frozenSite,stateFilter,history]);

  useEffect(()=>{
    if(history||!frozenSite||!(preparing.some(task=>task.state==='active')||
      items.some(job=>!job.published&&!isSavedSiteDraft(job)&&job.steps.some(step=>['pending','running','retry'].includes(step.status)))))return;
    const abort=new AbortController();
    const timer=window.setInterval(()=>{
      void Promise.all([listPreparations(frozenSite,abort.signal),listPublishJobs(null,abort.signal,frozenSite,stateFilter)]).then(([result,page])=>{
        if(abort.signal.aborted)return;
        setPreparing(result.items.filter(task=>!stateFilter||stateFilter===(task.state==='failed'?'failed':'pending')));
        setItems(current=>[...page.items,...(next?current.filter(job=>!page.items.some(updated=>updated.workId===job.workId)):[])]);
        if(!next)setNext(page.next);
      }).catch(()=>{});
    },3000);
    return ()=>{window.clearInterval(timer);abort.abort()};
  },[frozenSite,history,preparing,items,next,stateFilter]);

  async function load(after:string|null){
    request.current?.abort();
    const abort=new AbortController();
    request.current=abort;
    setLoading(true);setError('');
    try{
      const [page,stages]=await Promise.all([listPublishJobs(after,abort.signal,frozenSite,stateFilter),
        history||after?null:listPreparations(frozenSite,abort.signal)]);
      if(abort.signal.aborted)return;
      if(stages)setPreparing(stages.items.filter(p=>!stateFilter||stateFilter===(p.state==='failed'?'failed':'pending')));
      setItems(all=>after?[...all,...page.items.filter(item=>!all.some(prior=>prior.workId===item.workId))]:page.items);
      setNext(page.next);
    }catch(e){
      if(!abort.signal.aborted)setError(message(e));
    }finally{
      if(!abort.signal.aborted)setLoading(false);
    }
  }

  async function retryPreparation(task:PendingPreparation){
    if(!task.workId||task.defaultsRevision==null||task.serviceRevision==null||retryingPrep)return;
    setRetryingPrep(task.slot);setRetryPrepError('');
    try{
      await submitPreparation(task.workId,task.version,{
        site:task.site??frozenSite,serviceRevision:task.serviceRevision,enabled:true,ready:true,
        configurationMissing:[],contractBlockers:[],
      },task.defaultsRevision,!!task.makePublic,true);
      await load(null);
    }catch(e){
      setRetryPrepError(message(e));
    }finally{
      setRetryingPrep('');
    }
  }

  return <div className="push-form">
    <div className="push-line"><strong>目标站点</strong>
      {sites.length<=1&&(!frozenSite||sites.includes(frozenSite))?<span>{frozenSite||sites[0]||'暂无记录'}</span>:
        [...new Set([...sites,frozenSite].filter(Boolean))].map(site=><Button key={site} className="small" aria-pressed={site===frozenSite}
          onClick={()=>writeRoute(history?'publishing/history':'publishing/queue',new URLSearchParams({site,...(stateFilter?{state:stateFilter}:{})}))}>{site}</Button>)}
    </div>
    {stateFilter&&<p>当前筛选：{stateFilter==='pending'?'待办':stateFilter==='failed'?'失败':'待核对'} <Button onClick={()=>writeRoute(history?'publishing/history':'publishing/queue',new URLSearchParams(frozenSite?{site:frozenSite}:{}))}>清除筛选</Button></p>}
    {current&&frozenSite?<>
      <div><Button onClick={()=>{setCurrent(null);void load(null)}}>返回任务列表</Button></div>
        <JobPanel key={`${frozenSite}:${current.workId}:${current.version}`} workId={current.workId} fixedVersion={current.version} frozenSite={frozenSite}/>
    </>:<>
        {!history&&<><CapabilityNotice/><a href="#/settings/operations">检查发布进程</a><a href="#/settings/site">检查站点连接</a></>}
      <div><Button disabled={loading||!frozenSite} onClick={()=>void load(null)}>刷新列表</Button></div>
      {loading&&<p role="status">正在读取已确认任务…</p>}
      {error&&<div role="alert"><p>本地记录未读到。{error}</p>
        <p>请重读并核对数据库和管理员会话。未读到不代表历史为空，当前发布配置不影响此处的历史读取。</p></div>}
      {!loading&&!error&&!items.length&&!preparing.length&&<p>还没有已确认的发布任务。</p>}
      {retryPrepError&&<p role="alert">重试准备失败：{retryPrepError}</p>}
      {replaceNotice&&<p role="status">{replaceNotice}</p>}
      {replaceError&&<p role="alert">{replaceError}</p>}
      {!!preparing.length&&<ul className="route-list">{preparing.map(task=>{
        const download=task.download;
        const remaining=download?.downloadSize&&download.downloadSpeedBps
          ?Math.max(0,download.downloadSize-download.downloadedBytes)/download.downloadSpeedBps:null;
        const progress=task.state==='failed'?'素材准备失败，本版尚未提交到站点。'
          :download?.state==='claimed'&&download.downloadSize&&download.downloadedBytes>=download.downloadSize
            ?'原片已下载，后台正在核验并继续处理。'
          :download?.state==='claimed'
            ?`正在下载原片 · ${formatBytes(download.downloadedBytes)} / ${download.downloadSize?formatBytes(download.downloadSize):'未知大小'} · ${formatSpeed(download.downloadSpeedBps)}${remaining!==null?` · 预计剩余 ${Math.ceil(remaining/60)} 分钟`:''}`
          :download?.state==='queued'?'原片已加入下载队列，正在等待下载。'
          :download?.state==='ready'?'原片已下载，后台正在核验并继续处理。'
          :download?.state==='failed'?'原片下载失败，正在更新任务状态。'
          :task.waitingFor?'正在请求原片，随后会开始下载。'
          :'后台正在准备素材。';
        const canRetry=task.state==='failed'&&!!task.workId&&task.defaultsRevision!=null&&task.serviceRevision!=null;
        return <li key={task.slot}>
          <strong>{task.title}</strong>
          <span>{task.isAlbum?'相册 · ':''}{task.makePublic?'计划公开发布':'计划保存站点草稿'} · {task.stage}</span>
          <p role={task.state==='failed'?'alert':'status'}>{progress}</p>
          {task.error&&<PreparationError message={task.error}/>}
          {canRetry&&<Button className="small" disabled={retryingPrep===task.slot} onClick={()=>void retryPreparation(task)}>
            {retryingPrep===task.slot?'正在重试…':'重试准备'}
          </Button>}
        </li>;
      })}</ul>}
      <ul className="route-list">{items.map(item=>{
        const isAlbum=item.preview?.kind==='album';
        const coverImg=item.images.find(img=>img.role==='cover'||img.id==='cover')??item.images[0];
        const coverSrc=coverImg?.previewUrl||coverImg?.url||'';
        const shotCount=item.images.filter(img=>img.role==='shot').length;
        return <li key={item.workId} className="publish-record-card">
          <button type="button" className="publish-record-thumb" onClick={()=>setPreviewJob(item)}
            aria-label={`预览 ${item.title} 封面`}>
            {coverSrc?<img src={coverSrc} alt={item.title} loading="lazy"/>:<span className="publish-record-thumb-empty"><ImagePlus size={18}/></span>}
          </button>
          <div className="publish-record-body">
            <strong>{item.title}</strong>
            <span>{isAlbum?'相册 · ':''}{getJobStatus(item)}{!isAlbum&&shotCount>0?` · ${shotCount} 张截图`:''}</span>
            <div className="push-line">
              <Button className="small" onClick={()=>setPreviewJob(item)}
                aria-label={`查看 ${item.title} 发布预览`}><Eye size={13}/>发布预览</Button>
              {!isAlbum&&<Button className="small" onClick={()=>{setReplaceError('');setReplaceNotice('');setRemakeJob(item)}}
                aria-label={`重做 ${item.title} 封面`}><Sparkles size={13}/>重做封面</Button>}
              <Button className="small" onClick={()=>setCurrent({workId:item.workId,version:item.version})}
                aria-label={`查看 ${item.title} 任务`}>查看任务</Button>
            </div>
          </div>
        </li>;
      })}</ul>
      <Modal open={!!previewJob} onOpenChange={open=>{if(!open)setPreviewJob(null)}} className="submission-review" label="发布预览"
        description={previewJob?`${previewJob.preview?.kind==='album'?'图片相册':'视频作品'} · ${getJobStatus(previewJob)}`:''}>
        {previewJob&&<PublishedRecordPreview job={previewJob} close={()=>setPreviewJob(null)}/>}
      </Modal>
      <CoverMakerModal
        open={!!remakeJob}
        onOpenChange={open=>{if(!open&&!replacingCover)setRemakeJob(null)}}
        frames={remakeFrames}
        currentCover={remakeCurrentCover}
        server={true}
        vars={remakeVars}
        applyLabel="应用并替换封面"
        applying={replacingCover}
        onApply={result=>{void handleReplaceCover(result)}}
      />
      {next&&<div><Button disabled={loading} onClick={()=>void load(next)}>载入更多任务</Button></div>}
    </>}
  </div>;
}

export function ConfirmedPublications(){
  return <Modal label="已确认任务" description="查看各作品的确认版本、媒体处理和站点回执。"
    trigger={<Button>已确认任务</Button>}><PublishQueue/></Modal>;
}
