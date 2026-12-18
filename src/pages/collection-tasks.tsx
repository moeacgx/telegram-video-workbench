import {TelegramIntake} from '../telegram-intake';
import {RecoveryPanel} from '../telegram-recovery';
import type {ComponentProps} from 'react';
export function TasksPage(props:ComponentProps<typeof TelegramIntake>){
  return <>
    <details className="task-recovery" open={props.query.get('recovery')==='true'}>
      <summary>中转核对与 Bot 私聊补录</summary>
      <RecoveryPanel onAssetsChanged={props.onAssetsChanged}/>
    </details>
    <TelegramIntake {...props} tasks/>
  </>;
}
