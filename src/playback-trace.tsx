import {useLayoutEffect,useState,useSyncExternalStore} from 'react';
import {Activity,Copy} from 'lucide-react';
import {Button} from './ui';

type Phase='preflight.range=0-0'|'cache'|'compatibility'|'thumb'|'background-thumb'|'poster'|'video';
type Event='start'|'joined'|'queued'|'deferred'|'cached'|'end'|'headers'|'http-error'|'invalid'|'timeout'|'network'|'cancel'|'busy.wait'|'retry'|'blocked'|'ready'|'metadata'|'first-frame'|'playing'|'waiting'|'decode'|'unsupported'|'unknown';

// Only fixed categories and bounded numbers may enter the text shared with support.
function http(response:Response){
  const state=response.headers.get('X-WVB-Preview-State');
  const category=state==='account-busy'||state==='original-blocked'||state==='original-missing'||state==='original-unverified'||state==='original-corrupt'?state:undefined;
  const lock=response.headers.get('X-WVB-Lock');
  const elapsed=response.headers.get('X-WVB-Server-Ms');
  return ` HTTP=${response.status} lock=${lock==='busy'||lock==='acquired'||lock==='acquired,busy'||lock==='busy,acquired'?lock:'unknown'}`+
    ` server_ms=${elapsed&&/^\d{1,7}$/.test(elapsed)?Number(elapsed):'unknown'}`+
    (response.headers.get('X-WVB-Gate')==='receipt'?' receipt-blocked':category?` ${category}`:'')+
    (response.headers.get('X-WVB-First-Block')==='ready'?' server-first-block=ready':'');
}

export class PlaybackTrace {
  id='';
  private zero=0;
  private rows:string[]=[];
  private listeners=new Set<()=>void>();
  private videoStart?:number;
  subscribe=(fn:()=>void)=>{this.listeners.add(fn);return ()=>{this.listeners.delete(fn)}};
  snapshot=()=>this.rows;
  private publish(){this.listeners.forEach(fn=>fn())}
  enable(){
    this.zero=performance.now();
    this.id=Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');
    this.rows=[];
    this.publish();
  }
  clear(){this.id='';this.rows=[];this.videoStart=undefined;this.publish()}
  mark(phase:Phase,event:Event,start?:number,retry?:number,response?:Response){
    if(!this.id)return;
    const now=performance.now();
    const row=`+${Math.round(now-this.zero)}ms ${phase} ${event}`+
      (start===undefined?'':` duration_ms=${Math.round(now-start)}`)+
      (retry===undefined?'':` retry=${retry}`)+(response?http(response):'');
    this.rows=[...this.rows.slice(-29),row];
    this.publish();
  }
  video(event:Event){
    if(!this.id)return;
    if(event==='start')this.videoStart=performance.now();
    this.mark('video',event,this.videoStart);
  }
}

export function usePlaybackTrace(initial=false){
  const [trace]=useState(()=>new PlaybackTrace());
  useLayoutEffect(()=>{
    if(initial)trace.enable();
    return ()=>trace.clear();
  },[trace,initial]);
  return trace;
}

export function TracePanel({trace}:{trace:PlaybackTrace}){
  const rows=useSyncExternalStore(trace.subscribe,trace.snapshot);
  const [notice,setNotice]=useState('');
  const text=[`trace=${trace.id}`, 'native.range/http/first-byte=unknown lock-holder=unknown preflight.body=cancel-on-success',...rows].join('\n');
  async function copy(){
    const id=trace.id;
    try{await navigator.clipboard.writeText(text);if(trace.id===id)setNotice('已复制')}
    catch{if(trace.id===id)setNotice('复制失败，请手动选择文本')}
  }
  return <div className="playback-trace">
    <Button type="button" className="small" aria-expanded={!!trace.id} onClick={()=>{
      setNotice('');if(trace.id)trace.clear();else trace.enable();
    }}><Activity size={14}/>{trace.id?'关闭并清空诊断':'播放诊断'}</Button>
    {trace.id&&<> <Button type="button" className="small" onClick={copy}><Copy size={14}/>复制轨迹</Button> <span role="status">{notice}</span>
      <pre tabIndex={0} aria-label="播放诊断，最近 30 条">{text}</pre></>}
  </div>;
}
