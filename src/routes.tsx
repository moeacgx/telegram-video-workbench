import {useEffect,useRef,useState} from 'react';
import type {FormEvent} from 'react';
import type {Draft} from './model';
import {time} from './model';
import {Button,Modal} from './ui';
import {readImageDefaults,saveImageDefaults} from './publication-api';
import type {SharedImageDefaults} from './publication-api';
import {readStorage,StorageUnavailable,targetBlocker,type StorageView} from './r2-api';

type Mode='site'|'r2';
type Directory='work'|'custom';
type Route={mode:Mode;path:string;directory?:Directory;targetId?:string};
const directory=(r:Route):Directory=>r.directory??'custom';
type Kind='cover'|'shots';
export type ImageRoutes=Record<Kind,Route>;
export type Overrides=Partial<ImageRoutes>;
type Settings=ImageRoutes&{bucket:string;domain:string};
const kinds=['cover','shots'] as const;
const names={cover:'封面',shots:'截图'};
const key='winter-image-routing-v1';
const defaults:Settings={cover:{mode:'site',directory:'work',path:'covers/{workId}'},shots:{mode:'site',directory:'work',path:'shots/{workId}/{episodeId}'},bucket:'winter-public-images',domain:'images.example.invalid'};
export function loadSettings():Settings{try{return JSON.parse(localStorage.getItem(key)||'null')??defaults}catch{return defaults}}
function segments(path:string,workId:string,episodeId?:string){
  const raw=path.trim().replace(/\/$/,'');
  if(!raw)throw Error('请输入目录或路径模板。');
  return raw.split('/').map(part=>{
    const expanded=part.replace(/\{(workId|episodeId)\}/g,(_,name)=>{
      if(name==='workId')return workId;
      if(!episodeId)throw Error('手传封面不能使用 {episodeId}；请移除此变量或改用截图封面。');
      return episodeId;
    });
    if(/[{}]/.test(expanded))throw Error('仅支持 {workId}、{episodeId}。');
    if(!/^[\p{L}\p{N}\p{M}_. -]+$/u.test(expanded)||expanded.trim()!==expanded||/^\.+$/.test(expanded))throw Error('路径段不合法；请使用相对目录，移除空段、穿越段和特殊符号。');
    return expanded;
  });
}
function host(domain:string){
  const value=domain.trim().replace(/^https:\/\//i,'').toLowerCase();
  if(value.length>253||! /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(value))throw Error('请输入有效的 HTTPS 访问域名，不含端口、路径或参数。');
  return value;
}
function bucketName(name:string){if(!/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/.test(name))throw Error('图片桶名须为 3–63 个小写字母、数字或连字符，首尾用字母或数字。');return name}

/** Where one image of a draft will live, or why it cannot be resolved yet. */
export type Destination=
  |{kind:Kind;mode:'site';field:'coverFile'|'screenshotFiles';override:boolean}
  |{kind:Kind;mode:'r2';bucket:string;objectKey:string;url:string;field:'coverUrl'|'screenshots[]';override:boolean}
  |{kind:Kind;mode:Mode;override:boolean;error:string};

type ImageRow={kind:Kind;id:string;episode?:string;label:string;ext:string};
function imageRows(draft:Draft):ImageRow[]{
  const selected=draft.frames.find(f=>f.id===draft.cover?.frameId);
  const version=draft.revision??draft.id;
  void version;
   const extension=(image?:string)=>image?.startsWith('data:image/png')||image?.endsWith('.png')?'png':image?.startsWith('data:image/webp')||image?.endsWith('.webp')?'webp':'jpg';
   return [{kind:'cover',id:selected?.id??draft.cover?.id??draft.id,episode:selected?.episode,label:`封面${draft.cover?` · ${draft.cover.name}`:''}`,ext:extension(draft.cover?.image)},...draft.frames.map((f,i)=>({kind:'shots' as const,id:f.id,episode:f.episode,label:`截图 ${i+1} · 第 ${draft.episodes.findIndex(e=>e.id===f.episode)+1} 集 · ${f.source==='upload'?`手传 · ${f.name||'图片'}`:time(f.ms,true)}`,ext:extension(f.image)}))];
}
/** Resolve the effective route + object key for one image row, without side effects. */
export function resolveDestination(draft:Draft,settings:Settings,row:ImageRow):Destination{
  const route=draft.routes?.[row.kind]??settings[row.kind];
  const override=!!draft.routes?.[row.kind];
  try{
    if(row.kind==='cover'&&!draft.cover)throw Error('请选择本地海报或从图集中选一张封面。');
    if(route.mode==='site')return {kind:row.kind,mode:'site',field:row.kind==='cover'?'coverFile':'screenshotFiles',override};
    const bucket=bucketName(settings.bucket);const domain=host(settings.domain);
    const version=draft.revision??draft.id;
    const root=['works',draft.id];
    const follow=directory(route)==='work';
    const folders=follow?(row.kind==='cover'?[...root,'cover']:[...root,'episodes',row.episode!,'screenshots']):segments(route.path,draft.id,row.episode);
    const parts=[...folders,`${row.kind}-${row.id}-${version}.${row.ext}`];
    return {kind:row.kind,mode:'r2',bucket,objectKey:parts.join('/'),url:`https://${domain}/${parts.map(encodeURIComponent).join('/')}`,field:row.kind==='cover'?'coverUrl':'screenshots[]',override};
  }catch(e){
    return {kind:row.kind,mode:route.mode,override,error:(e as Error).message};
  }
}
/** Compact one-line summary used by the inspector rail ("封面 · 站点 coverFile"). */
export type RouteFact={kind:Kind;mode:Mode;override:boolean;detail:string;error?:string};
export type RouteSummary=RouteFact&{cover:RouteFact;shots:RouteFact|null};
export function summarizeDestination(draft:Draft,settings:Settings):RouteSummary{
  const rows=imageRows(draft);
  const cover=resolveDestination(draft,settings,rows[0]);
  const shot=rows[1]?resolveDestination(draft,settings,rows[1]):null;
  const detail=(d:Destination)=>{
    if('error' in d)return d.error;
    if(d.mode==='site')return `字段 ${d.field}`;
    const dir=d.objectKey.split('/').slice(0,-1).join('/');
    const file=d.objectKey.split('/').slice(-1)[0].replace(/^(cover|shots)-/,'');
    return `…/${dir.split('/').slice(-1)[0]} · ${file.split('-')[0]}`;
  };
  const pick=(a:Destination):RouteFact=>({kind:a.kind,mode:a.mode,override:a.override,detail:detail(a),...(('error' in a)?{error:a.error}:{})});
  return {...pick(cover),cover:pick(cover),shots:shot?pick(shot):null};
}

export function ImageSettings({settings,onSave}:{settings:Settings;onSave:(s:Settings)=>void}){
  return <Modal label="系统设置" description="分别设置封面和截图默认去向；R2 只使用独立的公开图片桶。" trigger={<Button variant="ghost"><small>系统设置</small></Button>}>
    <SettingsForm settings={settings} onSave={onSave}/>
  </Modal>;
}
function SettingsForm({settings,onSave}:{settings:Settings;onSave:(s:Settings)=>void}){
  const [value,set]=useState(settings);const [message,report]=useState('');const [error,fail]=useState(false);
  return <form className="route-form" onSubmit={e=>{e.preventDefault();try{host(value.domain);bucketName(value.bucket);kinds.forEach(k=>{const r=value[k];if(r.mode==='r2'&&directory(r)==='custom')segments(r.path,'work','episode')});localStorage.setItem(key,JSON.stringify(value));onSave(value);fail(false);report('系统默认已保存')}catch(e){fail(true);report(e instanceof Error?e.message:'无法保存默认选项')}}}>
    <label>公开图片桶<input value={value.bucket} onChange={e=>set({...value,bucket:e.target.value})}/></label><label>图片访问域名<input value={value.domain} onChange={e=>set({...value,domain:e.target.value})}/></label>
    {kinds.map(k=><RouteFields key={k} title={`${names[k]}默认`} value={value[k]} onChange={r=>{if(r)set({...value,[k]:r})}}/>)}
    <small>路径可填固定前缀，或使用 {'{workId}'}、{'{episodeId}'}。路径只在 R2 模式下用于对象键；站点模式由站点决定存放目录。</small>
    <div><Button variant="primary">保存系统设置</Button></div>{message&&<p role={error?'alert':'status'}>{message}</p>}
  </form>;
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
    if(!value||loading||write.current)return;
    const abort=new AbortController();
    write.current=abort;setSaving(true);setNotice('');setError('');
    try{
      const result=await saveImageDefaults(value,abort.signal);
      if(!abort.signal.aborted){setValue(result);onRead(result);setNotice('共享图片默认值已保存。')}
    }catch(reason){
      if(!abort.signal.aborted)setError(reason instanceof Error?reason.message:'无法保存共享图片默认值。');
    }finally{
      if(!abort.signal.aborted){write.current=null;setSaving(false)}
    }
  }

  return <form className="route-form" onSubmit={e=>void save(e)}>
    {loading&&<p role="status">正在读取共享图片默认值…</p>}
    {value&&<fieldset disabled={loading||saving} className="route-form">
      <legend>共享图片默认值 · 修订 {value.defaultsRevision}</legend>
      {kinds.map(k=><RouteFields key={k} title={`${names[k]}默认`} value={value[k]} onChange={r=>{if(r)setValue({...value,[k]:r})}}/>)}
      <small>路径可填固定前缀或使用 {'{workId}'}。截图及由截图选出的封面还可使用 {'{episodeId}'}。</small>
      <div><Button variant="primary">保存共享图片默认值</Button></div>
    </fieldset>}
    {notice&&<p role="status">{notice}</p>}
    {error&&<p role="alert">{error}</p>}
    <div><Button type="button" disabled={loading||saving} onClick={()=>{
      setLoading(true);setNotice('');setError('');setAttempt(n=>n+1);
    }}>读取最新默认值</Button></div>
  </form>;
}
function RouteFields({title,value,fallback,storage,role,onChange}:{title:string;value?:Route;fallback?:Route;storage?:StorageView;role?:Kind;onChange:(r:Route|undefined)=>void}){
  const effective=(value??fallback)!;
  const selected=value?.mode==='r2'?value.targetId??'r2':value?.mode??'';
  const fallbackBucket=storage?.buckets.find(bucket=>bucket.targetId===fallback?.targetId);
  function choose(target:string){
    if(!target)return onChange(undefined);
    const {path,directory}=effective;
    if(target==='site')return onChange({mode:'site',path,directory});
    onChange({mode:'r2',path,directory,...(target==='r2'?{}:{targetId:target})});
  }
  return <fieldset className="route-fields"><legend>{title}</legend>
    <label>{title}方式<select value={selected} onChange={event=>choose(event.target.value)}>
      {fallback&&<option value="">跟随默认（{fallback.mode==='site'?'憋佬仔':fallbackBucket?.label??'R2'}）</option>}
      <option value="site">憋佬仔</option>
      {!storage?<option value="r2">R2</option>:<>
        {selected==='r2'&&<option value="r2" disabled>原有图片桶 · 保留旧配置</option>}
        {value?.targetId&&!storage.buckets.some(bucket=>bucket.targetId===value.targetId)&&<option value={value.targetId} disabled>原目标不可用</option>}
        {storage.buckets.map(bucket=>{
          const reason=targetBlocker(bucket,role??'cover');
          return <option key={bucket.targetId} value={bucket.targetId} disabled={!!reason}>
            {storage.accounts.find(account=>account.id===bucket.accountId)?.label} / {bucket.label} · {bucket.name}
            {reason?`（${reason}）`:''}
          </option>;
        })}
      </>}
    </select></label>
    {effective.mode==='r2'&&<><label>{title}目录<select disabled={!value} value={directory(effective)} onChange={event=>value&&onChange({...value,directory:event.target.value as Directory})}>
      <option value="work">跟随视频作品目录</option><option value="custom">自定义目录</option>
    </select></label>{directory(effective)==='custom'&&<label>{title}路径<input maxLength={300} disabled={!value} value={effective.path} onChange={event=>value&&onChange({...value,path:event.target.value})}/></label>}</>}
  </fieldset>;
}
export function WorkRoutes({draft,settings,onChange,server}:{draft:Draft;settings:ImageRoutes;onChange:(r:Overrides)=>void;server:boolean}){
  const [open,setOpen]=useState(false);
  const [storage,setStorage]=useState<StorageView>();
  const [pending,setPending]=useState(false),[error,setError]=useState('');
  useEffect(()=>{
    if(!server||!open)return;
    const controller=new AbortController();
    readStorage(controller.signal).then(view=>{if(!controller.signal.aborted)setStorage(view)})
      .catch(reason=>{if(!controller.signal.aborted&&!(reason instanceof StorageUnavailable))setError('存储配置读取失败，请关闭后重试。')})
      .finally(()=>{if(!controller.signal.aborted)setPending(false)});
    return ()=>controller.abort();
  },[server,open]);
  return <Modal open={open} onOpenChange={next=>{setOpen(next);setPending(server&&next);setStorage(undefined);setError('')}}
    label="作品图片去向" description="封面与图集可以分别设置；保存草稿后保留覆盖。" trigger={<Button>作品图片去向</Button>}>
    {pending?<p role="status">正在读取存储桶…</p>:error?<p role="alert">{error}</p>:
      <div className="route-form">{kinds.map(kind=><RouteFields key={kind} role={kind} storage={storage} title={`${names[kind]}覆盖`} value={draft.routes?.[kind]}
        fallback={storage?.media?.[kind]??settings[kind]} onChange={route=>onChange({...draft.routes,[kind]:route})}/>)}</div>}
  </Modal>;
}

export function PublishPreview({draft,settings,trigger}:{draft:Draft;settings:Settings;trigger?:React.ReactNode}){
  const rows=imageRows(draft);
  return <Modal label="发布预览" description="模拟图片去向。HTTPS 地址只展示，不发送任何请求。" trigger={trigger??<Button>发布预览</Button>}><ol className="route-list">{rows.map(row=>{
    const route=draft.routes?.[row.kind]??settings[row.kind];
    const resolved=resolveDestination(draft,settings,row);
    let result;
    if('error' in resolved)result=<p role="alert">{resolved.error}</p>;
    else if(resolved.mode==='site')result=<p>文件字段 <code>{resolved.field}</code></p>;
    else result=<><p>桶 <code>{resolved.bucket}</code></p><p>对象键 <code data-key>{resolved.objectKey}</code></p><p>地址 <code data-url>{resolved.url}</code></p><p>URL 字段 <code>{resolved.field}</code></p></>;
    return <li key={`${row.kind}-${row.id}`} data-image={row.id} data-mode={route.mode}><strong>{row.label}</strong><span>{route.mode==='site'?'站点':'R2'} · {draft.routes?.[row.kind]?'作品覆盖':'系统默认'}</span>{result}</li>;
  })}</ol></Modal>;
}
