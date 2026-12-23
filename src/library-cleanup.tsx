import {useEffect,useLayoutEffect,useRef,useState} from 'react';
import type {MouseEvent} from 'react';
import {createPortal} from 'react-dom';
import {Ellipsis,Trash2} from 'lucide-react';
import {Button,Modal} from './ui';
import {clearTelegramThumbnailAsset} from './telegram-thumbnail';
import './library-cleanup.css';

type Action='remove'|'cache';
type LocalDraftRef={key:string;label:string};
type Item={id:string;title:string;localDraft:boolean;localDraftLabel?:string;localDrafts?:LocalDraftRef[]};
type Result={id:string;status:'ready'|'success'|'skipped'|'failed';reason?:string;warning?:string;bytes?:number;proof?:string};
export type AlbumCleanup={ids:string[];videoIds:string[];removeLabel:string};
type Popup={x:number;y:number;id:string;trigger:HTMLElement;album?:AlbumCleanup};
const limit=100;
const verbs={remove:'移除',cache:'清理缓存'};
const states={ready:'可处理',success:'成功',skipped:'跳过',failed:'失败'};

async function request(action:Action,phase:'preview'|'apply',items:{id:string;proof?:string}[],signal?:AbortSignal):Promise<Result[]>{
  const response=await fetch(`/api/assets/cleanup/${phase}`,{method:'POST',headers:{'Content-Type':'application/json'},
    cache:'no-store',body:JSON.stringify({action,items}),signal});
  const data=await response.json().catch(()=>null);
  if(!response.ok)throw Error(typeof data?.detail==='string'?data.detail:`请求失败（${response.status}）`);
  const valid=phase==='preview'?['ready','skipped','failed']:['success','skipped','failed'];
  if(data?.action!==action||!Array.isArray(data.items)||data.items.length!==items.length||
    items.some(({id},index)=>{
      const row=data.items[index];
      return row?.id!==id||!valid.includes(row.status)||(row.status==='ready'&&typeof row.proof!=='string');
    }))throw Error('服务器返回的处理结果与当前素材不符。');
  return data.items;
}

async function applyRequest(action:Action,items:{id:string;proof?:string}[],onResult:(row:Result)=>void,signal?:AbortSignal):Promise<void>{
  const response=await fetch(`/api/assets/cleanup/apply`,{method:'POST',headers:{'Content-Type':'application/json'},
    cache:'no-store',body:JSON.stringify({action,items}),signal});
  if(!response.ok){
    const data=await response.json().catch(()=>null);
    throw Error(typeof data?.detail==='string'?data.detail:`请求失败（${response.status}）`);
  }
  if(!response.body)throw Error('服务器未返回清理进度。');
  const reader=response.body.getReader(),decoder=new TextDecoder();
  let buffer='',count=0;
  const accept=(line:string)=>{
    if(!line.trim())return;
    let packet:{action?:unknown;items?:unknown};
    try{packet=JSON.parse(line)}catch{throw Error('服务器返回了无效的清理结果。')}
    if(packet?.action!==action||!Array.isArray(packet.items)||packet.items.length!==1)throw Error('服务器返回的清理结果与当前素材不符。');
    const row=packet.items[0] as Partial<Result>;
    const expected=items[count];
    if(!expected||row?.id!==expected.id||typeof row.status!=='string'||!['success','skipped','failed'].includes(row.status))
      throw Error('服务器返回的清理结果与当前素材不符。');
    onResult(row as Result);count++;
  };
  for(;;){
    const {value,done}=await reader.read();
    if(done)break;
    buffer+=decoder.decode(value,{stream:true});
    let cut:number;
    while((cut=buffer.indexOf('\n'))>=0){accept(buffer.slice(0,cut));buffer=buffer.slice(cut+1)}
  }
  buffer+=decoder.decode();accept(buffer);
  if(count!==items.length)throw Error('清理结果未返回完整。');
}

type CleanupEffect='removed'|'cache'|'reload';
function CleanupDialog({targets,initialAction='remove',close,refresh}:{targets:Item[];initialAction?:Action;close:()=>void;refresh:(ids:string[],effect?:CleanupEffect)=>void}){
  const [action,setAction]=useState<Action>(initialAction);
  const [rows,setRows]=useState<Result[]>([]);
  const [error,setError]=useState('');
  const [attempt,retry]=useState(0);
  const [busy,setBusy]=useState(false);
  const [progress,setProgress]=useState(0);
  const [total,setTotal]=useState(0);
  const [done,setDone]=useState(false);
  const applying=useRef(false);
  useEffect(()=>{
    if(targets.length>limit)return;
    const controller=new AbortController();
    request(action,'preview',targets.map(({id})=>({id})),controller.signal).then(result=>{
      if(controller.signal.aborted)return;
      setRows(action==='cache'?result.map((row,index)=>targets[index]?.localDraft
        ?{id:row.id,status:'skipped' as const,reason:'本页有未保存草稿正在使用此素材'}
        :row):result);
    }).catch(e=>{if(!controller.signal.aborted)setError(e instanceof Error?e.message:'无法读取预检结果。')});
    return ()=>controller.abort();
  },[targets,action,attempt]);
  const ready=rows.filter(r=>r.status==='ready');
  const success=rows.filter(r=>r.status==='success');
  const bytes=(done?success:ready).reduce((sum,row)=>sum+(row.bytes??0),0);
  function select(value:Action){
    if(value===action||applying.current)return;
    setRows([]);setError('');setAction(value);
  }
  async function apply(){
    if(!ready.length||applying.current||done)return;
    applying.current=true;setBusy(true);setError('');
    try{
      const confirmed=ready.map(({id,proof})=>({id,proof}));
      setTotal(confirmed.length);setProgress(0);
      const applied:Result[]=[];
      const record=(result:Result)=>{
        applied.push(result);
        const byId=new Map(applied.map(r=>[r.id,r]));
        setRows(current=>current.map(row=>byId.get(row.id)??row));
        setProgress(applied.length);
      };
      try{await applyRequest(action,confirmed,record)}
      catch{
        for(const item of confirmed.slice(applied.length))
          record({id:item.id,status:'failed',reason:'结果未确认，请刷新核对'});
        setError('部分清理结果未确认，已保留服务器确认的结果；请刷新核对后再操作。');
      }
      const completed=applied.filter(r=>r.status==='success').map(r=>r.id);
      if(action==='remove')completed.forEach(id=>clearTelegramThumbnailAsset(id));
      const uncertain=applied.some(result=>result.status!=='success');
      refresh(completed,action==='remove'?(completed.length?'removed':'reload'):uncertain?'reload':'cache');
    }catch{
      setRows(rows.map(row=>row.status==='ready'?{id:row.id,status:'failed',reason:'结果未确认，请刷新核对'}:row));
      setError('未收到完整执行结果，已请求刷新列表，请核对后再操作。');refresh([],'reload');
    }finally{setDone(true);setBusy(false);applying.current=false}
  }
  const heading=done?`${verbs[action]}结果`:`${verbs[action]}${targets.length===1?`「${targets[0].title}」`:`已选的 ${targets.length} 项素材`}？`;
  const warnings=[...new Set(ready.map(row=>row.warning).filter((value):value is string=>!!value))];
  const localDrafts=action==='remove'?(()=>{
    const drafts=new Map<string,string>();
    targets.forEach((target,index)=>{
      if(!target.localDraft||rows[index]?.status!=='ready')return;
      const refs=target.localDrafts?.length?target.localDrafts
        :[{key:target.id,label:target.localDraftLabel||`「${target.title}」`}];
      refs.forEach(ref=>drafts.set(ref.key,ref.label));
    });
    return [...drafts.values()];
  })():[];
  const description=action==='remove'
    ?'不删除 Telegram 消息、已发布作品、站点文件或已上传图片附件；关联草稿会整份删除，其中的分集、时间点和截图记录一并移除。'
    :'仅清理原片缓存，不删除素材、草稿、截图记录、已发布作品、站点文件或已上传图片附件。';
  return <Modal open className="library-cleanup-dialog" label={heading} description={description}
    onOpenChange={open=>{if(!open&&!applying.current)close()}}>
    {!done&&<fieldset disabled={busy} aria-label="清理方式">
      <label><input type="radio" name="cleanup" checked={action==='remove'} onChange={()=>select('remove')}/><span><b>从素材库移除并清理本地原片缓存</b><small>保留采集记录。移除后无法撤销，如需再次入库，请到采集历史手动选择。</small></span></label>
      <label><input type="radio" name="cleanup" checked={action==='cache'} onChange={()=>select('cache')}/><span><b>仅清理原片缓存</b><small>保留素材，下次提交时后台会重新获取原片。</small></span></label>
    </fieldset>}
    <div className="cleanup-impact" aria-live="polite" aria-busy={busy}>
      {targets.length>limit?<p>每次最多处理 {limit} 项，请减少勾选后再试。</p>:!rows.length&&!error?<p>正在检查引用、任务和缓存…</p>:null}
      {error&&<p role="alert">{error} {!done&&<Button className="small" onClick={()=>{setError('');retry(n=>n+1)}}>重新预检</Button>}</p>}
      {!!rows.length&&<><b>{done?`成功 ${success.length}`:`可处理 ${ready.length}`} 项，跳过 {rows.filter(r=>r.status==='skipped').length} 项，失败 {rows.filter(r=>r.status==='failed').length} 项</b>
        {bytes>0&&<p>{done?'已清理':'预计释放'} {(bytes/1048576).toLocaleString('zh-CN',{maximumFractionDigits:2})} MB</p>}
        {!done&&warnings.map(warning=><p className="recollect-warning" key={warning}>{warning}</p>)}
        {!done&&localDrafts.length>0&&<p className="recollect-warning">将整份丢弃本页未保存的草稿 {localDrafts.length} 份（含其他分集、时间点和截图记录）：{localDrafts.join('、')}。</p>}
        <ul tabIndex={0} aria-label="逐项结果">{rows.map((row,i)=><li key={row.id}><span>{targets[i].title} <small>{row.id.slice(0,8)}</small></span><span>{states[row.status]}{row.reason&&`：${row.reason}`}</span></li>)}</ul></>}
    </div>
    <footer className="actions"><Button disabled={busy} onClick={close}>{done?'完成':'取消'}</Button>
      {!done&&<Button variant="primary" className="cleanup-confirm" disabled={busy||!ready.length} onClick={apply}>{busy?`处理中 ${progress}/${total}`:`确认${verbs[action]} (${ready.length})`}</Button>}
    </footer>
  </Modal>;
}

export function useLibraryCleanup(picked:string[],describe:(id:string)=>Item,refresh:(ids:string[],effect?:CleanupEffect)=>void){
  const [menu,setMenu]=useState<Popup|null>(null);
  const [targets,setTargets]=useState<{items:Item[];action:Action}|null>(null);
  const panel=useRef<HTMLDivElement>(null);
  const opener=useRef<HTMLElement|null>(null);
  const verb='移除';
  function open(ids:string[],origin:HTMLElement,action:Action='remove'){
    opener.current=origin;setMenu(null);setTargets({items:[...new Set(ids)].map(describe),action});
  }
  function close(){
    setTargets(null);
    requestAnimationFrame(()=>{
      const el=opener.current;
      if(el?.isConnected)el.focus({preventScroll:true});
      else document.querySelector<HTMLElement>('.library-status')?.focus({preventScroll:true});
    });
  }
  useLayoutEffect(()=>{
    const node=panel.current;
    if(!menu||!node)return;
    node.style.left=`${Math.max(8,Math.min(menu.x,innerWidth-node.offsetWidth-8))}px`;
    node.style.top=`${Math.max(8,Math.min(menu.y,innerHeight-node.offsetHeight-8))}px`;
    node.querySelector('button')?.focus({preventScroll:true});
    const hide=()=>setMenu(null);
    const outside=(e:Event)=>{if(!node.contains(e.target as Node)&&!menu.trigger.contains(e.target as Node))hide()};
    function key(e:KeyboardEvent){
      if(e.key==='Escape'){hide();menu?.trigger.focus({preventScroll:true})}
      if(e.key==='ArrowDown'||e.key==='ArrowUp'){
        e.preventDefault();const buttons=Array.from(node!.querySelectorAll('button'));
        const index=buttons.indexOf(document.activeElement as HTMLButtonElement);
        buttons[(index+(e.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length]?.focus();
      }
    }
    document.addEventListener('pointerdown',outside);document.addEventListener('focusin',outside);
    document.addEventListener('keydown',key);window.addEventListener('resize',hide);window.addEventListener('scroll',hide,true);
    return ()=>{document.removeEventListener('pointerdown',outside);document.removeEventListener('focusin',outside);
      document.removeEventListener('keydown',key);window.removeEventListener('resize',hide);window.removeEventListener('scroll',hide,true)};
  },[menu]);
  const batch=<Button className="small cleanup-action" disabled={!picked.length} onClick={e=>open(picked,e.currentTarget)}><Trash2 size={14}/>{verb}已选 ({picked.length})</Button>;
  function context(event:MouseEvent<HTMLElement>,id:string,album?:AlbumCleanup){
    if((event.target as HTMLElement).closest('.album-members'))return;
    const trigger=event.currentTarget.querySelector<HTMLElement>('.cleanup-more');
    if(!trigger)return;
    event.preventDefault();setMenu({id,trigger,x:event.clientX,y:event.clientY,album});
  }
  function more(id:string,title:string,album?:AlbumCleanup){
    return <Button className="cleanup-more" aria-label={`${title}的更多操作`} title="更多操作" aria-expanded={menu?.id===id}
      onClick={e=>{const trigger=e.currentTarget,{left,bottom}=trigger.getBoundingClientRect();setMenu(menu?.id===id?null:{id,trigger,x:left,y:bottom,album})}}><Ellipsis size={17}/></Button>;
  }
  const overlay=<>{menu&&createPortal(<div className="cleanup-popup" ref={panel} role="group" aria-label="素材操作">
      {menu.album?<>
        <Button variant="ghost" className="cleanup-action" onClick={()=>open(menu.album!.ids,menu.trigger)}><Trash2 size={15}/>{menu.album.removeLabel}</Button>
        {!!menu.album.videoIds.length&&<Button variant="ghost" className="cleanup-action" onClick={()=>open(menu.album!.videoIds,menu.trigger,'cache')}><Trash2 size={15}/>清理视频缓存（{menu.album.videoIds.length} 项）</Button>}
      </>:<Button variant="ghost" className="cleanup-action" onClick={()=>open([menu.id],menu.trigger)}><Trash2 size={15}/>{verb}此素材</Button>}
      {!!picked.length&&(picked.length>1||picked[0]!==menu.id)&&<Button variant="ghost" onClick={()=>open(picked,menu.trigger)}>{verb}已选 ({picked.length})</Button>}
    </div>,document.body)}
    {!!targets&&<CleanupDialog targets={targets.items} initialAction={targets.action} close={close} refresh={refresh}/>}
  </>;
  return {batch,context,more,overlay,openCleanup:open};
}
