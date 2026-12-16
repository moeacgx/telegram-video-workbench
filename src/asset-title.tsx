import {useEffect, useState} from 'react';
import {startAssetTitleRequest} from './asset-title-state';
import type {AssetTitleSnapshot, AssetTitleSync} from './asset-title-state';
import {Button} from './ui';

type AssetTitle = AssetTitleSync & {sourceText: string | null};

export function AssetTitleStatus({value}: {value: AssetTitleSync | null | undefined}) {
  if (!value || value.syncState === 'idle') return null;
  const label = {
    pending: '标题待同步',
    needs_reconcile: '标题待对账',
    synced: '标题已同步',
  }[value.syncState];
  return <span className="tag" title={value.error ?? undefined}>{label}</span>;
}

type EditorProps = {
  assetId: string;
  current: AssetTitleSync | undefined;
  disabled?: boolean;
  onChange: (assetId: string, title: AssetTitleSnapshot, sourceText: string | null) => void;
};

export function AssetTitleEditor(props: EditorProps) {
  return <AssetTitleForm key={props.assetId} {...props}/>;
}

function AssetTitleForm({assetId, current, disabled, onChange}: EditorProps) {
  const [edit, setEdit] = useState<{text: string; revision: number} | null>(null);
  const [busy, setBusy] = useState(false);
  const [reading, setReading] = useState(true);
  const [readable, setReadable] = useState(false);
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  const path = `/api/assets/${encodeURIComponent(assetId)}/title`;

  useEffect(() => {
    const controller = new AbortController();
    const request = startAssetTitleRequest();
    setReading(true);
    setError('');
    fetch(path, {cache: 'no-store', signal: controller.signal}).then(async response => {
      const body = await response.json().catch(() => null);
      if (controller.signal.aborted) return;
      if (!response.ok || !body) throw new Error(typeof body?.detail === 'string' ? body.detail
        : response.status === 401 ? '请先登录工作台。' : '素材标题暂时无法读取。');
      const value: AssetTitle = body;
      onChange(assetId, {value, request}, value.sourceText);
      setReadable(true);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '素材标题暂时无法读取。');
    }).finally(() => {
      if (!controller.signal.aborted) setReading(false);
    });
    return () => controller.abort();
  }, [assetId, onChange, path, reload]);

  async function submit(method: 'PUT' | 'POST') {
    if (!current || !readable || busy || reading || disabled) return;
    const request = startAssetTitleRequest();
    setBusy(true);
    setError('');
    try {
      const response = await fetch(method === 'PUT' ? path : `${path}/retry`, {
        method,
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(method === 'PUT'
          ? {baseRevision: edit?.revision ?? current.revision, title: input.trim()}
          : {baseRevision: current.revision}),
      });
      const value = await response.json().catch(() => null);
      if (response.status === 409 && value?.current) {
        onChange(assetId, {value: value.current, request}, value.current.sourceText);
        if (method === 'PUT') setEdit(previous => previous && {...previous, revision: value.current.revision});
        setError('服务器上的素材标题版本已变更，请比较后再操作。');
        return;
      }
      if (!response.ok || !value) throw new Error(typeof value?.detail === 'string' ? value.detail : '素材标题操作失败。');
      // 切换素材后，已提交的写入仍按发出时的素材 ID 更新列表。
      onChange(assetId, {value, request}, value.sourceText);
      if (method === 'PUT') setEdit(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '素材标题操作失败。');
    } finally {
      setBusy(false);
    }
  }

  const input = edit?.text ?? current?.title ?? '';
  const dirty = !!current && input.trim() !== current.title;
  const recoverable = current?.syncState === 'pending' || current?.syncState === 'needs_reconcile';
  const locked = disabled || busy || reading;
  if (!current || !readable) return error ? <div role="alert">{error} <Button type="button" onClick={() => setReload(n => n + 1)}>重新读取</Button></div>
    : <p role="status">正在读取素材标题…</p>;

  return <div className="editor-strip">
    <label>素材标题<input value={input} maxLength={1024} disabled={locked} onChange={e => {
      const text=e.target.value;
      setEdit(previous => text===current.title ? null : {text,revision:previous?.revision??current.revision});
    }}/></label>
    <div>
      <Button type="button" disabled={locked || !dirty || !input.trim()} onClick={() => void submit('PUT')}>保存素材标题</Button>{' '}
      {recoverable && <Button type="button" disabled={locked} onClick={() => void submit('POST')}>
        {current.syncState === 'needs_reconcile' ? '核对中转回执' : '重试同步'}
      </Button>}{' '}
      <Button type="button" disabled={locked || dirty} onClick={() => {setEdit(null); setReload(n => n + 1)}}>刷新状态</Button>
    </div>
    <p role="status"><AssetTitleStatus value={current}/>{current.error && <> · {current.error}</>}</p>
    {error && <p role="alert">{error}{dirty && <> 当前保存的标题为「{current.title}」。</>}</p>}
  </div>;
}
