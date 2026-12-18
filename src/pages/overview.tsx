import {useEffect,useState} from 'react';
import {Film,FolderPen,ClipboardList,AlertCircle,Send,Radio} from 'lucide-react';
import {Button} from '../ui';
type Recent={id?:string;title?:string;source_id?:string;site?:string;state?:string;failed?:boolean;reconcile?:boolean;pending?:boolean;published?:boolean;created_at?:string;confirmed_at?:string;url:string};
type Section={status:'ok'|'error';message?:string;total?:number;today?:number;pending?:number;failed?:number;reconcile?:number;recent?:Recent[]};
type Summary={timezone:string;error?:string;sections:Record<string,Section>};
export function OverviewPage({sources}:{sources?:number}){
  const [data,setData]=useState<Summary|null>(null),[error,setError]=useState(''),[revision,reload]=useState(0);
  useEffect(()=>{
    const controller=new AbortController();setError('');setData(null);
    fetch('/api/console/summary',{cache:'no-store',signal:controller.signal}).then(async r=>{
      if(!r.ok)throw Error(r.status===401?'后台会话已过期。':'无法读取本地统计，请稍后重试。');
      const value:Summary=await r.json();if(!controller.signal.aborted)setData(value);
    }).catch(e=>{if(!controller.signal.aborted)setError(e.message)});
    return()=>controller.abort();
  },[revision]);
  const value=(name:string,field:keyof Section)=>data?.sections[name]?.status==='ok'?String(data.sections[name][field]??0):'—';
  const metrics=[['今日入库视频','videos','today','条',Film,'library?received=today'],['视频总数','videos','total','条',Film,'library'],
    ['待处理草稿','drafts','pending','部',FolderPen,'library'],['采集待办','collection','pending','批',ClipboardList,'tasks?state=pending'],
    ['采集失败','collection','failed','批',AlertCircle,'tasks?state=failed'],['采集待核对','collection','reconcile','批',AlertCircle,'tasks?state=needs_reconcile'],
    ['发布待办','publication','pending','部',Send,'publishing/queue?state=pending'],['发布失败','publication','failed','部',AlertCircle,'publishing/queue?state=failed'],
    ['发布待核对','publication','reconcile','部',AlertCircle,'publishing/queue?state=unknown']] as const;
  return <div className="route-form overview-page">
    <div className="source-heading"><div><h2>工作概览</h2><p>本地入库与待办 · {data?.timezone??'正在读取时区'} · 来源 {sources??'未知'} 个</p></div><Button onClick={()=>reload(n=>n+1)}>刷新统计</Button></div>
    {(error||data?.error)&&<p role="alert">{error||data?.error}</p>}
    <div className="overview-metrics">{metrics.map(([label,name,field,unit,Icon,to])=><a key={label} href={'#/'+to}><span><Icon size={17}/>{label}</span><strong>{value(name,field)} <small>{unit}</small></strong><small>{data?.sections[name]?.status==='error'?'读取失败；其他板块仍可用':!data?.sections[name]?'尚未读到':name==='publication'?'按站点与作品最新版本计数':'查询成功，零值显示 0'}</small></a>)}</div>
    {Object.entries(data?.sections??{}).filter(([,s])=>s.status==='error').map(([name,s])=><p role="alert" key={name}>{({videos:'视频',drafts:'草稿',collection:'采集',publication:'发布'} as Record<string,string>)[name]}板块：{s.message}</p>)}
    <small>今日视频按业务时区的登记时间统计，非 Telegram 发帖日期；草稿按尚未确认入队的最新版本统计。发布按站点/作品去重，不累计步骤数。</small>
    {(['collection','publication'] as const).map(name=><section className="source-directory" key={name}><div className="source-toolbar"><h2>{name==='collection'?'最近采集任务':'最近发布任务'}</h2><a href={name==='collection'?'#/tasks':'#/publishing/history'}>全部记录</a></div>
      {data?.sections[name]?.status==='ok'?(data.sections[name].recent?.length?data.sections[name].recent!.map((r,i)=><article className="overview-recent" key={r.url+i}><div><strong>{r.title??r.source_id}</strong><small>{r.site??r.id} · {r.state??(r.published?'已公开回执':r.failed?'失败':r.reconcile?'待核对':r.pending===false?'已保存为站点草稿，未公开':'处理中')}</small></div><span>{new Date(r.created_at??r.confirmed_at??'').toLocaleString()}</span><a href={r.url}>查看明细</a></article>):<p className="source-empty">查询成功，暂无记录。</p>):<p className="source-empty">{data?.sections[name]?.message??'正在读取最近任务…'}</p>}
    </section>)}
  </div>;
}
