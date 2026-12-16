import {useEffect,useRef,useState} from 'react';
import {Button} from './ui';

type Status={revision:number;saved:boolean;source:'settings'|'deployment';running:boolean;lastSeen:string|null;
  writable:boolean;missing:string[];permissions:'unverified';message:string};
const path='/api/settings/telegram-bot';

export function TelegramBotSettings(){
  const [status,setStatus]=useState<Status|null>(null),[token,setToken]=useState('');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState(''),[rights,setRights]=useState('');
  const active=useRef<AbortController|null>(null);
  async function read(signal:AbortSignal){
    const response=await fetch(path,{cache:'no-store',credentials:'same-origin',signal});
    if(!response.ok)throw Error(response.status===401?'后台会话已过期。':'Bot 设置读取失败，请检查数据库与迁移后重试。');
    return response.json() as Promise<Status>;
  }
  async function refresh(){
    active.current?.abort();const controller=new AbortController();active.current=controller;setBusy(true);setError('');setRights('');
    try{const value=await read(controller.signal);if(!controller.signal.aborted)setStatus(value)}
    catch(e){if(!controller.signal.aborted)setError((e as Error).message)}finally{if(active.current===controller)setBusy(false)}
  }
  useEffect(()=>{void refresh();return()=>active.current?.abort()},[]);
  async function save(){
    if(!status||busy||!token)return;
    const value=token;setToken('');setError('');setNotice('');setRights('');setBusy(true);
    active.current?.abort();const controller=new AbortController();active.current=controller;
    try{
      const response=await fetch(path,{method:'PUT',cache:'no-store',credentials:'same-origin',signal:controller.signal,
        headers:{'Content-Type':'application/json'},body:JSON.stringify({revision:status.revision,token:value})});
      if(!response.ok)throw Error(response.status===409?'Bot 设置已变化，请重读后保存。':response.status===422?'Bot Token 格式不正确，请重新输入。':
        response.status===401?'后台会话已过期。':'Bot Token 保存失败，请检查独立服务配置密钥和数据库。');
      const saved=await read(controller.signal);if(controller.signal.aborted)return;
      setStatus(saved);setNotice('Bot Token 已保存。进程将退出旧配置后读取新修订；保存不代表已连接或已有频道权限。');
    }catch(e){if(!controller.signal.aborted)setError(e instanceof TypeError?'请求中断，请重读配置确认结果后再提交。':(e as Error).message)}
    finally{if(active.current===controller)setBusy(false)}
  }
  async function verifyRights(){
    if(busy||!status?.running)return;setBusy(true);setRights('');
    active.current?.abort();const controller=new AbortController();active.current=controller;
    try{
      const response=await fetch('/api/telegram/settings/bot-permissions',{cache:'no-store',credentials:'same-origin',signal:controller.signal});
      if(!response.ok)throw Error('未能核验当前中转频道权限，请检查 Bot 是否加入频道及管理员权限。');
      const result=await response.json();
      if(controller.signal.aborted)return;
      setRights(`当前中转频道：发帖${result.canPost?'已授权':'未授权'}，编辑他人帖子${result.canEditOthers?'已授权':'未授权'}。`);
    }catch(e){if(!controller.signal.aborted)setRights((e as Error).message)}finally{if(active.current===controller)setBusy(false)}
  }
  return <section className="telegram-account-summary telegram-bot-settings" aria-label="Telegram Bot 配置"><h2>Telegram Bot</h2>
    {status?<>
      <div className="route-form"><p>{status.saved?'已加密保存 Bot Token。':'尚未通过此页面保存 Token；兼容原有部署配置，是否有效以进程状态为准。'}</p>
        <p role="status">{status.message}</p>
        {status.lastSeen&&<small>最近心跳 {new Date(status.lastSeen).toLocaleString()}</small>}
        {!!status.missing.length&&<p role="status">待处理：{status.missing.join('、')}</p>}
      </div>
      <form className="route-form" autoComplete="off" onSubmit={e=>{e.preventDefault();void save()}}>
        <label className="telegram-bot-token">Bot Token<input type="password" autoComplete="new-password" value={token}
          disabled={busy||!status.writable} onChange={e=>setToken(e.target.value)} placeholder={status.saved?'已保存；留空不变':'输入自己的 Bot Token'}/></label>
        <small>只写不回显。明确保存或更换后生效；留空保持已保存值或原部署配置。投稿人仍由部署白名单限定，不开放全员私聊收件。</small>
        <div className="telegram-form-actions"><Button variant="primary" disabled={busy||!status.writable||!token}>保存 Bot Token</Button>
          <Button type="button" disabled={busy} onClick={()=>void refresh()}>重读进程状态</Button>
          <Button type="button" disabled={busy||!status.running} onClick={()=>void verifyRights()}>核验中转权限</Button></div>
      </form>
      {!status.writable&&<p role="alert">独立服务配置密钥未就绪，Token 当前只读。</p>}
      <small>Bot 用于受限私聊收件与中转处理，不是个人账号登录或读取来源历史的前提；会话密钥、内部进程授权和投稿人白名单仍由部署管理。</small>
    </>:<Button disabled={busy} onClick={()=>void refresh()}>{busy?'读取 Bot 状态…':'重读 Bot 设置'}</Button>}
    {error&&<p role="alert">{error}</p>}{notice&&<p role="status">{notice}</p>}{rights&&<p role="status">{rights}</p>}
  </section>;
}
