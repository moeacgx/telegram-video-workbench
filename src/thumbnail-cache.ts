import type {PlaybackTrace} from './playback-trace';

// Keep this module dependency-free at runtime so Node can import it for unit tests.
const isFullPhotoKey = (key: string) => key.endsWith('?variant=full');

export type ThumbnailEntry = {
  controller: AbortController;
  users: Set<(url?: string) => void>;
  url?: string;
  retryAt?: number;
  observers: Set<PlaybackTrace>;
  loading?: number;
};

export const MAX_CACHED_THUMBNAILS = 256;
export const MAX_CACHED_FULL_PREVIEWS = 16;
export const entries = new Map<string, ThumbnailEntry>();

export function createThumbnailEntry(): ThumbnailEntry {
  return {controller: new AbortController(), users: new Set(), observers: new Set()};
}

export function disposeThumbnail(key: string, entry: ThumbnailEntry) {
  if (entries.get(key) !== entry) return;
  entries.delete(key);
  entry.controller.abort();
  if (entry.url) URL.revokeObjectURL(entry.url);
  entry.users.forEach(update => update());
  entry.users.clear();
  entry.observers.clear();
}

export function clearThumbnailEntries(match: (key: string) => boolean) {
  for (const [key, entry] of [...entries]) {
    if (match(key)) disposeThumbnail(key, entry);
  }
}

// Loaded blobs survive unmounts, scrolling and filters. Evict only the oldest unused entries.
export function trimThumbnails(limit = MAX_CACHED_THUMBNAILS, fullLimit = MAX_CACHED_FULL_PREVIEWS) {
  const fullKeys = [...entries.keys()].filter(isFullPhotoKey);
  let full = fullKeys.length;
  for (const key of fullKeys) {
    if (full <= fullLimit) break;
    const entry = entries.get(key);
    if (entry && !entry.users.size && !entry.observers.size) {
      disposeThumbnail(key, entry);
      full--;
    }
  }
  if (entries.size <= limit) return;
  for (const [key, entry] of [...entries]) {
    if (entries.size <= limit) break;
    if (!entry.users.size && !entry.observers.size) disposeThumbnail(key, entry);
  }
}

export function touchThumbnail(key: string, entry: ThumbnailEntry) {
  if (entries.get(key) !== entry) return;
  entries.delete(key);
  entries.set(key, entry);
}

export function releaseThumbnail(key: string, entry: ThumbnailEntry, update: (url?: string) => void,
                                 trace?: PlaybackTrace) {
  if (trace) entry.observers.delete(trace);
  entry.users.delete(update);
  trimThumbnails();
}
