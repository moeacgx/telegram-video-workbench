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

export function matchBunnyTitle(title:string, directory:BunnyDirectory, people:BunnyRow[]){
  const text=searchText(title);
  // 优先识别 #名字【编号】。没有明确标签时才在正文里找，避免把日期和编号当人名。
  const tags=new Set<string>();
  const body=text.replace(/#\s*([\p{L}\p{M}\p{N}_-]+)/gu,(_,tag:string)=>{
    tags.add(tag);
    return ' ';
  });
  const names=new Set<string>();
  const tagged=new Set<string>();
  for(const row of [...people,...directory.collections]){
    const name=titleName(row.name);
    if(!name)continue;
    if(tags.has(name))tagged.add(name);
    if(name===text||(!/^\d+$/.test(name)&&name.length>1&&body.includes(name)))names.add(name);
  }
  // 同一名字同时命中长短两种写法时只取完整名称，独立的多人候选交给编辑确认。
  const plain=[...names];
  const hits=tagged.size?[...tagged]:plain.filter(name=>!plain.some(other=>other!==name&&other.includes(name)));
  const candidates=new Set(hits);
  const persons=people.filter(p=>candidates.has(titleName(p.name)));
  const rows=directory.collections.filter(row=>candidates.has(titleName(row.name)));
  const ambiguous=hits.length>1||persons.length>1;
  const person=persons.length===1?persons[0]:undefined;
  const saved=person&&directory.mappings[person.id];
  const bound=saved?directory.collections.find(row=>row.id===saved):undefined;
  const unique=rows.length===1?rows[0]:undefined;
  const occupied=person&&unique&&Object.values(directory.mappings).includes(unique.id);
  const target=ambiguous?undefined:bound??(occupied?undefined:unique);
  return {target,persons,rows,ambiguous:ambiguous||(!target&&rows.length>1)};
}
