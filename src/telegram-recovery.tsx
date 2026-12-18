import {useEffect,useRef,useState} from 'react';
import {acknowledgePrivateGap,readRecovery,requestRelayCheck} from './telegram-intake-api';
import type {RecoveryStatus,RelayCheck} from './telegram-intake-api';
import {Button,Modal} from './ui';

const eventStates:Record<string,string>={queued:'等待重试',needs_resubmit:'需要重发原视频',needs_reconcile:'投递结果待核对'};
const date=(value:string)=>new Date(value).toLocaleString();

export function TelegramRecovery({onAssetsChanged}:{onAssetsChanged:()=>void}){
  const [open,setOpen]=useState(false);
  return <Modal open={open} onOpenChange={setOpen} label="Telegram 收件补录" description="核对中转频道，并查看需要人工补投的私聊收件。"
    trigger={<Button>收件补录</Button>}>
    {open&&<RecoveryPanel onAssetsChanged={onAssetsChanged}/>}
  </Modal>;
}

type Action='read'|'relay'|{gap:string};

export function RecoveryPanel({onAssetsChanged}:{onAssetsChanged:()=>void}){
  const [status,setStatus]=useState<RecoveryStatus|null>(null);
  const [pending,setPending]=useState(true);
  const [check,setCheck]=useState<RelayCheck|null>(null);
  const [confirm,setConfirm]=useState('');
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const request=useRef<AbortController|null>(null);

  async function run(action:Action){
    if(request.current)return;
    const controller=new AbortController();
    request.current=controller;
    setPending(true);
    setError('');
    setNotice('');
    try{
      if(action==='relay'){
        const scheduled=await requestRelayCheck(controller.signal);
        if(controller.signal.aborted)return;
        setCheck(scheduled);
        return;
      }
      if(typeof action==='object'){
        await acknowledgePrivateGap(action.gap,controller.signal);
        if(controller.signal.aborted)return;
        setStatus(current=>current&&{...current,privateGaps:current.privateGaps.filter(gap=>gap.id!==action.gap)});
        setConfirm('');
        setNotice('已确认这个私聊补录窗口。');
      }
      const current=await readRecovery(controller.signal);
      if(controller.signal.aborted)return;
      setStatus(current);
      if(action==='read'&&status&&(current.relay.last_message_id>status.relay.last_message_id||
        current.relay.pendingEvents<status.relay.pendingEvents))onAssetsChanged();
    }catch(error){
      if(!controller.signal.aborted){
        setError((error as Error).message);
        if(action==='read')setStatus(null);
      }
    }finally{
      if(!controller.signal.aborted){request.current=null;setPending(false)}
    }
  }
  useEffect(()=>{
    void run('read');
    return ()=>{request.current?.abort();request.current=null};
  },[]);

  const checked=status?.relay.checked_at;
  const observed=check&&checked&&Date.parse(checked)>Date.parse(check.next_check_at);

  return <div className="route-form" aria-busy={pending}>
    <div className="intake-actions"><Button disabled={pending} onClick={()=>void run('read')}>刷新补录状态</Button>
      {pending&&<span className="topic-state" role="status"><i className="spinner"/>等待服务器响应…</span>}</div>
    {error&&<p role="alert">{error}</p>}
    {notice&&<p role="status">{notice}</p>}
    {status&&<>
      <section aria-labelledby="relay-recovery" className="intake-recovery-section">
        <h3 id="relay-recovery">中转频道核对</h3>
        <p>上次核对到中转频道消息编号 {status.relay.last_message_id?`#${status.relay.last_message_id}`:'—'} · 待处理的中转消息 {status.relay.pendingEvents} 条</p>
        <p>扫描位置表示频道读取进度。每条视频是否已关联回执，请查看对应采集任务结果。</p>
        <p>{checked?`最近一次扫描 ${date(checked)}`:'服务器尚未记录扫描结果。'}</p>
        {status.relay.error&&<p role="alert">{status.relay.error}</p>}
        {check&&<p role="status">{observed?'已读到请求后的扫描进度。':'已安排核对，刷新可查看扫描和登记进度。'}</p>}
        <Button disabled={pending} onClick={()=>void run('relay')}>请求核对中转频道</Button>
        {status.relayIssues.length>0&&<ul className="route-list" aria-label="中转频道异常消息">{status.relayIssues.map(item=><li key={`${item.chat_id}:${item.message_id}`}>
          <strong>中转频道消息 #{item.message_id}</strong>
          <span>{item.state==='done'?'扫描时已跳过':item.state==='queued'?'待核对':'异常'}</span>
          <p>{item.error}</p>
        </li>)}</ul>}
      </section>
      <section aria-labelledby="private-recovery" className="intake-recovery-section">
        <h3 id="private-recovery">Bot 私聊补录</h3>
        <p>发现漏件时，请让原发送者把视频重新发给收件 Bot。核对补投后，再确认对应窗口。</p>
        {!status.privateGaps.length&&!status.privateEvents.length&&!status.legacyPrivateReceipts.length&&<p>当前没有待处理的私聊窗口或异常记录。</p>}
        <ul className="route-list">{status.privateGaps.map(gap=><li key={gap.id}>
          <strong>待补录窗口</strong>
          <p>{gap.possible_from?date(gap.possible_from):'起点未知'} 至 {date(gap.through_at)}</p>
          {confirm===gap.id?<div className="route-form">
            <small>确认前请核对这个时间段的漏件已补投。确认会关闭此窗口。</small>
            <div className="intake-actions">
              <Button className="small" variant="primary" disabled={pending} onClick={()=>void run({gap:gap.id})}>确认已处理此窗口</Button>
              <Button className="small" disabled={pending} onClick={()=>setConfirm('')}>取消</Button>
            </div>
          </div>:<Button className="small" disabled={pending} onClick={()=>setConfirm(gap.id)}>标记已补录</Button>}
        </li>)}</ul>
        {status.privateEvents.length>0&&<ul className="route-list" aria-label="私聊异常消息">{status.privateEvents.map(item=><li key={`${item.bot_id}:${item.chat_id}:${item.message_id}`}>
          <strong>私聊 {item.chat_id} · 消息 {item.message_id}</strong>
          <span>{eventStates[item.state]??item.state}</span>{item.error&&<p>{item.error}</p>}
        </li>)}</ul>}
        {status.legacyPrivateReceipts.length>0&&<ul className="route-list" aria-label="旧投递回执">{status.legacyPrivateReceipts.map(item=><li key={item.dedupe_key}>
          <strong>旧投递回执</strong><p><code>{item.dedupe_key}</code></p>
          <span>{eventStates[item.state]??item.state}</span>{item.error&&<p>{item.error}</p>}
        </li>)}</ul>}
      </section>
    </>}
  </div>;
}
