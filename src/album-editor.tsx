import {useEffect,useRef,useState} from 'react';
import type {DragEvent} from 'react';
import {AlertCircle,ArrowDown,ArrowUp,Check,GripVertical,Images,Pencil,Save,Search,Send,SlidersHorizontal,Trash2,X} from 'lucide-react';
import {reorder} from './model';
import type {Card,Draft,DraftPhoto} from './model';
import {Button,Modal} from './ui';
import {WorkTitleInput} from './work-title-input';
import {modelCandidates,workTitleParts} from './work-title';
import {matchModels,normalizeModelText} from './model-match';
import {albumPersonIds,needsAlbumPersonMatch,toggleAlbumPerson} from './album-people';
import {useSiteDirectory} from './push';
import {readPreflight,readPreparation,readPublishCapability,submitPreparation} from './publication-api';
import type {Preparation,PublishCapability} from './publication-api';
import {JobPanel} from './publication';
import {PreparationError} from './submission-preview';

export type AlbumEditorProps={
  draft:Draft;target:{kind:'album';id:string};
  server:boolean;formal:boolean;savedVersion:number|null;
  busy:boolean;dirty:boolean;notice:string;issue:string;
  cardOf:(id:string)=>Card;
  edit:(patch:Partial<Draft>,keepKeys?:boolean)=>void;
  setNotice:(s:string)=>void;setIssue:(s:string)=>void;
  save:(draft:Draft)=>Promise<number|undefined>;
  onQueued:(version:number)=>void;
  onSubmittedAssets:(draft:Draft)=>void;
  onDeleteDraft:()=>Promise<void>|void;
  publicMode:boolean;choosePublicMode:(next:boolean)=>void;
};

const dragType='application/x-winter-album-photo';

function pad(value:number){return String(value).padStart(2,'0')}
function localDateTime(iso?:string){
  if(!iso)return '';
  const date=new Date(iso);
  if(Number.isNaN(date.getTime()))return '';
  return `${date.getFullYear()}-${pad(date.getMonth()+1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
function isoFromLocal(value:string){
  if(!value)return undefined;
  const date=new Date(value);
  return Number.isNaN(date.getTime())?undefined:date.toISOString();
}

function Controls({name,index,count,move,disabled}:{name:string;index:number;count:number;move:(to:number)=>void;disabled:boolean}){
  return <div className="sort-controls">
    <Button className="icon" variant="ghost" aria-label={`${name}前移`} disabled={disabled||!index} onClick={()=>move(index-1)}><ArrowUp size={14}/></Button>
    <Button className="icon" variant="ghost" aria-label={`${name}后移`} disabled={disabled||index===count-1} onClick={()=>move(index+1)}><ArrowDown size={14}/></Button>
  </div>;
}

function AlbumFeedback({notice,issue}:{notice:string;issue:string}){
  return <div className="feedback" aria-live="polite"><span role="status">{notice&&<><Check size={14}/>{notice}</>}</span>{issue&&<span role="alert"><AlertCircle size={14}/>{issue}</span>}</div>;
}

export function AlbumEditor({draft:D,target,server,formal,savedVersion,busy:saving,dirty,notice,issue,cardOf,edit,setNotice,setIssue,save,onQueued,onSubmittedAssets,onDeleteDraft,publicMode,choosePublicMode}:AlbumEditorProps){
  const photos=D.photos??[];
  const coverIndex=Math.min(Math.max(D.coverIndex??0,0),Math.max(photos.length-1,0));
  const [submitting,setSubmitting]=useState(false);
  const [prep,setPrep]=useState<(Preparation&{site?:string})|null>(null);
  const [blockers,setBlockers]=useState<string[]>([]);
  const [capSite,setCapSite]=useState<string|undefined>();
  const [deleteOpen,setDeleteOpen]=useState(false);
  const [deleteError,setDeleteError]=useState('');
  const [personQuery,setPersonQuery]=useState('');
  const notified=useRef(false);
  const submitAbort=useRef<AbortController|null>(null);
  const autoMatched=useRef(false);
  useEffect(()=>()=>{submitAbort.current?.abort()},[]);

  const {directory,refreshCatalog}=useSiteDirectory(formal);
  const personDimension=directory.kind==='ready'?directory.value.dimensions.find(item=>item.key==='person'):undefined;
  const personOptions=personDimension?.isActive?personDimension.options.filter(option=>option.isActive):[];
  const personIds=albumPersonIds(D.metadata);
  const activePersonIds=new Set(personOptions.map(option=>option.id));
  const stalePersonIds=personIds.filter(id=>!activePersonIds.has(id));

  const active=prep?.state==='active';
  const shownPrep=prep&&(prep.state==='active'||prep.version===savedVersion)?prep:null;
  const locked=saving||submitting||active;
  const status=prep?.version===savedVersion?prep:undefined;
  const retry=!dirty&&status?.state==='failed';
  const submitted=!dirty&&status?.state==='submitted';
  const mode=(retry||submitted||active)?(status?.makePublic??prep?.makePublic)===true:publicMode;
  const titleParts=workTitleParts([D.title]);
  const selectedPeople=personOptions.filter(option=>personIds.includes(option.id)).map(option=>option.name);
  const personFilter=normalizeModelText(personQuery);
  const personSearch=personQuery.trim().toLowerCase();
  const filteringPeople=!!personSearch;
  const visiblePeople=personOptions.filter(option=>!filteringPeople
    ||normalizeModelText(option.name).includes(personFilter)
    ||option.id.toLowerCase().includes(personSearch)
    ||(option.slug?.toLowerCase().includes(personSearch)??false));
  const visibleStale=stalePersonIds.filter(id=>!filteringPeople||id.toLowerCase().includes(personSearch));

  // 只为从未选择过博主的草稿自动匹配一次；手动清空会保存 []，重开不再回填。
  useEffect(()=>{
    if(autoMatched.current||locked||directory.kind!=='ready'||!needsAlbumPersonMatch(D.metadata))return;
    const texts=[D.title];
    for(const photo of photos){
      const card=cardOf(photo.asset);
      texts.push(card.title,card.sourceName,card.topicName??'',card.sourceText??'');
    }
    const matched=matchModels(modelCandidates(texts),personOptions).best;
    if(!matched)return;
    autoMatched.current=true;
    edit({metadata:{...D.metadata,personIds:[matched.id]}});
  },[locked,directory.kind,personOptions,personIds.length,D.metadata,D.title,photos,cardOf,edit]);

  useEffect(()=>{
    if(!formal||savedVersion===null)return;
    const abort=new AbortController();
    Promise.all([readPublishCapability(abort.signal),readPreparation(D.id,savedVersion,abort.signal)]).then(([capability,status])=>{
      if(abort.signal.aborted)return;
      setCapSite(capability.site??undefined);
      if(status.state!=='idle')setPrep({...status,site:status.site??capability.site??undefined});
    }).catch(()=>{});
    return ()=>abort.abort();
  },[formal,D.id,savedVersion]);

  useEffect(()=>{
    if(!prep||prep.state!=='active')return;
    const version=prep.version;
    let live=true;
    const abort=new AbortController();
    let timer:number|undefined;
    async function read(){
      try{
        const next=await readPreparation(D.id,version,abort.signal);
        if(!live||abort.signal.aborted)return;
        setPrep(previous=>previous?{...previous,...next,site:next.site??previous.site}:previous);
        if(next.state==='active')timer=window.setTimeout(read,3000);
        else if(next.state==='submitted'){setIssue('');setNotice(`第 ${version} 版已提交到发布队列（${next.makePublic===false?'等待上传并保存为站点草稿':'等待上传并公开'}）。`)}
        else if(next.state==='failed')setNotice('');
      }catch(error){
        if(!live||abort.signal.aborted)return;
        setIssue(`读取发布准备状态失败：${(error as Error).message}`);
        timer=window.setTimeout(read,3000);
      }
    }
    void read();
    return ()=>{live=false;abort.abort();if(timer)window.clearTimeout(timer)};
  },[prep?.state,prep?.version,D.id]);

  function validate(){
    const title=D.title.trim();
    if(!title)return '请填写相册标题。';
    if(title.length>200)return '相册标题最多 200 个字符。';
    if(!photos.length)return '相册至少需要保留一张图片。';
    if(!personIds.length)return '请至少选择一位博主。';
    return '';
  }

  async function saveDraft(){
    if(locked)return;
    if(D.title.trim().length>200){setIssue('相册标题最多 200 个字符。');return}
    setBlockers([]);
    await save(D);
  }

  async function submit(){
    if(locked)return;
    const problem=validate();
    if(problem){setIssue(problem);setNotice('');return}
    const controller=new AbortController();
    submitAbort.current?.abort();
    submitAbort.current=controller;
    setSubmitting(true);setBlockers([]);setIssue('');setNotice('');
    try{
      const version=!dirty&&savedVersion!==null?savedVersion:await save(D);
      if(!version||controller.signal.aborted)return;
      const preflight=await readPreflight(D.id,version,controller.signal,mode);
      if(controller.signal.aborted)return;
      const reasons=[...new Set([...(preflight.preparationBlockers??[]),...preflight.blockers])];
      if(reasons.length){
        setBlockers(reasons);setNotice('预检未通过，尚未提交发布。请先处理下列问题。');return;
      }
      const capability=await readPublishCapability(controller.signal);
      if(controller.signal.aborted)return;
      setCapSite(capability.site??undefined);
      if(!capability.albumReady){
        const missing=capability.albumConfigurationMissing?.length
          ?capability.albumConfigurationMissing
          :capability.albumContractBlockers?.length?capability.albumContractBlockers:['相册发布能力尚未就绪。'];
        setBlockers([...new Set(missing)]);setNotice('相册发布能力未就绪，尚未提交。');return;
      }
      if(!capability.site){setBlockers(['站点尚未配置，无法提交相册发布。']);return}
      if(preflight.defaultsRevision===null){setBlockers(['图片默认值尚未就绪，请重试。']);return}
      if(preflight.alreadyQueued||!preflight.canQueue){
        setPrep({version,state:preflight.alreadyQueued?'submitted':'failed',site:capability.site,makePublic:mode,
          ...(preflight.alreadyQueued?{}:{error:'当前版本暂时不能提交发布。'})});
        if(preflight.alreadyQueued){setNotice(`该版本已提交到发布队列（${mode?'等待上传并公开':'等待上传并保存为站点草稿'}），请查看发布任务。`);if(!notified.current){notified.current=true;onSubmittedAssets(D);onQueued(version)}}
        else setNotice('');
        return;
      }
      const retrying=prep?.state==='failed'&&prep.version===version;
      const result=await submitPreparation(D.id,version,{...capability,site:capability.site} as PublishCapability,preflight.defaultsRevision,mode,retrying);
      if(controller.signal.aborted)return;
      setPrep({...result,site:result.site??capability.site??undefined,makePublic:result.makePublic??mode});
      if(result.state!=='idle'){
        onQueued(version);
        if(!notified.current){notified.current=true;onSubmittedAssets(D)}
      }
      if(result.state==='submitted')setNotice(`第 ${version} 版已提交到发布队列（${mode?'等待上传并公开':'等待上传并保存为站点草稿'}）。`);
      else if(result.state==='active')setNotice(`第 ${version} 版已加入发布队列，正在准备${mode?'公开':'站点草稿'}素材。`);
      else if(result.state==='failed')setNotice('');
      else setNotice('发布准备尚未开始。');
    }catch(error){
      if(!controller.signal.aborted){setNotice('');setIssue((error as Error).message)}
    }finally{
      if(submitAbort.current===controller)submitAbort.current=null;
      setSubmitting(false);
    }
  }

  async function confirmDelete(){
    if(locked)return;
    setDeleteError('');
    try{await onDeleteDraft();setDeleteOpen(false)}
    catch(error){setDeleteError((error as Error).message)}
  }

  function setCover(index:number){
    if(locked||index===coverIndex)return;
    edit({coverIndex:index});
  }
  function movePhoto(from:number,to:number){
    if(locked||from===to||from<0||to<0||from>=photos.length||to>=photos.length)return;
    const coverId=photos[coverIndex]?.id;
    const next=reorder(photos,from,to);
    const nextCover=coverId?next.findIndex(photo=>photo.id===coverId):0;
    edit({photos:next,coverIndex:nextCover<0?0:nextCover});
  }
  function removePhoto(index:number){
    if(locked||photos.length<=1)return;
    const next=photos.filter((_,at)=>at!==index);
    let nextCover=coverIndex;
    if(index===coverIndex)nextCover=0;
    else if(index<coverIndex)nextCover=coverIndex-1;
    if(nextCover>=next.length)nextCover=Math.max(0,next.length-1);
    edit({photos:next,coverIndex:nextCover});
  }
  function photoTitle(photo:DraftPhoto){
    const title=cardOf(photo.asset).title;
    return title&&!title.startsWith('素材 ')?title:photo.name||title||'图片';
  }
  function togglePerson(id:string,checked:boolean){
    const {manually,personIds:next}=toggleAlbumPerson(D.metadata,id,checked);
    if(next.length>50){setIssue('相册最多选择 50 位博主。');return}
    edit({metadata:manually});
  }

  const schedule=localDateTime(D.publishedAt);
  const frozenSite=shownPrep?.site&&capSite&&shownPrep.site!==capSite?shownPrep.site:undefined;

  return <div className="workbench album-workbench">
    <div className="workbench-head">
      <span className={`badge ${dirty?'warn':'ok'}`} role="status">{locked?'处理中':dirty?'未保存':'已保存'}</span>
      <small>相册 · {photos.length} 张图片 · 封面第 {photos.length?coverIndex+1:0} 张</small>
    </div>
    <div className="editor-scroll">
      <article className="panel editor-group" inert={locked}>
        <section className="inspector-body">
          <div className="section-title"><Pencil size={15}/><h2>相册资料</h2></div>
          <WorkTitleInput key={D.id} title={D.title} busy={locked} original="" parts={titleParts}
            single={false} album photoCount={photos.length} durations={[]} people={selectedPeople} outfits={[]}
            onChange={title=>edit({title})}/>
          <label>简介<textarea rows={4} maxLength={20000} value={D.note} disabled={locked} placeholder="写一段相册介绍（最多 20000 字）" onChange={event=>edit({note:event.target.value})}/></label>
          <label>定时公开<input type="datetime-local" value={schedule} disabled={locked} onChange={event=>edit({publishedAt:isoFromLocal(event.target.value)})}/></label>
          <small>留空表示立即公开；保存时按本机时区转为带时区的 ISO 时间。保存为站点草稿时不提交定时公开时间。</small>
          <label className="album-check"><input type="checkbox" disabled={locked} checked={D.forceNoindex===true} onChange={event=>edit({forceNoindex:event.target.checked?true:undefined})}/><span>禁止搜索引擎索引（forceNoindex）</span></label>
        </section>
        <section className="album-people-panel">
          <div className="section-title"><SlidersHorizontal size={15}/><h2>博主</h2><small>已选 {personIds.length} 位 · 至少 1 位</small></div>
          {directory.kind==='loading'&&<p role="status">正在读取博主选项…</p>}
          {directory.kind==='error'&&<div className="push-line"><p role="alert">博主选项读取失败：{directory.message}</p><Button className="small" onClick={refreshCatalog}>重试</Button></div>}
          {directory.kind==='ready'&&!personOptions.length&&!stalePersonIds.length&&<p role="status">站点目录暂无可选的博主。</p>}
          {(!!personOptions.length||!!stalePersonIds.length)&&<>
            {!!personOptions.length&&<div className="site-tools album-people-tools">
              <label><Search size={15} aria-hidden="true"/><input type="search" aria-label="搜索博主" placeholder="搜索博主名称或 ID" value={personQuery} onChange={event=>setPersonQuery(event.target.value)}/></label>
              {filteringPeople&&<Button className="small" variant="ghost" disabled={locked} onClick={()=>setPersonQuery('')}>清空</Button>}
            </div>}
            <div className="site-choices album-people-list" role="group" aria-label="选择博主">
              {visiblePeople.map(option=>{
                const checked=personIds.includes(option.id);
                return <Button key={option.id} className="site-choice" title={`${option.name} · ${option.id}`} aria-pressed={checked} disabled={locked}
                  onClick={()=>togglePerson(option.id,!checked)}>
                  {checked&&<Check size={13} aria-hidden="true"/>}
                  <span>{option.name}</span>
                </Button>;
              })}
              {visibleStale.map(id=><Button key={id} className="site-choice stale" title={`已失效：${id}`} aria-pressed disabled={locked}
                onClick={()=>togglePerson(id,false)}>
                <X size={13} aria-hidden="true"/><span>已失效：{id}</span>
              </Button>)}
            </div>
            {filteringPeople&&!visiblePeople.length&&!visibleStale.length&&<p role="status">没有匹配的博主。</p>}
          </>}
          {!personIds.length&&directory.kind==='ready'&&!!personOptions.length&&<small role="status">请至少勾选一位博主后再提交发布。</small>}
        </section>
        <section className="album-photos">
          <div className="section-title"><Images size={15}/><h2>图片（{photos.length}）</h2><small>拖动或点击箭头调整顺序；点击图片或「设为封面」选择封面</small></div>
          {!photos.length?<p role="status">相册至少需要保留一张图片。</p>:
            <ol className="album-photo-list" data-testid="album-photos">
              {photos.map((photo,index)=>{
                const title=photoTitle(photo);
                const isCover=index===coverIndex;
                return <li key={photo.id} className={`album-photo ${isCover?'is-cover':''}`} tabIndex={0} draggable={!locked}
                  data-photo-id={photo.id} data-asset={photo.asset} aria-label={`第 ${index+1} 张图片 ${title}${isCover?'，封面':''}；按左右方向键移动`}
                  onKeyDown={event=>{if(event.target!==event.currentTarget)return;if(event.key==='ArrowLeft'&&index>0){event.preventDefault();movePhoto(index,index-1)}else if(event.key==='ArrowRight'&&index<photos.length-1){event.preventDefault();movePhoto(index,index+1)}}}
                  onDragStart={(event:DragEvent)=>{if(locked){event.preventDefault();return}event.dataTransfer.setData(dragType,photo.id);event.dataTransfer.effectAllowed='move'}}
                  onDragOver={event=>{if(!locked&&event.dataTransfer.types.includes(dragType))event.preventDefault()}}
                  onDrop={event=>{event.preventDefault();if(locked)return;const from=photos.findIndex(item=>item.id===event.dataTransfer.getData(dragType));if(from>=0)movePhoto(from,index)}}>
                  <button type="button" className="album-photo-thumb" disabled={locked} aria-pressed={isCover}
                    aria-label={`设第 ${index+1} 张图片「${title}」为封面`} title="点击设为封面" onClick={()=>setCover(index)}>
                    <img src={photo.image} alt={title} loading="lazy"/>
                  </button>
                  <div className="album-photo-info">
                    <strong title={title}><span className="album-photo-index">{String(index+1).padStart(2,'0')}</span>{title}</strong>
                    <small>{isCover?'当前封面':'点击图片或「设为封面」可更换封面'}</small>
                    {isCover&&<em className="album-cover-badge">封面</em>}
                  </div>
                  <div className="album-photo-actions">
                    <span draggable={!locked} className="handle" title="拖动图片排序"><GripVertical size={14}/></span>
                    <Controls name={`图片 ${index+1}`} index={index} count={photos.length} move={to=>movePhoto(index,to)} disabled={locked}/>
                    <Button className="small" variant="ghost" disabled={locked} aria-pressed={isCover} onClick={()=>setCover(index)}>{isCover?'封面':'设为封面'}</Button>
                    <Button className="icon danger" variant="ghost" disabled={locked||photos.length<=1} aria-label={`移除第 ${index+1} 张图片`}
                      title={photos.length<=1?'至少保留一张图片':'移除这张图片'} onClick={()=>removePhoto(index)}><Trash2 size={13}/></Button>
                  </div>
                </li>;
              })}
            </ol>}
        </section>
      </article>
      <aside className="panel editor-group album-publish-panel" aria-label="相册发布">
        <section className="editor-publish">
          <div className="section-title"><Send size={15}/><h2>相册发布</h2></div>
          {!formal&&<p className="hint">离线样机只保存本机草稿，不能提交站点发布。</p>}
          {formal&&!shownPrep&&<p className="hint">相册图片须保存到 Cloudflare R2（公开读取）。提交前会读取服务器预检，再按所选方式保存为站点草稿或公开发布。</p>}
          {shownPrep?.state==='active'&&<div className="publish-warning" role="status">
            <strong>第 {shownPrep.version} 版正在后台准备{shownPrep.makePublic===false?'站点草稿':'公开发布'}素材…</strong>
            <p>{shownPrep.stage||'正在准备图片与发布数据，请稍候。'}</p>
          </div>}
          {shownPrep?.state==='failed'&&<div className="publish-warning" role="alert">
            <strong>第 {shownPrep.version} 版{shownPrep.makePublic===false?'站点草稿':'公开发布'}准备失败，本版尚未提交到站点。</strong>
            {shownPrep.error?<PreparationError message={shownPrep.error}/>:<p>请检查图片与发布配置后重试。</p>}
          </div>}
          {shownPrep?.state==='submitted'&&<>
            <div className="publish-warning" role="status">
              <strong>第 {shownPrep.version} 版已提交到发布队列（{shownPrep.makePublic===false?'等待上传并保存为站点草稿':'等待上传并公开'}）。</strong>
              <p>上传与站点写入完成前，请以任务步骤状态为准。</p>
            </div>
            <JobPanel key={shownPrep.version} workId={D.id} fixedVersion={shownPrep.version} frozenSite={frozenSite}/>
          </>}
          {!!blockers.length&&<ul className="publish-checklist" role="alert">{blockers.map((reason,index)=><li key={`${index}:${reason}`}>{reason}</li>)}</ul>}
          {formal&&!shownPrep&&!blockers.length&&<p className="hint">站点与图片去向将在提交时核对；可在底部切换「站点草稿」或「公开发布」。</p>}
        </section>
      </aside>
    </div>
    <footer className="editor-actions">
      {(notice||issue)&&<AlbumFeedback notice={issue?'':notice} issue={issue}/>}
      <Button disabled={locked} onClick={()=>void saveDraft()}><Save size={15}/>存工作台草稿</Button>
      {server&&savedVersion!==null&&<Modal open={deleteOpen} onOpenChange={open=>{if(!locked){setDeleteOpen(open);if(open)setDeleteError('')}}}
        label="删除相册草稿？" description="删除服务器上的这份相册草稿；其中的图片列表与发布资料一并删除，素材、已发布记录和已上传图片附件不受影响。"
        trigger={<Button variant="ghost" disabled={locked}>删除草稿</Button>}>
        <p>删除后无法恢复。删除的只是当前版本的工作台草稿，素材仍保留在素材库。</p>
        {dirty&&<p className="recollect-warning" role="alert">当前有尚未保存的编辑，删除后这些修改也会丢失。</p>}
        {deleteError&&<p role="alert" className="recollect-warning">{deleteError}</p>}
        <footer className="actions"><Button variant="primary" disabled={locked} onClick={()=>void confirmDelete()}>{locked?'正在删除…':'确认删除草稿'}</Button></footer>
      </Modal>}
      <select aria-label="站点发布方式" disabled={!formal||locked||submitting||retry||submitted}
        value={mode?'public':'draft'} onChange={event=>choosePublicMode(event.target.value==='public')}>
        <option value="public">公开发布</option><option value="draft">站点草稿</option>
      </select>
      {!submitted&&<Button variant="primary" disabled={locked||!formal} onClick={()=>void submit()}><Send size={15}/>{active?'后台处理中':submitting?'正在提交…':retry?'重试处理':mode?'提交并公开':'提交并存为站点草稿'}</Button>}
    </footer>
  </div>;
}
