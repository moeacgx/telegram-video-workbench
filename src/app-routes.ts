export const titles={
  overview:'概览',sources:'频道与群组',tasks:'采集任务',library:'素材库',
  'publishing/queue':'发布队列','publishing/history':'发布记录',
  'settings/buckets':'图片设置','settings/media':'图片设置','settings/watermark':'水印设计',
  'settings/r2':'Cloudflare R2 图片连接',
  'settings/site':'憋佬仔','settings/stream':'Bunny Stream','settings/telegram':'Telegram 与 Bot',
  'telegram/accounts':'Telegram 账号','settings/fields':'字段与规则','settings/operations':'运行状态'
};
export type PageId=keyof typeof titles;
export function rememberPage(previous:Partial<Record<PageId,string>>,hash:string){
  const {page,query}=resolveRoute(hash);
  const allowed=['batch','source','dimension','topic','q','slot','work','version','site','received','state','first','last','start','end','at',...(page==='sources'?['account']:[]),...(page==='tasks'?['returnScope','recovery']:[])];
  const saved=new URLSearchParams([...query].filter(([key])=>allowed.includes(key)));
  return {...previous,[page]:saved.toString()};
}
export function publicationSelection(query:URLSearchParams){
  const workId=query.get('work')??'', version=Number(query.get('version'));
  return /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(workId)&&Number.isInteger(version)&&version>0&&version<=2147483647?{workId,version}:null;
}
export function resolveRoute(hash:string):{page:PageId;query:URLSearchParams}{
  const [path,...parts]=hash.split('?');
  const aliases:{[path:string]:PageId}={'#/settings/connections':'settings/site','#/settings/buckets':'settings/media','#/intake':'tasks','#/drafts':'library'};
  const page=aliases[path]??path.slice(2);
  const query=new URLSearchParams(parts.join('?'));
  if(path==='#/intake')query.set('recovery','true');
  return path.startsWith('#/')&&Object.hasOwn(titles,page)?{page:page as PageId,query}:{page:'overview',query:new URLSearchParams()};
}
export function writeRoute(page:PageId,query=new URLSearchParams()){
  const url=`#/${page}${query.size?'?'+query:''}`;
  if(url===window.location.hash)return;
  const method=resolveRoute(window.location.hash).page===page?'replaceState':'pushState';
  window.history[method](null,'',url);
  window.dispatchEvent(new Event('hashchange'));
}
export function subscribeRoute(listener:()=>void){
  const events=['hashchange','popstate'];
  events.forEach(event=>window.addEventListener(event,listener));
  return ()=>events.forEach(event=>window.removeEventListener(event,listener));
}
