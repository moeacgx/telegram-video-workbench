import assert from 'node:assert/strict';
import {chromium} from 'playwright';

const origin='http://127.0.0.1:4173';
const browser=await chromium.launch({channel:'msedge',headless:true});
try{
  const context=await browser.newContext({viewport:{width:1440,height:1000}});
  const page=await context.newPage();
  page.setDefaultTimeout(6500);
  const external=[], errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  await context.route(/^https?:/,route=>{
    if(new URL(route.request().url()).origin===origin)return route.continue();
    external.push(route.request().url());
    return route.abort();
  });

  let calls=0,release;
  const first=new Promise(resolve=>{release=resolve});
  await page.route('**/api/demo-push/metadata',async route=>{
    calls++;
    if(calls===1){await first;return route.fulfill({status:502,json:{detail:'test'}})}
    if(calls===2)return route.fulfill({status:200,json:{dimensions:[]}});
    return route.continue();
  });
  let bunnyCalls=0,releaseBunny;
  const firstBunny=new Promise(resolve=>{releaseBunny=resolve});
  await page.route('**/api/demo-push/bunny/collections',async route=>{
    bunnyCalls++;
    if(bunnyCalls===1){await firstBunny;return route.fulfill({status:502,json:{detail:'test'}})}
    if(bunnyCalls===2)return route.fulfill({status:200,json:{collections:[]}});
    return route.continue();
  });
  await page.goto(origin);
  for(const name of ['雪岭晨光','林间小屋'])await page.getByRole('checkbox',{name:`选择${name}`}).check();
  await page.getByRole('button',{name:'创建临时小合集',exact:true}).click();
  const editor=page.locator('.workbench-dialog');
  const open=()=>editor.getByRole('button',{name:'推送设置',exact:true}).click();
  const push=page.getByRole('dialog',{name:'推送设置',exact:true});
  const button=name=>push.getByRole('button',{name,exact:true});
  const payload=async()=>JSON.parse(await push.getByTestId('push-payload').textContent());
  await open();
  await push.getByText('正在加载站点目录…',{exact:true}).waitFor();
  release();
  await push.getByRole('alert').filter({hasText:'目录读取失败'}).waitFor();
  assert.equal(await push.getByText('站点目录为空',{exact:true}).count(),0);
  await button('重试目录').click();
  await push.getByText('站点目录为空',{exact:true}).waitFor();
  await button('关闭').click();
  await open();
  console.log('PASS: loading, failure with retry, and empty catalog render separately');

  await push.getByRole('textbox',{name:'搜索分类'}).fill('category-snow');
  assert.equal(await push.getByRole('checkbox',{name:/日常记录/}).count(),0);
  await push.getByRole('checkbox',{name:/冬日外景.*category-snow/}).check();
  await push.getByRole('checkbox',{name:/飘雪.*tag-snow/}).check();
  await push.getByRole('checkbox',{name:/暮色.*tag-sunset/}).check();
  await push.getByRole('checkbox',{name:/阿禾.*person-a/}).check();
  await push.getByRole('checkbox',{name:/本地区.*region-local/}).check();
  const ids={categoryIds:['category-snow'],tagIds:['tag-snow','tag-sunset'],personIds:['person-a'],auxiliary:{release_region:['region-local']}};
  assert.deepEqual(await payload(),ids);

  await button('拉取 Bunny 目录').click();
  await push.getByText('正在加载 Bunny 目录…',{exact:true}).waitFor();
  releaseBunny();
  await push.getByRole('alert').filter({hasText:'Bunny 目录拉取失败'}).waitFor();
  assert.equal(await push.getByText('Bunny 目录为空',{exact:true}).count(),0);
  await button('重试拉取 Bunny 目录').click();
  await push.getByText('Bunny 目录为空',{exact:true}).waitFor();
  await button('重新拉取 Bunny 目录').click();
  await push.getByText('已拉取 4 个 Bunny 目录',{exact:true}).click();
  assert.equal(await push.getByRole('list',{name:'已拉取的 Bunny 目录'}).getByRole('listitem').count(),4);
  console.log('PASS: Bunny loading, failure/retry, empty and populated list render separately');

  const person=push.getByRole('combobox',{name:'路由网红'});
  const bound=push.getByTestId('bunny-binding');
  const target=push.getByTestId('push-collection');
  const runUpload=async()=>{await button('模拟上传分集').click();await target.waitFor();return target.textContent()};
  await person.selectOption('person-a');
  await push.getByRole('status').filter({hasText:'已自动匹配：阿禾'}).waitFor();
  const collection=await bound.textContent();
  assert.equal(collection,'d0000000-0000-4000-8000-000000000001');
  assert.equal(await runUpload(),collection);
  const sent=await payload();
  assert.deepEqual(sent.episodes.map(e=>e.episodeNumber),[1,2]);
  assert.equal(new Set(sent.episodes.map(e=>e.bunnyVideoId)).size,2);
  assert.deepEqual(Object.fromEntries(Object.keys(ids).map(k=>[k,sent[k]])),ids);
  console.log('PASS: search and multi-select send site IDs; unique exact name auto-binds and routes both episodes');

  await person.selectOption('person-b');
  await push.getByText('没有同名 Bunny 目录；可按网红名新建，或手动指定。',{exact:true}).waitFor();
  await button('模拟上传分集').click();
  await push.getByRole('alert').filter({hasText:'未配置 Bunny 目录'}).waitFor();
  assert.equal(await target.count(),0);
  await button('按网红名创建目录').click();
  await push.getByText('「小岚」的目录已创建并绑定。',{exact:true}).waitFor();
  const created=await bound.textContent();
  assert.ok(created && created!==collection);
  assert.equal(await runUpload(),created);
  console.log('PASS: no match blocks upload; creating by name binds the new directory');

  await person.selectOption('person-c');
  await push.getByText('有多个同名 Bunny 目录，请按 ID 手动指定。',{exact:true}).waitFor();
  assert.equal(await bound.count(),0);
  const manual=push.getByRole('combobox',{name:'从 Bunny 目录手动指定'});
  await manual.selectOption('d0000000-0000-4000-8000-000000000004');
  await button('绑定所选目录').click();
  await bound.waitFor();
  assert.equal(await runUpload(),'d0000000-0000-4000-8000-000000000004');
  console.log('PASS: duplicate names require explicit directory ID selection');

  await person.selectOption('person-a');
  await bound.waitFor();

  await button('关闭').click();
  await editor.getByRole('button',{name:'保存草稿',exact:true}).click();
  await editor.getByRole('status').filter({hasText:'刷新后可恢复'}).waitFor();
  await page.reload();
  await editor.getByRole('status').filter({hasText:'已恢复本机草稿'}).waitFor();
  await open();
  await push.getByRole('checkbox',{name:/冬日外景.*category-snow/}).waitFor();
  assert.equal(await push.getByRole('checkbox',{name:/冬日外景.*category-snow/}).isChecked(),true);
  assert.equal(await push.getByRole('combobox',{name:'路由网红'}).inputValue(),'person-a');
  await push.getByRole('status').filter({hasText:'已绑定目录：阿禾'}).waitFor();
  assert.equal(await runUpload(),collection);
  assert.deepEqual(await payload(),sent);
  assert.deepEqual(external,[]);
  assert.deepEqual(errors,[]);
  await push.screenshot({path:'.tmp/bunny-directory-match.png'});
  console.log('PASS: reload restores metadata and saved Bunny mapping; deterministic retry, no external requests');
}finally{await browser.close()}
