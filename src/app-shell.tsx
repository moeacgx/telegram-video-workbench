import {useEffect,useState,type ReactNode} from 'react';
import {Activity,Box,Clapperboard,Film,FolderOpen,Globe,History,Inbox,LayoutDashboard,ListChecks,Menu,PanelLeft,Radio,Route,Send,SlidersHorizontal,SquarePen,UserCircle,Users,Bot} from 'lucide-react';
import {AdminControls} from './admin-auth';
import {Button,Modal} from './ui';
import {rememberPage,titles,writeRoute,type PageId} from './app-routes';

const groups:[string,PageId[]][]=[
  ['',['overview']],['采集管理',['sources','tasks','intake']],['内容',['library','drafts']],
  ['发布',['publishing/queue','publishing/history']],
  ['存储与分配',['settings/buckets','settings/media']],
  ['服务连接',['settings/site','settings/stream','settings/telegram']],
  ['工作台设置',['telegram/accounts','settings/fields','settings/operations']]
];
const icons={
  overview:LayoutDashboard,'telegram/accounts':Users,sources:Radio,tasks:ListChecks,intake:Inbox,library:FolderOpen,drafts:SquarePen,
  'publishing/queue':Send,'publishing/history':History,'settings/buckets':Box,'settings/media':Route,
  'settings/site':Globe,'settings/stream':Film,'settings/telegram':Bot,'settings/fields':SlidersHorizontal,'settings/operations':Activity
};
export function AppShell({page,children,hash='',mediaDirty=false}:{page:PageId;children?:ReactNode;hash?:string;mediaDirty?:boolean}){
  const [previous,setPrevious]=useState<Partial<Record<PageId,string>>>({});
  useEffect(()=>{setPrevious(old=>rememberPage(old,hash))},[hash]);
  const [open,setOpen]=useState(false),[compact,setCompact]=useState(false);
  useEffect(()=>{
    document.querySelector('.console>aside [aria-current="page"]')?.scrollIntoView({block:'nearest'});
  },[page,compact]);
  const nav=<nav className="console-nav" aria-label="工作台导航">{groups.map(([name,ids])=><div key={name}>
    {name&&<small>{name}</small>}{ids.map(id=>{
      const Icon=icons[id],unsaved=id==='settings/media'&&mediaDirty;
      const label=titles[id]+(unsaved?'（未保存）':'');
      return <a key={id} href={`#/${id}${previous[id]?'?'+previous[id]:''}`} aria-label={label} title={label} aria-current={page===id?'page':undefined} onClick={e=>{
        if(e.ctrlKey||e.shiftKey||e.metaKey||e.altKey)return;
        e.preventDefault();setOpen(false);if(page!==id)writeRoute(id,new URLSearchParams(previous[id]));
      }}><Icon size={17}/><span>{titles[id]}{unsaved?' •':''}</span></a>;
    })}</div>)}</nav>;
  return <div className={'console'+(compact?' compact':'')}>
    <aside><strong><Clapperboard size={20}/><span>视频中转工作台</span></strong>{nav}</aside>
    <div className="console-body"><header>
      <Button className="console-wide" variant="ghost" aria-label="收放导航" aria-expanded={!compact} onClick={()=>setCompact(!compact)}><PanelLeft size={18}/></Button>
      <Modal className="console-drawer" label="视频中转工作台" description="工作台导航" open={open} onOpenChange={setOpen} trigger={<Button className="console-mobile" variant="ghost" aria-label="打开导航"><Menu size={18}/></Button>}>{nav}</Modal>
      <h1>{titles[page]}</h1><details key={page}><summary><UserCircle size={18}/>管理员</summary><div><AdminControls/></div></details>
    </header><main>{children}</main></div>
  </div>;
}
