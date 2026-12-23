import {useEffect,useRef,useState} from 'react';
import type {ReactNode} from 'react';
import {Clock,Play} from 'lucide-react';
import type {Draft,Frame} from './model';
import {time} from './model';
import {Button} from './ui';
import {TelegramThumbnail} from './telegram-thumbnail';
import {observeOriginalCache,readOriginalCache,type CacheState} from './original-cache';
import type {ImageRoute,ImageRoutes} from './routes';

export type ReviewDetails={
  bunnyName?:string;
  bunnyIssue:string;
  images:ImageRoutes|null;
  fields:{name:string;values:string[]}[];
};

type SourceCheck={ready:boolean;downloading?:boolean;error?:string};
type PreviewState={sources:Record<string,SourceCheck>;pictures:Record<string,string>;errors:Record<string,string>};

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
      const frames=draft.frames.filter(f=>!f.image&&f.ms!==null&&ready.has(f.asset));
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
  children:(blocked:boolean)=>ReactNode;
  close:()=>void;
};

export function SubmissionPreview({draft,bunnyName,bunnyIssue,images,fields,children,close}:PreviewProps){
  const {media,refresh,retrieve,retrieving,retrievalError}=usePreviewMedia(draft);
  const [playing,setPlaying]=useState('');
  const [playError,setPlayError]=useState(false);
  const [expanded,setExpanded]=useState('');
  const cover=draft.frames.find(f=>f.id===draft.cover?.frameId);
  const episodeNumbers=new Map(draft.episodes.map((episode,index)=>[episode.id,index+1]));
  const checking=draft.episodes.some(e=>!media.sources[e.asset]);
  const failed=Object.values(media.sources).some(s=>s.error);
  const pending=draft.frames.filter(f=>!f.image&&!media.pictures[f.id]&&!media.errors[f.id]);
  const frameErrors=Object.keys(media.errors).length>0;
  const coverRoute=draft.routes?.cover??images?.cover;
  const shotRoute=draft.routes?.shots??images?.shots;
  function picture(frame:Frame|undefined,alt:string){
    const url=frame?frame.image||media.pictures[frame.id]:draft.cover?.image;
    if(url)return <button className="review-photo" aria-label={`放大${alt}`} onClick={()=>setExpanded(url)}>
      <img src={url} alt={alt} loading="lazy"/>
    </button>;
    if(!frame)return <span className="review-placeholder">未选封面</span>;
    return <span className="review-placeholder">
      <TelegramThumbnail assetId={frame.asset}/>
      <small><Clock size={12}/>{time(frame.ms,true)} · {media.errors[frame.id]?'预览失败':media.sources[frame.asset]?.ready?'正在截帧':'待截帧'}</small>
    </span>;
  }
  return <>
    <div className="review-content">
      <section className="review-summary">
        <figure>{picture(cover,'作品封面')}<figcaption>封面{cover&&` · 第 ${episodeNumbers.get(cover.episode)} 集`}</figcaption></figure>
        <div>
          <h3>{draft.title}</h3>
          <p className="review-note">{draft.note||'未填写简介'}</p>
          <dl>
            <dt>观看权限</dt><dd>{draft.permission}{draft.permission==='付费'&&` · ${draft.metadata?.price||'未填价格'}`}</dd>
            {draft.date&&<><dt>源更新日</dt><dd>{draft.date}</dd></>}
            <dt>Bunny 合集</dt><dd>{bunnyName||'未选择'}</dd>
            {fields.map(field=><div className="review-field" key={field.name}>
              <dt>{field.name}</dt><dd>{field.values.join('、')}</dd>
            </div>)}
          </dl>
        </div>
      </section>
      {expanded&&<button className="review-large" onClick={()=>setExpanded('')} aria-label="收起大图">
        <img src={expanded} alt="大图预览"/><span>点击收起</span>
      </button>}
      <section>
        <div className="review-heading"><h3>视频 · {draft.episodes.length} 集</h3>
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
        <ol className="review-gallery">{draft.frames.map((frame,index)=><li key={frame.id}>
          {picture(frame,`图 ${index+1}`)}
          <small>图 {index+1} · 第 {episodeNumbers.get(frame.episode)} 集{frame.id===cover?.id&&' · 封面'}</small>
          <small>{frame.ms===null?frame.name:time(frame.ms,true)}</small>
          {media.errors[frame.id]&&<p role="alert">{media.errors[frame.id]}</p>}
        </li>)}</ol>
      </section>
      <section>
        <dl><dt>封面上传</dt><dd>{destination(coverRoute)}</dd><dt>图集上传</dt><dd>{destination(shotRoute)}</dd></dl>
        {(coverRoute?.mode==='r2'||shotRoute?.mode==='r2')&&<p>上传到公开 R2 桶的图片可能先于作品公开。</p>}
      </section>
    </div>
    <div className="review-actions">
      {bunnyIssue&&<p role="alert">{bunnyIssue}</p>}
      {failed&&<p role="alert">有分集无法取得原片，请查看上方原因，处理后重新检查。</p>}
      {frameErrors&&<p role="alert">部分时间点无法预览，请核对图集中的提示。</p>}
      <div className="push-line"><Button onClick={close}>返回编辑</Button>
        {children(checking||failed||!!bunnyIssue)}
      </div>
    </div>
  </>;
}
