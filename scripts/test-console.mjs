import test from 'node:test';
import assert from 'node:assert/strict';
import {build} from 'esbuild';
import {createRequire} from 'node:module';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
const intakeJobId='00000000-0000-0000-0000-000000000201';
const otherJobId='00000000-0000-0000-0000-000000000202';
const applied={source:'forum-a',topic:'7',first:'101',last:'500',start:'2026-12-01T10:00',end:'2026-12-02T10:00'};

// Drive the actual JSX handlers and hrefs with local hook state; no DOM or browser.
async function intakeHarness(t){
  let states=[],index=0,effects=[],cleanups=[];
  const hooks={
    useState(initial){const i=index++;if(!(i in states))states[i]=typeof initial==='function'?initial():initial;
      return [states[i],next=>{states[i]=typeof next==='function'?next(states[i]):next}];},
    useRef(value){return hooks.useState(()=>({current:value}))[0]},
    useEffect(effect){effects.push(effect)},
  };
  const {TelegramIntake}=await component('src/telegram-intake.tsx',{react:hooks});
  const {resolveRoute,rememberPage}=await import('../src/app-routes.ts');
  let hash='#/sources?'+new URLSearchParams(applied);
  const navigation=url=>{hash=url;return resolveRoute(hash)};
  globalThis.window=Object.assign(new EventTarget(),{
    location:{get hash(){return hash}},history:{pushState:(_,__,url)=>navigation(url),replaceState:(_,__,url)=>navigation(url)},
  });
  t.after(()=>{cleanups.forEach(fn=>fn?.());delete globalThis.window});
  const requests=[];
  t.mock.method(globalThis,'fetch',async (path,init)=>{
    requests.push(path);
    return Response.json(init?.method==='POST'?{id:intakeJobId,source:applied.source,ids:[101],state:'finished',results:[],receipts:[]}:{ids:[]});
  });
  function render({fresh=false}={}){
    if(fresh){cleanups.forEach(fn=>fn?.());cleanups=[];states=[]}
    index=0;effects=[];
    const {page,query}=resolveRoute(hash);
    return TelegramIntake({query,tasks:page==='tasks',batch:query.get('batch')??'',initialSource:query.get('source')??'',initialTopic:query.get('topic')??'',
      sources:[],workerReady:true,sourceError:'',sourcesLoading:false,reloadSources(){},onAssetsChanged(){}});
  }
  function find(node,predicate){
    if(Array.isArray(node)){for(const child of node){const match=find(child,predicate);if(match)return match}return;}
    if(!node?.props)return;
    return predicate(node)?node:find(node.props.children,predicate);
  }
  const link=(tree,text)=>find(tree,n=>n.type==='a'&&n.props.children===text)?.props.href;
  function lookup(id){
    const form=tree=>find(tree,node=>node.type==='form');
    find(form(render()),n=>n.type==='input').props.onChange({target:{value:id}});
    form(render()).props.onSubmit({preventDefault(){}});
    return resolveRoute(hash);
  }
  async function submit(){
    const history=find(render(),n=>n.props.submit&&n.props.showJobs);
    await history.props.submit(applied.source,[101]);
    return resolveRoute(hash);
  }
  return {navigation,render,lookup,link,submit,requests,resolveRoute,rememberPage,runEffects(){cleanups=effects.map(fn=>fn())}};
}

test('recent tasks link clears active task filter and batch, but preserves return scope after reload',async t=>{
  const h=await intakeHarness(t);
  const submitted=await h.submit();assert.equal(submitted.page,'tasks');assert.equal(submitted.query.get('batch'),intakeJobId);
  assert.equal(submitted.query.get('source'),applied.source);
  const recentHref=h.link(h.render({fresh:true}),'查看近期任务');
  const list=h.navigation('#/tasks?'+h.rememberPage({},recentHref).tasks);
  assert.equal(list.page,'tasks');assert.equal(list.query.has('batch'),false);assert.equal(list.query.has('source'),false);
  const tree=h.render({fresh:true});h.runEffects();assert.equal(h.requests.at(-1),'/api/telegram/jobs');
  const href=h.link(tree,'返回来源与范围');
  const returned=h.resolveRoute(href??'');
  assert.equal(returned.page,'sources');assert.deepEqual(Object.fromEntries(returned.query),applied);
  h.navigation(href);
});

test('task number form can switch to unrelated jobs and back to recent without losing original scope',async t=>{
  const h=await intakeHarness(t);
  await h.submit();h.render({fresh:true});
  for(const id of [otherJobId,intakeJobId,otherJobId]){
    const detail=h.lookup(` ${id} `);assert.equal(detail.query.get('batch'),id);assert.equal(detail.query.has('source'),false);
    const tree=h.render({fresh:true});
    assert.deepEqual(Object.fromEntries(h.resolveRoute(h.link(tree,'返回来源与范围')??'').query),applied);
    h.navigation(h.link(tree,'查看近期任务'));h.render({fresh:true});
  }
  h.navigation('#/tasks');h.render({fresh:true});h.lookup(otherJobId);
  assert.equal(h.resolveRoute(h.link(h.render({fresh:true}),'新建采集任务')).page,'sources');
  assert.equal(h.resolveRoute(h.link(h.render(),'新建采集任务')).query.size,0);
  h.navigation('#/tasks?source=forum-b');h.render({fresh:true});h.runEffects();
  assert.equal(h.requests.at(-1),'/api/telegram/jobs?source=forum-b');
  h.lookup(otherJobId);
  assert.equal(h.link(h.render({fresh:true}),'新建采集任务'),'#/sources');
});
test('three episode details render only their own video, site and download evidence',async t=>{
  const {EpisodeSteps}=await component('src/publication.tsx');
  const {readPublishJob}=await import('../src/publication-api.ts');
  const episodes=[1,2,3].map(number=>({id:`e-${number}`,number,title:`title-${number}`}));
  const steps=episodes.flatMap(({id})=>['bunny_upload','download'].map(kind=>({kind,subject:id,status:'succeeded',progress:{},
    evidence:kind==='download'?{site_work_id:'work-id',site_episode_id:`registration-${id}`,resource_id:`resource-${id}`,revision:4}:{video_id:`video-${id}`}})));
  t.mock.method(globalThis,'fetch',async()=>Response.json({workId:'work',version:2,episodes,steps}));
  const job=await readPublishJob('work',2);
  for(const episode of job.episodes){
    const html=renderToStaticMarkup(createElement(EpisodeSteps,{episode,steps:job.steps.filter(step=>step.subject===episode.id)}));
    for(const prefix of ['video-','registration-','resource-'])assert.ok(html.includes(prefix+episode.id));
    assert.ok(html.includes('work-id'));
    for(const other of episodes)if(other.id!==episode.id){
      for(const prefix of ['video-','registration-','resource-'])assert.ok(!html.includes(prefix+other.id));
    }
  }
});
test('publication queue shows the original download state for preparation tasks',async()=>{
  let index=0,currentState='queued';
  const hooks={
    useState(initial){
      const position=index++;
      const value=position===1?[{slot:'single:asset',title:'测试视频',version:1,state:'active',stage:'第 1 集 · 获取并核验原片',
        waitingFor:'asset',download:{state:currentState,downloadedBytes:512*1024**2,
          downloadSize:2*1024**3,downloadSpeedBps:418*1024}}]:typeof initial==='function'?initial():initial;
      return [value,()=>{}];
    },
    useRef(value){return {current:value}},
    useEffect(){},
    useSyncExternalStore(){return '#/publishing/queue?site=https%3A%2F%2Fsite.example.test'},
  };
  const {PublishQueue}=await component('src/publication.tsx',{react:hooks});
  function text(node){
    if(Array.isArray(node))return node.map(text).join('');
    if(node?.props)return text(node.props.children);
    return typeof node==='string'?node:'';
  }
  for(const [state,expected] of [['queued','正在等待下载'],['claimed','正在下载原片 · 512 MB / 2.0 GB · 418 KB/秒'],['ready','原片已下载']]){
    currentState=state;index=0;
    assert.ok(text(PublishQueue()).includes(expected));
  }
});
test('missing entire category and tag dimensions remain removable without changing other metadata',async()=>{
  const {MetadataFields,updateDimension}=await component('src/push.tsx');
  const ids={categoryIds:['old-cat'],tagIds:['old-tag'],price:'12',auxiliary:{region:['old-region']}};
  const html=renderToStaticMarkup(createElement(MetadataFields,{ids,dimensions:[],busy:false}));
  assert.match(html,/old-cat/);assert.match(html,/old-tag/);assert.match(html,/old-region/);
  assert.equal((html.match(/移除/g)??[]).length,3);
  const updated=updateDimension(ids,{key:'category',source:'builtin'},[]);
  assert.deepEqual(updated,{...ids,categoryIds:[]});
  assert.deepEqual(updateDimension(updated,{key:'tag',source:'builtin'},[]),{...updated,tagIds:[]});
});
test('restored history and task return keep applied range and never widen missing topics',async t=>{
  const {rememberPage,resolveRoute}=await import('../src/app-routes.ts');
  const {scopeQuery,restoreScope,sourceApi,topicAvailable}=await import('../src/telegram-intake-api.ts');
  const fields={first:'101',last:'500',start:'2026-12-01T10:00',end:'2026-12-02T10:00'};
  const hash='#/sources?'+new URLSearchParams({source:'group',topic:'1',...fields});
  const restored=resolveRoute('#/sources?'+rememberPage({},hash).sources).query;
  assert.deepEqual(restoreScope(restored).fields,fields);
  const task=scopeQuery('group','1',fields);task.set('batch','201');
  assert.deepEqual(restoreScope(task).fields,fields);
  assert.equal(restoreScope(new URLSearchParams('first=20&last=1')).range,null);
  for(const result of [null,{status:'no_permission',topics:[]},{status:'ok',topics:[{id:'2'}]},{status:'ok',stale:true,topics:[{id:'1'}]}])assert.equal(topicAvailable('1',true,result),false);
  assert.equal(topicAvailable('1',false,null),false);
  assert.equal(topicAvailable('1',true,{status:'ok',topics:[{id:'1'}]}),true);
  let path;t.mock.method(globalThis,'fetch',async url=>{path=url;return Response.json({ids:[],lastSent:100})});
  await sourceApi.jobs('group','1');assert.match(path,/source=group&topic=1/);
});
test('two saved collections retain independent keys, revisions, covers and deep links',async t=>{
  const {slotOf,targetForSlot,saveServerDraft,loadServerDraft,listServerDrafts}=await component('src/persist.ts');
  const {resolveRoute}=await import('../src/app-routes.ts');
  const {reorder}=await component('src/model.ts');
  const rows=new Map();
  t.mock.method(globalThis,'fetch',async(url,init)=>{
    if(url==='/api/drafts')return Response.json({drafts:Array.from(rows,([slot,row])=>({slot,version:row.version,title:row.draft.title}))});
    const slot=decodeURIComponent(url.split('/').at(-1));
    if(init.method==='PUT'){
      const {draft,baseVersion}=JSON.parse(init.body);
      assert.equal(baseVersion,rows.get(slot)?.version??null);
      rows.set(slot,{draft,version:(baseVersion??0)+1});
    }
    return Response.json(rows.get(slot));
  });
  const works=[];
  for(const i of [1,2]){
    const id=crypto.randomUUID(),slot=slotOf(null,id);
    assert.equal(slot,'collection:'+id);
    const episodes=['a','b','c'].map(asset=>({asset,id:crypto.randomUUID()}));
    const frames=episodes.flatMap(e=>[1,2].map(ms=>({episode:e.id,ms,id:crypto.randomUUID(),image:`/api/attachments/${crypto.randomUUID()}.jpg`})));
    const draft={id,title:'合集 '+i,episodes,frames,cover:null};
    await saveServerDraft(slot,draft,null);
    const moved={...draft,episodes:reorder(episodes,0,i),frames:reorder(frames,5,i),cover:{frameId:frames[i].id,image:frames[i].image}};
    await saveServerDraft(slot,moved,1);works.push(moved);
  }
  const versions=await listServerDrafts();assert.equal(versions.size,2);
  for(const [slot,summary] of versions){
    const key=resolveRoute('#/drafts?'+new URLSearchParams({slot})).query.get('slot');
    const target=targetForSlot(key);assert.equal(summary.version,2);
    assert.equal(summary.title,works.find(d=>d.id===target.id).title);
    assert.deepEqual((await loadServerDraft(slotOf(null,target.id))).draft,works.find(d=>d.id===target.id));
  }
  assert.deepEqual(targetForSlot('collection'),{kind:'collection'});
});
test('sidebar restores previous filters without persisting secrets',async()=>{
  const {rememberPage}=await import('../src/app-routes.ts');
  const previous=rememberPage({},'#/library?batch=201&source=g&q=clip&token=discard');
  assert.equal(rememberPage(previous,'#/overview').library,'batch=201&source=g&q=clip');
});
test('overview differentiates zero from unknown and links to operations',async()=>{
  const {OverviewPage}=await component('src/pages/overview.tsx');
  const html=renderToStaticMarkup(createElement(OverviewPage,{sources:0}));
  assert.match(html,/活动采集任务/);assert.match(html,/待处理草稿/);assert.match(html,/未知/);assert.match(html,/>0</);
  assert.match(html,/settings\/operations/);
});
test('publication routing retains a validated version and rejects invalid details',async()=>{
  const {publicationSelection}=await import('../src/app-routes.ts');
  assert.equal(publicationSelection(new URLSearchParams('work=bad&version=-1')),null);
  const workId=crypto.randomUUID();
  assert.deepEqual(publicationSelection(new URLSearchParams({work:workId,version:'2'})),{workId,version:2});
});
test('connection client never renders raw errors or submits blank credentials',async t=>{
  const {saveConnections}=await import('../src/connection-settings.ts');
  let body;
  t.mock.method(globalThis,'fetch',async (_,options)=>{body=JSON.parse(options.body);return Response.json({detail:'opaque'}, {status:409})});
  await assert.rejects(saveConnections(3,{site_script_token:''},['r2_secret_key']),/刷新/);
  assert.deepEqual(body,{revision:3,values:{},clear:['r2_secret_key']});
});
test('asset filters persist through pagination and draft route preserves three episodes, six frames and metadata',async t=>{
  const {listAssets,loadServerDraft}=await component('src/persist.ts');
  const {reorder}=await component('src/model.ts');
  const eps=['a','b','c'],frames=eps.flatMap(id=>[id+1,id+2]);
  const draft={episodes:reorder(eps,2,0),frames:reorder(frames,5,1),cover:{frameId:'c2'},metadata:{categoryIds:['a'],tagIds:['b']}};
  assert.deepEqual(reorder(eps,-1,0),eps);assert.equal(draft.frames[1],draft.cover.frameId);
  const urls=[];
  t.mock.method(globalThis,'fetch',async url=>{urls.push(url);return Response.json(url.includes('assets')?{items:[],next:null}:{draft,version:2})});
  await listAssets({dimension:'group',source:'g',topic:'42',batch:'201',q:'title'},'cursor');
  assert.match(urls[0],/batch=201/);assert.match(urls[0],/q=title/);
  assert.deepEqual((await loadServerDraft('collection')).draft,draft);
});
test('batch URL identifies real source and retry excludes uncertain outcomes',async()=>{
  const {batchUrl,retryIds,historyRange}=await import('../src/telegram-intake-api.ts');
  const job={id:'201',source:'chat-1',state:'finished',ids:[1,2,3],results:['unknown','sent','absent'].map((status,i)=>({status,messageId:i+1}))};
  assert.equal(batchUrl(job),'#/library?batch=201&source=chat-1');
  assert.deepEqual(retryIds(job),[3]);assert.deepEqual(retryIds({...job,state:'claimed'}),[]);
  assert.throws(()=>historyRange({first:'3',last:'2',start:'',end:''}));
});
export async function component(entry,overrides={}){
  const {outputFiles}=await build({entryPoints:[entry],bundle:true,platform:'node',packages:'external',write:false,format:'cjs',loader:{'.webm':'empty','.jpg':'empty','.css':'empty'},define:{'import.meta.env.DEV':'false'}});
  const module={exports:{}};
  const require=createRequire(import.meta.url);
  Function('require','module',outputFiles[0].text)(name=>overrides[name]??require(name),module);
  return module.exports;
}
test('navigation renders every deep link; filter replace and history restore',async()=>{
  const {resolveRoute,writeRoute,subscribeRoute}=await import('../src/app-routes.ts');
  const hash='#/library?batch=201&source=chat-1';
  assert.equal(resolveRoute('').page,'overview');assert.equal(resolveRoute('#/bad').page,'overview');
  assert.deepEqual(Object.fromEntries(resolveRoute(hash).query),{batch:'201',source:'chat-1'});
  const legacyIntake=resolveRoute('#/intake');
  assert.equal(legacyIntake.page,'tasks');assert.equal(legacyIntake.query.get('recovery'),'true');
  const {AppShell}=await component('src/app-shell.tsx');
  const html=renderToStaticMarkup(createElement(AppShell,{page:'library'}));
  assert.match(html,/href="#\/tasks/);
  assert.doesNotMatch(html,/href="#\/intake(?:[?"])/);
  assert.doesNotMatch(html,/中转收件|作品草稿|href="#\/drafts/);
  const oldDraft=resolveRoute('#/drafts?slot=collection%3Aabc');
  assert.equal(oldDraft.page,'library');
  assert.equal(oldDraft.query.get('slot'),'collection:abc');
  assert.equal(resolveRoute('#/drafts').page,'library');
  assert.match(html,/aria-current="page"/);
  const {TasksPage}=await component('src/pages/collection-tasks.tsx');
  const tasks=renderToStaticMarkup(createElement(TasksPage,{query:legacyIntake.query,onAssetsChanged(){}}));
  assert.match(tasks,/<details class="task-recovery" open="">/);
  assert.match(tasks,/刷新补录状态/);
  assert.match(tasks,/任务编号/);
  const events=[],calls=[];
  global.window=Object.assign(new EventTarget(),{location:{hash},history:{pushState(){calls.push('push')},replaceState(){calls.push('replace')}}});
  const off=subscribeRoute(()=>events.push(window.location.hash));
  writeRoute('library',new URLSearchParams('source=chat-2'));writeRoute('tasks');
  window.dispatchEvent(new Event('hashchange'));window.dispatchEvent(new Event('popstate'));off();
  assert.deepEqual(calls,['replace','push']);assert.equal(events.length,4);
  delete global.window;
});
test('configured source page does not read the Telegram account directory until adding a source',async t=>{
  let states=[],index=0,effects=[];
  const hooks={
    useState(initial){const i=index++;if(!(i in states))states[i]=typeof initial==='function'?initial():initial;
      return [states[i],next=>{states[i]=typeof next==='function'?next(states[i]):next}];},
    useRef(value){return hooks.useState(()=>({current:value}))[0]},
    useEffect(effect){effects.push(effect)},
  };
  const {SourcesPage}=await component('src/pages/sources.tsx',{react:hooks});
  const fixed={id:'fixed-group',name:'固定采集群',revision:1,fixed:true,peer:'-1007001',kind:'group',topic:'all'};
  const account={account:'user:7',phone:null,displayName:'测试账号',username:null,sessionStatus:'authorized',checkedAt:null,
    snapshot:'snapshot',sources:[fixed],defaultAccount:true,selectedChannel:false,jobs:[],originalJobs:0,blockers:[]};
  const requests=[];
  t.mock.method(globalThis,'fetch',async path=>{
    requests.push(path);
    if(path==='/api/telegram/settings')return Response.json({accounts:['user:7'],relay:'-1009000',relayName:'中转频道'});
    if(path==='/api/telegram/sources')return Response.json([]);
    if(path==='/api/telegram/accounts')return Response.json({accounts:[account]});
    if(path.startsWith('/api/telegram/sources/dialogs?'))return Response.json([
      {peer:'-1007002',name:'待添加群',kind:'group',forum:false},
    ]);
    throw Error(`Unexpected request ${path}`);
  });
  const props={query:new URLSearchParams(),sources:[],workerReady:true,sourceError:'',sourcesLoading:false,
    reloadSources(){},onAssetsChanged(){}};
  function render(){index=0;effects=[];return SourcesPage(props)}
  const text=node=>Array.isArray(node)?node.map(text).join(''):typeof node==='string'||typeof node==='number'?String(node):
    node?.props?text(node.props.children):'';
  function find(node,predicate){
    if(Array.isArray(node)){for(const child of node){const match=find(child,predicate);if(match)return match}return;}
    if(!node?.props)return;
    return predicate(node)?node:find(node.props.children,predicate);
  }
  let tree=render();
  const cleanup=effects.map(effect=>effect());
  await new Promise(resolve=>setImmediate(resolve));
  tree=render();
  assert.match(text(tree),/固定采集群/);
  assert.doesNotMatch(text(tree),/待添加群/);
  assert.equal(requests.some(path=>path.includes('/dialogs?')||path.includes('/dialogs-page?')),false);
  const add=find(tree,node=>node.type.name==='Button'&&text(node.props.children).includes('添加来源'));
  assert.ok(add);
  add.props.onClick();
  await new Promise(resolve=>setImmediate(resolve));
  tree=render();
  assert.ok(requests.some(path=>path.includes('/dialogs?account=user%3A7')));
  assert.match(text(tree),/待添加群/);
  cleanup.filter(value=>typeof value==='function').forEach(dispose=>dispose());
});
