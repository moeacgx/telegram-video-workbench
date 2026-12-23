import {useEffect,useRef,useState} from 'react';
import {RefreshCw,Trash2} from 'lucide-react';
import {TelegramLogin} from '../telegram-login';
import {TelegramSettings} from '../telegram-settings';
import {readAccounts,removeAccount,type TelegramAccount} from '../telegram-accounts-api';
import {Button,Modal} from '../ui';
import {accountLabel} from '../telegram-intake-api';
import {writeRoute} from '../app-routes';
import './telegram-source-browser.css';

const sessionLabels={unverified:'已保存，连接未核验',authorized:'最近验证可用',invalid:'会话已失效'};
export function TelegramAccountsPage({onAccountsChanged=()=>{}}:{onAccountsChanged?:()=>void}){
  const [rows,setRows]=useState<TelegramAccount[]|null>(null),[revision,setRevision]=useState(0);
  const [loading,setLoading]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const [target,setTarget]=useState<TelegramAccount|null>(null),[detach,setDetach]=useState(false),[stopQueued,setStopQueued]=useState(false);
  const [removing,setRemoving]=useState(false),[removeError,setRemoveError]=useState('');
  const query=new URLSearchParams(location.hash.split('?')[1]);
  const [initialAutoOpen]=useState(query.get('login')==='1');
  const [secondary,setSecondary]=useState(query.get('settings')==='original');
  const readRequest=useRef<AbortController|null>(null),mutation=useRef<AbortController|null>(null);
  useEffect(()=>{
    const controller=new AbortController();readRequest.current=controller;setLoading(true);setError('');
    readAccounts(controller.signal).then(value=>{if(!controller.signal.aborted)setRows(value.accounts)})
      .catch(e=>{if(!controller.signal.aborted)setError(e instanceof Error?e.message:'账号列表读取失败。')})
      .finally(()=>{if(!controller.signal.aborted)setLoading(false)});
    return()=>controller.abort();
  },[revision]);
  useEffect(()=>()=>mutation.current?.abort(),[]);
  function refresh(){readRequest.current?.abort();setRevision(n=>n+1)}
  function begin(row:TelegramAccount){setTarget(row);setDetach(false);setStopQueued(false);setRemoveError('')}
  async function remove(){
    if(!target||removing)return;
    readRequest.current?.abort();const controller=new AbortController();mutation.current=controller;
    setRemoving(true);setRemoveError('');setNotice('');
    try{
      await removeAccount(target,detach,stopQueued,controller.signal);
      if(controller.signal.aborted)return;
      setRows(old=>old?.filter(row=>row.account!==target.account)??null);setTarget(null);
      setNotice('已移除此账号的本地登录和资料，已确认的绑定已解除。Telegram 账号、消息和已入库素材保持不变。');
      onAccountsChanged();refresh();
    }catch(e){if(!controller.signal.aborted)setRemoveError(e instanceof TypeError?'请求中断，结果尚未确认。请重读列表确认后再操作。':(e as Error).message)}
    finally{if(!controller.signal.aborted){setRemoving(false);mutation.current=null;setLoading(false)}}
  }
  const linked=!!target&&(target.sources.length>0||target.defaultAccount);
  const queued=target?.jobs.filter(job=>!job.active).length??0;
  const deferred=target?.deferred??0;
  const pending=queued+deferred;
  return <div className="route-form telegram-accounts-page">
    <div className="telegram-accounts-toolbar"><h2>Telegram 账号</h2><div className="telegram-form-actions">
      <TelegramLogin key={revision} autoOpen={revision===0&&initialAutoOpen} onSignedIn={()=>{onAccountsChanged();refresh()}}/>
      <Button className="icon" aria-label="刷新账号列表" title="刷新账号列表" disabled={loading||removing} onClick={refresh}><RefreshCw size={16} aria-hidden="true"/></Button>
    </div></div>
    {error&&<p role="alert">{error} <Button disabled={loading} onClick={refresh}>重新读取</Button></p>}
    {notice&&<p role="status">{notice}</p>}
    <section aria-label="已保存的个人账号" aria-busy={loading} className="telegram-accounts-list">
      {!rows?<p role="status">{loading?'正在读取账号…':'尚未读到账号列表。'}</p>:!rows.length?<p className="telegram-accounts-empty">尚无已保存账号，点击上方「登录 Telegram 账号」添加。</p>:
        <table className="telegram-accounts-table"><caption>本地账号及关联状态</caption><thead><tr>
          <th scope="col">手机号</th><th scope="col" className="telegram-account-name">昵称</th><th scope="col">会话状态</th><th scope="col">已绑来源</th><th scope="col">操作</th>
        </tr></thead><tbody>{rows.map(row=><tr key={row.account}>
          <td><span>{row.phone??`账号 ${row.account.slice(5)}`}</span><small className="telegram-account-mobile-name">{row.displayName??(row.username?'@'+row.username:'昵称未读到')}</small></td>
          <td className="telegram-account-name">{row.displayName??(row.username?'@'+row.username:'未读到')}</td>
          <td><span className={`telegram-session-state ${row.sessionStatus}`}>{sessionLabels[row.sessionStatus]}</span>
            {row.checkedAt&&<small>{new Date(row.checkedAt).toLocaleString()}</small>}
            {row.defaultAccount&&<small>中转默认读取用户</small>}{row.selectedChannel&&<small>原片指定用户</small>}
          </td>
          <td className="telegram-account-bindings">{error?<span>绑定读取失败</span>:loading?<span>正在读取绑定…</span>:<AccountBindings row={row}/>}
            {!!row.jobs.length&&<a href="#/tasks">{row.jobs.length} 项未完成任务</a>}</td>
          <td><Button className="telegram-account-delete" aria-label={`删除 ${row.phone??row.displayName??'账号 '+row.account.slice(5)} 的本地登录`} title="移除本地登录和资料" disabled={removing||loading||!!error} onClick={()=>begin(row)}><Trash2 size={14} aria-hidden="true"/>删除</Button></td>
        </tr>)}</tbody></table>}
    </section>
    {!!rows?.length&&<small>会话状态来自最近一次实际验证；当前连接和来源权限在使用时核验。</small>}
    <details className="telegram-accounts-secondary" open={secondary} onToggle={e=>setSecondary(e.currentTarget.open)}>
      <summary>原片通道与权限</summary>{secondary&&<TelegramSettings key={revision} onSaved={()=>{setNotice('原片通道已保存，正在重读账号关联。');refresh()}}/>}
    </details>
    <Modal className="telegram-account-remove-dialog" label="移除本地账号" description="仅从此工作台移除个人账号的本地登录与资料。"
      open={!!target} onOpenChange={open=>{if(!open&&!removing)setTarget(null)}}>
      {target&&<div className="route-form">
        <p>{target.phone??`账号 ${target.account.slice(5)}`}{target.displayName&&` · ${target.displayName}`}</p>
        <p>不会注销 Telegram 本人账号，不删除 Telegram 消息、已入库素材或历史回执，也不影响其他账号和 Bot。</p>
        {target.sources.length>0&&<div><strong>关联来源</strong><ul>{target.sources.map(source=><li key={source.id}>{source.name}{source.fixed?'（由部署管理）':''}</li>)}</ul><a href="#/sources">先改绑来源</a></div>}
        {target.defaultAccount&&<p>此账号是中转默认读取用户。解除后不自动换号；中转历史核对暂停，依赖此账号的原片可能暂不可读。</p>}
        {target.jobs.length>0&&<p>有 {queued} 项待处理或待核对、{target.jobs.length-queued} 项执行中任务。<a href="#/tasks">查看任务</a></p>}
        {deferred>0&&<p>有 {deferred} 条延迟监听消息等待补采；停止后不再自动投递，但监听游标已越过这些消息。</p>}
        {!!target.listenReset?.length&&<div><strong>将重置的监听设置</strong><ul>{target.listenReset.map(item=><li key={`${item.chat}-${item.topic}`}>{item.chatName||`聊天 ${item.chat}`} · {item.topic===0?'全群监听':`话题 ${item.topic}`}：{item.mode==='on'?'开启':item.mode==='off'?'关闭':'继承'}{item.resetTo&&item.resetTo!==item.mode?` → ${item.resetTo==='off'?'关闭':'继承'}`:''}</li>)}</ul><small>这些监听开关和监听进度会随账号移除被清除，手动采集记录会保留；确认前若设置变化，需要重新读取账号。</small></div>}
        {target.blockers.map(blocker=><p key={blocker.message} role="status">{blocker.message} <a href={blocker.href} onClick={()=>{if(blocker.href.includes('settings=original')){setSecondary(true);setTarget(null)}}}>{blocker.label}</a></p>)}
        {linked&&!target.blockers.length&&<label className="telegram-removal-choice"><input type="checkbox" checked={detach} disabled={removing} onChange={e=>setDetach(e.target.checked)}/>确认解除网页来源绑定及默认读取选择，保留来源定义，稍后可重新登录或改绑</label>}
        {!!pending&&!target.blockers.length&&<label className="telegram-removal-choice"><input type="checkbox" checked={stopQueued} disabled={removing} onChange={e=>setStopQueued(e.target.checked)}/>停止该账号未完成任务和延迟监听补采，不再自动投递；保留任务结果和回执，未知结果仍需核对</label>}
        {removeError&&<p role="alert">{removeError} <a href="#/settings/telegram">应用设置</a></p>}
        <div className="telegram-form-actions"><Button disabled={removing} onClick={()=>setTarget(null)}>取消</Button>
          <Button disabled={removing||loading} onClick={()=>{setTarget(null);refresh()}}>重读关联</Button>
          <Button className="telegram-account-delete" disabled={removing||!!target.blockers.length||(linked&&!detach)||(!!pending&&!stopQueued)} onClick={()=>void remove()}>{removing?'正在移除…':'确认移除'}</Button></div>
      </div>}
    </Modal>
  </div>;
}

function AccountBindings({row}:{row:TelegramAccount}){
  const [open,setOpen]=useState(false),[search,setSearch]=useState('');
  if(!row.sources.length)return <span>暂无绑定</span>;
  const matches=row.sources.filter(source=>[source.name,source.topicName,source.topic,source.id].join(' ').toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  return <Modal className="telegram-bindings-dialog" label="已绑定来源" description={`${accountLabel(row.account,[row])} · ${row.sources.length} 条来源绑定`}
    open={open} onOpenChange={value=>{setOpen(value);if(value)setSearch('')}}
    trigger={<Button className="telegram-binding-link" variant="ghost" aria-label={`查看${accountLabel(row.account,[row])}的已绑定来源，共 ${row.sources.length} 条`}>查看已绑定来源（{row.sources.length}）</Button>}>
    <div className="route-form"><label>搜索来源或话题<input autoFocus type="search" value={search} onChange={event=>setSearch(event.target.value)} placeholder="来源名称或话题"/></label>
      <div className="telegram-bindings-scroll"><table><thead><tr><th scope="col">来源 / 话题</th><th scope="col">类型</th></tr></thead><tbody>
        {matches.map(source=><tr key={source.id}><td><strong>{source.name}</strong><small>{source.topicName||(source.topic==='all'?'群内全部话题':source.topic?`话题 ${source.topic}`:'未指定话题')} · {source.id}</small>{source.fixed&&<small>由部署管理</small>}</td><td>{source.kind==='channel'?'频道':source.kind==='group'?'群组':'来源'}</td></tr>)}
        {!matches.length&&<tr><td colSpan={2}>没有匹配的来源或话题。</td></tr>}
      </tbody></table></div>
      <div className="telegram-bindings-footer"><Button onClick={()=>setOpen(false)}>返回账号</Button><Button variant="primary" onClick={()=>{setOpen(false);writeRoute('sources',new URLSearchParams({account:row.account}))}}>查看频道与群组</Button></div>
    </div>
  </Modal>;
}
