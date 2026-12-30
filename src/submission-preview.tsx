import {useEffect,useRef,useState} from 'react';
import type {ReactNode} from 'react';
import {Clock,ExternalLink,Images,Play} from 'lucide-react';
import type {Card,Draft,DraftPhoto,Frame} from './model';
import {time} from './model';
import {Button} from './ui';
import {TelegramThumbnail} from './telegram-thumbnail';
import {PhotoLightbox,type PhotoLightboxItem} from './photo-lightbox';
import {observeOriginalCache,readOriginalCache,type CacheState} from './original-cache';
import type {ImageRoute,ImageRoutes} from './routes';
import {getJobStatus,type PublishJob} from './publication-api';
import {selectedSiteOptions,useSiteDirectory} from './push';

export type ReviewDetails={
  bunnyName?:string;
  bunnyIssue:string;
  images:ImageRoutes|null;
  fields:{name:string;values:string[]}[];
  autoCoverName?:string;
  siteCover?:boolean;
};

type SourceCheck={ready:boolean;downloading?:boolean;error?:string};
type PreviewState={sources:Record<string,SourceCheck>;pictures:Record<string,string>;errors:Record<string,string>};

const PERMISSION_LABELS:Record<string,string>={FREE:'公开',VIP:'会员',PAY:'付费'};

function formatTime(value?:string|null){
  if(!value)return '';
  const date=new Date(value);
  return Number.isNaN(date.getTime())?value:date.toLocaleString('zh-CN',{hour12:false});
}

// 只在打开预览时检查。相同素材共用一次检查，封面和图集共用同一张截帧。
function usePreviewMedia(draft:Draft){
  const [media,setMedia]=useState<PreviewState>({sources:{},pictures:{},errors:{}});
  const [attempt,setAttempt]=useState(0);
  const retrieval=useRef<AbortController|null>(null);
  const [retrieving,setRetrieving]=useState('');
  const [retrievalError,setRetrievalError]=useState('');
  useEffect(()=>()=>retrieval.current?.abort(),[]);
  useEffect(()=>{
    const controller=new AbortController();
    const {signal}=controller;
    const urls:string[]=[];
    const assets=[...new Set(draft.episodes.map(e=>e.asset))];
    const ready=new Set<string>();
    async function check(){
      while(assets.length&&!signal.aborted){
        const asset=assets.shift()!;
        let status:SourceCheck;
        try{
          const {state,error}=await readOriginalCache(asset,signal);
          status={ready:state==='ready',downloading:state==='queued'||state==='claimed',
            error:state==='blocked'?error||'原片核验记录有冲突。':undefined};
          if(status.ready)ready.add(asset);
        }catch(error){
          status={ready:false,error:(error as Error).message};
        }
        if(!signal.aborted)setMedia(prev=>({...prev,sources:{...prev.sources,[asset]:status}}));
      }
    }
    async function preview(){
      await Promise.all([check(),check()]);
      const frames=draft.frames.filter(f=>!f.image&&f.ms!==null&&f.source!=='photo'&&f.source!=='upload'&&ready.has(f.asset));
      frames.sort((a,b)=>Number(b.id===draft.cover?.frameId)-Number(a.id===draft.cover?.frameId));
      for(const frame of frames){
        if(signal.aborted)return;
        try{
          const response=await fetch(`/api/assets/${encodeURIComponent(frame.asset)}/frame?ms=${frame.ms}&preview=true`,{
            method:'POST',cache:'no-store',signal:AbortSignal.any([signal,AbortSignal.timeout(30000)]),
          });
          if(!response.ok||!response.headers.get('Content-Type')?.startsWith('image/jpeg')){
            const body=await response.json().catch(()=>null);
            throw Error(typeof body?.detail==='string'?body.detail:'暂时无法预览此时间点。');
          }
          const image=await response.blob();
          if(signal.aborted)return;
          const url=URL.createObjectURL(image);
          urls.push(url);
          setMedia(prev=>({...prev,pictures:{...prev.pictures,[frame.id]:url}}));
        }catch(error){
          if(signal.aborted)return;
          setMedia(prev=>({...prev,errors:{...prev.errors,[frame.id]:(error as Error).message}}));
        }
      }
    }
    void preview();
    return ()=>{
      controller.abort();
      urls.forEach(url=>URL.revokeObjectURL(url));
    };
  },[draft.episodes,draft.frames,draft.cover?.frameId,attempt]);
  function refresh(){
    setRetrievalError('');
    setMedia({sources:{},pictures:{},errors:{}});
    setAttempt(n=>n+1);
  }
  async function retrieve(asset:string){
    if(retrieval.current)return;
    const controller=new AbortController();
    retrieval.current=controller;
    setRetrieving(asset);
    setRetrievalError('');
    const action=media.sources[asset].downloading?'read':'recover';
    function update(state:CacheState){
      if(state.kind==='cached')refresh();
      else if(state.kind!=='queued'&&state.kind!=='claimed')setRetrievalError(state.message||'原片暂未就绪，请重新检查。');
    }
    try{
      await observeOriginalCache(asset,action,controller.signal,update);
    }finally{
      retrieval.current=null;
      if(!controller.signal.aborted)setRetrieving('');
    }
  }
  return {media,refresh,retrieve,retrieving,retrievalError};
}

export function PreparationError({message}:{message:string}){
  const relay=message.includes('中转')||message.includes('投递');
  return <div className="preparation-error" role="alert">
    <p>{message==='素材还没有当前中转频道的已确认回执。'
      ?'Telegram 尚未确认视频送达当前中转频道，工作台暂时无法取得发布用原片。':message}</p>
    {relay&&<div className="push-line">
      <a href="#/tasks">查看采集任务与回执</a>
      {!message.includes('尚未发送')&&<a href="#/tasks?recovery=true">中转核对</a>}
    </div>}
  </div>;
}

function destination(route?:ImageRoute){
  if(!route)return '等待读取图片设置';
  const path=route.directory==='work'||!route.path?'按作品归档':`${route.path}${route.path.includes('{workId}')?'':'/w-作品编号'}`;
  return `${route.mode==='r2'?'Cloudflare R2':'站点'} · ${path} · WebP ${route.quality??82}`;
}

type PreviewProps=ReviewDetails&{
  draft:Draft;
  makePublic?:boolean;
  issues?:string[];
  children?:(blocked:boolean)=>ReactNode;
  close:()=>void;
};

export function SubmissionPreview({draft,bunnyName,bunnyIssue,images,fields,autoCoverName,siteCover,makePublic,issues,children,close}:PreviewProps){
  const {media,refresh,retrieve,retrieving,retrievalError}=usePreviewMedia(draft);
  const [playing,setPlaying]=useState('');
  const [playError,setPlayError]=useState(false);
  const [expanded,setExpanded]=useState('');
  const [lightbox,setLightbox]=useState<{items:PhotoLightboxItem[];index:number}|null>(null);
  const cover=siteCover?undefined:draft.frames.find(f=>f.id===draft.cover?.frameId);
  const coverPhoto=draft.cover?.photoId?(draft.photos??[]).find(p=>p.id===draft.cover?.photoId):undefined;
  const episodeNumbers=new Map(draft.episodes.map((episode,index)=>[episode.id,index+1]));
  const checking=draft.episodes.some(e=>!media.sources[e.asset]);
  const failed=Object.values(media.sources).some(s=>s.error);
  const pending=draft.frames.filter(f=>!f.image&&f.source!=='photo'&&f.source!=='upload'&&!media.pictures[f.id]&&!media.errors[f.id]);
  const pendingPhotos=draft.frames.filter(f=>f.source==='photo'&&!f.image).length+(coverPhoto&&!draft.cover?.image?1:0);
  const frameErrors=Object.keys(media.errors).length>0;
  const coverRoute=draft.routes?.cover??images?.cover;
  const shotRoute=draft.routes?.shots??images?.shots;
  const photoLightboxList:PhotoLightboxItem[]=(draft.photos??[]).map(p=>({assetId:p.asset,title:p.name||'Telegram 图片'}));

  function openPhotoZoom(assetId:string,title:string){
    const index=photoLightboxList.findIndex(item=>item.assetId===assetId);
    if(index>=0)setLightbox({items:photoLightboxList,index});
    else setLightbox({items:[{assetId,title}],index:0});
  }

  function picture(frame:Frame|undefined,alt:string){
    const url=frame?frame.image||media.pictures[frame.id]:draft.cover?.image;
    if(url)return <button type="button" className="review-photo" aria-label={`放大${alt}`} onClick={()=>setExpanded(url)}>
      <img src={url} alt={alt} loading="lazy"/>
    </button>;
    if(frame?.source==='photo'){
      return <button type="button" className="review-photo" aria-label={`查看大图 ${alt}`} onClick={()=>openPhotoZoom(frame.asset,frame.name||alt)}>
        <TelegramThumbnail assetId={frame.asset}/>
        <small>Telegram 原图</small>
      </button>;
    }
    if(!frame&&coverPhoto){
      return <button type="button" className="review-photo" aria-label={`查看大图 ${alt}`} onClick={()=>openPhotoZoom(coverPhoto.asset,draft.cover?.name||alt)}>
        <TelegramThumbnail assetId={coverPhoto.asset}/>
        <small>Telegram 原图</small>
      </button>;
    }
    if(!frame)return <span className="review-placeholder">{autoCoverName?`后台自动合成：${autoCoverName}`:'未选封面'}</span>;
    return <span className="review-placeholder">
      <TelegramThumbnail assetId={frame.asset}/>
      <small><Clock size={12}/>{time(frame.ms,true)} · {media.errors[frame.id]?'预览失败':media.sources[frame.asset]?.ready?'正在截帧':'待截帧'}</small>
    </span>;
  }

  return <>
    <div className="review-content">
      <section className="review-summary">
        <figure>
          {siteCover?<span className="review-placeholder">按图集顺序取前 {Math.min(draft.frames.length,8)} 张</span>:picture(cover,'作品封面')}
          <figcaption>{autoCoverName?`后台自动合成封面 · ${autoCoverName}${cover?`（C位：第 ${episodeNumbers.get(cover.episode)} 集）`:''}`:`封面${cover?` · 第 ${episodeNumbers.get(cover.episode)} 集`:''}`}</figcaption>
        </figure>
        <div>
          <h3>{draft.title.trim()||'未填写标题'}</h3>
          <p className="review-note">{draft.note||'未填写简介'}</p>
          <dl>
            {makePublic!==undefined&&<><dt>发布方式</dt><dd>{makePublic?'公开发布':'保存为站点草稿'}</dd></>}
            {draft.mergeEpisodes&&draft.episodes.length>=2&&<><dt>视频合成</dt><dd>合并为单集发布（{draft.episodes.length} 段按序拼接，画幅不一致自动补黑边）</dd></>}
            <dt>观看权限</dt><dd>{draft.permission}{draft.permission==='付费'&&` · ${draft.metadata?.price||'未填价格'}`}</dd>
            {draft.date&&<><dt>源更新日</dt><dd>{draft.date}</dd></>}
            <dt>Bunny 合集</dt><dd>{bunnyName||'未选择'}</dd>
            {fields.map(field=><div className="review-field" key={field.name}>
              <dt>{field.name}</dt><dd>{field.values.join('、')}</dd>
            </div>)}
          </dl>
        </div>
      </section>
      {expanded&&<button type="button" className="review-large" onClick={()=>setExpanded('')} aria-label="收起大图">
        <img src={expanded} alt="大图预览"/><span>点击收起</span>
      </button>}
      <section>
        <div className="review-heading"><h3>{draft.mergeEpisodes&&draft.episodes.length>=2?`视频 · ${draft.episodes.length} 段将合并为 1 集`:`视频 · ${draft.episodes.length} 集`}</h3>
          <Button className="small" disabled={checking||!!retrieving} onClick={refresh}>重新检查原片</Button>
        </div>
        <ol className="review-episodes">{draft.episodes.map((episode,index)=>{
          const source=media.sources[episode.asset];
          return <li key={episode.id}>
            <div className="review-heading">
              <span>第 {index+1} 集 · {episode.title||draft.title}</span>
              <Button variant="ghost" className="small" onClick={()=>{
                setPlaying(playing===episode.id?'':episode.id);
                setPlayError(false);
              }}><Play size={13}/>{playing===episode.id?'收起视频':'预览视频'}</Button>
            </div>
            {source?.error?<PreparationError message={source.error}/>:
              <small>{!source?'正在核对中转记录…':source.ready?'原片已就绪':'中转已确认，提交后后台获取原片'}</small>}
            {source&&!source.ready&&!source.error&&<Button className="small" variant="ghost" disabled={!!retrieving}
              onClick={()=>void retrieve(episode.asset)}>
              {retrieving===episode.asset?'正在获取原片…':source.downloading?'等待原片并预览':'获取原片并预览'}
            </Button>}
            {playing===episode.id&&<>{playError?<p role="alert">这集暂时无法播放，请核对素材与中转状态。</p>:
              <video controls playsInline autoPlay src={`/api/assets/${encodeURIComponent(episode.asset)}/preview`}
                onError={()=>setPlayError(true)}/>}</>}
          </li>;
        })}</ol>
        {retrievalError&&<PreparationError message={retrievalError}/>}
      </section>
      <section>
        <h3>图集 · {draft.frames.length} 张</h3>
        {pending.length>0&&<p role="status">还有 {pending.length} 张待截帧。带时间标记的缩略图为素材预览，提交后按标注时间截取。</p>}
        {pendingPhotos>0&&<p role="status">含 {pendingPhotos} 张 Telegram 图片，提交后由后台自动拉取原图。</p>}
        <ol className="review-gallery">{draft.frames.map((frame,index)=><li key={frame.id}>
          {picture(frame,`图 ${index+1}`)}
          <small>图 {index+1} · 第 {episodeNumbers.get(frame.episode)} 集{frame.id===cover?.id&&' · 封面'}</small>
          <small>{frame.ms===null?frame.name:time(frame.ms,true)}</small>
          {media.errors[frame.id]&&<p role="alert">{media.errors[frame.id]}</p>}
        </li>)}</ol>
      </section>
      <section>
        <dl><dt>封面上传</dt><dd>{siteCover?'憋佬仔站点合成':destination(coverRoute)}</dd><dt>图集上传</dt><dd>{destination(shotRoute)}</dd></dl>
        {((!siteCover&&coverRoute?.mode==='r2')||shotRoute?.mode==='r2')&&<p>上传到公开 R2 桶的图片可能先于作品公开。</p>}
      </section>
    </div>
    <div className="review-actions">
      {!!issues?.length&&<ul className="publish-checklist" role="alert">{issues.map(item=><li key={item}>{item}</li>)}</ul>}
      {bunnyIssue&&!issues?.includes(bunnyIssue)&&<p role="alert">{bunnyIssue}</p>}
      {failed&&<p role="alert">有分集无法取得原片，请查看上方原因，处理后重新检查。</p>}
      {frameErrors&&<p role="alert">部分时间点无法预览，请核对图集中的提示。</p>}
      <div className="push-line"><Button onClick={close}>返回编辑</Button>
        {children?.(checking||failed||!!bunnyIssue)}
      </div>
    </div>
    <PhotoLightbox items={lightbox?.items??[]} index={lightbox?.index??0} open={!!lightbox}
      onOpenChange={open=>{if(!open)setLightbox(null)}}
      onIndexChange={index=>setLightbox(current=>current?{...current,index}:current)}/>
  </>;
}

type AlbumPreviewProps={
  draft:Draft;
  people:string[];
  stalePeople?:string[];
  images:ImageRoutes|null;
  makePublic:boolean;
  site?:string;
  cardOf:(id:string)=>Card;
  issues?:string[];
  children?:ReactNode;
  close:()=>void;
};

export function AlbumSubmissionPreview({draft,people,stalePeople=[],images,makePublic,site,cardOf,issues,children,close}:AlbumPreviewProps){
  const photos=draft.photos??[];
  const coverIndex=Math.min(Math.max(draft.coverIndex??0,0),Math.max(photos.length-1,0));
  const coverPhoto=photos[coverIndex];
  const [expanded,setExpanded]=useState('');
  const [lightbox,setLightbox]=useState<number|null>(null);
  const coverRoute=draft.routes?.cover??images?.cover;
  const pendingCount=photos.filter(photo=>!photo.image).length;

  const titleOf=(photo:DraftPhoto)=>{
    const title=cardOf(photo.asset).title;
    return title&&!title.startsWith('素材 ')?title:photo.name||title||'图片';
  };
  const lightboxItems:PhotoLightboxItem[]=photos.map(photo=>({
    assetId:photo.asset,
    title:titleOf(photo),
    sourceName:cardOf(photo.asset).sourceName,
  }));

  function renderPhoto(photo:DraftPhoto|undefined,index:number,alt:string){
    if(!photo)return <span className="review-placeholder">暂无图片</span>;
    if(photo.image){
      return <button type="button" className="review-photo" aria-label={`放大${alt}`} onClick={()=>setExpanded(photo.image)}>
        <img src={photo.image} alt={alt} loading="lazy"/>
      </button>;
    }
    return <button type="button" className="review-photo" aria-label={`查看大图 ${alt}`} onClick={()=>setLightbox(index)}>
      <TelegramThumbnail assetId={photo.asset}/>
    </button>;
  }

  return <>
    <div className="review-content">
      <section className="review-summary">
        <figure>
          {renderPhoto(coverPhoto,coverIndex,'相册封面')}
          <figcaption>封面 · 第 {photos.length?coverIndex+1:0} / {photos.length} 张</figcaption>
        </figure>
        <div>
          <div className="review-badges">
            <span className="tag primary">图片相册</span>
            <span className="tag">{makePublic?'公开发布':'保存为站点草稿'}</span>
          </div>
          <h3>{draft.title.trim()||'未填写相册标题'}</h3>
          <p className="review-note">{draft.note||'未填写简介'}</p>
          <dl>
            <dt>博主</dt><dd>{[...people,...stalePeople.map(id=>`已失效：${id}`)].join('、')||'未选择'}</dd>
            <dt>定时公开</dt><dd>{!makePublic?'保存为站点草稿时不定时':draft.publishedAt?formatTime(draft.publishedAt):'立即公开'}</dd>
            <dt>搜索引擎</dt><dd>{draft.forceNoindex?'禁止索引（forceNoindex）':'默认允许'}</dd>
            {site&&<><dt>目标站点</dt><dd>{site}</dd></>}
            <dt>图片去向</dt><dd>{destination(coverRoute)}</dd>
          </dl>
        </div>
      </section>
      {expanded&&<button type="button" className="review-large" onClick={()=>setExpanded('')} aria-label="收起大图">
        <img src={expanded} alt="大图预览"/><span>点击收起</span>
      </button>}
      <section>
        <h3>相册图片 · {photos.length} 张</h3>
        {pendingCount>0&&<p role="status">共 {pendingCount} 张图片待拉取原图；提交后由后台自动下载 Telegram 原图并上传至 Cloudflare R2。点击任意图片可看清晰大图。</p>}
        <ol className="review-gallery">{photos.map((photo,index)=>{
          const label=titleOf(photo);
          return <li key={photo.id}>
            {renderPhoto(photo,index,`第 ${index+1} 张 ${label}`)}
            <small>图 {index+1}{index===coverIndex&&' · 封面'}</small>
            <small>{label}</small>
          </li>;
        })}</ol>
      </section>
      <section>
        <p>相册图片将统一上传到公开的 Cloudflare R2 图片桶；上传后可在相册公开前通过图片地址访问。</p>
      </section>
    </div>
    <div className="review-actions">
      {!!issues?.length&&<ul className="publish-checklist" role="alert">{issues.map(item=><li key={item}>{item}</li>)}</ul>}
      <div className="push-line">
        <Button onClick={close}>返回编辑</Button>
        {children}
      </div>
    </div>
    <PhotoLightbox items={lightboxItems} index={lightbox??0} open={lightbox!==null}
      onOpenChange={open=>{if(!open)setLightbox(null)}}
      onIndexChange={index=>setLightbox(index)}/>
  </>;
}

export function PublishedRecordPreview({job,close}:{job:PublishJob;close:()=>void}){
  const [expanded,setExpanded]=useState('');
  const siteDirectory=useSiteDirectory(true);
  const preview=job.preview;
  const isAlbum=preview?.kind==='album'||job.makePublic!==undefined&&job.episodes.length===0;
  const statusText=getJobStatus(job);
  const coverImage=job.images.find(img=>img.id==='cover'||img.role==='cover')??job.images[0];
  const coverSrc=coverImage?.previewUrl||coverImage?.url||null;
  const galleryImages=isAlbum?job.images:job.images.filter(img=>img!==coverImage);
  const fields=selectedSiteOptions(preview?.metadata,siteDirectory);
  const resolvedMetadata=fields.length?fields:Object.entries(preview?.metadata??{}).flatMap(([key,val])=>{
    if(key==='auxiliary'&&val&&typeof val==='object'){
      return Object.entries(val as Record<string,string[]>).filter(([,ids])=>ids?.length)
        .map(([auxKey,ids])=>({key:auxKey,name:auxKey,values:ids,activeNames:ids}));
    }
    if(Array.isArray(val)&&val.length){
      const names:Record<string,string>={personIds:'博主',categoryIds:'分类',tagIds:'标签'};
      return [{key,name:names[key]??key,values:val,activeNames:val}];
    }
    return [];
  });
  const episodeMap=new Map(job.episodes.map(ep=>[ep.id,ep]));

  return <>
    <div className="review-content">
      <section className="review-summary">
        <figure>
          {coverSrc?<button type="button" className="review-photo" aria-label="放大作品封面" onClick={()=>setExpanded(coverSrc)}>
            <img src={coverSrc} alt="作品封面" loading="lazy"/>
          </button>:<span className="review-placeholder"><Images size={20}/></span>}
          <figcaption>{isAlbum?'相册封面':'作品封面'}</figcaption>
        </figure>
        <div>
          <div className="review-badges">
            <span className="tag primary">{isAlbum?'图片相册':'视频作品'}</span>
            <span className="tag">{statusText}</span>
          </div>
          <h3>{job.title}</h3>
          <p className="review-note">{preview?.note||'无简介'}</p>
          <dl>
            {job.site&&<><dt>目标站点</dt><dd>{job.site}</dd></>}
            {job.confirmedAt&&<><dt>提交时间</dt><dd>{formatTime(job.confirmedAt)}</dd></>}
            {isAlbum?<>
              <dt>发布方式</dt><dd>{(preview?.makePublic??job.makePublic)===false?'保存为站点草稿':'公开发布'}</dd>
              {preview?.publishedAt&&<><dt>定时公开</dt><dd>{formatTime(preview.publishedAt)}</dd></>}
              {preview?.forceNoindex&&<><dt>搜索引擎</dt><dd>禁止索引（forceNoindex）</dd></>}
            </>:<>
              {preview?.permission&&<><dt>观看权限</dt><dd>{PERMISSION_LABELS[preview.permission]??preview.permission}{preview.permission==='PAY'&&preview.price&&` · ${preview.price}`}</dd></>}
              {preview?.sourceUpdatedOn&&<><dt>源更新日</dt><dd>{preview.sourceUpdatedOn}</dd></>}
              {preview?.bunnyCollectionId&&<><dt>Bunny 合集</dt><dd><code>{preview.bunnyCollectionId}</code></dd></>}
            </>}
            {resolvedMetadata.map(field=><div className="review-field" key={field.name}>
              <dt>{field.name}</dt><dd>{field.values.join('、')}</dd>
            </div>)}
            {preview?.imageDomain&&<><dt>图片域名</dt><dd>{preview.imageDomain}</dd></>}
          </dl>
        </div>
      </section>
      {expanded&&<button type="button" className="review-large" onClick={()=>setExpanded('')} aria-label="收起大图">
        <img src={expanded} alt="大图预览"/><span>点击收起</span>
      </button>}
      {!isAlbum&&job.episodes.length>0&&<section>
        <h3>视频 · {job.episodes.length} 集</h3>
        <ol className="review-episodes">{job.episodes.map(episode=><li key={episode.id}>
          <div className="review-heading">
            <span>第 {episode.number} 集 · {episode.title}</span>
            <small>{episode.assetId.slice(0,8)}</small>
          </div>
        </li>)}</ol>
      </section>}
      <section>
        <h3>{isAlbum?`相册图片 · ${galleryImages.length} 张`:`图集 · ${galleryImages.length} 张`}</h3>
        {!galleryImages.length?<p>无图集图片。</p>:
          <ol className="review-gallery">{galleryImages.map((img,index)=>{
            const src=img.previewUrl||img.url;
            const ep=img.episodeId?episodeMap.get(img.episodeId):undefined;
            const isCover=img.id==='cover'||img.role==='cover';
            const caption=img.ms!=null?time(img.ms,true):img.name||(isCover?'封面':`图 ${index+1}`);
            return <li key={`${img.id}:${img.imageId}`}>
              {src?<button type="button" className="review-photo" aria-label={`放大第 ${index+1} 张图片`} onClick={()=>setExpanded(src)}>
                <img src={src} alt={caption} loading="lazy"/>
              </button>:<span className="review-placeholder"><Images size={18}/></span>}
              <small>图 {index+1}{ep&&` · 第 ${ep.number} 集`}{isCover&&' · 封面'} · {img.mode==='r2'?'R2':'站点'}</small>
              <small>{caption}</small>
            </li>;
          })}</ol>}
      </section>
    </div>
    <div className="review-actions">
      <div className="push-line">
        {job.published&&job.workUrl&&<Button variant="ghost" asChild><a href={job.workUrl} target="_blank" rel="noreferrer"><ExternalLink size={14}/>打开站点作品</a></Button>}
        <Button variant="primary" onClick={close}>关闭预览</Button>
      </div>
    </div>
  </>;
}
