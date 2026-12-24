import {modelCandidates} from './work-title';
import {matchModels} from './model-match';

export type BunnyRow = {id:string; name:string};
export type BunnyDirectory = {
  library:string;
  collections:BunnyRow[];
  mappings:Record<string,string>;
  state?:'bound'|'matched'|'missing'|'ambiguous'|'occupied'|'reconcile'|null;
  collectionId?:string|null;
  candidateIds?:string[];
};

export function searchText(value:string){
  return value.normalize('NFKC').trim().replace(/\s+/g,' ').toLowerCase();
}

export function matchBunnyTitle(title:string, directory:BunnyDirectory|undefined, people:BunnyRow[]){
  const collections=directory?.collections??[];
  const candidates=title?modelCandidates([title]):[];
  const personMatch=matchModels(candidates,people);
  const persons=personMatch.matches;
  const person=personMatch.best;
  // 人物已明确命中时，合集只精确/绑定/包含匹配，不靠编辑距离盲选近似名合集。
  const rowMatch=matchModels(person?[...candidates,person.name]:candidates,collections,{fuzzy:!person});
  const rows=rowMatch.matches;
  const ambiguous=personMatch.ambiguous;
  const saved=person&&directory?.mappings[person.id];
  const bound=saved?collections.find(row=>row.id===saved):undefined;
  const unique=rows.length===1?rows[0]:undefined;
  const occupied=unique&&Object.values(directory?.mappings??{}).includes(unique.id);
  const target=ambiguous?undefined:bound??(occupied?undefined:unique);
  return {target,person,persons,rows,ambiguous:ambiguous||(!target&&rows.length>1)};
}
