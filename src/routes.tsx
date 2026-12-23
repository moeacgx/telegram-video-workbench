import {useEffect,useRef,useState} from 'react';
import type {FormEvent} from 'react';
import type {Draft} from './model';
import {time} from './model';
import {Button,Modal} from './ui';
import {readImageDefaults,saveImageDefaults} from './publication-api';
import type {SharedImageDefaults} from './publication-api';

type Mode='site'|'r2';
type Directory='work'|'custom';
export type ImageRoute={mode:Mode;path:string;directory?:Directory;quality?:number;targetId?:string};
type Kind='cover'|'shots';
export type ImageRoutes=Record<Kind,ImageRoute>;
export type BunnyRoute={library:string;id:string};
export type Overrides=Partial<ImageRoutes>&{bunny?:BunnyRoute};
type Settings=ImageRoutes&{bucket:string;domain:string};
const kinds=['cover','shots'] as const;
const names={cover:'封面',shots:'截图'};
const key='winter-image-routing-v1';
const defaults:Settings={
  cover:{mode:'site',directory:'work',path:'',quality:82},
  shots:{mode:'site',directory:'work',path:'',quality:82},
  bucket:'winter-public-images',
  domain:'images.example.invalid',
};

const directory=(route:ImageRoute):Directory=>route.directory??(route.path?'custom':'work');
const quality=(route:ImageRoute)=>route.quality??82;
const cleanRoute=(route:ImageRoute):ImageRoute=>({
  mode:route.mode,
  directory:directory(route),
  path:directory(route)==='work'?'':route.path.trim(),
  quality:quality(route),
  ...(route.targetId?{targetId:route.targetId}:{}),
});

export function loadSettings():Settings{
  try{
    const saved=JSON.parse(localStorage.getItem(key)||'null') as Partial<Settings>|null;
    if(!saved)return defaults;
    const route=(value:ImageRoute|undefined)=>cleanRoute(value??defaults.cover);
    return {...defaults,...saved,cover:route(saved.cover),shots:route(saved.shots)};
  }catch{return defaults}
}

function fixedDirectory(path:string){
  const value=path.trim();
  if(!value)throw Error('请输入自定义图片前缀。');
  for(const part of value.split('/')){
    if(part==='.'||part==='..'||!/^(?:(?:[A-Za-z0-9._-]+)|\{workId\})+$/.test(part)){
      throw Error('图片目录每段只能使用字母、数字、点、下划线和短横线，或使用 {workId}。');
    }
  }
  return value;
}

function segments(path:string,workId:string){
  return fixedDirectory(path).split('/').map(part=>part.replace(/\{workId\}/g,workId));
}

function host(domain:string){
  const value=domain.trim().replace(/^https:\/\//i,'').toLowerCase();
  if(value.length>253||! /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(value)){
    throw Error('请输入有效的 HTTPS 图片展示域名。');
  }
  return value;
}

function bucketName(name:string){
  if(!/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/.test(name)){
    throw Error('图片桶名须为 3–63 个小写字母、数字或连字符。');
  }
  return name;
}

function validQuality(value:number){
  return Number.isInteger(value)&&value>=1&&value<=100;
}

/** 一张图片在当前作品中的去向，或阻塞原因。 */
export type Destination=
  |{kind:Kind;mode:'site';field:'coverFile'|'screenshotFiles';override:boolean}
  |{kind:Kind;mode:'r2';bucket:string;objectKey:string;url:string;field:'coverUrl'|'screenshots[]';override:boolean}
  |{kind:Kind;mode:Mode;override:boolean;error:string};

type ImageRow={kind:Kind;id:string;episode?:string;label:string;ext:string};
function imageRows(draft:Draft):ImageRow[]{
  const selected=draft.frames.find(f=>f.id===draft.cover?.frameId);
  const extension=(image?:string)=>image?.startsWith('data:image/png')||image?.endsWith('.png')?'png':
    image?.startsWith('data:image/webp')||image?.endsWith('.webp')?'webp':'jpg';
  return [
    {kind:'cover',id:selected?.id??draft.cover?.id??draft.id,episode:selected?.episode,
      label:`封面${draft.cover?` · ${draft.cover.name}`:''}`,ext:extension(draft.cover?.image)},
    ...draft.frames.map((frame,index)=>({
      kind:'shots' as const,
      id:frame.id,
      episode:frame.episode,
      label:`截图 ${index+1} · 第 ${draft.episodes.findIndex(e=>e.id===frame.episode)+1} 集 · ${frame.source==='upload'?`手传 · ${frame.name||'图片'}`:time(frame.ms,true)}`,
      ext:extension(frame.image),
    })),
  ];
}

/** 仅用于离线样机预览图片路径，不会发送上传请求。 */
export function resolveDestination(draft:Draft,settings:Settings,row:ImageRow):Destination{
  const route=cleanRoute(draft.routes?.[row.kind]??settings[row.kind]);
  const override=!!draft.routes?.[row.kind];
  try{
    if(row.kind==='cover'&&!draft.cover)throw Error('请选择本地海报或从图集中选一张封面。');
    if(route.mode==='site'){
      return {kind:row.kind,mode:'site',field:row.kind==='cover'?'coverFile':'screenshotFiles',override};
    }
    const bucket=bucketName(settings.bucket);
    const domain=host(settings.domain);
    const root=[`c-${draft.routes?.bunny?.id??'collection'}`,'w-'+draft.id];
    const followWork=directory(route)==='work';
    const folders=followWork
      ? root
      : [...segments(route.path,draft.id),...(route.path.includes('{workId}')?[]:[`w-${draft.id}`])];
    const fileName=row.kind==='cover'?'cover.webp':`shot-${row.id}-${quality(route)}.webp`;
    const parts=[...folders,fileName];
    return {
      kind:row.kind,
      mode:'r2',
      bucket,
      objectKey:parts.join('/'),
      url:`https://${domain}/${parts.map(encodeURIComponent).join('/')}`,
      field:row.kind==='cover'?'coverUrl':'screenshots[]',
      override,
    };
  }catch(error){
    return {kind:row.kind,mode:route.mode,override,error:(error as Error).message};
  }
}

export type RouteFact={kind:Kind;mode:Mode;override:boolean;detail:string;error?:string};
export type RouteSummary=RouteFact&{cover:RouteFact;shots:RouteFact|null};
export function summarizeDestination(draft:Draft,settings:Settings):RouteSummary{
  const rows=imageRows(draft);
  const cover=resolveDestination(draft,settings,rows[0]);
  const shot=rows[1]?resolveDestination(draft,settings,rows[1]):null;
  const detail=(destination:Destination)=>{
    if('error' in destination)return destination.error;
    if(destination.mode==='site')return `字段 ${destination.field} · 站点自动加 media/`;
    const directoryPath=destination.objectKey.split('/').slice(0,-1).join('/');
    return `…/${directoryPath.split('/').slice(-1)[0]} · WebP`;
  };
  const pick=(destination:Destination):RouteFact=>({
    kind:destination.kind,
    mode:destination.mode,
    override:destination.override,
    detail:detail(destination),
    ...('error' in destination?{error:destination.error}:{}),
  });
  return {...pick(cover),cover:pick(cover),shots:shot?pick(shot):null};
}

function sharedRoute(value:ImageRoutes):ImageRoute{
  return cleanRoute(value.cover);
}

function routeForApi(route:ImageRoute):ImageRoute{
  const normalized=cleanRoute(route);
  return {
    mode:normalized.mode,
    directory:normalized.directory,
    path:normalized.path,
    quality:normalized.quality,
  };
}

function exampleDirectory(route:ImageRoute){
  if(route.directory==='work')return 'c-91fa/w-6345';
  const value=route.path.trim();
  if(!value)return '';
  const resolved=value.replace(/\{workId\}/g,'6345');
  return route.path.includes('{workId}')?resolved:`${resolved}/w-6345`;
}

function ChoiceButton({selected,children,onClick}:{selected:boolean;children:string;onClick:()=>void}){
  return <Button type="button" aria-pressed={selected} className="route-choice" onClick={onClick}>{children}</Button>;
}

function ImageRouteFields({value,onChange,disabled=false,title='图片设置'}:{
  value:ImageRoute;
  onChange:(route:ImageRoute)=>void;
  disabled?:boolean;
  title?:string;
}){
  const route=cleanRoute(value);
  const prefix=exampleDirectory(route);
  const folder=prefix&&route.mode==='site'&&!prefix.startsWith('media/')?'media/'+prefix:prefix;
  return <fieldset className="route-fields image-route-fields" disabled={disabled}>
    <legend>{title}</legend>
    <div className="route-choice-section">
      <span>图片上传位置</span>
      <div className="route-choice-row" role="group" aria-label="图片上传位置">
        <ChoiceButton selected={route.mode==='site'} onClick={()=>onChange({...route,mode:'site',targetId:undefined})}>憋佬仔</ChoiceButton>
        <ChoiceButton selected={route.mode==='r2'} onClick={()=>onChange({...route,mode:'r2',targetId:undefined})}>Cloudflare R2</ChoiceButton>
      </div>
      {route.mode==='r2'&&<small>使用全局 R2 图片桶。桶名和展示域名在“Cloudflare R2 图片连接”中保存。</small>}
    </div>
    <div className="route-choice-section">
      <span>图片目录</span>
      <div className="route-choice-row" role="group" aria-label="图片目录">
        <ChoiceButton selected={route.directory==='work'} onClick={()=>onChange({...route,directory:'work',path:''})}>按作品归档</ChoiceButton>
        <ChoiceButton selected={route.directory==='custom'} onClick={()=>onChange({...route,directory:'custom'})}>自定义前缀</ChoiceButton>
      </div>
      <small>{route.directory==='work'
        ?'按 Bunny 合集和作品编号分目录，同一作品的封面和截图放在一起。'
        :'填写相对前缀，例如 images/posts；未写 {workId} 时会自动补上 w-作品编号，不同作品不会互相覆盖。'}</small>
    </div>
    {route.directory==='custom'&&<label>自定义前缀<input value={route.path} maxLength={300} placeholder="images/posts" onChange={event=>onChange({...route,path:event.target.value})}/></label>}
    {folder&&<div className="image-directory-preview">
      <small>封面示例 · 编号已缩写</small><code>{folder}/cover.webp</code>
      <small>截图示例 · 编号已缩写</small><code>{folder}/shot-1a2b-8ad2.webp</code>
    </div>}
    <label>WebP 质量
      <span className="image-quality"><input type="range" aria-label="WebP 压缩质量" min={1} max={100} step={1} value={quality(route)}
        onChange={event=>onChange({...route,quality:Number(event.target.value)})}/><output>{quality(route)}</output></span>
      <small>JPG、PNG 和视频截图在上传前转成 WebP，已有 WebP 直接使用。</small>
    </label>
  </fieldset>;
}

export function ImageSettings({settings,onSave}:{settings:Settings;onSave:(settings:Settings)=>void}){
  const [value,setValue]=useState(sharedRoute(settings));
  const [message,setMessage]=useState('');
  const [error,setError]=useState(false);
  return <Modal label="全局图片设置" description="封面和截图共用图片位置、目录和 WebP 质量。" trigger={<Button variant="ghost"><small>全局图片设置</small></Button>}>
    <form className="route-form" onSubmit={event=>{
      event.preventDefault();
      try{
        const route=routeForApi(value);
        if(!validQuality(route.quality??82))throw Error('WebP 质量必须是 1–100 的整数。');
        if(route.directory==='custom')fixedDirectory(route.path);
        const next={...settings,cover:route,shots:{...route}};
        localStorage.setItem(key,JSON.stringify(next));
        onSave(next);
        setError(false);setMessage('全局图片设置已保存。');
      }catch(reason){setError(true);setMessage(reason instanceof Error?reason.message:'无法保存全局图片设置。')}
    }}>
      <ImageRouteFields value={value} onChange={setValue}/>
      <Button variant="primary">保存全局图片设置</Button>
      {message&&<p role={error?'alert':'status'}>{message}</p>}
    </form>
  </Modal>;
}

export function SharedImageSettings({onRead}:{onRead:(value:SharedImageDefaults)=>void}){
  const [value,setValue]=useState<SharedImageDefaults|null>(null);
  const [loading,setLoading]=useState(true);
  const [saving,setSaving]=useState(false);
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const [attempt,setAttempt]=useState(0);
  const write=useRef<AbortController|null>(null);

  useEffect(()=>{
    const abort=new AbortController();
    readImageDefaults(abort.signal).then(result=>{
      if(!abort.signal.aborted){setValue(result);onRead(result)}
    }).catch(reason=>{
      if(!abort.signal.aborted)setError(reason instanceof Error?reason.message:'无法读取共享图片默认值。');
    }).finally(()=>{if(!abort.signal.aborted)setLoading(false)});
    return ()=>abort.abort();
  },[attempt,onRead]);

  useEffect(()=>()=>write.current?.abort(),[]);

  async function save(event:FormEvent){
    event.preventDefault();
    if(!value||loading||saving||write.current)return;
    const abort=new AbortController();
    write.current=abort;setSaving(true);setNotice('');setError('');
    try{
      const route=routeForApi(sharedRoute(value));
      if(!validQuality(route.quality??82))throw Error('WebP 质量必须是 1–100 的整数。');
      if(route.directory==='custom')fixedDirectory(route.path);
      const result=await saveImageDefaults({...value,cover:route,shots:{...route}},abort.signal);
      if(!abort.signal.aborted){setValue(result);onRead(result);setNotice('全局图片设置已保存。')}
    }catch(reason){
      if(!abort.signal.aborted)setError(reason instanceof Error?reason.message:'无法保存全局图片设置。');
    }finally{
      if(!abort.signal.aborted){write.current=null;setSaving(false)}
    }
  }

  const route=value?sharedRoute(value):null;
  return <form className="route-form" onSubmit={event=>void save(event)}>
    {loading&&<p role="status">正在读取全局图片设置…</p>}
    {value&&route&&<fieldset disabled={loading||saving} className="route-form">
      <legend>全局图片设置 · 封面和截图共用</legend>
      <small>视频上传到 Bunny Stream</small>
      <ImageRouteFields value={route} onChange={next=>setValue({...value,cover:next,shots:{...next}})}/>
      <Button variant="primary">保存全局图片设置</Button>
    </fieldset>}
    {notice&&<p role="status">{notice}</p>}
    {error&&<p role="alert">{error}</p>}
    <Button type="button" disabled={loading||saving} onClick={()=>{
      setLoading(true);setNotice('');setError('');setAttempt(number=>number+1);
    }}>读取最新设置</Button>
  </form>;
}

export function WorkRoutes({draft,settings,onChange}:{draft:Draft;settings:ImageRoutes;onChange:(routes:Overrides)=>void;server?:boolean}){
  const [open,setOpen]=useState(false);
  return <Modal open={open} onOpenChange={setOpen}
    label="作品图片设置" description="默认跟随全局设置，保存作品覆盖后可以随时恢复默认。"
    trigger={<Button>作品图片设置</Button>}>
    <div className="route-form">
      {kinds.map(kind=>{
        const override=draft.routes?.[kind];
        const current=cleanRoute(override??settings[kind]);
        return <div key={kind} className="route-override">
          <ImageRouteFields title={`${names[kind]}覆盖`} value={current}
            onChange={route=>onChange({...draft.routes,[kind]:route})}/>
          <div className="route-actions">
            {override?<Button type="button" onClick={()=>onChange({...draft.routes,[kind]:undefined})}>恢复全局默认</Button>:
              <small>当前使用全局默认</small>}
          </div>
        </div>;
      })}
    </div>
  </Modal>;
}

export function PublishPreview({draft,settings,trigger}:{draft:Draft;settings:Settings;trigger?:React.ReactNode}){
  const rows=imageRows(draft);
  return <Modal label="发布预览" description="模拟图片去向。HTTPS 地址只展示，不发送任何请求。" trigger={trigger??<Button>发布预览</Button>}>
    <ol className="route-list">{rows.map(row=>{
      const route=cleanRoute(draft.routes?.[row.kind]??settings[row.kind]);
      const resolved=resolveDestination(draft,settings,row);
      let result;
      if('error' in resolved)result=<p role="alert">{resolved.error}</p>;
      else if(resolved.mode==='site')result=<p>文件字段 <code>{resolved.field}</code> · 站点自动加 <code>media/</code></p>;
      else result=<><p>桶 <code>{resolved.bucket}</code></p><p>对象键 <code data-key>{resolved.objectKey}</code></p><p>地址 <code data-url>{resolved.url}</code></p><p>URL 字段 <code>{resolved.field}</code></p></>;
      return <li key={`${row.kind}-${row.id}`} data-image={row.id} data-mode={route.mode}>
        <strong>{row.label}</strong><span>{route.mode==='site'?'憋佬仔':'Cloudflare R2'} · {draft.routes?.[row.kind]?'作品覆盖':'全局默认'} · WebP {quality(route)}</span>{result}
      </li>;
    })}</ol>
  </Modal>;
}
