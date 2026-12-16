import {TelegramIntake} from '../telegram-intake';
import type {ComponentProps} from 'react';
export function TasksPage(props:ComponentProps<typeof TelegramIntake>){return <TelegramIntake {...props} tasks/>}
