import assert from 'node:assert/strict';
import {test} from 'node:test';
import {
  createThumbnailEntry, disposeThumbnail, entries, MAX_CACHED_THUMBNAILS, releaseThumbnail,
  touchThumbnail, trimThumbnails,
} from '../src/thumbnail-cache.ts';

function clear() {
  for (const [key, entry] of [...entries]) disposeThumbnail(key, entry);
}

test('最后一个组件卸载或滚出视口后，已加载的缩略图仍留在内存缓存中', () => {
  clear();
  const key = '/api/telegram/thumbnails/assets/a';
  const entry = createThumbnailEntry();
  entry.url = 'blob:cached';
  entries.set(key, entry);
  const updates = [];
  const update = url => updates.push(url);
  entry.users.add(update);
  releaseThumbnail(key, entry, update);
  assert.equal(entries.get(key), entry);
  assert.equal(entries.get(key).url, 'blob:cached');
  assert.equal(entry.users.size, 0);
});

test('缓存超过上限时淘汰最旧的未使用条目，保留活跃条目', () => {
  clear();
  const activeKey = '/api/telegram/thumbnails/assets/active';
  const active = createThumbnailEntry();
  active.url = 'blob:active';
  active.users.add(() => {});
  entries.set(activeKey, active);
  for (let i = 0; i < MAX_CACHED_THUMBNAILS; i++) {
    const entry = createThumbnailEntry();
    entry.url = `blob:${i}`;
    entries.set(`/api/telegram/thumbnails/assets/${i}`, entry);
  }
  trimThumbnails();
  assert.equal(entries.get(activeKey), active);
  assert.equal(entries.size, MAX_CACHED_THUMBNAILS);
  assert.equal(entries.has('/api/telegram/thumbnails/assets/0'), false);
});

test('滚出视口释放订阅后，超过上限的旧条目可被正常淘汰', () => {
  clear();
  const key = '/api/telegram/thumbnails/assets/released';
  const released = createThumbnailEntry();
  released.url = 'blob:released';
  entries.set(key, released);
  const update = () => {};
  released.users.add(update);
  releaseThumbnail(key, released, update);
  assert.equal(entries.get(key), released);
  assert.equal(released.users.size, 0);
  for (let i = 0; i < MAX_CACHED_THUMBNAILS; i++) {
    const active = createThumbnailEntry();
    active.url = `blob:active-${i}`;
    active.users.add(() => {});
    entries.set(`/api/telegram/thumbnails/assets/active-${i}`, active);
  }
  trimThumbnails();
  assert.equal(entries.has(key), false);
  assert.equal(entries.size, MAX_CACHED_THUMBNAILS);
});

test('最近使用的条目不会被先淘汰，清空缓存时撤销 blob 并移除条目', () => {
  clear();
  const key = '/api/telegram/thumbnails/assets/recent';
  const entry = createThumbnailEntry();
  entry.url = 'blob:recent';
  entries.set(key, entry);
  touchThumbnail(key, entry);
  assert.equal([...entries.keys()].at(-1), key);
  let updated = false;
  entry.users.add(() => { updated = true; });
  disposeThumbnail(key, entry);
  assert.equal(entries.has(key), false);
  assert.equal(entry.controller.signal.aborted, true);
  assert.equal(updated, true);
});
