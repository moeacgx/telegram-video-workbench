import {useState,useEffect,useRef,useId} from 'react';
import {Button} from './ui';
import {readLoginStatus,type LoginStatus} from './telegram-phone-login';
import {clearTelegramThumbnails} from './telegram-thumbnail';

type Application={revision:number;enabled:boolean;mode:'default'|'custom';apiId:string;hashConfigured:boolean;
  defaultConfigured:boolean;selectedConfigured:boolean;writable:boolean;sessionEncryption:boolean;ready:boolean};
const path='/api/settings/telegram-application';
const problems:Record<string,string>={
  revision_changed:'配置已变化，请重读后保存。',default_missing:'本部署尚未预置可用的默认 Telegram 应用。请选择自定义，填写自己的 API ID 和 API Hash。',
  custom_missing:'请填写完整的自定义 API ID 和 API Hash。',custom_hash_required:'更换自定义 API ID 时，请填写对应的 API Hash。',
  invalid_input:'请检查应用编号、密钥格式和启用选项。',storage_key_missing:'独立服务配置密钥未就绪，无法保存。请由部署管理员配置 WVB_SERVICE_CONFIG_KEYS。',
  session_key_missing:'Telegram 会话加密未配置，暂不能启用。请由部署管理员补齐 WVB_SESSION_KEYS 和活动版本。',
};

export function TelegramApplicationSettings({onReady,onBack}:{onReady?:(status:LoginStatus)=>void;onBack?:()=>void}={}){
  const [data,setData]=useState<Application|null>(null),[key,setKey]=useState(''),[id,setId]=useState(''),[enabled,setEnabled]=useState(false);
  const [mode,setMode]=useState<'default'|'custom'>('default');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const [verified,setVerified]=useState(false);
  const active=useRef<AbortController|null>(null);
  const toggleId=useId();
  async function request(signal:AbortSignal,body?:object):Promise<Application>{
    const response=await fetch(path,{cache:'no-store',credentials:'same-origin',redirect:'error',signal,...(body?{
      method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
    if(!response.ok)throw Error(problems[response.headers.get('X-WVB-Telegram-Error')??'']??
      (response.status===401?'后台会话已过期，请重新登录后台。':response.status===403?'当前管理员无权修改应用配置。':
        response.status===409?'配置已变化，请重读后保存。':'应用配置读取或保存失败。请检查数据库、迁移和独立服务配置密钥后重试。'));
    return response.json();
  }
  async function run(save=false){
    active.current?.abort();const controller=new AbortController();active.current=controller;
    setBusy(true);setError('');setNotice('');setVerified(false);
    const secret=key;if(save)setKey('');
    let stored=false;
    try{
      if(save){
        await request(controller.signal,{revision:data?.revision,enabled,mode,apiId:id,apiHash:mode==='custom'?secret:''});
        clearTelegramThumbnails();
        stored=true;
      }
      // Always re-read the selected effective configuration, then the login service.
      const value=await request(controller.signal);
      if(controller.signal.aborted)return;
      setData(value);setId(value.apiId);setEnabled(value.enabled);setMode(value.mode);
      const status=await readLoginStatus(controller.signal);
      if(controller.signal.aborted)return;
      setVerified(status.status==='ready');
      if(stored){
        if(status.status==='ready'){
          setNotice('已保存并确认应用就绪，可以登录个人账号。');onReady?.(status);
        }else setNotice(status.status==='disabled'?'已保存；应用仍按选择保持停用，个人登录尚未开始。':
          '已保存，但登录准备仍有缺项。请按当前提示补齐后重读。');
      }
    }catch(e){if(!controller.signal.aborted)setError((stored?'设置已保存，但就绪状态重读失败。 ':'')+(e instanceof TypeError?'连接中断，请重试。':(e as Error).message))}
    finally{if(active.current===controller)setBusy(false)}
  }
  useEffect(()=>{void run();return()=>active.current?.abort()},[]);
  return <section className="telegram-account-summary telegram-application" aria-label="Telegram 应用配置">
    <h2>Telegram 应用</h2>
    {data&&<>
      <p role="status">{!data.enabled?'当前应用已停用。':verified?'当前应用已就绪，可直接登录个人账号。':
        !data.selectedConfigured?'当前所选应用配置不完整。':'应用配置已读到，个人登录状态尚未确认。'}</p>
      <form className="route-form" autoComplete="off" onSubmit={e=>{e.preventDefault();if(data&&!busy)void run(true)}}>
        <fieldset className="telegram-api-modes" disabled={busy||!data.writable}><legend>应用来源</legend>
          <label><input type="radio" name={toggleId+'-mode'} checked={mode==='default'} onChange={()=>{setMode('default');setKey('');setVerified(false)}}/>默认应用 <small>本工作台部署预置</small></label>
          <label><input type="radio" name={toggleId+'-mode'} checked={mode==='custom'} onChange={()=>{setMode('custom');setVerified(false)}}/>自定义应用 <small>使用自己的 API</small></label>
        </fieldset>
        {mode==='default'?<p>{data.defaultConfigured?'部署端已预置默认应用，无需重复输入。保存选择后可登录。':'本部署未预置可用默认应用。请选择自定义并填写自己的 API，或联系部署管理员预置。'}</p>:
          <div className="telegram-api-inputs"><label className="telegram-api-id">API ID<input value={id} inputMode="numeric" disabled={busy||!data.writable}
            onChange={e=>{setId(e.target.value);setVerified(false)}}/></label>
          <label className="telegram-api-hash">API Hash <small>{data.hashConfigured?'已保存，留空保留':'尚未配置'}</small><input type="password" autoComplete="new-password" value={key} disabled={busy||!data.writable}
            onChange={e=>{setKey(e.target.value);setVerified(false)}}/></label></div>}
        <label className="telegram-enable" htmlFor={toggleId}>
          <input id={toggleId} type="checkbox" role="switch" checked={enabled} disabled={busy||!data.writable}
            onChange={e=>{setEnabled(e.target.checked);setVerified(false)}}/><span aria-hidden="true" className="telegram-switch-track"/><span>启用 Telegram 应用</span>
        </label>
        <small>选择和开关仅在保存后生效。切换来源不删除已有自定义配置，也不会在缺配置时自动回退。</small>
        <div className="telegram-form-actions">
          <Button type="submit" variant="primary" disabled={busy||!data.writable}>{busy?'正在处理…':onReady?'保存并返回登录':'保存设置'}</Button>
          <Button type="button" disabled={busy} onClick={()=>void run()}>重读状态</Button>
          {onBack&&<Button type="button" variant="ghost" disabled={busy} onClick={onBack}>返回登录</Button>}
          {!onReady&&verified&&<a href="#/telegram/accounts?login=1">登录个人账号</a>}
        </div>
      </form>
      {!data.writable&&<p role="alert">独立服务配置密钥未就绪，当前只读。请由部署管理员配置 WVB_SERVICE_CONFIG_KEYS。</p>}
      {!data.sessionEncryption&&<p role="alert">已确认缺少 Telegram 会话加密配置，请由部署管理员补齐后重读。</p>}
    </>}
    {!data&&busy&&<p role="status">正在读取应用设置…</p>}
    {!data&&error&&<Button onClick={()=>void run()} disabled={busy}>重读设置</Button>}
    {error&&<p role="alert">{error}</p>}{notice&&<p role="status">{notice}</p>}
  </section>;
}
