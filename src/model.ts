import ridgeStill from './media/ridge.jpg?inline';
import cabinStill from './media/cabin.jpg?inline';
import riverStill from './media/river.jpg?inline';

/** The three bundled demo clips. Every library card reuses one of them. */
export type MediaId='ridge'|'cabin'|'river';
export const media:Record<MediaId,{still:string;duration:number}>={
  ridge:{still:ridgeStill,duration:12},
  cabin:{still:cabinStill,duration:14},
  river:{still:riverStill,duration:16},
};

export type SourceKind='channel'|'group';
export type Source={id:string;kind:SourceKind;name:string;note:string};
/** Channels plus Telegram supergroups. Groups own forum topics; channels never do. */
export const sources:Source[]=[
  {id:'ch-north',kind:'channel',name:'北地外景频道',note:'公开频道'},
  {id:'ch-outdoor',kind:'channel',name:'户外采风小组',note:'公开频道'},
  {id:'ch-slow',kind:'channel',name:'冬日慢直播',note:'公开频道'},
  {id:'g-winter',kind:'group',name:'冬日外景·素材群',note:'超级群组 · 论坛'},
  {id:'g-cut',kind:'group',name:'北地剪辑·合作群',note:'超级群组 · 论坛'},
  {id:'g-archive',kind:'group',name:'静默归档群',note:'超级群组 · 无论坛话题'},
  {id:'g-limited',kind:'group',name:'受限资料群',note:'超级群组 · 论坛'},
];
export const sourceById=Object.fromEntries(sources.map(s=>[s.id,s])) as Record<string,Source>;
export const groups=sources.filter(s=>s.kind==='group');
export const channels=sources.filter(s=>s.kind==='channel');
export const sourceName=(id:string)=>sourceById[id]?.name??id;

export type Topic={id:string;groupId:string;name:string;pinned?:boolean};
/** Forum topics are per group. Two groups may both have a topic called 雪景. */
const topicSets:Record<string,{id:string;name:string;pinned?:boolean}[]>={
  'g-winter':[{id:'tw-1',name:'雪景'},{id:'tw-2',name:'建筑'},{id:'tw-3',name:'冰河'},{id:'tw-4',name:'群公告',pinned:true}],
  'g-cut':[{id:'tc-1',name:'雪景'},{id:'tc-2',name:'建筑'},{id:'tc-3',name:'素材提交'},{id:'tc-4',name:'成片评审'}],
  'g-archive':[],
  'g-limited':[{id:'tl-1',name:'雪景'},{id:'tl-2',name:'杂项'}],
};
const topicCache=new Map<string,Topic[]>();
const failedOnce=new Set<string>();
/** Simulated async fetch. Real V1 reads these through an authorized Telethon account. */
export function loadTopics(groupId:string):Promise<Topic[]>{
  const cached=topicCache.get(groupId);
  if(cached)return Promise.resolve(cached);
  const raw=topicSets[groupId]??[];
  const delay=340+(groupId.length%4)*80;
  return new Promise((resolve,reject)=>setTimeout(()=>{
    // 受限资料群 fails its first read once so the retry path is visible.
    if(groupId==='g-limited'&&!failedOnce.has(groupId)){
      failedOnce.add(groupId);
      reject(Error('读取话题超时：网络或限流异常（模拟）。重试可恢复；权限错误不会被当成空列表。'));
      return;
    }
    const topics=raw.map(t=>({...t,groupId}));
    topicCache.set(groupId,topics);
    resolve(topics);
  },delay));
}
export const topicName=(groupId:string,topicId?:string)=>topicSets[groupId]?.find(t=>t.id===topicId)?.name??'';

export type Item={id:string;title:string;media:MediaId;source:string;topicId?:string;received:string};
const titles=[
  '雪岭晨光','林间小屋','暮色冰河','雪线之上','木屋烟囱','冰河破晓','松林逆光','雾凇特写','山脊日落','雪地脚印',
  '冬日车站','河面浮冰','林间小径','篝火与雪','山谷回声','初雪落枝','冰裂纹','远山轮廓','车辙与雪','窗上霜花',
  '雪坡滑行','树影斑驳','冰湖倒影','屋檐冰柱','林深见鹿','晨雾漫谷','河湾转弯','雪原孤树','山间木桥','薄暮炊烟',
  '冬日草垛｜阿禾在暴雪后的山脊上等到日出那一刻，附完整拍摄参数与后期调色思路','雪中足迹','林边小溪','远处雪山','凌晨雪路','石缝青苔',
  '木栅栏','雪压松枝','河谷低语','暮色村庄','雪地车辙','枯枝构图','冰河转弯','山风过林','晨光入雪','夜雪初停',
  '林间空地','雪落屋檐','河石与水','冬日旷野','雪岭远景','小屋细节',
];
const pattern:{source:string;topicId?:string}[]=[
  {source:'g-winter',topicId:'tw-1'},{source:'g-cut',topicId:'tc-1'},{source:'ch-north'},
  {source:'g-winter',topicId:'tw-2'},{source:'g-limited',topicId:'tl-1'},{source:'ch-outdoor'},
  {source:'g-cut',topicId:'tc-2'},{source:'g-winter',topicId:'tw-3'},{source:'ch-slow'},
  {source:'g-cut',topicId:'tc-3'},{source:'g-limited',topicId:'tl-2'},{source:'g-cut',topicId:'tc-4'},
  {source:'g-archive'},
];
const mediaIds:MediaId[]=['ridge','cabin','river'];
export const library:Item[]=titles.map((title,i)=>{
  const slot=pattern[i%pattern.length];
  // The first three ids are the legacy single-draft keys, so older local drafts still resolve.
  const id=i===0?'ridge':i===1?'cabin':i===2?'river':`a${String(i+1).padStart(2,'0')}`;
  return {id,title,media:mediaIds[i%3],source:slot.source,topicId:slot.topicId,received:`2026-12-${String(10-(i%9)).padStart(2,'0')}`};
});
export const itemById:Record<string,Item>=Object.fromEntries(library.map(i=>[i.id,i]));
export const itemIds=library.map(i=>i.id) as string[];
export function itemOf(id:string):Item{
  return itemById[id]??{id,title:id,media:'ridge',source:'ch-north',received:'2026-12-06'};
}
export const mediaOf=(id:string)=>media[itemOf(id).media];

/** An empty still means no thumbnail, never a sample picture. */
export type Card={id:string;title:string;source:string;sourceName:string;kind:SourceKind|null;topicId?:string;topicName?:string;messageId?:number;
  received:string;still:string;duration:number;real:boolean;note?:string;
  mediaKind?:'video'|'photo'|'document';
  album?:{groupId:string;index:number;size:number|null;key?:string|null}|null;
  titleSync?:import('./asset-title-state').AssetTitleSync;sourceText?:string|null};
export function sampleCard(id:string):Card{
  const it=itemOf(id);const m=media[it.media];const s=sourceById[it.source];
  return {id,title:it.title,source:it.source,sourceName:s?.name??it.source,kind:s?.kind??null,topicId:it.topicId,
    received:it.received,still:m.still,duration:m.duration,real:false};
}

export type Episode={id:string,asset:string,title:string};
export type Frame={id:string,episode:string,asset:string,ms:number|null,image:string,originId?:string,source?:'frame'|'upload'|'photo',name?:string,photoId?:string};
export const frameLabel=(f:Frame)=>f.source==='upload'?`手传 · ${f.name||'图片'}`:f.source==='photo'?`Telegram 图片 · ${f.name||'图片'}`:`${time(f.ms,true)} · ${f.image?'已截图':'待截帧'}`;
export type DraftPhoto={id:string;asset:string;image:string;name?:string};
export type AutoCoverPlan={layout:'split'}|{
  layout:'comic-hero'|'polaroid'|'auto'|'diagonal';
  ratio:'16:9'|'3:4'|'4:3';
  accent:string;
  gap:number;
  radius:number;
  overlayUrl?:string;
  underHeroWatermarkUrl?:string;
  presetName?:string;
};
export type Draft={id:string,mode?:'single'|'collection'|'album',revision?:string,routes?:import('./routes').Overrides,metadata?:import('./push').SiteIds,bunnyPersonId?:string,title:string,note:string,date:string,permission:string,episodes:Episode[],frames:Frame[],photos?:DraftPhoto[],coverIndex?:number,publishedAt?:string,forceNoindex?:boolean,skipWatermark?:boolean,mergeEpisodes?:boolean,fixedGalleryOrder?:boolean,cover:{name:string,image:string,id?:string,frameId?:string,photoId?:string,synthesized?:boolean}|null,autoCover?:AutoCoverPlan|null};
export const storageKey='winter-workbench-v1';
export const draftKey=(id:string|null)=>id?`${storageKey}:single:${id}`:storageKey;
export function restore(id:string|null=null):Draft|null {try{return JSON.parse(localStorage.getItem(draftKey(id)) || 'null')}catch{return null}}
export function reorder<T>(list:T[],from:number,to:number){
  if(from<0||to<0||from>=list.length||to>=list.length||from===to)return list;
  const next=[...list];next.splice(to,0,next.splice(from,1)[0]);return next;
}
export function time(ms:number|null,precise=false){
  if(ms===null)return '手传';
  const seconds=Math.floor(ms/1000);
  const pad=(n:number)=>String(n).padStart(2,'0');
  const hours=seconds>=3600?`${pad(Math.floor(seconds/3600))}:`:'';
  const fraction=precise&&ms%1000?'.'+String(ms%1000).padStart(3,'0').replace(/0+$/,''):'';
  return `${hours}${pad(Math.floor(seconds/60)%60)}:${pad(seconds%60)}${fraction}`;
}
export function parseTime(value:string){
  const text=value.normalize('NFKC').trim().replace(/秒$/,'').replace(/小时|时|分/g,':');
  if(!/^\d+(?::\d+){0,2}(?:\.\d{1,3})?$/.test(text))return NaN;
  const [whole,fraction='']=text.split('.');
  const seconds=whole.split(':').reduce((total,part)=>total*60+Number(part),0);
  const ms=seconds*1000+Number(fraction.padEnd(3,'0'));
  return Number.isSafeInteger(ms)?ms:NaN;
}
