import type {ServerAsset} from './persist';

export type AssetTitleSync = {
  title: string;
  revision: number;
  syncedRevision: number;
  syncState: 'idle' | 'pending' | 'needs_reconcile' | 'synced';
  queued: boolean;
  error: string | null;
};

export type AssetTitleSnapshot = {value: AssetTitleSync; request: number};
export type KnownAsset = {asset?: ServerAsset; title?: AssetTitleSnapshot; sourceText?: string | null};

let request = 0;
export function startAssetTitleRequest() {
  return ++request;
}

export function latestAssetTitle(current: AssetTitleSnapshot | undefined, incoming: AssetTitleSnapshot) {
  if (!current) return incoming;
  const revision = incoming.value.revision - current.value.revision;
  if (revision) return revision > 0 ? incoming : current;
  const synced = incoming.value.syncedRevision - current.value.syncedRevision;
  if (synced) return synced > 0 ? incoming : current;
  // 同一修订也会在待同步和待对账之间变化，采用较晚发出的读取或操作。
  return incoming.request > current.request ? incoming : current;
}

export function updateKnownAssetTitle(known: Map<string, KnownAsset>, id: string, incoming: AssetTitleSnapshot, sourceText: string | null) {
  const current = known.get(id);
  const title = latestAssetTitle(current?.title, incoming);
  if (title === current?.title) return known;
  return new Map(known).set(id, {...current, title, sourceText: current?.asset ? current.asset.media.caption : sourceText});
}
