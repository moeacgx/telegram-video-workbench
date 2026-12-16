import {Button} from '../ui';
export function DraftsPage({versions,open}:{versions:Map<string,number>;open:(slot:string)=>void}){
  return versions.size?<ul className="route-list">{Array.from(versions,([slot,v])=><li key={slot}><strong>{slot==='collection'?'原合集':slot.startsWith('collection:')?`合集 ${slot.slice(11)}`:slot.slice(7)}</strong> {v?`第 ${v} 版`:'尚未保存'} <Button onClick={()=>open(slot)}>编辑</Button></li>)}</ul>:<a href="#/library">暂无草稿，前往素材库选片</a>;
}
