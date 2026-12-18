import {useEffect,useMemo,useRef,useState} from 'react';
import {Check,RefreshCw,Search,Tag,X} from 'lucide-react';
import fixture from '../server/app/mock_metadata.json?raw';
import bunnyFixture from '../server/app/mock_bunny_collections.json';
import type {Draft} from './model';
import {matchBunnyTitle,searchText,type BunnyDirectory,type BunnyRow} from './bunny';
import {isVideoFilename} from './work-title';
import type {BunnyRoute} from './routes';
import {Button,Modal} from './ui';

const fields={category:'categoryIds',tag:'tagIds',person:'personIds',playstyle:'playstyleIds',outfit:'outfitIds'} as const;
type Field=typeof fields[keyof typeof fields];
export type SiteIds=Partial<Record<Field,string[]>>&{auxiliary?:Record<string,string[]>;price?:string};
type Option={id:string;name:string;slug?:string;isActive:boolean};
type Dimension={key:string;name:string;source:'builtin'|'custom';isActive:boolean;options:Option[]};
type DirectoryMap=Record<string,string>;
type Catalog={dimensions:Dimension[]};
type Load<T>={kind:'loading'}|{kind:'error';message:string}|{kind:'ready';value:T};
type Upload={collectionId:string;payload:SiteIds&{episodes:{sourceEpisodeKey:string;episodeNumber:number;title:string;bunnyVideoId:string}[]}};
const mapKey='winter-workbench-v1:bunny-collections';
const createdKey=`${mapKey}:created`;
const route='/api/push';
function builtin(d:Dimension){return d.source==='builtin'&&Object.hasOwn(fields,d.key)?fields[d.key as keyof typeof fields]:undefined}
function chosen(d:Dimension,value:SiteIds){
  const key=builtin(d);
  // 旧草稿可能用数字保存选项，站点目录一律使用字符串 ID。
  return ((key?value[key]:value.auxiliary?.[d.key])??[]).map(String);
}
export function updateDimension(ids:SiteIds,d:Dimension,values:string[]){
  const key=builtin(d);
  return key?{...ids,[key]:values}:{...ids,auxiliary:{...ids.auxiliary,[d.key]:values}};
}
const labels={category:'分类',tag:'标签',person:'主演',playstyle:'玩法',outfit:'服装'};
type MetadataProps={ids:SiteIds;dimensions:Dimension[];busy:boolean;choose:(d:Dimension,values:string[])=>void};
function dimensionRows(ids:SiteIds,dimensions:Dimension[],editor:boolean){
  const byKey=new Map(dimensions.map(d=>[d.key,d]));
  const keys=new Set([...Object.keys(fields),...byKey.keys(),...Object.keys(ids.auxiliary??{})]);
  const rows:Dimension[]=[];
  for(const key of keys){
    const standard=Object.hasOwn(fields,key);
    const name=standard?labels[key as keyof typeof fields]:key;
    const found=byKey.get(key);
    const d:Dimension=found??{key,name:editor?name:`未映射的${name}`,source:standard?'builtin':'custom',isActive:false,options:[]};
    if((editor?d.isActive:found)||chosen(d,ids).length)rows.push(editor&&standard?{...d,name}:d);
  }
  return rows;
}

export function MetadataFields({ids,dimensions,busy,choose}:MetadataProps){
  const rows=dimensionRows(ids,dimensions,false);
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

export function selectedSiteOptions(ids:SiteIds={},site:SiteDirectory){
  const dimensions=site.directory.value?.dimensions??[];
  return dimensionRows(ids,dimensions,true).flatMap(d=>{
    const selected=chosen(d,ids);
    if(!selected.length)return [];
    const options=new Map(d.options.map(option=>[option.id,option]));
    const activeNames=selected.flatMap(id=>{
      const option=options.get(id);
      return d.isActive&&option?.isActive?[option.name]:[];
    });
    return [{key:d.key,name:d.name,activeNames,values:selected.map(id=>options.get(id)?.name??`ID ${id}`)}];
  });
}

export function PublishOptions({draft,edit,busy,siteDirectory:{directory,refreshCatalog},bunny}:OptionsProps&{bunny:BunnyState}){
  const ids=draft.metadata??{};
  const dimensions=directory.value?.dimensions??[];
  return <section className="site-options" aria-label="发布选项">
    <div className="section-title"><Tag size={15} aria-hidden="true"/><h2>发布选项</h2>
      <Button variant="ghost" className="small" disabled={busy||directory.kind==='loading'} onClick={refreshCatalog}>
        {directory.kind==='error'?'重试加载':'刷新站点选项'}</Button></div>
    <BunnyChoices {...{draft,edit,busy,bunny}}/>
    {directory.kind==='loading'&&<p role="status">正在加载站点选项…</p>}
    {directory.kind==='error'&&<p role="alert">站点选项加载失败：{directory.message}</p>}
    <SiteChoices ready={directory.kind==='ready'} {...{ids,dimensions,busy}} choose={(d,values)=>edit({metadata:updateDimension(ids,d,values)})}/>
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
  if(server){
    const directory=person
      ?await api<BunnyDirectory>(`/bunny/collections/match/${encodeURIComponent(person.id)}?editor=true`,'POST')
      :await api<BunnyDirectory>('/bunny/collections?editor=true');
    if(!directory.library||!directory.mappings||!Array.isArray(directory.collections))throw Error('Bunny 合集数据不完整，请刷新。');
    return directory;
  }
  let seed=bunnyFixture;
  if(import.meta.env.DEV&&location.hostname==='127.0.0.1'){
    const response=await fetch('/api/demo-push/bunny/collections',{cache:'no-store'});
    if(!response.ok)throw Error(`模拟目录读取失败（${response.status}）。`);
    seed=(await response.json()).collections;
  }
  if(!Array.isArray(seed))throw Error('Bunny 目录格式不正确。');
  const collections=[...seed,...localCreated()];
  const mappings=localMappings();
  const base={collections,library:'mock-library',mappings,state:null,collectionId:null};
  if(!person)return base;
  const saved=mappings[person.id];
  if(collections.some(row=>row.id===saved))return {...base,state:'bound',collectionId:saved};
  const exact=collections.filter(row=>row.name.trim().normalize('NFC')===person.name.trim().normalize('NFC'));
  if(!exact.length)return {...base,state:'missing'};
  if(exact.length>1)return {...base,state:'ambiguous'};
  if(Object.values(mappings).includes(exact[0].id))return {...base,state:'occupied'};
  localBind(person.id,exact[0].id);
  return {...base,mappings:localMappings(),state:'matched',collectionId:exact[0].id};
}

export function useBunnyDirectory(server:boolean,draft:Draft,{directory}:SiteDirectory,sourceTitle:string){
  const [attempt,setAttempt]=useState(0);
  const [response,setResponse]=useState<{person?:Option;attempt:number;result:Load<BunnyDirectory>}>();
  const people=useMemo(()=>directory.value?.dimensions.find(d=>d.key==='person'&&d.isActive)
    ?.options.filter(o=>o.isActive)??[],[directory.value]);
  const person=people.find(p=>p.id===draft.bunnyPersonId);
  const waiting=!!draft.bunnyPersonId&&directory.kind==='loading';
  useEffect(()=>{
    if(waiting)return;
    let live=true;
    pullBunny(server,person).then(value=>{
      if(live)setResponse({person,attempt,result:{kind:'ready',value}});
    },error=>{
      if(live)setResponse({person,attempt,result:{kind:'error',message:error.message}});
    });
    return ()=>{live=false};
  },[server,person,attempt,waiting]);
  const result:Load<BunnyDirectory>=!waiting&&response?.attempt===attempt&&response.person===person
    ?response.result:{kind:'loading'};
  const data=result.kind==='ready'?result.value:undefined;
  const direct=draft.routes?.bunny;
  const collectionId=direct?.id??data?.collectionId;
  const collection=data&&(!direct||direct.library===data.library)
    ?data.collections.find(row=>row.id===collectionId):undefined;
  function issue(){
    if(result.kind==='loading')return '正在读取 Bunny 合集，请稍候。';
    if(result.kind==='error')return result.message;
    if(direct&&!collection)return '原来的 Bunny 合集已失效或视频库已切换，请重新选择。';
    if(draft.bunnyPersonId&&!person)return '原来绑定的人物不可用，请重新选择。';
    if(!collection)return '请在「发布选项」选择 Bunny 合集。';
    return '';
  }
  const match=useMemo(()=>{
    if(directory.kind==='loading')return;
    const title=isVideoFilename(draft.title)?'':draft.title;
    const current=matchBunnyTitle(title,data,people);
    if(!sourceTitle||current.ambiguous||current.person||current.rows.length)return current;
    return matchBunnyTitle(sourceTitle,data,people);
  },[draft.title,sourceTitle,data,people,directory.kind]);
  return {server,people,person,data,result,collection,match,siteReady:directory.kind==='ready',issue:issue(),refresh:()=>setAttempt(n=>n+1)};
}
type BunnyState=ReturnType<typeof useBunnyDirectory>;

function BunnyChoices({draft,edit,busy,bunny}:Pick<OptionsProps,'draft'|'edit'|'busy'>&{bunny:BunnyState}){
  const {server,people,person,data,result,collection,match,refresh}=bunny;
  const [query,setQuery]=useState('');
  const [showPeople,setShowPeople]=useState(false);
  const [pending,setPending]=useState(false);
  const [problem,setProblem]=useState('');
  const [manual,setManual]=useState('');
  const direct=draft.routes?.bunny;
  const [automatic,setAutomatic]=useState(!direct&&!draft.bunnyPersonId);
  const locked=busy||pending;
  const term=searchText(query);
  const needsBinding=!!person&&!!data&&!collection;
  const target=match?.target;
  const autoPerson=useRef<string | undefined>(undefined);
  const selected=draft.metadata?.personIds;
  const matchedId=match?.person?.id;

  // 主演独立于视频去向。保留已有选择和编辑明确清空的空数组。
  useEffect(()=>{
    if(locked||!match||!bunny.siteReady)return;
    if(selected && (selected.length!==1||selected[0]!==autoPerson.current)){
      autoPerson.current=undefined;
      return;
    }
    if(matchedId===selected?.[0])return;
    autoPerson.current=matchedId;
    edit({metadata:{...draft.metadata,personIds:matchedId?[matchedId]:undefined}});
  },[locked,match,matchedId,selected,draft.metadata,edit,bunny.siteReady]);

  function changeRoute(route?:BunnyRoute,personId?:string){
    edit({routes:{...draft.routes,bunny:route},bunnyPersonId:personId});
  }
  // 只让本次自动选中的合集跟随标题。打开已保存的去向或手动改选后，需主动恢复匹配。
  useEffect(()=>{
    if(!automatic||locked||!data||!match||draft.bunnyPersonId)return;
    if(direct&&direct.library!==data.library)return;
    if(target?.id!==direct?.id)changeRoute(target?{id:target.id,library:data.library}:undefined);
  },[automatic,locked,data,match,direct,draft.bunnyPersonId]);

  function choose(route?:BunnyRoute,personId?:string){
    setAutomatic(false);
    setManual('');
    setProblem('');
    setShowPeople(false);
    setQuery('');
    changeRoute(route,personId);
  }

  async function bind(owner:Option,create:boolean){
    if(!data||locked||collection)return;
    setPending(true);
    setProblem('');
    try{
      if(server){
        await api(`/bunny/collections/${encodeURIComponent(owner.id)}`,create?'POST':'PUT',
          create?undefined:{collectionId:manual});
      }else{
        const latest=await pullBunny(false,owner);
        if(!latest.collectionId){
          if(create){
            if(latest.state==='ambiguous')throw Error('已有多个同名合集，请手动指定。');
            const row={id:crypto.randomUUID(),name:owner.name};
            localStorage.setItem(createdKey,JSON.stringify([...localCreated(),row]));
            localBind(owner.id,row.id);
          }else{
            if(!latest.collections.some(row=>row.id===manual))throw Error('合集已变化，请刷新后重试。');
            localBind(owner.id,manual);
          }
        }
      }
      setQuery('');
    }catch(error){
      setProblem((error as Error).message);
    }finally{
      setManual('');
      setPending(false);
      refresh();
    }
  }

  const matchingPeople=useMemo(()=>{
    if(term)return people.filter(p=>matchesOption(p,term));
    if(showPeople)return people;
    if(!collection&&!person)return match?.persons??[];
    return [];
  },[term,people,showPeople,collection,person,match]);
  const {ordered,duplicates}=useMemo(()=>{
    const candidates=data?.state==='reconcile'?new Set(data.candidateIds):null;
    const suggested=new Set(match?.rows.map(row=>row.id));
    const names=new Set<string>(),duplicates=new Set<string>();
    const first:BunnyRow[]=[],others:BunnyRow[]=[];
    for(const row of data?.collections??[]){
      const name=searchText(row.name);
      if(names.has(name))duplicates.add(name);
      names.add(name);
      if(candidates&&!candidates.has(row.id))continue;
      if(term&&!name.includes(term)&&!row.id.toLowerCase().includes(term))continue;
      if(row.id===collection?.id)first.unshift(row);
      else if(suggested.has(row.id))first.push(row);
      else others.push(row);
    }
    return {ordered:first.concat(others),duplicates};
  },[data,match,collection,term]);
  const suggestedPerson=automatic&&!collection&&!term&&!match?.ambiguous&&match?.persons.length===1
    ?people.find(p=>p.id===match.persons[0].id):undefined;
  return <section className="site-row bunny-row" aria-label="Bunny 合集">
    <div className="site-heading">
      <h3>Bunny 合集 {data&&<small>{data.collections.length}</small>}</h3>
      <Button variant="ghost" className="small" disabled={locked||result.kind==='loading'}
        onClick={()=>{setManual('');setProblem('');refresh()}}>
        <RefreshCw size={12} aria-hidden="true"/>{result.kind==='error'?'重试':'刷新合集'}
      </Button>
    </div>
    <div className="bunny-fields">
      <div className="bunny-tools">
        <label><Search size={15} aria-hidden="true"/><input id="bunny-search" type="search" aria-label="搜索 Bunny 合集或人物"
          placeholder="搜索 Bunny 合集、人物或 ID" value={query} onChange={e=>setQuery(e.target.value)}/></label>
        {people.length>0&&<Button className="small" aria-pressed={showPeople} disabled={locked}
          onClick={()=>setShowPeople(!showPeople)}>按人物绑定</Button>}
      </div>
      {result.kind==='loading'&&<p role="status">正在读取 Bunny 合集…</p>}
      {result.kind==='error'&&<div className="push-line">
        <p role="alert">Bunny 合集读取失败，{result.message}</p>
        {draft.bunnyPersonId&&<Button className="small" disabled={locked} onClick={()=>choose()}>清除人物并重选合集</Button>}
      </div>}
      {data&&<div className="push-line bunny-current">
        {collection?<span role="status"><Check size={14} aria-hidden="true"/>
          {person?`${person.name} 已绑定`:automatic?'标题已匹配':'已选择'} <strong>{collection.name}</strong>
          <code data-testid="bunny-binding">{collection.id}</code></span>:
          direct||draft.bunnyPersonId&&!person?<p role="alert">{bunny.issue}</p>:
          person?<p role="status"><strong>{person.name}</strong> · {bindingHint(data)}</p>:
          <p role="status">{match?.ambiguous?'标题匹配到多个候选，请选择一个合集。':
            suggestedPerson?`标题匹配到「${suggestedPerson.name}」，暂无可自动使用的合集。`:
            !data.collections.length?'Bunny 暂无合集，请按人物创建。':'请选择一个合集，用于本作品的全部分集。'}</p>}
        {suggestedPerson&&<Button className="small" disabled={locked} onClick={()=>{
          choose(undefined,suggestedPerson.id);
          void bind(suggestedPerson,true);
        }}>创建「{suggestedPerson.name}」并绑定</Button>}
        {(direct||draft.bunnyPersonId)&&<Button variant="ghost" className="small" disabled={locked}
          onClick={()=>choose()}>清除选择</Button>}
        {!automatic&&<Button variant="ghost" className="small" disabled={locked}
          onClick={()=>{choose();setAutomatic(true)}}>按标题匹配</Button>}
      </div>}
      {matchingPeople.length>0&&<div className="site-choices bunny-choices" aria-label="选择绑定人物">
        {matchingPeople.map(p=><Button key={p.id} className="site-choice" aria-pressed={p.id===person?.id}
          disabled={locked} onClick={()=>choose(undefined,p.id)} title={p.id}>人物 · {p.name} <small>{p.id}</small></Button>)}
      </div>}
      {data&&ordered.length>0&&<div className="site-choices bunny-choices" aria-label="可选 Bunny 合集">
        {ordered.map(row=>{
          const checked=row.id===(needsBinding?manual:collection?.id);
          return <Button key={row.id} className="site-choice" aria-pressed={checked} disabled={locked}
            title={`${row.name} · ${row.id}`} onClick={()=>{
              if(needsBinding)setManual(checked?'':row.id);
              else choose({library:data.library,id:row.id});
            }}>
            {checked&&<Check size={13} aria-hidden="true"/>}
            <span>{row.name}{duplicates.has(searchText(row.name))&&<small> · {row.id}</small>}</span>
          </Button>;
        })}
      </div>}
      {data&&term&&!ordered.length&&!matchingPeople.length&&<p role="status">没有匹配的合集或人物。</p>}
      {needsBinding&&<div className="push-line">
        {data.state!=='ambiguous'&&data.state!=='reconcile'&&<Button className="small" disabled={locked}
          onClick={()=>void bind(person,true)}>创建「{person.name}」并绑定</Button>}
        <Button className="small" variant="primary" disabled={locked||!manual||!ordered.some(row=>row.id===manual)}
          onClick={()=>void bind(person,false)}>绑定所选合集</Button>
      </div>}
      {problem&&!collection&&<p role="alert">{problem}</p>}
    </div>
  </section>;
}

function bindingHint(data:BunnyDirectory){
  switch(data.state){
    case 'reconcile':return '创建结果待核对，请刷新或按 ID 绑定候选合集。';
    case 'ambiguous':return '存在多个同名合集，请按 ID 选择后绑定。';
    case 'occupied':return '同名合集已绑定其他人物，可创建或指定其他合集。';
    default:return '暂无同名合集，可按人物名创建或选择已有合集绑定。';
  }
}

function matchesOption(option:Option,query:string){
  return searchText(option.name).includes(query)||option.id.toLowerCase().includes(query)||option.slug?.toLowerCase().includes(query);
}

function optionGroup(d:Dimension,ids:SiteIds){
  const selected=new Set(chosen(d,ids));
  const options=new Map<string,Option>();
  const names=new Set<string>(),duplicates=new Set<string>();
  for(const option of d.options){
    if(!(d.isActive&&option.isActive)&&!selected.has(option.id))continue;
    options.set(option.id,option);
    if(names.has(option.name))duplicates.add(option.name);
    names.add(option.name);
  }
  // 目录已删除的选项仍要在原分组显示，允许从旧草稿单独移除。
  for(const id of selected){
    if(!options.has(id))options.set(id,{id,name:id,isActive:false});
  }
  return {d,selected,options:[...options.values()],duplicates};
}

function SiteChoices({ids,dimensions,busy,ready,choose}:MetadataProps&{ready:boolean}){
  const [query,setQuery]=useState('');
  const [onlySelected,setOnlySelected]=useState(false);
  const term=searchText(query);
  const groups=useMemo(()=>dimensionRows(ids,dimensions,true).map(d=>optionGroup(d,ids)),[ids,dimensions]);
  const total=groups.reduce((sum,g)=>sum+g.options.length,0);
  const count=groups.reduce((sum,g)=>sum+g.selected.size,0);
  if(!total)return ready?<p role="status">站点没有可用选项，请检查站点目录。</p>:null;
  const rows=groups.map(({d,selected,options,duplicates})=>{
    const matchGroup=searchText(d.name).includes(term);
    const visible=options.filter(o=>(!onlySelected||selected.has(o.id))&&(matchGroup||matchesOption(o,term)));
    if(!visible.length)return null;
    function toggle(id:string){
      const next=new Set(selected);
      if(!next.delete(id))next.add(id);
      choose(d,[...next]);
    }
    return <section className="site-row" key={d.key} aria-label={d.name}>
      <div className="site-heading">
        <h3>{d.name} <small>{selected.size}/{options.length}</small></h3>
        {selected.size>0&&!term&&<Button variant="ghost" className="small" aria-label={`清空${d.name}`} disabled={busy} onClick={()=>choose(d,[])}>清空</Button>}
      </div>
      <div className="site-choices">
        {visible.map(o=>{
          const checked=selected.has(o.id);
          const stale=checked&&(!ready||!d.isActive||!o.isActive);
          return <Button key={o.id} className={`site-choice${stale?' stale':''}`} title={`${o.name} · ${o.id}`}
            aria-pressed={checked} disabled={busy||(!checked&&(!ready||selected.size>=200))} onClick={()=>toggle(o.id)}>
            {checked&&(stale?<X size={13} aria-hidden="true"/>:<Check size={13} aria-hidden="true"/>)}
            <span>{stale&&(ready?'已失效：':'待核对：')}{o.name}{duplicates.has(o.name)&&` · ${o.id}`}</span>
          </Button>;
        })}
        {selected.size>=200&&<p role="status">本组已选满 200 项，请先取消部分选择。</p>}
      </div>
    </section>;
  });
  return <>
    <div className="site-tools">
      <label><Search size={15} aria-hidden="true"/><input type="search" aria-label="搜索发布选项" placeholder="搜索名称、分组或 ID" value={query} onChange={e=>setQuery(e.target.value)}/></label>
      <Button aria-pressed={onlySelected} onClick={()=>setOnlySelected(!onlySelected)}>只看已选 <span aria-live="polite">{count}</span></Button>
    </div>
    {rows.some(Boolean)?rows:<div className="site-empty" role="status">
      <p>{onlySelected&&!count?'还没有选中任何选项':'没有匹配的选项'}</p>
      <Button className="small" onClick={()=>{setQuery('');setOnlySelected(false)}}>显示全部选项</Button>
    </div>}
  </>;
}

type ChecklistProps={dimension:Dimension;value:string[];onChange:(value:string[])=>void;busy:boolean};
function Checklist({dimension,value,onChange,busy}:ChecklistProps){
  const [query,setQuery]=useState('');
  const searchRef=useRef<HTMLInputElement>(null);
  const isPerson=dimension.key==='person';
  const term=searchText(query);
  const options=dimension.options.filter(o=>dimension.isActive&&o.isActive);
  const visible=options.filter(o=>matchesOption(o,term));
  const stale=value.filter(id=>!options.some(o=>o.id===id));
  const searchInput=<input ref={searchRef} type="text" aria-label={isPerson?undefined:`搜索${dimension.name}`} value={query} onChange={e=>setQuery(e.target.value)} placeholder="搜索名称或 ID" disabled={!options.length}/>;
  return <fieldset className="push-dimension">
    <legend>{dimension.name}{!dimension.isActive&&'（已停用）'} · 已选 {value.length}</legend>
    {isPerson?<div className="push-name-search">
      <label>搜索网红{searchInput}</label>
      <Button type="button" className="small" disabled={!query} onClick={()=>{setQuery('');searchRef.current?.focus()}}>清空搜索</Button>
    </div>:searchInput}
    {!options.length?<p className="hint">暂无可选项</p>:!visible.length?<p className="hint" role="status">{isPerson?'没有匹配的网红':'没有匹配选项'}</p>:
      <div className="push-options">{visible.map(o=><label key={o.id}><input type="checkbox" disabled={busy||value.length>=200&&!value.includes(o.id)} checked={value.includes(o.id)} onChange={e=>onChange(e.target.checked?[...value,o.id]:value.filter(id=>id!==o.id))}/><span>{o.name}<small>{o.id}</small></span></label>)}</div>}
    {stale.map(id=><div className="push-line" key={id}><span>已失效：{id}</span><Button disabled={busy} onClick={()=>onChange(value.filter(v=>v!==id))}>移除</Button></div>)}
  </fieldset>;
}

type PushProps=OptionsProps&{bunny:BunnyState};
export function PushSettings({busy,...props}:PushProps){
  return <Modal label="推送设置" description="勾选站点选项并查看发布载荷。" trigger={<Button disabled={busy}>推送设置</Button>}>
    <PushForm {...props}/>
  </Modal>;
}

function PushForm({draft,edit,bunny,siteDirectory:{directory,refreshCatalog}}:Omit<PushProps,'busy'>){
  const [result,setResult]=useState<Upload|null>(null);
  const [pending,setPending]=useState(false);
  const [problem,setProblem]=useState('');
  const ids=draft.metadata??{};
  const dimensions=directory.kind==='ready'?directory.value.dimensions:[];
  function choose(d:Dimension,values:string[]){
    edit({metadata:updateDimension(ids,d,values)});
    setResult(null);
  }
  async function simulate(){
    const target=bunny.collection?.id;
    if(!target||bunny.issue){setProblem(bunny.issue);return}
    setPending(true);
    setProblem('');
    setResult(null);
    try{
      const episodes=await Promise.all(draft.episodes.map(async(e,i)=>{
        const hash=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(`${target}:${e.id}:${e.asset}`));
        const h=Array.from(new Uint8Array(hash),x=>x.toString(16).padStart(2,'0')).join('');
        const title=e.title.trim()||draft.mode!=='single'?e.title:draft.title;
        const bunnyVideoId=`${h.slice(0,8)}-${h.slice(8,12)}-5${h.slice(13,16)}-8${h.slice(17,20)}-${h.slice(20,32)}`;
        return {sourceEpisodeKey:e.id,episodeNumber:i+1,title,bunnyVideoId};
      }));
      setResult({collectionId:target,payload:{...ids,episodes}});
    }catch(error){setProblem((error as Error).message)}
    finally{setPending(false)}
  }
  return <div className="push-form">
    <section aria-label="站点元数据">
      <div className="push-line"><h3>站点元数据</h3><Button disabled={pending||directory.kind==='loading'} onClick={refreshCatalog}>刷新目录</Button></div>
      {directory.kind==='loading'?<p role="status">正在加载站点目录…</p>:
       directory.kind==='error'?<div className="push-line"><p role="alert">目录读取失败：{directory.message}</p><Button onClick={refreshCatalog}>重试目录</Button></div>:
       <MetadataFields {...{ids,dimensions,choose}} busy={pending}/>}
      <small>选项按 ID 提交；保存草稿后刷新可恢复勾选。已取消的维度传空数组。</small>
    </section>
    {!bunny.server&&<section aria-label="模拟上传">
      <Button variant="primary" disabled={pending||bunny.result.kind==='loading'||directory.kind!=='ready'} onClick={()=>void simulate()}>模拟上传分集</Button>
      {problem&&<p role="alert">{problem}</p>}
      {result&&<p role="status">目标合集 <code data-testid="push-collection">{result.collectionId}</code> · {result.payload.episodes.length} 集</p>}
    </section>}
    <section aria-label="发布载荷"><h3>{result?'模拟发布载荷':'元数据载荷'}</h3><pre data-testid="push-payload">{JSON.stringify(result?.payload??ids,null,2)}</pre></section>
  </div>;
}
