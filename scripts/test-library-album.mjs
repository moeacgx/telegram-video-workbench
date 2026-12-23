import assert from 'node:assert/strict';
import {test} from 'node:test';
import {
  albumCollage, albumMediaLabel, albumMessageRange, albumPhotoMembers, albumStatusSummary, albumVideoIds, groupLibraryCards,
} from '../src/library-album.ts';

const card=(id,overrides={})=>({
  id,title:`标题 ${id}`,source:'g-winter',sourceName:'冬日外景',kind:'group',messageId:1,received:'2026-12-10',
  still:'',duration:0,real:true,mediaKind:'video',...overrides,
});
const album=(key,index,size=3)=>({groupId:'77',index,size,key});

test('同 album.key 合并为相册卡，不同 key 分离，单成员降级为单卡', () => {
  const groups=groupLibraryCards([
    card('a1',{album:album('k1',2)}),
    card('single'),
    card('a2',{album:album('k1',1)}),
    card('b1',{album:album('k2',1)}),
    card('b2',{album:album('k2',2)}),
    card('no-key',{album:{groupId:'77',index:1,size:2,key:null}}),
  ]);
  assert.deepEqual(groups.map(g=>[g.key,g.album,g.cards.map(c=>c.id)]),[
    ['album:k1',true,['a2','a1']],
    ['card:single',false,['single']],
    ['album:k2',true,['b1','b2']],
    ['card:no-key',false,['no-key']],
  ]);
});

test('组内按 album.index、messageId 排序并按素材 ID 去重', () => {
  const groups=groupLibraryCards([
    card('a1',{album:album('k1',2),messageId:20}),
    card('a1',{album:album('k1',2),messageId:20}),
    card('a2',{album:album('k1',1),messageId:11}),
    card('a3',{album:album('k1',1),messageId:10}),
    card('a0',{album:album('k1',1),messageId:12}),
  ]);
  assert.equal(groups.length,1);
  assert.deepEqual(groups[0].cards.map(c=>c.id),['a3','a2','a0','a1']);
});

test('视频成员筛选、媒体数量文案与消息范围', () => {
  const members=[
    card('p1',{mediaKind:'photo',messageId:11}),
    card('v1',{mediaKind:'video',messageId:13,duration:12}),
    card('p2',{mediaKind:'photo',messageId:12}),
    card('v2',{mediaKind:'video',messageId:10}),
    card('p3',{mediaKind:'photo',messageId:14}),
    card('p4',{mediaKind:'photo',messageId:15}),
    card('p5',{mediaKind:'photo',messageId:16}),
  ];
  assert.deepEqual(albumVideoIds(members),['v1','v2']);
  assert.equal(albumMediaLabel(members),'2 视频 · 5 图片');
  assert.equal(albumMediaLabel(members.filter(c=>c.mediaKind==='video')),'2 个视频');
  assert.equal(albumMediaLabel(members.filter(c=>c.mediaKind==='photo')),'5 张图片');
  assert.equal(albumMessageRange(members),'消息 #10–#16');
  assert.equal(albumCollage(members)[0].id,'v1');
  assert.deepEqual(albumCollage(members.filter(c=>c.mediaKind==='photo')).map(c=>c.id),['p1','p2','p3']);
  assert.deepEqual(albumPhotoMembers(members).map(c=>c.id),['p1','p2','p3','p4','p5']);
});

test('相册状态汇总草稿与标题同步数量', () => {
  const members=[
    card('a',{titleSync:{syncState:'pending'}}),
    card('b',{titleSync:{syncState:'needs_reconcile'}}),
    card('c',{titleSync:{syncState:'pending'}}),
    card('d'),
  ];
  assert.deepEqual(albumStatusSummary(members,new Set(['b'])),{hasDraft:true,pendingTitles:2,reconcileTitles:1});
  assert.deepEqual(albumStatusSummary(members.slice(3),new Set()),{hasDraft:false,pendingTitles:0,reconcileTitles:0});
});
