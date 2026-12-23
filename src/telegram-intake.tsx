import {useEffect,useRef,useState} from 'react';
import {createPortal} from 'react-dom';
import type {FormEvent,ReactNode} from 'react';
import {Check,Minus,MoreHorizontal,SlidersHorizontal,RefreshCw,Search,Pause,Play,Filter} from 'lucide-react';
import {time} from './model';
import {loadServerTopics} from './persist';
import type {ServerSource,TopicFetch} from './persist';
import {Button,Modal} from './ui';
import {previewIntake,type RecollectPreview} from './telegram-intake-api';
import {TelegramThumbnail} from './telegram-thumbnail';
import {sourceApi,batchUrl,retryIds,scopeQuery,restoreScope,topicAvailable,listenChangedEvent} from './telegram-intake-api';
import {writeRoute} from './app-routes';
import {enqueueIntake,historyCandidates,historyGroups,historyRange,readHistory,readIntakeJob,TelegramIntakeError} from './telegram-intake-api';
import type {HistoryItem,HistoryOrder,HistoryRange,IntakeJob,IntakeScope,RangeFields,HistoryScan,ListenProgress,ListenMode} from './telegram-intake-api';
import './telegram-history.css';

const AUTO_LOAD_MAX_PAGES=20;
const AUTO_LOAD_DELAY_MS=150;

const emptyRange:RangeFields={first:'',last:'',start:'',end:''};
const storedJobs='wvb:telegram-intake-job-ids';
const jobIdPattern=/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

function recentJobs():string[]{
  try{
    const value:unknown=JSON.parse(sessionStorage.getItem(storedJobs)??'[]');
    if(Array.isArray(value))return value.filter((id):id is string=>typeof id==='string'&&jobIdPattern.test(id)).slice(0,20);
  }catch{/* 会话存储不可用时，本页仍可查看任务。 */}
  return [];
}

type IntakeProps={tasks?:boolean;workerReady?:boolean;batch?:string;sources:ServerSource[];sourceError:string;sourcesLoading:boolean;reloadSources:()=>void;
  query:URLSearchParams;initialSource:string;initialTopic:string;account?:string;onAssetsChanged:()=>void};

export function TelegramIntake({query,tasks,workerReady,batch,sources,sourceError,sourcesLoading,reloadSources,initialSource,initialTopic,account:resolvedAccount,onAssetsChanged}:IntakeProps){
  const account=resolvedAccount||query.get('account')||'';
  const routeScope=restoreScope(query);
  const scope=scopeQuery(initialSource,initialTopic,routeScope.fields,account,routeScope.order);
  // Keep the source page's applied scope separate from the task list filter.
  const savedReturn=query.get('returnScope');
  const hasLegacyRange=['topic','first','last','start','end'].some(key=>scope.has(key));
  const previous=(!tasks||(savedReturn===null&&hasLegacyRange))?scope:new URLSearchParams(savedReturn??'');
  const returnSource=previous.get('source');
  const previousScope=restoreScope(previous);
  const returnScope=returnSource?scopeQuery(returnSource,previous.get('topic')??'',previousScope.fields,previous.get('account')??account,previousScope.order):new URLSearchParams();
  const recent=new URLSearchParams();
  if(returnSource)recent.set('returnScope',returnScope.toString());
  const recentHref=recent.size?'#/tasks?'+recent:'#/tasks';
  const returnHref=returnScope.size?'#/sources?'+returnScope:'#/sources';
  const scopedTasks=new URLSearchParams(recent);
  if(initialSource)scopedTasks.set('source',initialSource);
  const [ids,setIds]=useState(recentJobs);
  const [sending,setSending]=useState(false);
  const [jobInput,setJobInput]=useState('');
  const [jobInputError,setJobInputError]=useState('');
  const posting=useRef(false);
  const seenSent=useRef(new Set<string>());
  useEffect(()=>{
    if(!tasks)return;
    let live=true;
    sourceApi.jobs(initialSource,'',query.get('state')??'').then(data=>{if(live)setIds(data.ids)}).catch(e=>{if(live)setJobInputError(e.message)});
    return ()=>{live=false};
  },[tasks,initialSource,query.get('state')]);

  function remember(id:string){
    setIds(current=>[id,...current.filter(value=>value!==id)].slice(0,20));
  }
  useEffect(()=>{try{sessionStorage.setItem(storedJobs,JSON.stringify(ids))}catch{/* 页面内任务仍可查看。 */}},[ids]);

  function observe(job:IntakeJob){
    const sent=job.results.filter(item=>item.status==='sent'&&item.receipt).map(item=>item.receipt as string);
    const changed=sent.some(receipt=>!seenSent.current.has(receipt));
    sent.forEach(receipt=>seenSent.current.add(receipt));
    if(changed)onAssetsChanged();
  }

  async function submit(source:string,selected:number[],scope?:IntakeScope,proof?:string,binding?:string){
    if(posting.current)return null;
    if(!workerReady)throw Error('采集 Worker 未接入或未就绪，请检查运行状态。');
    posting.current=true;
    setSending(true);
    try{
      const job=await enqueueIntake(source,selected,scope,proof,binding);
      remember(job.id);
      observe(job);
      const next=tasks?new URLSearchParams(recent):new URLSearchParams(scopedTasks);
      next.set('batch',job.id);
      writeRoute('tasks',next);
      return job;
    }finally{
      posting.current=false;
      setSending(false);
    }
  }

  function openJob(event:FormEvent){
    event.preventDefault();
    const id=jobInput.trim().toLowerCase();
    if(!jobIdPattern.test(id)){setJobInputError('请输入服务器返回的完整任务编号。');return}
    remember(id);
    const next=new URLSearchParams(recent);
    next.set('batch',id);
    writeRoute('tasks',next);
    setJobInput('');
    setJobInputError('');
  }

  const tracked=batch&&jobIdPattern.test(batch)?[batch]:ids;
  return <div className="route-form">
    {!workerReady&&<p role="status">采集 Worker 未接入或未就绪。<a href="#/settings/operations">检查运行状态</a></p>}
    {!tasks?<HistoryBrowser key={scope.toString()} {...{query,account,sources,sourceError,sourcesLoading,reloadSources,initialSource,initialTopic,sending,submit,workerReady}}
        showJobs={()=>writeRoute('tasks',scopedTasks)}/>:<div className="route-form">
        <div className="actions"><a href={returnHref}>{returnSource?'返回来源与范围':'新建采集任务'}</a>{batch&&<a href={recentHref}>查看近期任务</a>}</div>
        <form className="intake-job-lookup" onSubmit={openJob}>
          <label>任务编号<input value={jobInput} onChange={event=>{setJobInput(event.target.value);setJobInputError('')}} aria-describedby={jobInputError?'intake-job-error':undefined}/></label>
          <Button type="submit" disabled={!jobInput.trim()}>查看任务</Button>
        </form>
        {jobInputError&&<p id="intake-job-error" role="alert">{jobInputError}</p>}
        {tracked.length?<ul className="route-list">{tracked.map(id=><JobCard key={id} id={id} sources={sources} observe={observe} retry={workerReady&&!sending?submit:undefined}/>)}</ul>
          :<p className="muted">暂无采集任务。</p>}
      </div>}
  </div>;
}

type HistoryActions={workerReady?:boolean;sending:boolean;submit:(source:string,selected:number[],scope?:IntakeScope,proof?:string,binding?:string)=>Promise<IntakeJob|null>;showJobs:()=>void};
type HistoryProps=Omit<IntakeProps,'onAssetsChanged'>&HistoryActions;

function HistoryBrowser({query,account,sources,sourceError,sourcesLoading,reloadSources,initialSource,initialTopic,...actions}:HistoryProps){
  const [scope,setScope]=useState({source:initialSource,topic:initialTopic});
  const source=sources.find(value=>value.id===scope.source);
  const sourcePicker=<label className="intake-field intake-field-source"><span>授权来源</span><select value={source?.id??''} disabled={actions.sending||sourcesLoading}
    onChange={event=>{setScope({source:event.target.value,topic:''});writeRoute('sources',new URLSearchParams({source:event.target.value,...(account?{account}:{})}))}}>
    <option value="">请选择来源</option>
    {(['channel','group'] as const).map(kind=>{
      const options=sources.filter(value=>value.kind===kind);
      return options.length>0&&<optgroup key={kind} label={kind==='channel'?'频道':'群组'}>
        {options.map(value=><option value={value.id} key={value.id}>{value.name}{value.topicName?` · ${value.topicName}`:value.topicId?` · ${value.topicId==='all'?'群内全部话题':'话题 '+value.topicId}`:''}{value.account==='missing'?'（未绑定账号）':''}</option>)}
      </optgroup>;
    })}
  </select></label>;
  return <div className="route-form intake-browser">
    {!source&&<div className="intake-control-card"><div className="intake-scope-row">{sourcePicker}</div></div>}
    {sourcesLoading&&<p role="status" className="topic-state">正在读取授权来源…</p>}
    {sourceError&&<div className="topic-state error" role="alert">{sourceError}<Button className="small" onClick={reloadSources}>重试读取来源</Button></div>}
    {!sourcesLoading&&!sourceError&&!sources.length&&<p className="muted">当前没有可选的授权来源。</p>}
    {source&&<HistoryScope key={`${source.id}:${source.account}`} query={query} account={account} source={source} sourcePicker={sourcePicker} initialTopic={scope.topic||(source.topicId&&source.topicId!=='all'?source.topicId:'')} {...actions}/>}
  </div>;
}

function HistoryScope({source,sourcePicker,initialTopic,query,sending,account:resolvedAccount,...actions}:{source:ServerSource;sourcePicker:ReactNode;initialTopic:string;query:URLSearchParams;account?:string}&HistoryActions){
  const [restored]=useState(()=>restoreScope(query));
  const account=resolvedAccount||query.get('account')||'';
  const boundTopic=source.topicId&&/^\d+$/.test(source.topicId)?source.topicId:null;
  const topic=boundTopic??initialTopic;
  const [topics,setTopics]=useState<TopicFetch|null>(null);
  const [topicLoading,setTopicLoading]=useState(true);
  const [topicError,setTopicError]=useState('');
  const [topicAttempt,setTopicAttempt]=useState(0);
  const [fields,setFields]=useState(restored.fields);
  const [appliedFields,setAppliedFields]=useState(restored.fields);
  const [range,setRange]=useState(restored.range);
  const [rangeError,setRangeError]=useState(restored.error);
  const [revision,setRevision]=useState(0);
  const [progress,setProgress]=useState<ListenProgress|null>(null);
  const [chatListen,setChatListen]=useState<{chat:string;group:ListenProgress;topics:Record<string,ListenProgress>}|null>(null);
  const [progressError,setProgressError]=useState('');
  const [listenActionError,setListenActionError]=useState('');
  const [progressAttempt,setProgressAttempt]=useState(0);
  const [progressTick,setProgressTick]=useState(0);
  const [listenBusy,setListenBusy]=useState(false);
  const [listenModalOpen,setListenModalOpen]=useState(false);
  const [topicSearch,setTopicSearch]=useState('');
  const [topicFilter,setTopicFilter]=useState<'all'|'active'|'override'>('all');
  const [filterOpen,setFilterOpen]=useState(()=>Boolean(restored.fields.first||restored.fields.last||restored.fields.start||restored.fields.end||restored.error));
  const [focus,setFocus]=useState<number|undefined>(()=>{
    const value=Number(query.get('at'));
    return Number.isInteger(value)&&value>0?value:undefined;
  });
  const [order,setOrder]=useState<HistoryOrder>(()=>{
    const value=Number(query.get('at'));
    return Number.isInteger(value)&&value>0?'desc':restored.order;
  });
  const atParam=query.get('at');
  useEffect(()=>{
    const value=Number(atParam);
    const nextFocus=Number.isInteger(value)&&value>0?value:undefined;
    setFocus(nextFocus);
    if(nextFocus!==undefined)setOrder('desc');
  },[atParam]);
  const forum=source.topics==='forum'&&source.account==='ready';
  useEffect(()=>{
    if(!forum)return;
    if(boundTopic){
      setTopics(null);
      setTopicError('');
      setTopicLoading(false);
      return;
    }
    const request=new AbortController();
    void loadServerTopics(source.id,topicAttempt>0,request.signal).then(result=>{
      if(request.signal.aborted)return;
      setTopics(result);
    }).catch(error=>{
      if(!request.signal.aborted){
        setTopicError((error as Error).message);
        setTopics(null);
      }
    }).finally(()=>{if(!request.signal.aborted)setTopicLoading(false)});
    return ()=>request.abort();
  },[forum,source.id,topicAttempt,boundTopic]);
  useEffect(()=>{
    const controller=new AbortController();
    const fail=(error:Error)=>{if(!controller.signal.aborted)setProgressError(error.message)};
    if(forum){
      sourceApi.chatListen(source.id,controller.signal).then(value=>{
        if(controller.signal.aborted)return;
        setChatListen(value);
        const numeric=/^\d+$/.test(topic)?Number(topic):0;
        const row=numeric?value.topics[topic]:value.group;
        setProgress(row??{chat:value.group.chat,topic:numeric,collectCursor:0,
          listenCursor:0,listenSeeded:false,listenInherited:value.group.groupListen,
          listenMode:'inherit',effectiveListen:value.group.groupListen,groupListen:value.group.groupListen,
          listenError:null,listenCheckedAt:null});
        setProgressError('');
      }).catch(fail);
    }else{
      sourceApi.progress(source.id,/^\d+$/.test(topic)?topic:undefined,controller.signal).then(value=>{
        if(!controller.signal.aborted){setChatListen(null);setProgress(value);setProgressError('')}
      }).catch(fail);
    }
    return ()=>controller.abort();
  },[source.id,topic,forum,revision,progressAttempt,progressTick]);
  useEffect(()=>{
    if(typeof window==='undefined')return;
    const handler=()=>setProgressAttempt(value=>value+1);
    window.addEventListener(listenChangedEvent,handler);
    return()=>window.removeEventListener(listenChangedEvent,handler);
  },[]);
  useEffect(()=>{
    if(typeof window==='undefined')return;
    const timer=window.setInterval(()=>{if(!document.hidden)setProgressTick(value=>value+1)},15000);
    return()=>window.clearInterval(timer);
  },[]);

  function applyFieldsNow(nextFields:RangeFields){
    try{
      setRange(historyRange(nextFields));
      writeRoute('sources',scopeQuery(source.id,topic,nextFields,account,order));
      setFields(nextFields);
      setAppliedFields(nextFields);
      setRangeError('');
      setFocus(undefined);
      setRevision(value=>value+1);
    }catch(error){setRangeError((error as Error).message)}
  }
  function applyRange(event:FormEvent){
    event.preventDefault();
    applyFieldsNow(fields);
  }
  function locate(messageId?:number|null){
    if(!messageId||!Number.isInteger(messageId)||messageId<1)return;
    const nextFields={...emptyRange,last:String(messageId)};
    setFields(nextFields);setAppliedFields(nextFields);setRange({last:messageId});setRangeError('');
    setFocus(messageId);setOrder('desc');setRevision(value=>value+1);setListenModalOpen(false);
    const next=scopeQuery(source.id,topic,nextFields,account,'desc');
    next.set('at',String(messageId));
    writeRoute('sources',next);
  }
  async function changeListen(action:()=>Promise<unknown>){
    if(listenBusy)return;
    setListenBusy(true);setListenActionError('');
    try{await action();setProgressAttempt(value=>value+1)}
    catch(error){setListenActionError((error as Error).message);setProgressAttempt(value=>value+1)}
    finally{setListenBusy(false)}
  }
  function locateInTopic(topicId:string,messageId:number){
    setListenModalOpen(false);
    if(topicId===topic){locate(messageId);return}
    const nextFields={...emptyRange,last:String(messageId)};
    const next=scopeQuery(source.id,topicId,nextFields,account,'desc');
    next.set('at',String(messageId));
    writeRoute('sources',next);
  }
  function selectTopic(topicId:string){
    setListenModalOpen(false);
    setFocus(undefined);
    setOrder('asc');
    writeRoute('sources',scopeQuery(source.id,topicId,appliedFields,account,'asc'));
  }
  const changeField=(key:keyof RangeFields,value:string)=>setFields(current=>({...current,[key]:value}));
  const changed=(Object.keys(fields) as (keyof RangeFields)[]).some(key=>fields[key]!==appliedFields[key]);
  const hasActiveRange=(Object.keys(appliedFields) as (keyof RangeFields)[]).some(key=>Boolean(appliedFields[key]));
  const validTopic=boundTopic?true:topicAvailable(topic,forum,topics);
  const topicPending=forum&&!boundTopic&&topicLoading;
  const panelTopics=boundTopic?(topics?.topics.filter(item=>item.id===boundTopic)?.length
    ?topics.topics.filter(item=>item.id===boundTopic)
    :[{id:boundTopic,name:source.topicName||`话题 ${boundTopic}`}]):topics?.topics??[];
  const topicRows=panelTopics.map(item=>{
    const numeric=Number(item.id);
    const row=chatListen?.topics[item.id]??(chatListen?{chat:chatListen.group.chat,topic:numeric,collectCursor:0,
      listenCursor:0,listenSeeded:false,listenInherited:chatListen.group.groupListen,
      listenMode:'inherit' as ListenMode,effectiveListen:chatListen.group.groupListen,
      groupListen:chatListen.group.groupListen,listenError:null,listenCheckedAt:null}:null);
    return {item,numeric,row};
  });
  const panelOverrides=topicRows.filter(({row})=>row&&row.listenMode!=='inherit').length;
  const activeTopicsCount=topicRows.filter(({row})=>row?.effectiveListen).length;
  const filteredTopicRows=topicRows.filter(({item,row})=>{
    if(topicFilter==='active'&&!row?.effectiveListen)return false;
    if(topicFilter==='override'&&row?.listenMode==='inherit')return false;
    const q=topicSearch.trim().toLowerCase();
    if(!q)return true;
    return item.name.toLowerCase().includes(q)||item.id.includes(q);
  });
  const numericTopic=/^\d+$/.test(topic)?Number(topic):0;
  if(source.account==='missing')return <p role="status" className="topic-state warn">此来源尚未绑定可读历史的 Telegram 账号。</p>;

  return <>
    <section className="intake-control-card" aria-label="来源与采集范围控制">
      <div className="intake-scope-row">
        {sourcePicker}
        {forum&&(boundTopic?<div className="intake-field intake-field-topic"><span>绑定话题</span><div className="intake-static-pill">{source.topicName||`话题 ${boundTopic}`}</div></div>
          :<label className="intake-field intake-field-topic"><span>群内话题</span><select value={topic} disabled={sending||topicLoading} onChange={event=>selectTopic(event.target.value)}>
            <option value="">群内全部话题{topics?.topics.length?`（${topics.topics.length}）`:''}</option>
            {topic&&!topics?.topics.some(item=>item.id===topic)&&<option disabled value={topic}>话题 {topic}（未核验）</option>}
            {topics?.topics.map(item=><option key={item.id} value={item.id}>{item.name}</option>)}
          </select></label>)}
        <div className="intake-field intake-field-order">
          <span>加载顺序</span>
          <div className="segments intake-order-segments" role="group" aria-label="历史加载顺序">
            <Button type="button" variant="ghost" className="small" aria-pressed={order==='asc'} disabled={sending} onClick={()=>{setFocus(undefined);setOrder('asc');writeRoute('sources',scopeQuery(source.id,topic,appliedFields,account,'asc'))}}>最早优先</Button>
            <Button type="button" variant="ghost" className="small" aria-pressed={order==='desc'} disabled={sending} onClick={()=>{setFocus(undefined);setOrder('desc');writeRoute('sources',scopeQuery(source.id,topic,appliedFields,account,'desc'))}}>最新优先</Button>
          </div>
        </div>
        {forum&&(topics?.status==='ok'||boundTopic)&&chatListen&&<div className="intake-field intake-field-manage">
          <span>自动监听</span>
          <Button type="button" className="small" onClick={()=>setListenModalOpen(true)}>
            <SlidersHorizontal size={14} aria-hidden="true"/>
            {boundTopic?'话题监听设置':`话题监听 (${panelTopics.length}${activeTopicsCount?` · 已开 ${activeTopicsCount}`:''})`}
          </Button>
        </div>}
      </div>

      {topicLoading&&forum&&!boundTopic&&<p role="status" className="topic-state">正在读取群内话题…</p>}
      {topics?.status==='empty'&&<p role="status" className="topic-state">{topics.message}</p>}
      {(topicError||(topics&&topics.status!=='ok'&&topics.status!=='empty'))&&<div className="topic-state error" role="alert">
        {topicError||topics?.message}{(topics?.stale||(topicError&&!!topics?.topics.length))&&'当前话题列表可能已过期。'}
        {topics?.retryAfter&&`（约 ${topics.retryAfter} 秒后可重试）`}
        <Button className="small" disabled={sending||topicLoading} onClick={()=>{setTopicError('');setTopicLoading(true);setTopicAttempt(value=>value+1)}}>重读话题</Button>
      </div>}
      {!boundTopic&&!topicPending&&!validTopic&&<p role="alert">所选话题已失效或无法核验，已暂停读取。请重新选择话题或<Button type="button" className="small" onClick={()=>selectTopic('')}>清除话题筛选</Button></p>}

      <div className="listen-progress-bar" aria-label="采集与监听进度">
        {progressError&&<small role="alert">进度读取失败：{progressError} <Button className="small" onClick={()=>setProgressAttempt(n=>n+1)}>重试</Button></small>}
        {listenActionError&&<small role="alert" className="intake-inline-error">监听设置失败：{listenActionError}</small>}
        {!progress&&!progressError&&<small role="status">正在读取采集进度…</small>}
        {progress&&<>
          <span className="intake-metric">上次采集点：{progress.collectCursor>0?<Button type="button" className="small" variant="ghost" onClick={()=>locate(progress.collectCursor)}>#{progress.collectCursor} · 定位</Button>:'暂无'}</span>
          <span className="intake-metric">监听采集点：{!progress.listenInherited&&progress.listenCursor>0?<Button type="button" className="small" variant="ghost" onClick={()=>locate(progress.listenCursor)}>#{progress.listenCursor} · 定位</Button>:progress.effectiveListen?(progress.listenInherited?'由群监听覆盖':'等待首次监听'):'暂无'}</span>
          <span className={`listen-pill ${progress.effectiveListen?'is-on':'is-off'}`}><i aria-hidden="true"/>{progress.effectiveListen?'监听中':'未监听'}{progress.topic>0?(progress.listenMode==='inherit'?' · 跟随群组':' · 单独设置'):''}</span>
          {progress.listenError&&<small role="alert" className="intake-inline-error">监听错误：{progress.listenError}</small>}
          <div className="listen-progress-actions">
            {numericTopic>0&&chatListen?<div className="segments listen-mode-segments" role="group" aria-label="当前话题监听模式">
              {([['inherit',`跟随(${chatListen.group.groupListen?'开':'关'})`],['on','开启'],['off','关闭']] as const).map(([mode,label])=>
                <Button key={mode} type="button" variant="ghost" className="small" aria-pressed={progress.listenMode===mode} disabled={listenBusy}
                  onClick={()=>void changeListen(()=>sourceApi.setTopicListen(source.peer??chatListen.chat,numericTopic,mode,account||chatListen.group.sourceAccount))}>{label}</Button>)}
            </div>:chatListen?<Button type="button" className="small" disabled={listenBusy} aria-pressed={chatListen.group.groupListen}
              onClick={()=>void changeListen(()=>sourceApi.setGroupListen(source.peer??chatListen.chat,!chatListen.group.groupListen,account||chatListen.group.sourceAccount))}>
              {chatListen.group.groupListen?'关闭群全局监听':'开启群全局监听'}
            </Button>:<Button type="button" className="small" disabled={listenBusy} aria-pressed={progress.groupListen}
              onClick={()=>void changeListen(()=>sourceApi.setGroupListen(source.peer??progress.chat,!progress.groupListen,account||progress.sourceAccount))}>
              {progress.groupListen?'关闭监听':'开启监听'}
            </Button>}
            <Button type="button" variant="ghost" className="small" title="刷新采集与监听进度" onClick={()=>setProgressAttempt(n=>n+1)}><RefreshCw size={13} aria-hidden="true"/>刷新进度</Button>
          </div>
        </>}
      </div>

      <form className="intake-filter-form" onSubmit={applyRange}>
        <div className="intake-filter-bar">
          <Button type="button" className="small" disabled={sending||topicPending||!validTopic} onClick={async()=>{
            try{const {lastSent}=await sourceApi.jobs(source.id,topic);
              if(!lastSent)throw Error('无法核实近 100 批的送达位置，请手动填写起始消息 ID。');
              const nextFields={...emptyRange,first:String(lastSent+1)};
              setFilterOpen(true);
              applyFieldsNow(nextFields);
            }catch(e){setRangeError((e as Error).message);setFilterOpen(true)}
          }}>从最近送达位置增量读取</Button>
          <Button type="button" variant="ghost" className="small" aria-expanded={filterOpen} onClick={()=>setFilterOpen(open=>!open)}>
            <Filter size={13} aria-hidden="true"/>{hasActiveRange?'范围筛选（已生效）':'按消息 ID / 日期筛选'}
          </Button>
          {hasActiveRange&&<Button type="button" variant="ghost" className="small" disabled={sending} onClick={()=>applyFieldsNow(emptyRange)}>清除范围</Button>}
          <Button type="submit" className="small intake-refresh-btn" disabled={sending}>{changed?'应用范围':'刷新历史'}</Button>
          {changed&&<small className="intake-dirty-hint" role="status">范围已修改，点「应用范围」重新读取</small>}
        </div>
        {filterOpen&&<fieldset className="intake-range-grid" disabled={sending} aria-describedby={rangeError?'intake-range-error':undefined}>
          <label><span>起始消息 ID</span><input inputMode="numeric" placeholder="如 100" value={fields.first} onChange={event=>changeField('first',event.target.value)}/></label>
          <label><span>截止消息 ID</span><input inputMode="numeric" placeholder="留空到最新" value={fields.last} onChange={event=>changeField('last',event.target.value)}/></label>
          <label><span>起始日期（本地）</span><input type="datetime-local" value={fields.start} onChange={event=>changeField('start',event.target.value)}/></label>
          <label><span>截止日期（本地）</span><input type="datetime-local" value={fields.end} onChange={event=>changeField('end',event.target.value)}/></label>
        </fieldset>}
        {rangeError&&<p id="intake-range-error" className="intake-inline-error" role="alert">{rangeError}</p>}
      </form>
    </section>

    {forum&&(topics?.status==='ok'||boundTopic)&&chatListen&&<Modal className="topic-listen-modal" open={listenModalOpen} onOpenChange={setListenModalOpen}
      label={`${source.name} · 话题采集点与监听管理`}
      description="统一管理群组全局监听、单话题覆盖、采集点定位与快速切换。">
      <div className="topic-listen-modal-head">
        <div className="topic-listen-global">
          <span>群组全局监听：<strong className={chatListen.group.groupListen?'is-on':''}>{chatListen.group.groupListen?'已开启':'已关闭'}</strong></span>
          <Button type="button" className="small" disabled={listenBusy} onClick={()=>void changeListen(()=>sourceApi.setGroupListen(source.peer??chatListen.chat,!chatListen.group.groupListen,account||chatListen.group.sourceAccount))}>{chatListen.group.groupListen?'关闭全局监听':'开启全局监听'}</Button>
          {panelOverrides>0&&<Button type="button" className="small" disabled={listenBusy} onClick={()=>void changeListen(()=>boundTopic?sourceApi.setTopicListen(source.peer??chatListen.chat,Number(boundTopic),'inherit',account||chatListen.group.sourceAccount):sourceApi.followGroup(source.peer??chatListen.chat,account||chatListen.group.sourceAccount))}>{boundTopic?'恢复跟随群组':'全部话题跟随群组'} ({panelOverrides})</Button>}
        </div>
        {!boundTopic&&<div className="topic-listen-filters">
          <label className="source-search"><Search size={15} aria-hidden="true"/><input type="search" aria-label="搜索话题" placeholder="搜索话题名称或编号…" value={topicSearch} onChange={event=>setTopicSearch(event.target.value)}/></label>
          <div className="segments" role="group" aria-label="按监听状态筛选话题">
            <Button type="button" variant="ghost" className="small" aria-pressed={topicFilter==='all'} onClick={()=>setTopicFilter('all')}>全部 ({panelTopics.length})</Button>
            <Button type="button" variant="ghost" className="small" aria-pressed={topicFilter==='active'} onClick={()=>setTopicFilter('active')}>监听中 ({activeTopicsCount})</Button>
            <Button type="button" variant="ghost" className="small" aria-pressed={topicFilter==='override'} onClick={()=>setTopicFilter('override')}>单独设置 ({panelOverrides})</Button>
          </div>
        </div>}
      </div>
      {listenActionError&&<p role="alert" className="intake-inline-error topic-listen-modal-error">监听设置失败：{listenActionError}</p>}
      <div className="topic-listen-scroll">
        {filteredTopicRows.length?<ul className="topic-listen-table">{filteredTopicRows.map(({item,numeric,row})=>{
          if(!row)return null;
          const active=item.id===topic;
          return <li key={item.id} className={`topic-listen-item ${active?'is-current':''}`}>
            <div className="topic-listen-name">
              <i className={`listen-dot ${row.effectiveListen?'is-on':'is-off'}`} title={row.effectiveListen?'当前监听中':'当前未监听'} aria-hidden="true"/>
              <div className="topic-listen-title-wrap">
                <strong title={item.name}>{'pinned' in item&&item.pinned?'📌 ':''}{item.name}</strong>
                {row.listenError&&<small className="intake-inline-error">{row.listenError}</small>}
              </div>
            </div>
            <div className="topic-listen-cursors">
              <span>采集 {row.collectCursor>0?<Button type="button" className="small" variant="ghost" onClick={()=>locateInTopic(item.id,row.collectCursor)}>#{row.collectCursor}</Button>:'—'}</span>
              <span>监听 {!row.listenInherited&&row.listenCursor>0?<Button type="button" className="small" variant="ghost" onClick={()=>locateInTopic(item.id,row.listenCursor)}>#{row.listenCursor}</Button>:row.effectiveListen?(row.listenInherited?'群覆盖':'待首次'):'—'}</span>
            </div>
            <div className="segments listen-mode-segments" role="group" aria-label={`${item.name}监听设置`}>
              {([['inherit',`跟随(${chatListen.group.groupListen?'开':'关'})`],['on','开启'],['off','关闭']] as const).map(([mode,label])=>
                <Button key={mode} type="button" variant="ghost" className="small" aria-pressed={row.listenMode===mode} disabled={listenBusy}
                  onClick={()=>void changeListen(()=>sourceApi.setTopicListen(source.peer??chatListen.chat,numeric,mode,account||chatListen.group.sourceAccount))}>{label}</Button>)}
            </div>
            {!boundTopic&&<Button type="button" variant="ghost" className="small topic-listen-jump" onClick={()=>selectTopic(item.id)}>{active?'当前':'看历史'}</Button>}
          </li>;
        })}</ul>:<p className="source-empty">没有符合条件的话题。</p>}
      </div>
    </Modal>}

    {!topicPending&&validTopic&&range&&<HistoryResults key={`${topic}:${order}:${revision}:${focus??''}`} source={source.id} topic={topic} range={range} order={order} focus={focus} disabled={changed} sending={sending} {...actions}/>}
  </>;
}

function HistoryResults({source,topic,range,order,focus,disabled,sending,submit,showJobs,workerReady}:{source:string;topic:string;range:HistoryRange;
  order:HistoryOrder;focus?:number;disabled:boolean}&HistoryActions){
  const [items,setItems]=useState<HistoryItem[]>([]);
  const [next,setNext]=useState<number|null>(null);
  const [loaded,setLoaded]=useState(false);
  const [loading,setLoading]=useState(true);
  const [autoRunning,setAutoRunning]=useState(false);
  const [paused,setPaused]=useState(false);
  const [batchCapped,setBatchCapped]=useState(false);
  const [error,setError]=useState('');
  const [submitError,setSubmitError]=useState('');
  const [confirmation,setConfirmation]=useState<RecollectPreview|null>(null);
  const [unconfirmed,setUnconfirmed]=useState(false);
  const [checking,setChecking]=useState(false);
  const check=useRef<AbortController|null>(null);
  const opener=useRef<HTMLElement|null>(null);
  useEffect(()=>()=>{check.current?.abort()},[disabled]);
  const [accepted,setAccepted]=useState<IntakeJob|null>(null);
  const [picked,setPicked]=useState<number[]>([]);
  const [opened,setOpened]=useState<string|null>(null);
  const [menu,setMenu]=useState<string|null>(null);
  const [menuPosition,setMenuPosition]=useState({left:8,top:8});
  const menuRef=useRef<HTMLDivElement|null>(null);
  const menuOrigin=useRef<HTMLButtonElement|null>(null);
  const [scan,setScan]=useState<HistoryScan|null>(null);
  const [binding,setBinding]=useState<string|undefined>(undefined);
  const bindingRef=useRef<string|undefined>(undefined);
  const [scanned,setScanned]=useState(0);
  const scannedRef=useRef(0);
  const request=useRef<AbortController|null>(null);
  const pane=useRef<HTMLDivElement|null>(null);
  const focusDone=useRef<number|null>(null);

  async function runLoad(startCursor:number|null,autoContinue:boolean){
    if(request.current)return;
    const controller=new AbortController();
    request.current=controller;
    setLoading(true);
    setAutoRunning(autoContinue);
    setPaused(false);
    setBatchCapped(false);
    setError('');
    let cursor=startCursor;
    let pages=0;
    let currentBinding=bindingRef.current;
    let totalScanned=startCursor===null?0:scannedRef.current;
    const wait=(ms:number)=>new Promise<void>((resolve,reject)=>{
      let timer:ReturnType<typeof setTimeout>;
      const onAbort=()=>{clearTimeout(timer);reject(new DOMException('Aborted','AbortError'))};
      timer=setTimeout(()=>{controller.signal.removeEventListener('abort',onAbort);resolve()},ms);
      if(controller.signal.aborted){onAbort();return}
      controller.signal.addEventListener('abort',onAbort,{once:true});
    });
    try{
      while(!controller.signal.aborted){
        let page:Awaited<ReturnType<typeof readHistory>>;
        for(let attempt=0;;attempt++){
          try{page=await readHistory({source,topic,order,...range},cursor,controller.signal);break}
          catch(error){
            if(controller.signal.aborted)return;
            if(error instanceof TelegramIntakeError&&error.status===409&&error.retryAfter&&attempt<2){
              await wait(Math.min(error.retryAfter,10)*1000);
              continue;
            }
            throw error;
          }
        }
        if(controller.signal.aborted)return;
        if(currentBinding!==undefined&&page.binding!==undefined&&page.binding!==currentBinding){
          bindingRef.current=page.binding;
          setItems([]);setPicked([]);setNext(null);setBinding(page.binding);setLoaded(false);
          throw new Error('来源绑定已变化，已清空已选消息，请重新读取历史。');
        }
        currentBinding=page.binding??currentBinding;
        bindingRef.current=currentBinding;
        totalScanned+=page.scan?.messages??0;
        scannedRef.current=totalScanned;
        const resetList=startCursor===null&&pages===0;
        setItems(current=>historyCandidates(resetList?[]:current,page.items,topic,order));
        setNext(page.next);
        setScan(page.scan??null);
        setBinding(currentBinding);
        setScanned(totalScanned);
        setLoaded(true);
        pages+=1;
        cursor=page.next;
        if(cursor===null)break;
        if(!autoContinue)break;
        if(pages>=AUTO_LOAD_MAX_PAGES){
          setBatchCapped(true);
          break;
        }
        await wait(AUTO_LOAD_DELAY_MS);
      }
    }catch(error){
      if(controller.signal.aborted)return;
      setError((error as Error).message);
      if(error instanceof TelegramIntakeError&&([401,403,404].includes(error.status??0)||(error.status===409&&!error.retryAfter))){
        bindingRef.current=undefined;
        setItems([]);
        setPicked([]);
        setNext(null);
        setLoaded(false);
      }
    }finally{
      if(request.current===controller){
        request.current=null;
        setLoading(false);
        setAutoRunning(false);
      }
    }
  }
  function pauseLoad(){
    if(!request.current)return;
    request.current.abort();
    request.current=null;
    setLoading(false);
    setAutoRunning(false);
    setPaused(true);
  }
  useEffect(()=>{
    bindingRef.current=undefined;
    scannedRef.current=0;
    void runLoad(null,focus===undefined);
    return ()=>{request.current?.abort();request.current=null};
  },[source,topic,range,order]);
  useEffect(()=>{
    if(focus===undefined){focusDone.current=null;return}
    if(focusDone.current===focus||!loaded||loading||!pane.current)return;
    const node=pane.current.querySelector<HTMLElement>(`[data-message-ids~="${focus}"]`);
    if(node){node.scrollIntoView({block:'center',behavior:'smooth'});focusDone.current=focus}
  },[focus,loaded,loading,items]);

  const groups=historyGroups(source,items);
  const pickedSet=new Set(picked);
  const itemById=new Map(items.map(item=>[item.messageId,item]));
  const confirmationRemoved=new Set(confirmation?.removed??[]);
  const confirmationUnknown=new Set(confirmation?.unknown??[]);
  const pickedGroups=groups.filter(group=>group.members.some(item=>pickedSet.has(item.messageId))).length;
  const locked=sending||disabled||checking||!!confirmation;
  const removedCount=items.filter(item=>item.removed&&pickedSet.has(item.messageId)).length;
  const actionLabel=removedCount&&removedCount===picked.length?`重新采集 (${removedCount})`:
    removedCount?`采集 ${picked.length} 项（含重采 ${removedCount} 项）`:`采集已选 (${picked.length})`;
  useEffect(()=>{
    if(menu)menuRef.current?.querySelector<HTMLButtonElement>('button:not(:disabled)')?.focus();
  },[menu]);

  function choose(ids:number[],remove=false){
    if(locked)return;
    const next=remove?picked.filter(id=>!ids.includes(id)):[...new Set([...picked,...ids])];
    setSubmitError('');setPicked(next);
  }
  function toggleGroup(members:HistoryItem[]){
    const ids=members.map(item=>item.messageId);
    choose(ids,ids.every(id=>pickedSet.has(id)));
  }
  function closeMenu(){setMenu(null);menuOrigin.current?.focus({preventScroll:true})}
  function openMenu(key:string,origin:HTMLButtonElement){
    if(locked)return;
    menuOrigin.current=origin;
    const rect=origin.getBoundingClientRect();
    setMenuPosition({left:Math.max(8,Math.min(rect.right-260,window.innerWidth-268)),
      top:Math.max(8,Math.min(rect.bottom+4,window.innerHeight-300))});
    if(!picked.length){const group=groups.find(value=>value.key===key);if(group)choose(group.members.map(item=>item.messageId))}
    setMenu(key);
  }

  function cancelConfirmation(){
    if(sending)return;
    setConfirmation(null);setSubmitError('');
    requestAnimationFrame(()=>opener.current?.focus());
  }
  async function collect(proof?:string){
    if(check.current||disabled||sending||!workerReady||!picked.length)return;
    setSubmitError('');
    setAccepted(null);
    const scope={...range,...(topic?{topic:Number(topic)}:{})};
    const controller=new AbortController();
    check.current=controller;
    let submitted=false;
    try{
      if(!proof){
        opener.current=document.activeElement as HTMLElement|null;
        setChecking(true);
        const preview=await previewIntake(source,picked,scope,controller.signal,binding);
        if(controller.signal.aborted)return;
        if(preview){setUnconfirmed(false);setConfirmation(preview);return}
      }
      submitted=true;
      const job=await submit(source,picked,scope,proof,binding);
      if(job){setConfirmation(null);setPicked([]);setAccepted(job)}
    }catch(error){
      if(controller.signal.aborted)return;
      const ambiguous=submitted&&error instanceof TelegramIntakeError&&(error.status===null||error.status>=500);
      if(proof&&ambiguous)setUnconfirmed(true);
      setSubmitError(`${(error as Error).message}${ambiguous?(proof?' 可用本次确认重试，已提交时会返回原任务。':' 未取得任务编号，请先核对任务列表。'):''}`);
    }finally{check.current=null;setChecking(false)}
  }

  return <section aria-label="可采集媒体" className="route-form intake-history-results" aria-busy={loading||sending}>
    <div className="history-status-strip">
      <div className="history-status-text" role="status">
        {loading?<><i className="spinner"/><span>{autoRunning?`正在自动加载（${order==='asc'?'从最早开始':'从最新开始'}）`:'正在读取历史'}… 已载入 <b>{items.length}</b> 条媒体（已查 {scanned} 条消息）</span></>
          :error?<span className="intake-inline-error">{error}</span>
          :paused&&(!loaded||next!==null)?<span>已暂停加载 · 已载入 <b>{items.length}</b> 条媒体（累计检查 {scanned} 条消息），范围尚未读完</span>
          :batchCapped&&next!==null?<span>已自动加载本轮 <b>{items.length}</b> 条媒体（累计检查 {scanned} 条消息），范围尚未读完</span>
          :loaded&&next!==null?<span>已载入 <b>{items.length}</b> 条媒体（累计检查 {scanned} 条消息），{focus!==undefined?'已定位到目标附近':'当前范围尚未读完'}</span>
          :loaded?<span>已读完当前范围（{order==='asc'?'最早至最新':'最新至最早'}）· 共 <b>{items.length}</b> 条媒体{scan&&scanned>0?`，累计检查 ${scanned} 条消息`:''}</span>
          :<span>准备读取历史…</span>}
      </div>
      <div className="history-status-actions">
        {loading&&<Button type="button" className="small" onClick={pauseLoad}><Pause size={13} aria-hidden="true"/>暂停加载</Button>}
        {!loading&&error&&<Button type="button" className="small" disabled={disabled||sending} onClick={()=>void runLoad(loaded?next:null,true)}><Play size={13} aria-hidden="true"/>重试并继续</Button>}
        {!loading&&!error&&(next!==null||(!loaded&&paused))&&<Button type="button" className="small" disabled={disabled||sending} onClick={()=>void runLoad(loaded?next:null,true)}><Play size={13} aria-hidden="true"/>继续自动加载</Button>}
      </div>
    </div>
    {focus!==undefined&&loaded&&!loading&&!items.some(item=>item.messageId===focus)&&<p className="muted" role="status">已定位到消息 #{focus} 附近；该消息可能不是可采集媒体，或未在当前范围显示。</p>}
    {loaded&&!loading&&!error&&!items.length&&next===null&&<p className="muted" role="status">当前范围内未找到可采集的视频或图片；可检查话题、消息编号或日期范围。</p>}
    {items.length>0&&<>
      <div className="intake-actions history-selection-bar">
        <small role="status" aria-live="polite">已选 <b>{pickedGroups}</b> 条消息 · <b>{picked.length}</b> 个媒体（{order==='asc'?'最早在前':'最新在前'}）</small>
        <Button className="small" disabled={locked||picked.length===items.length} onClick={()=>choose(items.map(item=>item.messageId))}>全选已加载 ({items.length})</Button>
        <Button className="small" disabled={locked||!picked.length} onClick={()=>{setPicked([]);setMenu(null)}}>清空勾选</Button>
        <Button variant="primary" disabled={!workerReady||!picked.length||locked} onClick={()=>void collect()}>{sending?'正在提交…':checking?'正在预检…':actionLabel}</Button>
      </div>
      <div className="history-pane" ref={pane} onScroll={()=>setMenu(null)}><ul className="grid intake-grid history-albums">{groups.map(group=>{
        const {members,title,key}=group,item=members[0];
        const count=members.filter(value=>pickedSet.has(value.messageId)).length;
        const mixed=count>0&&count<members.length;
        return <li className={`history-group ${opened===key?'is-open':''} ${focus!==undefined&&members.some(member=>member.messageId===focus)?'is-focused':''}`} key={key} data-message-ids={members.map(member=>member.messageId).join(' ')}>
          <article className={`card ${count?'is-picked':''}`} onContextMenu={event=>{
            event.preventDefault();const button=event.currentTarget.querySelector<HTMLButtonElement>('.history-pick');if(button)openMenu(key,button);
          }}>
            <div className="history-card-frame"><button className="history-pick" disabled={locked} aria-pressed={mixed?'mixed':count>0}
              aria-label={`${title}，${members.length} 个媒体，${mixed?'部分选中':count?'已选':'未选'}`} onClick={()=>toggleGroup(members)}
              onKeyDown={event=>{if(event.key==='ContextMenu'||(event.shiftKey&&event.key==='F10')){event.preventDefault();openMenu(key,event.currentTarget)}}}>
              <div className={`card-media history-art ${members.length>1?'is-album':''}`}>
                {members.slice(0,3).map(member=><TelegramThumbnail key={member.messageId} historyKey={loading?undefined:member.thumbnailKey} className="thumb-blank" size={24}/>)}
                <span className={`history-check ${count?'checked':''}`} aria-hidden="true">{mixed?<Minus size={15}/>:count?<Check size={15}/>:null}</span>
                <span className="duration">{members.length>1?(mixed?`已选 ${count}/${members.length}`:`相册 · ${members.length} 个媒体`):item.media.duration_ms?time(item.media.duration_ms):item.media.kind==='photo'?'图片':'视频'}</span>
              </div>
              <div className="card-body"><h3 className="card-title" title={title}>{members.some(m=>m.removed)&&(members.length===1?'已移除 · ':`${members.filter(m=>m.removed).length} 项已移除 · `)}{title}</h3></div>
            </button>
            <Button className="history-dots icon" disabled={locked} aria-label={`${title}的操作`} aria-haspopup="menu" aria-expanded={menu===key} onClick={event=>openMenu(key,event.currentTarget)}><MoreHorizontal size={18}/></Button></div>
            <div className="history-card-meta"><small><time dateTime={item.date}>{new Date(item.date).toLocaleString()}</time></small>
              {members.length>1?<Button className="small" aria-expanded={opened===key} aria-controls={`album-${item.messageId}`} onClick={()=>{setMenu(null);setOpened(opened===key?null:key)}}>{opened===key?'收起':'看相册'}</Button>:<small>#{item.messageId}</small>}
            </div>
          </article>
          {menu===key&&createPortal(<div className="history-menu" style={menuPosition} ref={menuRef} role="menu" aria-label="采集选择操作" onBlur={event=>{if(!event.currentTarget.contains(event.relatedTarget))setMenu(null)}}
            onKeyDown={event=>{
              if(event.key==='Escape'){event.preventDefault();closeMenu()}
              if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){
                event.preventDefault();const buttons=[...event.currentTarget.querySelectorAll<HTMLButtonElement>('button:not(:disabled)')];
                const index=buttons.indexOf(document.activeElement as HTMLButtonElement);
                buttons[event.key==='Home'?0:event.key==='End'?buttons.length-1:(index+(event.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length]?.focus();
              }
            }}>
            <small>已选 {pickedGroups} 条消息 · {picked.length} 个媒体</small>
            <Button role="menuitem" disabled={!workerReady||!picked.length||locked} onClick={()=>{closeMenu();void collect()}}>{actionLabel}</Button>
            <Button role="menuitem" disabled={locked} onClick={()=>{toggleGroup(members);closeMenu()}}>{mixed?'选中整组':count?'取消勾选此条':'将此条加入已选'}</Button>
            <Button role="menuitem" disabled={locked} onClick={()=>{choose(items.map(value=>value.messageId));closeMenu()}}>全选已加载</Button>
            <Button role="menuitem" disabled={locked} onClick={()=>{setPicked([]);closeMenu()}}>清空勾选</Button>
            <Button role="menuitem" onClick={closeMenu}>取消</Button>
          </div>,document.body)}
          {opened===key&&<section className="history-members" id={`album-${item.messageId}`} aria-label={`${title}的相册成员`}>
            <div className="intake-actions"><strong>{title}</strong><Button className="small" disabled={locked} onClick={()=>toggleGroup(members)}>{count===members.length?'取消整组':'选中整组'}</Button></div>
            <p role="status">已选 {count}/{members.length} · {count>1?'按原顺序合为一组相册':count?'单条发送':'未选择'}</p>
            {members.map(member=><label className="history-member" key={member.messageId}>
              <input type="checkbox" checked={pickedSet.has(member.messageId)} disabled={locked} onChange={()=>choose([member.messageId],pickedSet.has(member.messageId))}/>
              <span className="history-member-art"><TelegramThumbnail historyKey={loading?undefined:member.thumbnailKey} className="thumb-blank" size={20}/></span>
              <span>{member.media.caption?.split(/\r?\n/).map(line=>line.trim()).find(Boolean)||member.media.file_name||(member.media.kind==='photo'?`图片 ${member.messageId}`:`视频 ${member.messageId}`)}<small>消息 {member.messageId}{member.removed?' · 已移除':''}</small></span>
              <small>{member.media.duration_ms?time(member.media.duration_ms):'时长未提供'}</small>
            </label>)}
          </section>}
        </li>;
      })}</ul></div>
      <small className="history-footnote">点卡片选整组，展开相册可单选成员；按{order==='asc'?'最早到最新':'最新到最早'}排列，提交采集仍按消息先后顺序发送。</small>
    </>}
    {!loading&&!error&&next!==null&&<div className="intake-history-more"><Button className="small" disabled={sending||disabled} onClick={()=>void runLoad(next,true)}><Play size={13} aria-hidden="true"/>继续自动加载</Button><small>将从消息 #{order==='asc'?next+1:next-1} {order==='asc'?'向后':'向前'}继续读取。</small></div>}
    {confirmation&&<Modal open className="library-cleanup-dialog" label={`重新采集 ${confirmation.removed.length} 项？`}
      description="仅为选中的已移除媒体发送新的无引用副本。确认送达后，新素材才会显示在素材库。" onOpenChange={open=>{if(!open)cancelConfirmation()}}>
      <div className="cleanup-impact" aria-busy={sending}>
        <strong>来源 {source}{topic&&` · 话题 ${topic}`} · 共 {picked.length} 项，其他 {picked.length-confirmation.removed.length} 项按普通采集处理</strong>
        <ul tabIndex={0} aria-label="本次采集范围">{[...picked].sort((a,b)=>a-b).map(id=>{
          const item=itemById.get(id);
          return <li key={id}><span>{item?.media.file_name||item?.media.caption?.split('\n')[0]||(item?.media.kind==='photo'?'图片':'视频')} · #{id}</span>
            <span>{confirmationRemoved.has(id)?'重新发送':'普通采集'}{confirmationUnknown.has(id)?' · 旧回执未知':''}</span></li>;
        })}</ul>
      </div>
      {!!confirmation.unknown.length&&<p role="alert" className="recollect-warning">{confirmation.unknown.length} 项上次发送结果未知，中转频道可能已有副本。再次发送可能重复。</p>}
      {submitError&&<p role="alert">{submitError}</p>}
      <footer><Button disabled={sending} onClick={cancelConfirmation}>{unconfirmed?'关闭':'取消'}</Button>
        <Button variant="primary" disabled={sending||disabled||!workerReady} onClick={()=>void collect(confirmation.proof)}>{sending?'正在提交…':unconfirmed?'重试本次提交':'确认并发送新副本'}</Button></footer>
    </Modal>}
    {!confirmation&&submitError&&<p role="alert">{submitError}</p>}
    {accepted&&<div className="intake-actions"><small role="status">服务器已接收任务 <code>{accepted.id}</code></small>
      <Button className="small" onClick={showJobs}>查看采集任务</Button></div>}
  </section>;
}

const jobs:Record<IntakeJob['state'],string>={queued:'等待领取',claimed:'正在采集',needs_reconcile:'等待核对中转回执',failed:'任务失败',finished:'任务已结束'};
const outcomes:Record<string,string>={sent:'已送达中转频道',pending:'等待投递',unknown:'结果未知，待核对',absent:'核对为未送达',
  content_protected:'内容受保护',permission_denied:'权限拒绝',unsupported_form:'发送形式不支持',missing_media:'找不到媒体',skipped:'已跳过，未发送'};

function parked(job:IntakeJob){
  return !!job.paused?.length&&job.state==='needs_reconcile'&&!job.results.some(r=>['unknown','pending'].includes(r.status)&&!job.paused?.includes(r.messageId));
}

function JobCard({id,sources,observe,retry}:{id:string;sources:ServerSource[];observe:(job:IntakeJob)=>void;retry?:HistoryActions['submit']}){
  const [job,setJob]=useState<IntakeJob|null>(null);
  const [error,setError]=useState('');
  const [attempt,setAttempt]=useState(0);
  const [detailsOpen,setDetailsOpen]=useState(false);
  const [resultLimit,setResultLimit]=useState(100);
  const report=useRef(observe);
  useEffect(()=>{report.current=observe},[observe]);
  useEffect(()=>{setDetailsOpen(false);setResultLimit(100)},[id]);
  useEffect(()=>{
    if(job&&(job.state==='failed'||job.state==='needs_reconcile')&&job.ids.length<=20)setDetailsOpen(true);
  },[job?.state,job?.ids.length]);

  useEffect(()=>{
    const controller=new AbortController();
    let timer:ReturnType<typeof setTimeout>|undefined;
    async function update(){
      try{
        const result=await readIntakeJob(id,controller.signal);
        if(controller.signal.aborted)return;
        setJob(result);
        report.current(result);
        if(!parked(result)&&result.state!=='finished'&&result.state!=='failed')timer=setTimeout(()=>void update(),4000);
      }catch(error){
        if(!controller.signal.aborted){setJob(null);setError((error as Error).message)}
      }
    }
    void update();
    return ()=>{controller.abort();clearTimeout(timer)};
  },[id,attempt]);

  const results=new Map(job?.results.map(result=>[result.messageId,result]));
  const source=job&&(sources.find(item=>item.id===job.source)?.name??job.source);
  return <li>
    <strong>{job?.autoListen?'自动监听 · ':''}{source||'采集任务'} <code>{id}</code></strong>
    {job&&<>
      <span role="status">{parked(job)?'历史回执待核对，已停止重试':jobs[job.state]} · 已送达 {job.results.filter(item=>item.status==='sent'&&item.receipt).length} / {job.ids.length} 条</span>
      {job.error&&<p role="alert">{job.error}</p>}
      {job.results.some(r=>r.status==='sent'&&r.receipt)&&<a href={batchUrl(job)}>查看本批素材</a>}
      {retryIds(job).length>0&&<Button disabled={!retry} onClick={()=>void retry?.(job.source,retryIds(job),job.scope??undefined,undefined,job.binding).catch(e=>setError(e.message))}>重试未送达项</Button>}
      <details open={detailsOpen} onToggle={event=>setDetailsOpen(event.currentTarget.open)}>
        <summary>逐条状态和回执</summary>
        {detailsOpen&&<><dl className="intake-results">{job.ids.slice(0,resultLimit).map(messageId=>{
          const result=results.get(messageId);
          return <div key={messageId}><dt>消息 {messageId}</dt><dd>{result?(outcomes[result.status]??result.status):'服务器尚未返回此条结果'}
            {job.paused?.includes(messageId)&&' · 历史记录，已停止重试'}{result?.error&&` · ${result.error}`}{result?.receipt&&<> · 回执 <code>{result.receipt}</code></>}</dd></div>;
        })}</dl>
        {job.ids.length>resultLimit&&<Button className="small" onClick={()=>setResultLimit(value=>value+100)}>再显示 100 条（已显示 {resultLimit} / {job.ids.length} 条）</Button>}</>}
      </details>
    </>}
    {!job&&!error&&<p role="status">正在读取任务…</p>}
    {error&&<div className="topic-state error" role="alert">{error}<Button className="small" onClick={()=>{setError('');setAttempt(value=>value+1)}}>重查状态</Button></div>}
  </li>;
}
