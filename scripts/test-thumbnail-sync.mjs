import assert from 'node:assert/strict';
import {test} from 'node:test';
import {createThumbnailSync, parseThumbnailSyncMessage, THUMBNAIL_SYNC_CHANNEL} from '../src/thumbnail-sync.ts';
import {clearThumbnailEntries, createThumbnailEntry, disposeThumbnail, entries} from '../src/thumbnail-cache.ts';
import {matchesPhotoAssetKey, photoPreviewPath} from '../src/photo-preview.ts';

const asset = '584df4f0-1111-4222-8333-444444444444';
const other = '11111111-2222-4333-8444-555555555555';
const grid = id => photoPreviewPath(id);
const full = id => photoPreviewPath(id, 'full');

function clearCache() {
  for (const [key, entry] of [...entries]) disposeThumbnail(key, entry);
}

function fakeChannel({echo = false} = {}) {
  const listeners = new Set();
  const sent = [];
  let closed = false;
  const channel = {
    postMessage(message) {
      sent.push(message);
      if (echo) channel.emit(message);
    },
    addEventListener(type, listener) {
      if (type === 'message') listeners.add(listener);
    },
    removeEventListener(type, listener) {
      if (type === 'message') listeners.delete(listener);
    },
    close() {
      closed = true;
      listeners.clear();
    },
    emit(data) {
      for (const listener of [...listeners]) listener({data});
    },
    listeners,
    sent,
    get closed() {
      return closed;
    },
  };
  return channel;
}

function cacheCleanup() {
  return assetId => clearThumbnailEntries(key => assetId === undefined || matchesPhotoAssetKey(key, assetId));
}

function seed() {
  clearCache();
  for (const key of [grid(asset), full(asset), grid(other)]) {
    const entry = createThumbnailEntry();
    entry.url = `blob:${key}`;
    entries.set(key, entry);
  }
}

test('清理单个素材会清除网格与大图缓存，并把同范围的广播发给其他标签页', () => {
  seed();
  const channel = fakeChannel();
  const sync = createThumbnailSync(cacheCleanup(), () => channel);
  sync.clear(asset);
  assert.equal(entries.has(grid(asset)), false);
  assert.equal(entries.has(full(asset)), false);
  assert.equal(entries.has(grid(other)), true);
  assert.deepEqual(channel.sent, [{type: 'clear', assetId: asset}]);
  sync.dispose();
  assert.equal(channel.closed, true);
  assert.equal(channel.listeners.size, 0);
});

test('收到其他标签页的清理广播只清理本地缓存，不再次广播也不形成循环', () => {
  seed();
  const channel = fakeChannel({echo: true});
  let calls = 0;
  const cleanup = cacheCleanup();
  const sync = createThumbnailSync(assetId => {
    calls++;
    cleanup(assetId);
  }, () => channel);

  sync.clear(asset);
  assert.equal(entries.has(grid(asset)), false);
  assert.equal(entries.has(full(asset)), false);
  assert.equal(entries.has(grid(other)), true);
  assert.ok(channel.sent.length <= 1, '本地广播最多发送一次');
  assert.deepEqual(channel.sent, [{type: 'clear', assetId: asset}]);

  const sentBeforeRemote = channel.sent.length;
  channel.emit({type: 'clear', assetId: other});
  assert.equal(entries.has(grid(other)), false);
  assert.equal(channel.sent.length, sentBeforeRemote, '远端清理不应再次广播');
  assert.ok(calls >= 1);
  sync.dispose();
});

test('全量清理、非法广播与缺失 BroadcastChannel 环境都保持本地清理可用', () => {
  seed();
  const channel = fakeChannel();
  const sync = createThumbnailSync(cacheCleanup(), () => channel);
  channel.emit({type: 'clear', assetId: 'not-an-asset-id'});
  assert.equal(entries.has(full(asset)), true);
  channel.emit({type: 'clear'});
  assert.equal(entries.has(full(asset)), false);
  assert.equal(entries.has(grid(asset)), false);
  assert.equal(entries.has(grid(other)), false);
  assert.equal(channel.sent.length, 0);
  sync.dispose();

  seed();
  const fallbackCalls = [];
  const fallback = createThumbnailSync(assetId => {
    fallbackCalls.push(assetId);
    cacheCleanup()(assetId);
  }, () => undefined);
  fallback.clear(asset);
  assert.deepEqual(fallbackCalls, [asset]);
  assert.equal(entries.has(grid(asset)), false);
  assert.equal(entries.has(full(asset)), false);
  assert.equal(entries.size, 1);
  assert.equal(entries.has(grid(other)), true);
  fallback.dispose();
});

test('广播频道名与消息解析保持稳定', () => {
  assert.equal(THUMBNAIL_SYNC_CHANNEL, 'wvb:telegram-thumbnails');
  assert.deepEqual(parseThumbnailSyncMessage({type: 'clear'}), {type: 'clear'});
  assert.deepEqual(parseThumbnailSyncMessage({type: 'clear', assetId: asset}), {type: 'clear', assetId: asset});
  assert.equal(parseThumbnailSyncMessage({type: 'clear', assetId: 'bad'}), null);
  assert.equal(parseThumbnailSyncMessage({type: 'other'}), null);
  assert.equal(parseThumbnailSyncMessage(null), null);
});
