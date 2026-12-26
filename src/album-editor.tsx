import {useEffect,useRef,useState} from 'react';
import type {DragEvent} from 'react';
import {AlertCircle,ArrowDown,ArrowUp,Check,Eye,GripVertical,Images,Maximize2,Pencil,Search,Send,SlidersHorizontal,Trash2,X} from 'lucide-react';
import {reorder} from './model';
import type {Card,Draft,DraftPhoto} from './model';
import {Button,Modal} from './ui';
import {WorkTitleInput} from './work-title-input';
import {modelCandidates,workTitleParts} from './work-title';
import {matchModels,normalizeModelText} from './model-match';
import {albumPersonIds,needsAlbumPersonMatch,toggleAlbumPerson} from './album-people';
import {useSiteDirectory} from './push';
import {readPreflight,readPublishCapability,submitPreparation} from './publication-api';
import type {PublishCapability,SharedImageDefaults} from './publication-api';
import type {Slot} from './persist';
import {TelegramThumbnail} from './telegram-thumbnail';
import {PhotoLightbox,type PhotoLightboxItem} from './photo-lightbox';
import {AlbumSubmissionPreview} from './submission-preview';

export type AlbumEditorProps={
  draft:Draft;
  formal:boolean;
  busy:boolean;notice:string;issue:string;
  cardOf:(id:string)=>Card;
  edit:(patch:Partial<Draft>,keepKeys?:boolean)=>void;
  setNotice:(s:string)=>void;setIssue:(s:string)=>void;
  submitDraft:(draft:Draft)=>Promise<{slot:Slot;version:number}|undefined>;
  cleanupDraft:(slot:Slot,draftId:string,version:number)=>Promise<void>;
  onSubmitted:(draft:Draft)=>void;
  sharedSettings:SharedImageDefaults|null;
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

export function AlbumEditor({draft:D,formal,busy:saving,notice,issue,cardOf,edit,setNotice,setIssue,submitDraft,cleanupDraft,onSubmitted,sharedSettings,publicMode,choosePublicMode}:AlbumEditorProps){
  const photos=D.photos??[];
  const coverIndex=Math.min(Math.max(D.coverIndex??0,0),Math.max(photos.length-1,0));
  const [submitting,setSubmitting]=useState(false);
  const [blockers,setBlockers]=useState<string[]>([]);
  const [capSite,setCapSite]=useState<string|undefined>();
  const [personQuery,setPersonQuery]=useState('');
  const [previewMode,setPreviewMode]=useState<'inspect'|'submit'|null>(null);
  const [lightbox,setLightbox]=useState<number|null>(null);
  const submitAbort=useRef<AbortController|null>(null);
  const autoMatched=useRef(false);
  useEffect(()=>()=>{submitAbort.current?.abort()},[]);

  const {directory,refreshCatalog}=useSiteDirectory(formal);
  const personDimension=directory.kind==='ready'?directory.value.dimensions.find(item=>item.key==='person'):undefined;
  const personOptions=personDimension?.isActive?personDimension.options.filter(option=>option.isActive):[];
  const personIds=albumPersonIds(D.metadata);
  const activePersonIds=new Set(personOptions.map(option=>option.id));
  const stalePersonIds=personIds.filter(id=>!activePersonIds.has(id));

  const locked=saving||submitting;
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

  useEffect(()=>{
    if(!formal)return;
    const abort=new AbortController();
    readPublishCapability(abort.signal).then(capability=>{
      if(!abort.signal.aborted)setCapSite(capability.site??undefined);
    }).catch(()=>{});
    return ()=>abort.abort();
  },[formal]);

  // 自动匹配博主一次；手动清空会保存 []，不再回填。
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

  function validationIssues():string[]{
    const list:string[]=[];
    const title=D.title.trim();
    if(!title)list.push('请填写相册标题。');
    else if(title.length>200)list.push('相册标题最多 200 个字符。');
    if(!photos.length)list.push('相册至少需要保留一张图片。');
    if(!personIds.length)list.push('请至少选择一位博主。');
    return list;
  }

  function openSubmitReview(){
    if(locked)return;
    const issues=validationIssues();
    if(issues.length){setIssue(issues[0]);setNotice('');return}
    setIssue('');setBlockers([]);
    setPreviewMode('submit');
  }

  async function submit(){
    if(locked)return;
    const issues=validationIssues();
    if(issues.length){setIssue(issues[0]);setNotice('');return}
    setPreviewMode(null);
    const controller=new AbortController();
    submitAbort.current?.abort();
    submitAbort.current=controller;
    setSubmitting(true);setBlockers([]);setIssue('');setNotice('正在提交到发布队列…');
    let saved:{slot:Slot;version:number}|undefined;
    let queued=false;
    try{
      saved=await submitDraft(D);
      if(!saved||controller.signal.aborted)return;
      const preflight=await readPreflight(D.id,saved.version,controller.signal,publicMode);
      if(controller.signal.aborted)return;
      const reasons=[...new Set(preflight.preparationBlockers??preflight.blockers)];
      if(reasons.length){
        setBlockers(reasons);setNotice('');setIssue('预检未通过，尚未提交发布，请先处理提示问题。');return;
      }
      const capability=await readPublishCapability(controller.signal);
      if(controller.signal.aborted)return;
      setCapSite(capability.site??undefined);
      if(!capability.albumReady){
        const missing=capability.albumConfigurationMissing?.length
          ?capability.albumConfigurationMissing
          :capability.albumContractBlockers?.length?capability.albumContractBlockers:['相册发布能力尚未就绪。'];
        setBlockers([...new Set(missing)]);setNotice('');setIssue('相册发布能力未就绪，尚未提交。');return;
      }
      if(!capability.site){setBlockers(['站点尚未配置，无法提交相册发布。']);setNotice('');return}
      if(preflight.defaultsRevision===null){setBlockers(['图片默认值尚未就绪，请重试。']);setNotice('');return}
      const result=await submitPreparation(D.id,saved.version,{...capability,site:capability.site} as PublishCapability,preflight.defaultsRevision,publicMode,false);
      if(controller.signal.aborted)return;
      if(result.state==='active'||result.state==='submitted'){
        queued=true;
        onSubmitted(D);
      }else{
        setNotice('');setIssue('相册未能进入发布队列，请重试。');
      }
    }catch(error){
      if(!controller.signal.aborted){setNotice('');setIssue((error as Error).message)}
    }finally{
      if(saved&&!queued)void cleanupDraft(saved.slot,D.id,saved.version);
      if(submitAbort.current===controller)submitAbort.current=null;
      setSubmitting(false);
    }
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
  const currentIssues=validationIssues();
  const lightboxItems:PhotoLightboxItem[]=photos.map(photo=>({
    assetId:photo.asset,
    title:photoTitle(photo),
    sourceName:cardOf(photo.asset).sourceName,
  }));
  const actionLabel=publicMode?'提交并公开':'提交并存为站点草稿';

  return <div className="workbench album-workbench">
    <div className="workbench-head">
      {locked&&<span className="badge warn" role="status">提交中</span>}
      <small>相册 · {photos.length} 张图片 · 封面第 {photos.length?coverIndex+1:0} 张 · 提交后由后台拉取原图并上传</small>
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
          <small>留空表示立即公开；提交时按本机时区转为带时区的 ISO 时间。保存为站点草稿时不提交定时公开时间。</small>
          <label className="album-check"><input type="checkbox" disabled={locked} checked={D.forceNoindex===true} onChange={event=>edit({forceNoindex:event.target.checked?true:undefined})}/><span>禁止搜索引擎索引（forceNoindex）</span></label>
          <label className="album-check"><input type="checkbox" disabled={locked} checked={D.skipWatermark===true} onChange={event=>edit({skipWatermark:event.target.checked?true:undefined})}/><span>本相册跳过水印（本次发布原图直出，不打画册水印）</span></label>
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
          <div className="section-title"><Images size={15}/><h2>图片（{photos.length}）</h2><small>拖动或点击箭头调整顺序；点击缩略图或「设为封面」选择封面</small></div>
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
                    {photo.image?<img src={photo.image} alt={title} loading="lazy"/>:<TelegramThumbnail assetId={photo.asset}/>}
                  </button>
                  <div className="album-photo-info">
                    <strong title={title}><span className="album-photo-index">{String(index+1).padStart(2,'0')}</span>{title}</strong>
                    <small>{isCover?'当前封面':'点击图片或「设为封面」可更换封面'}</small>
                    {isCover&&<em className="album-cover-badge">封面</em>}
                  </div>
                  <div className="album-photo-actions">
                    <span draggable={!locked} className="handle" title="拖动图片排序"><GripVertical size={14}/></span>
                    <Controls name={`图片 ${index+1}`} index={index} count={photos.length} move={to=>movePhoto(index,to)} disabled={locked}/>
                    <Button className="small" variant="ghost" disabled={locked} aria-label={`查看大图 ${title}`} onClick={()=>setLightbox(index)}><Maximize2 size={13}/>看大图</Button>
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
          {!formal&&<p className="hint">离线样机不能提交站点发布，可点击底部「发布预览」检查效果。</p>}
          {formal&&<p className="hint">相册图片将由后台拉取 Telegram 原图并上传到 Cloudflare R2（公开读取）。{capSite?`目标站点：${capSite}。`:''}</p>}
          {!!blockers.length&&<ul className="publish-checklist" role="alert">{blockers.map((reason,index)=><li key={`${index}:${reason}`}>{reason}</li>)}</ul>}
          {formal&&!blockers.length&&<p className="hint">可在底部点击「发布预览」核对标题、博主与图片顺序，再切换「站点草稿」或「公开发布」提交。</p>}
        </section>
      </aside>
    </div>
    <footer className="editor-actions">
      {(notice||issue)&&<AlbumFeedback notice={issue?'':notice} issue={issue}/>}
      <Button disabled={locked} onClick={()=>setPreviewMode('inspect')}><Eye size={15}/>发布预览</Button>
      <select aria-label="站点发布方式" disabled={!formal||locked}
        value={publicMode?'public':'draft'} onChange={event=>choosePublicMode(event.target.value==='public')}>
        <option value="public">公开发布</option><option value="draft">站点草稿</option>
      </select>
      <Button variant="primary" disabled={locked||!formal} onClick={openSubmitReview}><Send size={15}/>{submitting?'正在提交…':actionLabel}</Button>
    </footer>
    <Modal open={previewMode!==null} onOpenChange={open=>{if(!open)setPreviewMode(null)}} className="submission-review"
      label={previewMode==='submit'?'提交前预览':'发布预览'}
      description={`${publicMode?'公开发布':'保存为站点草稿'}${capSite?` · ${capSite}`:''} · 共 ${photos.length} 张图片`}>
      {previewMode!==null&&<AlbumSubmissionPreview draft={D} people={selectedPeople} stalePeople={stalePersonIds}
        images={sharedSettings} makePublic={publicMode} site={capSite} cardOf={cardOf}
        issues={previewMode==='inspect'?currentIssues:undefined} close={()=>setPreviewMode(null)}>
        {formal&&!currentIssues.length&&<Button variant="primary" disabled={locked} onClick={()=>void submit()}>确认{actionLabel}</Button>}
      </AlbumSubmissionPreview>}
    </Modal>
    <PhotoLightbox items={lightboxItems} index={lightbox??0} open={lightbox!==null}
      onOpenChange={open=>{if(!open)setLightbox(null)}}
      onIndexChange={index=>setLightbox(index)}/>
  </div>;
}
