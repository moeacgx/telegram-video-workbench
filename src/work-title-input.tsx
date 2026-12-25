import {useEffect, useRef, useState} from 'react';
import {Button} from './ui';
import {isPlaceholderCollectionTitle, isUpdateTitle, isVideoFilename, workTitleDuration, workTitleParts} from './work-title';

type TitleProps = {
  title: string;
  busy: boolean;
  original: string;
  parts: ReturnType<typeof workTitleParts>;
  single: boolean;
  durations: number[];
  people: string[];
  outfits: string[];
  playstyles?: string[];
  onChange: (value: string) => void;
  album?: boolean;
  photoCount?: number;
};

export function WorkTitleInput({title, busy, original, parts, single, durations, people, outfits, playstyles = [], onChange, album = false, photoCount = 0}: TitleProps) {
  const input = useRef<HTMLInputElement>(null);
  const edited = useRef(false);
  const [tooLong, setTooLong] = useState(false);
  const positioned = useRef(false);
  const limit = album ? 200 : 300;
  const parsed = workTitleParts([title]);
  const selectedPeople = people.filter(name => !title.includes(name)).join('、') || people.join('、');
  const author = selectedPeople || parsed.author || parts.author;
  const duration = workTitleDuration(durations);
  const month = parsed.month || parts.month;
  const suggested = parsed.suggested || parts.suggested;
  const canRewrite = !album && (
    (single && (title === original || isUpdateTitle(title) || isVideoFilename(title)))
    || (!single && (isPlaceholderCollectionTitle(title) || title === original || isUpdateTitle(title) || isVideoFilename(title)))
  );

  useEffect(() => {
    if (busy || edited.current || !canRewrite || !suggested || suggested.length > 300 || title === suggested) return;
    edited.current = true;
    onChange(suggested);
  }, [busy, canRewrite, suggested, title, onChange]);

  function change(value: string) {
    setTooLong(false);
    edited.current = true;
    onChange(value);
  }

  function insert(value: string) {
    const field = input.current;
    if (!field || !value) return;
    const start = positioned.current ? field.selectionStart ?? title.length : title.length;
    const end = positioned.current ? field.selectionEnd ?? start : start;
    const left = title.slice(0, start).trimEnd();
    const right = title.slice(end).trimStart();
    const prefix = [left, value].filter(Boolean).join(' ');
    const next = [prefix, right].filter(Boolean).join(' ');
    if (next.length > limit) {
      setTooLong(true);
      return;
    }
    change(next);
    requestAnimationFrame(() => {
      field.focus();
      field.setSelectionRange(prefix.length, prefix.length);
    });
  }

  function shortcut(label: string, value: string, included = !!value && title.includes(value)) {
    return <Button key={label} type="button" className="small" disabled={busy || !value || included}
      onClick={() => insert(value)} title={included ? '标题已包含' + value : '插入' + label}>
      {label}{value && ' · ' + value}
    </Button>;
  }

  const outfitValue = outfits.filter(name => !title.includes(name)).join('、') || outfits.join('、');
  const playstyleValue = playstyles.filter(name => !title.includes(name)).join('、') || playstyles.join('、');

  return <div className="work-title">
    <label>{album ? '相册标题' : single ? '作品标题' : '合集标题'}
      <input ref={input} value={title} maxLength={limit} disabled={busy}
        onFocus={() => { positioned.current = true; }} onChange={event => change(event.target.value)}/>
    </label>
    {album ? <small>博主名称 + 年月 + 图片张数，最多 200 字</small> : <small>博主名称 + 视频时长 + 服装 + 动作1 + 动作2 + 最终形态</small>}
    <div className="title-shortcuts">
      {shortcut('博主', author)}
      {shortcut('年月', month)}
      {album && shortcut('张数', `${photoCount}张`, title.includes(`${photoCount}张`))}
      {!album && shortcut('时长', duration, title.match(/\d+分钟/g)?.includes(duration))}
      {!album && shortcut('服装', outfitValue)}
      {!album && !!playstyles.length && shortcut('玩法', playstyleValue)}
    </div>
    {tooLong && <small role="alert">插入后标题超过 {limit} 字，请先缩短标题。</small>}
  </div>;
}
