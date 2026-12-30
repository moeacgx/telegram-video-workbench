import {useEffect,useRef,useState} from 'react';
import {Clock,ExternalLink,Eye} from 'lucide-react';
import {frameLabel,parseTime,time} from './model';
import type {Card,Draft,Frame} from './model';
import {Button,Modal} from './ui';
import {TelegramThumbnail} from './telegram-thumbnail';
import {readPreflight,readPublishCapability,submitPreparation} from './publication-api';
import type {PublishCapability} from './publication-api';
import {PublishBlockers} from './publication';
import {SubmissionPreview,type ReviewDetails} from './submission-preview';
import type {Slot} from './persist';

export type PointInputs=Record<string,{text:string;frameId?:string}>;
type Options={
  draft:Draft;raw:PointInputs;setRaw:(v:PointInputs)=>void;
  switchTo:(id:string)=>void;setIssue:(s:string)=>void;setNotice:(s:string)=>void;
  edit:(patch:Partial<Draft>)=>void;
  submitDraft:(draft:Draft)=>Promise<{slot:Slot;version:number}|undefined>;
  cleanupDraft:(slot:Slot,draftId:string,version:number)=>Promise<void>;
  busy:boolean;formal:boolean;defaults?:number;single:boolean;review:ReviewDetails;
  publicMode:boolean;choosePublicMode:(next:boolean)=>void;
  autoCoverReady?:boolean;
  prepareDraft?:(next:Draft)=>Draft;
  onSubmitted:()=>void;
};

export function useTimepoints(options:Options){
  const {draft,raw,setRaw,edit,setIssue,setNotice,switchTo,submitDraft,cleanupDraft,busy,formal,defaults,single}=options;
  const {publicMode,choosePublicMode}=options;
  const [target,setTarget]=useState<PublishCapability>();
  const [problem,setProblem]=useState('');
  const [attempt,setAttempt]=useState(0);
  const [sending,setSending]=useState(false);
  const [previewMode,setPreviewMode]=useState<'inspect'|'submit'|null>(null);
  const lock=useRef(false);

  useEffect(()=>{
    if(!formal)return;
    const controller=new AbortController(),{signal}=controller;
    readPublishCapability(signal).then(cap=>{
      if(signal.aborted)return;
      setProblem('');setTarget(cap);
    }).catch(e=>{if(!signal.aborted)setProblem((e as Error).message)});
    return ()=>controller.abort();
  },[formal,attempt]);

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
    // 单图封面可继续引用移出图集的 Telegram 图片，站点拼图只使用当前图集。
    if(isCover)cover=photoId&&!options.review.siteCover?{name:(draft.cover?.name||frame.name||'图片').slice(0,300),image:frame.image,photoId}:null;
    let photos=draft.photos;
    if(photoId&&photos){
      const used=frames.some(f=>f.photoId===photoId)||cover?.photoId===photoId
        ||(cover?.frameId&&frames.some(f=>f.id===cover.frameId&&f.photoId===photoId));
      if(!used)photos=photos.filter(photo=>photo.id!==photoId);
    }
    edit({frames,...(cover!==draft.cover?{cover}:{}),...(photos!==draft.photos?{photos}:{})});
    setIssue('');
    if(options.review.siteCover)setNotice('已移除该图片位置。');
    else if(isCover&&!photoId)setNotice('已移除封面时间点，请重新选择封面。');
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
    if(!options.review.siteCover)cover??={frameId:first.id,image:first.image,name:`第 ${order(first.episode)+1} 集 · ${first.source==='photo'?frameLabel(first):time(first.ms,true)}`};
    const next={...draft,frames,cover,revision:crypto.randomUUID()};
    edit(next);
    if(only)setNotice(updated?'已更新时间点，提交后重新截帧。':`已添加 ${frames.length-draft.frames.length} 个时间点，提交后截帧。`);
    return next;
  }

  function validationIssues(next:Draft):string[]{
    const list:string[]=[];
    if(!next.title.trim()||(!single&&!next.mergeEpisodes&&next.episodes.some(e=>!e.title.trim())))list.push('请填写作品和分集标题。');
    if(options.review.siteCover&&next.frames.length<5)list.push('憋佬仔斜切封面至少需要 5 张截图，请补充截图或改用单图封面。');
    if(!next.cover&&!(options.autoCoverReady&&next.frames.length>0))list.push(options.autoCoverReady?'请先填写截图时间点、上传截图，或手动上传一张封面。':'请从截图时间点选择封面，或上传海报。');
    if(next.permission==='付费'&&!(Number(next.metadata?.price)>0))list.push('请填写有效的站点价格。');
    if(options.review.bunnyIssue)list.push(options.review.bunnyIssue);
    return list;
  }

  function readyToSubmit(next:Draft){
    return validationIssues(next)[0]??'';
  }

  function openInspectPreview(){
    const hasTyped=draft.episodes.some(e=>raw[e.id]?.text?.trim());
    if(hasTyped){
      const collected=collect();
      if(!collected)return;
    }
    setPreviewMode('inspect');
  }

  function openSubmitReview(){
    const next=collect();
    if(!next)return;
    const problem=readyToSubmit(next);
    if(problem){
      setIssue(problem);
      if(problem===options.review.bunnyIssue)requestAnimationFrame(()=>document.getElementById('bunny-search')?.focus());
      return;
    }
    setPreviewMode('submit');
  }

  async function commit(){
    if(lock.current||busy)return;
    const collected=collect();if(!collected)return;
    const problem=readyToSubmit(collected);
    if(problem){setIssue(problem);return}
    const next=options.prepareDraft?options.prepareDraft(collected):collected;
    setPreviewMode(null);
    lock.current=true;setSending(true);
    let saved:{slot:Slot;version:number}|undefined;
    let queued=false;
    try{
      if(!target?.site||defaults===undefined)throw Error('请先核对发布目标与图片默认值。');
      saved=await submitDraft(next);
      if(!saved)return;
      const preflight=await readPreflight(next.id,saved.version,undefined,publicMode);
      const blockers=preflight.preparationBlockers??preflight.blockers;
      if(blockers.length){
        throw Error(blockers.join(' '));
      }
      if(preflight.defaultsRevision===null){
        throw Error('共享图片默认值尚未就绪，请重试。');
      }
      const result=await submitPreparation(next.id,saved.version,{...target,serviceRevision:preflight.serviceRevision},preflight.defaultsRevision,publicMode,false);
      if(result.state==='active'||result.state==='submitted'){
        queued=true;
        options.onSubmitted();
      }else{
        throw Error('本版未能进入发布队列，请重试。');
      }
    }catch(e){
      setNotice('');
      setIssue((e as Error).message);
    }finally{
      if(saved&&!queued)void cleanupDraft(saved.slot,next.id,saved.version);
      lock.current=false;setSending(false);setAttempt(n=>n+1);
    }
  }

  const blocked=!!problem||!!target&&(!target.ready||!target.site||defaults===undefined);
  const cannotSubmit=busy||sending||blocked||!target;
  const action=publicMode?'提交并公开':'提交并存为站点草稿';
  const currentIssues=validationIssues(draft);
  const controls=<>
    <Button disabled={busy||sending} onClick={openInspectPreview}><Eye size={15}/>发布预览</Button>
    {formal&&<>
      <select aria-label="站点发布方式" disabled={busy||sending} value={publicMode?'public':'draft'} onChange={e=>{setPreviewMode(null);choosePublicMode(e.target.value==='public')}}>
        <option value="public">公开发布</option><option value="draft">站点草稿</option>
      </select>
      <Button variant="primary" disabled={cannotSubmit} onClick={openSubmitReview}>
        {sending?'正在提交…':action}
      </Button>
    </>}
    <Modal open={previewMode!==null} onOpenChange={open=>{if(!open)setPreviewMode(null)}}
      label={previewMode==='submit'?'提交前预览':'发布预览'} className="submission-review"
      description={`${publicMode?'公开发布':'保存为站点草稿'}${target?.site?` · ${target.site}`:''}`}>
      {previewMode!==null&&<SubmissionPreview draft={draft} {...options.review} makePublic={publicMode}
        issues={previewMode==='inspect'?currentIssues:undefined} close={()=>setPreviewMode(null)}>
        {checking=>formal&&!currentIssues.length&&<Button variant="primary" disabled={cannotSubmit||checking} onClick={()=>void commit()}>确认{action}</Button>}
      </SubmissionPreview>}
    </Modal>
  </>;
  const progress=formal&&<>
    {blocked&&<div className="publish-warning" role="status">
      <strong>{problem?'发布状态读取失败':!target?.site?'站点未连接':'发布配置不完整'}</strong>
      {problem?<p>{problem}</p>:target&&!target.ready&&<PublishBlockers capability={target}/>}
      {defaults===undefined&&<p>请检查封面和截图的默认去向，重新读取图片默认值。</p>}
      <Button className="small" disabled={sending} onClick={()=>setAttempt(n=>n+1)}>重查发布配置</Button>
    </div>}
    {!blocked&&target?.site&&<small>发布到 {target.site}</small>}
  </>;
  return {controls,progress,collect,changeInput,editPoint,removePoint,locked:sending};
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
