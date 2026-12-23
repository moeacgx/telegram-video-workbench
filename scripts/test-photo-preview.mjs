import assert from 'node:assert/strict';
import {test} from 'node:test';
import {
  MAX_FULL_PHOTO_BYTES, MAX_THUMBNAIL_BYTES, isFullPhotoKey, matchesPhotoAssetKey, photoLightboxIndex,
  photoPreviewBytes, photoPreviewPath,
} from '../src/photo-preview.ts';
import {
  clearThumbnailEntries, createThumbnailEntry, disposeThumbnail, entries, MAX_CACHED_FULL_PREVIEWS,
  MAX_CACHED_THUMBNAILS, trimThumbnails,
} from '../src/thumbnail-cache.ts';

const asset = '584df4f0-1111-4222-8333-444444444444';
const other = '11111111-2222-4333-8444-555555555555';

function clear() {
  for (const [key, entry] of [...entries]) disposeThumbnail(key, entry);
}

test('网格缩略图与灯箱大图使用同一素材的两个缓存键', () => {
  assert.equal(photoPreviewPath(asset), `/api/telegram/thumbnails/assets/${asset}`);
  assert.equal(photoPreviewPath(asset, 'full'), `/api/telegram/thumbnails/assets/${asset}?variant=full`);
  assert.equal(photoPreviewPath('not-an-asset', 'full'), '');
  assert.equal(isFullPhotoKey(photoPreviewPath(asset, 'full')), true);
  assert.equal(isFullPhotoKey(photoPreviewPath(asset)), false);
  assert.equal(photoPreviewBytes(photoPreviewPath(asset, 'full')), MAX_FULL_PHOTO_BYTES);
  assert.equal(photoPreviewBytes(photoPreviewPath(asset)), MAX_THUMBNAIL_BYTES);
});

test('清理单个素材会同时清除网格缩略图和大图缓存，不影响其他素材与历史缩略图', () => {
  clear();
  const grid = photoPreviewPath(asset);
  const full = photoPreviewPath(asset, 'full');
  const otherGrid = photoPreviewPath(other);
  const history = '/api/telegram/thumbnails/history/abcdefghijklmnopqrstuvwxyz012345';
  for (const key of [grid, full, otherGrid, history]) {
    const entry = createThumbnailEntry();
    entry.url = `blob:${key}`;
    entries.set(key, entry);
  }
  clearThumbnailEntries(key => matchesPhotoAssetKey(key, asset));
  assert.equal(entries.has(grid), false);
  assert.equal(entries.has(full), false);
  assert.equal(entries.has(otherGrid), true);
  assert.equal(entries.has(history), true);
});

test('大图内存缓存有独立上限，淘汰旧的未使用大图，保留网格缩略图与正在查看的大图', () => {
  clear();
  const activeFull = photoPreviewPath(asset, 'full');
  const active = createThumbnailEntry();
  active.url = 'blob:active-full';
  active.users.add(() => {});
  entries.set(activeFull, active);
  for (let i = 0; i < MAX_CACHED_FULL_PREVIEWS; i++) {
    const entry = createThumbnailEntry();
    entry.url = `blob:full-${i}`;
    entries.set(`/api/telegram/thumbnails/assets/full-${i}?variant=full`, entry);
  }
  const grid = createThumbnailEntry();
  grid.url = 'blob:grid';
  entries.set('/api/telegram/thumbnails/assets/grid', grid);
  trimThumbnails();
  const fullKeys = [...entries.keys()].filter(isFullPhotoKey);
  assert.equal(fullKeys.length, MAX_CACHED_FULL_PREVIEWS);
  assert.equal(entries.get(activeFull), active);
  assert.equal(entries.has('/api/telegram/thumbnails/assets/full-0?variant=full'), false);
  assert.equal(entries.get('/api/telegram/thumbnails/assets/grid'), grid);
  assert.ok(entries.size <= MAX_CACHED_THUMBNAILS);
});

test('灯箱左右方向键只在多图相册内循环切换', () => {
  assert.equal(photoLightboxIndex(0, 'ArrowLeft', 3), 2);
  assert.equal(photoLightboxIndex(0, 'ArrowRight', 3), 1);
  assert.equal(photoLightboxIndex(2, 'ArrowRight', 3), 0);
  assert.equal(photoLightboxIndex(0, 'ArrowRight', 1), null);
  assert.equal(photoLightboxIndex(0, 'Escape', 3), null);
  assert.equal(photoLightboxIndex(3, 'ArrowLeft', 3), null);
});
