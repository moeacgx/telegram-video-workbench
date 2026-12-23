import {useEffect,useState} from 'react';
import {Film,Image,Images,LockKeyhole} from 'lucide-react';
import {Button} from '../ui';
import {previewMedia,saveMedia,targetBlocker,type Bucket,type ImagePick,type MediaWrite,type PreviewRow,type Role,type StorageView} from '../r2-api';
import type {StorageState} from './r2-buckets';

const roles=[['video','视频原片',Film],['cover','主封面',Image],['shots','分集截图',Images]] as const;
export const roleLabels={video:'视频原片',cover:'主封面',shots:'分集截图'};
export const accessLabels={private:'私有 · 仅原片',gateway:'私有 · 图片代理',public:'公开 · 仅图片'};

function initial(view:StorageView):MediaWrite{
  const {serviceRevision,defaultsRevision}=view;
  const defaults:Omit<MediaWrite,'serviceRevision'|'defaultsRevision'>=view.media??{videoTargetId:'',cover:{mode:'site',directory:'work',path:'covers/{workId}'},
    shots:{mode:'site',directory:'work',path:'shots/{workId}'}};
  return {...defaults,serviceRevision,defaultsRevision};
}

function selected(media:MediaWrite,role:Role){
  if(role==='video')return media.videoTargetId;
  const pick=media[role];
  return pick.mode==='site'?'site':pick.targetId;
}

export function changed(draft:MediaWrite,view:StorageView){
  const stored=initial(view);
  return draft.videoTargetId!==stored.videoTargetId||(['cover','shots'] as const).some(role=>
    selected(draft,role)!==selected(stored,role)||draft[role].directory!==stored[role].directory||draft[role].path!==stored[role].path);
}

function pick(image:ImagePick,targetId:string):ImagePick{
  const {path,directory}=image;
  return targetId==='site'?{mode:'site',path,directory}:{mode:'r2',targetId,path,directory};
}

export function MediaDestinations({storage,view}:{storage:StorageState;view:StorageView}){
  const {draft,setDraft,busy,run}=storage;
  const media=draft??initial(view);
  const dirty=changed(media,view);
  const conflict=media.defaultsRevision!==view.defaultsRevision||media.serviceRevision!==view.serviceRevision;
  const find=(id:string)=>view.buckets.find(bucket=>bucket.targetId===id);
  const label=(bucket:Bucket)=>`${view.accounts.find(account=>account.id===bucket.accountId)?.label??'未知账户'} / ${bucket.label} · ${bucket.name}`;
  const video=find(media.videoTargetId);
  const followBlocker=video?.access==='gateway'?(targetBlocker(video,'video')||targetBlocker(video,'cover')||targetBlocker(video,'shots')):'请选择带图片代理的私有原片桶';
  const shared=!!video&&(['cover','shots'] as const).some(role=>selected(media,role)===video.targetId);
  const incomplete=roles.some(([role])=>{
    const id=selected(media,role),bucket=find(id);
    return id!=='site'&&(!bucket||!!targetBlocker(bucket,role));
  });
  const [preview,setPreview]=useState<{key:string;rows?:PreviewRow[];error?:string}>();
  const key=JSON.stringify(media);
  useEffect(()=>{
    if(conflict||incomplete)return;
    const controller=new AbortController();
    setPreview(undefined);
    const timer=setTimeout(()=>void previewMedia(JSON.parse(key),controller.signal).then(rows=>{
      if(!controller.signal.aborted)setPreview({key,rows});
    }).catch(reason=>{if(!controller.signal.aborted)setPreview({key,error:reason.message})}),250);
    return ()=>{clearTimeout(timer);controller.abort()};
  },[key,conflict,incomplete,view]);
  const current=preview?.key===key&&!conflict&&!incomplete?preview:null;
  const ready=roles.every(([role])=>current?.rows?.some(row=>row.role===role))&&!current?.rows?.some(row=>row.blockers.length);
  function update(next:MediaWrite){
    storage.clearFeedback();
    setDraft(changed(next,view)?next:null);
  }
  return <>
    <div className="r2-heading"><p>为新发布版本选择去向。已有文件不移动，视频播放仍走 Bunny Stream。</p><a href="#/settings/buckets">管理存储桶</a></div>
    <fieldset className="r2-panel" disabled={busy||conflict}>
      {roles.map(([role,title,Icon])=>{
        const id=selected(media,role),bucket=find(id),image=role==='video'?null:media[role];
        return <div className="r2-line r2-choice" key={role}>
          <label htmlFor={`target-${role}`}><Icon size={18}/>{title}</label>
          <div className="route-form">
            <select id={`target-${role}`} value={id} onChange={event=>update(role==='video'?{...media,videoTargetId:event.target.value}:
              {...media,[role]:pick(media[role],event.target.value)})}>
              {role==='video'?<option value="" disabled>选择私有原片桶</option>:<option value="site">憋佬仔 · 直接上传</option>}
              {!!id&&id!=='site'&&!bucket&&<option value={id} disabled>原目标不可用，请重新选择</option>}
              {view.buckets.map(option=>{
                const reason=targetBlocker(option,role);
                return <option key={option.targetId} value={option.targetId} disabled={!!reason}>{label(option)} · {reason||accessLabels[option.access]}</option>;
              })}
            </select>
            {image?.mode==='r2'&&<>
              <label>图片目录<select value={image.directory} onChange={event=>update({...media,[role]:{...image,directory:event.target.value}})}>
                <option value="work">按作品归档</option><option value="custom">自定义前缀</option>
              </select></label>
              {image.directory==='custom'&&<label>路径模板<input maxLength={300} value={image.path} onChange={event=>update({...media,[role]:{...image,path:event.target.value}})}/>
                <small>可用 {'{workId}'}；不含 {'{workId}'} 时会自动补上 w-作品编号，避免不同作品互相覆盖。</small></label>}
            </>}
          </div>
        </div>;
      })}
      <div className="r2-line r2-heading"><small>{followBlocker||'仅复制当前选择，之后换原片桶不会改动图片去向。'}</small>
        <Button disabled={!!followBlocker} onClick={()=>update({...media,cover:pick(media.cover,media.videoTargetId),shots:pick(media.shots,media.videoTargetId)})}>两类图片跟随当前原片桶</Button>
      </div>
    </fieldset>
    <div className="r2-heading"><h2>文件落点预览</h2><span className="r2-tag"><LockKeyhole size={14}/>{incomplete?'目标待核验':shared?'同桶 · 仅代理展示图片':'原片仅授权下载'}</span></div>
    <div className="r2-panel" aria-live="polite">
      {conflict?<p role="alert" className="r2-line">配置已更新，以下是当前已保存的去向。草稿仍保留，请先对比再撤销或采用新修订。</p>:
        incomplete?<p className="r2-line">请先选择已核验且用途匹配的存储桶。</p>:
        current?.error?<p role="alert" className="r2-line">{current.error}</p>:
        !current?.rows?<p className="r2-line">正在读取预览…</p>:null}
      {[...new Set(roles.map(([role])=>selected(conflict?initial(view):media,role)))].map(id=>{
        const bucket=find(id);
        return <section key={id} className="r2-line"><strong>{id==='site'?'憋佬仔':bucket?label(bucket):'未选定存储桶'}</strong>
          {roles.filter(([role])=>selected(conflict?initial(view):media,role)===id).map(([role,title])=>{
            const row=current?.rows?.find(item=>item.role===role);
            return <div key={role} className="r2-path"><span>{title} {row?.visibility}</span><code>{row?.example}</code>
              {row?.blockers.map(reason=><p role="alert" key={reason}>{reason}</p>)}</div>;
          })}</section>;
      })}
    </div>
    <div className="r2-heading"><small>{dirty?'有未保存的去向':'当前默认去向'} · 修订 {view.defaultsRevision}</small><div className="actions">
      {conflict&&<Button disabled={busy} onClick={()=>update({...media,defaultsRevision:view.defaultsRevision,serviceRevision:view.serviceRevision})}>保留选择并重新预览</Button>}
      <Button disabled={busy||(!dirty&&!conflict)} onClick={()=>update(initial(view))}>撤销修改</Button>
      <Button variant="primary" disabled={busy||!dirty||!ready||conflict} onClick={()=>void run(async()=>{
        const saved=await saveMedia(media);
        setDraft(null);return saved;
      },'媒体去向已保存。')}>保存去向</Button>
    </div></div>
  </>;
}
