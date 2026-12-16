export type LoginStatus = {status:'ready'|'disabled'|'missing_config';missing:string[];mode?:'default'|'custom';defaultConfigured?:boolean;accounts:{telegramId:string;sourceBound:boolean|null}[]};
type Result = {status:'code_required'|'password_required'|'signed_in';challenge?:string;telegramId?:string;retryAfter?:number};
type Phase = 'send'|'code'|'password'|'signed_in';
type Snapshot = {phase:Phase;challenge?:string;telegramId?:string;retryAt?:number;error?:string;busy?:boolean};

export async function readLoginStatus(signal?:AbortSignal):Promise<LoginStatus>{
  const response=await fetch('/api/telegram/login/status',{cache:'no-store',credentials:'same-origin',signal});
  if(response.status===401)throw Error('后台会话已过期，请重新登录。');
  if(response.status===403)throw Error('权限不足，无法登录 Telegram 账号。');
  if(!response.ok)throw Error(response.status===503?'登录准备状态暂时无法读取，请重试或检查应用设置。':loginError(response.status));
  return response.json();
}

export function loginError(status:number){
  if(status===401)return '后台会话已过期，请重新登录。';
  if(status===403)return '权限不足，无法登录 Telegram 账号。';
  if(status===503)return 'Telegram 服务未启用或配置缺失，请联系管理员。';
  if(status===429)return '请求过于频繁，请等待后重试。';
  if(status===409)return '登录请求已过期，请重新发送验证码。';
  if(status===422)return 'Telegram 拒绝了输入，请检查后重试。';
  return '登录请求失败，请稍后重试。';
}

export class TelegramPhoneLogin{
  private value:Snapshot={phase:'send'};
  private listeners=new Set<()=>void>();
  private generation=0;
  private closed=false;
  private cancellation?:Promise<void>;
  private onSigned:(id:string)=>void;
  constructor(onSigned:(id:string)=>void){this.onSigned=onSigned}
  snapshot=()=>this.value;
  subscribe=(fn:()=>void)=>{this.listeners.add(fn);return()=>this.listeners.delete(fn)};
  private update(value:Snapshot){this.value=value;this.listeners.forEach(fn=>fn())}
  async send(phone:string){return this.submit('send',{phone})}
  async resend(phone:string){if((this.value.retryAt??0)>Date.now())return;return this.submit('send',{phone})}
  async verify(answer:string){const step=this.value.phase==='code'?'code':this.value.phase==='password'?'password':null;if(step&&this.value.challenge)return this.submit(step,{challenge:this.value.challenge,[step]:answer})}
  async cancel(){if(this.value.phase==='signed_in')return this.generation;this.closed=true;const generation=++this.generation;const challenge=this.value.challenge;this.update({phase:'send'});this.cancellation=(async()=>{try{await fetch('/api/telegram/login/cancel',{method:'POST',cache:'no-store',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(challenge?{challenge}:{})})}catch{}})();await this.cancellation;return generation}
  reopen(){this.closed=false;this.generation++;if(this.value.phase!=='signed_in')this.update({phase:'send',retryAt:this.value.retryAt})}
  private async submit(step:string,body:Record<string,string>){
    if(this.closed||(this.value.retryAt??0)>Date.now()||this.value.busy)return;
    if(this.cancellation)await this.cancellation;
    if(this.closed||(this.value.retryAt??0)>Date.now()||this.value.busy)return;
    const generation=this.generation;this.update({...this.value,busy:true,error:undefined});
    try{
      const response=await fetch(`/api/telegram/login/${step}`,{method:'POST',cache:'no-store',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if(generation!==this.generation||this.closed)return;
      const retry=Number(response.headers.get('Retry-After'));
      if(!response.ok){const retryAt=response.status===429&&Number.isFinite(retry)&&retry>0?Date.now()+retry*1000:undefined;
        this.update({phase:step==='send'?'send':this.value.phase,challenge:this.value.challenge,retryAt,error:loginError(response.status)});return}
      const result:Result=await response.json();
      if(generation!==this.generation||this.closed)return;
      if(result.status==='signed_in'&&result.telegramId){this.update({phase:'signed_in',telegramId:result.telegramId});this.onSigned(result.telegramId)}
      else this.update({phase:result.status==='password_required'?'password':'code',challenge:result.challenge,retryAt:retry>0?Date.now()+retry*1000:undefined});
    }catch{if(generation===this.generation&&!this.closed)this.update({...this.value,error:'登录请求中断，请重试。'})}
    finally{if(generation===this.generation&&!this.closed&&this.value.busy)this.update({...this.value,busy:false})}
  }
}
