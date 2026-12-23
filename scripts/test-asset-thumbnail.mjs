import assert from 'node:assert/strict';
import {test} from 'node:test';
import {cardThumbnail} from '../src/asset-thumbnail-source.ts';

test('服务器图片相册素材使用 Telegram 缩略图接口，而不是灰色占位图标', () => {
  const id = '584df4f0-1111-4222-8333-444444444444';
  assert.deepEqual(cardThumbnail({id, real: true, mediaKind: 'photo', still: ''}), {kind: 'telegram', assetId: id});
});

test('本机样例与无缩略图的素材仍保留静态图或占位图标', () => {
  assert.deepEqual(cardThumbnail({id: 'a01', real: false, mediaKind: 'video', still: 'sample.jpg'}),
    {kind: 'still', still: 'sample.jpg'});
  assert.deepEqual(cardThumbnail({id: 'a02', real: false, mediaKind: 'video', still: ''}),
    {kind: 'placeholder', photo: false});
  assert.deepEqual(cardThumbnail({id: 'a03', real: false, mediaKind: 'photo', still: ''}),
    {kind: 'placeholder', photo: true});
});
