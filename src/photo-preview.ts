export type PhotoVariant = 'grid' | 'full';

export const MAX_THUMBNAIL_BYTES = 128 * 1024;
export const MAX_FULL_PHOTO_BYTES = 2 * 1024 * 1024;
const PREFIX = '/api/telegram/thumbnails/';
const ASSET_ID = /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i;

/** Asset thumbnails keep the existing grid URL; the lightbox asks for the full variant. */
export function photoPreviewPath(assetId: string, variant: PhotoVariant = 'grid') {
  if (!ASSET_ID.test(assetId)) return '';
  return `${PREFIX}assets/${assetId}${variant === 'full' ? '?variant=full' : ''}`;
}

export function isFullPhotoKey(key: string) {
  return key.endsWith('?variant=full');
}

/** Both variants share one in-memory cache and one clear-on-sign-out rule. */
export function matchesPhotoAssetKey(key: string, assetId: string) {
  const grid = photoPreviewPath(assetId, 'grid');
  return !!grid && (key === grid || key === photoPreviewPath(assetId, 'full'));
}

export function photoPreviewBytes(key: string) {
  return isFullPhotoKey(key) ? MAX_FULL_PHOTO_BYTES : MAX_THUMBNAIL_BYTES;
}

/** Arrow keys wrap inside the current album's photo list and leave other keys alone. */
export function photoLightboxIndex(index: number, key: string, count: number): number | null {
  if (count < 2 || !Number.isInteger(index) || index < 0 || index >= count) return null;
  if (key === 'ArrowLeft') return (index - 1 + count) % count;
  if (key === 'ArrowRight') return (index + 1) % count;
  return null;
}
