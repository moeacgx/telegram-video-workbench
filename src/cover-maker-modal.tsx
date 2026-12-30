import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {Check,Clock,Download,ImagePlus,Save,Sparkles,Star,Trash2,Wand2,X} from 'lucide-react';
import type {Draft,Frame} from './model';
import {frameLabel,time} from './model';
import {readOriginalCache} from './original-cache';
import {photoPreviewPath} from './photo-preview';
import {Button,Modal} from './ui';
import {
  allCoverPresets,
  COVER_COLORS,
  COVER_FONTS,
  COVER_LAYOUTS,
  COVER_RATIOS,
  COVER_TEXT_STYLES,
  COVER_VARIABLES,
  COVER_WATERMARK_COLORS,
  deleteCoverPreset,
  exportCoverDataUrl,
  loadCoverPresetStore,
  MAX_COVER_SHOTS,
  MAX_DIAGONAL_SHOTS,
  renderCoverCanvas,
  resolveAllCoverTexts,
  saveCoverPreset,
  setDefaultCoverPreset,
  type CoverConfig,
  type CoverPreset,
  type CoverPresetStore,
  type CoverVariables,
  type RenderShot,
} from './cover-maker';

type TextFieldKey = 'mainTitle' | 'subTitle' | 'topLeft' | 'topRight' | 'watermark';

type LoadedShot = RenderShot & {
  sourceKind: 'frame' | 'cover' | 'local';
};

export type CoverMakerModalProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  frames: Frame[];
  currentCover: Draft['cover'];
  server: boolean;
  vars: CoverVariables;
  applyLabel?: string;
  applying?: boolean;
  onFrameExtracted?: (frameId: string, result: {image: string; originId?: string}) => void;
  onSaveAutoCover?: (config: CoverConfig, presetName?: string) => void;
  onApply: (result: {dataUrl: string; name: string; bytes: number}) => void;
};

function loadImageElement(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.decoding = 'async';
    img.onload = () => {
      if (img.naturalWidth > 0 && img.naturalHeight > 0) resolve(img);
      else reject(Error('empty image'));
    };
    img.onerror = () => reject(Error('image load failed'));
    img.src = src;
  });
}

async function loadTelegramPreview(assetId: string, signal: AbortSignal): Promise<{img: HTMLImageElement; revokeUrl: string} | null> {
  const candidates = [photoPreviewPath(assetId, 'full'), photoPreviewPath(assetId, 'grid')].filter(Boolean);
  for (const url of candidates) {
    if (signal.aborted) return null;
    try {
      const res = await fetch(url, {cache: 'force-cache', signal});
      if (!res.ok) continue;
      const blob = await res.blob();
      if (signal.aborted) return null;
      const objUrl = URL.createObjectURL(blob);
      try {
        const img = await loadImageElement(objUrl);
        if (signal.aborted) {
          URL.revokeObjectURL(objUrl);
          return null;
        }
        return {img, revokeUrl: objUrl};
      } catch {
        URL.revokeObjectURL(objUrl);
      }
    } catch {
      // Try fallback variant.
    }
  }
  return null;
}

function defaultPickedIds(shots: LoadedShot[], layout: CoverConfig['layout']): string[] {
  const limit = layout === 'comic-hero' ? 7 : layout === 'polaroid' ? 5 : layout === 'diagonal' ? MAX_DIAGONAL_SHOTS : 6;
  const frameShots = shots.filter(s => s.sourceKind === 'frame');
  const pool = frameShots.length ? frameShots : shots;
  return pool.slice(0, Math.min(limit, pool.length)).map(s => s.id);
}

const FIELD_LABELS: Record<TextFieldKey, string> = {
  mainTitle: '主标题',
  subTitle: '副标题',
  topLeft: '左上标签',
  topRight: '右上角标',
  watermark: '横幅水印',
};

async function sleepAbortable(ms: number, signal: AbortSignal): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    if (signal.aborted) { reject(Error('已取消')); return; }
    const onAbort = () => { clearTimeout(timer); reject(Error('已取消')); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', onAbort); resolve(); }, ms);
    signal.addEventListener('abort', onAbort, {once: true});
  });
}

async function ensureOriginalCached(assetId: string, signal: AbortSignal, onProgress: (msg: string) => void): Promise<void> {
  let body = await readOriginalCache(assetId, signal, 'GET');
  if (body.state === 'ready') return;
  if (body.state === 'missing' || body.state === 'failed' || body.state === 'corrupt' || body.state === 'unverified') {
    onProgress('正在触发服务器从 Telegram 缓存原片…');
    body = await readOriginalCache(assetId, signal, 'POST');
  }
  const deadline = Date.now() + 6 * 60 * 1000;
  while (body.state === 'queued' || body.state === 'claimed') {
    if (signal.aborted) throw Error('已取消');
    if (Date.now() > deadline) throw Error('等待原片缓存超时，请稍后重试。');
    onProgress(body.state === 'claimed' ? '服务器正在下载原片，请稍候…' : '原片下载已排队，等待采集进程处理…');
    await sleepAbortable(2500, signal);
    body = await readOriginalCache(assetId, signal, 'GET');
  }
  if (body.state !== 'ready') {
    throw Error(body.error || `原片缓存未就绪（状态：${body.state}）`);
  }
}

export function CoverMakerModal({open, onOpenChange, frames, currentCover, server, vars, applyLabel, applying, onFrameExtracted, onSaveAutoCover, onApply}: CoverMakerModalProps) {
  const [store, setStore] = useState<CoverPresetStore>(() => loadCoverPresetStore());
  const presets = useMemo(() => allCoverPresets(store), [store]);
  const [activePresetId, setActivePresetId] = useState<string>(() => store.defaultPresetId);
  const [config, setConfig] = useState<CoverConfig>(() => {
    const initial = presets.find(p => p.id === store.defaultPresetId) ?? presets[0];
    return {...initial.config};
  });
  const [presetName, setPresetName] = useState('');
  const [statusMsg, setStatusMsg] = useState('');
  const [shots, setShots] = useState<LoadedShot[]>([]);
  const [picked, setPicked] = useState<string[]>([]);
  const [loadingShots, setLoadingShots] = useState(false);
  const [pendingTimepoints, setPendingTimepoints] = useState<Frame[]>([]);
  const [extracting, setExtracting] = useState(false);
  const [extractMsg, setExtractMsg] = useState('');
  const [activeField, setActiveField] = useState<TextFieldKey>('mainTitle');
  const [renderSummary, setRenderSummary] = useState('');

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const objectUrlsRef = useRef<string[]>([]);
  const extractAbortRef = useRef<AbortController | null>(null);
  const fieldRefs = useRef<Partial<Record<TextFieldKey, HTMLInputElement | null>>>({});
  const sourceRef = useRef({frames, currentCover});
  sourceRef.current = {frames, currentCover};

  const revokeObjectUrls = useCallback(() => {
    objectUrlsRef.current.forEach(url => URL.revokeObjectURL(url));
    objectUrlsRef.current = [];
  }, []);

  // Reload default preset & available images each time modal opens.
  useEffect(() => {
    if (!open) {
      extractAbortRef.current?.abort();
      extractAbortRef.current = null;
      setExtracting(false);
      setExtractMsg('');
      revokeObjectUrls();
      return;
    }
    const freshStore = loadCoverPresetStore();
    setStore(freshStore);
    const list = allCoverPresets(freshStore);
    const def = list.find(p => p.id === freshStore.defaultPresetId) ?? list[0];
    setActivePresetId(def.id);
    setConfig({...def.config});
    setPresetName('');
    setStatusMsg('');

    const abort = new AbortController();
    setLoadingShots(true);
    setShots([]);
    setPicked([]);
    setPendingTimepoints([]);

    (async () => {
      const {frames: openFrames, currentCover: openCover} = sourceRef.current;
      const loaded: LoadedShot[] = [];
      const pendingList: Frame[] = [];

      for (let i = 0; i < openFrames.length; i++) {
        if (abort.signal.aborted) return;
        const f = openFrames[i];
        if (f.image) {
          try {
            const img = await loadImageElement(f.image);
            if (abort.signal.aborted) return;
            const ratio = img.naturalWidth / img.naturalHeight;
            loaded.push({
              id: `frame:${f.id}`,
              name: f.name || `截图 ${i + 1} · ${frameLabel(f)}`,
              img,
              ratio,
              portrait: ratio < 0.88,
              focusX: 0.5,
              focusY: 0.30,
              sourceKind: 'frame',
            });
          } catch {
            // Skip unreadable frame image.
          }
        } else if (server && f.source === 'photo') {
          const preview = await loadTelegramPreview(f.asset, abort.signal);
          if (abort.signal.aborted) return;
          if (preview) {
            objectUrlsRef.current.push(preview.revokeUrl);
            const ratio = preview.img.naturalWidth / preview.img.naturalHeight;
            loaded.push({
              id: `frame:${f.id}`,
              name: f.name || `Telegram 图 ${i + 1}`,
              img: preview.img,
              ratio,
              portrait: ratio < 0.88,
              focusX: 0.5,
              focusY: 0.30,
              sourceKind: 'frame',
            });
          }
        } else if (f.source !== 'upload' && f.source !== 'photo' && f.ms !== null) {
          pendingList.push(f);
        }
      }

      if (openCover?.image && !openCover.frameId && !abort.signal.aborted) {
        try {
          const img = await loadImageElement(openCover.image);
          if (!abort.signal.aborted) {
            const ratio = img.naturalWidth / img.naturalHeight;
            loaded.push({
              id: 'current-cover',
              name: openCover.name || '当前封面',
              img,
              ratio,
              portrait: ratio < 0.88,
              focusX: 0.5,
              focusY: 0.30,
              sourceKind: 'cover',
            });
          }
        } catch {
          // Ignore unreadable existing cover.
        }
      }

      if (!abort.signal.aborted) {
        setPendingTimepoints(pendingList);
        setShots(loaded);
        setPicked(defaultPickedIds(loaded, def.config.layout));
        setLoadingShots(false);
      }
    })();

    return () => {
      abort.abort();
      extractAbortRef.current?.abort();
      extractAbortRef.current = null;
      revokeObjectUrls();
    };
  }, [open, server, revokeObjectUrls]);

  const chosenShots = useMemo(
    () => picked.map(id => shots.find(s => s.id === id)).filter((s): s is LoadedShot => !!s),
    [picked, shots],
  );

  const resolvedTexts = useMemo(() => resolveAllCoverTexts(config, vars), [config, vars]);

  // Re-render Canvas whenever config, vars, or selected shots change.
  useEffect(() => {
    if (!open || !canvasRef.current) return;
    const result = renderCoverCanvas(canvasRef.current, chosenShots, config, vars);
    setRenderSummary(result.summary);
  }, [open, chosenShots, config, vars]);

  const addLocalFiles = useCallback(async (files: File[]) => {
    const images = files.filter(f => f.type.startsWith('image/'));
    if (!images.length) return;
    const added: LoadedShot[] = [];
    for (const file of images) {
      const objUrl = URL.createObjectURL(file);
      try {
        const img = await loadImageElement(objUrl);
        objectUrlsRef.current.push(objUrl);
        const ratio = img.naturalWidth / img.naturalHeight;
        added.push({
          id: `local:${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
          name: file.name || '粘贴截图',
          img,
          ratio,
          portrait: ratio < 0.88,
          focusX: 0.5,
          focusY: 0.30,
          sourceKind: 'local',
        });
      } catch {
        URL.revokeObjectURL(objUrl);
      }
    }
    if (!added.length) {
      setStatusMsg('所选文件无法解码为图片。');
      return;
    }
    setShots(prev => [...added, ...prev]);
    setPicked(prev => {
      const merged = [...added.map(s => s.id), ...prev];
      return merged.slice(0, MAX_COVER_SHOTS);
    });
    setStatusMsg(`已加入 ${added.length} 张本地/粘贴图片（仅用于封面合成，不改动作品图集）。`);
  }, []);

  // Support Ctrl+V pasting directly inside the Cover Maker dialog.
  useEffect(() => {
    if (!open) return;
    const onPaste = (event: ClipboardEvent) => {
      const data = event.clipboardData;
      if (!data) return;
      const fromItems = Array.from(data.items ?? []).flatMap(item => {
        if (item.kind !== 'file' || !item.type.startsWith('image/')) return [];
        const file = item.getAsFile();
        return file ? [file] : [];
      });
      const files = fromItems.length ? fromItems : Array.from(data.files ?? []).filter(file => file.type.startsWith('image/'));
      if (!files.length) return;
      event.preventDefault();
      event.stopPropagation();
      void addLocalFiles(files);
    };
    window.addEventListener('paste', onPaste, true);
    return () => window.removeEventListener('paste', onPaste, true);
  }, [open, addLocalFiles]);

  function updateConfig<K extends keyof CoverConfig>(key: K, value: CoverConfig[K]) {
    setConfig(prev => ({...prev, [key]: value}));
  }

  function applyPreset(preset: CoverPreset) {
    setActivePresetId(preset.id);
    setConfig({...preset.config});
    if (!preset.builtin) setPresetName(preset.name);
    setStatusMsg(`已切换到预设「${preset.name}」`);
  }

  function handleSavePreset() {
    const clean = presetName.trim();
    if (!clean) {
      setStatusMsg('请先填写预设名称。');
      return;
    }
    try {
      const saved = saveCoverPreset(store, clean, config);
      setStore(saved.store);
      setActivePresetId(saved.preset.id);
      setPresetName(saved.preset.name);
      setStatusMsg(saved.updated ? `已覆盖更新预设「${saved.preset.name}」` : `已保存新预设「${saved.preset.name}」`);
    } catch (err) {
      setStatusMsg((err as Error).message || '保存预设失败');
    }
  }

  function handleUpdateSelectedCustom() {
    const current = store.customPresets.find(p => p.id === activePresetId);
    if (!current) return;
    const saved = saveCoverPreset(store, current.name, config);
    setStore(saved.store);
    setStatusMsg(`已更新预设「${current.name}」`);
  }

  function handleDeletePreset(preset: CoverPreset) {
    if (preset.builtin) return;
    const next = deleteCoverPreset(store, preset.id);
    setStore(next);
    if (activePresetId === preset.id) {
      const list = allCoverPresets(next);
      const fallback = list.find(p => p.id === next.defaultPresetId) ?? list[0];
      setActivePresetId(fallback.id);
      setConfig({...fallback.config});
    }
    setStatusMsg(`已删除预设「${preset.name}」`);
  }

  function handleSetDefault(presetId: string) {
    const next = setDefaultCoverPreset(store, presetId);
    setStore(next);
    const target = allCoverPresets(next).find(p => p.id === presetId);
    setStatusMsg(target ? `已将「${target.name}」设为默认预设，下次打开自动套用。` : '');
  }

  function insertVariable(token: string) {
    const key = activeField;
    const input = fieldRefs.current[key];
    const current = config[key];
    if (input) {
      const start = input.selectionStart ?? current.length;
      const end = input.selectionEnd ?? start;
      const next = (current.slice(0, start) + token + current.slice(end)).slice(0, 160);
      updateConfig(key, next);
      requestAnimationFrame(() => {
        input.focus();
        const pos = Math.min(next.length, start + token.length);
        input.setSelectionRange(pos, pos);
      });
    } else {
      updateConfig(key, (current + token).slice(0, 160));
    }
  }

  function toggleShot(id: string) {
    setPicked(prev => {
      if (prev.includes(id)) return prev.filter(item => item !== id);
      if (prev.length >= MAX_COVER_SHOTS) {
        setStatusMsg(`最多勾选 ${MAX_COVER_SHOTS} 张截图参与合成。`);
        return prev;
      }
      return [...prev, id];
    });
  }

  function promoteHero(id: string) {
    setPicked(prev => [id, ...prev.filter(item => item !== id)]);
  }

  function setShotFocus(id: string, focusY: number) {
    setShots(prev => prev.map(shot => shot.id === id ? {...shot, focusY} : shot));
  }

  async function handleExtractPendingFrames() {
    if (!server || extracting || !pendingTimepoints.length) return;
    const controller = new AbortController();
    extractAbortRef.current?.abort();
    extractAbortRef.current = controller;
    setExtracting(true);
    setStatusMsg('');
    const queue = [...pendingTimepoints];
    const assetIds = [...new Set(queue.map(f => f.asset))];
    const readyAssets = new Set<string>();
    const errors: string[] = [];
    let okCount = 0;

    try {
      for (let aIdx = 0; aIdx < assetIds.length; aIdx++) {
        if (controller.signal.aborted) return;
        const assetId = assetIds[aIdx];
        const prefix = assetIds.length > 1 ? `（原片 ${aIdx + 1}/${assetIds.length}）` : '';
        try {
          setExtractMsg(`正在核对服务器原片缓存${prefix}…`);
          await ensureOriginalCached(assetId, controller.signal, msg => setExtractMsg(`${msg}${prefix}`));
          readyAssets.add(assetId);
        } catch (err) {
          if (controller.signal.aborted) return;
          errors.push((err as Error).message || '原片缓存失败');
        }
      }

      for (let i = 0; i < queue.length; i++) {
        if (controller.signal.aborted) return;
        const frame = queue[i];
        if (!readyAssets.has(frame.asset) || frame.ms === null) continue;
        const stamp = time(frame.ms, true);
        setExtractMsg(`正在服务器截帧 ${i + 1}/${queue.length}（${stamp}）…`);
        try {
          const res = await fetch(
            `/api/assets/${encodeURIComponent(frame.asset)}/frame?ms=${frame.ms}`,
            {method: 'POST', cache: 'no-store', signal: controller.signal},
          );
          if (!res.ok) {
            const body = await res.json().catch(() => null);
            errors.push(`${stamp}：${typeof body?.detail === 'string' ? body.detail : `HTTP ${res.status}`}`);
            continue;
          }
          const locationUrl = res.headers.get('content-location') || '';
          const originId = res.headers.get('x-wvb-frame-origin') || undefined;
          const blob = await res.blob();
          if (controller.signal.aborted) return;
          const objUrl = URL.createObjectURL(blob);
          let img: HTMLImageElement;
          try {
            img = await loadImageElement(objUrl);
            objectUrlsRef.current.push(objUrl);
          } catch {
            URL.revokeObjectURL(objUrl);
            errors.push(`${stamp}：截帧图片解码失败`);
            continue;
          }
          const ratio = img.naturalWidth / img.naturalHeight;
          const shotId = `frame:${frame.id}`;
          const newShot: LoadedShot = {
            id: shotId,
            name: `截帧 · ${stamp}`,
            img,
            ratio,
            portrait: ratio < 0.88,
            focusX: 0.5,
            focusY: 0.30,
            sourceKind: 'frame',
          };
          okCount++;
          setShots(prev => (prev.some(s => s.id === shotId) ? prev : [...prev, newShot]));
          setPicked(prev => {
            if (prev.includes(shotId) || prev.length >= MAX_COVER_SHOTS) return prev;
            return [...prev, shotId];
          });
          setPendingTimepoints(prev => prev.filter(item => item.id !== frame.id));
          if (locationUrl) {
            onFrameExtracted?.(frame.id, {image: locationUrl, originId});
          }
        } catch (err) {
          if (controller.signal.aborted) return;
          errors.push(`${stamp}：${(err as Error).message || '截帧失败'}`);
        }
      }

      if (!controller.signal.aborted) {
        if (okCount > 0 && !errors.length) {
          setStatusMsg(`✓ 已从服务器截取 ${okCount} 张无水印原图并自动加入封面合成（已同步回作品图集）。`);
        } else if (okCount > 0) {
          setStatusMsg(`已截取 ${okCount} 张；另有 ${errors.length} 项失败（${errors[0]}）。`);
        } else if (errors.length) {
          setStatusMsg(`服务器截帧失败：${errors[0]}`);
        }
      }
    } finally {
      if (extractAbortRef.current === controller) extractAbortRef.current = null;
      setExtracting(false);
      setExtractMsg('');
    }
  }

  function handleDownloadPng() {
    if (!canvasRef.current || !chosenShots.length) return;
    const link = document.createElement('a');
    link.download = `cover-${Date.now()}.png`;
    link.href = canvasRef.current.toDataURL('image/png');
    link.click();
  }

  function handleApplyCover() {
    if (!canvasRef.current || !chosenShots.length) {
      setStatusMsg('请至少勾选或粘贴 1 张截图再应用封面。');
      return;
    }
    try {
      const exported = exportCoverDataUrl(canvasRef.current);
      const safeTitle = (resolvedTexts.mainTitle || vars.标题 || '合成封面').replace(/[\\/:*?"<>|]/g, '').slice(0, 48);
      onApply({dataUrl: exported.dataUrl, name: `${safeTitle || '合成封面'}.${exported.ext}`, bytes: exported.bytes});
    } catch {
      setStatusMsg('封面导出失败，请检查截图来源后重试。');
    }
  }

  const activePreset = presets.find(p => p.id === activePresetId);
  const ratioMeta = COVER_RATIOS.find(r => r.id === config.ratio) ?? COVER_RATIOS[0];
  const portraitCount = chosenShots.filter(s => s.portrait).length;
  const landscapeCount = chosenShots.length - portraitCount;
  const mixLabel = !chosenShots.length
    ? '未选图'
    : portraitCount && landscapeCount
    ? `${portraitCount} 竖 + ${landscapeCount} 横`
    : portraitCount
    ? `全竖 ${portraitCount} 张`
    : `全横 ${landscapeCount} 张`;

  return <Modal open={open} onOpenChange={onOpenChange} className="cover-maker-dialog"
    label="自动合成封面"
    description="从当前作品截图或粘贴图片合成海报封面，支持变量标题与保存常用预设。">
    <div className="cover-maker-body">
      <aside className="cover-maker-controls">
        <section className="cover-maker-section">
          <div className="cover-maker-head">
            <h3>预设模板</h3>
            {activePreset && store.defaultPresetId !== activePreset.id && (
              <Button type="button" className="small" variant="ghost" onClick={() => handleSetDefault(activePreset.id)}>
                <Star size={12}/> 设为默认
              </Button>
            )}
            {activePreset && store.defaultPresetId === activePreset.id && (
              <span className="cover-maker-default-tag"><Star size={11}/> 当前默认</span>
            )}
          </div>
          <div className="cover-maker-presets">
            {presets.map(preset => {
              const selected = preset.id === activePresetId;
              const isDef = preset.id === store.defaultPresetId;
              return <div key={preset.id} className="cover-maker-preset-item">
                <Button type="button" className="small" aria-pressed={selected} onClick={() => applyPreset(preset)}>
                  {isDef && <Star size={11} aria-hidden="true"/>}
                  <span>{preset.name}</span>
                </Button>
                {!preset.builtin && (
                  <Button type="button" className="icon small" variant="ghost" aria-label={`删除预设 ${preset.name}`}
                    title="删除该自定义预设" onClick={() => handleDeletePreset(preset)}>
                    <Trash2 size={12}/>
                  </Button>
                )}
              </div>;
            })}
          </div>
          <div className="cover-maker-save-row">
            <input type="text" value={presetName} maxLength={40} placeholder="输入预设名称（如：樱花粉漫拼）"
              onChange={e => setPresetName(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); handleSavePreset(); } }}/>
            <Button type="button" className="small" onClick={handleSavePreset}><Save size={13}/>保存预设</Button>
            {activePreset && !activePreset.builtin && (
              <Button type="button" className="small" variant="ghost" onClick={handleUpdateSelectedCustom}>更新当前</Button>
            )}
          </div>
          <small className="muted">保存内容包括排版、比例、字体与文字样式、标签/角标/水印模板及配色细节。</small>
        </section>

        <section className="cover-maker-section">
          <h3>排版与比例</h3>
          <div className="cover-maker-chips">
            {COVER_LAYOUTS.map(item => (
              <Button key={item.id} type="button" className="small" aria-pressed={config.layout === item.id}
                onClick={() => updateConfig('layout', item.id)}>
                {item.name}
              </Button>
            ))}
          </div>
          <div className="cover-maker-chips">
            {COVER_RATIOS.map(item => (
              <Button key={item.id} type="button" className="small" aria-pressed={config.ratio === item.id}
                onClick={() => updateConfig('ratio', item.id)}>
                {item.name}
              </Button>
            ))}
          </div>
        </section>

        <section className="cover-maker-section">
          <h3>标题、角标与变量文案</h3>
          <div className="cover-maker-chips">
            {COVER_TEXT_STYLES.map(item => (
              <Button key={item.id} type="button" className="small" aria-pressed={config.style === item.id}
                onClick={() => updateConfig('style', item.id)}>
                {item.name}
              </Button>
            ))}
          </div>
          <div className="cover-maker-row2">
            <label>字体风格
              <select value={config.font} onChange={e => updateConfig('font', e.target.value as CoverConfig['font'])}>
                {COVER_FONTS.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
              </select>
            </label>
            <div className="cover-maker-swatches-wrap">
              <span>点缀色 / 漫拼底色</span>
              <div className="cover-maker-swatches">
                {COVER_COLORS.map(color => (
                  <button key={color.hex} type="button" className="cover-maker-swatch" title={color.name}
                    aria-label={color.name} aria-pressed={config.accent.toLowerCase() === color.hex.toLowerCase()}
                    style={{background: color.hex}}
                    onClick={() => updateConfig('accent', color.hex)}/>
                ))}
              </div>
            </div>
          </div>

          <div className="cover-maker-vars">
            <small>点变量插入到当前聚焦栏（<strong>{FIELD_LABELS[activeField]}</strong>），空变量自动去多余分隔符：</small>
            <div className="cover-maker-var-chips">
              {COVER_VARIABLES.map(v => {
                const val = vars[v.key];
                return <Button key={v.key} type="button" className="small" variant="ghost"
                  title={`${v.hint} · 当前值：${val || '（空）'}`}
                  onClick={() => insertVariable(v.token)}>
                  <span>{v.token}</span>
                  <small>{val ? (val.length > 10 ? val.slice(0, 10) + '…' : val) : '空'}</small>
                </Button>;
              })}
            </div>
          </div>

          <label>主标题
            <input ref={el => { fieldRefs.current.mainTitle = el; }} type="text" value={config.mainTitle}
              placeholder="例如：{博主} · {时长} 或 {标题}"
              onFocus={() => setActiveField('mainTitle')}
              onChange={e => updateConfig('mainTitle', e.target.value)}/>
            {config.mainTitle.includes('{') && <small className="cover-maker-var-preview">预览：{resolvedTexts.mainTitle || '（空）'}</small>}
          </label>
          <label>副标题
            <input ref={el => { fieldRefs.current.subTitle = el; }} type="text" value={config.subTitle}
              placeholder="例如：{服装} · {姿势}"
              onFocus={() => setActiveField('subTitle')}
              onChange={e => updateConfig('subTitle', e.target.value)}/>
            {config.subTitle.includes('{') && <small className="cover-maker-var-preview">预览：{resolvedTexts.subTitle || '（空）'}</small>}
          </label>
          <div className="cover-maker-row2">
            <label>左上标签
              <input ref={el => { fieldRefs.current.topLeft = el; }} type="text" value={config.topLeft}
                placeholder="例如：{类型}"
                onFocus={() => setActiveField('topLeft')}
                onChange={e => updateConfig('topLeft', e.target.value)}/>
              {config.topLeft.includes('{') && <small className="cover-maker-var-preview">预览：{resolvedTexts.topLeft || '（空）'}</small>}
            </label>
            <label>右上角标
              <input ref={el => { fieldRefs.current.topRight = el; }} type="text" value={config.topRight}
                placeholder="例如：{时长} · {集数}"
                onFocus={() => setActiveField('topRight')}
                onChange={e => updateConfig('topRight', e.target.value)}/>
              {config.topRight.includes('{') && <small className="cover-maker-var-preview">预览：{resolvedTexts.topRight || '（空）'}</small>}
            </label>
          </div>
        </section>

        <section className="cover-maker-section">
          <h3>画面与标题微调</h3>
          <div className="cover-maker-sliders">
            <label><span>间距 / 边框 <b>{config.gap}px</b></span>
              <input type="range" min={0} max={28} value={config.gap} onChange={e => updateConfig('gap', Number(e.target.value))}/>
            </label>
            <label><span>圆角 <b>{config.radius}px</b></span>
              <input type="range" min={0} max={28} value={config.radius} onChange={e => updateConfig('radius', Number(e.target.value))}/>
            </label>
            <label><span>底部压暗 <b>{config.scrim}%</b></span>
              <input type="range" min={0} max={95} value={config.scrim} onChange={e => updateConfig('scrim', Number(e.target.value))}/>
            </label>
            <label><span>标题字号 <b>{config.sizeScale}%</b></span>
              <input type="range" min={65} max={140} value={config.sizeScale} onChange={e => updateConfig('sizeScale', Number(e.target.value))}/>
            </label>
          </div>
        </section>

        <section className="cover-maker-section">
          <h3>封面横幅水印（独立设置）</h3>
          <label>水印文案（留空不显示）
            <input ref={el => { fieldRefs.current.watermark = el; }} type="text" value={config.watermark}
              placeholder="例如：WWW.BIELAOZAI.TV"
              onFocus={() => setActiveField('watermark')}
              onChange={e => updateConfig('watermark', e.target.value)}/>
          </label>
          <label className="cover-maker-check">
            <input type="checkbox" checked={config.watermarkOnTop}
              onChange={e => updateConfig('watermarkOnTop', e.target.checked)}/>
            <span>水印置顶显示（放在 C 位主图最前面，不被遮挡）</span>
          </label>
          <div className="cover-maker-row2">
            <label>水印字体
              <select value={config.watermarkFont} onChange={e => updateConfig('watermarkFont', e.target.value as CoverConfig['watermarkFont'])}>
                {COVER_FONTS.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
              </select>
            </label>
            <div className="cover-maker-swatches-wrap">
              <span>水印颜色</span>
              <div className="cover-maker-swatches">
                {COVER_WATERMARK_COLORS.map(color => (
                  <button key={color.hex} type="button" className="cover-maker-swatch" title={color.name}
                    aria-label={`水印颜色 ${color.name}`} aria-pressed={config.watermarkColor.toLowerCase() === color.hex.toLowerCase()}
                    style={{background: color.hex}}
                    onClick={() => updateConfig('watermarkColor', color.hex)}/>
                ))}
              </div>
            </div>
          </div>
          <label className="cover-maker-check">
            <input type="checkbox" checked={config.watermarkStroke}
              onChange={e => updateConfig('watermarkStroke', e.target.checked)}/>
            <span>自动对比描边与柔和阴影（亮底暗底都清晰）</span>
          </label>
          <div className="cover-maker-sliders">
            <label><span>水印大小 <b>{config.watermarkSize}%</b></span>
              <input type="range" min={35} max={150} value={config.watermarkSize} onChange={e => updateConfig('watermarkSize', Number(e.target.value))}/>
            </label>
            <label><span>透明度 <b>{config.watermarkOpacity}%</b></span>
              <input type="range" min={10} max={100} value={config.watermarkOpacity} onChange={e => updateConfig('watermarkOpacity', Number(e.target.value))}/>
            </label>
            <label><span>垂直位置 <b>{config.watermarkY}%</b></span>
              <input type="range" min={15} max={85} value={config.watermarkY} onChange={e => updateConfig('watermarkY', Number(e.target.value))}/>
            </label>
            <label><span>旋转角度 <b>{config.watermarkAngle}°</b></span>
              <input type="range" min={-30} max={30} value={config.watermarkAngle} onChange={e => updateConfig('watermarkAngle', Number(e.target.value))}/>
            </label>
          </div>
        </section>
      </aside>

      <section className="cover-maker-stage">
        <div className="cover-maker-preview-card">
          <div className="cover-maker-bar">
            <span><Sparkles size={14}/> {ratioMeta.w}×{ratioMeta.h} · 已选 {chosenShots.length} 张（{mixLabel}）{renderSummary ? ` · ${renderSummary}` : ''}</span>
            <div className="cover-maker-bar-actions">
              {onSaveAutoCover && server && (
                <Button type="button" className="small" disabled={applying}
                  title="不等待下载截帧，直接保存当前布局、字体与水印配置，提交后由后台截帧自动合成封面"
                  onClick={() => {
                    const activePreset = presets.find(p => p.id === activePresetId);
                    onSaveAutoCover({...config}, activePreset?.name);
                  }}>
                  <Sparkles size={13}/> 设为后台自动合成
                </Button>
              )}
              <Button type="button" className="small" disabled={!chosenShots.length || applying} onClick={handleDownloadPng}>
                <Download size={13}/> 下载 PNG
              </Button>
              <Button type="button" variant="primary" className="small" disabled={!chosenShots.length || applying} onClick={handleApplyCover}>
                <Check size={13}/> {applying ? '正在保存…' : (applyLabel || '应用为作品封面')}
              </Button>
            </div>
          </div>
          <div className="cover-maker-canvas-wrap">
            <canvas ref={canvasRef} className="cover-maker-canvas"/>
          </div>
          {statusMsg && <p className="cover-maker-status" role="status">{statusMsg}</p>}
        </div>

        <div className="cover-maker-picker">
          <div className="cover-maker-head">
            <h3>选择参与合成的截图（1～{MAX_COVER_SHOTS} 张；第 1 张为 C 位主图）</h3>
            <div className="cover-maker-picker-actions">
              <Button type="button" className="small" variant="ghost" disabled={!shots.length}
                onClick={() => setPicked(shots.slice(0, Math.min(7, shots.length)).map(s => s.id))}>选前 7 张</Button>
              {shots.length > 7 && <Button type="button" className="small" variant="ghost"
                onClick={() => setPicked(shots.slice(0, MAX_COVER_SHOTS).map(s => s.id))}>全选（最多 {MAX_COVER_SHOTS}）</Button>}
              <Button type="button" className="small" variant="ghost" disabled={!picked.length}
                onClick={() => setPicked([])}>清空</Button>
              <input ref={fileInputRef} type="file" multiple accept="image/jpeg,image/png,image/webp" hidden
                onChange={e => { const files = Array.from(e.target.files ?? []); e.target.value = ''; void addLocalFiles(files); }}/>
              <Button type="button" className="small" onClick={() => fileInputRef.current?.click()}>
                <ImagePlus size={13}/> 导入/Ctrl+V 粘贴
              </Button>
            </div>
          </div>
          {pendingTimepoints.length > 0 && (
            <div className="cover-maker-pending-bar">
              <span>
                <Clock size={13}/>
                <strong>{pendingTimepoints.length} 个时间点待截帧</strong>
                <small>（{pendingTimepoints.slice(0, 4).map(f => time(f.ms, true)).join('、')}{pendingTimepoints.length > 4 ? '…' : ''}）</small>
                {extractMsg && <em> · {extractMsg}</em>}
              </span>
              <div className="cover-maker-picker-actions">
                {extracting ? (
                  <Button type="button" className="small" variant="ghost" onClick={() => extractAbortRef.current?.abort()}>
                    <X size={13}/> 取消截帧
                  </Button>
                ) : (
                  <Button type="button" variant="primary" className="small" disabled={!server}
                    title={server ? '调用服务器 FFmpeg 立即截取这些时间点的无水印原图用于封面合成' : '仅服务器模式可用'}
                    onClick={() => void handleExtractPendingFrames()}>
                    <Sparkles size={13}/> 立即服务器截帧（用于合成封面）
                  </Button>
                )}
              </div>
            </div>
          )}
          {loadingShots ? (
            <p className="muted" role="status">正在载入作品截图…</p>
          ) : !shots.length ? (
            <div className="cover-maker-empty">
              <Wand2 size={20}/>
              <span>
                {pendingTimepoints.length > 0
                  ? '点击上方「立即服务器截帧」即可把刚输入的时间点截出来直接合成封面，或按 Ctrl+V 粘贴本地图。'
                  : <>当前作品暂无可用截图，可直接按 <strong>Ctrl+V 粘贴</strong> 或点击右上角「导入」添加本地截图。</>}
              </span>
            </div>
          ) : (
            <div className="cover-maker-shots">
              {shots.map(shot => {
                const idx = picked.indexOf(shot.id);
                const selected = idx >= 0;
                return <div key={shot.id} className={`cover-maker-shot${selected ? ' is-picked' : ''}`}>
                  <button type="button" className="cover-maker-shot-thumb" onClick={() => toggleShot(shot.id)}
                    aria-pressed={selected} aria-label={`${selected ? '取消选用' : '选用'} ${shot.name}`}>
                    <img src={shot.img.src} alt={shot.name}/>
                    <span className="cover-maker-shot-order">{selected ? (idx === 0 ? '主图 #1' : `#${idx + 1}`) : '未选'}</span>
                    <span className="cover-maker-shot-ori">{shot.portrait ? '竖图' : '横图'}</span>
                  </button>
                  <div className="cover-maker-shot-foot">
                    <span title={shot.name}>{shot.name}</span>
                    <div className="cover-maker-shot-ctrl">
                      {idx > 0 && <button type="button" className="cover-maker-mini" onClick={() => promoteHero(shot.id)}>主图</button>}
                      {([['上', 0.08], ['中', 0.5], ['下', 0.92]] as const).map(([label, val]) => (
                        <button key={label} type="button"
                          className={`cover-maker-mini${Math.abs((shot.focusY ?? 0.30) - val) < 0.24 ? ' is-on' : ''}`}
                          onClick={() => setShotFocus(shot.id, val)}>{label}</button>
                      ))}
                    </div>
                  </div>
                </div>;
              })}
            </div>
          )}
        </div>
      </section>
    </div>
  </Modal>;
}
