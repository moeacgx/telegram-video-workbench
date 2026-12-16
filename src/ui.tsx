import * as Dialog from '@radix-ui/react-dialog';
import { Slot } from '@radix-ui/react-slot';
import {X} from 'lucide-react';
import type {ComponentProps, ReactNode} from 'react';

// Local shadcn-style primitives, adapted to the editing surface.
export function Button({asChild,variant='outline',className='',...props}:ComponentProps<'button'>&{asChild?:boolean;variant?:'outline'|'primary'|'ghost'}){
  const Comp=asChild?Slot:'button';return <Comp data-slot="button" className={`button ${variant} ${className}`} {...props}/>;
}
/**
 * Radix dialog. `trigger` opens it declaratively; pass `open`/`onOpenChange`
 * instead when the app owns the state (the workbench and player dialogs do).
 */
export function Modal({label,description,trigger,children,open,onOpenChange,className=''}: {
  label:string;description:string;trigger?:ReactNode;children:ReactNode;
  open?:boolean;onOpenChange?:(open:boolean)=>void;className?:string;
}){
  return <Dialog.Root open={open} onOpenChange={onOpenChange}>
    {trigger&&<Dialog.Trigger asChild>{trigger}</Dialog.Trigger>}
    <Dialog.Portal><Dialog.Overlay className="overlay"/><Dialog.Content className={`dialog ${className}`}>
      <Dialog.Title>{label}</Dialog.Title>
      <Dialog.Description>{description}</Dialog.Description>
      <Dialog.Close asChild><Button className="dialog-close icon" aria-label="关闭"><X size={17}/></Button></Dialog.Close>
      {children}
    </Dialog.Content></Dialog.Portal>
  </Dialog.Root>;
}
