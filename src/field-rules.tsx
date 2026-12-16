import {useEffect, useState} from 'react';
import type {FormEvent, ReactNode} from 'react';
import {FlaskConical, SlidersHorizontal} from 'lucide-react';
import {Button, Modal} from './ui';
import {
  applyFieldBatch, previewFieldBatch, previewFieldSample, readFieldCatalog, saveFieldCatalog,
} from './field-rules-api';
import type {
  BatchApply, BatchPreview, FieldCatalog, FieldDefinition, FieldEvidence, FieldInput, FieldOption, FieldRule,
  FieldValue, MatchPreview, PreviewedAsset, SampleInput,
} from './field-rules-api';

const inputLabels: Record<FieldInput, string> = {
  source_text: '源消息原文', source_title: '源标题', current_title: '现标题',
};
const kindLabels = {text: '文本', enum: '选项', date: '日期'};
const immutableFields = ['category', 'tag', 'person', 'playstyle', 'outfit', 'source_updated_on'];
const actions = 'flex flex-wrap items-center gap-2';
const panel = 'min-w-0 rounded-lg border border-[var(--line)] p-3';
const columns = 'grid gap-3 sm:grid-cols-2';
const subtle = 'text-sm text-[var(--ink-3)]';

function describeError(reason: unknown) {
  return reason instanceof Error ? reason.message : '字段规则暂时不可用。';
}

function sourceName(catalog: FieldCatalog, id: string | null, globalLabel: string) {
  return id === null ? globalLabel : catalog.sources.find(source => source.id === id)?.name ?? `${id}（来源已移除）`;
}

export function describeFieldValue(field: FieldDefinition | undefined, value: FieldValue | undefined) {
  if (value === undefined || value === null || Array.isArray(value) && !value.length) return '空';
  const name = (item: string) => field?.options.find(option => option.id === item)?.label ?? item;
  return Array.isArray(value) ? value.map(name).join('、') : name(value);
}

function SourceSelect({catalog, value, onChange}: {
  catalog: FieldCatalog; value: string | null; onChange: (id: string | null) => void;
}) {
  return <select value={value ?? ''} onChange={event => onChange(event.target.value || null)}>
    <option value="">全局</option>
    {value && !catalog.sources.some(source => source.id === value) &&
      <option value={value}>{sourceName(catalog, value, '')}</option>}
    {catalog.sources.map(source => <option key={source.id} value={source.id}>{source.name}</option>)}
  </select>;
}

function EvidenceLine({evidence, catalog}: {evidence: FieldEvidence; catalog: FieldCatalog}) {
  const rule = catalog.rules.find(rule => rule.id === evidence.ruleId);
  return <div className="min-w-0 wrap-anywhere text-sm">
    <blockquote className="m-0 border-l-2 border-[var(--primary)] pl-2 whitespace-pre-wrap">{evidence.matchedText}</blockquote>
    <small>{inputLabels[evidence.input]} · {sourceName(catalog, evidence.ruleSourceId, '全局规则')}
      {rule ? ` · ${rule.kind === 'keyword' ? '关键词' : '正则'}「${rule.pattern}」` : ` · 规则 ${evidence.ruleId}`}
    </small>
  </div>;
}

function MatchResults({result, catalog, batch}: {result: MatchPreview; catalog: FieldCatalog; batch?: PreviewedAsset}) {
  const entries = Object.entries(result.candidates);
  return <div className="grid min-w-0 gap-2">
    {!entries.length && <p className={subtle}>没有可用的候选值。</p>}
    {entries.map(([key, candidate]) => {
      const field = catalog.fields[key];
      return <div key={key} className="min-w-0 border-b border-[var(--line)] pb-2 wrap-anywhere">
        <strong>{field?.label ?? key} · {describeFieldValue(field, candidate.value)}</strong>
        {batch && <p className={subtle}>当前值 {describeFieldValue(field, batch.current[key]?.value)}</p>}
        {candidate.locked ? <p className={subtle}>人工锁定 · 保留当前值</p> :
          result.incompleteFields.includes(key) ? <p className={subtle}>匹配未完成 · 保留当前值</p> :
            batch && !batch.applicable.includes(key) && <p className={subtle}>与已保存结果一致</p>}
        {candidate.evidence.map(evidence => <EvidenceLine key={evidence.ruleId} evidence={evidence} catalog={catalog}/>)}
      </div>;
    })}
    {result.diagnostics.length > 0 && <ul className="grid gap-2 wrap-anywhere">
      {result.diagnostics.map((diagnostic, index) => <li key={index}>
        <p>{diagnostic.fieldKey ? `${catalog.fields[diagnostic.fieldKey]?.label ?? diagnostic.fieldKey} · ` : ''}{diagnostic.message}
          {diagnostic.locked && '（人工锁定）'}</p>
        {diagnostic.evidence ? <EvidenceLine evidence={diagnostic.evidence} catalog={catalog}/> :
          diagnostic.ruleId && <small>规则 {diagnostic.ruleId}</small>}
      </li>)}
    </ul>}
    {result.hits.length > 0 && <details><summary className="cursor-pointer">全部命中（{result.hits.length}）</summary>
      <ul className="grid gap-2 pt-2">{result.hits.map(hit => <li key={hit.evidence.ruleId}>
        <p>{catalog.fields[hit.fieldKey]?.label ?? hit.fieldKey} · {describeFieldValue(catalog.fields[hit.fieldKey], hit.value)}</p>
        <EvidenceLine evidence={hit.evidence} catalog={catalog}/>
      </li>)}</ul>
    </details>}
  </div>;
}

function useCatalog() {
  const [catalog, setCatalog] = useState<FieldCatalog | null>(null);
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError('');
    setCatalog(null);
    readFieldCatalog(controller.signal).then(value => {
      if (!controller.signal.aborted) setCatalog(value);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(describeError(reason));
    });
    return () => controller.abort();
  }, [reload]);
  return {catalog, error, retry: () => setReload(n => n + 1)};
}

function CatalogLoader({children}: {children: (catalog: FieldCatalog, reload: () => void) => ReactNode}) {
  const {catalog, error, retry} = useCatalog();
  if (!catalog) return error ? <div role="alert">{error} <Button onClick={retry}>重新读取</Button></div>
    : <p role="status">正在读取字段与规则…</p>;
  return children(catalog, retry);
}

export function FieldRulesSettings() {
  return <Modal label="字段与规则" description="管理工作台共用的字段、选项和自动提取规则。"
    trigger={<Button type="button" variant="ghost"><SlidersHorizontal size={15}/>字段与规则</Button>}>
    <CatalogLoader>{(catalog, reload) => <CatalogEditor initial={catalog} reload={reload}/>}</CatalogLoader>
  </Modal>;
}

function CatalogEditor({initial, reload}: {initial: FieldCatalog; reload: () => void}) {
  const [saved, setSaved] = useState(initial);
  const [draft, setDraft] = useState(initial);
  const [tab, setTab] = useState<'fields' | 'rules' | 'sample'>('fields');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const dirty = draft !== saved;

  async function save(event: FormEvent) {
    event.preventDefault();
    if (busy || !dirty) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const result = await saveFieldCatalog(draft);
      setSaved(result);
      setDraft(result);
      setNotice('共用字段与规则已保存。');
    } catch (reason) {
      setError(describeError(reason));
    } finally {
      setBusy(false);
    }
  }

  return <div className="route-form">
    <div className={actions} role="group" aria-label="字段与规则设置">
      <Button type="button" variant={tab === 'fields' ? 'primary' : 'outline'} aria-pressed={tab === 'fields'}
        onClick={() => setTab('fields')}>字段与选项</Button>
      <Button type="button" variant={tab === 'rules' ? 'primary' : 'outline'} aria-pressed={tab === 'rules'}
        onClick={() => setTab('rules')}>匹配规则</Button>
      <Button type="button" variant={tab === 'sample' ? 'primary' : 'outline'} aria-pressed={tab === 'sample'}
        onClick={() => setTab('sample')}>样例试跑</Button>
    </div>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {tab === 'sample' ? <SampleTrial catalog={saved} disabled={dirty || busy}/> :
      <form className="route-form" onSubmit={save}>
        <fieldset className="route-form" disabled={busy}>
          {tab === 'fields' ? <FieldDefinitions draft={draft} saved={saved} change={fields => setDraft({...draft, fields})}/>
            : <RuleDefinitions catalog={draft} change={rules => setDraft({...draft, rules})}/>}
        </fieldset>
        <div className={actions}>
          <Button type="submit" variant="primary" disabled={!dirty || busy}>{busy ? '正在保存…' : '保存共用设置'}</Button>
          {dirty ? <Button type="button" disabled={busy} onClick={() => {setDraft(saved); setError(''); setNotice('');}}>撤销未保存变更</Button>
            : <Button type="button" disabled={busy} onClick={reload}>读取最新配置</Button>}
        </div>
      </form>}
  </div>;
}

function FieldDefinitions({draft, saved, change}: {
  draft: FieldCatalog; saved: FieldCatalog; change: (fields: FieldCatalog['fields']) => void;
}) {
  const [active, setActive] = useState('category');
  const [newKey, setNewKey] = useState('');
  const field = draft.fields[active];
  const isFixed = immutableFields.includes(active) || Object.hasOwn(saved.fields, active);
  const proposedKey = newKey.trim();
  const validKey = /^[a-z][a-z0-9_]{0,63}$/.test(proposedKey) && !Object.hasOwn(draft.fields, proposedKey);

  function edit(update: Partial<FieldDefinition>) {
    change({...draft.fields, [active]: {...field, ...update}});
  }

  return <>
    <label>选择字段<select value={field ? active : ''} onChange={event => setActive(event.target.value)}>
      {!field && <option value="">请选择</option>}
      {Object.entries(draft.fields).map(([key, value]) => <option key={key} value={key}>{value.label || key} · {key}</option>)}
    </select></label>
    {field && <div className={`${panel} route-form`}>
      <div className={columns}>
        <label>显示名称<input required maxLength={100} value={field.label} onChange={event => edit({label: event.target.value})}/></label>
        <label>类型<select disabled={isFixed} value={field.kind} onChange={event => {
          const kind = event.target.value as FieldDefinition['kind'];
          edit({kind, options: kind === 'enum' ? field.options : [], multiple: kind !== 'date' && field.multiple});
        }}>{Object.entries(kindLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      </div>
      {field.kind !== 'date' && <label className="flex! items-center gap-2!">
        <input type="checkbox" disabled={isFixed} checked={field.multiple} onChange={event => edit({multiple: event.target.checked})}/> 允许多个值
      </label>}
      {field.kind === 'enum' && <OptionDefinitions key={active} options={field.options} change={options => edit({options})}/>}
      {!isFixed && <div><Button type="button" onClick={() => {
        change(Object.fromEntries(Object.entries(draft.fields).filter(([key]) => key !== active)));
        setActive('category');
      }}>移除新字段</Button></div>}
    </div>}
    <div className={`${panel} ${actions} items-end`}>
      <label>新字段机器键<input value={newKey} maxLength={64} placeholder="scene" onChange={event => setNewKey(event.target.value)}/></label>
      <Button type="button" disabled={!validKey || Object.keys(draft.fields).length >= 64} onClick={() => {
        change({...draft.fields, [proposedKey]: {label: '', kind: 'text', multiple: false, options: []}});
        setActive(proposedKey);
        setNewKey('');
      }}>新增字段</Button>
      <small className="basis-full">小写字母开头，可用数字和下划线。保存后机器键、类型和多值设置固定。</small>
    </div>
  </>;
}

function OptionDefinitions({options, change}: {options: FieldOption[]; change: (options: FieldOption[]) => void}) {
  const [active, setActive] = useState(0);
  const option = options[active];
  const edit = (update: Partial<FieldOption>) => change(options.map((item, index) => index === active ? {...item, ...update} : item));
  return <div className="route-form">
    <div className={actions}>
      <label>选择选项<select value={option ? active : ''} onChange={event => setActive(Number(event.target.value))}>
        {!option && <option value="">尚无选项</option>}
        {options.map((row, index) => <option key={index} value={index}>{row.label || row.id || '新选项'}{row.id && ` · ${row.id}`}</option>)}
      </select></label>
      <Button type="button" className="self-end" disabled={options.length >= 200} onClick={() => {
        change([...options, {id: '', label: '', aliases: []}]);
        setActive(options.length);
      }}>新增选项</Button>
    </div>
    {option && <>
      <div className={columns}>
        <label>选项 ID<input required maxLength={64} value={option.id} onChange={event => edit({id: event.target.value})}/></label>
        <label>选项名称<input required maxLength={100} value={option.label} onChange={event => edit({label: event.target.value})}/></label>
      </div>
      <label>别名（每行一个）<textarea rows={2} value={option.aliases.join('\n')}
        onChange={event => edit({aliases: event.target.value.split('\n')})}/></label>
      <div><Button type="button" onClick={() => {change(options.filter((_, index) => index !== active)); setActive(0);}}>从配置移除选项</Button></div>
    </>}
  </div>;
}

function RuleDefinitions({catalog, change}: {catalog: FieldCatalog; change: (rules: FieldRule[]) => void}) {
  const [active, setActive] = useState(catalog.rules[0]?.id ?? '');
  const rule = catalog.rules.find(item => item.id === active);
  const edit = (update: Partial<FieldRule>) => change(catalog.rules.map(item => item.id === active ? {...item, ...update} : item));
  return <>
    <div className={actions}>
      <label className="flex-1">选择匹配规则<select value={rule?.id ?? ''} onChange={event => setActive(event.target.value)}>
        {!rule && <option value="">{catalog.rules.length ? '请选择' : '尚无匹配规则'}</option>}
        {catalog.rules.map(item => <option key={item.id} value={item.id}>{catalog.fields[item.fieldKey]?.label ?? item.fieldKey}
          {' · '}{sourceName(catalog, item.sourceId, '全局')} · {item.pattern || '新规则'}</option>)}
      </select></label>
      <Button type="button" className="self-end" disabled={catalog.rules.length >= 256} onClick={() => {
        const id = crypto.randomUUID();
        change([...catalog.rules, {id, fieldKey: 'category', kind: 'keyword', pattern: '', input: 'source_text',
          sourceId: null, priority: 0, value: null}]);
        setActive(id);
      }}>新增规则</Button>
    </div>
    {rule && <div className={`${panel} route-form`}>
      <div className={columns}>
        <label>目标字段<select value={rule.fieldKey} onChange={event => edit({fieldKey: event.target.value})}>
          {Object.entries(catalog.fields).map(([key, field]) => <option key={key} value={key}>{field.label || key}</option>)}
        </select></label>
        <label>规则作用域<SourceSelect catalog={catalog} value={rule.sourceId} onChange={sourceId => edit({sourceId})}/></label>
        <label>读取输入<select value={rule.input} onChange={event => edit({input: event.target.value as FieldInput})}>
          {Object.entries(inputLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <label>匹配方式<select value={rule.kind} onChange={event => edit({kind: event.target.value as FieldRule['kind']})}>
          <option value="keyword">关键词</option><option value="regex">正则表达式</option>
        </select></label>
      </div>
      <label>{rule.kind === 'regex' ? '正则表达式' : '关键词'}<input required maxLength={512} value={rule.pattern}
        onChange={event => edit({pattern: event.target.value})}/></label>
      <div className={columns}>
        <label>固定值（可留空）<input maxLength={300} value={rule.value ?? ''}
          onChange={event => edit({value: event.target.value || null})}/></label>
        <label>优先级<input type="number" min={-1000000} max={1000000} step={1} value={rule.priority}
          onChange={event => edit({priority: Number(event.target.value)})}/></label>
      </div>
      <small>优先级较大的规则先匹配。同优先级时，该来源的规则优先。固定值留空时使用命中的原文或正则分组。</small>
      {rule.kind === 'regex' && <small>可用命名分组 value 提取值，日期也支持 year、month、day 分组。</small>}
      <div><Button type="button" onClick={() => {change(catalog.rules.filter(item => item.id !== active)); setActive('');}}>从配置移除规则</Button></div>
    </div>}
  </>;
}

function SampleTrial({catalog, disabled}: {catalog: FieldCatalog; disabled: boolean}) {
  const [input, setInput] = useState<SampleInput>({sourceId: null, sourceText: '', sourceTitle: '', currentTitle: ''});
  const [result, setResult] = useState<MatchPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const edit = (update: Partial<SampleInput>) => {setInput({...input, ...update}); setResult(null); setError('');};

  async function run(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setResult(null);
    setError('');
    try {
      const response = await previewFieldSample(input);
      if (response.catalogRevision !== catalog.revision) throw new Error('共用设置已变更，请读取最新配置后再试跑。');
      setResult(response);
    } catch (reason) {
      setError(describeError(reason));
    } finally {
      setBusy(false);
    }
  }

  return <form className="route-form" onSubmit={run}>
    <fieldset className="route-form" disabled={busy || disabled}>
      <label>样例来源<SourceSelect catalog={catalog} value={input.sourceId} onChange={sourceId => edit({sourceId})}/></label>
      <label>源消息原文<textarea rows={3} maxLength={8192} value={input.sourceText}
        onChange={event => edit({sourceText: event.target.value})}/></label>
      <div className={columns}>
        <label>源标题<input maxLength={8192} value={input.sourceTitle} onChange={event => edit({sourceTitle: event.target.value})}/></label>
        <label>现标题<input maxLength={8192} value={input.currentTitle} onChange={event => edit({currentTitle: event.target.value})}/></label>
      </div>
      <div><Button type="submit" variant="primary" disabled={![input.sourceText, input.sourceTitle, input.currentTitle].some(text => text.trim())}>
        {busy ? '正在试跑…' : '试跑样例'}
      </Button></div>
    </fieldset>
    {disabled && <p role="status">请先保存共用设置，再试跑样例。</p>}
    {error && <p role="alert">{error}</p>}
    {result && <MatchResults result={result} catalog={catalog}/>}
  </form>;
}

export type FieldBatchAsset = {id: string; title: string};

export function FieldRulesBatch({assets}: {assets: FieldBatchAsset[]}) {
  return <Modal label="试跑已选素材" description="核对每条素材的候选、命中原文和人工锁，再应用到素材。"
    trigger={<Button type="button" className="small" disabled={!assets.length}><FlaskConical size={14}/>试跑字段</Button>}>
    <CatalogLoader>{(catalog, reload) => <BatchTrial key={JSON.stringify(assets.map(asset => asset.id))}
      catalog={catalog} assets={assets} reload={reload}/>}</CatalogLoader>
  </Modal>;
}

function BatchTrial({catalog, assets, reload}: {catalog: FieldCatalog; assets: FieldBatchAsset[]; reload: () => void}) {
  const [preview, setPreview] = useState<BatchPreview | null>(null);
  const [applied, setApplied] = useState<BatchApply | null>(null);
  const [busy, setBusy] = useState<'preview' | 'apply' | null>(null);
  const [error, setError] = useState('');
  const validBatch = assets.length > 0 && assets.length <= catalog.maxBatch;
  const applicable = (preview?.items ?? []).filter((item): item is PreviewedAsset =>
    item.status === 'previewed' && item.applicable.length > 0);
  const names = new Map(assets.map(asset => [asset.id, asset.title]));

  async function run() {
    setPreview(null);
    setApplied(null);
    setError('');
    setBusy('preview');
    try {
      const trial = await previewFieldBatch(assets.map(asset => asset.id));
      if (trial.catalogRevision !== catalog.revision) throw new Error('共用设置已变更，请读取最新配置后再试跑。');
      setPreview(trial);
    } catch (reason) {
      setError(describeError(reason));
    } finally {
      setBusy(null);
    }
  }

  async function apply() {
    if (!preview) return;
    setBusy('apply');
    setError('');
    try {
      setApplied(await applyFieldBatch(preview.catalogRevision, applicable));
    } catch (reason) {
      setError(describeError(reason));
      setPreview(null);
    } finally {
      setBusy(null);
    }
  }

  return <div className="route-form">
    <p>已选 {assets.length} 条素材{validBatch ? '' : `，单批次最多 ${catalog.maxBatch} 条`}。</p>
    <div className={actions}>
      <Button type="button" disabled={!!busy || !validBatch} onClick={() => void run()}>
        {busy === 'preview' ? '正在试跑…' : preview ? '重新试跑' : '试跑已选素材'}
      </Button>
      <Button type="button" variant="primary" disabled={!!busy || !!applied || !applicable.length} onClick={() => void apply()}>
        {busy === 'apply' ? '正在应用…' : applicable.length ? `应用到 ${applicable.length} 条素材` : '应用候选值'}
      </Button>
      {error && <Button type="button" disabled={!!busy} onClick={reload}>读取最新配置</Button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {applied && <div className={panel} role="status">
      <p>已应用 {applied.items.filter(row => row.status === 'applied').length} 条素材。</p>
      <ul>{applied.items.map(row => <li key={row.assetId} className="wrap-anywhere">
        <strong>{names.get(row.assetId) ?? row.assetId}</strong>{' · '}
        {'detail' in row ? row.detail : row.applied.length ? row.applied.map(key => catalog.fields[key]?.label ?? key).join('、') : '字段已是最新值'}
      </li>)}</ul>
    </div>}
    {preview && <ul className="grid gap-2" aria-label="试跑结果">
      {preview.items.map(item => <li key={item.assetId} className={`${panel} wrap-anywhere`}>
        {item.status !== 'previewed' ? <p><strong>{names.get(item.assetId) ?? item.assetId}</strong> · {item.detail}</p> :
          <details open={preview.items.length === 1 ? true : undefined}>
            <summary className="cursor-pointer">
              <strong>{item.title || names.get(item.assetId)}</strong>{' · '}{sourceName(catalog, item.sourceId, '无指定来源')}
              {' · '}{Object.keys(item.candidates).length} 项候选 · {item.applicable.length} 项可应用
              {item.diagnostics.length > 0 && ` · ${item.diagnostics.length} 条诊断`}
            </summary>
            <div className="pt-2"><MatchResults result={item} catalog={catalog} batch={item}/></div>
          </details>}
      </li>)}
    </ul>}
  </div>;
}
