import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {build} from 'esbuild';
import {editDistance,matchModels,normalizeModelText} from '../src/model-match.ts';
import {modelCandidates,workTitleParts} from '../src/work-title.ts';

async function load(entry){
  const {outputFiles}=await build({entryPoints:[entry],bundle:true,platform:'node',packages:'external',write:false,format:'cjs',loader:{'.jpg':'empty','.css':'empty','.webm':'empty'}});
  const module={exports:{}};
  Function('require','module',outputFiles[0].text)(createRequire(import.meta.url),module);
  return module.exports;
}

const picked=result=>({best:result.best?.id,tier:result.tier,matches:result.matches.map(item=>item.id),ambiguous:result.ambiguous});

test('归一化去空白、标点、井号并忽略大小写后精确匹配', () => {
  assert.equal(normalizeModelText('  ＃ 紫蛋 | Zidan-670  '),'紫蛋zidan670');
  assert.deepEqual(picked(matchModels(['  紫 蛋  '],[{id:'a',name:'紫蛋'},{id:'b',name:'紫蛋儿'}])),
    {best:'a',tier:1,matches:['a'],ambiguous:false});
});

test('相册标题的话题名与整段标题都能命中紫蛋', () => {
  const title='#紫蛋 | zidan670【zhou063】2024年09月12日更新付费群内资源';
  assert.equal(workTitleParts([title]).author,'紫蛋');
  const candidates=modelCandidates([title]);
  assert.ok(candidates.includes('紫蛋'));
  const extracted=matchModels(candidates,[{id:'uid',name:'zidan670'},{id:'zidan',name:'紫蛋'}]);
  assert.equal(extracted.best?.id,'zidan');
  assert.equal(extracted.tier,1);
  const whole=matchModels([title],[{id:'zidan',name:'紫蛋'}]);
  assert.equal(whole.best?.id,'zidan');
  assert.equal(whole.tier,2);
});

test('包含匹配：西野加奈命中西野加奈KANA，反向也成立', () => {
  const short=matchModels(['西野加奈'],[{id:'kana',name:'西野加奈KANA'}]);
  assert.equal(short.best?.id,'kana');
  assert.equal(short.tier,2);
  const long=matchModels(['西野加奈KANA'],[{id:'kana',name:'西野加奈'}]);
  assert.equal(long.best?.id,'kana');
  assert.equal(long.tier,2);
});

test('差一两个字容错匹配，且唯一最优者优先', () => {
  assert.equal(matchModels(['白菜妹'],[{id:'cabbage',name:'白菜妹妹'}]).best?.id,'cabbage');
  const pang=matchModels(modelCandidates(['胖爷的奇妙旅行 12分钟 冬装']),[{id:'pang',name:'胖爷奇妙旅行'}]);
  assert.equal(pang.best?.id,'pang');
  assert.equal(pang.tier,3);
  assert.equal(matchModels(modelCandidates(['紫蛋儿']),[{id:'zidan',name:'紫蛋'}]).best?.id,'zidan');
  assert.equal(editDistance('白菜妹妹','白菜小弟'),2);
  assert.equal(matchModels(['白菜妹妹'],[{id:'bb',name:'白菜小弟'}]).tier,3);
  const unique=matchModels(['胖爷的奇妙旅行'],[{id:'near',name:'胖爷奇妙旅行'},{id:'far',name:'胖爷真真的奇妙旅行'}]);
  assert.equal(unique.best?.id,'near');
  assert.equal(unique.tier,3);
});

test('单字不参与包含和容错匹配，防止误选', () => {
  assert.equal(matchModels(['紫蛋'],[{id:'zi',name:'紫'}]).best,undefined);
  assert.equal(matchModels(['紫'],[{id:'zidan',name:'紫蛋'}]).best,undefined);
  assert.equal(matchModels(['蛋'],[{id:'dan',name:'旦'}]).best,undefined);
});

test('两字短名禁用编辑距离容错，只允许精确或包含匹配', () => {
  assert.equal(matchModels(['小岚'],[{id:'lan',name:'小兰'}]).best,undefined);
  assert.equal(matchModels(['小岚'],[{id:'lan',name:'小兰子'}]).best,undefined);
  assert.equal(matchModels(['小岚'],[{id:'none',name:'小晴'}]).best,undefined);
  assert.equal(matchModels(['小岚'],[{id:'same',name:'小岚'}]).tier,1);
  assert.equal(matchModels(['小岚'],[{id:'prefix',name:'小岚KANA'}]).best?.id,'prefix');
  assert.equal(matchModels(['小岚'],[{id:'prefix',name:'小岚KANA'}]).tier,2);
  assert.equal(matchModels(['紫蛋儿'],[{id:'fuzzy',name:'紫蛋丹'}]).best?.id,'fuzzy');
  assert.equal(matchModels(['紫蛋儿'],[{id:'fuzzy',name:'紫蛋丹'}]).tier,3);
});

test('并列最优或同名歧义时不自动选中', () => {
  const containment=matchModels(['白菜妹'],[{id:'a',name:'白菜妹妹'},{id:'b',name:'白菜妹夫'}]);
  assert.equal(containment.best,undefined);
  assert.equal(containment.ambiguous,true);
  assert.deepEqual(containment.matches.map(item=>item.id).sort(),['a','b']);
  const fuzzy=matchModels(['胖爷的奇妙旅行'],[{id:'a',name:'胖爷奇妙旅行'},{id:'b',name:'胖爷真奇妙旅行'}]);
  assert.equal(fuzzy.best,undefined);
  assert.equal(fuzzy.ambiguous,true);
  assert.deepEqual(fuzzy.matches.map(item=>item.id).sort(),['a','b']);
  const duplicate=matchModels(['紫蛋'],[{id:'a',name:'紫蛋'},{id:'b',name:'紫蛋'}]);
  assert.equal(duplicate.best,undefined);
  assert.equal(duplicate.ambiguous,true);
});

test('视频编辑器的 Bunny 人物与合集匹配复用同一套算法', async () => {
  const {matchBunnyTitle}=await load('src/bunny.ts');
  const directory={library:'lib',collections:[{id:'col-pang',name:'胖爷奇妙旅行'}],mappings:{}};
  const people=[{id:'p-pang',name:'胖爷奇妙旅行'},{id:'p-kana',name:'西野加奈KANA'}];
  const pang=matchBunnyTitle('胖爷的奇妙旅行 12分钟 冬装',directory,people);
  assert.equal(pang.person?.id,'p-pang');
  assert.equal(pang.target?.id,'col-pang');
  assert.equal(pang.ambiguous,false);
  const kana=matchBunnyTitle('#西野加奈',{library:'lib',collections:[],mappings:{}},people);
  assert.equal(kana.person?.id,'p-kana');
  const zidan=matchBunnyTitle('#紫蛋 | zidan670【zhou063】2024年09月12日更新付费群内资源',
    {library:'lib',collections:[],mappings:{}},[{id:'p-zidan',name:'紫蛋'}]);
  assert.equal(zidan.person?.id,'p-zidan');
  const tie=matchBunnyTitle('白菜妹',{library:'lib',collections:[],mappings:{}},
    [{id:'a',name:'白菜妹妹'},{id:'b',name:'白菜妹夫'}]);
  assert.equal(tie.person,undefined);
  assert.equal(tie.ambiguous,true);
});

test('人物已命中时 Bunny 合集只走精确、绑定或包含匹配', async () => {
  const {matchBunnyTitle}=await load('src/bunny.ts');
  const people=[{id:'p-xiaolan',name:'小岚'}];
  const wrong=matchBunnyTitle('#小岚',{library:'lib',collections:[{id:'col-lan',name:'小兰'}],mappings:{}},people);
  assert.equal(wrong.person?.id,'p-xiaolan');
  assert.equal(wrong.target,undefined);
  assert.deepEqual(wrong.rows,[]);
  const exact=matchBunnyTitle('#小岚',{library:'lib',collections:[{id:'col-right',name:'小岚'}],mappings:{}},people);
  assert.equal(exact.target?.id,'col-right');
  const contains=matchBunnyTitle('#小岚',{library:'lib',collections:[{id:'col-long',name:'小岚KANA'}],mappings:{}},people);
  assert.equal(contains.target?.id,'col-long');
  const bound=matchBunnyTitle('#小岚',{library:'lib',collections:[{id:'col-bound',name:'小兰'}],mappings:{'p-xiaolan':'col-bound'}},people);
  assert.equal(bound.target?.id,'col-bound');
  const unrelated=matchBunnyTitle('#小岚 冬日外景',
    {library:'lib',collections:[{id:'col-winter',name:'冬日外景'}],mappings:{}},people);
  assert.equal(unrelated.person?.id,'p-xiaolan');
  assert.equal(unrelated.target,undefined);
  assert.deepEqual(unrelated.rows,[]);
  const approximate=matchBunnyTitle('胖爷的奇妙旅行 12分钟 冬装',
    {library:'lib',collections:[{id:'col-approx',name:'胖爷奇妙之旅'}],mappings:{}},
    [{id:'p-pang',name:'胖爷奇妙旅行'}]);
  assert.equal(approximate.person?.id,'p-pang');
  assert.equal(approximate.target,undefined);
  assert.deepEqual(approximate.rows,[]);
});

test('合集总时长统计兼容缺失集，占位标题与完整快捷词均可用于合集', async () => {
  const {summarizeDurations,workTitleDuration,isPlaceholderCollectionTitle,modelCandidates,workTitleParts}=await load('src/work-title.ts');
  const {WorkTitleInput}=await load('src/work-title-input.tsx');
  const {createElement}=await import('react');
  const {renderToStaticMarkup}=await import('react-dom/server');

  assert.deepEqual(summarizeDurations([90.4, 150.6, 0]), {
    totalSeconds: 241,
    knownCount: 2,
    missingCount: 1,
    totalMinutesText: '4分钟',
  });
  assert.equal(workTitleDuration([90.4, 150.6, 0]), '4分钟');
  assert.equal(isPlaceholderCollectionTitle('17 条素材的小合集'), true);
  assert.equal(isPlaceholderCollectionTitle('紫蛋 46分钟'), false);
  assert.ok(modelCandidates(['# | zidan670【zhou063】2024年09月12日更新付费群内资源']).includes('zidan670'));

  const html=renderToStaticMarkup(createElement(WorkTitleInput,{
    title:'17 条素材的小合集',
    busy:false,
    original:'',
    parts:workTitleParts(['#紫蛋 | zidan670 2024年09月12日更新付费群内资源']),
    single:false,
    durations:[1200,1560],
    people:['紫蛋'],
    outfits:['黑丝','旗袍'],
    playstyles:['剧情'],
    onChange(){},
  }));
  assert.match(html,/合集标题/);
  assert.match(html,/博主 · 紫蛋/);
  assert.match(html,/年月 · 24年9月作品/);
  assert.match(html,/时长 · 46分钟/);
  assert.match(html,/服装 · 黑丝、旗袍/);
  assert.match(html,/玩法 · 剧情/);
});
