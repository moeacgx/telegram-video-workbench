import {frameLabel} from './model';
import type {Draft,DraftPhoto,Frame} from './model';
import {fetchPhotoOriginal,SaveError} from './persist';

export type PhotoImportItem={id:string;title:string};
export type PhotoImportOption={key:string;label:string;images:PhotoImportItem[]};
export type PhotoPullFailure={item:PhotoImportItem;message:string};
export type PhotoPullProgress={done:number;total:number;failed:string[]};

const wait=(ms:number)=>new Promise<void>(resolve=>setTimeout(resolve,ms));

/** Telegram 账号同一时间只有一个会话锁；串行拉取并对带 Retry-After 的临时 409/429 做有限等待重试。 */
async function pullOne(item:PhotoImportItem){
  for(let attempt=0;;attempt++){
    try{return await fetchPhotoOriginal(item.id)}
    catch(error){
      const retryable=error instanceof SaveError&&(error.status===429||error.status===409)&&
        typeof error.retryAfter==='number'&&Number.isFinite(error.retryAfter);
      if(!retryable||attempt>=2)throw error;
      await wait(Math.min(Math.max(error.retryAfter!*1000,0),10_000));
    }
  }
}

/**
 * Pull Telegram photo originals into immutable workbench attachments.
 * A small worker pool keeps the Telegram relay from being hit concurrently.
 */
export async function pullPhotoOriginals(
  items:PhotoImportItem[],
  onProgress?:(progress:PhotoPullProgress)=>void,
):Promise<{photos:DraftPhoto[];failed:PhotoPullFailure[]}>{
  const photos:DraftPhoto[]=[];
  const failed:PhotoPullFailure[]=[];
  let done=0;
  const report=()=>onProgress?.({done,total:items.length,failed:failed.map(item=>`${item.item.title}（${item.message}）`)});
  report();
  for(const item of items){
    try{
      const original=await pullOne(item);
      photos.push({
          id:crypto.randomUUID(),asset:item.id,image:original.url,
          name:(item.title||'图片').slice(0,300),
      });
    }catch(error){
      failed.push({item,message:(error as Error).message||'拉取原图失败'});
    }
    done++;report();
  }
  return {photos,failed};
}

/**
 * Add pulled photos to a video draft: photos pool plus photo gallery frames.
 * The first imported photo becomes the cover only when the draft has none.
 */
export function mergePhotos(draft:Draft,incoming:DraftPhoto[],episodeId?:string):{draft:Draft;added:number}{
  const episode=draft.episodes.find(item=>item.id===episodeId)??draft.episodes[0];
  if(!episode)return {draft,added:0};
  const seen=new Set((draft.photos??[]).map(photo=>photo.asset));
  const fresh:DraftPhoto[]=[];
  for(const photo of incoming){
    if(seen.has(photo.asset))continue;
    seen.add(photo.asset);
    fresh.push(photo);
  }
  if(!fresh.length)return {draft,added:0};
  const episodeNumber=draft.episodes.findIndex(item=>item.id===episode.id)+1;
  const frames:Frame[]=fresh.map(photo=>({
    id:crypto.randomUUID(),episode:episode.id,asset:photo.asset,ms:null,image:photo.image,
    source:'photo',photoId:photo.id,name:(photo.name||'图片').slice(0,300),
  }));
  const first=frames[0];
  const cover=draft.cover??{
    frameId:first.id,image:first.image,
    name:`第 ${episodeNumber} 集 · ${frameLabel(first)}`.slice(0,300),
  };
  return {
    draft:{
      ...draft,photos:[...(draft.photos??[]),...fresh],frames:[...draft.frames,...frames],
      cover,fixedGalleryOrder:true,revision:crypto.randomUUID(),
    },
    added:fresh.length,
  };
}

export function pendingPhotosFromItems(items:PhotoImportItem[]):DraftPhoto[]{
  return items.map(item=>({
    id:crypto.randomUUID(),
    asset:item.id,
    image:'',
    name:(item.title||'图片').slice(0,300),
  }));
}

export function exportFailed(failed:PhotoPullFailure[]){
  const shown=failed.slice(0,4).map(item=>`${item.item.title}（${item.message}）`).join('；');
  return `${shown}${failed.length>4?` 等 ${failed.length} 张`:''}`;
}
