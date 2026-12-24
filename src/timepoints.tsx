import {useEffect,useRef,useState} from 'react';
import {Clock,ExternalLink} from 'lucide-react';
import {frameLabel,parseTime,time} from './model';
import type {Card,Draft,Frame} from './model';
import {Button,Modal} from './ui';
import {TelegramThumbnail} from './telegram-thumbnail';
import {readPreflight,readPreparation,readPublishCapability,submitPreparation} from './publication-api';
import type {Preflight,Preparation,PublishCapability} from './publication-api';
import {JobPanel,PublishBlockers} from './publication';
import {PreparationError,SubmissionPreview,type ReviewDetails} from './submission-preview';
import {loadServerDraft,type Slot} from './persist';

export type PointInputs=Record<string,{text:string;frameId?:string}>;
type Options={draft:Draft;raw:PointInputs;setRaw:(v:PointInputs)=>void;
  switchTo:(id:string)=>void;setIssue:(s:string)=>void;setNotice:(s:string)=>void;
  edit:(patch:Partial<Draft>)=>void;save:(draft:Draft)=>Promise<number|undefined>;
  savedVersion:number|null;dirty:boolean;busy:boolean;formal:boolean;defaults?:number;slot:Slot;review:ReviewDetails;
  publicMode:boolean;choosePublicMode:(next:boolean)=>void;
  onQueued:(version:number)=>void;
  onSubmitted:()=>void;
  receive:(draft:Draft)=>void};

function PreparationReview({workId,version,makePublic,defaults,serviceRevision,disabled,confirm}:{
  workId:string;version:number;makePublic:boolean;defaults:number;serviceRevision:number;disabled:boolean;confirm:()=>void;
}){
  const [result,setResult]=useState<Preflight>();
  const [error,setError]=useState('');
  useEffect(()=>{
    const controller=new AbortController();
    readPreflight(workId,version,controller.signal,makePublic).then(value=>{
      if(!controller.signal.aborted)setResult(value);
    }).catch(reason=>{if(!controller.signal.aborted)setError(reason.message)});
    return ()=>controller.abort();
  },[workId,version,makePublic]);
  if(error)return <p role="alert">预检失败：{error} 请关闭后重试。</p>;
  if(!result)return <p role="status">正在预检第 {version} 版{makePublic?'公开发布':'站点草稿'}…</p>;
  if(result.alreadyQueued)return <p role="alert">该版本已入队，请查看原任务。</p>;
  if(result.serviceRevision!==serviceRevision||result.defaultsRevision!==defaults)return <p role="alert">配置已更新，请重新打开作品核对去向。</p>;
  const blockers=result.preparationBlockers??result.blockers;
  if(blockers.length)return <ul className="publish-checklist" role="alert">{blockers.map(reason=><li key={reason}>{reason}</li>)}</ul>;
  return <Button variant="primary" disabled={disabled||!result.images.length} onClick={confirm}>{makePublic?'确认提交并公开':'确认提交并存为站点草稿'}</Button>;
}

export function useTimepoints(options:Options){
  const {draft,raw,setRaw,edit,setIssue,setNotice,switchTo,save,dirty,busy,formal,savedVersion,defaults,slot}=options;
  const {publicMode,choosePublicMode}=options;
  const [info,setInfo]=useState<Preparation>();
  const [target,setTarget]=useState<PublishCapability>();
  const [problem,setProblem]=useState('');
  const [attempt,setAttempt]=useState(0);
  const [sending,setSending]=useState(false);
  const [confirming,setConfirming]=useState(false);
  const lock=useRef(false);
  const receive=useRef(options.receive);
  receive.current=options.receive;
  const status=info?.version===savedVersion?info:undefined;
  const active=status?.state==='active';
  const sameVersion=!dirty&&!draft.episodes.some(e=>raw[e.id]);
  const retry=sameVersion&&status?.state==='failed';
  const submitted=sameVersion&&status?.state==='submitted';
  const mode=(retry||submitted||active)?status?.makePublic===true:publicMode;

  useEffect(()=>{
    if(!formal)return;
    const controller=new AbortController(),{signal}=controller;
    let timer:number|undefined;
    async function read(){
      try{
        const [cap,task]=await Promise.all([readPublishCapability(signal),savedVersion===null?undefined:readPreparation(draft.id,savedVersion,signal)]);
        if(signal.aborted)return;
        setProblem('');setTarget(cap);setInfo(task);
        if(task&&task.state!=='idle')options.onQueued(task.version);
        if(task?.state==='active')timer=window.setTimeout(read,3000);
        if(task?.state==='submitted'||task?.state==='failed'){
          const saved=await loadServerDraft(slot);
          if(!signal.aborted&&saved?.version===savedVersion&&saved.draft.id===draft.id)receive.current(saved.draft);
        }
      }catch(e){if(!signal.aborted)setProblem((e as Error).message)}
    }
    void read();
    return ()=>{controller.abort();window.clearTimeout(timer)};
  },[formal,draft.id,savedVersion,attempt,slot]);

  function changeInput(episode:string,text:string,frameId?:string){
    const next={...raw};
    if(text||frameId)next[episode]={text,frameId};
    else delete next[episode];
    setRaw(next);setIssue('');setNotice('');
  }

  function editPoint(frame:Frame){
    const input=raw[frame.episode];
    if(input&&input.frameId!==frame.id){
      setIssue('请先添加、更新或清空当前输入的时间点。');
    }else{
      changeInput(frame.episode,time(frame.ms,true),frame.id);
    }
    requestAnimationFrame(()=>{
      const field=document.querySelector<HTMLTextAreaElement>('#episode-points');
      field?.focus();field?.select();
    });
  }

  function removePoint(frame:Frame){
    if(raw[frame.episode]?.frameId===frame.id)changeInput(frame.episode,'');
    const isCover=draft.cover?.frameId===frame.id;
    const photoId=frame.source==='photo'?frame.photoId:undefined;
    const frames=draft.frames.filter(f=>f.id!==frame.id);
    let cover=draft.cover;
    // A Telegram photo keeps working as a direct photo cover when its gallery position is removed.
    if(isCover)cover=photoId?{name:(draft.cover?.name||frame.name||'图片').slice(0,300),image:frame.image,photoId}:null;
    let photos=draft.photos;
    if(photoId&&photos){
      const used=frames.some(f=>f.photoId===photoId)||cover?.photoId===photoId
        ||(cover?.frameId&&frames.some(f=>f.id===cover.frameId&&f.photoId===photoId));
      if(!used)photos=photos.filter(photo=>photo.id!==photoId);
    }
    edit({frames,...(cover!==draft.cover?{cover}:{}),...(photos!==draft.photos?{photos}:{})});
    setIssue('');
    if(isCover&&!photoId)setNotice('已移除封面时间点，请重新选择封面。');
    else if(photoId)setNotice(isCover?'已移除图片位置，封面仍使用这张 Telegram 图片。':'已移除该图片位置。');
  }

  function collect(only?:string){
    const frames=[...draft.frames],remaining={...raw};
    let cover=draft.cover,updated=false;
    for(const [i,episode] of draft.episodes.entries()){
      if(only&&only!==episode.id)continue;
      const input=raw[episode.id];
      if(!input&&!only)continue;
      const parts=(input?.text??'').split(/[\s,，、;；]+/).filter(Boolean);
      const values=parts.map(parseTime);
      const invalid=values.findIndex(Number.isNaN);
      function reject(reason:string){
        switchTo(episode.id);
        setIssue(`第 ${i+1} 集：${reason}`);
        requestAnimationFrame(()=>document.getElementById('episode-points')?.focus());
      }
      if(!parts.length)return reject('请填写截图时间点，如 6、12.5 或 01:30。');
      if(invalid>=0)return reject(`无法识别「${parts[invalid]}」，请填秒数、分:秒或时:分:秒，最多保留三位小数。`);
      if(input?.frameId){
        if(values.length!==1)return reject('修改时请填写一个时间点，批量添加请先取消修改。');
        const index=frames.findIndex(f=>f.id===input.frameId&&f.episode===episode.id&&f.source!=='upload');
        if(index<0)return reject('要修改的时间点已移除，请取消修改后重新添加。');
        const [ms]=values;
        if(frames[index].ms!==ms){
          if(frames.some(f=>f.episode===episode.id&&f.ms===ms))return reject(`${time(ms,true)} 已存在，请换一个时间点。`);
          // 时间改变后旧截图和出处不再对应；封面继续跟随同一个图位。
          frames[index]={id:input.frameId,episode:episode.id,asset:episode.asset,ms,image:''};
          if(cover?.frameId===input.frameId)cover={frameId:input.frameId,image:'',name:`第 ${i+1} 集 · ${time(ms,true)}`};
          updated=true;
        }
        delete remaining[episode.id];
        continue;
      }
      for(const ms of new Set(values)){
        if(frames.some(f=>f.episode===episode.id&&f.ms===ms))continue;
        if(frames.length>=200)return reject('全作品最多保留 200 张图片或时间点。');
        frames.push({id:crypto.randomUUID(),episode:episode.id,asset:episode.asset,ms,image:''});
      }
      delete remaining[episode.id];
    }
    setIssue('');setRaw(remaining);
    if(!updated&&frames.length===draft.frames.length){if(only)setNotice('时间点已存在。');return draft}
    const order=(id:string)=>draft.episodes.findIndex(e=>e.id===id);
    if(!draft.fixedGalleryOrder)frames.sort((a,b)=>order(a.episode)-order(b.episode)||(a.ms??0)-(b.ms??0));
    const first=frames[0];
    cover??={frameId:first.id,image:first.image,name:`第 ${order(first.episode)+1} 集 · ${first.source==='photo'?frameLabel(first):time(first.ms,true)}`};
    const next={...draft,frames,cover,revision:crypto.randomUUID()};
    edit(next);
    if(only)setNotice(updated?'已更新时间点，提交后重新截帧。':`已添加 ${frames.length-draft.frames.length} 个时间点，提交后截帧。`);
    return next;
  }

  function readyToSubmit(next:Draft){
    if(!next.title.trim()||!slot.startsWith('single:')&&next.episodes.some(e=>!e.title.trim()))return '请填写作品和分集标题。';
    if(!next.cover)return '请从截图时间点选择封面，或上传海报。';
    if(next.permission==='付费'&&!(Number(next.metadata?.price)>0))return '请填写有效的站点价格。';
    return options.review.bunnyIssue;
  }

  function openReview(open:boolean){
    if(!open){setConfirming(false);return}
    const next=collect();
    if(!next)return;
    const problem=readyToSubmit(next);
    if(problem){
      setIssue(problem);
      if(problem===options.review.bunnyIssue)requestAnimationFrame(()=>document.getElementById('bunny-search')?.focus());
      return;
    }
    setConfirming(true);
  }

  async function commit(queue:boolean){
    if(lock.current||busy||active)return;
    const next=collect();if(!next)return;
    if(queue){
      const problem=readyToSubmit(next);
      if(problem){setIssue(problem);return}
    }
    lock.current=true;setSending(true);
    try{
      const version=queue&&!dirty&&next===draft&&savedVersion!==null?savedVersion:await save(next);
      if(!queue||!version)return;
      if(!target?.site||defaults===undefined)throw Error('请先核对发布目标与图片默认值。');
      const result=await submitPreparation(next.id,version,target,defaults,mode,retry);
      if(result.state!=='idle')options.onQueued(version);
      setInfo({...result,site:target.site,makePublic:mode});
      setNotice(result.state==='active'?`第 ${version} 版已加入发布队列，正在准备素材。`:`已找到第 ${version} 版原任务，请查看处理状态。`);
      if(result.state==='active'||result.state==='submitted')options.onSubmitted();
    }catch(e){setIssue((e as Error).message)}
    finally{lock.current=false;setSending(false);setAttempt(n=>n+1)}
  }

  const blocked=!!problem||!!target&&(!target.ready||!target.site||defaults===undefined);
  const cannotSubmit=busy||sending||active||blocked||!target||!!savedVersion&&!status;
  const action=mode?'提交并公开':'提交并存为站点草稿';
  const confirm=()=>{setConfirming(false);void commit(true)};
  const controls=formal&&<>
    <select aria-label="站点发布方式" disabled={busy||sending||active||retry||submitted} value={mode?'public':'draft'} onChange={e=>{setConfirming(false);choosePublicMode(e.target.value==='public')}}>
      <option value="public">公开发布</option><option value="draft">站点草稿</option>
    </select>
    {!submitted&&<Modal open={confirming} onOpenChange={openReview} label={retry?'重试前预览':'提交前预览'} className="submission-review"
      description={`${mode?'公开发布':'保存为站点草稿'} · ${target?.site} · ${sameVersion&&savedVersion?`第 ${savedVersion} 版`:'确认时保存新版本'}`}
      trigger={<Button variant="primary" disabled={cannotSubmit}>
        {active?'后台处理中':retry?'重试处理':action}</Button>}>
      {confirming&&<SubmissionPreview draft={draft} {...options.review} close={()=>setConfirming(false)}>
        {checking=>sameVersion&&savedVersion!==null&&target&&defaults!==undefined?
          <PreparationReview key={`${draft.id}:${savedVersion}:${mode}:${target.serviceRevision}:${defaults}`} workId={draft.id} version={savedVersion}
            makePublic={mode} defaults={defaults} serviceRevision={target.serviceRevision} disabled={cannotSubmit||checking} confirm={confirm}/>:
          <Button variant="primary" disabled={cannotSubmit||checking} onClick={confirm}>确认{action}</Button>}
      </SubmissionPreview>}
    </Modal>}
  </>;
  const progress=formal&&<>
    {blocked&&<div className="publish-warning" role="status">
      <strong>{problem?'发布状态读取失败':!target?.site?'站点未连接':'发布配置不完整'}，{active?'当前版本已锁定。':'可先存工作台草稿。'}</strong>
      {problem?<p>{problem}</p>:target&&!target.ready&&<PublishBlockers capability={target}/>}
      {defaults===undefined&&<p>请检查封面和截图的默认去向，重新读取图片默认值。</p>}
      <Button className="small" disabled={sending} onClick={()=>setAttempt(n=>n+1)}>重查发布配置与任务</Button>
    </div>}
    {!blocked&&target?.site&&<small>发布到 {target.site}</small>}
    {status&&status.state!=='idle'&&<div role="status">第 {status.version} 版 · {status.makePublic?'计划公开发布':'计划保存站点草稿'} · {status.stage}
      {status.state==='failed'&&<p>准备失败，本版尚未提交到站点。</p>}
      {status.error&&<PreparationError message={status.error}/>}
      {status.state==='submitted'&&<JobPanel key={status.version} workId={draft.id} fixedVersion={status.version}
        frozenSite={target?.site!==status.site?status.site:undefined}/>}
    </div>}
  </>;
  return {controls,progress,collect,commit,changeInput,editPoint,removePoint,unsaved:!sameVersion,
    canResave:status?.state==='failed',locked:sending||active||!!(formal&&savedVersion&&!status&&!problem)};
}

export function PointSource({asset}:{asset:Card}){
  const [message,setMessage]=useState<{url:string;location:string}>();
  const [copy,setCopy]=useState('');
  useEffect(()=>{
    if(!asset.real)return;
    const controller=new AbortController();
    fetch(`/api/assets/${encodeURIComponent(asset.id)}/message-link`,{signal:controller.signal,cache:'no-store'})
      .then(r=>r.ok?r.json():null).then(v=>{if(!controller.signal.aborted&&/^https:\/\/t\.me\/c\/[1-9]\d*\/[1-9]\d*$/.test(v?.url))setMessage(v)})
      .catch(()=>{});
    return ()=>controller.abort();
  },[asset.id,asset.real]);
  async function copyLink(){
    if(!message)return;
    try{await navigator.clipboard.writeText(message.url);setCopy('已复制消息链接。')}catch{setCopy(message.url)}
  }
  return <div className="point-source">
      <div className="point-thumb">{asset.real?<TelegramThumbnail assetId={asset.id}/>:<img src={asset.still} alt=""/>}
        <small>{asset.duration?time(asset.duration*1000,true):'时长未知'}</small></div>
      <div><strong title={asset.title}>{asset.title}</strong><p>{message?.location||asset.sourceName}</p>
        {message&&<div className="point-links">
          <Button variant="ghost" asChild><a href={message.url} target="_blank" rel="noreferrer"><ExternalLink size={14}/>打开 Telegram</a></Button>
          <Button variant="ghost" onClick={()=>void copyLink()}>复制链接</Button></div>}
        {copy&&<p role="status">{copy}</p>}
      </div>
  </div>;
}

export function PointInput({value,onChange,add,cancel,busy}:{value:string;onChange:(text:string)=>void;add:()=>void;cancel?:()=>void;busy:boolean}){
  const input=useRef<HTMLTextAreaElement>(null);
  function append(){input.current?.focus();add()}
  return <div className="point-form">
    <label htmlFor="episode-points"><Clock size={15}/> 截图时间点</label>
    <div className="point-entry"><textarea ref={input} id="episode-points" rows={1} value={value} onChange={e=>onChange(e.target.value)} disabled={busy}
      onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing&&e.nativeEvent.keyCode!==229){e.preventDefault();append()}}}
      aria-describedby="points-help" placeholder="6，12.5，01:30，1:20:30"/>
    <Button disabled={busy} onClick={append}>{cancel?'更新':'添加'}</Button>
    {cancel&&<Button variant="ghost" disabled={busy} onClick={cancel}>取消</Button>}</div>
    <small id="points-help">{cancel?'修改一个时间点，回车更新。提交后按新时间重新截帧。':'可填秒数、分:秒或时:分:秒，用逗号、空格或换行分隔。回车添加，点击时间修改。'}</small>
  </div>;
}
