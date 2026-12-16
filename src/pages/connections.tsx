import {useState,useEffect} from 'react';
import {Copy} from 'lucide-react';
import {checkConnection,readConnections,saveConnections,type ServiceStatus} from '../connection-settings';
import {Button} from '../ui';
import {TelegramApplicationSettings} from '../telegram-application-settings';
import {TelegramBotSettings} from '../telegram-bot-settings';

const sections:[string,string,Record<string,string>][]=[
  ['site','憋佬仔网站 API',{site_base_url:'HTTPS 站点源地址'}],
  ['bunny','Bunny Stream',{bunny_library:'Video library ID（正整数）'}],
  ['original','R2 私有原片',{r2_account:'账户 ID',r2_key_id:'Access Key ID',r2_secret_key:'Secret Access Key',r2_download_bucket:'私有下载桶'}],
  ['image','R2 公开图片（可选）',{r2_image_bucket:'独立公开桶',r2_image_domain:'HTTPS 展示域名'}]
];
const pairFields:Record<string,[string,string]>={
  site:['site_metadata_token','site_script_token'],
  bunny:['bunny_directory_access_key','bunny_access_key']
};
const labels:Record<string,string>={
  pending:'已交给发布进程，稍后刷新连接状态查看结果。',disabled:'本地格式通过。发布未启用，未远程读桶。需由管理员核对队列并启用发布进程。',
  offline:'发布已启用但无有效心跳。请检查 publish 服务后重试。',stale:'发布进程尚未加载本次保存，稍后重试。',
  mismatch:'发布进程的 R2 目标与当前配置不一致，请核对账户和桶。',worker_keys:'发布进程缺少 R2 凭据，请核对部署配置。',
  unused:'未使用公开图桶，无需检查。',bucket:'请保存有效的桶名。',domain:'请保存公开图片的 HTTPS 展示域名。',same_bucket:'公开图片与私有原片必须使用不同的桶。',
  account:'请先在 R2 私有原片中保存 32 位小写十六进制账户 ID。',r2_keys:'请在 R2 私有原片中补齐 Access Key ID 和 Secret Access Key。',
  site_url:'请保存 HTTPS 站点源地址，不含路径。',library:'请保存数字视频库 ID。',directory_key:'操作密钥未登记，请填写憋佬仔站点操作令牌或 Bunny 视频库 API key。',
  key_unavailable:'工作台无法解密已保存的目录凭据，请核对配置密钥版本。',auth:'上游返回 HTTP 401，凭据未获接受，请核对当前服务的凭据是否有效。',
  site_scope:'HTTP 403，站点提示当前有效权限不足。请核对已创建密钥的实际权限，读取目录需要 script.publish 或 metadata.write 任一项。',
  site_operator:'HTTP 403，站点提示操作员不可用、绑定异常或权限不足，请管理员核对密钥绑定的账号。',
  site_grant_changed:'HTTP 403，检查期间站点授权发生变化。请确认最新授权后重新检查。',
  site_html:'HTTP 403，目录接口返回了网页。请管理员按检查时间核对站点与代理日志，暂无法确定拒绝来源。',
  not_found:'未找到目标，请核对服务地址、库或桶。',limited:'服务限流，请稍后重试。',network:'网络、TLS 连接失败或超时，请检查网络。',
  response:'服务响应异常，请核对接口和返回格式。',failed:'未能完成读取，请核对服务运行状态。',empty:'桶可读，暂无对象可核验，未验证写入。'
};

function refusedRead(name:string){
  if(name==='site')return 'HTTP 403，目录请求被拒绝，来源未确定。请按检查时间核对站点与代理日志，暂时无需重建操作令牌。';
  if(name==='bunny')return 'HTTP 403，Bunny 视频库目录请求被拒绝。请核对视频库 ID 和该库 API key 的读取权限。';
  return 'HTTP 403，R2 读桶或读取对象信息被拒绝。请核对账户、目标桶和读取权限。';
}

type R2Draft={bucket:string;account?:string;credentials?:boolean;domain?:string};
const dnsLabel=/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
function imageHost(input:string){
  const host=input.trim().replace(/^https:\/\//,'').replace(/\/$/,'').toLowerCase();
  if(!host||/[\s/:@?#%\\]/.test(host))return '';
  try{
    const ascii=/[^\x00-\x7f]/.test(host)?new URL(`https://${host}`).hostname:host;
    return ascii.length<=253&&ascii.includes('.')&&!/\.\d+$/.test(ascii)&&ascii.split('.').every(part=>dnsLabel.test(part))?ascii:'';
  }catch{return ''}
}
function r2State(saved:ServiceStatus['values'],original?:R2Draft,image?:R2Draft){
  const download=saved.r2_download_bucket.trim(),pictures=saved.r2_image_bucket.trim();
  const privateBucket=original?.bucket??download,publicBucket=image?.bucket??pictures;
  const domain=image?.domain??saved.r2_image_domain.trim();
  const accountChanged=original?.account!==undefined&&original.account!==saved.r2_account.trim();
  const shared=[accountChanged&&'账户 ID',original?.credentials&&'密钥'].filter(Boolean).join('和');
  const same=!!publicBucket&&privateBucket===publicBucket;
  const invalidBucket=(value:string)=>value&&(value.length<3||!dnsLabel.test(value));
  const bucketHint='桶名需为 3–63 位小写字母、数字或连字符，首尾不能是连字符。';
  const originalError=privateBucket&&privateBucket===pictures?'私有桶与已保存的公开桶同名，请使用不同的桶。':invalidBucket(privateBucket)?bucketHint:'';
  const imageErrors=[
    same?labels.same_bucket:publicBucket&&publicBucket===download?'公开桶与已保存的私有桶同名，请先保存不同的私有桶或更换公开桶。':'',
    invalidBucket(publicBucket)?bucketHint:'',
    domain&&!imageHost(domain)?'展示域名请填纯主机名，可带 https://，不能含路径、端口、查询或片段。':''
  ].filter(Boolean).join(' ');
  const missing=domain&&!publicBucket?'请填写独立公开桶。':publicBucket&&!domain?'请填写公开图片的 HTTPS 展示域名。':'';
  return {
    original:{dirty:!!shared||privateBucket!==download,error:originalError,dependency:''},
    image:{dirty:publicBucket!==pictures||(imageHost(domain)||domain)!==(imageHost(saved.r2_image_domain)||saved.r2_image_domain.trim()),error:imageErrors,
      dependency:[missing,shared&&`共用的 R2 ${shared}有未保存的修改，请先在「R2 私有原片」保存或撤销。`].filter(Boolean).join(' ')}
  };
}

function ConnectionForm({section,data,busy,dirty,mark,save,check,validation,dependency}:{
  section:typeof sections[number];data:ServiceStatus;busy:boolean;dirty:boolean;mark:(dirty:boolean,draft?:R2Draft)=>void;
  validation?:string;dependency?:string;
  save:(values:Record<string,string>,clear:string[],replace:boolean)=>void;check:()=>void;
}){
  const [name,title,fields]=section,pair=name==='site'||name==='bunny',keys=Object.keys(fields);
  if(name==='site'||name==='bunny')keys.push(...pairFields[name]);
  const [target,first,second]=keys;
  const [problem,setProblem]=useState('');
  const [submitted,setSubmitted]=useState(false);
  const sharedKey=name+'_api_key',sharedLabel=name==='site'?'站点操作令牌':'视频库 API key';
  const status=data.checks[name];
  const diagnostic=data.diagnostics?.[name];
  const [copyNotice,setCopyNotice]=useState('');
  useEffect(()=>setCopyNotice(''),[diagnostic?.id]);
  const isSite403=name==='site'&&(status==='forbidden'||status?.startsWith('site_'));
  async function copyDiagnostic(){
    if(!diagnostic)return;
    const summary=`只读检查 HTTP 403\n诊断号: ${diagnostic.id}\n时间: ${diagnostic.time}\n步骤: ${diagnostic.step}\n原因: ${diagnostic.reason}`;
    try{await navigator.clipboard.writeText(summary);setCopyNotice('诊断摘要已复制。')}
    catch{setCopyNotice('复制失败，请手动选择诊断号和摘要。')}
  }
  const result=status==='readable'?(pair?'目录读取成功，未验证写入或发布。':name==='original'?'已读取桶和对象信息，未验证写入。':'已读取桶和对象信息，未验证写入或展示域名。'):
    status==='forbidden'?refusedRead(name):labels[status];
  return <form className="route-form" autoComplete="off" onChange={event=>{
    setProblem('');
    if(pair){mark(true);return}
    const inputs=new FormData(event.currentTarget),text=(key:string)=>String(inputs.get(key)??'').trim();
    mark(true,name==='image'?{bucket:text('r2_image_bucket'),domain:text('r2_image_domain')}:{
      bucket:text('r2_download_bucket'),account:text('r2_account'),
      credentials:submitted||[first,second].some(key=>!!inputs.get(key)||inputs.has('clear-'+key))
    });
  }} onSubmit={event=>{
    event.preventDefault();
    if(validation)return;
    const form=event.currentTarget,inputs=new FormData(form),values:Record<string,string>={},clear:string[]=[];
    for(const key of pair?[target,sharedKey]:keys){
      const value=String(inputs.get(key)??'');
      if(inputs.has('clear-'+key)){
        if(value){setProblem('清除和更换不能同时选择。');return}
        if(key===sharedKey)clear.push(first,second);else clear.push(key);
      }else values[key]=value;
    }
    const hasSecret=Object.entries(values).some(([key,value])=>value&&(key===sharedKey||key in data.configured));
    if(submitted&&!hasSecret){setProblem('请重新输入密钥，或撤销本次修改后刷新。');return}
    setSubmitted(hasSecret);
    for(const key of [...keys,sharedKey]){
      const input=form.elements.namedItem(key);
      if((key===sharedKey||key in data.configured)&&input instanceof HTMLInputElement)input.value='';
    }
    save(values,clear,pair&&!!values[sharedKey]);
  }}>
    <fieldset disabled={busy||!data.writable} className="connection-fields"><legend>{title}</legend>
      {pair&&<>
          <small>{name==='site'?'一把站点操作令牌用于目录读取和发布。读取目录需获准的 script.publish 或 metadata.write；创建元数据才需要 metadata.write。':'同一把视频库 API key 用于读取目录及上传视频。代码对目录接口和上传客户端使用同一密钥；Pull Zone 是分发地址，无需填写。'}</small>
          <small>凭据状态：{data.configured[first]||data.configured[second]?'已保存':'未登记'}。只表示工作台已保存，不代表上游已接受。</small>
          <small>输入一次后，工作台会分别加密保存到兼容的目录和发布/上传配置；留空保留已存凭据。</small>
      </>}
      {name==='original'&&<small>私有原片无需公开域名。账户和密钥与公开图片共用。</small>}
      {name==='image'&&<small>沿用私有原片的 R2 账户和密钥。使用站点图片时两项可留空。发布关闭时仅核对本地配置，不远程读桶。</small>}
      {Object.entries(fields).map(([key,label])=>key in data.configured?(pair?null:<div key={key}>
        <label>{label} · {data.configured[key]?'已配置':'未登记'}<input type="password" autoComplete="new-password" name={key} placeholder="留空保留"/></label>
        {data.configured[key]&&<label className="connection-clear"><input type="checkbox" name={'clear-'+key}/> 清除{label}</label>}
      </div>):<label key={key}>{label}<input name={key} defaultValue={data.values[key]} inputMode={key==='bunny_library'?'numeric':undefined}/></label>)}
      {pair&&<div>
        <label>{sharedLabel}<input type="password" autoComplete="new-password" name={sharedKey} placeholder="留空保留"/></label>
        {[first,second].some(key=>data.configured[key])&&<label className="connection-clear"><input type="checkbox" name={'clear-'+sharedKey}/>清除已保存的令牌/密钥</label>}
      </div>}
    </fieldset>
    {problem&&<p role="alert">{problem}</p>}
    {validation&&<p role="alert">{validation}</p>}
    {dependency&&<p role="status">{dependency}</p>}
    <div className="connection-actions">
      <Button type="submit" variant="primary" disabled={busy||!!validation||!data.writable} aria-label={`保存${title}设置`}>保存</Button>
      <Button type="button" disabled={busy||dirty||!!validation||!!dependency||!data.writable} aria-label={`只读检查${title}连接`} onClick={check}>只读检查</Button>
      {dirty&&<Button type="button" disabled={busy} onClick={()=>mark(false)}>撤销修改</Button>}
      <small role="status">{busy?'处理中…':submitted?'密钥输入已清空，请核对保存结果后重新填写。':dirty?'本区有未保存的修改，请先保存或撤销。':validation||dependency?'未检查当前配置。':result??'尚未检查'}</small>
      {isSite403&&diagnostic&&<div className="connection-diagnostic">
        <p>诊断号 {diagnostic.id} · {diagnostic.time} · {diagnostic.step==='upstream_http'?'上游 HTTP 响应':diagnostic.step}</p>
        <p>{diagnostic.reason==='known_site_scope_error'?'站点返回已知权限范围错误。':diagnostic.reason==='known_site_operator_error'?'站点返回已知操作员授权错误。':diagnostic.reason==='known_site_grant_changed_error'?'站点返回已知授权变更错误。':diagnostic.reason==='explicit_challenge_header'?'上游明确标记为挑战响应；具体拦截来源未确定。':diagnostic.reason==='html_response_source_unknown'?'收到 HTML 响应，拒绝来源未确定。':'拒绝来源未确定。'}</p>
        <Button type="button" className="small" onClick={()=>void copyDiagnostic()}><Copy size={14}/>复制诊断摘要</Button>
        {copyNotice&&<span role="status">{copyNotice}</span>}
      </div>}
    </div>
  </form>;
}
export function TelegramConnectionsPage(){
  return <div className="route-form service-connections-page">
    <div className="actions"><a href="#/telegram/accounts">账号登录与原片通道</a><a href="#/settings/operations">运行状态</a></div>
    <TelegramApplicationSettings/>
    <TelegramBotSettings/>
  </div>;
}

export function ConnectionsPage({service}:{service:'site'|'bunny'|'r2'}){
  const visible=sections.filter(([name])=>service==='r2'?name==='original'||name==='image':name===service);
  const [data,setData]=useState<ServiceStatus>(),[busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const [dirty,setDirty]=useState<Record<string,boolean>>({}),[versions,setVersions]=useState<Record<string,number>>({});
  const [drafts,setDrafts]=useState<Record<string,R2Draft|undefined>>({});
  const r2=data&&r2State(data.values,drafts.original,drafts.image);
  function clearDiagnostic(name:string){
    setData(previous=>{
      if(!previous?.diagnostics?.[name])return previous;
      const diagnostics={...previous.diagnostics};delete diagnostics[name];
      return {...previous,diagnostics};
    });
  }
  function mark(name:string,value:boolean,draft?:R2Draft){
    setNotice('');
    clearDiagnostic(name);
    if(name==='original'||name==='image')setDrafts(prev=>({...prev,[name]:draft}));
    else setDirty(prev=>({...prev,[name]:value}));
    if(!value)setVersions(prev=>({...prev,[name]:(prev[name]??0)+1}));
  }
  async function run(fn:()=>Promise<ServiceStatus>,success=''){
    setBusy(true);setError('');setNotice('');
    try{
      const next=await fn();
      if(fn===readConnections){
        setDrafts({});setDirty({});
        setVersions(prev=>Object.fromEntries(sections.map(([name])=>[name,(prev[name]??0)+1])));
      }
      setData(next);setNotice(success);
    }catch(e){setError(e instanceof TypeError?'连接中断，请刷新确认保存结果。':(e as Error).message)}finally{setBusy(false)}
  }
  useEffect(()=>{void run(readConnections)},[]);
  return <div className="route-form service-connections-page">
    {service==='r2'&&<p role="status">当前 API 仅支持原有单账户连接，尚未提供多桶管理。</p>}
    <div className="actions">
      <Button disabled={busy||r2?.original.dirty||r2?.image.dirty||Object.values(dirty).some(Boolean)} onClick={()=>void run(readConnections)}>刷新连接状态</Button>
      {service==='r2'?<a href="#/settings/media">媒体去向</a>:<a href="#/settings/buckets">R2 存储桶</a>}
      {service==='site'&&<><a href="#/settings/stream">Bunny Stream</a><a href="#/settings/telegram">Telegram 与 Bot</a></>}
      <a href="#/settings/operations">运行状态</a>
    </div>
    {error&&<p role="alert">{error}</p>}{notice&&<p role="status">{notice}</p>}
    {data&&!data.writable&&<p role="alert">独立服务配置密钥未就绪，请先配置 WVB_SERVICE_CONFIG_KEYS。</p>}
    <p>密钥留空保留原值。更换{service==='site'?'站点':service==='bunny'?'视频库':'R2 账户'}会清除对应旧凭据。只读检查使用已保存的配置。</p>
    {data&&<div className="connection-grid">{visible.map(section=>{
      const [name,title]=section;
      const state=name==='original'||name==='image'?r2?.[name]:undefined;
      return <ConnectionForm key={name+':'+(versions[name]??0)} section={section} data={data} busy={busy}
        dirty={state?.dirty??dirty[name]} validation={state?.error} dependency={state?.dependency} mark={(value,draft)=>mark(name,value,draft)}
        save={(values,clear,replace)=>void run(async()=>{
          const saved=await saveConnections(data.revision,values,clear,replace?[name]:[]);
          if(saved.revision!==data.revision+1)throw Error('保存结果的修订号不符，请刷新核对。');
          mark(name,false);return saved;
        },`${title} 已保存，请重新检查。`)} check={()=>{
          clearDiagnostic(name);
          void run(()=>checkConnection(name,data.revision));
        }}/>;
    })}</div>}
  </div>;
}
