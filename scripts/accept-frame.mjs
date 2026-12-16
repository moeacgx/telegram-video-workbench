import assert from 'node:assert/strict';
import {mkdir} from 'node:fs/promises';
import {chromium} from 'playwright';

const origin='http://127.0.0.1:4173';
const browser=await chromium.launch({channel:'msedge',headless:true});
try{
  const page=await browser.newPage({viewport:{width:1440,height:1000}});
  page.setDefaultTimeout(7000);
  const external=[];
  await page.route(/^https?:/,route=>{
    if(new URL(route.request().url()).origin===origin)return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  await page.goto(origin);
  for(const name of ['雪岭晨光','林间小屋'])await page.getByRole('checkbox',{name:`选择${name}`}).check();
  await page.getByRole('button',{name:'创建临时小合集',exact:true}).click();
  const editor=page.locator('.workbench-dialog');
  const episode=editor.getByTestId('episodes').locator('li').nth(1);
  await episode.getByRole('button',{name:/林间小屋/}).click();
  await editor.getByText('可播放',{exact:true}).waitFor();
  await editor.getByRole('textbox',{name:'截图时间点'}).fill('00:05.250');
  const pending=page.waitForResponse(response=>new URL(response.url()).pathname==='/api/demo-frame');
  await editor.getByRole('button',{name:'添加时间点',exact:true}).click();
  const response=await pending;
  assert.equal(response.status(),200);
  assert.equal(response.url(),`${origin}/api/demo-frame?clip=cabin&ms=5250`);
  const gallery=editor.getByTestId('gallery');
  const frame=gallery.locator('li').first();
  const image=frame.locator('img');
  await image.waitFor();
  assert.equal(await frame.getAttribute('data-episode'),await episode.getAttribute('data-episode'));
  assert.equal(await frame.getAttribute('data-ms'),'5250');
  assert.equal(await image.getAttribute('src'),`data:image/jpeg;base64,${(await response.body()).toString('base64')}`);
  assert.ok(await image.evaluate(async img=>{await img.decode();return img.naturalWidth}));
  assert.deepEqual(external,[]);
  await mkdir('.tmp',{recursive:true});
  await frame.scrollIntoViewIfNeeded();
  await page.screenshot({path:'.tmp/preview-ffmpeg-frame.png'});
  console.log('PASS: editor extracted the second episode at 00:05.250 via local FFmpeg and inserted its decoded JPEG into the gallery.');
}finally{await browser.close()}
