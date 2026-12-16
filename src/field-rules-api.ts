export type FieldInput = 'source_text' | 'source_title' | 'current_title';
export type FieldValue = string | string[] | null;
export type FieldOption = {id: string; label: string; aliases: string[]};
export type FieldDefinition = {
  label: string; kind: 'text' | 'enum' | 'date'; multiple: boolean; options: FieldOption[];
};
export type FieldRule = {
  id: string; fieldKey: string; kind: 'keyword' | 'regex'; pattern: string; input: FieldInput;
  sourceId: string | null; priority: number; value: string | null;
};
export type FieldCatalog = {
  revision: number; maxBatch: number; fields: Record<string, FieldDefinition>; rules: FieldRule[];
  sources: {id: string; name: string}[];
};
export type FieldEvidence = {
  ruleId: string; input: FieldInput; sourceId: string | null; ruleSourceId: string | null;
  matchedText: string; span: [number, number];
};
type FieldState = {value: FieldValue; locked: boolean; evidence: FieldEvidence[]};
export type AssetFields = {revision: number; fields: Record<string, FieldState>};
export type MatchPreview = {
  candidates: Record<string, FieldState>;
  hits: {fieldKey: string; value: string; evidence: FieldEvidence}[];
  diagnostics: {code: string; message: string; ruleId: string | null; fieldKey: string | null;
    locked: boolean; evidence: FieldEvidence | null}[];
  incompleteFields: string[];
};
export type SampleInput = {sourceId: string | null; sourceText: string; sourceTitle: string; currentTitle: string};
export type PreviewedAsset = MatchPreview & {
  assetId: string; status: 'previewed'; revision: number; proof: string; title: string; sourceId: string | null;
  applicable: string[]; current: Record<string, FieldState>;
};
export type BatchError = {assetId: string; status: 'conflict' | 'forbidden' | 'missing'; detail: string};
export type BatchPreview = {catalogRevision: number; items: (PreviewedAsset | BatchError)[]};
export type AppliedAsset = {assetId: string; status: 'applied' | 'unchanged'; revision: number; applied: string[]};
export type BatchApply = {catalogRevision: number; items: (AppliedAsset | BatchError)[]};

const base = '/api/field-rules';

async function request<T>(path: string, signal?: AbortSignal, method?: 'POST' | 'PUT', data?: object): Promise<T> {
  const timeout = AbortSignal.timeout(25000);
  let response;
  try {
    response = await fetch(path, {method, cache: 'no-store', redirect: 'error',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      ...(data && {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)})});
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new Error('字段规则请求超时或中断，请重新读取状态。');
  }
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof body?.detail === 'string' ? body.detail : Array.isArray(body?.detail)
      ? body.detail.map((item: {loc?: (string | number)[]; msg?: string}) =>
        [item.loc?.slice(1).join(' / '), item.msg].filter(Boolean).join(' · ')).join('；') : '';
    throw new Error(detail || `字段规则服务返回 HTTP ${response.status}。`);
  }
  if (!body || typeof body !== 'object') throw new Error('字段规则服务未返回有效结果。');
  return body as T;
}

export function readFieldCatalog(signal?: AbortSignal) {
  return request<FieldCatalog>(base, signal);
}

export function saveFieldCatalog(catalog: FieldCatalog, signal?: AbortSignal) {
  const fields = Object.fromEntries(Object.entries(catalog.fields).map(([key, field]) => [key, {
    ...field, options: field.options.map(option => ({...option,
      aliases: option.aliases.map(alias => alias.trim()).filter(Boolean)})),
  }]));
  return request<FieldCatalog>(base, signal, 'PUT', {
    baseRevision: catalog.revision, fields, rules: catalog.rules,
  });
}

export function previewFieldSample(input: SampleInput, signal?: AbortSignal) {
  return request<MatchPreview & {catalogRevision: number}>(`${base}/sample`, signal, 'POST', input);
}

export function previewFieldBatch(assetIds: string[], signal?: AbortSignal) {
  return request<BatchPreview>(`${base}/batch/preview`, signal, 'POST', {assetIds});
}

export function applyFieldBatch(catalogRevision: number, assets: PreviewedAsset[], signal?: AbortSignal) {
  return request<BatchApply>(`${base}/batch/apply`, signal, 'POST', {catalogRevision,
    items: assets.map(asset => ({assetId: asset.assetId, baseRevision: asset.revision, proof: asset.proof})),
  });
}

export function readAssetFields(assetId: string, signal?: AbortSignal) {
  return request<AssetFields>(`/api/assets/${encodeURIComponent(assetId)}/fields`, signal);
}

export function saveAssetField(assetId: string, key: string, baseRevision: number, value: FieldValue,
                               signal?: AbortSignal) {
  return request<AssetFields>(`/api/assets/${encodeURIComponent(assetId)}/fields/${encodeURIComponent(key)}`,
    signal, 'PUT', {baseRevision, value, locked: true});
}
