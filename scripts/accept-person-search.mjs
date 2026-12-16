import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {chromium} from 'playwright';

const origin='http://127.0.0.1:4173';
const metadata=JSON.parse(await readFile(new URL('../server/app/mock_metadata.json',import.meta.url),'utf8')).data;
const collections=JSON.parse(await readFile(new URL('../server/app/mock_bunny_collections.json',import.meta.url),'utf8'));
const person=metadata.dimensions.find(d=>d.key==='person').options[0];
const collection=collections[0];
person.name='  Luna   North  ';
collection.name='Luna   North';

const browser=await chromium.launch({channel:'msedge',headless:true,timeout:10000});
try{
  const context=await browser.newContext({viewport:{width:1440,height:1000},serviceWorkers:'block'});
  const page=await context.newPage();
  page.setDefaultTimeout(4500);
  page.setDefaultNavigationTimeout(10000);
  const unexpectedRequests=[],pageErrors=[];
  page.on('pageerror',error=>pageErrors.push(error.message));
  await context.route(/^https?:/,route=>{
    const url=new URL(route.request().url());
    if(url.origin===origin){
      if(url.pathname==='/api/health')return route.fulfill({status:404});
      if(url.pathname==='/api/demo-push/metadata')return route.fulfill({json:metadata});
      if(url.pathname==='/api/demo-push/bunny/collections')return route.fulfill({json:{collections}});
      if(!url.pathname.startsWith('/api/'))return route.continue();
    }
    unexpectedRequests.push(url.href);
    return route.abort();
  });

  await page.goto(origin);
  for(const name of ['雪岭晨光','林间小屋'])await page.getByRole('checkbox',{name:`选择${name}`}).check();
  await page.getByRole('button',{name:'创建临时小合集',exact:true}).click();
  await page.locator('.workbench-dialog').getByRole('button',{name:'推送设置',exact:true}).click();
  const push=page.getByRole('dialog',{name:'推送设置',exact:true});
  const people=push.getByRole('group',{name:/主演 \/ 人物/});
  const search=people.getByRole('textbox',{name:'搜索网红',exact:true});
  const luna=people.getByRole('checkbox',{name:/Luna\s+North.*person-a/});
  const routePerson=push.getByRole('combobox',{name:'路由网红'});
  const binding=push.getByTestId('bunny-binding');

  await search.fill('  uNA no  ');
  assert.equal(await people.getByRole('checkbox').count(),1);
  await luna.check();
  await routePerson.selectOption(person.id);
  await binding.waitFor();
  assert.equal(await binding.textContent(),collection.id);

  await search.fill('  小岚  ');
  assert.equal(await luna.count(),0);
  await people.getByRole('checkbox',{name:/小岚/}).check();
  await search.fill('没有这个名字');
  await people.getByRole('status').filter({hasText:'没有匹配的网红'}).waitFor();
  assert.equal(await people.getByRole('checkbox').count(),0);
  assert.equal(await routePerson.inputValue(),person.id);
  assert.equal(await binding.textContent(),collection.id);

  await push.getByRole('button',{name:'重新拉取 Bunny 目录',exact:true}).click();
  await push.getByRole('status').filter({hasText:'已绑定目录'}).waitFor();
  assert.equal(await binding.textContent(),collection.id);
  assert.equal(await search.inputValue(),'没有这个名字');

  await people.getByRole('button',{name:'清空搜索',exact:true}).click();
  assert.equal(await search.inputValue(),'');
  assert.equal(await search.evaluate(el=>el===document.activeElement),true);
  assert.equal(await people.getByRole('checkbox').count(),3);
  assert.equal(await luna.isChecked(),true);
  assert.equal(await people.getByRole('checkbox',{name:/小岚/}).isChecked(),true);
  assert.deepEqual(JSON.parse(await push.getByTestId('push-payload').textContent()).personIds,[person.id,'person-b']);
  assert.equal(await routePerson.inputValue(),person.id);
  assert.equal(await binding.textContent(),collection.id);
  assert.deepEqual(unexpectedRequests,[]);
  assert.deepEqual(pageErrors,[]);
  console.log('通过：名称即时过滤、忽略大小写和空白、空态与清空、勾选恢复及 Bunny 绑定保留。');
}finally{await browser.close()}
