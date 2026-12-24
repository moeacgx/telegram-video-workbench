import assert from 'node:assert/strict';
import {test} from 'node:test';
import {albumPersonIds,needsAlbumPersonMatch,toggleAlbumPerson} from '../src/album-people.ts';

test('新建相册仅 undefined 触发自动匹配，手动清空保存空数组后重开不回填', () => {
  assert.equal(needsAlbumPersonMatch(undefined),true);
  assert.equal(needsAlbumPersonMatch({}),true);
  assert.equal(needsAlbumPersonMatch({personIds:[]}),false);
  assert.equal(needsAlbumPersonMatch({personIds:['a']}),false);
  const cleared=toggleAlbumPerson({personIds:['a']},'a',false);
  assert.deepEqual(cleared.personIds,[]);
  assert.equal(needsAlbumPersonMatch(cleared.manually),false);
  const selected=toggleAlbumPerson(undefined,'b',true);
  assert.deepEqual(selected.personIds,['b']);
  assert.equal(needsAlbumPersonMatch(selected.manually),false);
});

test('旧草稿数字博主 ID 统一转成字符串', () => {
  assert.deepEqual(albumPersonIds({personIds:[101,'202']}),['101','202']);
  assert.deepEqual(toggleAlbumPerson({personIds:[101]},'101',false).personIds,[]);
  assert.deepEqual(albumPersonIds(undefined),[]);
});
