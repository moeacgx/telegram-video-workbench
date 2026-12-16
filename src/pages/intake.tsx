import {RecoveryPanel} from '../telegram-recovery';
export function IntakePage({onAssetsChanged}:{onAssetsChanged:()=>void}){return <div className="route-form"><p>采集后的中转视频都在 <a href="#/library">素材库</a>。这里用于中转频道漏录核对及 Bot 私聊补投，不是第二个素材库。</p><RecoveryPanel onAssetsChanged={onAssetsChanged}/></div>}
