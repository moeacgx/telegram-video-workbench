import {useEffect,useState} from 'react';
import {Button} from './ui';

type Choice={mode:'auto'|'user'|'bot';account:string|null};
type Settings={originalChannel:Choice;defaultAccount:string|null;accounts:string[];relay:string|null;
  bot:{originalConfigured:boolean};sources:{id:string;name:string;account:string|null}[]};
type Rights={id:string;canPost:boolean;canEditOthers:boolean};
const root='/api/telegram/settings';
const label=(account:string)=>`用户 ${account.slice('user:'.length)}`;

async function request<T>(path:string,init?:RequestInit):Promise<T>{
  const response=await fetch(path,{cache:'no-store',...init});
  const data=await response.json().catch(()=>null);
  if(!response.ok)throw Error(typeof data?.detail==='string'?data.detail:`读取 Telegram 设置失败（HTTP ${response.status}）。`);
  return data;
}

export function TelegramSettings({onSaved}:{onSaved?:()=>void}={}){
  const [settings,setSettings]=useState<Settings|null>(null);
  const [choice,setChoice]=useState<Choice>({mode:'auto',account:null});
  const [status,setStatus]=useState<{error:boolean;text:string}|null>(null);
  const [rights,setRights]=useState<Rights|null>(null);
  const [rightsError,setRightsError]=useState('');
  const [checking,setChecking]=useState(false);
  const [saving,setSaving]=useState(false);
  const [attempt,retry]=useState(0);

  useEffect(()=>{
    const controller=new AbortController();
    request<Settings>(root,{signal:controller.signal}).then(value=>{
      if(controller.signal.aborted)return;
      setSettings(value);setChoice(value.originalChannel);setStatus(null);
    }).catch(error=>{if(!controller.signal.aborted)setStatus({error:true,text:error.message})});
    return ()=>controller.abort();
  },[attempt]);

  async function save(){
    setSaving(true);setStatus(null);
    try{
      const saved=await request<Choice>(`${root}/original-channel`,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(choice)});
      setChoice(saved);setStatus({error:false,text:'已保存中转原片读取通道。'});onSaved?.();
    }catch(error){setStatus({error:true,text:error instanceof Error?error.message:'无法保存中转原片读取通道。'})}
    finally{setSaving(false)}
  }

  async function verifyRights(){
    setChecking(true);setRights(null);setRightsError('');
    try{setRights(await request<Rights>(`${root}/bot-permissions`))}
    catch(error){setRightsError(error instanceof Error?error.message:'无法核验 Bot 权限。')}
    finally{setChecking(false)}
  }

  return <div className="route-form telegram-channel-settings">
    <fieldset className="route-fields">
      <legend>Telegram 中转原片</legend>
      {settings?<>
        <label>预览／下载通道<select value={choice.mode} disabled={saving} onChange={event=>{
          const mode=event.target.value as Choice['mode'];
          setChoice({mode,account:mode==='user'?settings.accounts[0]??null:null});setStatus(null);
        }}><option value="auto">自动</option><option value="user">指定用户账号</option><option value="bot">Bot</option></select></label>
        {choice.mode==='user'&&<label>Telegram 用户账号<select value={choice.account??''} disabled={saving}
          onChange={event=>setChoice({...choice,account:event.target.value||null})}>
          <option value="">请选择有登录会话的账号</option>
          {choice.account&&!settings.accounts.includes(choice.account)&&<option value={choice.account}>{label(choice.account)}（会话缺失）</option>}
          {settings.accounts.map(account=><option key={account} value={account}>{label(account)}</option>)}
        </select></label>}
        <small className="telegram-channel-help">自动优先尝试中转默认用户，其次尝试来源绑定用户和 Bot。来源历史始终使用各来源绑定的用户。</small>
        <div><Button type="button" variant="primary" disabled={saving||(choice.mode==='user'&&!settings.accounts.includes(choice.account??''))}
          onClick={()=>void save()}>{saving?'正在保存…':'保存原片通道'}</Button></div>
      </>:status?<Button type="button" onClick={()=>retry(value=>value+1)}>重试读取</Button>:<p role="status">正在读取 Telegram 设置…</p>}
      {status&&<p role={status.error?'alert':'status'}>{status.error?'原片通道设置读取或保存失败。 ':''}{status.text}</p>}
    </fieldset>
    {settings&&<fieldset className="route-fields">
      <legend>账号与权限</legend>
      <p>中转频道 {settings.relay??'未配置'}{settings.defaultAccount&&` · 默认 ${label(settings.defaultAccount)}`}</p>
      <p>{rights?`Bot ${rights.id}`:settings.bot.originalConfigured?'Bot 中转权限待核验':'未配置 Bot 原片读取进程'}</p>
      <p>媒体可读权限在读取每条素材时核验，缓存结果可在素材预览中查看。</p>
      {settings.bot.originalConfigured&&settings.relay&&<div><Button type="button" disabled={checking}
        onClick={()=>void verifyRights()}>{checking?'正在核验…':'核验 Bot 中转权限'}</Button></div>}
      {rights&&<ul><li>向中转频道发帖 {rights.canPost?'已授权':'未授权'}</li>
        <li>编辑他人中转帖标题 {rights.canEditOthers?'已授权':'未授权'}</li></ul>}
      {rightsError&&<p role="alert">{rightsError}</p>}
      {settings.sources.length>0&&<ul>{settings.sources.map(source=><li key={source.id}>
        {source.name} · {source.account?`${label(source.account)}（${settings.accounts.includes(source.account)?'已保存会话，读取权限在来源历史核验':'无登录会话'}）`:'未绑定账号'}
      </li>)}</ul>}
    </fieldset>}
  </div>;
}
