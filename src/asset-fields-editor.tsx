import {useEffect, useState} from 'react';
import {Button, Modal} from './ui';
import {readAssetFields, readFieldCatalog, saveAssetField} from './field-rules-api';
import type {AssetFields, FieldCatalog, FieldDefinition, FieldValue} from './field-rules-api';
import {describeFieldValue} from './field-rules';

export function AssetFieldsEditor({assetId}: {assetId: string}) {
  return <Modal label="素材字段" description="保存或清空字段后会加上人工锁。"
    trigger={<Button type="button" className="small">素材字段</Button>}>
    <ManualFields key={assetId} assetId={assetId}/>
  </Modal>;
}

function ManualFields({assetId}: {assetId: string}) {
  const [catalog, setCatalog] = useState<FieldCatalog | null>(null);
  const [current, setCurrent] = useState<AssetFields | null>(null);
  const [active, setActive] = useState('category');
  const [edited, setEdited] = useState<FieldValue | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([readFieldCatalog(controller.signal), readAssetFields(assetId, controller.signal)]).then(([fields, state]) => {
      if (controller.signal.aborted) return;
      setCatalog(fields);
      setCurrent(state);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '素材字段暂时无法读取。');
    });
    return () => controller.abort();
  }, [assetId, reload]);

  function refresh() {
    setCatalog(null);
    setCurrent(null);
    setEdited(undefined);
    setError('');
    setNotice('');
    setReload(n => n + 1);
  }

  async function write(value: FieldValue) {
    if (!current) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      setCurrent(await saveAssetField(assetId, active, current.revision, value));
      setEdited(undefined);
      setNotice(value === null ? '字段已清空并锁定。' : '字段已保存并锁定。');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '素材字段暂时无法保存。');
    } finally {
      setBusy(false);
    }
  }

  if (!catalog || !current) return error ? <p role="alert">{error} <Button onClick={refresh}>重新读取</Button></p>
    : <p role="status">正在读取素材字段…</p>;
  const field = catalog.fields[active];
  const stored = current.fields[active];
  const value = edited === undefined ? stored?.value ?? null : edited;
  const normalized = typeof value === 'string' ? value.trim() : value?.map(item => item.trim()).filter(Boolean) ?? null;
  const selectable = field.kind !== 'enum' || (Array.isArray(normalized) ? normalized : [normalized])
    .every(item => field.options.some(option => option.id === item));
  const canSave = selectable && !!normalized?.length && (edited !== undefined || !stored?.locked);

  return <form className="route-form" onSubmit={event => {
    event.preventDefault();
    if (canSave) void write(normalized);
  }}>
    <fieldset disabled={busy} className="route-form">
      <label>字段<select value={active} onChange={event => {setActive(event.target.value); setEdited(undefined); setNotice('');}}>
        {Object.entries(catalog.fields).map(([key, definition]) => <option key={key} value={key}>{definition.label}</option>)}
      </select></label>
      <p>当前值 {describeFieldValue(field, stored?.value)}{stored?.locked && ' · 人工锁定'}</p>
      <ManualValue field={field} value={value} change={setEdited}/>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" variant="primary" disabled={!canSave}>保存并锁定</Button>
        <Button type="button" disabled={stored?.value === null && stored.locked}
          onClick={() => void write(null)}>清空并锁定</Button>
        <Button type="button" onClick={refresh}>重新读取</Button>
      </div>
    </fieldset>
    {busy && <p role="status">正在保存素材字段…</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
  </form>;
}

function ManualValue({field, value, change}: {field: FieldDefinition; value: FieldValue; change: (v: FieldValue) => void}) {
  if (field.kind === 'enum') {
    if (!field.options.length) return <p>此字段尚未配置选项，可在「字段与规则」中添加。</p>;
    return <label>{field.multiple ? '选项（可多选）' : '选项'}
      <select multiple={field.multiple} className={field.multiple ? 'min-h-28' : undefined}
        value={field.multiple ? Array.isArray(value) ? value : [] : typeof value === 'string' ? value : ''}
        onChange={event => change(field.multiple ? Array.from(event.target.selectedOptions, option => option.value)
          : event.target.value || null)}>
        {!field.multiple && <option value="">请选择</option>}
        {field.options.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
      </select>
    </label>;
  }
  if (field.multiple) return <label>字段值（每行一个）
    <textarea rows={3} value={Array.isArray(value) ? value.join('\n') : value ?? ''}
      onChange={event => change(event.target.value.split('\n'))}/>
  </label>;
  return <label>字段值<input type={field.kind === 'date' ? 'date' : 'text'} maxLength={8192}
    value={typeof value === 'string' ? value : ''} onChange={event => change(event.target.value)}/></label>;
}
