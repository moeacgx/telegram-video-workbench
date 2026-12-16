import {useEffect,useId,useMemo,useRef,useState} from 'react';
import {ChevronDown,Tag} from 'lucide-react';
import fixture from '../server/app/mock_metadata.json?raw';
import bunnyFixture from '../server/app/mock_bunny_collections.json';
import type {Draft} from './model';
import {loadServerDraft,slotOf} from './persist';
import {Button,Modal} from './ui';

const fields={category:'categoryIds',tag:'tagIds',person:'personIds',playstyle:'playstyleIds',outfit:'outfitIds'} as const;
type Field=typeof fields[keyof typeof fields];
export type SiteIds=Partial<Record<Field,string[]>>&{auxiliary?:Record<string,string[]>;price?:string};
type Option={id:string;name:string;slug?:string;isActive:boolean};
type Dimension={key:string;name:string;source:'builtin'|'custom';isActive:boolean;options:Option[]};
type DirectoryMap=Record<string,string>;
type BunnyRow={id:string;name:string};
type MatchState='bound'|'matched'|'missing'|'ambiguous'|'occupied'|'reconcile';
type BunnyDirectory={collections:BunnyRow[];state:MatchState|null;collectionId:string|null;candidateIds?:string[]};
type Catalog={dimensions:Dimension[]};
type Load<T>={kind:'loading'}|{kind:'error';message:string}|{kind:'ready';value:T};
type Upload={collectionId:string;payload:SiteIds&{episodes:{sourceEpisodeKey:string;episodeNumber:number;title:string;bunnyVideoId:string}[]}};
const mapKey='winter-workbench-v1:bunny-collections';
const createdKey=`${mapKey}:created`;
const route='/api/push';
function builtin(d:Dimension){return d.source==='builtin'&&Object.hasOwn(fields,d.key)?fields[d.key as keyof typeof fields]:undefined}
function chosen(d:Dimension,value:SiteIds){const key=builtin(d);return (key?value[key]:value.auxiliary?.[d.key])??[]}
export function updateDimension(ids:SiteIds,d:Dimension,values:string[]){
  const key=builtin(d);
  return key?{...ids,[key]:values}:{...ids,auxiliary:{...ids.auxiliary,[d.key]:values}};
}
const labels={category:'分类',tag:'标签',person:'主演',playstyle:'玩法',outfit:'服装'};
type MetadataProps={ids:SiteIds;dimensions:Dimension[];busy:boolean;choose:(d:Dimension,values:string[])=>void};
export function MetadataFields({ids,dimensions,busy,choose,compact=false,ready=true}:MetadataProps&{compact?:boolean;ready?:boolean}){
  const [opened,setOpened]=useState<string|null>(null);
  const byKey=new Map(dimensions.map(d=>[d.key,d]));
  const keys=new Set([...Object.keys(fields),...byKey.keys(),...Object.keys(ids.auxiliary??{})]);
  const rows:Dimension[]=[];
  for(const key of keys){
    const standard=Object.hasOwn(fields,key);
    const name=standard?labels[key as keyof typeof fields]:key;
    const found=byKey.get(key);
    const d:Dimension=found??{key,name:compact?name:`未映射的${name}`,source:standard?'builtin':'custom',isActive:false,options:[]};
    const visible=compact?standard||d.isActive:!!found;
    if(visible||chosen(d,ids).length)rows.push(compact&&standard?{...d,name}:d);
  }
  if(compact){
    const primary=(d:Dimension)=>d.key==='category'||d.key==='tag';
    const picker=(d:Dimension)=><SitePicker key={d.key} dimension={d} value={chosen(d,ids)}
      busy={busy} ready={ready} open={opened===d.key} toggle={show=>setOpened(show?d.key:null)} onChange={values=>choose(d,values)}/>;
    return <div className="site-fields">{rows.filter(primary).map(picker)}
      <details onToggle={e=>{if(!e.currentTarget.open)setOpened(null)}}><summary>主演、玩法、服装与其他字段</summary>
        <div className="site-fields">{rows.filter(d=>!primary(d)).map(picker)}</div>
      </details>
    </div>;
  }
  return <>{!dimensions.length&&<p role="status">站点目录为空</p>}
    <div className="push-grid">{rows.map(d=><Checklist key={d.key} dimension={d} value={chosen(d,ids)} onChange={values=>choose(d,values)} busy={busy}/>)}</div></>;
}

export function useSiteDirectory(server:boolean){
  const [directory,setDirectory]=useState<Load<Catalog>&{value?:Catalog}>({kind:'loading'});
  const [attempt,setAttempt]=useState(0);
  useEffect(()=>{
    let live=true;
    catalog(server).then(value=>{
      if(live)setDirectory({kind:'ready',value});
    },e=>{
      if(live)setDirectory(prev=>({kind:'error',message:e.message,value:prev.value}));
    });
    return ()=>{live=false};
  },[server,attempt]);
  function refreshCatalog(){
    setDirectory(prev=>({kind:'loading',value:prev.value}));
    setAttempt(n=>n+1);
  }
  return {directory,refreshCatalog};
}
type SiteDirectory=ReturnType<typeof useSiteDirectory>;
type OptionsProps={draft:Draft;edit:(patch:Partial<Draft>)=>void;busy:boolean;siteDirectory:SiteDirectory};

export function PublishOptions({draft,edit,busy,siteDirectory:{directory,refreshCatalog}}:OptionsProps){
  const ids=draft.metadata??{};
  // Keep names visible during retries, but only accept new choices from a ready directory.
  const dimensions=directory.value?.dimensions??[];
  return <section className="panel site-options" aria-label="发布选项">
    <div className="section-title"><Tag size={15} aria-hidden="true"/><h2>发布选项</h2>
      <Button variant="ghost" className="small" disabled={busy||directory.kind==='loading'} onClick={refreshCatalog}>
        {directory.kind==='error'?'重试加载':'刷新站点选项'}</Button></div>
    <div className="inspector-body">
      {directory.kind==='loading'?<p role="status">正在加载站点选项…</p>:
       directory.kind==='error'?<p role="alert">{directory.message.includes('未连接站点目录')?'站点目录未连接。':`站点选项加载失败：${directory.message}`}</p>:
       !dimensions.some(d=>d.isActive&&d.options.some(o=>o.isActive))&&<p role="status">站点没有可用选项，请核对已选内容。</p>}
      <MetadataFields compact ready={directory.kind==='ready'} {...{ids,dimensions,busy}} choose={(d,values)=>edit({metadata:updateDimension(ids,d,values)})}/>
    </div>
  </section>;
}

async function api<T>(path:string,method='GET',data?:unknown):Promise<T>{
  const response=await fetch(`${route}${path}`,{method,cache:'no-store',...(data===undefined?{}:{body:JSON.stringify(data),headers:{'Content-Type':'application/json'}})});
  const body=response.status===204?null:await response.json().catch(()=>null);
  if(!response.ok)throw Error(typeof body?.detail==='string'?body.detail:`请求失败（${response.status}）`);
  return body;
}
async function catalog(server:boolean):Promise<Catalog>{
  let result:Catalog;
  if(server)result=await api<Catalog>('/metadata');
  else if(import.meta.env.DEV&&location.hostname==='127.0.0.1'){
    const response=await fetch('/api/demo-push/metadata',{cache:'no-store'});
    if(!response.ok)throw Error(`模拟目录读取失败（${response.status}）。`);
    result=await response.json();
  }else result=JSON.parse(fixture).data;
  if(!Array.isArray(result?.dimensions)||result.dimensions.some(d=>!Array.isArray(d?.options)))throw Error('目录返回格式不正确。');
  return result;
}
function localMappings():DirectoryMap{return JSON.parse(localStorage.getItem(mapKey)??'{}')}
function localCreated():BunnyRow[]{return JSON.parse(localStorage.getItem(createdKey)??'[]')}
function localBind(person:string,collection:string){
  const mappings=localMappings();
  if(Object.entries(mappings).some(([key,value])=>key!==person&&value===collection))throw Error('该 Bunny 目录已绑定到另一位网红。');
  localStorage.setItem(mapKey,JSON.stringify({...mappings,[person]:collection}));
}
async function pullBunny(server:boolean,person?:Option):Promise<BunnyDirectory>{
  if(server&&person)return api(`/bunny/collections/match/${encodeURIComponent(person.id)}`,'POST');
  if(server)return {...await api<{collections:BunnyRow[]}>('/bunny/collections'),state:null,collectionId:null};
  let seed=bunnyFixture;
  if(import.meta.env.DEV&&location.hostname==='127.0.0.1'){
    const response=await fetch('/api/demo-push/bunny/collections',{cache:'no-store'});
    if(!response.ok)throw Error(`模拟目录读取失败（${response.status}）。`);
    seed=(await response.json()).collections;
  }
  if(!Array.isArray(seed))throw Error('Bunny 目录格式不正确。');
  const collections=[...seed,...localCreated()];
  const base={collections,state:null,collectionId:null};
  if(!person)return base;
  const mappings=localMappings(),saved=mappings[person.id];
  if(collections.some(row=>row.id===saved))return {...base,state:'bound',collectionId:saved};
  const exact=collections.filter(row=>row.name.trim().normalize('NFC')===person.name.trim().normalize('NFC'));
  if(!exact.length)return {...base,state:'missing'};
  if(exact.length>1)return {...base,state:'ambiguous'};
  if(Object.values(mappings).includes(exact[0].id))return {...base,state:'occupied'};
  localBind(person.id,exact[0].id);
  return {...base,state:'matched',collectionId:exact[0].id};
}

function normalizePersonName(name:string){
  return name.trim().replace(/\s+/g,' ').toLowerCase();
}

type ChecklistProps={dimension:Dimension;value:string[];onChange:(value:string[])=>void;busy:boolean};
function SitePicker({dimension,value,onChange,busy,ready,open,toggle}:ChecklistProps&{ready:boolean;open:boolean;toggle:(show:boolean)=>void}){
  const id=useId();
  const trigger=useRef<HTMLButtonElement>(null);
  const options=useMemo(()=>new Map(dimension.options.map(o=>[o.id,o])),[dimension.options]);
  const available=ready&&dimension.isActive&&dimension.options.some(o=>o.isActive);
  function close(){toggle(false);trigger.current?.focus({preventScroll:true})}
  useEffect(()=>{
    if(!open)return;
    // The enclosing Radix dialog also handles Escape during document capture.
    function escape(event:KeyboardEvent){
      if(event.key!=='Escape'||event.isComposing||!trigger.current?.closest('[role="dialog"]')?.contains(document.activeElement))return;
      event.preventDefault();event.stopPropagation();close();
    }
    window.addEventListener('keydown',escape,true);
    return ()=>window.removeEventListener('keydown',escape,true);
  },[open,toggle]);
  return <div className="site-row">
    <label htmlFor={id}>{dimension.name}</label>
    <div className="min-w-0">
      <Button id={id} ref={trigger} className="site-trigger" aria-expanded={open} aria-controls={open?`${id}-options`:undefined}
        disabled={busy||(!open&&!available&&!value.length)} onClick={()=>toggle(!open)}>
        <span>{value.length?value.map(key=>{
          const option=options.get(key);
          const stale=ready&&(!dimension.isActive||!option?.isActive);
          return <span className="site-pill" key={key}>{stale?'已失效：':''}{option?.name??key}</span>;
        }):<small>{available?`选择${dimension.name}`:'暂不可选'}</small>}</span><ChevronDown size={14} aria-hidden="true"/>
      </Button>
      {open&&<div id={`${id}-options`} className="site-picker">
        <Checklist {...{dimension,value,onChange,busy}} compact ready={ready}/>
        <div className="site-actions">
          <Button variant="ghost" className="small" disabled={busy||!value.length} onClick={()=>onChange([])}>清空本项</Button>
          <Button variant="ghost" className="small" onClick={close}>完成</Button>
        </div>
      </div>}
    </div>
  </div>;
}

function Checklist({dimension,value,onChange,busy,compact=false,ready=true}:ChecklistProps&{compact?:boolean;ready?:boolean}){
  const [query,setQuery]=useState('');
  const searchRef=useRef<HTMLInputElement>(null);
  const isPerson=dimension.key==='person';
  const searchQuery=query.trim().toLowerCase();
  const nameQuery=isPerson?normalizePersonName(query):searchQuery;
  const options=dimension.options.filter(o=>ready&&dimension.isActive&&o.isActive);
  const visible=options.filter(({name,id,slug})=>{
    const searchName=isPerson?normalizePersonName(name):name.toLowerCase();
    return searchName.includes(nameQuery)||id.toLowerCase().includes(searchQuery)||slug?.toLowerCase().includes(searchQuery);
  });
  const stale=value.filter(id=>!options.some(o=>o.id===id));
  const searchInput=<input ref={searchRef} autoFocus={compact} type={compact?'search':'text'} aria-label={isPerson&&!compact?undefined:`搜索${dimension.name}`} value={query} onChange={e=>setQuery(e.target.value)} placeholder={compact?`搜索${dimension.name}`:'搜索名称或 ID'} disabled={!options.length}/>;
  return <fieldset className="push-dimension">
    <legend className={compact?'sr-only':undefined}>{dimension.name}{ready&&!dimension.isActive&&'（已停用）'} · 已选 {value.length}</legend>
    {isPerson&&!compact?<div className="push-name-search">
      <label>搜索网红{searchInput}</label>
      <Button type="button" className="small" disabled={!query} onClick={()=>{setQuery('');searchRef.current?.focus()}}>清空搜索</Button>
    </div>:searchInput}
    {!options.length?<p className="hint">暂无可选项</p>:!visible.length?<p className="hint" role="status">{isPerson&&!compact?'没有匹配的网红':'没有匹配选项'}</p>:
      <div className="push-options">{visible.map(o=><label key={o.id}><input type="checkbox" disabled={busy} checked={value.includes(o.id)} onChange={e=>onChange(e.target.checked?[...value,o.id]:value.filter(id=>id!==o.id))}/><span>{o.name}<small>{o.id}</small></span></label>)}</div>}
    {stale.map(id=><div className="push-line" key={id}><span>{ready?'已失效':'待核对'}：{id}</span><Button disabled={busy} onClick={()=>onChange(value.filter(v=>v!==id))}>移除</Button></div>)}
  </fieldset>;
}

type PushProps=OptionsProps&{server:boolean;single:string|null;dirty:boolean};
export function PushSettings({busy,...props}:PushProps){
  return <Modal label="推送设置" description="勾选要提交的站点选项，并指定本作品全部分集的 Bunny 目录。" trigger={<Button disabled={busy}>推送设置</Button>}>
    <PushForm {...props}/>
  </Modal>;
}

function PushForm({draft,edit,server,single,dirty,siteDirectory:{directory,refreshCatalog}}:Omit<PushProps,'busy'>){
  const [bunny,setBunny]=useState<Load<BunnyDirectory>|{kind:'idle'}>({kind:'idle'});
  const [manual,setManual]=useState(''),[result,setResult]=useState<Upload|null>(null);
  const [pending,setPending]=useState(false),[message,setMessage]=useState(''),[problem,setProblem]=useState('');
  const person=draft.bunnyPersonId??'';
  const ids=draft.metadata??{};
  const dimensions=directory.kind==='ready'?directory.value.dimensions:[];
  const people=dimensions.find(d=>d.key==='person'&&d.isActive)?.options.filter(o=>o.isActive)??[];
  const selected=people.find(o=>o.id===person);
  const pulled=bunny.kind==='ready'?bunny.value:null;
  const mapping=pulled?.collectionId;
  const manualRows=pulled?.state==='reconcile'?pulled.collections.filter(row=>pulled.candidateIds?.includes(row.id)):pulled?.collections??[];

  // Resolve automatically when a route person is selected or a saved work is reopened.
  useEffect(()=>{
    if(!selected)return;
    let live=true;
    setBunny({kind:'loading'});
    pullBunny(server,selected).then(value=>{if(live)setBunny({kind:'ready',value})},e=>{if(live)setBunny({kind:'error',message:e.message})});
    return ()=>{live=false};
  },[server,selected]);

  function choose(d:Dimension,values:string[]){
    edit({metadata:updateDimension(ids,d,values)});
    setResult(null);
  }
  async function action(run:()=>Promise<void>){
    setPending(true);setProblem('');setMessage('');setResult(null);
    try{await run()}catch(e){setProblem((e as Error).message)}finally{setPending(false)}
  }
  async function refresh(){
    setBunny({kind:'loading'});setManual('');
    try{
      const value=await pullBunny(server,selected);
      setBunny({kind:'ready',value});
      return value;
    }catch(e){setBunny({kind:'error',message:(e as Error).message});return null}
  }
  function changeMapping(method:'POST'|'PUT'){
    void action(async()=>{
      if(!selected||!pulled||pulled.collectionId)return;
      if(method==='PUT'&&!pulled.collections.some(row=>row.id===manual))throw Error('请从已拉取的目录选择。');
      let created=false;
      if(server){
        try{
          const response=await api<{created?:boolean}>(`/bunny/collections/${encodeURIComponent(person)}`,method,method==='PUT'?{collectionId:manual}:undefined);
          created=!!response.created;
        }catch(error){
          if(method==='POST'&&(await refresh())?.collectionId){setMessage('已从 Bunny 读回并绑定目录。');return}
          throw error;
        }
      }else{
        const latest=await pullBunny(false,selected);
        if(!latest.collectionId){
          if(method==='PUT'){
            if(!latest.collections.some(row=>row.id===manual))throw Error('目录已变化，请重新拉取。');
            localBind(person,manual);
          }else{
            if(latest.state==='ambiguous')throw Error('已有多个同名目录，请手动指定。');
            const row={id:crypto.randomUUID(),name:selected.name};
            localStorage.setItem(createdKey,JSON.stringify([...localCreated(),row]));
            localBind(person,row.id);
            created=true;
          }
        }
      }
      const updated=await refresh();
      if(updated?.collectionId)setMessage(created?`「${selected.name}」的目录已创建并绑定。`:'目录已绑定。');
    });
  }
  function simulate(){
    void action(async()=>{
      if(!selected)throw Error('请选择本作品的 Bunny 路由网红。');
      const refreshed=await refresh();
      if(!refreshed)return;
      const target=refreshed.collectionId;
      if(!target)throw Error('所选网红未配置 Bunny 目录，无法上传。');
      if(server){
        if(dirty)throw Error('请保存草稿后再试跑。');
        const slot=slotOf(single),saved=await loadServerDraft(slot);
        if(!saved||saved.draft.id!==draft.id||saved.draft.revision!==draft.revision)throw Error('草稿版本已变化，请重新打开后重试。');
        setResult(await api<Upload>(`/bunny/simulate/${encodeURIComponent(slot)}`,'POST',{version:saved.version}));
      }else{
        const episodes=await Promise.all(draft.episodes.map(async(e,i)=>{
          const hash=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(`${target}:${e.id}:${e.asset}`));
          const h=Array.from(new Uint8Array(hash),x=>x.toString(16).padStart(2,'0')).join('');
          return {sourceEpisodeKey:e.id,episodeNumber:i+1,title:(e.title.trim()||draft.mode!=='single')?e.title:draft.title,bunnyVideoId:`${h.slice(0,8)}-${h.slice(8,12)}-5${h.slice(13,16)}-8${h.slice(17,20)}-${h.slice(20,32)}`};
        }));
        setResult({collectionId:target,payload:{...ids,episodes}});
      }
      setMessage('模拟上传成功，分集已路由到所选网红目录。');
    });
  }

  return <div className="push-form">
    <section aria-label="站点元数据">
      <div className="push-line"><h3>站点元数据</h3><Button disabled={pending||directory.kind==='loading'} onClick={refreshCatalog}>刷新目录</Button></div>
      {directory.kind==='loading'?<p role="status">正在加载站点目录…</p>:
       directory.kind==='error'?<div className="push-line"><p role="alert">目录读取失败：{directory.message}</p><Button onClick={refreshCatalog}>重试目录</Button></div>:
       <MetadataFields {...{ids,dimensions,choose}} busy={pending}/>}
      <small>选项按 ID 提交；保存草稿后刷新可恢复勾选。已取消的维度传空数组。</small>
    </section>
    <section aria-label="Bunny 分集目录">
      <h3>Bunny 分集目录</h3>
      <label>路由网红<select value={person} onChange={e=>{edit({bunnyPersonId:e.target.value||undefined});setBunny({kind:'idle'});setManual('');setProblem('');setMessage('');setResult(null)}} disabled={pending||bunny.kind==='loading'||(!people.length&&!person)}>
        <option value="">请选择网红</option>{person&&!selected&&<option value={person}>不可用 · {person}</option>}
        {people.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}
      </select></label>
      <div className="push-line"><Button disabled={pending||bunny.kind==='loading'} onClick={()=>void action(async()=>{await refresh()})}>{bunny.kind==='error'?'重试拉取 Bunny 目录':pulled?'重新拉取 Bunny 目录':'拉取 Bunny 目录'}</Button></div>
      <small>忽略名称首尾空白，唯一完全同名才自动绑定；多个同名时按目录 ID 手动指定。仍有效的绑定会保留。</small>
      {bunny.kind==='loading'&&<p role="status">正在加载 Bunny 目录…</p>}
      {bunny.kind==='error'&&<p role="alert">Bunny 目录拉取失败：{bunny.message}</p>}
      {pulled&&(pulled.collections.length?<details><summary>已拉取 {pulled.collections.length} 个 Bunny 目录</summary><ul className="push-collections" aria-label="已拉取的 Bunny 目录">{pulled.collections.map(row=><li key={row.id}>{row.name} · <code>{row.id}</code></li>)}</ul></details>:<p role="status">Bunny 目录为空</p>)}
      {selected&&pulled&&<>
        {mapping?<p role="status">{pulled.state==='matched'?'已自动匹配':'已绑定目录'}：{pulled.collections.find(row=>row.id===mapping)?.name} · <code data-testid="bunny-binding">{mapping}</code></p>:
          <><p>{pulled.state==='reconcile'?'创建回执待核对。请重新拉取目录，若出现多条候选，请核对 Bunny 中的目录 ID 后手动绑定。':pulled.state==='ambiguous'?'有多个同名 Bunny 目录，请按 ID 手动指定。':pulled.state==='occupied'?'同名目录已绑定到其他网红；请创建独立目录或手动指定。':'没有同名 Bunny 目录；可按网红名新建，或手动指定。'}</p>
          {manualRows.length>0&&<label>从 Bunny 目录手动指定<select value={manual} onChange={e=>setManual(e.target.value)} disabled={pending}><option value="">请选择目录</option>{manualRows.map(row=><option key={row.id} value={row.id}>{row.name} · {row.id}</option>)}</select></label>}
          <div className="push-line">{pulled.state!=='ambiguous'&&pulled.state!=='reconcile'&&<Button disabled={pending} onClick={()=>changeMapping('POST')}>按网红名创建目录</Button>}
          {manualRows.length>0&&<Button disabled={pending||!manual} onClick={()=>changeMapping('PUT')}>绑定所选目录</Button>}</div></>}
      </>}
      {!server&&<Button variant="primary" disabled={pending||bunny.kind==='loading'||directory.kind!=='ready'} onClick={simulate}>模拟上传分集</Button>}
      {problem&&<p role="alert">{problem}</p>}{message&&<p role="status">{message}</p>}
      {result&&<p>目标目录 <code data-testid="push-collection">{result.collectionId}</code> · {result.payload.episodes.length} 集</p>}
    </section>
    <section aria-label="发布载荷"><h3>{result?'模拟发布载荷':'元数据载荷'}</h3><pre data-testid="push-payload">{JSON.stringify(result?.payload??ids,null,2)}</pre></section>
  </div>;
}
