import assert from 'node:assert/strict';
import {test} from 'node:test';
import {latestAssetTitle, startAssetTitleRequest, updateKnownAssetTitle} from '../src/asset-title-state.ts';

function snapshot(request, revision, syncedRevision, syncState, title = '素材标题') {
  return {request, value: {title, revision, syncedRevision, syncState, queued: false, error: null}};
}

test('迟到的旧素材列表和写入响应不能覆盖已知的新标题', () => {
  const listRequest = startAssetTitleRequest();
  const previousSave = startAssetTitleRequest();
  const nextSave = startAssetTitleRequest();
  const latest = snapshot(nextSave, 2, 0, 'pending', '最新标题');
  const oldList = snapshot(listRequest, 0, 0, 'idle', '源说明');
  const oldSave = snapshot(previousSave, 1, 0, 'pending', '旧标题');
  assert.equal(latestAssetTitle(undefined, latest), latest);
  assert.equal(latestAssetTitle(latest, oldList), latest);
  assert.equal(latestAssetTitle(latest, oldSave), latest);
  assert.equal(latestAssetTitle(oldList, latest), latest);
});

test('刷新同一修订可读回待对账和已同步，迟到回执保留已确认修订', () => {
  const listRequest = startAssetTitleRequest();
  const refresh = startAssetTitleRequest();
  const nextRefresh = startAssetTitleRequest();
  const pending = snapshot(listRequest, 2, 1, 'pending');
  const reconcile = snapshot(refresh, 2, 1, 'needs_reconcile');
  const synced = snapshot(nextRefresh, 2, 2, 'synced');
  assert.equal(latestAssetTitle(pending, reconcile), reconcile);
  assert.equal(latestAssetTitle(reconcile, pending), reconcile);
  assert.equal(latestAssetTitle(reconcile, synced), synced);
  assert.equal(latestAssetTitle(synced, snapshot(startAssetTitleRequest(), 2, 1, 'pending')), synced);
  assert.equal(latestAssetTitle(synced, snapshot(startAssetTitleRequest(), 3, 2, 'pending')).value.revision, 3);
});

test('切换素材后，迟到的写入响应更新原素材并保留源说明', () => {
  const original = '源说明首行\n源说明第二行';
  const known = new Map([['a', {asset: {media: {caption: original}}, sourceText: original}]]);
  const saveA = startAssetTitleRequest();
  const readB = startAssetTitleRequest();
  const openedB = updateKnownAssetTitle(known, 'b', snapshot(readB, 0, 0, 'idle', '素材乙'), '乙的源说明');
  const savedA = updateKnownAssetTitle(openedB, 'a', snapshot(saveA, 1, 0, 'pending', '素材甲新标题'), '接口返回的说明');
  assert.equal(savedA.get('b'), openedB.get('b'));
  assert.equal(savedA.get('a').title.value.title, '素材甲新标题');
  assert.equal(savedA.get('a').sourceText, original);
  assert.equal(known.get('a').title, undefined);
});
