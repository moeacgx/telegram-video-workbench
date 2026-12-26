import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {Download,ImagePlus,RotateCcw,Save,Sparkles,Star,Trash2,Wand2} from 'lucide-react';
import {Button} from './ui';
import {
  allCoverPresets,
  buildCoverVariables,
  COVER_COLORS,
  COVER_FONTS,
  COVER_LAYOUTS,
  COVER_RATIOS,
  COVER_TEXT_STYLES,
  COVER_VARIABLES,
  COVER_WATERMARK_COLORS,
  deleteCoverPreset,
  loadCoverPresetStore,
  MAX_COVER_SHOTS,
  renderCoverCanvas,
  resolveAllCoverTexts,
  saveCoverPreset,
  setAutoCoverByDefault,
  setDefaultCoverPreset,
  type CoverConfig,
  type CoverPreset,
  type CoverPresetStore,
  type RenderShot,
} from './cover-maker';
import {EpisodeCoverPolicyCard} from './episode-cover-policy';
import type {EpisodeCoverPolicy} from './watermark';

type TextFieldKey = 'mainTitle' | 'subTitle' | 'topLeft' | 'topRight' | 'watermark';

type LoadedShot = RenderShot & {
  sourceKind: 'sample' | 'local';
};

const FIELD_LABELS: Record<TextFieldKey, string> = {
  mainTitle: '主标题',
  subTitle: '副标题',
  topLeft: '左上标签',
  topRight: '右上角标',
  watermark: '横幅水印',
};

const SAMPLE_SPECS: {id: string; name: string; w: number; h: number; c1: string; c2: string; accent: string}[] = [
  {id: 'sample-1', name: '示例主图（竖屏）', w: 540, h: 800, c1: '#3b2436', c2: '#9a5b7a', accent: '#ffd2e4'},
  {id: 'sample-2', name: '示例图 2（横屏）', w: 800, h: 480, c1: '#1d2d44', c2: '#486b8a', accent: '#9ae6e2'},
  {id: 'sample-3', name: '示例图 3（竖屏）', w: 540, h: 780, c1: '#2e243d', c2: '#6d5488', accent: '#f6d28b'},
  {id: 'sample-4', name: '示例图 4（横屏）', w: 800, h: 500, c1: '#352229', c2: '#8a4c5e', accent: '#ffb4c8'},
  {id: 'sample-5', name: '示例图 5（竖屏）', w: 540, h: 800, c1: '#1c3034', c2: '#3f767b', accent: '#a8f0e8'},
  {id: 'sample-6', name: '示例图 6（竖屏）', w: 540, h: 780, c1: '#3a2c1e', c2: '#856039', accent: '#ffe1a8'},
  {id: 'sample-7', name: '示例图 7（横屏）', w: 800, h: 480, c1: '#25283d', c2: '#555d86', accent: '#d8dcff'},
];

function loadImageElement(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.decoding = 'async';
    img.onload = () => (img.naturalWidth > 0 && img.naturalHeight > 0 ? resolve(img) : reject(Error('empty image')));
    img.onerror = () => reject(Error('image load failed'));
    img.src = src;
  });
}

function createSampleDataUrl(spec: (typeof SAMPLE_SPECS)[number], index: number): string {
  const c = document.createElement('canvas');
  c.width = spec.w;
  c.height = spec.h;
  const ctx = c.getContext('2d')!;
  const grad = ctx.createLinearGradient(0, 0, spec.w, spec.h);
  grad.addColorStop(0, spec.c1);
  grad.addColorStop(1, spec.c2);
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, spec.w, spec.h);

  // Soft bokeh & subject silhouette hint so the cover collage looks realistic.
  const orb = ctx.createRadialGradient(spec.w * 0.5, spec.h * 0.34, 10, spec.w * 0.5, spec.h * 0.34, spec.w * 0.55);
  orb.addColorStop(0, 'rgba(255,255,255,0.28)');
  orb.addColorStop(1, 'rgba(255,255,255,0)');
  ctx.fillStyle = orb;
  ctx.fillRect(0, 0, spec.w, spec.h);

  ctx.fillStyle = 'rgba(255,255,255,0.14)';
  ctx.beginPath();
  ctx.arc(spec.w * 0.5, spec.h * 0.30, Math.min(spec.w, spec.h) * 0.14, 0, Math.PI * 2);
  ctx.fill();
  ctx.beginPath();
  ctx.ellipse(spec.w * 0.5, spec.h * 0.70, Math.min(spec.w, spec.h) * 0.25, spec.h * 0.24, 0, 0, Math.PI * 2);
  ctx.fill();

  ctx.fillStyle = spec.accent;
  ctx.globalAlpha = 0.85;
  ctx.font = `700 ${Math.round(Math.min(spec.w, spec.h) * 0.065)}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  ctx.fillText(`#${index + 1}`, 22, 20);
  ctx.globalAlpha = 0.65;
  ctx.font = `500 ${Math.round(Math.min(spec.w, spec.h) * 0.04)}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
  ctx.fillText(spec.h > spec.w ? '竖屏示例 · 可 Ctrl+V 贴实图' : '横屏示例 · 可 Ctrl+V 贴实图', 22, 24 + Math.round(Math.min(spec.w, spec.h) * 0.08));
  return c.toDataURL('image/jpeg', 0.86);
}

export function CoverPresetStudio(props: {
  episodeCoverPolicy?: EpisodeCoverPolicy;
  savingPolicy?: boolean;
  onChangeEpisodeCoverPolicy?: (policy: EpisodeCoverPolicy) => void | Promise<void>;
} = {}) {
  const [store, setStore] = useState<CoverPresetStore>(() => loadCoverPresetStore());
  const presets = useMemo(() => allCoverPresets(store), [store]);
  const [activePresetId, setActivePresetId] = useState<string>(() => store.defaultPresetId);
  const [config, setConfig] = useState<CoverConfig>(() => {
    const def = presets.find(p => p.id === store.defaultPresetId) ?? presets[0];
    return {...def.config};
  });
  const [presetName, setPresetName] = useState('');
  const [statusMsg, setStatusMsg] = useState('');
  const [sampleMode, setSampleMode] = useState<'collection' | 'single'>('collection');
  const [shots, setShots] = useState<LoadedShot[]>([]);
  const [picked, setPicked] = useState<string[]>([]);
  const [activeField, setActiveField] = useState<TextFieldKey>('mainTitle');
  const [renderSummary, setRenderSummary] = useState('');

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const objectUrlsRef = useRef<string[]>([]);
  const fieldRefs = useRef<Partial<Record<TextFieldKey, HTMLInputElement | null>>>({});
  const shotsRef = useRef<LoadedShot[]>([]);
  shotsRef.current = shots;

  const revokeObjectUrls = useCallback(() => {
    objectUrlsRef.current.forEach(url => URL.revokeObjectURL(url));
    objectUrlsRef.current = [];
  }, []);

  const loadSampleShots = useCallback(async (signal?: AbortSignal) => {
    const loaded: LoadedShot[] = [];
    for (let i = 0; i < SAMPLE_SPECS.length; i++) {
      if (signal?.aborted) return;
      const spec = SAMPLE_SPECS[i];
      try {
        const img = await loadImageElement(createSampleDataUrl(spec, i));
        const ratio = img.naturalWidth / img.naturalHeight;
        loaded.push({
          id: spec.id,
          name: spec.name,
          img,
          ratio,
          portrait: ratio < 0.88,
          focusX: 0.5,
          focusY: 0.30,
          sourceKind: 'sample',
        });
      } catch {
        // Ignore broken sample generation.
      }
    }
    if (signal?.aborted) return;
    setShots(loaded);
    setPicked(loaded.map(s => s.id));
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    void loadSampleShots(abort.signal);
    return () => {
      abort.abort();
      revokeObjectUrls();
    };
  }, [loadSampleShots, revokeObjectUrls]);

  const vars = useMemo(() => buildCoverVariables(
    sampleMode === 'collection'
      ? {
          title: '紫蛋 24年10月 白衬衫高跟完整合集',
          author: '紫蛋',
          month: '24年10月',
          date: '2024-10-15',
          durationText: '46分钟',
          episodeCount: 17,
          single: false,
          people: ['紫蛋'],
          outfits: ['白衬衫', '高跟'],
          playstyles: ['站姿', '后入'],
          categories: ['网红精选'],
          tags: ['高清', '合集'],
        }
      : {
          title: '紫蛋 24年10月 白衬衫特辑',
          author: '紫蛋',
          month: '24年10月',
          date: '2024-10-15',
          durationText: '12分钟',
          episodeCount: 1,
          single: true,
          people: ['紫蛋'],
          outfits: ['白衬衫'],
          playstyles: ['特写'],
          categories: ['网红精选'],
          tags: ['高清'],
        },
  ), [sampleMode]);

  const chosenShots = useMemo(
    () => picked.map(id => shots.find(s => s.id === id)).filter((s): s is LoadedShot => !!s),
    [picked, shots],
  );

  const resolvedTexts = useMemo(() => resolveAllCoverTexts(config, vars), [config, vars]);

  useEffect(() => {
    if (!canvasRef.current) return;
    const result = renderCoverCanvas(canvasRef.current, chosenShots, config, vars);
    setRenderSummary(result.summary);
  }, [chosenShots, config, vars]);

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
          name: file.name || '粘贴测试图',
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
    const onlySamples = shotsRef.current.every(s => s.sourceKind === 'sample');
    setShots(prev => (onlySamples ? added : [...added, ...prev]));
    setPicked(prev => (onlySamples ? added.map(s => s.id) : [...added.map(s => s.id), ...prev]).slice(0, MAX_COVER_SHOTS));
    setStatusMsg(`已载入 ${added.length} 张实图用于封面预设预览。`);
  }, []);

  useEffect(() => {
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
      void addLocalFiles(files);
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, [addLocalFiles]);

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
      setStatusMsg(saved.updated
        ? `已覆盖更新预设「${saved.preset.name}」，编辑台与后台自动合成将立即同步。`
        : `已保存新预设「${saved.preset.name}」，编辑台与后台自动合成将立即可选。`);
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
    setStatusMsg(target ? `已将「${target.name}」设为默认封面预设，编辑台与后台自动合成将默认套用。` : '');
  }

  function handleToggleAutoCoverDefault(enabled: boolean) {
    const next = setAutoCoverByDefault(store, enabled);
    setStore(next);
    setStatusMsg(enabled
      ? '已开启默认自动合成封面：只要填写时间点或上传截图且未手动设海报，提交后自动按默认预设合成封面。'
      : '已关闭默认自动合成封面：新建编辑台默认使用单图封面，也可随时点击「自动合成封面」。');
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
      if (prev.includes(id)) return prev.filter(x => x !== id);
      if (prev.length >= MAX_COVER_SHOTS) {
        setStatusMsg(`最多勾选 ${MAX_COVER_SHOTS} 张截图参与合成。`);
        return prev;
      }
      return [...prev, id];
    });
  }

  function promoteHero(id: string) {
    setPicked(prev => [id, ...prev.filter(x => x !== id)]);
  }

  function setShotFocus(id: string, focusY: number) {
    setShots(prev => prev.map(s => s.id === id ? {...s, focusY} : s));
  }

  function handleDownloadPng() {
    if (!canvasRef.current || !chosenShots.length) return;
    const link = document.createElement('a');
    link.download = `cover-preset-${Date.now()}.png`;
    link.href = canvasRef.current.toDataURL('image/png');
    link.click();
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

  return <div className="cover-preset-wrap">
    <div className="cover-policy-strip">
      <section className="panel policy-card is-compact" aria-label="默认自动合成封面策略">
        <div className="policy-card-head">
          <div className="policy-card-title">
            <Sparkles size={15}/>
            <div>
              <h3>提交时默认后台自动合成封面</h3>
              <small>编辑台不再需要每次手动勾选：有时间点自动截帧并合成，只传截图则不走服务器截帧，都没填则不合成。</small>
            </div>
          </div>
          <label className="watermark-check-pill">
            <input type="checkbox" checked={store.autoCoverByDefault}
              onChange={e => handleToggleAutoCoverDefault(e.target.checked)}/>
            <span>{store.autoCoverByDefault ? '已开启默认自动合成' : '已关闭（手动触发）'}</span>
          </label>
        </div>
      </section>
      <EpisodeCoverPolicyCard compact
        value={props.episodeCoverPolicy}
        saving={props.savingPolicy}
        onChange={props.onChangeEpisodeCoverPolicy}/>
    </div>
    <div className="panel cover-preset-panel">
    <div className="cover-maker-body is-embedded">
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
          <small className="muted">保存后与编辑台「自动合成封面」及「后台截帧自动合成」实时共用；带星标的预设将作为默认模板。</small>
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
                  title={`${v.hint} · 示例值：${val || '（空）'}`}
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
              <Button type="button" className="small" aria-pressed={sampleMode === 'collection'}
                onClick={() => setSampleMode('collection')}>模拟合集</Button>
              <Button type="button" className="small" aria-pressed={sampleMode === 'single'}
                onClick={() => setSampleMode('single')}>模拟单集</Button>
              <Button type="button" className="small" disabled={!chosenShots.length} onClick={handleDownloadPng}>
                <Download size={13}/> 下载 PNG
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
            <h3>测试图池（1～{MAX_COVER_SHOTS} 张；第 1 张为 C 位主图，支持 Ctrl+V 贴实图试看）</h3>
            <div className="cover-maker-picker-actions">
              <Button type="button" className="small" variant="ghost" disabled={!shots.length}
                onClick={() => setPicked(shots.slice(0, Math.min(7, shots.length)).map(s => s.id))}>选前 7 张</Button>
              <Button type="button" className="small" variant="ghost" disabled={!picked.length}
                onClick={() => setPicked([])}>清空</Button>
              {shots.some(s => s.sourceKind === 'local') && (
                <Button type="button" className="small" variant="ghost"
                  onClick={() => { revokeObjectUrls(); void loadSampleShots(); setStatusMsg('已恢复默认示例图。'); }}>
                  <RotateCcw size={12}/> 恢复示例图
                </Button>
              )}
              <input ref={fileInputRef} type="file" multiple accept="image/jpeg,image/png,image/webp" hidden
                onChange={e => { const files = Array.from(e.target.files ?? []); e.target.value = ''; void addLocalFiles(files); }}/>
              <Button type="button" className="small" onClick={() => fileInputRef.current?.click()}>
                <ImagePlus size={13}/> 导入/Ctrl+V 粘贴
              </Button>
            </div>
          </div>
          {!shots.length ? (
            <div className="cover-maker-empty">
              <Wand2 size={20}/>
              <span>可按 <strong>Ctrl+V 粘贴</strong> 本地实图，或点击「恢复示例图」预览排版效果。</span>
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
  </div>
  </div>;
}
