import {useEffect,useState,type FormEvent} from 'react';
import {Box,Plus} from 'lucide-react';
import {Button,Modal} from '../ui';
import {addBucket,bindCredential,canEnterCredential,checkBucket,readOperation,readStorage,renameBucket,saveAccount,storeCredential,StorageUnavailable,StorageUnconfirmed,targetBlocker,unregisterBucket,validReference,
  type Access,type Account,type BindingWrite,type Bucket,type MediaWrite,type Operation,type StorageView} from '../r2-api';
import {accessLabels,changed,MediaDestinations,roleLabels} from './media-destinations';
import './storage.css';

const resultLabels:Record<Operation['status'],string>={pending:'等待处理，请稍后查询结果。',created:'已建桶，请核对登记并检查用途。',verified:'此次检查通过，请按桶查看已核验用途。',empty:'空桶可读，未验证对象。',
  disabled:'远程检查未启用，尚未核验。',denied:'权限不足，请检查账户对该桶的授权。',unknown:'远程结果待核对，请勿重复创建。',failed:'处理失败，请检查账户与桶设置。'};
const failure=(reason:unknown)=>reason instanceof Error&&!(reason instanceof TypeError||reason instanceof SyntaxError)?reason.message:'服务响应中断，请刷新核对结果，不要重复提交。';
const blankBucket={accountId:'',label:'',name:'',mode:'link' as 'link'|'create',access:'private' as Access,domain:''};
const blankAccount={label:'',providerAccount:'',id:''};
function operationLabel(operation:Operation){
  if(operation.code==='REGISTER_EXISTING')return '云端已建桶，本地登记未完成。请核对账户和桶名后选择「登记已有桶」，不要重复创建。';
  if(operation.code==='MANUAL_REVIEW')return '云端结果仍不明确，需要人工核对。请保留请求编号，不要重复创建。';
  if(operation.code==='STALE_REVISION')return '操作期间配置已更新，请刷新后核对目标。';
  if(operation.code==='CREATE_TOKEN_REQUIRED'||operation.code==='CREATE_DENIED')return '没有可用的建桶授权。可以在 Cloudflare 建桶后登记已有桶。';
  if(operation.code==='ALREADY_REGISTERED')return '该桶已登记，请刷新查看。';
  if(operation.code==='PUBLISH_DISABLED')return '发布进程未启用，未执行远程读桶。现有配置已保留。';
  if(operation.code==='CHECK_RUNNING')return '已发起只读检查，尚未收到结果。请稍后查询。';
  if(operation.code==='CHECK_DENIED')return 'R2 拒绝了只读检查，请核对该桶的读取权限。';
  if(operation.code==='SCOPE_MISMATCH')return '未找到匹配该桶的用途授权，请先核对绑定。';
  return resultLabels[operation.status]??'结果尚未确认，请核对操作记录。';
}
const purposes={bucket_create:'建桶管理',original_write:'原片写入',image_write:'图片写入',gateway_read:'图片代理只读'};

export function useStorage(active:boolean,signedIn:boolean){
  const [view,setView]=useState<StorageView>();
  const [legacy,setLegacy]=useState(false);
  const [draft,setDraft]=useState<MediaWrite|null>(null);
  const [bucket,setBucket]=useState(blankBucket),[account,setAccount]=useState(blankAccount);
  const [operation,setOperation]=useState<Operation>();
  const [busy,setBusy]=useState(false),[loading,setLoading]=useState(false);
  const [error,setError]=useState(''),[notice,setNotice]=useState('');
  const clearFeedback=()=>{setError('');setNotice('')};
  useEffect(()=>{
    if(!signedIn){setView(undefined);setDraft(null);setBucket(blankBucket);setAccount(blankAccount);setOperation(undefined);clearFeedback();return}
    if(!active)return;
    const controller=new AbortController();
    setLoading(true);setLegacy(false);clearFeedback();
    readStorage(controller.signal).then(next=>{if(!controller.signal.aborted)setView(next)})
      .catch(reason=>{if(!controller.signal.aborted){setLegacy(reason instanceof StorageUnavailable&&!view);setError(failure(reason))}})
      .finally(()=>{if(!controller.signal.aborted)setLoading(false)});
    return ()=>controller.abort();
  },[active,signedIn]);
  async function run(action:()=>Promise<StorageView|Operation>,message:string){
    if(busy||loading)return false;
    setBusy(true);clearFeedback();
    try{
      const result=await action();
      if('status' in result)setOperation(result);
      const next='status' in result?await readStorage():result;
      setView(next);
      if(!('status' in result))setNotice(message);
      return true;
    }catch(reason){setError(failure(reason));return false}finally{setBusy(false)}
  }
  return {view,legacy,draft,setDraft,account,setAccount,bucket,setBucket,operation,setOperation,run,busy:busy||loading,
    error,notice,clearFeedback,dirty:!!(draft&&view&&changed(draft,view))};
}
export type StorageState=ReturnType<typeof useStorage>;

export function StoragePage({storage,media}:{storage:StorageState;media:boolean}){
  const {view,notice,error,run,busy}=storage;
  return <div className="r2-page">
    <div className="r2-heading"><div className="actions"><a href="#/settings/buckets" aria-current={!media?'page':undefined}>R2 存储桶</a>
      <a href="#/settings/media" aria-current={media?'page':undefined}>媒体去向{storage.dirty?' · 未保存':''}</a></div>
      <Button disabled={busy} onClick={()=>void run(()=>readStorage(),'已读取最新配置。')}>{busy?'处理中…':'刷新配置'}</Button></div>
    {error&&<p role="alert">{error}</p>}{notice&&<p role="status">{notice}</p>}
    {view?.blockers.map(reason=><p key={reason} className="r2-note">{reason}</p>)}
    {view&&(media?<MediaDestinations storage={storage} view={view}/>:<Buckets storage={storage} view={view}/>)}
  </div>;
}

function Buckets({storage,view}:{storage:StorageState;view:StorageView}){
  const {account,setAccount,bucket,setBucket,operation,setOperation,busy,run,clearFeedback}=storage;
  const [dialog,setDialog]=useState<'account'|'bucket'|'binding'|'edit-bucket'|'remove-bucket'|null>(null);
  const [binding,setBinding]=useState<BindingWrite>();
  const [receipt,setReceipt]=useState<BindingWrite>();
  const [enterNew,setEnterNew]=useState(false);
  const [upgrade,setUpgrade]=useState<Bucket>();
  const [labelBucket,setLabelBucket]=useState<Bucket>();
  const [editLabel,setEditLabel]=useState('');
  const [pendingRemoval,setPendingRemoval]=useState<Bucket>();
  const [confirmRemoval,setConfirmRemoval]=useState(false);
  const [problem,setProblem]=useState('');
  const selected=view.accounts.find(item=>item.id===bucket.accountId);
  const unresolved=operation?.status==='pending'||operation?.status==='unknown'&&operation.code!=='REGISTER_EXISTING';
  function openBinding(accountId:string,purpose:BindingWrite['purpose'],bucketId?:string){
    const identity={accountId,serviceRevision:view.serviceRevision,credentialRef:''};
    if(purpose==='bucket_create')setBinding({...identity,purpose});
    else if(bucketId)setBinding({...identity,purpose,bucketId});
    else return;
    setEnterNew(false);setProblem('');clearFeedback();setDialog('binding');
  }
  function openAccount(existing?:Account){
    if(existing)setAccount({id:existing.id,providerAccount:existing.providerAccount,label:existing.label});
    else if(account.id)setAccount(blankAccount);
    clearFeedback();setProblem('');setDialog('account');
  }
  function openBucket(){
    setUpgrade(undefined);
    if(!selected)setBucket({...bucket,accountId:view.accounts[0].id,mode:'link'});
    else if(!selected.canCreate||unresolved)setBucket({...bucket,mode:'link'});
    clearFeedback();setProblem('');setDialog('bucket');
  }
  function configureGateway(item:Bucket){
    setUpgrade(item);clearFeedback();setProblem('');setDialog('bucket');
  }
  function editBucketLabel(item:Bucket){
    setLabelBucket(item);setEditLabel(item.label);clearFeedback();setProblem('');setDialog('edit-bucket');
  }
  function removeBucketRegistration(item:Bucket){
    setPendingRemoval(item);setConfirmRemoval(false);clearFeedback();setProblem('');setDialog('remove-bucket');
  }
  async function submit(event:FormEvent<HTMLFormElement>){
    event.preventDefault();setProblem('');
    const form=event.currentTarget;
    if(dialog==='edit-bucket'&&labelBucket){
      const label=editLabel.trim();
      if(!label||label.length>36)return setProblem('请输入 1–36 个字符的工作台显示名称。');
      const ok=await run(()=>renameBucket(labelBucket.id,view.serviceRevision,label),'工作台显示名称已更新。');
      if(ok){setLabelBucket(undefined);setDialog(null)}
      return;
    }
    if(dialog==='remove-bucket'&&pendingRemoval){
      if(!confirmRemoval)return setProblem('请确认只从工作台移除该桶登记。');
      const ok=await run(()=>unregisterBucket(pendingRemoval.id,view.serviceRevision,true),
        '已从工作台移除桶登记；Cloudflare 桶与对象未删除。');
      if(ok){setPendingRemoval(undefined);setConfirmRemoval(false);setDialog(null)}
      return;
    }
    if(dialog==='binding'&&binding){
      if(binding.purpose==='bucket_create'&&!new FormData(form).has('managementConsent'))return setProblem('请确认了解管理权限范围后再绑定。');
      const credentialRef=String(new FormData(form).get('reference')??'').trim();
      if(!enterNew&&!validReference(credentialRef))return setProblem('请填写预置凭据的 UUID 引用，不能填写密钥。');
      const ok=await run(async()=>{
        const next=enterNew?await storeCredential(view,binding,form):{...binding,credentialRef};
        if(enterNew){setBinding(next);setReceipt(next);setEnterNew(false)}
        return bindCredential(next);
      },'已保存用途绑定。绑定不代表核验通过，请核对授权证明和可用用途。');
      if(ok){setBinding(undefined);setDialog(null)}
      return;
    }
    if(dialog==='account'){
      if(!account.label.trim()||!/^[0-9a-f]{32}$/.test(account.providerAccount.trim()))return setProblem('请填写账户名称和 32 位小写十六进制账户 ID。');
      const ok=await run(()=>saveAccount({label:account.label.trim(),providerAccount:account.providerAccount.trim(),serviceRevision:view.serviceRevision},account.id||undefined),'账户已保存。');
      if(ok){setAccount(blankAccount);setDialog(null)}
      return;
    }
    const target=upgrade?{...upgrade,mode:'link' as const,access:'gateway' as const,domain:String(new FormData(form).get('gatewayDomain')??'')}:bucket;
    const name=target.name.trim(),domain=target.domain.trim().replace(/^https:\/\//i,'').replace(/\/$/,'').toLowerCase();
    const creating=target.mode==='create';
    if(!target.accountId||!target.label.trim()||!/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/.test(name))return setProblem('请选择账户并填写配置名称和有效桶名。');
    if(!upgrade&&view.buckets.some(item=>item.accountId===target.accountId&&item.name===name))return setProblem('该桶已登记。要共用已有私有桶，请从桶列表选择「配置图片代理」。');
    if(target.access!=='private'&&(!/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(domain)||domain.length>253))return setProblem('请填写有效的 HTTPS 图片域名，不含路径或端口。');
    if(creating&&(!selected?.canCreate||unresolved||!new FormData(form).has('confirmCreation')))return setProblem('请核对建桶授权，确认目标后再创建。');
    const requestId=crypto.randomUUID();
    const ok=await run(async()=>{
      try{
        return await addBucket({serviceRevision:view.serviceRevision,requestId,name,label:target.label.trim(),accountId:target.accountId,
          mode:target.mode,access:target.access,...(target.access==='private'?{}:{domain})});
      }catch(reason){
        if(creating&&(reason instanceof TypeError||reason instanceof SyntaxError||reason instanceof StorageUnconfirmed)){
          setOperation({requestId,status:'unknown',code:''});
          setBucket({...bucket,mode:'link'});setDialog(null);
        }
        throw reason;
      }
    },'已登记，请核验后在媒体去向中选用。');
    if(ok){if(!upgrade)setBucket(blankBucket);setUpgrade(undefined);setDialog(null)}
  }
  return <>
    {receipt&&<div className="r2-heading r2-note">
      <div><strong>已登记凭据 · {purposes[receipt.purpose]}</strong>
        <p>{view.accounts.find(owner=>owner.id===receipt.accountId)?.label} {view.buckets.find(item=>item.id===receipt.bucketId)?.name}</p>
        <p>引用编号：<code>{receipt.credentialRef}</code></p>
        <small>此编号用于核对授权证明，不是密钥。请以账户和桶下的实际授权状态为准。</small></div>
      <Button onClick={()=>setReceipt(undefined)}>收起</Button>
    </div>}
    <div className="r2-heading"><h2>R2 账户 · {view.accounts.length}</h2><Button disabled={busy} onClick={()=>openAccount()}><Plus size={16}/>添加账户</Button></div>
    <section className="r2-panel">
      {!view.accounts.length&&<p className="r2-line">先添加账户，同一账户的多个存储桶可共用一份连接配置。</p>}
      {view.accounts.map(item=><div key={item.id} className="r2-line r2-heading"><div><strong>{item.label}</strong><p><code>{item.providerAccount}</code></p></div>
        <div className="actions"><span className="r2-tag">{item.canCreate?'可代建新桶':item.managementConfigured?'建桶授权待核验':'可登记已有桶'}</span>
          <Button disabled={busy} onClick={()=>openAccount(item)}>编辑账户</Button></div>
        <details className="r2-account-advanced"><summary>高级操作 · 新建 R2 桶（可选）</summary>
          <p>只有希望工作台代建新桶时才需要建桶授权；登记已有桶无需授权。</p>
          <Button disabled={busy} onClick={()=>openBinding(item.id,'bucket_create')}>{item.managementConfigured?'管理建桶授权':'设置建桶授权'}</Button>
        </details></div>)}
    </section>
    <div className="r2-heading"><h2>存储桶 · {view.buckets.length}</h2><Button variant="primary" disabled={busy||!view.accounts.length} onClick={openBucket}><Plus size={16}/>登记已有桶</Button></div>
    {operation&&<div role="status" className="r2-heading r2-note"><span>最近操作：{operationLabel(operation)} {unresolved&&<code>{operation.requestId}</code>}</span>
      {unresolved&&<Button disabled={busy} onClick={()=>void run(()=>readOperation(operation.requestId),'')}>查询结果</Button>}</div>}
    <section className="r2-panel">
      {!view.buckets.length&&<p className="r2-line">暂无存储桶。先在 Cloudflare 创建桶，再登记到工作台；如需工作台代建，请使用账户下的高级操作。</p>}
      {view.buckets.map(item=><div key={item.id} className="r2-line r2-bucket-card">
        <div className="r2-heading"><div><h3><Box size={17}/>{item.label} <code>{item.name}</code></h3>
          <p>{view.accounts.find(owner=>owner.id===item.accountId)?.label} · {accessLabels[item.access]} · 已核验：{item.readyFor.filter(role=>!targetBlocker(item,role)).map(role=>roleLabels[role]).join('、')||'暂无'}</p>
          {item.access==='gateway'&&(!item.gatewayReadConfigured||!item.domain||!item.gatewayReady)&&<p className="r2-note">{targetBlocker(item,'cover')}。同桶图片暂不可用，可改用站点或独立图片桶。</p>}
          {item.domain&&<code>https://{item.domain}</code>}</div></div>
         <div className="actions">{item.uses.length?item.uses.map(role=><span key={role} className="r2-tag">{roleLabels[role]}</span>):<small>未分配</small>}
          <Button disabled={busy} onClick={()=>editBucketLabel(item)}>编辑名称</Button>
          <Button disabled={busy} onClick={()=>removeBucketRegistration(item)}>移除登记</Button>
          {item.access==='private'&&<Button disabled={busy} onClick={()=>configureGateway(item)}>配置图片代理</Button>}
          <Button disabled={busy||unresolved} onClick={()=>void run(()=>checkBucket(item.id,view.serviceRevision,crypto.randomUUID()),'')}>只读检查</Button></div>
        <details className="r2-bindings"><summary>用途授权 · {item.access==='gateway'?(item.gatewayReadConfigured&&item.domain&&item.gatewayReady?'图片代理已就绪':'图片代理未就绪'):'按桶分配'}</summary>
          <p>绑定后还需匹配有效授权证明。只读检查只核对读取能力，不代表写入或图片展示已验证。</p>
          <div className="actions">
            {item.access!=='public'&&<Button disabled={busy} onClick={()=>openBinding(item.accountId,'original_write',item.id)}>原片写入 · {item.originalWrite?'授权有效':'待授权或核验'}</Button>}
            {item.access!=='private'&&<Button disabled={busy} onClick={()=>openBinding(item.accountId,'image_write',item.id)}>图片写入 · {item.imageWrite?'授权有效':'待授权或核验'}</Button>}
            {item.access==='gateway'&&<Button disabled={busy} onClick={()=>openBinding(item.accountId,'gateway_read',item.id)}>代理只读 · {item.gatewayReadConfigured?'授权有效':'待授权或核验'}</Button>}
          </div>
        </details>
      </div>)}
    </section>
    <p className="r2-note">同一账户下每个桶只登记一次。视频和图片需要同桶时，请使用带图片代理的私有桶，并在<a href="#/settings/media">媒体去向</a>中选择该桶。</p>
    <Modal open={!!dialog} onOpenChange={open=>{if(!open&&!busy)setDialog(null)}} label={dialog==='binding'?'绑定用途授权':dialog==='account'?(account.id?'编辑 R2 账户':'添加 R2 账户'):dialog==='edit-bucket'?'编辑桶显示名称':dialog==='remove-bucket'?'移除工作台登记':upgrade?'配置图片代理':'添加存储桶'}
      description={dialog==='binding'?'只为当前账户和用途绑定凭据。凭据引用是服务端登记的 UUID，不是密钥。':dialog==='account'?'账户 ID 保存后不可更改。登记账户不会授予建桶或对象读写权限。':dialog==='edit-bucket'?'仅修改工作台显示名称，不改 Cloudflare 桶、对象或访问范围。':dialog==='remove-bucket'?'仅取消该桶在工作台的登记，不调用 Cloudflare 删除接口，也不删除桶或对象。当前默认媒体去向引用该桶时，服务端会阻止移除。':upgrade?'原片保持私有，图片使用独立代理。':'登记已有桶只保存配置；选择新建时会在所选账户创建桶，且不会自动公开访问。'}>
      <form className="route-form" autoComplete="off" onSubmit={submit} noValidate>
        <fieldset disabled={busy} className="route-form r2-form">
          {dialog==='binding'&&binding?<> 
            <strong>{view.accounts.find(item=>item.id===binding.accountId)?.label} / {binding.bucketId&&view.buckets.find(item=>item.id===binding.bucketId)?.name} {purposes[binding.purpose]}</strong>
            {binding.purpose==='bucket_create'&&<p>可选。Cloudflare 的 Workers R2 Storage Write 权限还允许删除桶和读写对象。工作台不提供删除操作；只登记已有桶时无需绑定。</p>}
            {binding.purpose==='gateway_read'&&<p>必须使用仅限当前桶的独立 Object Read Only 凭据，不可复用上传密钥。该凭据可读取整桶，包括视频原片。图片代理只对外展示已登记且通过归属校验的图片，原片仍需授权下载。</p>}
            {canEnterCredential(view)?<label>绑定方式<select value={enterNew?'new':'reference'} onChange={event=>{setEnterNew(event.target.value==='new');setProblem('');clearFeedback()}}>
              <option value="reference">使用已有凭据引用</option><option value="new">通过 HTTPS 录入新凭据</option>
            </select></label>:<small>当前仅支持绑定已有引用。新凭据录入需要 HTTPS 和服务端明确启用。</small>}
            {enterNew&&canEnterCredential(view)?<>
              {binding.purpose==='bucket_create'?<label>Cloudflare 管理 API Token<input data-r2-secret name="token" type="password" autoComplete="new-password"/></label>:<>
                <label>Access Key ID<input data-r2-secret name="keyId" type="password" autoComplete="new-password"/></label>
                <label>Secret Access Key<input data-r2-secret name="secretKey" type="password" autoComplete="new-password"/></label>
              </>}
              <small>提交后清空输入框。请勿将凭据发送到聊天或粘贴到引用栏。</small>
            </>:<>
              {binding.credentialRef&&<p role="status">凭据已登记。若绑定失败，请核对引用后重试绑定，无需重新提交密钥。</p>}
              <label>凭据引用 ID<input key={binding.credentialRef} defaultValue={binding.credentialRef} name="reference" maxLength={36}/></label>
            </>}
            {binding.purpose==='bucket_create'&&<label><span><input type="checkbox" name="managementConsent"/> 我了解此管理权限范围，确认仅为当前账户启用建桶授权。</span></label>}
          </>:dialog==='edit-bucket'&&labelBucket? <>
            <strong>{labelBucket.name}</strong>
            <label>工作台显示名称<input value={editLabel} maxLength={36} onChange={event=>setEditLabel(event.target.value)}/></label>
            <small>仅修改工作台显示名称；Cloudflare 桶名、访问方式和对象不变。</small>
          </>:dialog==='remove-bucket'&&pendingRemoval? <>
            <strong>{pendingRemoval.label} · {pendingRemoval.name}</strong>
            <p>不会调用 Cloudflare 删除接口，也不会删除桶或其中对象。历史发布记录与目标引用会保留。</p>
            {pendingRemoval.uses.length>0&&<p role="alert">当前默认媒体去向仍引用：{pendingRemoval.uses.map(role=>roleLabels[role]).join('、')}。先在“媒体去向”改选并保存后才能移除登记。</p>}
            <label><span><input type="checkbox" checked={confirmRemoval} onChange={event=>setConfirmRemoval(event.target.checked)}/> 我确认只从工作台取消该桶的登记</span></label>
          </>:dialog==='account'?<>
            <label>账户名称<input value={account.label} maxLength={36} onChange={event=>setAccount({...account,label:event.target.value})}/></label>
            <label>Cloudflare 账户 ID<input value={account.providerAccount} readOnly={!!account.id} onChange={event=>setAccount({...account,providerAccount:event.target.value})}/></label>
          </>:upgrade?<>
            <strong>{view.accounts.find(item=>item.id===upgrade.accountId)?.label} / {upgrade.name}</strong>
            <label>专用图片代理域名<input name="gatewayDomain" maxLength={262}/></label>
            <p>继续使用原有私有桶，不会公开整桶或移动原片。保存后请绑定专用只读凭据和图片写入授权，核验域名及 TLS 后再分配图片。</p>
          </>:<>
            <label>R2 账户<select value={bucket.accountId} onChange={event=>setBucket({...bucket,accountId:event.target.value,mode:'link'})}>
              {view.accounts.map(item=><option key={item.id} value={item.id}>{item.label} · {item.providerAccount.slice(-6)}</option>)}
            </select></label>
            <label>操作方式<select value={bucket.mode} onChange={event=>setBucket({...bucket,mode:event.target.value==='create'?'create':'link'})}>
              <option value="link">登记已有桶</option>{selected?.canCreate&&<option value="create" disabled={unresolved}>工作台代建新桶</option>}</select>
              {bucket.mode==='link'&&<small>已在 Cloudflare 创建的桶可直接登记。此操作不会修改桶。</small>}{!selected?.canCreate&&<small>如需新建，请先在 Cloudflare 创建桶，再登记到工作台。</small>}</label>
            <label>配置名称<input maxLength={36} value={bucket.label} onChange={event=>setBucket({...bucket,label:event.target.value})}/></label>
            <label>桶名<input maxLength={63} value={bucket.name} onChange={event=>setBucket({...bucket,name:event.target.value})}/><small>3–63 位小写字母、数字或连字符，首尾不能为连字符。</small></label>
            <label>访问方式<select value={bucket.access} onChange={event=>setBucket({...bucket,access:event.target.value as Access})}>
              {Object.entries(accessLabels).map(([value,label])=><option key={value} value={value}>{label}</option>)}
            </select></label>
            {bucket.access!=='private'&&<label>{bucket.access==='gateway'?'图片代理域名':'公开图片域名'}<input value={bucket.domain} onChange={event=>setBucket({...bucket,domain:event.target.value})}/>
              <small>{bucket.access==='gateway'?'保持整桶私有。请将专用域名指向图片代理，不要绑定到桶；独立只读凭据、域名和 TLS 核验完成后才能选用图片。':'公开桶只能存放图片，不能存放原片。'}</small></label>}
            {bucket.mode==='create'&&<label key={JSON.stringify(bucket)}><span><input name="confirmCreation" type="checkbox"/> 确认在 {selected?.label} 创建 {bucket.name||'上述存储桶'}</span></label>}
          </>}
          {(problem||storage.error)&&<p role="alert">{problem||storage.error}</p>}
          <div className="actions"><Button type="button" onClick={()=>setDialog(null)}>取消</Button>
            <Button type="submit" variant="primary" disabled={dialog==='remove-bucket'&&!!pendingRemoval?.uses.length}>{dialog==='binding'?(enterNew?'录入并绑定':'绑定授权'):dialog==='account'?'保存账户':dialog==='edit-bucket'?'保存显示名称':dialog==='remove-bucket'?'移除登记':upgrade?'保存代理配置':bucket.mode==='create'?'确认创建':'登记已有桶'}</Button></div>
        </fieldset>
      </form>
    </Modal>
  </>;
}
