/** 提交前检查和队列中的原片恢复共用同一个状态接口。 */
export const originalCachePath=(id:string)=>`/api/assets/${encodeURIComponent(id)}/original-cache`;
const states=['missing','queued','claimed','failed','ready','corrupt','unverified','blocked'] as const;
type OriginalState=typeof states[number];
export type CacheState={kind:'checking'|'requesting'|Exclude<OriginalState,'ready'>|'cached'|'error';message?:string};

export async function readOriginalCache(assetId:string,signal:AbortSignal,method='GET'){
  const response=await fetch(originalCachePath(assetId),{method,cache:'no-store',signal:AbortSignal.any([signal,AbortSignal.timeout(55000)])});
  const body=await response.json();
  if(!response.ok)throw Error(typeof body.detail==='string'?body.detail:'原片缓存暂时无法读取。');
  if(!states.includes(body.state))throw Error('无法识别缓存状态。');
  return body as {state:OriginalState;error?:string;verifiedChannel?:string};
}

export async function observeOriginalCache(assetId:string,action:'read'|'recover',signal:AbortSignal,update:(state:CacheState)=>void){
  let method=action==='recover'?'POST':'GET';
  try{
    while(!signal.aborted){
      const body=await readOriginalCache(assetId,signal,method);
      if(signal.aborted)return;
      const {state,error,verifiedChannel}=body;
      const channel=verifiedChannel==='bot'?'Bot':typeof verifiedChannel==='string'&&/^user:[1-9]\d*$/.test(verifiedChannel)
        ?`Telegram 用户 ${verifiedChannel.slice(5)}`:undefined;
      update({kind:state==='ready'?'cached':state,message:typeof error==='string'?error:channel?`缓存来自 ${channel}。`:undefined});
      if(state!=='queued'&&state!=='claimed')return;
      method='GET';
      await new Promise<void>(resolve=>{
        const done=()=>{clearTimeout(timer);signal.removeEventListener('abort',done);resolve()};
        const timer=setTimeout(done,2500);
        signal.addEventListener('abort',done,{once:true});
      });
    }
  }catch(e){if(!signal.aborted)update({kind:'error',message:e instanceof Error?e.message:'读取原片状态失败。'})}
}
