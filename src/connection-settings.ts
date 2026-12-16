export type CheckDiagnostic={id:string;time:string;step:string;reason:string};
export type ServiceStatus={revision:number;values:Record<string,string>;configured:Record<string,boolean>;shared:Record<string,boolean>;writable:boolean;checks:Record<string,string>;diagnostics?:Record<string,CheckDiagnostic>};
const path='/api/settings/connections';
async function call<T>(suffix='',init?:RequestInit):Promise<T>{
  const response=await fetch(path+suffix,{cache:'no-store',redirect:'error',credentials:'same-origin',...init});
  if(!response.ok)throw Error(({401:'后台会话已过期，请重新登录。',403:'权限不足。',409:'设置已变化，请刷新后重新提交。',422:'请检查 HTTPS 地址、数字库编号、账户、密钥和独立桶名。',503:'服务配置密钥或数据库不可用。'} as Record<number,string>)[response.status]??'连接设置请求失败。');
  return response.json();
}
export const readConnections=()=>call<ServiceStatus>();
export async function checkConnection(name:string,revision:number){
  const result=await call<{status:string;revision:number;diagnostic?:CheckDiagnostic}>(`/${name}/check?revision=${revision}`,{method:'POST'});
  const latest=await readConnections();
  if(result.revision!==revision||latest.revision!==revision)throw Error('配置已变化，请刷新后重新检查。');
  const diagnostics={...latest.diagnostics};
  delete diagnostics[name];
  if(result.diagnostic)diagnostics[name]=result.diagnostic;
  return {...latest,diagnostics};
}
export function saveConnections(revision:number,fields:Record<string,string>,clear:string[],replaceBoth:string[]=[]){
  const values=Object.fromEntries(Object.entries(fields).filter(([key,v])=>v||!/(token|key|key_id)$/.test(key)));
  return call<ServiceStatus>('',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({revision,values,clear,replaceBoth})});
}
