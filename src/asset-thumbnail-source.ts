export type CardThumbnail =
  | {kind:'telegram';assetId:string}
  | {kind:'still';still:string}
  | {kind:'placeholder';photo:boolean};

/** Server assets always load through the Telegram thumbnail endpoint, including photo albums. */
export function cardThumbnail(card:{id:string;real:boolean;mediaKind?:'video'|'photo'|'document';still?:string}):CardThumbnail{
  if(card.real)return {kind:'telegram',assetId:card.id};
  if(card.mediaKind==='photo')return {kind:'placeholder',photo:true};
  if(card.still)return {kind:'still',still:card.still};
  return {kind:'placeholder',photo:false};
}
