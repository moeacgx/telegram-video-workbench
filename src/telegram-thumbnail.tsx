import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import {Film} from 'lucide-react';
import type {PlaybackTrace} from './playback-trace';

type Target = {assetId?: string; historyKey?: never} | {historyKey?: string; assetId?: never};
type Entry = {
  controller: AbortController;
  users: Set<(url?: string) => void>;
  url?: string;
  retryAt?: number;
  observers:Set<PlaybackTrace>;
  loading?:number;
};
const entries = new Map<string, Entry>();
const prefix = '/api/telegram/thumbnails/';
let queue = Promise.resolve();
const waiting = new Set<() => void>();
let originalChecks = 0;
// The serial queue has at most one in-flight fetch. Never expose its key.
let inFlight:Entry|undefined;

// Do not start background Telegram sessions while a player is opening the original.
export function useOriginalPriority(active: boolean) {
  useLayoutEffect(() => {
    if (!active) return;
    originalChecks++;
    return () => {
      if (--originalChecks === 0) {
        waiting.forEach(resume => resume());
        waiting.clear();
      }
    };
  }, [active]);
}

function path(target: Target) {
  if (target.historyKey && /^[\w-]{32}$/.test(target.historyKey)) return prefix+'history/'+target.historyKey;
  if (target.assetId && /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i.test(target.assetId)) return prefix+'assets/'+target.assetId;
  return '';
}

function dispose(key: string, entry: Entry) {
  if (entries.get(key) !== entry) return;
  entries.delete(key);
  entry.controller.abort();
  if (entry.url) URL.revokeObjectURL(entry.url);
  entry.users.forEach(update => update());
  entry.users.clear();
}

// Call on sign-out/account change, or pass the ID after successful removal.
export function clearTelegramThumbnails(assetId?: string) {
  for (const [key, entry] of entries) {
    if (assetId === undefined || path({assetId}) === key) dispose(key, entry);
  }
}

async function load(key: string, entry: Entry, attempt = 0) {
  const {signal} = entry.controller;
  if (signal.aborted) return;
  if (originalChecks) {
    entry.observers.forEach(t=>t.mark('thumb','deferred',undefined,attempt));
    const resume = () => enqueue(key, entry, attempt);
    waiting.add(resume);
    signal.addEventListener('abort', () => waiting.delete(resume), {once:true});
    return;
  }
  // A timeout ends this attempt, not the lifetime of all cards sharing this key.
  const request = new AbortController();
  const cancel = () => request.abort();
  signal.addEventListener('abort', cancel, {once:true});
  const timer = window.setTimeout(cancel, 14000);
  let retryDelay = 0;
  // An asset's first reader may hold the fill lock for the full 10s fetch window.
  const maxRetries = key.startsWith(prefix+'assets/') ? 4 : 3;
  const started=entry.loading=performance.now();
  inFlight=entry;
  const id=Array.from(entry.observers).find(t=>t.id)?.id;
  entry.observers.forEach(t=>t.mark('thumb','start',undefined,attempt));
  let received:Response|undefined;
  let failed=false;
  try {
    const response = await fetch(key, {credentials:'same-origin', mode:'same-origin', cache:'no-store', redirect:'error', signal:request.signal,
      ...(id?{headers:{'X-WVB-Trace':id}}:{})});
    received=response;
    if (signal.aborted || entries.get(key) !== entry) return;
    if (response.status === 401) return clearTelegramThumbnails();
    if (response.status === 503 || response.status === 429) {
      const delay = Number(response.headers.get('Retry-After'));
      if (Number.isSafeInteger(delay) && delay >= 1) retryDelay = delay*1000;
      return;
    }
    if (response.status === 502 && attempt === 0) retryDelay = 2000;
    if (response.status === 204) entry.retryAt = Date.now()+45000;
    if (response.status !== 200 || response.headers.get('Content-Type') !== 'image/jpeg' || !response.body) return;
    const reader = response.body.getReader();
    const parts: BlobPart[] = [];
    let length = 0;
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 128*1024) return reader.cancel();
      parts.push(new Uint8Array(value));
    }
    if (signal.aborted || entries.get(key) !== entry || !length) return;
    const blob = new Blob(parts, {type:'image/jpeg'});
    entry.url = URL.createObjectURL(blob);
    entry.users.forEach(update => update(entry.url));
  } catch {
    failed=true;
    if (attempt === 0) retryDelay = 2000;
  } finally {
    inFlight=undefined;
    entry.loading=undefined;
    entry.observers.forEach(t=>{
      t.mark('thumb',received&&!received.ok?'http-error':signal.aborted?'cancel':request.signal.aborted?'timeout':failed?'network':entry.url?'end':'invalid',started,attempt,received);
      if(entry.url)t.mark('poster','ready');
      else if(!retryDelay||retryDelay>10000||attempt>=maxRetries||signal.aborted)t.mark('poster','end');
    });
    window.clearTimeout(timer);
    signal.removeEventListener('abort', cancel);
    if (!signal.aborted && !entry.url) {
      if (retryDelay && retryDelay <= 10000 && attempt < maxRetries) {
        entry.observers.forEach(t=>t.mark('thumb','retry',undefined,attempt+1));
        const retry = window.setTimeout(() => enqueue(key, entry, attempt+1), Math.max(retryDelay, 1000 * 2**attempt));
        signal.addEventListener('abort', () => window.clearTimeout(retry), {once:true});
      } else {
        // Allow a later subscriber (e.g. the player after delivery) to refresh a miss.
        entry.retryAt ??= Date.now()+Math.max(1000, retryDelay);
      }
    }
  }
}

// The same Telegram account cannot open parallel sessions. Yield the queue during backoff.
function enqueue(key: string, entry: Entry, attempt = 0) {
  queue = queue.then(() => load(key, entry, attempt)).catch(() => {});
}

function useImage(key: string, trace?:PlaybackTrace) {
  const [image, setImage] = useState<{key:string; url?:string}>();
  useEffect(() => {
    if (!key) return;
    let entry = entries.get(key);
    if (!entry) {
      entry = {controller:new AbortController(), users:new Set(),observers:new Set()};
      entries.set(key, entry);
      enqueue(key, entry);
    } else if (entry.retryAt !== undefined && entry.retryAt <= Date.now()) {
      entry.retryAt = undefined;
      enqueue(key, entry);
    }
    const current = entry;
    if(trace){
      current.observers.add(trace);
      trace.mark('poster','start');
      if(inFlight&&inFlight!==current)trace.mark('background-thumb','joined',inFlight.loading);
      if(current.url)trace.mark('poster','cached');
      else trace.mark('thumb',current.loading!==undefined?'joined':current.retryAt?'deferred':'queued',current.loading);
    }
    const update = (url?: string) => setImage({key, url});
    current.users.add(update);
    update(current.url);
    return () => {
      if(trace)current.observers.delete(trace);
      current.users.delete(update);
      if (!current.users.size) dispose(key, current);
    };
  }, [key,trace]);
  return image?.key === key && entries.get(key)?.url === image.url ? image.url : undefined;
}

export function useTelegramPoster(assetId?: string,trace?:PlaybackTrace) {
  return useImage(path({assetId}),trace);
}

export function TelegramThumbnail(props: Target & {className?: string; size?: number}) {
  const ref = useRef<HTMLSpanElement>(null);
  const [visible, setVisible] = useState(false);
  const [failed, setFailed] = useState<string>();
  const url = useImage(visible ? path(props) : '');
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === 'undefined') {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(([item]) => setVisible(item.isIntersecting));
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return <span ref={ref} className={props.className ?? 'thumb-blank'} aria-hidden="true" style={{position:'relative',overflow:'hidden'}}>
    {url && failed !== url ? <img alt="" src={url} decoding="async" onError={() => setFailed(url)}
      style={{position:'absolute',inset:0,width:'100%',height:'100%',objectFit:'cover'}}/> : <Film size={props.size ?? 24}/>}
  </span>;
}
