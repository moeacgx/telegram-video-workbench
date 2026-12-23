import type {Card} from './model';

export type LibraryAlbumGroup={key:string;albumKey:string|null;album:boolean;cards:Card[]};

const albumKeyOf=(card:Card):string|null=>{
  const key=card.album?.key;
  return typeof key==='string'&&key.length>0?key:null;
};

const numberOrMax=(value:number|undefined)=>typeof value==='number'&&Number.isFinite(value)?value:Number.MAX_SAFE_INTEGER;

/** 按后端稳定 album.key 聚合并加载的素材；单条或筛选后只剩 1 条的相册按单卡展示。 */
export function groupLibraryCards(cards:Card[]):LibraryAlbumGroup[]{
  const seen=new Set<string>();
  const buckets=new Map<string,Card[]>();
  const order:{key:string;albumKey:string|null}[]=[];
  for(const card of cards){
    if(seen.has(card.id))continue;
    seen.add(card.id);
    const albumKey=albumKeyOf(card);
    const key=albumKey===null?`card:${card.id}`:`album:${albumKey}`;
    let bucket=buckets.get(key);
    if(!bucket){bucket=[];buckets.set(key,bucket);order.push({key,albumKey})}
    bucket.push(card);
  }
  return order.map(({key,albumKey})=>{
    const members=buckets.get(key)!;
    if(albumKey===null||members.length<2)return {key,albumKey,album:false,cards:members};
    const sorted=[...members].sort((a,b)=>{
      const byIndex=numberOrMax(a.album?.index)-numberOrMax(b.album?.index);
      if(byIndex)return byIndex;
      const byMessage=numberOrMax(a.messageId)-numberOrMax(b.messageId);
      if(byMessage)return byMessage;
      return a.id.localeCompare(b.id);
    });
    return {key,albumKey,album:true,cards:sorted};
  });
}

export const albumVideoMembers=(cards:Card[])=>cards.filter(card=>card.mediaKind==='video');
export const albumVideoIds=(cards:Card[])=>albumVideoMembers(cards).map(card=>card.id);
export const albumPhotoMembers=(cards:Card[])=>cards.filter(card=>card.mediaKind==='photo');
export const albumPhotoIds=(cards:Card[])=>albumPhotoMembers(cards).map(card=>card.id);
export const albumSelectableIds=(cards:Card[])=>cards.filter(card=>card.mediaKind==='video'||card.mediaKind==='photo').map(card=>card.id);

export function albumMediaLabel(cards:Card[]):string{
  const videos=cards.filter(card=>card.mediaKind==='video').length;
  const photos=cards.filter(card=>card.mediaKind==='photo').length;
  const documents=cards.filter(card=>card.mediaKind==='document').length;
  if(videos&&!photos&&!documents)return `${videos} 个视频`;
  if(photos&&!videos&&!documents)return `${photos} 张图片`;
  const parts=[];
  if(videos)parts.push(`${videos} 视频`);
  if(photos)parts.push(`${photos} 图片`);
  if(documents)parts.push(`${documents} 文件`);
  return parts.join(' · ')||`${cards.length} 项`;
}

/** 缩略图拼贴：混合相册把第一个视频放主图位再补图片，全图片直接取前 3 张。 */
export function albumCollage(cards:Card[]):Card[]{
  if(!cards.length)return [];
  const video=cards.find(card=>card.mediaKind==='video');
  if(!video)return cards.slice(0,3);
  const photos=cards.filter(card=>card.mediaKind==='photo');
  const rest=cards.filter(card=>card.id!==video.id&&card.mediaKind!=='photo');
  return [video,...photos,...rest].slice(0,3);
}

export function albumMessageRange(cards:Card[]):string|null{
  const ids=cards.map(card=>card.messageId).filter((value):value is number=>typeof value==='number'&&Number.isFinite(value));
  if(!ids.length)return null;
  const min=Math.min(...ids),max=Math.max(...ids);
  return min===max?`消息 #${min}`:`消息 #${min}–#${max}`;
}

export type AlbumStatusSummary={hasDraft:boolean;pendingTitles:number;reconcileTitles:number};
export function albumStatusSummary(cards:Card[],savedIds:Set<string>):AlbumStatusSummary{
  return {
    hasDraft:cards.some(card=>savedIds.has(card.id)),
    pendingTitles:cards.filter(card=>card.titleSync?.syncState==='pending').length,
    reconcileTitles:cards.filter(card=>card.titleSync?.syncState==='needs_reconcile').length,
  };
}
