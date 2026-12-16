export type Account={id:string;label:string;providerAccount:string;managementConfigured:boolean;canCreate:boolean};
export type Role='video'|'cover'|'shots';
export type Access='private'|'gateway'|'public';
export type Bucket={id:string;accountId:string;targetId:string;label:string;name:string;access:Access;
  domain:string|null;originalWrite:boolean;imageWrite:boolean;gatewayReadConfigured:boolean;gatewayReady:boolean;readyFor:Role[];uses:Role[]};
export function targetBlocker(bucket:Bucket,role:Role){
  if(role==='video'){
    if(bucket.access==='public')return '整桶公开，不能存原片';
    if(!bucket.originalWrite)return '缺少原片写入授权';
  }else{
    if(bucket.access==='private')return '仅限原片';
    if(bucket.access==='gateway'&&!bucket.gatewayReadConfigured)return '缺少该桶独立只读授权';
    if(!bucket.domain||bucket.access==='gateway'&&!bucket.gatewayReady)return '图片域名、TLS 或代理尚未核验';
    if(!bucket.imageWrite)return '缺少图片写入授权';
  }
  return bucket.readyFor.includes(role)?'':'该用途尚未核验';
}
export type ImagePick={directory:'work'|'custom';path:string}&({mode:'site'}|{mode:'r2';targetId:string});
export type MediaWrite={serviceRevision:number;defaultsRevision:number;videoTargetId:string;cover:ImagePick;shots:ImagePick};
export type StorageView={serviceRevision:number;defaultsRevision:number;credentialInput?:boolean;accounts:Account[];buckets:Bucket[];
  media:MediaWrite|null;blockers:string[]};
export type Operation={requestId:string;status:'pending'|'created'|'verified'|'empty'|'disabled'|'denied'|'unknown'|'failed';code:string};
export type PreviewRow={role:Role;example:string;visibility:string;blockers:string[]};
type AccountWrite={serviceRevision:number;label:string;providerAccount:string};
export type BindingWrite={serviceRevision:number;accountId:string;credentialRef:string}&(
  {purpose:'bucket_create';bucketId?:never}|{purpose:'original_write'|'image_write'|'gateway_read';bucketId:string});
type CredentialWrite={serviceRevision:number}&({purpose:'bucket_create';token:string}|
  {purpose:'original_write'|'image_write'|'gateway_read';bucketId:string;keyId:string;secretKey:string});
type CredentialResult={credentialRef:string;configured:boolean;serviceRevision:number};
export const validReference=(value:string)=>/^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(value);
type BucketWrite={serviceRevision:number;requestId:string;accountId:string;label:string;name:string;mode:'link'|'create';
  access:Access;domain?:string};

const root='/api/settings/r2';
export class StorageUnavailable extends Error{}
export class StorageUnconfirmed extends Error{}
const knownErrors:Record<string,string>={
  BUCKET_IN_USE:'该桶仍被默认媒体去向使用，请先更改并保存媒体去向，再移除登记。',
  CONFIRM_REQUIRED:'请确认仅从工作台移除登记。',
  CREDENTIAL_INPUT_DISABLED:'凭据录入未开启，请核对 HTTPS、管理员来源及服务端配置。',
  INVALID_CREDENTIAL:'凭据格式不正确，请核对当前用途需要的字段。',
  WRITE_KEY_REUSED:'此凭据与其他用途或账户冲突。图片代理必须使用仅限该桶的独立只读身份。',
  SCOPE_MISMATCH:'凭据与当前账户、桶或用途不匹配，或授权证明尚未通过核验。',
  INVALID_PATH:'图片路径模板无效，请核对目录与变量。',INVALID_DOMAIN:'图片域名无效，请使用不含路径的 HTTPS 主机名。',
  DUPLICATE_DOMAIN:'该域名已经绑定其他目标。',DUPLICATE_BUCKET:'该账户已登记此桶，请直接选用已有配置。',
  TARGET_NOT_READY:'目标用途尚未核验，请返回存储桶核对授权。',
  UNKNOWN_OPERATION:'暂未查到请求记录，请核对实际桶状态，不要重复创建。'
};
const errors:Record<number,string>={
  401:'后台会话已过期，请重新登录。',403:'当前账号无权执行此操作。',404:'未找到 R2 服务或目标，请刷新核对。',
  409:'配置已变化或目标已登记。请刷新后对照草稿，不要重复创建。',422:'请检查账户、桶名、域名及媒体用途是否匹配。',
  503:'R2 配置密钥或依赖服务尚未就绪。'
};

async function request<Result>(path:string,method:'GET'|'POST'|'PUT'|'DELETE',data?:object,signal?:AbortSignal):Promise<Result>{
  const response=await fetch(root+path,{method,signal,credentials:'same-origin',cache:'no-store',redirect:'error',
    ...(data?{headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{})});
  if(path===''&&response.status===404)throw new StorageUnavailable('当前服务尚未提供多桶管理。');
  if(!response.ok){
    if(response.status>=500||response.status===408)throw new StorageUnconfirmed(errors[response.status]??'服务未能确认结果，请先刷新核对。');
    const detail=(await response.json().catch(()=>null))?.detail;
    if(typeof detail==='string'&&Object.hasOwn(knownErrors,detail))throw Error(knownErrors[detail]);
    throw Error(errors[response.status]??`R2 操作未能确认（HTTP ${response.status}）。`);
  }
  return response.json();
}

export const readStorage=(signal?:AbortSignal)=>request<StorageView>('','GET',undefined,signal);
export const saveAccount=(data:AccountWrite,id?:string)=>request<StorageView>(
  id?`/accounts/${encodeURIComponent(id)}`:'/accounts',id?'PUT':'POST',data);
export const bindCredential=(data:BindingWrite)=>request<StorageView>('/bindings','PUT',data);
export function canEnterCredential(view:StorageView){
  return view.credentialInput===true&&window.location.protocol==='https:'&&window.isSecureContext;
}
export async function storeCredential(view:StorageView,binding:BindingWrite,form:HTMLFormElement){
  if(!canEnterCredential(view))throw Error('需要使用已启用凭据录入的 HTTPS 服务。');
  const fields=new FormData(form);
  const field=(name:string)=>String(fields.get(name)??'').trim();
  const {serviceRevision,accountId}=binding;
  const data:CredentialWrite=binding.purpose==='bucket_create'?{serviceRevision,purpose:binding.purpose,token:field('token')}:
    {serviceRevision,purpose:binding.purpose,bucketId:binding.bucketId,keyId:field('keyId'),secretKey:field('secretKey')};
  if(data.purpose==='bucket_create'?!data.token:!data.keyId||!data.secretKey)throw Error('请完整填写当前用途的凭据。');
  form.querySelectorAll<HTMLInputElement>('[data-r2-secret]').forEach(input=>{input.value=''});
  const response=await request<CredentialResult>(`/accounts/${encodeURIComponent(accountId)}/credentials`,'PUT',data);
  if(response.configured!==true||!validReference(response.credentialRef)||!Number.isSafeInteger(response.serviceRevision)||response.serviceRevision<serviceRevision){
    throw Error('凭据录入结果未确认，请先刷新核对，不要重复提交。');
  }
  return {...binding,credentialRef:response.credentialRef,serviceRevision:response.serviceRevision};
}
export const addBucket=(data:BucketWrite)=>request<StorageView|Operation>('/buckets','POST',data);
export const renameBucket=(id:string,serviceRevision:number,label:string)=>request<StorageView>(
  `/buckets/${encodeURIComponent(id)}`,'PUT',{serviceRevision,label});
export const unregisterBucket=(id:string,serviceRevision:number,confirmed:boolean)=>request<StorageView>(
  `/buckets/${encodeURIComponent(id)}`,'DELETE',{serviceRevision,confirmed});
export const checkBucket=(id:string,serviceRevision:number,requestId:string)=>request<Operation>(
  `/buckets/${encodeURIComponent(id)}/check`,'POST',{serviceRevision,requestId});
export const readOperation=(id:string)=>request<Operation>(`/operations/${encodeURIComponent(id)}`,'GET');
export const previewMedia=(data:MediaWrite,signal:AbortSignal)=>request<PreviewRow[]>('/media/preview','POST',data,signal);
export const saveMedia=(data:MediaWrite)=>request<StorageView>('/media','PUT',data);
