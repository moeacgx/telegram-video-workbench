import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import type {ChangeEvent, DragEvent, KeyboardEvent, ReactNode} from 'react';
import {createRoot} from 'react-dom/client';
import {AlertCircle,ArrowDown,ArrowUp,Check,ChevronDown,ChevronUp,Film,FolderOpen,GripVertical,ImagePlus,Images,Maximize2,Pencil,RotateCcw,Save,Search,Send,SlidersHorizontal,Trash2,Upload,X} from 'lucide-react';
import {channels,groups,itemIds,library,reorder,restore,draftKey,sampleCard,sourceById,sourceName,storageKey,time,topicName,loadTopics,frameLabel} from './model';
import type {Card,Draft,Frame,Topic} from './model';
import {Button,Modal} from './ui';
import './style.css';
import {useLibraryCleanup} from './library-cleanup';
import {albumCollage,albumMediaLabel,albumMessageRange,albumPhotoIds,albumPhotoMembers,albumSelectableIds,albumStatusSummary,albumVideoIds,albumVideoMembers,groupLibraryCards} from './library-album';
import type {LibraryAlbumGroup} from './library-album';
import {clearTelegramThumbnails,TelegramThumbnail} from './telegram-thumbnail';
import {PhotoLightbox} from './photo-lightbox';
import type {PhotoLightboxItem} from './photo-lightbox';
import {cardThumbnail} from './asset-thumbnail-source';
import type {LibraryCounts} from './persist';
import {deleteServerDraft,detectMode,listAssets,listServerDrafts,listSources,loadDraftAssets,loadServerDraft,loadServerTopics,pruneUnusedPhotos,readIntakeStatus,readSlotDraft,removeSlotDraft,saveServerDraft,slotKey,slotOf,writeSlotDraft} from './persist';
import {readSession} from './admin-auth';
import {useSyncExternalStore} from 'react';
import {resolveRoute,subscribeRoute,writeRoute} from './app-routes';
import {AppShell} from './app-shell';
import {OverviewPage} from './pages/overview';
import {SourcesPage} from './pages/sources';
import {TelegramAccountsPage} from './pages/telegram-accounts';
import {TasksPage} from './pages/collection-tasks';
import {LibraryPage} from './pages/library';
import {PublishQueuePage} from './pages/publish-queue';
import {PublishHistoryPage} from './pages/publish-history';
import {FieldRulesPage} from './pages/field-rules';
import {ConnectionsPage,TelegramConnectionsPage} from './pages/connections';
import {OperationsPage} from './pages/operations';
import type {AssetFilter,IntakeStatus,Mode,ServerAsset,ServerSource,TopicFetchStatus} from './persist';
import {ImageSettings,PublishPreview,SharedImageSettings,WorkRoutes,loadSettings,summarizeDestination} from './routes';
import type {Overrides} from './routes';
import {readImageDefaults} from './publication-api';
import type {SharedImageDefaults} from './publication-api';
import {PublishOptions,PushSettings,selectedSiteOptions,useBunnyDirectory,useSiteDirectory} from './push';
import {PointInput,PointSource,useTimepoints,type PointInputs} from './timepoints';
import {AssetTitleEditor,AssetTitleStatus} from './asset-title';
import {WorkTitleInput} from './work-title-input';
import {workTitleParts} from './work-title';
import {AssetFieldsEditor} from './asset-fields-editor';
import {FieldRulesBatch,FieldRulesSettings} from './field-rules';
import {latestAssetTitle,startAssetTitleRequest,updateKnownAssetTitle} from './asset-title-state';
import type {AssetTitleSnapshot,KnownAsset} from './asset-title-state';
import {AlbumEditor} from './album-editor';
import {exportFailed,mergePhotos,pullPhotoOriginals} from './album-photos';
import type {PhotoImportItem,PhotoImportOption} from './album-photos';

type Dimension='all'|'channel'|'group';
type AssetStatus='idle'|'loading'|'ready'|'more'|'auth_required'|'auth_not_configured'|'error';
type TopicState={key:string;items:Topic[];status:TopicFetchStatus|'ready';message:string;stale:boolean};
const ORIGIN_LABEL:Record<string,string>={bot_dm:'Bot 私聊收件',relay:'直接投到中转频道',source:'来源采集'};
const DELIVERY:Record<string,string>={pending:'投递中',unknown:'结果未知，待核对',absent:'核对为未送达',permission_denied:'权限拒绝',content_protected:'内容受保护',unsupported_form:'发送形式不支持'};
function cardOfAsset(a:ServerAsset):Card{
  const d=a.delivery;
  return {id:a.id,title:a.title,source:a.sourceId??'',sourceName:a.sourceName??ORIGIN_LABEL[a.origin]??'来源不明',kind:a.sourceKind,
    topicId:a.topicId??undefined,topicName:a.topicName??undefined,messageId:a.messageId??undefined,
    received:a.receivedAt?a.receivedAt.slice(0,10):'',still:'',
    duration:(a.media.durationMs??0)/1000,real:true,mediaKind:a.media.kind as Card['mediaKind'],
    album:a.album?{groupId:a.album.groupId,index:a.album.index,size:a.album.size,key:a.album.key??null}:null,
    note:d?(d.status==='sent'?'已进中转频道':`中转：${DELIVERY[d.status]??d.status}`):'尚未投递'};
}
const unloaded=(id:string):Card=>({id,title:`素材 ${id.slice(0,8)}`,source:'',sourceName:'未在当前列表中',kind:null,received:'',still:'',duration:0,real:true});
const photoLightboxItems=(cards:Card[]):PhotoLightboxItem[]=>albumPhotoMembers(cards).flatMap(card=>{
  const thumb=cardThumbnail(card);
  return thumb.kind==='telegram'?[{assetId:thumb.assetId,title:card.title,messageId:card.messageId,sourceName:card.sourceName,note:card.note}]:[];
});
function sourceStrip(st:IntakeStatus|null){
  if(!st)return '正在读取服务器的收片状态…';
  const on=(v:string)=>v==='not_configured'?'未接入':'已接入';
  const labels:Record<string,string>={online:'在线',offline:'无近期心跳',not_configured:'未接入',
    disabled:'未启用',incomplete:'配置未齐，请查看服务连接',stale:'等待最新配置心跳',
    no_accounts:'在线，暂无可领取账号',partial:'在线，部分来源可领取',unavailable:'状态暂不可读'};
  return `素材来自服务器登记的收片（${st.store==='postgres'?'PostgreSQL':'进程内存储'}），已配置来源 ${st.sources.configured} 个 · 采集 Worker ${labels[st.transports.source]??on(st.transports.source)} · Bot ${labels[st.transports.bot]??on(st.transports.bot)} · 话题读取${on(st.transports.topics)}`;
}
import {targetForSlot,type DraftTarget as Target,type Slot} from './persist';
const targetKey=(t:Target)=>t.kind==='album'?`album:${t.id}` as const:slotOf(t.kind==='single'?t.id:null,t.id);
const resumeKey=`${storageKey}:open-editor`;

function rememberEditor(target:Target|null){
  try{
    if(target)localStorage.setItem(resumeKey,targetKey(target));
    else localStorage.removeItem(resumeKey);
  }catch{/* An optional reopen pointer must not prevent editing or saving. */}
}

function savedEditor():Target|null{
  try{
    const key=localStorage.getItem(resumeKey);
    if(!key)return null;
    const next=targetForSlot(key);
    if(!next)return null;
    if(next.kind==='single'&&!itemIds.includes(next.id))return null;
    if(!readSlotDraft(key))return null;
    return next;
  }catch{/* Storage may be unavailable. */}
  return null;
}

function Controls({name,index,count,move}:{name:string;index:number;count:number;move:(to:number)=>void}){
  return <div className="sort-controls"><Button className="icon" variant="ghost" aria-label={`${name}前移`} disabled={!index} onClick={()=>move(index-1)}><ArrowUp size={14}/></Button><Button className="icon" variant="ghost" aria-label={`${name}后移`} disabled={index===count-1} onClick={()=>move(index+1)}><ArrowDown size={14}/></Button></div>;
}
function sortable(kind:string,id:string,drop:(id:string)=>void){return {
  onDragStart:(e:DragEvent)=>{e.dataTransfer.setData(`application/x-winter-${kind}`,id);e.dataTransfer.effectAllowed='move'},
  onDragOver:(e:DragEvent)=>{if(e.dataTransfer.types.includes(`application/x-winter-${kind}`))e.preventDefault()},
  onDrop:(e:DragEvent)=>{e.preventDefault();const from=e.dataTransfer.getData(`application/x-winter-${kind}`);if(from)drop(from)},
}}
/** ← → on a focused gallery card reorders it; dragging is the pointer equivalent. */
function keySort(index:number,count:number,move:(to:number)=>void){
  return (e:KeyboardEvent)=>{if(e.target!==e.currentTarget)return;if(e.key==='ArrowLeft'&&index>0){e.preventDefault();move(index-1)}else if(e.key==='ArrowRight'&&index<count-1){e.preventDefault();move(index+1)}};
}
function App(){
  const hash=useSyncExternalStore(subscribeRoute,()=>location.hash);
  const {page,query}=resolveRoute(hash);
  const [localDimension,setLocalDimension]=useState<Dimension>('all');
  const [localChannel,setLocalChannel]=useState('');
  const [localGroup,setLocalGroup]=useState('');
  const [localTopic,setLocalTopic]=useState('');
  const [topicState,setTopicState]=useState<TopicState|null>(null);
  const [assetTopicNames,setAssetTopicNames]=useState<Record<string,{binding:string;names:Record<string,string>}>>({});
  const [assetTopicTick,setAssetTopicTick]=useState(0);
  const assetTopicRetry=useRef<{key:string;count:number;failed:string[]}>({key:'',count:0,failed:[]});
  const [attempt,setAttempt]=useState(0);
  const [serverSources,setServerSources]=useState<ServerSource[]>([]);
  const [sourceError,setSourceError]=useState('');
  const [sourcesLoading,setSourcesLoading]=useState(false);
  const [sourceAttempt,setSourceAttempt]=useState(0);
  const [authenticated,setAuthenticated]=useState(false);
  // Formal mode: the grid is the server's registered intake, one page at a time.
  const [assetIds,setAssetIds]=useState<string[]>([]);
  const [assetView,setAssetView]=useState<{key:string;next:string|null;status:AssetStatus;error:string;counts?:LibraryCounts}|null>(null);
  const [assetAttempt,setAssetAttempt]=useState(0);
  const [sessionAttempt,setSessionAttempt]=useState(0);
  // Every server asset seen this session, so picks made under another filter keep their titles.
  const [known,setKnown]=useState<Map<string,KnownAsset>>(new Map());
  const [intake,setIntake]=useState<IntakeStatus|null>(null);
  const assetRequest=useRef<(AbortController&{paging:boolean})|null>(null);
  const [settings,setSettings]=useState(loadSettings);
  const [sharedSettings,setSharedSettings]=useState<SharedImageDefaults|null>(null);
  const [sharedSettingsError,setSharedSettingsError]=useState('');
  const [sharedSettingsAttempt,setSharedSettingsAttempt]=useState(0);
  const [picked,setPicked]=useState<string[]>([]);
  const [savedTick,setSavedTick]=useState(0);
  const [target,setTarget]=useState<Target|null>(null);
  const [drafts,setDrafts]=useState<Record<string,Draft>>({});
  const [draft,setDraft]=useState<Draft|null>(null);
  const publishChoices=useRef(new Map<string,boolean>());
  const [publicMode,setPublicMode]=useState(false);
  const [active,setActive]=useState('');
  const [raw,setRaw]=useState<PointInputs>({});
  const [busy,setBusy]=useState(false);
  const [pulling,setPulling]=useState(false);
  const pullingRef=useRef(false);
  const [dirty,setDirty]=useState(false);
  const [notice,setNotice]=useState('');
  const [issue,setIssue]=useState('');
  const [resetOpen,setResetOpen]=useState(false);
  const [mode,setMode]=useState<Mode|null>(null);
  // Saved summaries and the version each open draft was based on.
  const [serverDrafts,setServerDrafts]=useState<Map<string,{version:number;title:string}>>(new Map());
  const [bases,setBases]=useState<Record<string,number|null>>({});
  const editorRequest=useRef(0);
  const opener=useRef<HTMLElement|null>(null);
  // Targets with unsaved edits, so reopening an in-memory draft keeps its 未保存 state honest.
  const dirtyKeys=useRef<Set<string>>(new Set());
  const server=mode?.kind==='server';
  const formal=mode?.kind==='server'&&mode.ok;
  const signedIn=formal&&authenticated;
  const source=page==='library'?query.get('source')??'':'';
  const kind=serverSources.find(s=>s.id===source)?.kind??query.get('dimension');
  const dimension:Dimension=server?kind==='channel'||kind==='group'?kind:'all':localDimension;
  const channelId=server?dimension==='channel'?source:'':localChannel;
  const groupId=server?dimension==='group'?source:'':localGroup;
  const topicId=server?query.get('topic')??'':localTopic;
  function changeFilter(key:string,value:string){
    if(key==='dimension')query.delete('source');
    if(key==='source'||key==='dimension'){query.delete('batch');query.delete('topic')}
    value?query.set(key,value):query.delete(key);
    writeRoute('library',query);
  }
  const setDimension=server?(v:Dimension)=>changeFilter('dimension',v):setLocalDimension;
  const setChannelId=server?(v:string)=>changeFilter('source',v):setLocalChannel;
  const setGroupId=server?(v:string)=>changeFilter('source',v):setLocalGroup;
  const setTopicId=server?(v:string)=>changeFilter('topic',v):setLocalTopic;
  const acceptSharedSettings=useCallback((value:SharedImageDefaults)=>{
    setSharedSettings(previous=>previous&&previous.defaultsRevision>value.defaultsRevision?previous:value);
    setSharedSettingsError('');
  },[]);
  useEffect(()=>{
    if(!signedIn){publishChoices.current.clear();setSharedSettings(null);setSharedSettingsError('');return}
    const abort=new AbortController();
    readImageDefaults(abort.signal).then(result=>{
      if(!abort.signal.aborted)acceptSharedSettings(result);
    }).catch(reason=>{
      if(!abort.signal.aborted)setSharedSettingsError(reason instanceof Error?reason.message:'无法读取共享图片默认值。');
    });
    return ()=>abort.abort();
  },[signedIn,target,sharedSettingsAttempt,acceptSharedSettings]);
  useEffect(()=>{if(!target)return;const k=targetKey(target);if(dirty)dirtyKeys.current.add(k);else dirtyKeys.current.delete(k)},[dirty,target]);

  useEffect(()=>{
    let live=true;
    detectMode().then(m=>{
      if(!live)return;
      setMode(m);
      if(m.kind==='local'){
        const saved=savedEditor();
        if(saved)void openTarget(saved);
      }
      if(m.kind==='server')document.title='视频中转工作台';
    });
    return ()=>{live=false};
  },[]);

  useEffect(()=>{
    if(!formal)return;
    let live=true;
    const fail=(e:Error)=>{if(live)setIssue(e.message)};
    let timer:ReturnType<typeof setTimeout>;
    const refreshIntake=()=>void readIntakeStatus().then(status=>{if(live)setIntake(status)}).catch((e:Error)=>{
      if(!live)return;
      setIntake(previous=>previous&&{...previous,transports:{...previous.transports,source:'unavailable',bot:'unavailable'}});
      if('status' in e&&e.status===401){clearTelegramThumbnails();location.replace('/');return}
      if(!timer)fail(e);
    }).finally(()=>{if(live)timer=setTimeout(refreshIntake,20000)});
    void readSession().then(session=>{
      if(!live)return;
      setSourcesLoading(session.authenticated);
      setAuthenticated(session.authenticated);
      if(!session.authenticated){clearTelegramThumbnails();location.replace('/');return}
      refreshIntake();
    }).catch(fail);
    return ()=>{live=false;clearTimeout(timer)};
  },[formal,sessionAttempt]);

  useEffect(()=>{
    if(!signedIn||target)return;
    let live=true;
    listServerDrafts().then(list=>{
      if(live)setServerDrafts(list);
    }).catch(error=>{if(live)setIssue(error.message)});
    return ()=>{live=false};
  },[signedIn,page,target]);

  useEffect(()=>{
    if(!formal||!authenticated)return;
    let live=true;
    setSourcesLoading(true);
    setSourceError('');
    void listSources().then(list=>{if(live)setServerSources(list)}).catch(error=>{
      if(live){setServerSources([]);setSourceError((error as Error).message)}
    }).finally(()=>{if(live)setSourcesLoading(false)});
    return ()=>{live=false};
  },[formal,authenticated,sessionAttempt,sourceAttempt]);

  const hasTopicPicker=(!server&&dimension==='group')||(dimension==='group'&&serverSources.some(source=>source.id===groupId&&source.topics==='forum'));
  const topicKey=hasTopicPicker&&groupId?JSON.stringify([groupId,attempt,sessionAttempt,server]):'';
  const currentTopics=topicState?.key===topicKey?topicState:null;
  const topics=currentTopics?.items??[];
  const topicStatus=currentTopics?.status??(topicKey?'loading':'idle');
  const topicError=currentTopics?.message??'';
  const topicStale=currentTopics?.stale??false;
  useEffect(()=>{
    if(!topicKey){setTopicState(null);return}
    const controller=new AbortController();
    const show=(result:Omit<TopicState,'key'>)=>{if(!controller.signal.aborted)setTopicState({key:topicKey,...result})};
    const fail=(e:Error)=>show({items:[],status:'error',message:e.message,stale:false});
    if(server){
      void loadServerTopics(groupId,attempt>0,controller.signal)
        .then(r=>show({items:r.topics,stale:r.stale,status:r.status==='ok'?'ready':r.status,
          message:r.status==='rate_limited'&&r.retryAfter?`${r.message}（约 ${r.retryAfter} 秒后可重试）`:r.message}))
        .catch(fail);
    }else{
      void loadTopics(groupId).then(list=>show({items:list,status:'ready',message:'',stale:false})).catch(fail);
    }
    return ()=>controller.abort();
  },[topicKey,groupId,attempt,server]);
  const sourceBinding=(source:ServerSource)=>`${source.kind}|${source.peer??''}|${source.account}`;
  const assetTopicGroupsKey=server&&page==='library'?JSON.stringify([...new Set(assetIds.map(id=>known.get(id)?.asset).filter((a):a is ServerAsset=>!!a&&!!a.topicId&&a.sourceKind==='group'&&!!a.sourceId).map(a=>a.sourceId!))].filter(sourceId=>serverSources.some(s=>s.id===sourceId&&s.topics==='forum')).sort().map(sourceId=>{
    const source=serverSources.find(s=>s.id===sourceId);
    return [sourceId,source?sourceBinding(source):''];
  })):'';
  useEffect(()=>{
    if(!formal||!assetTopicGroupsKey)return;
    const controller=new AbortController();
    let retry:ReturnType<typeof setTimeout>|undefined;
    const allPairs=JSON.parse(assetTopicGroupsKey) as [string,string][];
    const allGroups=allPairs.map(([sourceId])=>sourceId);
    if(assetTopicRetry.current.key!==assetTopicGroupsKey){
      assetTopicRetry.current={key:assetTopicGroupsKey,count:0,failed:[]};
    }
    const state=assetTopicRetry.current;
    const groups=state.count>0?state.failed:allGroups;
    const failed: string[]=[];
    const load=async()=>{
      let retryDelay=0;
      for(const sourceId of groups){
        if(controller.signal.aborted)return;
        const binding=allPairs.find(([id])=>id===sourceId)?.[1]??'';
        try{
          const result=await loadServerTopics(sourceId,false,controller.signal);
          if(controller.signal.aborted)return;
          if(result.status!=='ok'){
            failed.push(sourceId);
            if(result.status==='no_permission'||result.status==='no_account'||result.status==='empty'){
              setAssetTopicNames(previous=>{
                if(!(sourceId in previous))return previous;
                const next={...previous};
                delete next[sourceId];
                return next;
              });
            }
            if(result.status==='error'||result.status==='rate_limited'){
              retryDelay=Math.max(retryDelay,result.retryAfter?Math.min(60000,Math.max(4000,result.retryAfter*1000)):4000);
            }
            continue;
          }
          setAssetTopicNames(previous=>{
            const names:Record<string,string>={};
            for(const topic of result.topics)names[topic.id]=topic.name;
            const current=previous[sourceId];
            if(current&&current.binding===binding&&JSON.stringify(current.names)===JSON.stringify(names))return previous;
            return {...previous,[sourceId]:{binding,names}};
          });
        }catch{
          if(!controller.signal.aborted){
            failed.push(sourceId);
            retryDelay=Math.max(retryDelay,4000);
          }
        }
      }
      state.failed=failed;
      if(retryDelay>0&&failed.length&&state.count<3&&!controller.signal.aborted){
        state.count+=1;
        retry=setTimeout(()=>setAssetTopicTick(value=>value+1),retryDelay);
      }
    };
    void load();
    return ()=>{controller.abort();if(retry)clearTimeout(retry)};
  },[formal,assetTopicGroupsKey,page,sessionAttempt,assetTopicTick]);

  // The server filters by configured source id and stable topic id. A filter change starts a new query and the
  // guard drops whatever the old one still returns; "load more" checks the same key before appending.
  const filter:AssetFilter=dimension==='channel'?{dimension,source:channelId||undefined}
    :dimension==='group'?{dimension,source:groupId||undefined,topic:groupId&&topicId?topicId:undefined}:{dimension:'all'};
  if(server&&page==='library')Object.assign(filter,{source:source||undefined,batch:query.get('batch')||undefined,q:query.get('q')||undefined,received:query.get('received')||undefined});
  const filterKey=JSON.stringify(filter);
  const assetKey=JSON.stringify([filterKey,assetAttempt,sessionAttempt]);
  const currentAssets=assetView?.key===assetKey?assetView:null;
  const assetStatus=currentAssets?.status??'idle';
  const assetNext=currentAssets?.next??null;
  const assetError=currentAssets?.error??'';
  const clearRestrictedAssets=()=>{
    clearTelegramThumbnails();
    setKnown(new Map());
    setAssetIds([]);
    setPicked([]);
  };
  const remember=(items:ServerAsset[],request:number,onlyMissing=false)=>setKnown(previous=>{
    const next=new Map(previous);
    for(const asset of items){
      const current=next.get(asset.id);
      if(onlyMissing&&current?.asset)continue;
      const title=asset.titleSync?latestAssetTitle(current?.title,{value:asset.titleSync,request}):current?.title;
      next.set(asset.id,{asset,title,sourceText:asset.media.caption});
    }
    return next;
  });
  const updateAssetTitle=useCallback((id:string,incoming:AssetTitleSnapshot,sourceText:string|null)=>{
    setKnown(previous=>updateKnownAssetTitle(previous,id,incoming,sourceText));
  },[]);
  useEffect(()=>{
    if(!signedIn||!target||!draft)return;
    const ids=new Set([...(draft.episodes??[]).map(episode=>episode.asset),...(draft.photos??[]).map(photo=>photo.asset)]);
    const missing=[...ids].filter(id=>!known.get(id)?.asset);
    if(!missing.length)return;
    const controller=new AbortController();
    const request=startAssetTitleRequest();
    void loadDraftAssets(missing,controller.signal).then(items=>{
      if(!controller.signal.aborted&&items.length)remember(items,request,true);
    });
    return ()=>controller.abort();
  },[signedIn,target,draft?.id,(draft?.photos??[]).map(photo=>photo.asset).join(',')]);
  useEffect(()=>{
    if(!signedIn||page!=='library')return;
    const controller=Object.assign(new AbortController(),{paging:false});
    const request=startAssetTitleRequest();
    assetRequest.current=controller;
    setAssetIds([]);
    setAssetView({key:assetKey,next:null,status:'loading',error:''});
    void listAssets(JSON.parse(filterKey),null,controller.signal).then(page=>{
      if(controller.signal.aborted)return;
      if(page.status==='ok'){
        remember(page.items,request);setAssetIds(page.items.map(item=>item.id));setAssetView({key:assetKey,next:page.next,status:'ready',error:'',counts:page.counts});
      }else{
        if(page.status==='auth_required'||page.status==='auth_not_configured')clearRestrictedAssets();
        setAssetView({key:assetKey,next:null,status:page.status,error:page.message});
      }
    });
    return ()=>controller.abort();
  },[signedIn,filterKey,assetKey,page]);
  const loadMore=async()=>{
    const controller=assetRequest.current;
    if(!controller||controller.paging||!currentAssets||!assetNext||assetStatus!=='ready')return;
    controller.paging=true;
    const request=startAssetTitleRequest();
    setAssetView({...currentAssets,status:'more'});
    const page=await listAssets(filter,assetNext,controller.signal);
    if(controller.signal.aborted)return;
    controller.paging=false;
    if(page.status==='ok'){
      remember(page.items,request);setAssetIds(ids=>[...new Set([...ids,...page.items.map(item=>item.id)])]);
      setAssetView({key:assetKey,next:page.next,status:'ready',error:'',counts:page.counts});
    }else{
      if(page.status==='auth_required'||page.status==='auth_not_configured')clearRestrictedAssets();
      setAssetView({key:assetKey,next:null,status:page.status,error:page.message});
    }
  };

  useEffect(()=>{if(!target||!draft)return;const key=targetKey(target);setDrafts(m=>m[key]===draft?m:{...m,[key]:draft})},[draft,target]);

  const pendingDrafts=new Map(serverDrafts);
  for(const [key,work] of Object.entries(drafts)){
    if(dirtyKeys.current.has(key)||(work.episodes??[]).some(episode=>raw[episode.id]))pendingDrafts.set(key,{version:0,title:work.title});
  }
  const localSaved=useMemo(()=>{
    if(server)return null;
    const ids=new Set(itemIds.filter(id=>!!restore(id)));
    const collection=!!restore();
    try{
      for(let i=0;i<localStorage.length;i++){
        const storedName=localStorage.key(i);
        if(!storedName?.startsWith(`${storageKey}:`))continue;
        const slot=storedName.slice(storageKey.length+1);
        if(!slot.startsWith('album:')&&!slot.startsWith('collection:'))continue;
        const value=readSlotDraft(slot);
        for(const photo of value?.photos??[])ids.add(photo.asset);
      }
      for(const [slot,value] of Object.entries(drafts)){
        if(!dirtyKeys.current.has(slot)||slot==='collection')continue;
        for(const photo of value.photos??[])ids.add(photo.asset);
      }
    }catch{/* Storage may be unavailable. */}
    return {ids,collection};
  },[server,savedTick,drafts]);
  const savedIds=new Set<string>();
  if(localSaved)localSaved.ids.forEach(id=>savedIds.add(id));
  else{
    for(const key of pendingDrafts.keys())if(key.startsWith('single:'))savedIds.add(key.slice(7));
    for(const [key,value] of Object.entries(drafts)){
      if(!pendingDrafts.has(key)&&!dirtyKeys.current.has(key))continue;
      if(key.startsWith('collection')||key.startsWith('album:')||key.startsWith('single:'))
        for(const photo of value.photos??[])savedIds.add(photo.asset);
    }
  }
  const savedCollection=localSaved?.collection;
  const hasCollection=!server&&(savedCollection||!!drafts.collection);
  const draftCount=server?pendingDrafts.size:savedIds.size+(savedCollection?1:0);

  const menu=(kind:'channel'|'group')=>server?serverSources.filter(s=>s.kind===kind):(kind==='channel'?channels:groups);
  const channelOptions=menu('channel');
  const groupOptions=menu('group');
  const cardOf=(id:string):Card=>{
    if(!server)return sampleCard(id);
    const item=known.get(id);
    const card=item?.asset?cardOfAsset(item.asset):unloaded(id);
    return {...card,title:item?.title?.value.title??card.title,titleSync:item?.title?.value,sourceText:item?.sourceText};
  };
  const visible:Card[]=server?(currentAssets&&(assetStatus==='ready'||assetStatus==='more')?assetIds.map(cardOf):[]):library.filter(it=>{
    if(dimension==='all')return true;
    if(dimension==='channel')return sourceById[it.source]?.kind==='channel'&&(!channelId||it.source===channelId);
    if(sourceById[it.source]?.kind!=='group')return false;
    if(!groupId)return true;
    if(it.source!==groupId)return false;
    return !topicId||it.topicId===topicId;
  }).map(it=>sampleCard(it.id));
  const topicLabel=(sourceId:string,topicId?:string)=>{
    const source=serverSources.find(item=>item.id===sourceId);
    const bound=source&&source.topicId&&String(source.topicId)===topicId?source.topicName:undefined;
    const cached=assetTopicNames[sourceId];
    const live=cached&&source&&cached.binding===sourceBinding(source)?cached.names[topicId??'']:undefined;
    return (sourceId===groupId?topics.find(t=>t.id===topicId)?.name:undefined)
      ||live||bound||(!server?topicName(sourceId,topicId):'')||'';
  };

  const ep=draft?.episodes?.find(e=>e.id===active)||draft?.episodes?.[0];
  const number=(id:string)=>(draft?.episodes?.findIndex(e=>e.id===id)??-1)+1;

  // Keep the grid control that started the flow; a button inside another overlay is not a valid return target.
  const rememberFocus=()=>{const el=document.activeElement as HTMLElement|null;if(el&&!el.closest('[role=dialog]'))opener.current=el};
  const giveFocusBack=()=>requestAnimationFrame(()=>opener.current?.focus({preventScroll:true}));

  const edit=(patch:Partial<Draft>,keepKeys=false)=>{
    const revision=patch.revision??crypto.randomUUID();
    setDraft(prev=>prev?{...prev,...patch,revision:keepKeys?prev.revision:revision}:prev);
    setDirty(true);setNotice('');
  };
  const switchTo=(id:string)=>{
    setIssue('');
    setActive(id);
  };
  const freshSingle=(id:string):Draft=>{const item=cardOf(id);return {id:crypto.randomUUID(),title:item.title,note:'',date:server?'':'2026-12-06',permission:'公开',episodes:[{id:crypto.randomUUID(),asset:id,title:item.title}],frames:[],cover:null}};
  const openTarget=async(next:Target,fresh=false)=>{
    rememberFocus();
    if(server&&fresh&&next.kind==='collection')next={kind:'collection',id:crypto.randomUUID()};
    const request=++editorRequest.current;
    const key=targetKey(next);
    const single=next.kind==='single'?next.id:null;
    const slot=key;
    if(mode?.kind==='server'&&!mode.ok){setIssue(`服务器未就绪（${mode.reason}）：无法读取或保存草稿。`);return}
    const unsaved=dirtyKeys.current.has(key)||(drafts[key]?.episodes??[]).some(episode=>raw[episode.id]);
    const inMemory=fresh||server&&!unsaved?null:drafts[key]??null;
    let stored:Draft|null=null;
    let base:number|null=serverDrafts.get(slot)?.version??null;
    if(!fresh&&server){
      if(inMemory)stored=null;
      else{
        try{
          const found=await loadServerDraft(slot);
          if(request!==editorRequest.current)return;
          stored=found?.draft??null;base=found?.version??null;
        }catch(e){if(request===editorRequest.current)setIssue((e as Error).message);return}
      }
    }else if(!fresh){stored=readSlotDraft(slot)}
    // Reopening keeps unsaved edits from this session; otherwise fall back to the saved draft.
    let value:Draft|null=inMemory??stored;
    const restored=!!value;
    if(!inMemory)setBases(b=>({...b,[key]:base}));
    if(!value&&next.kind==='album'){
      setIssue('没有找到这份相册草稿，可能已删除或尚未保存。');
      if(server&&page==='library'){query.delete('slot');writeRoute('library',query)}
      return;
    }
    if(!value&&next.kind==='collection'&&picked.length&&(!server||fresh)){
      value={id:next.id??crypto.randomUUID(),title:`${picked.length} 条素材的临时小合集`,note:'',date:server?'':'2026-12-06',permission:'公开',episodes:picked.map(asset=>({id:crypto.randomUUID(),asset,title:cardOf(asset).title})),frames:[],cover:null};
    }
    if(!value&&next.kind==='single')value=freshSingle(next.id);
    if(!value){setIssue('先勾选一条或多条素材，再创建小合集。');return}
    value={...value,mode:next.kind};
    const savedCopy=server?(inMemory?null:stored):readSlotDraft(slot);
    if(!server)rememberEditor(savedCopy?next:null);
    setPublicMode(publishChoices.current.get(value.id)??(next.kind==='album'?false:server&&!restored&&base===null));
    setDraft(value);setDirty(inMemory?dirtyKeys.current.has(key):!savedCopy||JSON.stringify(savedCopy)!==JSON.stringify(value));
    setActive('');setIssue('');
    setNotice(inMemory?'已回到上次的编辑内容':restored?(server?`已从服务器读回草稿（第 ${base} 版）`:'已恢复本机草稿'):'');
    setTarget(next);
    if(server&&page==='library'){
      query.set('slot',slot);writeRoute('library',query);
    }else if(server)writeRoute('library',new URLSearchParams({slot}));
  };
  useEffect(()=>{
    if(!signedIn)return;
    const slot=page==='library'?query.get('slot'):null;
    if(target&&targetKey(target)===slot)return;
    editorRequest.current++;setTarget(null);
    const next=targetForSlot(slot);
    if(next)void openTarget(next);
  },[hash,signedIn]);
  const closeEditor=()=>{
    if(busy)return;
    editorRequest.current++;
    if(!server)rememberEditor(null);
    else if(page==='library'){query.delete('slot');writeRoute('library',query)}
    else writeRoute('library');
    setTarget(null);setNotice('');setIssue('');giveFocusBack();
  };
  const moveEpisode=(from:number,to:number)=>{if(draft&&!busy&&from!==to){if(ep)setActive(ep.id);edit({episodes:reorder(draft.episodes,from,to),fixedGalleryOrder:!!draft.frames.length||draft.fixedGalleryOrder},true)}};
  const moveFrame=(from:number,to:number)=>{if(draft&&!busy&&from!==to)edit({frames:reorder(draft.frames,from,to),fixedGalleryOrder:true},true)};
  const save=async(draft:Draft):Promise<number|undefined>=>{
    if(!draft||!target||busy)return;if(!draft.title.trim()){setIssue('请填写标题后保存。');return}
    const key=targetKey(target);const single=target.kind==='single'?target.id:null;
    if(mode?.kind==='server'){
      // Server mode: only a successful API response counts as saved. No localStorage fallback.
      if(!mode.ok){setIssue(`服务器未就绪（${mode.reason}）：本次未保存，编辑内容仍在页面中。`);return}
      const price=draft.metadata?.price;
      if(price!==undefined&&(!/^[0-9]{1,10}(?:\.[0-9]{1,2})?$/.test(price)||Number(price)<=0)){
        setIssue('请填写大于 0 的价格，整数最多 10 位，小数最多 2 位。');return;
      }
      setBusy(true);setIssue('');setNotice('正在保存到服务器…');
      try{
        const saved=await saveServerDraft(key,draft,bases[key]??null);
        setBases(b=>({...b,[key]:saved.version}));
        setServerDrafts(m=>new Map(m).set(key,{version:saved.version,title:saved.draft.title}));
        setDraft(saved.draft);setDrafts(m=>({...m,[key]:saved.draft}));setSavedTick(n=>n+1);
        setDirty(false);setNotice(`已保存到服务器（第 ${saved.version} 版）`);
        return saved.version;
      }catch(e){
        setNotice('');
        setIssue((e as Error).message);
      }finally{setBusy(false)}
      return;
    }
    try{
      const stored=pruneUnusedPhotos(draft);
      localStorage.setItem(slotKey(key),JSON.stringify(stored));
      rememberEditor(target);
      setDraft(current=>current?.id===stored.id?stored:current);
      setDrafts(m=>({...m,[key]:stored}));setSavedTick(n=>n+1);
      setDirty(false);setIssue('');setNotice('已保存到本机浏览器（离线样机），刷新后可恢复');
    }
    catch{setIssue('浏览器无法保存草稿，可能是存储空间不足或已禁用。当前编辑仍在页面中。')}
  };
  const reset=()=>{
    if(mode?.kind!=='local')return;
    try{
      const remove:string[]=[];
      for(let i=0;i<localStorage.length;i++){
        const name=localStorage.key(i);
        if(!name)continue;
        if(name===storageKey){remove.push(name);continue}
        if(!name.startsWith(`${storageKey}:`))continue;
        if(targetForSlot(name.slice(storageKey.length+1)))remove.push(name);
      }
      remove.forEach(name=>localStorage.removeItem(name));
    }catch{setIssue('浏览器未允许清除本地草稿。');setResetOpen(false);return}
    rememberEditor(null);
    dirtyKeys.current.clear();
    setResetOpen(false);setRaw({});setDrafts({});setDraft(null);setTarget(null);setPicked([]);setActive('');setIssue('');setNotice('已清空本机草稿，可重新选片');setDirty(false);setSavedTick(n=>n+1);
  };

  const refreshAssets=()=>setAssetAttempt(n=>n+1);
  const removeDraft=async()=>{
    if(!target||busy)return;
    if(mode?.kind==='server'&&!mode.ok)throw Error(`服务器未就绪（${mode.reason}）：无法删除草稿。`);
    setBusy(true);setIssue('');setNotice('');
    const slot=targetKey(target) as Slot;
    const removedEpisodeIds=draft?.episodes?.map(episode=>episode.id)??[];
    try{
      if(mode?.kind==='server'){
        const savedVersion=bases[slot]??serverDrafts.get(slot)?.version??null;
        if(!draft?.id||savedVersion===null)throw Error('草稿尚未保存或已变化，请重新打开后再删除。');
        await deleteServerDraft(slot,draft.id,savedVersion);
      }else{
        removeSlotDraft(slot);
        rememberEditor(null);
      }
      setServerDrafts(current=>{const next=new Map(current);next.delete(slot);return next});
      setDrafts(current=>{const next={...current};delete next[slot];return next});
      setBases(current=>{const next={...current};delete next[slot];return next});
      dirtyKeys.current.delete(slot);
      if(removedEpisodeIds.length)setRaw(current=>{const next={...current};removedEpisodeIds.forEach(id=>delete next[id]);return next});
      setDraft(null);setTarget(null);setDirty(false);
      setNotice(mode?.kind==='server'?'草稿已删除，素材仍保留在素材库':'本机草稿已删除');
      if(page==='library'){query.delete('slot');writeRoute('library',query)}else writeRoute('library');
      refreshAssets();
    }catch(e){setIssue((e as Error).message);throw e}
    finally{setBusy(false)}
  };
  const intakeProps={query,sources:serverSources,sourceError,sourcesLoading,reloadSources:()=>setSourceAttempt(n=>n+1),initialSource:query.get('source')??'',initialTopic:query.get('topic')??'',onAssetsChanged:refreshAssets,
    workerReady:['online','partial'].includes(intake?.transports.source??''),batch:query.get('batch')??''};
  const localDraftItems=new Map<string,{key:string;label:string}[]>();
  const dirtyDrafts=Object.entries(drafts).filter(([key,value])=>dirtyKeys.current.has(key)||(value.episodes??[]).some(episode=>raw[episode.id]));
  const draftLabel=(value:Draft)=>value.mode==='album'
    ?`「${value.title.trim()||'未命名相册'}」（相册 ${value.photos?.length??0} 张）`
    :`「${value.title.trim()||'未命名作品'}」${(value.episodes?.length??0)>1?`（合集 ${value.episodes.length} 集）`:''}`;
  const draftLabelCounts=new Map<string,number>();
  for(const [,value] of dirtyDrafts){const base=draftLabel(value);draftLabelCounts.set(base,(draftLabelCounts.get(base)??0)+1)}
  for(const [key,value] of dirtyDrafts){
    const base=draftLabel(value);
    const suffix=key.startsWith('collection:')?key.slice(11,19):key.startsWith('single:')?key.slice(7,15):key.startsWith('album:')?key.slice(6,14):key;
    const label=(draftLabelCounts.get(base)??0)>1?`${base}（草稿 ${suffix}）`:base;
    for(const asset of [...new Set([...(value.episodes??[]).map(episode=>episode.asset),...(value.photos??[]).map(photo=>photo.asset)])]){
      const current=localDraftItems.get(asset)??[];
      if(!current.some(item=>item.key===key))localDraftItems.set(asset,[...current,{key,label}]);
    }
  }
  const localDraftIds=new Set(localDraftItems.keys());
  const beginPull=()=>{
    if(pullingRef.current)return false;
    pullingRef.current=true;setPulling(true);
    return true;
  };
  const endPull=()=>{pullingRef.current=false;setPulling(false)};
  const photoItems=(ids:string[])=>ids.map(id=>({id,title:cardOf(id).title||id}));
  const saveNewDraft=async(slot:Slot,draft:Draft,base:number|null)=>{
    if(mode?.kind==='server'){
      if(!mode.ok)throw Error(`服务器未就绪（${mode.reason}）：无法保存草稿。`);
      const saved=await saveServerDraft(slot,draft,base);
      dirtyKeys.current.delete(slot);
      setServerDrafts(m=>new Map(m).set(slot,{version:saved.version,title:saved.draft.title}));
      setBases(b=>({...b,[slot]:saved.version}));
      setDrafts(m=>({...m,[slot]:saved.draft}));
      setSavedTick(n=>n+1);
      return saved.draft;
    }
    writeSlotDraft(slot,draft);
    dirtyKeys.current.delete(slot);
    setDrafts(m=>({...m,[slot]:draft}));
    setSavedTick(n=>n+1);
    return draft;
  };
  const createAlbumFromPhotos=async(photoIds:string[])=>{
    const unique=[...new Set(photoIds)];
    if(!unique.length||!beginPull())return;
    if(unique.length>500){endPull();setIssue('相册最多支持 500 张图片，请减少勾选后重试。');return}
    try{
      setIssue('');setNotice('正在拉取图片原图…');
      const items=photoItems(unique);
      const result=await pullPhotoOriginals(items,({done,total})=>setNotice(`正在拉取相册图片原图 ${done}/${total}…`));
      if(result.failed.length){
        setNotice('');
        setIssue(`有 ${result.failed.length} 张图片原图拉取失败，相册未创建：${exportFailed(result.failed)}`);
        return;
      }
      if(!result.photos.length){setNotice('');setIssue('没有可用的图片素材。');return}
      const title=((items[0]?.title??'').trim()||`${result.photos.length} 张图片`).slice(0,200);
      const draft:Draft={id:crypto.randomUUID(),mode:'album',title,note:'',date:'',permission:'公开',episodes:[],frames:[],cover:null,
        photos:result.photos,coverIndex:0,metadata:{personIds:[]}};
      const slot=`album:${draft.id}` as Slot;
      const saved=await saveNewDraft(slot,draft,null);
      setNotice('');
      await openTarget({kind:'album',id:saved.id});
    }catch(error){setNotice('');setIssue((error as Error).message)}
    finally{endPull()}
  };
  const createVideoPost=async(videoIds:string[],photoIds:string[])=>{
    const uniqueVideos=[...new Set(videoIds)],uniquePhotos=[...new Set(photoIds)];
    if(!uniqueVideos.length||!uniquePhotos.length||!beginPull())return;
    if(uniquePhotos.length>200){endPull();setIssue('视频作品最多支持 200 张图片，请减少勾选后重试。');return}
    try{
      setIssue('');setNotice('正在拉取图片原图…');
      const items=photoItems(uniquePhotos);
      const result=await pullPhotoOriginals(items,({done,total})=>setNotice(`正在拉取图片原图 ${done}/${total}…`));
      if(result.failed.length){
        setNotice('');
        setIssue(`有 ${result.failed.length} 张图片原图拉取失败，未创建图文视频帖子：${exportFailed(result.failed)}`);
        return;
      }
      if(!result.photos.length){setNotice('');setIssue('没有可用的图片素材。');return}
      const id=crypto.randomUUID();
      const episodes=uniqueVideos.map(asset=>({id:crypto.randomUUID(),asset,title:cardOf(asset).title||asset}));
      const title=((cardOf(uniqueVideos[0]).title||`图文视频帖子（${result.photos.length} 张图片）`)).slice(0,300);
      const base:Draft={id,mode:'collection',title,note:'',date:'',permission:'公开',episodes,frames:[],photos:[],cover:null};
      const merged=mergePhotos(base,result.photos,episodes[0].id).draft;
      const slot=`collection:${id}` as Slot;
      await saveNewDraft(slot,merged,null);
      setNotice('');
      await openTarget({kind:'collection',id});
    }catch(error){setNotice('');setIssue((error as Error).message)}
    finally{endPull()}
  };
  const editVideoWithPhotos=async(videoId:string,photoIds:string[])=>{
    if(!videoId||!beginPull())return;
    try{
      setIssue('');setNotice(photoIds.length?'正在拉取相册图片原图…':'');
      const items=photoItems([...new Set(photoIds)]);
      const result=items.length
        ?await pullPhotoOriginals(items,({done,total})=>setNotice(`正在拉取相册图片原图 ${done}/${total}…`))
        :{photos:[],failed:[]};
      if(result.failed.length){
        setNotice('');
        setIssue(`有 ${result.failed.length} 张图片原图拉取失败，未打开视频草稿：${exportFailed(result.failed)}`);
        return;
      }
      const slot=`single:${videoId}` as Slot;
      let existing:Draft|null=server?(drafts[slot]??null):readSlotDraft(slot);
      let base=server?(bases[slot]??null):null;
      if(server&&!existing){
        if(mode?.kind==='server'&&!mode.ok)throw Error(`服务器未就绪（${mode.reason}）：无法读取草稿。`);
        const found=await loadServerDraft(slot);
        existing=found?.draft??null;base=found?.version??null;
      }
      const draft0=existing??freshSingle(videoId);
      const remaining=200-draft0.frames.length;
      const limited=mergePhotos(draft0,result.photos.slice(0,Math.max(0,remaining)),draft0.episodes?.[0]?.id);
      if(!existing||limited.added){
        const toSave:Draft={...limited.draft,mode:'single'};
        await saveNewDraft(slot,toSave,base);
      }
      setNotice('');
      await openTarget({kind:'single',id:videoId});
    }catch(error){setNotice('');setIssue((error as Error).message)}
    finally{endPull()}
  };
  const photoImportOptions=(value:Draft):PhotoImportOption[]=>{
    if(!server)return [];
    const options:PhotoImportOption[]=[];
    const used=new Set((value.photos??[]).map(photo=>photo.asset));
    const albumKeys=new Set((value.episodes??[])
      .map(episode=>known.get(episode.asset)?.asset?.album?.key)
      .filter((key):key is string=>!!key));
    if(albumKeys.size){
      const ids=[...new Set([...known.values()]
        .flatMap(item=>item.asset?.media.kind==='photo'&&item.asset.album?.key&&albumKeys.has(item.asset.album.key)&&!used.has(item.asset.id)?[item.asset.id]:[]))];
      if(ids.length)options.push({key:'album',label:`同相册图片（${ids.length} 张）`,images:ids.map(id=>({id,title:cardOf(id).title||id}))});
    }
    const pickedPhotos=[...new Set(picked)].filter(id=>cardOf(id).mediaKind==='photo'&&!used.has(id));
    if(pickedPhotos.length)options.push({key:'picked',label:`从已选素材导入图片（${pickedPhotos.length} 张）`,images:pickedPhotos.map(id=>({id,title:cardOf(id).title||id}))});
    return options;
  };
  const dropSubmittedAssets=(value:Draft)=>{
    const ids=[...(value.episodes??[]).map(episode=>episode.asset),...(value.photos??[]).map(photo=>photo.asset)];
    if(!ids.length)return;
    setPicked(current=>current.filter(id=>!ids.includes(id)));
    setAssetIds(current=>current.filter(id=>!ids.includes(id)));
    refreshAssets();
  };
  const grid=mode?<Library
        counts={currentAssets?.counts} filtered={!!(source||filter.batch||filter.q||filter.received||dimension!=='all')}
        describe={id=>({id,title:cardOf(id).title,localDraft:localDraftIds.has(id),localDrafts:localDraftItems.get(id)})} cacheState={id=>known.get(id)?.asset?.cacheState}
        afterCleanup={(ids,effect='removed')=>{
          setPicked(previous=>previous.filter(id=>!ids.includes(id)));
          if(effect==='reload'){
            if(server)void listServerDrafts().then(list=>setServerDrafts(list)).catch(()=>{});
            refreshAssets();return;
          }
          if(effect==='removed'){
            const removed=new Set(ids);
            const affectedKeys=new Set(Object.entries(drafts)
              .filter(([,value])=>(value.episodes??[]).some(episode=>removed.has(episode.asset))
                ||(value.photos??[]).some(photo=>removed.has(photo.asset))).map(([key])=>key));
            if(target&&draft&&((draft.episodes??[]).some(episode=>removed.has(episode.asset))
              ||(draft.photos??[]).some(photo=>removed.has(photo.asset))))affectedKeys.add(targetKey(target));
            const removedEpisodeIds=new Set<string>();
            for(const [key,value] of Object.entries(drafts))if(affectedKeys.has(key))(value.episodes??[]).forEach(episode=>removedEpisodeIds.add(episode.id));
            if(target&&affectedKeys.has(targetKey(target)))(draft?.episodes??[]).forEach(episode=>removedEpisodeIds.add(episode.id));
            if(removedEpisodeIds.size)setRaw(current=>{const next={...current};removedEpisodeIds.forEach(id=>delete next[id]);return next});
            if(affectedKeys.size){
              setDrafts(current=>{const next={...current};affectedKeys.forEach(key=>delete next[key]);return next});
              setServerDrafts(current=>{const next=new Map(current);affectedKeys.forEach(key=>next.delete(key));return next});
              affectedKeys.forEach(key=>{
                dirtyKeys.current.delete(key);
                if(!server)try{removeSlotDraft(key)}catch{/* optional local cleanup */}
              });
              if(target&&affectedKeys.has(targetKey(target))){
                setTarget(null);setDraft(null);setDirty(false);
                if(page==='library'){query.delete('slot');writeRoute('library',query)}
              }
            }
            if(server)void listServerDrafts().then(list=>setServerDrafts(list)).catch(()=>{});
            refreshAssets();return;
          }
          setKnown(previous=>{
            const next=new Map(previous);
            for(const id of ids){
              const current=next.get(id);
              if(current?.asset)next.set(id,{...current,asset:{...current.asset,cacheState:'missing'}});
            }
            return next;
          });
        }}
        {...{visible,dimension,setDimension,channelId,setChannelId,groupId,setGroupId:(id:string)=>{setGroupId(id);setTopicState(null);setAttempt(0)},
        topicId,setTopicId,topics,topicStatus,topicError,topicStale,topicLabel,hasTopicPicker,channelOptions,groupOptions,retry:()=>setAttempt(n=>n+1),
        picked,setPicked,savedIds,draftCount,openTarget,notice,issue,hasCollection,server,formal,
        onCreateAlbum:createAlbumFromPhotos,onEditVideoWithPhotos:editVideoWithPhotos,onCreateVideoPost:createVideoPost,
        mediaKindOf:(id:string)=>(server?known.get(id)?.asset?.media.kind:cardOf(id).mediaKind)??(server?undefined:'video'),
        pulling,
        unavailable:mode.kind==='server'&&!mode.ok?mode.reason:'',assetStatus,assetError,hasMore:!!assetNext,loadMore,retryAssets:refreshAssets,intake}}
        fieldTools={signedIn&&picked.length>0&&<FieldRulesBatch assets={picked.map(id=>({id,title:cardOf(id).title}))}/>}
        intakeTools={server&&<div className="actions"><Search size={16}/><input type="search" aria-label="搜索视频" maxLength={128} placeholder="搜索标题、文件名或说明" value={query.get('q')??''} onChange={e=>changeFilter('q',e.target.value)}/>
          {pendingDrafts.size>0&&<select aria-label="继续编辑草稿" value="" style={{maxWidth:'min(22rem, 100%)'}} onChange={event=>{
            const next=targetForSlot(event.target.value);
            if(next)void openTarget(next);
          }}>
            <option value="" disabled>继续编辑（{pendingDrafts.size}）</option>
            {Array.from(pendingDrafts,([slot,work])=><option key={slot} value={slot}>
              {slot.startsWith('collection')?'合集 · ':slot.startsWith('album:')?'相册 · ':''}{work.title.trim()||(slot.startsWith('album:')?'未命名相册':'未命名作品')}{work.version?'':'（未保存）'}
            </option>)}
          </select>}
          {filter.batch&&<Button onClick={()=>changeFilter('batch','')}>本批 {filter.batch.slice(0,8)} <X size={14}/></Button>}</div>}/>:null;
  if(!signedIn&&mode?.kind!=='local')return <main role="status">{issue||(mode?.kind==='server'&&!mode.ok?mode.reason:'正在核对后台会话…')}</main>;
  return <>
    {signedIn?<AppShell page={page} hash={hash}>{({
      overview:<OverviewPage sources={sourcesLoading||sourceError?undefined:serverSources.length}/>,
      'telegram/accounts':<TelegramAccountsPage onAccountsChanged={()=>{clearTelegramThumbnails();setSourceAttempt(n=>n+1)}}/>,sources:<SourcesPage {...intakeProps}/>,tasks:<TasksPage {...intakeProps}/>,
      library:<LibraryPage>{grid}</LibraryPage>,
      'publishing/queue':<PublishQueuePage/>,'publishing/history':<PublishHistoryPage/>,
      'settings/site':<ConnectionsPage key="site" service="site"/>,
      'settings/stream':<ConnectionsPage key="bunny" service="bunny"/>,
      'settings/r2':<ConnectionsPage key="r2" service="r2"/>,
      'settings/telegram':<TelegramConnectionsPage/>,
      'settings/buckets':<div className="route-form service-connections-page">
        <div className="actions"><a href="#/settings/media">图片设置</a><a href="#/settings/site">憋佬仔</a><a href="#/settings/stream">Bunny Stream</a></div>
        <SharedImageSettings onRead={acceptSharedSettings}/>
      </div>,
      'settings/media':<div className="route-form service-connections-page">
        <div className="actions"><a href="#/settings/site">憋佬仔</a><a href="#/settings/stream">Bunny Stream</a><a href="#/settings/r2">Cloudflare R2 连接</a></div>
        <SharedImageSettings onRead={acceptSharedSettings}/>
      </div>,
      'settings/fields':<FieldRulesPage><a href="#/settings/media">封面与截图去向</a></FieldRulesPage>,
      'settings/operations':<OperationsPage status={sourceStrip(intake)}/>
    })[page]}</AppShell>:<main><header className="bar">冬日剪辑台 · 离线样机<ImageSettings settings={settings} onSave={setSettings}/>
      <Modal open={resetOpen} onOpenChange={setResetOpen} label="重新试用？" description="清空此浏览器保存的素材草稿与合集草稿。模拟素材会保留。" trigger={<Button variant="ghost" disabled={busy}><RotateCcw size={14}/>重新试用</Button>}><Button variant="primary" onClick={reset}>清空草稿并重新选片</Button></Modal></header>{grid}</main>}


    <Modal open={!!target} onOpenChange={o=>{if(!o)closeEditor()}} className="workbench-dialog"
      label={target?.kind==='album'?'编辑相册':target?.kind==='single'?'编辑单片':'编辑合集'}
      description={target?.kind==='album'?'填写相册资料、博主与图片顺序，可保存草稿、提交并存为站点草稿或提交并公开。':'填写分集时间点和作品资料，保存草稿或提交处理。'}>
      {draft&&target&&(target.kind==='album'?<AlbumEditor key={targetKey(target)} draft={draft} target={target}
        server={server} formal={signedIn} savedVersion={bases[targetKey(target)]??null}
        busy={busy} dirty={dirty} notice={notice} issue={issue} cardOf={cardOf}
        edit={edit} setNotice={setNotice} setIssue={setIssue} save={save}
        onQueued={version=>setServerDrafts(current=>{
          const key=targetKey(target);
          if(current.get(key)?.version!==version)return current;
          const updated=new Map(current);
          updated.delete(key);
          return updated;
        })}
        onSubmittedAssets={dropSubmittedAssets} onDeleteDraft={removeDraft}
        publicMode={publicMode} choosePublicMode={next=>{publishChoices.current.set(draft.id,next);setPublicMode(next)}}/>:
      <Editor key={targetKey(target)} savedVersion={bases[targetKey(target)]??null}
        importOptions={(draft.episodes?.length??0)?photoImportOptions(draft):[]}
        onSubmitted={()=>{
          editorRequest.current++;
          dropSubmittedAssets(draft);
          setTarget(null);setNotice('');setIssue('');setDirty(false);
          dirtyKeys.current.delete(targetKey(target));
          writeRoute('publishing/queue');
        }}
        onQueued={version=>setServerDrafts(current=>{
          const key=targetKey(target);
          if(current.get(key)?.version!==version)return current;
          const updated=new Map(current);
          updated.delete(key);
          return updated;
        })}
        publicMode={publicMode} choosePublicMode={next=>{publishChoices.current.set(draft.id,next);setPublicMode(next)}}
        onDeleteDraft={removeDraft}
        retrySharedSettings={()=>{setSharedSettingsError('');setSharedSettingsAttempt(n=>n+1)}}
        raw={raw} setRaw={setRaw} receive={saved=>{if(!dirty&&!busy)setDraft(old=>old?.id===saved.id?saved:old)}}
        {...{draft,target,server,formal:signedIn,cardOf,updateAssetTitle,ep,number,edit,switchTo,moveEpisode,moveFrame,busy,dirty,notice,issue,settings,sharedSettings,sharedSettingsError,setNotice,setIssue,save}}/>)}
    </Modal>
  </>;
}

type LibraryProps={visible:Card[];dimension:Dimension;setDimension:(d:Dimension)=>void;channelId:string;setChannelId:(v:string)=>void;
  counts?:LibraryCounts;filtered:boolean;afterCleanup:(ids:string[],effect?:'removed'|'cache'|'reload')=>void;
  describe:(id:string)=>{id:string;title:string;localDraft:boolean};cacheState:(id:string)=>ServerAsset['cacheState'];
  groupId:string;setGroupId:(v:string)=>void;topicId:string;setTopicId:(v:string)=>void;topics:Topic[];
  topicStatus:'idle'|'loading'|'ready'|TopicFetchStatus;topicError:string;topicStale:boolean;retry:()=>void;hasTopicPicker:boolean;
  channelOptions:{id:string;name:string}[];groupOptions:{id:string;name:string}[];topicLabel:(groupId:string,topicId?:string)=>string;
  picked:string[];setPicked:(p:string[])=>void;savedIds:Set<string>;draftCount:number;
  openTarget:(t:Target,fresh?:boolean)=>void;notice:string;issue:string;hasCollection:boolean;
  onCreateAlbum:(photoIds:string[])=>void;onEditVideoWithPhotos:(videoId:string,photoIds:string[])=>void;
  onCreateVideoPost:(videoIds:string[],photoIds:string[])=>void;mediaKindOf:(id:string)=>string|undefined;pulling:boolean;
  server:boolean;formal:boolean;unavailable:string;assetStatus:AssetStatus;assetError:string;hasMore:boolean;loadMore:()=>void;retryAssets:()=>void;intake:IntakeStatus|null;intakeTools:ReactNode;fieldTools:ReactNode};

function Library({visible,dimension,setDimension,channelId,setChannelId,groupId,setGroupId,topicId,setTopicId,topics,topicStatus,topicError,topicStale,retry,hasTopicPicker,channelOptions,groupOptions,topicLabel,picked,setPicked,savedIds,draftCount,openTarget,notice,issue,hasCollection,
  onCreateAlbum,onEditVideoWithPhotos,onCreateVideoPost,mediaKindOf,pulling,
  counts,filtered,describe,cacheState,afterCleanup,
  server,formal,unavailable,assetStatus,assetError,hasMore,loadMore,retryAssets,intake,intakeTools,fieldTools}:LibraryProps){
  const cleanup=useLibraryCleanup(picked,describe,afterCleanup);
  const heartbeatTimes=(['source','bot'] as const).flatMap(role=>{
    const time=intake?.workerLastSeenAt?.[role];
    return time?[`${role==='source'?'采集 Worker':'Bot'} 最近心跳 ${new Date(time).toLocaleString('zh-CN')}`]:[];
  }).join(' · ');
  const toggle=(id:string)=>setPicked(picked.includes(id)?picked.filter(x=>x!==id):[...picked,id]);
  const toggleIds=(ids:string[],next:boolean)=>setPicked([...new Set(next?[...picked,...ids]:picked.filter(id=>!ids.includes(id)))]);
  const groups=groupLibraryCards(visible);
  const [openAlbums,setOpenAlbums]=useState<Set<string>>(new Set());
  const [lightbox,setLightbox]=useState<{items:PhotoLightboxItem[];index:number}|null>(null);
  const openPhoto=(cards:Card[],id:string)=>{
    const items=photoLightboxItems(cards);
    const index=items.findIndex(item=>item.assetId===id);
    if(index>=0)setLightbox({items,index});
  };
  const toggleAlbum=(key:string)=>setOpenAlbums(current=>{
    const next=new Set(current);next.has(key)?next.delete(key):next.add(key);return next;
  });
  const singleCard=(it:Card)=>{
    const on=picked.includes(it.id);
    const photo=it.mediaKind==='photo';
    const cache=cacheState(it.id);
    const thumb=cardThumbnail(it);
    const zoom=photo&&thumb.kind==='telegram';
    return <li key={it.id} onContextMenu={formal?e=>cleanup.context(e,it.id):undefined} className={`card ${on?'is-picked':''}`} data-testid="asset-card" data-id={it.id} data-source={it.source} data-topic={it.topicId??''} data-real={it.real?'server':'sample'}>
      <div className="card-media">
        <button className={`thumb ${zoom?'photo-thumb':''}`} onClick={()=>photo?openPhoto([it],it.id):openTarget({kind:'single',id:it.id})}
          aria-label={photo?`查看大图 ${it.title}`:`编辑作品 ${it.title}`} title={zoom?'点击查看大图':undefined}>
          {thumb.kind==='telegram'?<TelegramThumbnail assetId={thumb.assetId}/>:
            thumb.kind==='still'?<img src={thumb.still} alt="" loading="lazy"/>:
            <span className="thumb-blank">{thumb.photo?<Images size={24}/>:<Film size={24}/>}</span>}
          {zoom&&<span className="thumb-zoom" aria-hidden="true"><Maximize2 size={14}/></span>}
          {it.duration>0&&<span className="duration">{time(it.duration*1000)}</span>}
        </button>
        <label className="pick"><input type="checkbox" aria-label={`选择${it.title}`} checked={on} onChange={()=>toggle(it.id)}/><span className="pick-mark" aria-hidden="true"><Check size={12}/></span></label>
        {formal&&cleanup.more(it.id,it.title)}
        {savedIds.has(it.id)&&<span className="draft-flag">有草稿</span>}
      </div>
      <div className="card-body">
        <h3 className="card-title" title={it.title}>{it.title}</h3>
        <p className="card-meta">{it.sourceName}{it.received&&` · ${it.received}`}</p>
        <div className="card-tags">
          {it.kind==='group'&&<span className="tag group">{it.sourceName}</span>}
          {it.topicId&&<span className="tag"># {topicLabel(it.source,it.topicId)||it.topicName||`话题 ${it.topicId}`}</span>}
          {it.messageId&&<span className="tag">消息 #{it.messageId}</span>}
          {it.note&&<span className="tag">{it.note}</span>}
          {cache&&<span className="tag">{({ready:'已缓存',missing:'未缓存',queued:'等待下载',claimed:'下载中',failed:'缓存失败',unavailable:'缓存不可读'})[cache]}</span>}
          <AssetTitleStatus value={it.titleSync}/>
        </div>
      </div>
      <div className="card-foot">
        <span className="card-id" title={it.id}>{it.real?it.id.slice(0,8):it.id}</span>
        <span className="card-actions">
          {photo?<Button className="small" disabled={pulling} aria-label={`编辑相册 ${it.title}`} onClick={()=>onCreateAlbum([it.id])}><Pencil size={13}/>编辑相册</Button>:
            <Button className="small" aria-label={`编辑${it.title}`} onClick={()=>openTarget({kind:'single',id:it.id})}><Pencil size={13}/>编辑</Button>}
        </span>
      </div>
    </li>;
  };
  const albumCard=(group:LibraryAlbumGroup)=>{
    const members=group.cards;
    const albumKey=group.albumKey??members[0].id;
    const rep=members[0];
    const open=openAlbums.has(albumKey);
    const videos=albumVideoMembers(members);
    const videoIds=albumVideoIds(members);
    const photos=albumPhotoMembers(members);
    const photoIds=albumPhotoIds(members);
    const selectableIds=albumSelectableIds(members);
    const photoOnly=videos.length===0;
    const allPicked=selectableIds.length>0&&selectableIds.every(id=>picked.includes(id));
    const somePicked=selectableIds.some(id=>picked.includes(id));
    const selectLabel=photos.length&&!videos.length
      ?`选择相册 ${rep.title} 的全部 ${photos.length} 张图片`
      :photos.length?`选择相册 ${rep.title} 的全部 ${selectableIds.length} 项素材`
      :`选择相册 ${rep.title} 的全部 ${videoIds.length} 个视频`;
    const status=albumStatusSummary(members,savedIds);
    const collage=albumCollage(members);
    const range=albumMessageRange(members);
    const incomplete=filtered||(rep.album?.size!=null&&rep.album.size>members.length);
    const removeLabel=incomplete?`移除当前显示的 ${members.length} 项`:`移除此相册（${members.length} 项）`;
    const albumCleanup={ids:members.map(item=>item.id),videoIds,removeLabel};
    const cacheLabels:Record<string,string>={ready:'已缓存',missing:'未缓存',queued:'等待下载',claimed:'下载中',failed:'缓存失败',unavailable:'缓存不可读'};
    return <li key={group.key} onContextMenu={formal?e=>cleanup.context(e,rep.id,albumCleanup):undefined}
      className={`card library-album ${open?'is-open':''} ${somePicked?'is-picked':''}`}
      data-testid="asset-card" data-id={rep.id} data-album="true" data-member-count={members.length}
      data-source={rep.source} data-topic={rep.topicId??''} data-real={rep.real?'server':'sample'}>
      <div className="album-layout">
        <div className="album-main">
          <div className="card-media">
            <button className="thumb album-thumb" onClick={()=>toggleAlbum(albumKey)} aria-expanded={open}
              aria-label={`${photoOnly?'查看':'展开'}相册 ${rep.title}，${members.length} 项`}>
              <div className="album-collage">
                {collage.map((member,index)=>{
                  const thumb=cardThumbnail(member);
                  return <span key={member.id} className={`album-collage-item ${index===0?'is-main':''}`}>
                    {thumb.kind==='telegram'?<TelegramThumbnail assetId={thumb.assetId}/>:
                      thumb.kind==='still'?<img src={thumb.still} alt="" loading="lazy"/>:
                      <span className="thumb-blank">{thumb.photo?<Images size={22}/>:<Film size={22}/>}</span>}
                  </span>;
                })}
              </div>
              <span className="album-count-badge">{albumMediaLabel(members)}</span>
            </button>
            {!!selectableIds.length&&<label className="pick" title={allPicked?'取消选择全部素材':'选择全部素材'}>
              <input type="checkbox" aria-label={selectLabel} checked={allPicked}
                ref={el=>{if(el)el.indeterminate=somePicked&&!allPicked}}
                onChange={()=>toggleIds(selectableIds,!allPicked)}/>
              <span className="pick-mark" aria-hidden="true">{allPicked?<Check size={12}/>:somePicked?<span className="pick-dash"/>:null}</span>
            </label>}
            {formal&&cleanup.more(rep.id,`${rep.title}（相册）`,albumCleanup)}
            {status.hasDraft&&<span className="draft-flag">有草稿</span>}
          </div>
          <div className="card-body">
            <h3 className="card-title" title={rep.title}>{rep.title}</h3>
            <p className="card-meta">{rep.sourceName}{rep.received&&` · ${rep.received}`}</p>
            <div className="card-tags">
              {rep.kind==='group'&&<span className="tag group">{rep.sourceName}</span>}
              {rep.topicId&&<span className="tag"># {topicLabel(rep.source,rep.topicId)||rep.topicName||`话题 ${rep.topicId}`}</span>}
              {range&&<span className="tag">{range}</span>}
              {status.pendingTitles>0&&<span className="tag">{status.pendingTitles} 条标题待同步</span>}
              {status.reconcileTitles>0&&<span className="tag">{status.reconcileTitles} 条标题待对账</span>}
            </div>
          </div>
          <div className="card-foot">
            <span className="card-id" title={group.albumKey??rep.id}>{members.length} 项 · {rep.real?rep.id.slice(0,8):rep.id}</span>
            <span className="card-actions">
              {videos.length===1&&<Button className="small" disabled={pulling&&!!photoIds.length}
                aria-label={photoIds.length?`编辑视频 ${videos[0].title}（带同相册 ${photoIds.length} 张图）`:`编辑视频 ${videos[0].title}`}
                onClick={()=>photoIds.length?onEditVideoWithPhotos(videos[0].id,photoIds):openTarget({kind:'single',id:videos[0].id})}>
                <Pencil size={13}/>{photoIds.length?`编辑视频（带同相册 ${photoIds.length} 张图）`:'编辑视频'}</Button>}
              {videos.length>1&&!!photoIds.length&&<Button className="small" disabled={pulling} aria-label={`编辑视频（带同相册 ${photoIds.length} 张图）`}
                onClick={()=>onCreateVideoPost(videoIds,photoIds)}><Pencil size={13}/>编辑视频（带同相册 {photoIds.length} 张图）</Button>}
              {photoOnly&&!!photoIds.length&&<Button className="small" disabled={pulling} aria-label={`编辑整册 ${rep.title}`} onClick={()=>onCreateAlbum(photoIds)}><Images size={13}/>编辑整册</Button>}
              {!photoOnly&&!!photoIds.length&&<Button className="small" disabled={pulling} aria-label={`用图片建相册 ${rep.title}`} onClick={()=>onCreateAlbum(photoIds)}><Images size={13}/>用图片建相册</Button>}
              <Button className="small album-toggle" aria-expanded={open} onClick={()=>toggleAlbum(albumKey)}>{open?<><ChevronUp size={13}/>收起</>:<><ChevronDown size={13}/>看相册</>}</Button>
            </span>
          </div>
        </div>
        {open&&<div className="album-members" aria-label="相册成员">
          <div className="album-members-head"><strong>相册成员</strong><small>{albumMediaLabel(members)}</small></div>
          <ul>
            {members.map(member=>{
              const on=picked.includes(member.id);
              const cache=cacheState(member.id);
              const thumb=cardThumbnail(member);
              const video=member.mediaKind==='video';
              const photo=member.mediaKind==='photo';
              const selectable=video||photo;
              const zoom=photo&&thumb.kind==='telegram';
              const art=thumb.kind==='telegram'?<TelegramThumbnail assetId={thumb.assetId} size={16}/>:
                thumb.kind==='still'?<img src={thumb.still} alt="" loading="lazy"/>:
                <span className="thumb-blank">{thumb.photo?<Images size={16}/>:<Film size={16}/>}</span>;
              return <li key={member.id} className="album-member" data-id={member.id}>
                {zoom
                  ? <button type="button" className="album-member-art is-clickable" onClick={()=>openPhoto(members,member.id)}
                      aria-label={`查看大图 ${member.title}`} title="点击查看大图">
                      {art}<span className="album-member-zoom" aria-hidden="true"><Maximize2 size={12}/>看大图</span>
                    </button>
                  : <span className="album-member-art">{art}</span>}
                <div className="album-member-info">
                  <strong title={member.title}>{member.title}</strong>
                  <small>{member.messageId&&`#${member.messageId}`}{member.duration>0&&` · ${time(member.duration*1000)}`}{cache&&` · ${cacheLabels[cache]}`}</small>
                  <div className="album-member-tags">
                    {member.mediaKind==='video'&&<span className="tag">视频</span>}
                    {member.mediaKind==='photo'&&<span className="tag">图片</span>}
                    {member.mediaKind==='document'&&<span className="tag">文件</span>}
                    <AssetTitleStatus value={member.titleSync}/>
                    {savedIds.has(member.id)&&<span className="tag">有草稿</span>}
                  </div>
                </div>
                <div className="album-member-actions">
                  {selectable&&<label className="album-member-pick"><input type="checkbox" aria-label={`选择${member.title}`} checked={on} onChange={()=>toggle(member.id)}/><span>勾选</span></label>}
                  {zoom&&<Button className="small" aria-label={`查看大图 ${member.title}`} onClick={()=>openPhoto(members,member.id)}><Maximize2 size={13}/>看大图</Button>}
                  {video&&<Button className="small" aria-label={`编辑${member.title}`} onClick={()=>openTarget({kind:'single',id:member.id})}><Pencil size={13}/>编辑</Button>}
                  {photo&&<Button className="small" disabled={pulling} aria-label={`编辑相册 ${member.title}`} onClick={()=>onCreateAlbum([member.id])}><Pencil size={13}/>编辑相册</Button>}
                  {formal&&<Button className="small ghost" aria-label={`清理缓存 ${member.title}`} onClick={e=>cleanup.openCleanup([member.id],e.currentTarget,'cache')}>清缓存</Button>}
                  {formal&&<Button className="small ghost" aria-label={`移除此素材 ${member.title}`} onClick={e=>cleanup.openCleanup([member.id],e.currentTarget)}><Trash2 size={13}/>移除此素材</Button>}
                </div>
              </li>;
            })}
          </ul>
        </div>}
      </div>
    </li>;
  };
  const pickedPhotos=picked.filter(id=>mediaKindOf(id)==='photo');
  const pickedDocs=picked.filter(id=>mediaKindOf(id)==='document');
  const pickedVideos=picked.filter(id=>{const kind=mediaKindOf(id);return kind!=='photo'&&kind!=='document'});
  const bulkMode=picked.length&&!pickedDocs.length&&pickedPhotos.length===picked.length
    ?'album':pickedPhotos.length>0&&pickedVideos.length>0&&!pickedDocs.length?'post':'collection';
  const runBulk=()=>{
    if(bulkMode==='album')onCreateAlbum(pickedPhotos);
    else if(bulkMode==='post')onCreateVideoPost(pickedVideos,pickedPhotos);
    else openTarget({kind:'collection'},true);
  };
  return <>
    <div className="page-head">
      {formal&&<h1 className="library-status" tabIndex={-1}>素材库 {counts&&`(${counts.active})`}</h1>}
      {!server&&<div><h1>素材库</h1><p>一位博主的全部收片在同一张网格里。</p>
        </div>}
      <div className="stat-row">
        <div className="stat"><span>{server?'已载入':'素材'}</span><b>{server?visible.length:itemIds.length}<small>{server&&hasMore?'+ 条':'条'}</small></b></div>
        <div className="stat"><span>已勾选</span><b>{picked.length}<small>{server?'条':`/ ${itemIds.length}`}</small></b></div>
        <div className="stat"><span>{server?'服务器草稿':'本机草稿'}</span><b>{draftCount}<small>份</small></b></div>
      </div>
    </div>
    <Feedback notice={notice} issue={issue}/>
    {intakeTools}

    <section className="panel library" aria-label="素材网格">
      <div className="library-bar" role="group" aria-label="素材筛选">
        <div className="segments">
          {([['all','全部'],['channel','频道'],['group','群组']] as const).map(([value,label])=><Button key={value} aria-pressed={dimension===value} variant="ghost" onClick={()=>{setDimension(value);setChannelId('');setGroupId('');setTopicId('')}}>{label}</Button>)}
        </div>
        {dimension==='channel'&&<select aria-label="频道" value={channelId} onChange={e=>setChannelId(e.target.value)}><option value="">全部频道</option>{channelOptions.map(c=><option key={c.id} value={c.id}>{c.name}</option>)}</select>}
        {dimension==='group'&&<>
          <select aria-label="超级群组" value={groupId} onChange={e=>{setGroupId(e.target.value);setTopicId('')}}>
            <option value="">全部群组</option>
            {groupOptions.map(g=><option key={g.id} value={g.id}>{g.name}</option>)}
          </select>
          {hasTopicPicker&&<><select aria-label="论坛话题" value={topicId} disabled={!groupId||topicStatus==='loading'||topicStatus==='no_account'||topicStatus==='no_permission'} onChange={e=>setTopicId(e.target.value)}>
            <option value="">群内全部话题</option>
            {topics.map(t=><option key={t.id} value={t.id}>{t.pinned?`📌 ${t.name}`:t.name}</option>)}
          </select>
          {groupId&&topicStatus==='loading'&&<span className="topic-state" role="status"><i className="spinner"/>正在读取该群话题…</span>}
          {groupId&&(topicStatus==='error'||topicStatus==='rate_limited')&&<span className="topic-state error" role="alert"><AlertCircle size={13}/>{topicError}{topicStale&&' 以下是上次读到的列表，可能已过期。'}<Button className="small" onClick={retry}>重试</Button></span>}
          {groupId&&topicStatus==='no_permission'&&<span className="topic-state error" role="alert"><AlertCircle size={13}/>{topicError||'当前账号没有读取该群话题的权限。'}<Button className="small" onClick={retry}>重试</Button></span>}
          {groupId&&topicStatus==='no_account'&&<span className="topic-state warn" role="status"><AlertCircle size={13}/>{topicError||'服务端尚未接入可读取该群的账号。'}<Button className="small" onClick={retry}>重试</Button></span>}
          {groupId&&(topicStatus==='empty'||(topicStatus==='ready'&&!topics.length))&&<span className="topic-state">{topicError||'该群没有开放论坛话题。'}</span>}
          </>}
        </>}
        <span className="grow"/>
        <span className="count" role="status">显示 {groups.length} 张卡片 · 共 {visible.length} 条素材 · 已选 {picked.length} 条</span>
        {formal&&<Button className="small" disabled={!visible.some(it=>it.mediaKind==='video'||it.mediaKind==='photo')} onClick={()=>setPicked([...new Set([...picked,...visible.filter(it=>it.mediaKind==='video'||it.mediaKind==='photo').map(it=>it.id)])])}>全选已加载</Button>}
      </div>

      {server&&!formal?<div className="empty" role="alert"><AlertCircle size={20}/><strong>服务器未就绪</strong><span>{unavailable}：不显示任何样例素材来代替。</span></div>
      :server&&(assetStatus==='loading'||assetStatus==='idle')?<div className="empty" role="status"><i className="spinner"/><strong>正在读取服务器登记的素材…</strong></div>
      :server&&(assetStatus==='auth_required'||assetStatus==='auth_not_configured')?<div className="empty"><AlertCircle size={20}/><strong>{assetError}</strong><Button onClick={()=>location.replace('/')}>返回登录</Button></div>
      :server&&assetStatus==='error'?<div className="empty" role="alert"><AlertCircle size={20}/><strong>素材列表没有读到</strong><span>{assetError}</span><Button className="small" onClick={retryAssets}>重试</Button></div>
      :visible.length?<ul className="grid" data-testid="assets">{groups.map(group=>group.album?albumCard(group):singleCard(group.cards[0]))}</ul>
      :server&&!filtered?<div className="empty"><Search size={20}/><strong>素材库暂无素材</strong><span>可在采集历史中选择视频或图片重新采集。</span></div>
      :<div className="empty"><Search size={20}/><strong>这个筛选下没有素材</strong><span>换一个来源、群组或话题再看；群组筛选只统计该群的素材。</span></div>}
      {server&&hasMore&&<div className="load-more"><Button disabled={assetStatus==='more'} onClick={loadMore}>{assetStatus==='more'?'正在载入…':'载入更多素材'}</Button></div>}

      <div className="library-foot">
        <span className="hint-inline"><Search size={13}/>{dimension==='all'?'全部来源':dimension==='channel'?'频道':'群组 / 论坛话题'} · {groups.length} 张卡片 · {visible.length} 条</span>
        <span className="grow"/>
        {hasCollection&&<Button onClick={()=>openTarget({kind:'collection'})}><FolderOpen size={14}/>打开合集草稿</Button>}
        <Button variant="primary" disabled={!picked.length||pulling} onClick={runBulk}><Images size={15}/>{bulkMode==='album'?'创建图片相册':bulkMode==='post'?'创建图文视频帖子':'创建临时小合集'}</Button>
      </div>
      {!!picked.length&&<div className="bulk-bar"><span role="status">已勾选 <b>{picked.length}</b> 条{pickedPhotos.length>0?` · 图片 ${pickedPhotos.length}`:''}{pickedVideos.length>0?` · 视频 ${pickedVideos.length}`:''} · 切换筛选也会保留{pulling?' · 正在拉取图片原图…':''}</span>{fieldTools}<Button className="small ghost" disabled={pulling} onClick={()=>setPicked([])}>清空勾选</Button>
        {formal&&cleanup.batch}
        <Button className="small" variant="primary" disabled={pulling} onClick={runBulk}><Images size={13}/>{bulkMode==='album'?'创建图片相册':bulkMode==='post'?'创建图文视频帖子':`用这 ${picked.length} 条建小合集`}</Button></div>}
      {formal&&cleanup.overlay}
    </section>
    <PhotoLightbox items={lightbox?.items??[]} index={lightbox?.index??0} open={!!lightbox}
      onOpenChange={open=>{if(!open)setLightbox(null)}}
      onIndexChange={index=>setLightbox(current=>current?{...current,index}:current)}/>
  </>;
}

type EditorProps={
  server:boolean;formal:boolean;savedVersion:number|null;
  importOptions:PhotoImportOption[];
  onQueued:(version:number)=>void;
  onSubmitted:()=>void;
  onDeleteDraft:()=>Promise<void>|void;
  publicMode:boolean;choosePublicMode:(next:boolean)=>void;
  updateAssetTitle:(id:string,title:AssetTitleSnapshot,sourceText:string|null)=>void;
  draft:Draft;target:Target;cardOf:(id:string)=>Card;ep:Draft['episodes'][number]|undefined;number:(id:string)=>number;
  edit:(patch:Partial<Draft>,keepKeys?:boolean)=>void;switchTo:(id:string)=>void;
  raw:PointInputs;setRaw:(v:PointInputs)=>void;receive:(draft:Draft)=>void;
  moveEpisode:(from:number,to:number)=>void;moveFrame:(from:number,to:number)=>void;
  busy:boolean;dirty:boolean;notice:string;issue:string;settings:ReturnType<typeof loadSettings>;
  sharedSettings:SharedImageDefaults|null;sharedSettingsError:string;retrySharedSettings:()=>void;
  setNotice:(s:string)=>void;setIssue:(s:string)=>void;
  save:(draft:Draft)=>Promise<number|undefined>;
};

function PhotoImportDialog({option,disabled,onImport}:{option:PhotoImportOption;disabled:boolean;onImport:(items:PhotoImportItem[])=>Promise<void>|void}){
  const [open,setOpen]=useState(false);
  const [selected,setSelected]=useState<string[]>([]);
  const change=(next:boolean)=>{setOpen(next);setSelected([])};
  const toggle=(id:string)=>setSelected(current=>current.includes(id)?current.filter(value=>value!==id):[...current,id]);
  const confirm=()=>{
    const items=option.images.filter(image=>selected.includes(image.id));
    if(!items.length)return;
    change(false);
    void onImport(items);
  };
  const actionLabel=option.key==='album'?`导入${option.label}`:option.label;
  return <Modal open={open} onOpenChange={change} label={actionLabel}
    description="勾选要带入本作品的 Telegram 图片；确认后拉取原图并加入图集与图片池。"
    trigger={<Button disabled={disabled}><Images size={14}/>{actionLabel}</Button>}>
    <div className="album-import-list" role="group" aria-label="选择要导入的图片">
      {option.images.map(image=><label key={image.id}>
        <input type="checkbox" checked={selected.includes(image.id)} onChange={()=>toggle(image.id)}/>
        <span>{image.title}</span>
      </label>)}
    </div>
    <footer className="actions">
      <Button variant="primary" disabled={disabled||!selected.length} onClick={confirm}>导入所选（{selected.length}）</Button>
    </footer>
  </Modal>;
}

function Editor({draft:D,target,server,formal,savedVersion,importOptions,onQueued,onSubmitted,onDeleteDraft,publicMode,choosePublicMode,cardOf,updateAssetTitle,ep,number,edit,switchTo,moveEpisode,moveFrame,busy:saving,dirty,notice,issue,settings,sharedSettings,sharedSettingsError,retrySharedSettings,setNotice,setIssue,save,raw,setRaw,receive}:EditorProps){
  const single=target.kind==='single';
  const current=ep?cardOf(ep.asset):undefined;
  const [deleteOpen,setDeleteOpen]=useState(false);
  const [deleteError,setDeleteError]=useState('');
  async function confirmDelete(){
    if(saving)return;
    setDeleteError('');
    try{await onDeleteDraft();setDeleteOpen(false)}
    catch(error){setDeleteError((error as Error).message)}
  }
  const routes=server?null:summarizeDestination(D,settings);
  const imageSettings=server?sharedSettings:settings;
  const siteDirectory=useSiteDirectory(server);
  const original=single?current?.sourceText?.trim().split(/\r?\n/,1)[0]??'':'';
  const assetTitle=single?current?.title??'':'';
  const initialTitle=single?ep?.title??'':'';
  const openedTitle=useRef(D.title);
  const parts=workTitleParts([original,assetTitle,initialTitle,openedTitle.current]);
  const sourceTitle=parts.author?'#'+parts.author:original||initialTitle||assetTitle;
  const bunny=useBunnyDirectory(server,D,siteDirectory,sourceTitle);
  const fields=selectedSiteOptions(D.metadata,siteDirectory);
  const selectedNames=(key:string)=>fields.find(field=>field.key===key)?.activeNames??[];
  const [readingImages,setReadingImages]=useState(false);
  const [dropZone,setDropZone]=useState('');
  const imageOperation=useRef(false),alive=useRef(true),latest=useRef(D);
  const previewUrls=useRef(new Set<string>());
  latest.current=D;
  useEffect(()=>{alive.current=true;return ()=>{alive.current=false;previewUrls.current.forEach(url=>URL.revokeObjectURL(url));previewUrls.current.clear()}},[]);
  const shotsInput=useRef<HTMLInputElement>(null),posterInput=useRef<HTMLInputElement>(null);
  const pickerEpisode=useRef('');
  const points=useTimepoints({draft:D,raw,setRaw,switchTo,setIssue,setNotice,edit,save,savedVersion,dirty,publicMode,choosePublicMode,
    review:{bunnyName:bunny.collection?.name,bunnyIssue:bunny.issue,images:imageSettings,fields},
    busy:saving||readingImages,formal,defaults:sharedSettings?.defaultsRevision,slot:targetKey(target),receive,onQueued,onSubmitted});
  const busy=saving||points.locked||readingImages;
  function chooseFrameCover(f:Frame){
    if(busy)return;
    const photos=D.photos??[];
    const photoId=f.source==='photo'?f.photoId:undefined;
    const nextPhotos=photoId&&!photos.some(photo=>photo.id===photoId)
      ?[...photos,{id:photoId,asset:f.asset,image:f.image,name:f.name}]
      :photos;
    edit({cover:{frameId:f.id,image:f.image,name:`第 ${number(f.episode)} 集 · ${frameLabel(f)}`.slice(0,300)},
      ...(nextPhotos!==photos?{photos:nextPhotos}:{})});
    setIssue('');
  }
  function choosePhotoCoverOnly(f:Frame){
    if(busy||f.source!=='photo'||!f.photoId)return;
    const photos=D.photos??[];
    const nextPhotos=photos.some(photo=>photo.id===f.photoId)
      ?photos:[...photos,{id:f.photoId,asset:f.asset,image:f.image,name:f.name}];
    const frames=D.frames.filter(item=>item.id!==f.id);
    edit({frames,photos:nextPhotos,cover:{
      id:f.photoId,photoId:f.photoId,image:f.image,
      name:(f.name||cardOf(f.asset).title||'图片').slice(0,300),
    }});
    setIssue('');setNotice('已将该 Telegram 图片设为封面，并从图集中移除。');
  }
  async function addImages(files:File[],poster=false,episodeId=ep?.id){
    if(!files.length||busy||imageOperation.current)return;
    if(poster&&files.length!==1){setIssue('封面只接收一张图片，原封面已保留。');return}
    const workId=D.id,episode=D.episodes.find(e=>e.id===episodeId);
    if(!poster&&!episode)return;
    const valid=()=>alive.current&&latest.current.id===workId&&(poster||latest.current.episodes.some(e=>e.id===episode!.id&&e.asset===episode!.asset));
    imageOperation.current=true;setReadingImages(true);setIssue('');setNotice('正在读取图片…');
    const added:Frame[]=[],errors:string[]=[];
    let cover:Draft['cover']=null;
    try{
      for(const file of files){
        if(!valid())return;
        let url='';
        try{
          if(!['image/jpeg','image/png','image/webp'].includes(file.type)||!file.size||file.size>2*1024*1024)throw Error('须为不超过 2 MB 的 JPG、PNG 或 WebP');
          if(!poster&&latest.current.frames.length+added.length>=200)throw Error('全作品最多 200 张图片或时间点');
          const header=new Uint8Array(await file.slice(0,12).arrayBuffer());
          const matches=(bytes:number[],offset=0)=>bytes.every((byte,i)=>header[offset+i]===byte);
          const mime=matches([255,216,255])?'image/jpeg':matches([137,80,78,71,13,10,26,10])?'image/png':matches([82,73,70,70])&&matches([87,69,66,80],8)?'image/webp':'';
          if(mime!==file.type)throw Error('声明格式与图片内容不一致');
          url=URL.createObjectURL(file);
          previewUrls.current.add(url);
          const img=new Image();img.src=url;await img.decode();
          if(!img.naturalWidth||!img.naturalHeight)throw Error('图片无法解码');
          const image=await new Promise<string>((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result));reader.onerror=()=>reject(Error('读取失败'));reader.onabort=()=>reject(Error('读取中断'));reader.readAsDataURL(file)});
          if(!valid())return;
          if(poster)cover={id:crypto.randomUUID(),name:file.name.slice(0,300),image};
          else added.push({id:crypto.randomUUID(),episode:episode!.id,asset:episode!.asset,source:'upload',ms:null,name:file.name.slice(0,300),image});
        }catch(e){errors.push(`${file.name}（${(e as Error).message||'无法打开'}）`)}
        finally{if(url){URL.revokeObjectURL(url);previewUrls.current.delete(url)}}
      }
      if(!valid())return;
      if(cover)edit({cover});
      else if(added.length)edit({frames:[...latest.current.frames,...added],fixedGalleryOrder:true});
      setNotice(poster?(cover?'已替换封面，图集保持原样':'原封面已保留'):`已向第 ${number(episode!.id)} 集追加 ${added.length} 张手传图片`);
      setIssue(errors.length?`未添加 ${errors.length} 个文件，${errors.slice(0,3).join('、')}`:'');
    }finally{imageOperation.current=false;if(alive.current)setReadingImages(false)}
  }
  async function importPhotos(items:PhotoImportItem[],episodeId=ep?.id){
    if(!items.length||busy||imageOperation.current)return;
    const workId=D.id;
    const remaining=200-latest.current.frames.length;
    if(remaining<=0){setIssue('全作品最多 200 张图片或时间点，请先移除部分图片。');return}
    const chosen=items.slice(0,remaining),skipped=items.length-chosen.length;
    imageOperation.current=true;setReadingImages(true);setIssue('');
    setNotice(`正在拉取图片原图 0/${chosen.length}…`);
    try{
      const result=await pullPhotoOriginals(chosen,({done,total})=>{
        if(alive.current)setNotice(`正在拉取图片原图 ${done}/${total}…`);
      });
      if(!alive.current||latest.current.id!==workId)return;
      if(!result.photos.length){
        setNotice('');
        setIssue(result.failed.length
          ?`导入图片失败：${exportFailed(result.failed)}`
          :'没有可导入的图片。');
        return;
      }
      const merged=mergePhotos(latest.current,result.photos,episodeId);
      if(!merged.added){
        setNotice('');
        setIssue('所选图片已在本作品图片池中，未重复添加。');
        return;
      }
      edit({photos:merged.draft.photos,frames:merged.draft.frames,cover:merged.draft.cover,fixedGalleryOrder:true});
      setNotice(`已导入 ${merged.added} 张 Telegram 图片${skipped>0?`（最多 200 张，已忽略 ${skipped} 张）`:''}；可在图集点击「设封面」调整封面。`);
      if(result.failed.length)setIssue(`未导入 ${result.failed.length} 张：${exportFailed(result.failed)}`);
    }catch(error){
      setNotice('');
      setIssue(`导入图片失败：${(error as Error).message}`);
    }finally{
      imageOperation.current=false;if(alive.current)setReadingImages(false);
    }
  }
  function imageDrop(poster:boolean){return {
    onDragOver:(e:DragEvent)=>{if(busy)return;const files=e.dataTransfer.types.includes('Files'),frame=poster&&e.dataTransfer.types.includes('application/x-winter-frame');if(files||frame){e.preventDefault();e.stopPropagation();e.dataTransfer.dropEffect=files?'copy':'move';setDropZone(poster?'cover':'shots')}},
    onDragLeave:(e:DragEvent)=>{if(!e.currentTarget.contains(e.relatedTarget as Node|null))setDropZone('')},
    onDrop:(e:DragEvent)=>{e.preventDefault();e.stopPropagation();setDropZone('');if(busy)return;if(e.dataTransfer.types.includes('Files')){void addImages(Array.from(e.dataTransfer.files),poster);return}if(poster){const id=e.dataTransfer.getData('application/x-winter-frame'),f=D.frames.find(f=>f.id===id);if(f)chooseFrameCover(f)}}
  }}
  const {unsaved}=points;
  const input=ep?raw[ep.id]:undefined;
  const coverFrame=D.frames.find(f=>f.id===D.cover?.frameId);
  const coverAsset=coverFrame?.asset??current?.id;
  function selectEpisode(id:string){
    switchTo(id);
    requestAnimationFrame(()=>document.getElementById('episode-points')?.focus());
  }
  const pendingPreview=(asset:string,label:string)=><b className="pending-point">
    {server&&<TelegramThumbnail assetId={asset} size={16}/>}
    <small>{label}</small>
  </b>;
  const gallery=<details className="gallery" open inert={busy}>
    <summary><Images size={15}/> {single?'截图预览与图序':'跨集图集与图序'}（{D.frames.length}）</summary>
    <p className="hint">拖动把手、点击箭头或聚焦后按 ← → 调整图序。{!single&&'图序独立于集序，点击图片切换分集。'}</p>
    <ol className="contact" data-testid="gallery">{D.frames.map((f,i)=><li key={f.id} tabIndex={0}
      aria-label={`图 ${i+1}，第 ${number(f.episode)} 集 ${frameLabel(f)}；按左右方向键移动`} data-asset={f.asset} data-episode={f.episode} data-ms={f.ms}
      {...sortable('frame',f.id,from=>moveFrame(D.frames.findIndex(x=>x.id===from),i))} onKeyDown={keySort(i,D.frames.length,to=>moveFrame(i,to))}>
      <button className="frame-pick" draggable={!busy} onClick={()=>selectEpisode(f.episode)} disabled={busy} aria-label={`定位图 ${i+1} 至${cardOf(f.asset).title} ${frameLabel(f)}`}>
        {f.image?<img draggable={false} src={f.image} alt={`${cardOf(f.asset).title} ${frameLabel(f)}`}/>:pendingPreview(f.asset,'待截帧')}
        <span>{String(i+1).padStart(2,'0')}</span>{D.cover?.frameId===f.id&&<em>封面</em>}
      </button>
      <div className="frame-info"><strong>第 {number(f.episode)} 集 · {frameLabel(f)}</strong><small>{cardOf(f.asset).title}</small></div>
      <div className="frame-actions"><span draggable={!busy} className="handle" title="拖动图片"><GripVertical size={14}/></span>
         <Controls name={`图 ${i+1}`} index={i} count={D.frames.length} move={to=>moveFrame(i,to)}/>
          <Button className="small" variant="ghost" disabled={busy} aria-pressed={D.cover?.frameId===f.id} onClick={()=>chooseFrameCover(f)}>{D.cover?.frameId===f.id?'封面':'设封面'}</Button>
          {f.source==='photo'&&<Button className="small" variant="ghost" disabled={busy} onClick={()=>choosePhotoCoverOnly(f)}>仅作封面</Button>}
         <Button className="icon danger" variant="ghost" disabled={busy||(D.cover?.frameId===f.id&&f.source!=='photo')} title={D.cover?.frameId===f.id?(f.source==='photo'?'移除图片（封面改为该图片直用）':'请先更换封面'):'移除图片'} aria-label={`移除图 ${i+1}`} onClick={()=>points.removePoint(f)}><X size={13}/></Button>
      </div>
    </li>)}</ol>
  </details>;
  return <div className="workbench" onDragOver={e=>{if(e.dataTransfer.types.includes('Files'))e.preventDefault()}} onDrop={e=>{if(e.dataTransfer.types.includes('Files'))e.preventDefault()}}>
    <div className="workbench-head">
      <span className={`badge ${unsaved?'warn':'ok'}`} role="status">{saving?'处理中':unsaved?'未保存':'已保存'}</span>
      <small>{D.frames.length} 张图或时间点 · 手传 {D.frames.filter(f=>f.source==='upload').length} 张</small>
    </div>
    <div className="editor-scroll">
      <article className="panel editor-group">
      {!single&&<aside className="bin" aria-label="分集列表" inert={busy}>
        <div className="section-title"><Film size={15}/><h2>分集</h2><span>{D.episodes.length} 集</span></div>
        <p className="hint">拖动把手或用箭头调集序，不改变图序与对象键。</p>
        <ol data-testid="episodes">{D.episodes.map((e,i)=><li key={e.id} data-asset={e.asset} data-episode={e.id} className={`episode ${ep?.id===e.id?'current':''}`} {...sortable('episode',e.id,from=>moveEpisode(D.episodes.findIndex(x=>x.id===from),i))}><span draggable={!busy} className="handle" title="拖动分集"><GripVertical size={14}/></span><button className="episode-pick" disabled={busy} aria-pressed={ep?.id===e.id} onClick={()=>selectEpisode(e.id)}>
          {cardOf(e.asset).real?<TelegramThumbnail assetId={e.asset} className="thumb-blank small" size={14}/>:cardOf(e.asset).still?<img alt="" src={cardOf(e.asset).still}/>:<span className="thumb-blank small"><Film size={14}/></span>}
          <span><small>第 {i+1} 集 · {cardOf(e.asset).duration?time(cardOf(e.asset).duration*1000):'时长未知'}</small><b>{e.title}</b><i>{D.frames.filter(f=>f.episode===e.id).length} 张图或时间点{raw[e.id]?.frameId?' · 待更新':raw[e.id]?' · 待添加':''}</i></span></button><Controls name={`第 ${i+1} 集`} index={i} count={D.episodes.length} move={to=>{if(!busy)moveEpisode(i,to)}}/></li>)}</ol>
      </aside>}
      {ep&&current&&<>
        <section className="inspector-body" key={ep.id}>
          <PointSource asset={current}/>
          <details><summary>来源原文与素材字段</summary>
            <p className="original">{current.real?<>来源：{current.sourceName}{current.received&&`｜${current.received} 收片`}<br/>源消息原文<br/><span className="asset-source-text">{current.sourceText||'无说明文字'}</span></>:<>模拟来源：{sourceName(current.source)}<br/>源文：{current.title}｜{current.received} 收片</>}</p>
          {formal&&current.real&&<>
            <AssetTitleEditor assetId={current.id} current={current.titleSync} disabled={busy} onChange={updateAssetTitle}/>
            <AssetFieldsEditor assetId={current.id}/>
          </>}
          </details>
          {!single&&<label>第 {number(ep.id)} 集 · 分集标题<input value={ep.title} disabled={busy} onChange={e=>edit({episodes:D.episodes.map(x=>x.id===ep.id?{...x,title:e.target.value}:x)})}/></label>}
        </section>
        <section className="point-editor">
          <PointInput value={input?.text??''} onChange={text=>points.changeInput(ep.id,text,input?.frameId)}
            cancel={input?.frameId?()=>points.changeInput(ep.id,''):undefined}
            add={()=>points.collect(ep.id)} busy={busy}/>
          <div className="point-list">{D.frames.filter(f=>f.episode===ep.id&&f.source!=='upload'&&f.source!=='photo').map(f=>{
            const selected=coverFrame===f,stamp=time(f.ms,true);
            return <div className={`point-chip${input?.frameId===f.id?' editing':''}`} key={f.id}>
              <Button variant="ghost" disabled={busy} aria-label={`修改时间点 ${stamp}`} onClick={()=>points.editPoint(f)}>
                {f.image&&<img src={f.image} alt=""/>}{stamp}</Button>
              <Button variant="ghost" disabled={busy} aria-pressed={selected} aria-label={`设 ${stamp} 为封面`}
                onClick={()=>chooseFrameCover(f)}>{selected?'封面':'设封面'}</Button>
              <Button variant="ghost" disabled={busy} title={selected?'移除时间点并取消封面':'移除时间点'} aria-label={`移除 ${stamp}`}
                onClick={()=>{points.removePoint(f);document.getElementById('episode-points')?.focus()}}><X size={14}/></Button>
            </div>;
          })}</div>
        </section>
      </>}
        <section className="image-import">
          <input hidden ref={shotsInput} type="file" multiple accept="image/jpeg,image/png,image/webp" aria-label="选择多张截图" onChange={e=>{const files=Array.from(e.target.files??[]);e.target.value='';void addImages(files,false,pickerEpisode.current)}}/>
          <Button className={`image-drop ${dropZone==='shots'?'drag-over':''}`} disabled={busy||!ep} {...imageDrop(false)} onClick={()=>{pickerEpisode.current=ep?.id??'';shotsInput.current?.click()}}><ImagePlus size={22}/><span><strong>拖入截图或点击选择</strong><small>追加到第 {ep?number(ep.id):'—'} 集 · JPG、PNG、WebP · 每张最多 2 MB · 全作品最多 200 张</small></span><span>选择多张</span></Button>
          {!!importOptions.length&&<div className="photo-import-actions">
            {importOptions.map(option=><PhotoImportDialog key={option.key} option={option} disabled={busy}
              onImport={items=>importPhotos(items)}/>)}
          </div>}
        </section>
        {gallery}
      </article>
      <aside className="panel editor-group" aria-label="作品设置">
        <section inert={busy}>
          <div className="section-title"><SlidersHorizontal size={15}/><h2>作品资料</h2></div>
          <div className="inspector-body">
            <WorkTitleInput key={D.id} title={D.title} busy={busy} original={original} parts={parts}
              single={single} durations={D.episodes.map(episode=>cardOf(episode.asset).duration)}
              onChange={title=>edit({title})} people={selectedNames('person')} outfits={selectedNames('outfit')}/>
            <label>简介<textarea rows={2} value={D.note} disabled={busy} placeholder="写一段作品介绍" onChange={e=>edit({note:e.target.value})}/></label>
            <div className="postcard"><div className="poster-art">{D.cover?.image?<img src={D.cover.image} alt="作品封面"/>:server&&coverAsset?pendingPreview(coverAsset,D.cover?'待截帧':'素材预览'):D.cover?<>待截帧</>:<ImagePlus size={20}/>}</div><div className="postcard-body"><h3>{coverFrame?`封面取自第 ${number(coverFrame.episode)} 集 · ${frameLabel(coverFrame)}`:D.cover?.name||'未选封面'}</h3>
              <div className="postcard-actions"><input hidden ref={posterInput} type="file" accept="image/jpeg,image/png,image/webp" aria-label="选择本地海报" onChange={(e:ChangeEvent<HTMLInputElement>)=>{const files=Array.from(e.target.files??[]);e.target.value='';void addImages(files,true)}}/><Button className={`image-drop ${dropZone==='cover'?'drag-over':''}`} disabled={busy} {...imageDrop(true)} onClick={()=>posterInput.current?.click()}><Upload size={18}/><span><strong>拖入一张海报或点击选择</strong><small>JPG、PNG、WebP · 最多 2 MB · 也可拖入图集图片</small></span></Button>
              {!!D.frames.length&&<Modal label="从截图选封面" description="选择一张截图作为主封面，图集顺序和张数保持不变。" trigger={<Button className="small" disabled={busy}>从截图选封面</Button>}><div className="cover-options">{D.frames.map((f,i)=><Button key={f.id} disabled={busy} aria-pressed={D.cover?.frameId===f.id} onClick={()=>{chooseFrameCover(f);setNotice('已选用截图作为封面')}}>{f.image?<img src={f.image} alt=""/>:server&&pendingPreview(f.asset,'待截帧')}第 {number(f.episode)} 集 · 图 {i+1} · {frameLabel(f)}</Button>)}</div></Modal>}</div>
              </div></div>
            <details><summary>源更新日、权限与价格</summary>
            <div className="metadata">
              <label>源更新日<input type="date" value={D.date} disabled={busy} onChange={e=>edit({date:e.target.value})}/></label>
              <label>权限<select value={D.permission} disabled={busy} onChange={e=>edit({permission:e.target.value})}><option>公开</option><option>会员</option><option>付费</option></select></label>
            </div>
            {server&&(D.permission==='付费'||D.metadata?.price!==undefined)&&<label>站点价格
              <input inputMode="decimal" value={D.metadata?.price??''} disabled={busy} onChange={e=>edit({metadata:{
                ...D.metadata,price:e.target.value.trim()||undefined,
              }})}/>
              {D.permission==='付费'&&<small>发布付费作品前，须保存大于 0 且最多两位小数的价格。</small>}
            </label>}
            </details>
          </div>
        </section>
        <section className="editor-publish">
        <div className="section-title"><Send size={15} aria-hidden="true"/><h2>发布设置</h2></div>
        {points.progress}
        <div inert={busy}>
          <details><summary>发布去向 · {D.routes&&(D.routes.cover||D.routes.shots)?'含作品覆盖':'跟随系统默认'}</summary>
          {routes?<ul className="facts">{([['封面',routes.cover],['截图',routes.shots]] as const).map(([label,fact])=><li className="fact" key={label}><strong>{label}</strong>{fact?<><span className={`mode-tag ${fact.mode}`}>{fact.mode==='site'?'站点':'R2'}</span>{fact.override&&<span className="mode-tag override">覆盖</span>}<small className={fact.error?'err':''}>{fact.error?'待处理':fact.detail}</small></>:<small>截图后显示</small>}</li>)}</ul>:
            <ul className="facts">{([['cover','封面'],['shots','截图']] as const).map(([kind,label])=>{
              const override=D.routes?.[kind];
              const route=override??sharedSettings?.[kind];
              return <li className="fact" key={kind}><strong>{label}</strong>{route?<>
                <span className={`mode-tag ${route.mode}`}>{route.mode==='site'?'站点':'R2'}</span>
                <small>{override?'作品设置':'共享默认值'}</small>
              </>:<small>{sharedSettingsError?'默认值暂不可用':'正在读取共享默认值'}</small>}</li>;
            })}</ul>}
          </details>
          {server&&sharedSettingsError&&<div className="route-actions"><small role="alert">{sharedSettingsError}</small>
            <Button className="small" onClick={retrySharedSettings}>重试读取</Button></div>}
          <div className="route-actions">
            <PushSettings siteDirectory={siteDirectory} draft={D} edit={edit} bunny={bunny} busy={busy}/>
            {imageSettings&&<WorkRoutes draft={D} server={server} settings={imageSettings} onChange={(r:Overrides)=>edit({routes:r})}/>}
            {!server&&<PublishPreview draft={D} settings={settings}/>}
          </div>
        </div>
        </section>
        <PublishOptions key={D.id} draft={D} edit={edit} busy={busy} siteDirectory={siteDirectory} bunny={bunny}/>
      </aside>
    </div>
    <footer className="editor-actions">
      {(notice||issue)&&<Feedback notice={issue?'':notice} issue={issue}/>}
      <Button disabled={busy||(!unsaved&&!points.canResave)} onClick={()=>void points.commit(false)}><Save size={15}/>存工作台草稿</Button>
      {server&&savedVersion!==null&&<Modal open={deleteOpen} onOpenChange={open=>{if(!saving){setDeleteOpen(open);if(open)setDeleteError('')}}} label="删除草稿？" description={`删除服务器上的这份工作台草稿；其中的分集、时间点和截图记录一并删除，素材、已发布记录、站点文件和已上传图片附件不受影响。${dirty||D.episodes.some(episode=>raw[episode.id])?' 当前尚未保存的编辑也会一并丢弃。':''}`}
        trigger={<Button variant="ghost" disabled={busy}>删除草稿</Button>}>
        <p>删除后无法恢复。删除的只是当前版本的工作台草稿，素材仍保留在素材库。</p>
        {(dirty||D.episodes.some(episode=>raw[episode.id]))&&<p className="recollect-warning" role="alert">当前有尚未保存的编辑（分集、时间点或其他资料），删除后这些修改也会丢失。</p>}
        {deleteError&&<p role="alert" className="recollect-warning">{deleteError}</p>}
        <footer className="actions"><Button variant="primary" disabled={saving} onClick={()=>void confirmDelete()}>{saving?'正在删除…':'确认删除草稿'}</Button></footer>
      </Modal>}
      {points.controls}
    </footer>
  </div>;
}

function Feedback({notice,issue}:{notice:string;issue:string}){
  return <div className="feedback" aria-live="polite"><span role="status">{notice&&<><Check size={14}/>{notice}</>}</span>{issue&&<span role="alert"><AlertCircle size={14}/>{issue}</span>}</div>;
}

createRoot(document.getElementById('root')!).render(<App/>);
