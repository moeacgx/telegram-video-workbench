export type AccountSource={id:string;name:string;revision:number;fixed:boolean;peer?:string;kind?:string;topic?:string|null;topicName?:string|null};
export type TelegramAccount={account:string;phone:string|null;displayName:string|null;username:string|null;
  sessionStatus:'unverified'|'authorized'|'invalid';checkedAt:string|null;snapshot:string;
  sources:AccountSource[];defaultAccount:boolean;selectedChannel:boolean;
  jobs:{id:string;state:string;active:boolean}[];deferred?:number;originalJobs:number;
  listenReset?:{chat:string;chatName?:string;topic:number;mode:'inherit'|'on'|'off';resetTo?:'inherit'|'off';revision:number}[];listenSignature?:string;
  blockers:{message:string;href:string;label:string}[]};

async function request<T>(path:string,signal:AbortSignal,body?:unknown):Promise<T>{
  const response=await fetch('/api/telegram/accounts'+path,{cache:'no-store',credentials:'same-origin',signal,
    ...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
  const data=await response.json().catch(()=>null);
  if(!response.ok)throw Error(typeof data?.detail==='string'?data.detail:'账号管理暂不可用，请重读列表。');
  if(!data||typeof data!=='object')throw Error('未读到有效的账号管理结果，请重读列表。');
  return data;
}
export async function readAccounts(signal:AbortSignal){
  const data=await request<{accounts:TelegramAccount[]}>('',signal);
  signal.throwIfAborted();
  if(!Array.isArray(data.accounts)||data.accounts.some(row=>typeof row.account!=='string'||!Array.isArray(row.sources)))throw Error('账号或绑定来源读取不完整，请重读列表。');
  return data;
}
export const removeAccount=(row:TelegramAccount,detach:boolean,stopQueued:boolean,signal:AbortSignal)=>
  request<{removed:boolean}>('/remove',signal,{account:row.account,snapshot:row.snapshot,detach,stopQueued});
