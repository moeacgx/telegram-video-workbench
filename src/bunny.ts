import {titleTags} from './work-title';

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

function titleName(value:string){
  return searchText(value).replace(/^#+/,'').trim();
}

// 仅在缺少同名项时容许中文长昵称末尾相差一个“啊”。
function matchingRows(rows:BunnyRow[], names:Set<string>){
  const exact=rows.filter(row=>names.has(titleName(row.name)));
  if(exact.length||names.size!==1)return exact;
  const [name]=names;
  if(!/^\p{Script=Han}{4,}$/u.test(name))return [];
  return rows.filter(row=>{
    const candidate=titleName(row.name);
    return candidate===name+'啊'||(candidate.length>=4&&name===candidate+'啊');
  });
}

export function matchBunnyTitle(title:string, directory:BunnyDirectory|undefined, people:BunnyRow[]){
  const text=searchText(title);
  const collections=directory?.collections??[];
  const tags=new Set(titleTags(text));
  const prefix=text.match(/^(.+?)\s+\d{2}年\d{1,2}月作品/u);
  if(prefix&&!tags.size)tags.add(prefix[1]);
  const body=text.replace(/#\s*[\p{L}\p{M}\p{N}_-]+|【[^】]*】/gu,' ');
  const names=new Set<string>();
  const tagged=new Set<string>();
  for(const row of [...people,...collections]){
    const name=titleName(row.name);
    if(!name)continue;
    if(tags.has(name))tagged.add(name);
    if(name===text||(!/^\d+$/.test(name)&&name.length>1&&body.includes(name)))names.add(name);
  }
  // 同一名字同时命中长短两种写法时只取完整名称，独立的多人候选交给编辑确认。
  const plain=[...names];
  const candidates=tags.size===1?tags:tagged;
  if(!candidates.size){
    for(const name of plain){
      if(!plain.some(other=>other!==name&&other.includes(name)))candidates.add(name);
    }
  }
  const persons=matchingRows(people,candidates);
  const rows=matchingRows(collections,candidates);
  const ambiguous=candidates.size>1||persons.length>1;
  const person=ambiguous?undefined:persons[0];
  const saved=person&&directory?.mappings[person.id];
  const bound=saved?collections.find(row=>row.id===saved):undefined;
  const unique=rows.length===1?rows[0]:undefined;
  const occupied=unique&&Object.values(directory?.mappings??{}).includes(unique.id);
  const target=ambiguous?undefined:bound??(occupied?undefined:unique);
  return {target,person,persons,rows,ambiguous:ambiguous||(!target&&rows.length>1)};
}
