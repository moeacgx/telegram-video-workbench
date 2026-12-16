import {useState} from 'react';
import type {FormEvent} from 'react';
import {Button,Modal} from './ui';
import {clearTelegramThumbnails} from './telegram-thumbnail';

export async function readSession():Promise<{needsSetup:boolean;authenticated:boolean}>{
  const response=await fetch('/api/auth/bootstrap',{cache:'no-store'});
  if(!response.ok)throw new Error('无法读取登录状态。');
  const session=await response.json();
  if(typeof session?.needsSetup!=='boolean'||typeof session.authenticated!=='boolean')throw new Error('登录状态无效。');
  return session;
}

type Mode='login'|'setup'|'password';
export function AdminForm({mode,onDone}:{mode:Mode;onDone:(conflict?:boolean)=>void}){
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const change=mode==='password', login=mode==='login';
  async function submit(event:FormEvent<HTMLFormElement>){
    event.preventDefault();
    if(busy)return;
    const data=Object.fromEntries(new FormData(event.currentTarget));
    if(!change&&!String(data.username).trim()){setError('请填写用户名。');return}
    if(!login&&data.confirm!==(change?data.new:data.password)){setError('两次输入的密码不一致。');return}
    setBusy(true);setError('');
    try{
      const response=await fetch(`/api/auth/${mode}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
      if(response.status===204){onDone();return}
      if(response.status===409&&mode==='setup'){onDone(true);return}
      if(change&&response.headers.has('x-wvb-auth')){location.replace('/');return}
      const body=await response.json().catch(()=>null);
      setError(response.status===429?`尝试过多，请在 ${response.headers.get('Retry-After')||60} 秒后重试。`:
        typeof body?.detail==='string'?body.detail:'操作未完成，请稍后重试。');
    }catch{setError('无法连接工作台，请检查网络后重试。')}
    finally{setBusy(false)}
  }
  return <form className="admin-form" onSubmit={submit} method="post" noValidate>
    {!change&&<label>用户名<input required type="text" name="username" maxLength={64} autoComplete="username" autoCapitalize="none" spellCheck={false}/></label>}
    {change&&<label>当前密码<input required type="password" name="current" autoComplete="current-password"/></label>}
    <label>{login?'密码':change?'新密码':'管理员密码'}<input required type="password" name={change?'new':'password'} autoComplete={login?'current-password':'new-password'}/></label>
    {!login&&<label>确认密码<input required type="password" name="confirm" autoComplete="new-password"/></label>}
    {error&&<p role="alert">{error}</p>}
    <Button type="submit" variant="primary" disabled={busy}>{busy?'正在提交…':login?'登录':change?'保存新密码':'创建管理员'}</Button>
  </form>;
}

export function AdminControls(){
  const [open,setOpen]=useState(false);
  const [error,setError]=useState('');
  async function logout(){
    setError('');
    try{
      const response=await fetch('/api/auth/logout',{method:'POST'});
      if(response.ok||response.status===401){clearTelegramThumbnails();location.replace('/');return}
    }catch{/* Display the same retry prompt for network and server errors. */}
    setError('退出未完成，请重试。');
  }
  return <>
    <Modal label="修改密码" description="新密码需 8 至 200 个字符。保存后，其他设备需要重新登录。" open={open} onOpenChange={setOpen} trigger={<Button>修改密码</Button>}>
      <AdminForm mode="password" onDone={()=>setOpen(false)}/>
    </Modal>
    <Button variant="ghost" onClick={logout}>退出登录</Button>
    {error&&<span role="alert">{error}</span>}
  </>;
}
