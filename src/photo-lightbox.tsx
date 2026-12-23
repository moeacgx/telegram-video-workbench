import {useEffect, useState} from 'react';
import {ChevronLeft, ChevronRight, Maximize2, Minimize2} from 'lucide-react';
import {Button, Modal} from './ui';
import {TelegramThumbnail, useTelegramPhoto, useTelegramPoster} from './telegram-thumbnail';
import {photoLightboxIndex} from './photo-preview';

export type PhotoLightboxItem = {
  assetId: string;
  title: string;
  messageId?: number;
  sourceName?: string;
  note?: string;
};

type PhotoLightboxProps = {
  items: PhotoLightboxItem[];
  index: number;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onIndexChange: (index: number) => void;
};

export function PhotoLightbox({items, index, open, onOpenChange, onIndexChange}: PhotoLightboxProps) {
  const current = items[index];
  const assetId = open ? current?.assetId : undefined;
  const [zoomed, setZoomed] = useState(false);
  const fullUrl = useTelegramPhoto(assetId);
  const posterUrl = useTelegramPoster(assetId);
  const currentId = current?.assetId;
  useEffect(() => {
    setZoomed(false);
  }, [currentId]);
  useEffect(() => {
    if (!open || !current) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const next = photoLightboxIndex(index, event.key, items.length);
      if (next === null) return;
      event.preventDefault();
      onIndexChange(next);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, current, index, items.length, onIndexChange]);
  if (!current) return null;

  const move = (delta: number) => {
    const next = photoLightboxIndex(index, delta < 0 ? 'ArrowLeft' : 'ArrowRight', items.length);
    if (next !== null) onIndexChange(next);
  };
  const image = fullUrl || posterUrl;
  const many = items.length > 1;
  const description = [
    current.messageId ? `消息 #${current.messageId}` : '',
    current.title,
    current.sourceName ?? '',
    current.note ?? '',
  ].filter(Boolean).join(' · ');

  return <Modal open={open} onOpenChange={value => { if (!value) onOpenChange(false); }}
    className="photo-lightbox" label={`第 ${index + 1} / ${items.length} 张`} description={description}>
    <div className="photo-lightbox-toolbar">
      {many && <div className="photo-lightbox-nav" role="group" aria-label="切换相册图片">
        <Button className="small" onClick={() => move(-1)} aria-label="上一张"><ChevronLeft size={14}/>上一张</Button>
        <Button className="small" onClick={() => move(1)} aria-label="下一张">下一张<ChevronRight size={14}/></Button>
      </div>}
      <span className="grow"/>
      <Button className="small" aria-pressed={zoomed} aria-label={zoomed ? '切换到适应屏幕' : '切换到 1:1 原始大小'}
        onClick={() => setZoomed(value => !value)}>
        {zoomed ? <Minimize2 size={14}/> : <Maximize2 size={14}/>}
        {zoomed ? '适应屏幕' : '1:1 原始大小'}
      </Button>
    </div>
    <div className={`photo-lightbox-stage ${zoomed ? 'is-zoomed' : ''}`}>
      {image
        ? <button type="button" className="photo-lightbox-image-toggle"
            onClick={() => setZoomed(value => !value)}
            aria-label={zoomed ? '适应屏幕显示' : '1:1 原始大小查看'}
            title={zoomed ? '点击恢复适应屏幕' : '点击按 1:1 原始大小查看'}>
            <img className="photo-lightbox-image" src={image} alt={current.title} draggable={false}/>
          </button>
        : <div className="photo-lightbox-empty" role="status"><i className="spinner"/>正在加载清晰大图…</div>}
    </div>
    <div className="photo-lightbox-foot">
      <small>{many ? '← → 切换图片 · Esc 关闭 · 点击图片切换 1:1 / 适应屏幕' : '点击图片切换 1:1 / 适应屏幕 · Esc 关闭'}</small>
      {many && <div className="photo-lightbox-strip" aria-label="相册图片">
        {items.map((item, i) => <button key={item.assetId} type="button"
          className={`photo-lightbox-thumb ${i === index ? 'is-active' : ''}`}
          aria-label={`第 ${i + 1} 张 ${item.title}`} aria-current={i === index ? 'true' : undefined}
          onClick={() => onIndexChange(i)}>
          <TelegramThumbnail assetId={item.assetId}/>
        </button>)}
      </div>}
    </div>
  </Modal>;
}
