import {useEffect, useRef, useState, useSyncExternalStore} from 'react';
import type {FormEvent} from 'react';
import {Button, Modal} from './ui';
import {TelegramQrLogin} from './telegram-qr-login';
import {LoginStatus, TelegramPhoneLogin, readLoginStatus} from './telegram-phone-login';
import {TelegramApplicationSettings} from './telegram-application-settings';

type Challenge = {status:'code_required'|'password_required'; challenge:string};
type SignedIn = {status:'signed_in'; telegramId:string};
const missingLabel:Record<string,string>={application:'Telegram 应用凭据',session_encryption:'Telegram 会话加密配置'};

export function TelegramLogin({onSignedIn,onStatusChange,autoOpen=false}: {onSignedIn?:(telegramId:string)=>void;onStatusChange?:(status:LoginStatus)=>void;autoOpen?:boolean} = {}){
  const callback = useRef(onSignedIn);
  const refreshRef=useRef<()=>void>(()=>{});
  useEffect(()=>{callback.current=onSignedIn},[onSignedIn]);
  const [qr] = useState(()=>new TelegramQrLogin(telegramId=>{refreshRef.current();callback.current?.(telegramId)}));
  const [phone]=useState(()=>new TelegramPhoneLogin(telegramId=>{refreshRef.current();callback.current?.(telegramId)}));
  const [open,setOpen] = useState(false);
  const [method,setMethod] = useState<'qr'|'phone'>('qr');
  const [phoneLocked,setPhoneLocked] = useState(false);
  const [configuring,setConfiguring]=useState(false);
  const statusRequest=useRef<AbortController|null>(null);
  const statusCallback=useRef(onStatusChange);
  statusCallback.current=onStatusChange;
  const [readiness,setReadiness]=useState<{loading:boolean;value?:LoginStatus;error?:string}>({loading:false});
  const state = useSyncExternalStore(qr.subscribe,qr.snapshot);
  const qrLocked = ['starting','waiting_scan','password_required','checking','cancelling','cancel_retry'].includes(state.phase);
  const refreshStatus=async()=>{
    statusRequest.current?.abort();const controller=new AbortController();statusRequest.current=controller;
    setReadiness({loading:true});
    try{const value=await readLoginStatus(controller.signal);if(controller.signal.aborted)return;
      setReadiness({loading:false,value});statusCallback.current?.(value);
    }catch(error){if(!controller.signal.aborted)setReadiness({loading:false,error:error instanceof Error?error.message:'无法读取 Telegram 登录状态。'})}
  };
  refreshRef.current=refreshStatus;

  useEffect(()=>()=>{statusRequest.current?.abort();void qr.cancel();void phone.cancel()},[qr,phone]);
  useEffect(()=>{if(autoOpen)changeOpen(true)},[autoOpen]);
  function changeOpen(value:boolean){
    if(value){setConfiguring(false);setPhoneLocked(false);setMethod('qr');qr.reset();phone.reopen();void refreshStatus()}
    else{statusRequest.current?.abort();void qr.cancel();void phone.cancel();setConfiguring(false)}
    setOpen(value);
  }
  const ready=readiness.value?.status==='ready';
  return <Modal className="telegram-login-dialog" label={configuring?'Telegram 应用设置':'Telegram 账号登录'} description="扫码或手机号登录个人账号；应用设置由管理员管理。"
    open={open} onOpenChange={changeOpen} trigger={<Button variant="primary">登录 Telegram 账号</Button>}>
    {configuring?<TelegramApplicationSettings onReady={value=>{setReadiness({loading:false,value});statusCallback.current?.(value);setConfiguring(false)}}
      onBack={()=>{setConfiguring(false);void refreshStatus()}}/>:<div className="route-form telegram-login-content">
      {readiness.loading&&<p role="status">正在检查 Telegram 服务状态…</p>}
      {readiness.error&&<div className="route-form"><p role="alert">{readiness.error}</p><div className="telegram-form-actions"><Button onClick={()=>void refreshStatus()}>重读登录状态</Button><Button onClick={()=>setConfiguring(true)}>检查应用设置</Button></div></div>}
      {readiness.value&&readiness.value.status!=='ready'&&<div className="topic-state error" role="status">
        {readiness.value.status==='disabled'?'Telegram 登录服务未启用。尚未开始个人账号登录，也尚未检查应用凭据。':`Telegram 配置缺失：${readiness.value.missing.map(key=>missingLabel[key]??'服务配置').join('、')}。`}
        {readiness.value.status==='missing_config'&&readiness.value.missing.includes('application')&&readiness.value.mode==='default'&&readiness.value.defaultConfigured===false&&<span>本部署未预置默认应用，可以改用自己的 API。</span>}
        {readiness.value.status==='missing_config'&&readiness.value.missing.includes('session_encryption')&&<span>已确认会话加密缺失，请由部署管理员补齐。</span>}
        <Button onClick={()=>setConfiguring(true)}>配置应用并返回登录</Button>
      </div>}
      {ready&&<>
        <div role="group" aria-label="登录方式" className="telegram-login-methods">
          <Button type="button" variant="ghost" aria-pressed={method==='qr'} disabled={phoneLocked} onClick={()=>setMethod('qr')}>Telegram 扫码</Button>
          <Button type="button" variant="ghost" aria-pressed={method==='phone'} disabled={qrLocked} onClick={()=>setMethod('phone')}>使用手机号</Button>
        </div>
        {method==='qr'?<QrForm qr={qr} state={state}/>:<LoginForm login={phone} onLocked={setPhoneLocked}/>}
      </>}
    </div>}
  </Modal>;
}

function QrForm({qr,state}:{qr:TelegramQrLogin;state:ReturnType<TelegramQrLogin['snapshot']>}){
  const [answer,setAnswer] = useState('');
  const [now,setNow] = useState(Date.now);
  const answerInput = useRef<HTMLInputElement>(null);
  const {phase,image,expiresAt,retryAt,error,telegramId,verifying} = state;
  const seconds = Math.max(0,Math.ceil(((retryAt ?? 0)-now)/1000));
  const active = phase==='waiting_scan'||phase==='password_required'||phase==='checking';
  const expired = !!expiresAt&&now>=expiresAt;
  const canStart = ['idle','expired','cancelled','failed'].includes(phase);
  const canCancel = active||phase==='starting'||phase==='cancel_retry';
  const operationBusy = phase==='starting'||phase==='cancelling'||!!verifying;
  useEffect(()=>{
    const started=Date.now();setNow(started);if(Math.max(expiresAt??0,retryAt??0)<=started)return;
    const timer=window.setInterval(()=>{const current=Date.now();setNow(current);if(current>=Math.max(expiresAt??0,retryAt??0))window.clearInterval(timer)},500);
    return()=>window.clearInterval(timer);
  },[expiresAt,retryAt]);
  useEffect(()=>{if(phase==='password_required')answerInput.current?.focus();else setAnswer('')},[phase]);
  async function refresh(){setAnswer('');if(await qr.cancel()&&qr.snapshot().phase!=='signed_in')await qr.start()}
  function submit(event:FormEvent<HTMLFormElement>){event.preventDefault();if(phase==='password_required'){if(!answer||expired||seconds||verifying)return;void qr.verify(answer);setAnswer('')}else if(canStart&&!seconds)void qr.start()}
  if(phase==='signed_in')return <div role="status">账号 {telegramId} 已登录并保存会话。</div>;
  return <form className="route-form" onSubmit={submit}>
    {phase==='starting'&&<small role="status">正在生成二维码…</small>}
    {phase==='waiting_scan'&&image&&!expired&&<><small id="telegram-qr-help">在手机 Telegram 打开「设置 → 设备 → 连接桌面设备」，扫描下方二维码。</small>
      <img src={image} width="252" height="252" className="mx-auto h-auto max-w-full [image-rendering:pixelated]" alt="Telegram 登录二维码" aria-describedby="telegram-qr-help"/>
      <small role="status">等待手机确认。二维码有效至 {new Date(expiresAt!).toLocaleTimeString('zh-CN')}。</small></>}
    {phase==='password_required'&&!expired&&<label>Telegram 两步验证密码<input ref={answerInput} required type="password" autoComplete="off" value={answer} disabled={operationBusy} onChange={event=>setAnswer(event.target.value)}/></label>}
    {verifying&&<small role="status">正在验证密码…</small>}
    {(phase==='checking'||(active&&expired&&!verifying))&&<small role="status">正在确认登录结果…</small>}
    {phase==='cancelling'&&<small role="status">正在结束本次扫码…</small>}{phase==='expired'&&<small role="status">二维码或验证已过期，请生成新的二维码。</small>}
    {phase==='cancelled'&&<small role="status">已取消扫码。</small>}{error&&<div className="topic-state error" role="alert">{error}</div>}
    {seconds>0&&<small>请在 {seconds} 秒后重试。</small>}
    <div className="actions">
      {canStart&&<Button type="submit" variant="primary" disabled={seconds>0}>{phase==='idle'?'生成二维码':'重新生成二维码'}</Button>}
      {phase==='password_required'&&!expired&&<Button type="submit" variant="primary" disabled={!answer||operationBusy||seconds>0}>验证并登录</Button>}
      {phase==='waiting_scan'&&!expired&&<Button type="button" onClick={()=>void refresh()}>刷新二维码</Button>}
      {canCancel&&<Button type="button" disabled={phase==='cancel_retry'&&seconds>0} onClick={()=>{setAnswer('');void qr.cancel()}}>{phase==='cancel_retry'?'重试结束扫码':'取消扫码'}</Button>}
    </div>
  </form>;
}

function LoginForm({login,onLocked}:{login:TelegramPhoneLogin;onLocked:(locked:boolean)=>void}){
  const [phone,setPhone]=useState('');const [answer,setAnswer]=useState('');const [now,setNow]=useState(Date.now);
  const state=useSyncExternalStore(login.subscribe,login.snapshot);const {phase,telegramId,retryAt,error,busy}=state;
  const seconds=Math.max(0,Math.ceil(((retryAt??0)-now)/1000));
  useEffect(()=>{onLocked(busy||(phase!=='send'&&phase!=='signed_in'));return()=>onLocked(false)},[phase,busy,onLocked]);
  useEffect(()=>{if(!retryAt)return;const timer=window.setInterval(()=>setNow(Date.now()),250);return()=>window.clearInterval(timer)},[retryAt]);
  function submit(event:FormEvent<HTMLFormElement>){event.preventDefault();if(busy||seconds)return;if(phase==='send'){if(state.challenge)void login.resend(phone);else void login.send(phone)}else{void login.verify(answer);setAnswer('')}}
  if(phase==='signed_in')return <div role="status">账号 {telegramId} 已登录并保存会话。</div>;
  return <form className="route-form" onSubmit={submit} aria-busy={busy}>
    {phase==='send'&&<label>手机号（含国家区号）<input required type="tel" autoComplete="tel" value={phone} disabled={busy} onChange={event=>setPhone(event.target.value)}/></label>}
    {phase!=='send'&&<label>{phase==='code'?'验证码':'两步验证密码'}<input required disabled={busy} value={answer}
      type={phase==='code'?'text':'password'} inputMode={phase==='code'?'numeric':undefined} autoComplete={phase==='code'?'one-time-code':'off'} onChange={event=>setAnswer(event.target.value)}/></label>}
    {seconds>0&&<small role="status">请等待 {seconds} 秒后重发验证码。</small>}{error&&<div className="topic-state error" role="alert">{error}</div>}
    <div className="actions"><Button type="submit" variant="primary" disabled={busy||seconds>0||(phase==='send'&&!phone.trim())||((phase==='code'||phase==='password')&&!answer)}>
      {busy?'正在处理…':phase==='send'?(state.challenge?'重新发送验证码':'发送验证码'):'验证并登录'}</Button>
      {state.challenge&&<Button type="button" disabled={busy||seconds>0} onClick={()=>void login.resend(phone)}>重新发送验证码</Button>}
      {phase!=='send'&&<Button type="button" disabled={busy} onClick={async()=>{await login.cancel();login.reopen();setAnswer('')}}>取消并重试</Button>}
    </div>
  </form>;
}
