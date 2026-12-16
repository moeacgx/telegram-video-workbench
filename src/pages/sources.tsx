import {useState,useEffect,useRef,type ComponentProps} from 'react';
import {Plus,Search,Check,ArrowRight,Users,Radio} from 'lucide-react';
import {TelegramIntake} from '../telegram-intake';
import {Button,Modal} from '../ui';
import {sourceApi,accountLabel,type DialogChoice,type ManagedSource} from '../telegram-intake-api';
import {writeRoute} from '../app-routes';
import {readAccounts,type TelegramAccount,type AccountSource} from '../telegram-accounts-api';
import {clearTelegramThumbnails} from '../telegram-thumbnail';
import './telegram-source-browser.css';

const peerKey=(peer:string)=>peer.replace(/^-100/,'').replace(/^-/,'');
type DirectoryState={key:string;items:DialogChoice[];next:number|null;loading:boolean;error:string};
type DirectoryEntry={dialog:DialogChoice;bindings:AccountSource[]};

export function SourcesPage(props:ComponentProps<typeof TelegramIntake>){
  const [settings,setSettings]=useState<Awaited<ReturnType<typeof sourceApi.settings>>>();
  const [rows,setRows]=useState<ManagedSource[]>([]),[error,setError]=useState(''),[revision,reload]=useState(0);
  const [filter,setFilter]=useState('all'),[search,setSearch]=useState('');
  const [onlyBound,setOnlyBound]=useState(false),[accounts,setAccounts]=useState<TelegramAccount[]>([]),[loading,setLoading]=useState(true);
  const routeAccount=props.query.get('account');
  const [directory,setDirectory]=useState<DirectoryState>({key:'',items:[],next:null,loading:false,error:''});
  const directoryRequest=useRef<AbortController|null>(null);
  const [opened,setOpened]=useState(false),[step,setStep]=useState(1),[account,setAccount]=useState('');
  const [choices,setChoices]=useState<DialogChoice[]>([]),[targets,setTargets]=useState<DialogChoice[]>([]);
  const [chosen,setChosen]=useState<DialogChoice|null>(null),[target,setTarget]=useState<DialogChoice|null>(null),[topic,setTopic]=useState('');
  const [peer,setPeer]=useState(''),[relay,setRelay]=useState(''),[query,setQuery]=useState('');
  const [problem,setProblem]=useState(''),[busy,setBusy]=useState(false),[editing,setEditing]=useState<ManagedSource|null>(null);
  const [saving,setSaving]=useState(false);
  const [mode,setMode]=useState('history'),[first,setFirst]=useState(''),[last,setLast]=useState('');
  const request=useRef<AbortController|null>(null);
  useEffect(()=>{
    const controller=new AbortController();setLoading(true);setError('');
    Promise.all([sourceApi.settings(controller.signal),sourceApi.list(controller.signal),readAccounts(controller.signal)]).then(([s,r,a])=>{if(!controller.signal.aborted){setSettings(s);setRows(r);setAccounts(a.accounts)}})
      .catch(e=>{if(!controller.signal.aborted)setError(e.message)})
      .finally(()=>{if(!controller.signal.aborted)setLoading(false)});
    return()=>controller.abort();
  },[revision,props.sources]);
  const sourceOwner=accounts.find(a=>a.sources.some(s=>s.id===props.initialSource))?.account;
  const browseAccount=routeAccount??sourceOwner??settings?.accounts[0]??'';
  const validAccount=!!settings?.accounts.includes(browseAccount)&&accounts.some(a=>a.account===browseAccount);
  const bindings=accounts.find(a=>a.account===browseAccount)?.sources??[];
  const historyRequested=bindings.some(binding=>binding.id===props.initialSource);
  const browseKey=JSON.stringify([browseAccount,search.trim()]);
  const visibleDirectory=directory.key===browseKey?directory:{key:browseKey,items:[],next:null,loading:true,error:''};
  function switchAccount(value:string){
    clearTelegramThumbnails();
    directoryRequest.current?.abort();invalidate();setOpened(false);setSearch('');setFilter('all');setOnlyBound(false);
    setDirectory({key:'',items:[],next:null,loading:false,error:''});
    writeRoute('sources',new URLSearchParams({account:value}));
  }
  async function loadDirectory(offset=0){
    directoryRequest.current?.abort();
    const controller=new AbortController();directoryRequest.current=controller;
    setDirectory(old=>({key:browseKey,items:offset&&old.key===browseKey?old.items:[],next:null,loading:true,error:''}));
    try{
      const result=await sourceApi.directory(browseAccount,search.trim(),offset,controller.signal);
      if(controller.signal.aborted||directoryRequest.current!==controller)return;
      setDirectory(old=>({key:browseKey,items:offset&&old.key===browseKey?[...old.items,...result.items]:result.items,next:result.next,loading:false,error:''}));
    }catch(e){if(!controller.signal.aborted&&directoryRequest.current===controller)setDirectory(old=>({...old,loading:false,error:(e as Error).message,next:offset||null}))}
  }
  useEffect(()=>{
    if(loading||error||!validAccount)return;
    // Reading dialogs and history concurrently competes for the same account session.
    if(historyRequested||opened){setDirectory(old=>old.key===browseKey?{...old,loading:false}:{key:browseKey,items:[],next:null,loading:false,error:''});return;}
    const timer=setTimeout(()=>void loadDirectory(),search.trim()?250:0);
    return()=>{clearTimeout(timer);directoryRequest.current?.abort()};
  },[browseKey,revision,loading,error,validAccount,historyRequested,opened]);
  useEffect(()=>()=>request.current?.abort(),[]);
  function invalidate(){request.current?.abort();request.current=null;setChosen(null);setTarget(null);setTopic('');setProblem('');setBusy(false)}
  async function run<T,>(read:(signal:AbortSignal)=>Promise<T>,apply:(v:T)=>void){
    request.current?.abort();const controller=new AbortController();request.current=controller;setBusy(true);setProblem('');
    try{const value=await read(controller.signal);if(!controller.signal.aborted)apply(value)}
    catch(e){if(!controller.signal.aborted)setProblem((e as Error).message)}
    finally{if(request.current===controller){request.current=null;setBusy(false)}}
  }
  function loadChoices(a:string){void run(signal=>sourceApi.find(a,'',signal),values=>{setChoices(values);setTargets(values.filter(v=>v.kind==='channel'))})}
  function begin(row?:ManagedSource,candidate?:DialogChoice){
    directoryRequest.current?.abort();
    invalidate();setEditing(row??null);setStep(1);setQuery('');setPeer('');setRelay(settings?.relay??'');setChoices([]);setTargets([]);setFirst('');setLast('');setMode('history');
    const a=row?.account??browseAccount;setAccount(a);setOpened(true);
    if(a&&row){setPeer(row.peer);void run(signal=>sourceApi.resolve(a,row.peer,false,signal),value=>{setChosen(value);setTopic(row.topic??'')})}
    else if(a&&candidate){setPeer(candidate.peer);void run(signal=>sourceApi.resolve(a,candidate.peer,false,signal),setChosen)}
    else if(a)loadChoices(a);
  }
  function choose(candidate:DialogChoice){
    request.current?.abort();setChosen(null);setTopic('');setTarget(null);setPeer(candidate.peer);
    void run(signal=>sourceApi.resolve(account,candidate.peer,false,signal),value=>{setChosen(value);setTopic(value.forum&&editing?.peer===value.peer?editing.topic??'':'')});
  }
  function readTarget(value:string){setTarget(null);setRelay(value);void run(signal=>sourceApi.resolve(account,value,true,signal),setTarget)}
  useEffect(()=>{if(opened&&step===2&&!targets.length&&account&&!busy)loadChoices(account)},[opened,step]);
  async function save(collect=false){
    if(!chosen||!target||busy||chosen.peer===target.peer||chosen.forum&&!topic)return;
    setBusy(true);setSaving(true);setProblem('');
    try{
      if(collect&&((first&&(!/^[1-9][0-9]{0,9}$/.test(first)||Number(first)>2147483647))||(last&&(!/^[1-9][0-9]{0,9}$/.test(last)||Number(last)>2147483647))||
        first&&last&&Number(first)>Number(last)))throw Error('请填写从小到大的有效消息范围。');
      const result=await sourceApi.save({account,peer:chosen.peer,name:chosen.name,revision:editing?.revision??0,topic:chosen.forum?topic:undefined,
        relay:target.peer,applicationRevision:chosen.applicationRevision!});
      setOpened(false);reload(n=>n+1);props.reloadSources();
      const q=new URLSearchParams({source:result.id,account});
      if(topic&&topic!=='all')q.set('topic',topic);
      if(collect){if(first)q.set('first',first);if(last)q.set('last',last)}
      writeRoute('sources',q);
    }catch(e){setProblem((e as Error).message)}finally{setBusy(false);setSaving(false)}
  }
  const entries=new Map<string,DirectoryEntry>();
  for(const dialog of visibleDirectory.items)entries.set(peerKey(dialog.peer),{dialog,bindings:[]});
  for(const binding of bindings){
    const managed=rows.find(row=>row.id===binding.id),source=props.sources.find(row=>row.id===binding.id);
    const peer=binding.peer??managed?.peer??source?.peer??binding.id;
    const key=peerKey(peer);
    const entry:DirectoryEntry=entries.get(key)??{dialog:{peer,name:binding.name,kind:binding.kind??managed?.kind??source?.kind??'',forum:managed?.forum??false},bindings:[]};
    entry.bindings.push(binding);entries.set(key,entry);
  }
  const list=[...entries.values()].filter(({dialog,bindings:linked})=>(filter==='all'||dialog.kind===filter)&&(!onlyBound||linked.length>0)&&
    [dialog.name,dialog.username,dialog.peer,...linked.flatMap(binding=>[binding.name,binding.topicName,binding.topic,binding.id])].join(' ').toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  const scopedSources=props.sources.filter(source=>bindings.some(binding=>binding.id===source.id)&&(!rows.some(row=>row.id===source.id)||rows.some(row=>row.id===source.id&&row.account===browseAccount)));
  const canShowHistory=!loading&&!error&&validAccount&&scopedSources.some(source=>source.id===props.initialSource);
  function openHistory(binding:AccountSource){writeRoute('sources',new URLSearchParams({account:browseAccount,source:binding.id,...(binding.topic&&binding.topic!=='all'?{topic:binding.topic}:{})}))}
  const topicValid=!!chosen&&(!chosen.forum||(topic==='all'||chosen.topics?.some(t=>t.id===topic)));
  return <div className="route-form source-page">
    <div className="source-heading source-account-heading"><h2>频道与群组</h2><label className="source-account-switch">当前浏览账号<select aria-label="切换 Telegram 账号" value={validAccount?browseAccount:''} disabled={loading||!!error||saving} onChange={event=>switchAccount(event.target.value)}>
      {!validAccount&&<option value="">{loading?'正在读取账号…':browseAccount?'所选账号不可用':'暂无已登录账号'}</option>}
      {settings?.accounts.map(value=><option key={value} value={value}>{accountLabel(value,accounts)}</option>)}
    </select></label><Button variant="primary" disabled={loading||!!error||!validAccount} onClick={()=>begin()}><Plus size={16} aria-hidden="true"/>添加来源</Button></div>
    {error&&<p role="alert">账号或来源设置读取失败。{error} <Button onClick={()=>reload(n=>n+1)}>重读设置</Button> <a href="#/telegram/accounts">管理账号</a></p>}
    {settings&&!settings.accounts.length&&<p>先 <a href="#/telegram/accounts">登录个人 Telegram 账号</a>，再选择读取来源。</p>}
    {!loading&&!error&&browseAccount&&!validAccount&&<p role="status">所选账号已不可用，请切换到已登录账号，或到<a href="#/telegram/accounts">账号管理</a>重新登录。</p>}
    <section className="source-directory" aria-label="当前账号的频道与群组" aria-busy={loading||(validAccount&&visibleDirectory.loading)}>
      <div className="source-toolbar"><div className="segments" aria-label="来源类型">{[['all','全部'],['channel','频道'],['group','群组']].map(([id,name])=><Button key={id} variant="ghost" aria-pressed={filter===id} onClick={()=>setFilter(id)}>{name}</Button>)}</div>
        <label className="source-search"><Search size={16} aria-hidden="true"/><input type="search" aria-label="搜索来源与话题" placeholder="搜索名称、话题或用户名" value={search} onChange={e=>setSearch(e.target.value)}/></label>
        <label className="source-bound-filter"><input type="checkbox" checked={onlyBound} onChange={event=>setOnlyBound(event.target.checked)}/>仅看已绑定</label></div>
      {!loading&&!error&&validAccount&&list.map(({dialog,bindings:linked})=><article className="source-row" key={peerKey(dialog.peer)}>
        <div className="source-identity"><span className="source-avatar">{dialog.kind==='channel'?<Radio size={19} aria-hidden="true"/>:<Users size={19} aria-hidden="true"/>}</span><div><strong>{dialog.name}</strong><small>{dialog.kind==='channel'?'频道':'群组'} · {dialog.username?'@'+dialog.username:dialog.peer}</small></div></div>
        <div className="source-route"><ArrowRight size={16} aria-hidden="true"/><div><strong>{linked.length?`已绑定 ${linked.length} 条来源`:'未绑定来源'}</strong><small>{linked.length?(settings?.relayName||settings?.relay||'中转尚未读取'):'可通过添加来源选择此频道或群组'}</small></div></div>
        <div className="source-binding-actions">{linked.map(binding=>{const row=rows.find(value=>value.id===binding.id&&value.account===browseAccount);return <div key={binding.id}><small>{binding.topicName||(binding.topic==='all'?'群内全部话题':binding.topic?`话题 ${binding.topic}`:'未指定话题')} · {binding.id}{binding.fixed?' · 部署管理':''}</small><div className="actions">{row&&!binding.fixed&&<Button variant="ghost" onClick={()=>begin(row)}>设置</Button>}<Button disabled={!scopedSources.some(source=>source.id===binding.id)} onClick={()=>openHistory(binding)}>采集</Button></div></div>})}{!linked.length&&<Button disabled={opened} onClick={()=>begin(undefined,dialog)}>添加来源</Button>}</div>
      </article>)}
      {loading?<p className="source-empty" role="status">正在读取账号与绑定来源…</p>:!error&&validAccount&&<>
        {visibleDirectory.loading&&<p className="source-directory-status" role="status">正在读取此账号的频道与群组…</p>}
        {visibleDirectory.error&&<p className="source-directory-status" role="alert">频道与群组读取失败。{visibleDirectory.error} <Button onClick={()=>void loadDirectory(visibleDirectory.next??0)}>重新读取</Button></p>}
        {!list.length&&!visibleDirectory.loading&&!visibleDirectory.error&&<p className="source-empty">{onlyBound?'当前账号没有符合条件的已绑定来源。':'当前账号没有符合条件的频道或群组。'}</p>}
        <p className="source-directory-status" role="status">{accountLabel(browseAccount,accounts)} · 当前显示 {list.length} 个频道与群组 · 已绑定 {bindings.length} 条来源</p>
        {visibleDirectory.next!==null&&!visibleDirectory.error&&<div className="source-directory-status"><Button disabled={visibleDirectory.loading} onClick={()=>void loadDirectory(visibleDirectory.next!)}>加载更多频道与群组</Button></div>}
      </>}
    </section>
    <Modal className="source-setup-dialog" label="来源设置" description="选择读取账号和来源，再指定中转目标与采集方式。" open={opened} onOpenChange={v=>{if(saving)return;if(!v)invalidate();setOpened(v)}}>
      <div className="source-steps" aria-label="来源设置进度">{['选择来源','中转目标','采集方式'].map((name,i)=><span key={name} aria-current={step===i+1?'step':undefined}><i>{i+1}</i>{name}</span>)}</div>
      <div className="source-setup-scroll">
        {step===1&&<div className="route-form"><label>读取账号<select value={account} disabled={busy} onChange={e=>{invalidate();setAccount(e.target.value);setPeer('');setChoices([]);setTargets([]);setQuery('');loadChoices(e.target.value)}}>{settings?.accounts.map(a=><option key={a} value={a}>{accountLabel(a,settings.accountProfiles)}</option>)}</select></label>
          <div className="source-toolbar"><strong>已加入的频道与群组</strong><label className="source-search"><Search size={15}/><input aria-label="搜索已加入的频道与群组" type="search" value={query} onChange={e=>setQuery(e.target.value)} placeholder="搜索名称、类型或用户名"/></label></div>
          <div className="source-candidates">{choices.filter(c=>[c.name,c.kind,c.username??''].join(' ').toLowerCase().includes(query.toLowerCase())).map(c=><Button key={c.peer} className="source-candidate" aria-pressed={chosen?.peer===c.peer} onClick={()=>choose(c)} disabled={busy}><span className="source-identity"><span className="source-avatar">{c.name.slice(0,1)}</span><span>{c.name}<small>{c.kind==='channel'?'频道':'群组'} · {c.username?'@'+c.username:c.peer}</small></span></span>{chosen?.peer===c.peer&&<Check size={18}/>}</Button>)}</div>
          <details><summary>手动输入群或频道 ID</summary><div className="actions"><input aria-label="来源群或频道 ID" type="text" inputMode="text" value={peer} onChange={e=>{invalidate();setPeer(e.target.value)}} placeholder="支持负号及 -100 前缀"/><Button disabled={!peer.trim()||busy} onClick={()=>choose({peer:peer.trim(),name:'',kind:'',forum:false})}>读取</Button></div></details>
          {chosen&&<><p>{chosen.name} · {chosen.forum?'论坛群':chosen.kind==='channel'?'频道':'普通群'} · {chosen.peer}</p>{chosen.forum&&<label>{chosen.name} · 论坛话题<select value={topic} onChange={e=>setTopic(e.target.value)}><option value="">请选择话题</option><option value="all">群内全部话题（明确选择）</option>{chosen.topics?.map(t=><option key={t.id} value={t.id}>{t.name}</option>)}</select></label>}</>}
        </div>}
        {step===2&&<div className="route-form"><strong>{chosen?.name} {topic&&topic!=='all'&&chosen?.topics?.find(t=>t.id===topic)?.name}</strong>
          <label>中转目标 · Telegram 频道<select value={target?.peer??''} disabled={busy} onChange={e=>{if(e.target.value)readTarget(e.target.value);else{request.current?.abort();setTarget(null);setBusy(false)}}}><option value="">请选择中转频道</option>{targets.map(c=><option key={c.peer} value={c.peer}>{c.name}</option>)}{target&&!targets.some(c=>c.peer===target.peer)&&<option value={target.peer}>{target.name}</option>}</select></label>
          <details><summary>手动输入中转频道 ID</summary><div className="actions"><input aria-label="中转频道 ID" type="text" value={relay} onChange={e=>{request.current?.abort();setTarget(null);setBusy(false);setRelay(e.target.value)}}/><Button disabled={!relay.trim()||busy} onClick={()=>readTarget(relay.trim())}>读取</Button></div></details>
          {target&&<p>{target.name} · {target.peer} · 已核对当前账号发帖权限</p>}
          {target?.peer===chosen?.peer&&<p role="alert">来源和中转不能是同一频道。</p>}
          <small>已有采集任务或素材后，不能直接更换全局中转目标，以免改变旧回执。已运行的进程持有目标锁。</small>
        </div>}
        {step===3&&<div className="route-form"><strong>{chosen?.name} → {target?.name}</strong><div className="segments">{[['history','历史范围'],['link','消息链接'],['increment','增量读取']].map(([key,label])=><Button key={key} aria-pressed={mode===key} disabled={key==='link'} onClick={()=>setMode(key)}>{label}{key==='link'?'（未接入）':''}</Button>)}</div>
          <p>{mode==='increment'?'保存后在来源历史中明确选择增量起点，已有回执不确定时不会跳过历史。':'保存后读取真实来源历史，勾选视频再提交；保存来源不会自动发送消息。'}</p>
          <div className="source-range"><label>起始消息 ID<input value={first} inputMode="numeric" onChange={e=>setFirst(e.target.value)}/></label><label>截止消息 ID<input value={last} inputMode="numeric" onChange={e=>setLast(e.target.value)}/></label></div>
        </div>}
        {busy&&<p role="status">正在读取或保存…</p>}{problem&&<p role="alert">{problem}</p>}
      </div>
      <div className="source-setup-footer"><Button variant="ghost" disabled={saving} onClick={()=>{if(step===1){invalidate();setOpened(false)}else setStep(step-1)}}>{step===1?'取消':'上一步'}</Button>
        {step===1?<Button variant="primary" disabled={!topicValid||busy} onClick={()=>setStep(2)}>下一步：选目标</Button>:step===2?<><Button disabled={!target||target.peer===chosen?.peer||busy} onClick={()=>void save()}>仅保存来源</Button><Button variant="primary" disabled={!target||target.peer===chosen?.peer||busy} onClick={()=>setStep(3)}>下一步：采集</Button></>:<Button variant="primary" disabled={busy} onClick={()=>void save(true)}>保存并读取历史</Button>}
      </div>
    </Modal>
    {canShowHistory&&<><Button onClick={()=>writeRoute('sources',new URLSearchParams({account:browseAccount}))}>返回频道与群组列表</Button><TelegramIntake key={browseAccount} {...props} sources={scopedSources} workerReady={props.workerReady&&!!settings?.relay}/></>}
  </div>;
}
