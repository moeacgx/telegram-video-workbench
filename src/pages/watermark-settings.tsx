import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {AlertCircle,Check,Copy,Download,ImagePlus,RefreshCw,Save,Sparkles,Trash2,Upload} from 'lucide-react';
import {Button} from '../ui';
import {CoverPresetStudio} from '../cover-preset-studio';
import {
  bakeWatermarkStamp,
  BUILTIN_WATERMARK_PRESETS,
  createSamplePreviewCanvas,
  defaultWatermarkConfig,
  extractStyle,
  readWatermarkSettings,
  renderWatermarkPreview,
  saveWatermarkSettings,
  WATERMARK_ANCHORS,
  WATERMARK_COLORS,
  WATERMARK_FONTS,
  WATERMARK_MODES,
  type EpisodeCoverPolicy,
  type WatermarkConfig,
  type WatermarkPreset,
  type WatermarkSceneConfig,
  type WatermarkSceneKey,
} from '../watermark';

function loadImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.decoding = 'async';
    img.onload = () => (img.naturalWidth > 0 ? resolve(img) : reject(Error('空图片')));
    img.onerror = () => reject(Error('图片载入失败'));
    img.src = src;
  });
}

export function WatermarkSettingsPage() {
  const [tab, setTab] = useState<WatermarkSceneKey | 'cover'>('album');
  const scene: WatermarkSceneKey = tab === 'shot' ? 'shot' : 'album';
  const [revision, setRevision] = useState<number>(1);
  const [config, setConfig] = useState<WatermarkConfig>(() => defaultWatermarkConfig());
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [notice, setNotice] = useState('');
  const [issue, setIssue] = useState('');
  const [presetName, setPresetName] = useState('');

  const [logos, setLogos] = useState<Record<WatermarkSceneKey, HTMLImageElement | null>>({album: null, shot: null});
  const [logoDirty, setLogoDirty] = useState<Record<WatermarkSceneKey, boolean>>({album: false, shot: false});
  const [landSource, setLandSource] = useState<HTMLImageElement | HTMLCanvasElement>(() => createSamplePreviewCanvas(true));
  const [portSource, setPortSource] = useState<HTMLImageElement | HTMLCanvasElement>(() => createSamplePreviewCanvas(false));
  const [stampPreviewUrl, setStampPreviewUrl] = useState('');

  const landCanvasRef = useRef<HTMLCanvasElement>(null);
  const portCanvasRef = useRef<HTMLCanvasElement>(null);
  const logoInputRef = useRef<HTMLInputElement>(null);
  const testImgInputRef = useRef<HTMLInputElement>(null);
  const objectUrlsRef = useRef<string[]>([]);
  const savedConfigRef = useRef<WatermarkConfig>(defaultWatermarkConfig());

  const revokeUrls = useCallback(() => {
    objectUrlsRef.current.forEach(url => URL.revokeObjectURL(url));
    objectUrlsRef.current = [];
  }, []);

  useEffect(() => () => revokeUrls(), [revokeUrls]);

  const loadRemote = useCallback(async () => {
    setLoading(true);
    setIssue('');
    try {
      const data = await readWatermarkSettings();
      setRevision(data.revision);
      setConfig(data.config);
      savedConfigRef.current = data.config;
      setDirty(false);
      setLogoDirty({album: false, shot: false});
      const loadedLogos: Record<WatermarkSceneKey, HTMLImageElement | null> = {album: null, shot: null};
      for (const key of ['album', 'shot'] as const) {
        const sc = data.config[key];
        if (sc.kind === 'logo' && sc.stampUrl) {
          try {
            loadedLogos[key] = await loadImage(sc.stampUrl);
          } catch {
            // Leave null if historical stamp cannot be read.
          }
        }
      }
      setLogos(loadedLogos);
    } catch (err) {
      setIssue((err as Error).message || '读取水印配置失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadRemote();
  }, [loadRemote]);

  const current = config[scene];
  const allPresets = useMemo(() => [...BUILTIN_WATERMARK_PRESETS, ...config.presets], [config.presets]);

  // Re-render stamp preview + both landscape & portrait live previews whenever current config changes.
  useEffect(() => {
    if (tab === 'cover') return;
    const stamp = bakeWatermarkStamp(current, logos[scene]);
    setStampPreviewUrl(stamp.toDataURL('image/png'));
    if (landCanvasRef.current) renderWatermarkPreview(landCanvasRef.current, landSource, current, stamp);
    if (portCanvasRef.current) renderWatermarkPreview(portCanvasRef.current, portSource, current, stamp);
  }, [tab, current, logos, scene, landSource, portSource]);

  const applyTestFile = useCallback(async (file: File | null | undefined) => {
    if (!file || !file.type.startsWith('image/')) return;
    const url = URL.createObjectURL(file);
    try {
      const img = await loadImage(url);
      objectUrlsRef.current.push(url);
      if (img.naturalWidth >= img.naturalHeight) {
        setLandSource(img);
        setNotice(`已替换横屏预览图（${img.naturalWidth}×${img.naturalHeight}）。`);
      } else {
        setPortSource(img);
        setNotice(`已替换竖屏预览图（${img.naturalWidth}×${img.naturalHeight}）。`);
      }
      setIssue('');
    } catch {
      URL.revokeObjectURL(url);
      setIssue('无法解析所选测试图。');
    }
  }, []);

  // Support Ctrl+V pasting a test photo right on the Watermark Designer page (watermark tabs only).
  useEffect(() => {
    if (tab === 'cover') return;
    const onPaste = (event: ClipboardEvent) => {
      const item = Array.from(event.clipboardData?.items ?? []).find(i => i.kind === 'file' && i.type.startsWith('image/'));
      if (!item) return;
      const file = item.getAsFile();
      if (file) {
        event.preventDefault();
        void applyTestFile(file);
      }
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, [tab, applyTestFile]);

  function updateScene<K extends keyof WatermarkSceneConfig>(key: K, value: WatermarkSceneConfig[K]) {
    setConfig(prev => ({...prev, [scene]: {...prev[scene], [key]: value}}));
    setDirty(true);
    setNotice('');
  }

  function applyPreset(preset: WatermarkPreset) {
    setConfig(prev => ({
      ...prev,
      [scene]: {...prev[scene], ...preset.config},
    }));
    setDirty(true);
    setNotice(`已套用预设「${preset.name}」（记得点击右上角「保存线上配置」生效）。`);
  }

  function handleSavePreset() {
    const name = presetName.trim().slice(0, 40);
    if (!name) {
      setIssue('请先填写水印预设名称。');
      return;
    }
    const style = extractStyle(current);
    setConfig(prev => {
      const idx = prev.presets.findIndex(p => p.name === name);
      const nextPresets = idx >= 0
        ? prev.presets.map((p, i) => (i === idx ? {...p, config: style} : p))
        : [...prev.presets, {id: `wm-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, name, config: style}].slice(-30);
      return {...prev, presets: nextPresets};
    });
    setPresetName('');
    setDirty(true);
    setIssue('');
    setNotice(`已添加预设「${name}」（点击「保存线上配置」同步到服务器）。`);
  }

  function handleDeletePreset(id: string) {
    setConfig(prev => ({...prev, presets: prev.presets.filter(p => p.id !== id)}));
    setDirty(true);
  }

  function handleSyncOther() {
    const other: WatermarkSceneKey = scene === 'album' ? 'shot' : 'album';
    const style = extractStyle(current);
    setConfig(prev => ({
      ...prev,
      [other]: {
        ...prev[other],
        ...style,
        stampAttachmentId: current.kind === 'logo' ? current.stampAttachmentId : prev[other].stampAttachmentId,
        stampSha256: current.kind === 'logo' ? current.stampSha256 : prev[other].stampSha256,
        stampUrl: current.kind === 'logo' ? current.stampUrl : prev[other].stampUrl,
      },
    }));
    if (current.kind === 'logo') {
      setLogos(prev => ({...prev, [other]: prev[scene]}));
      setLogoDirty(prev => ({...prev, [other]: true}));
    }
    setDirty(true);
    setNotice(`已将当前样式同步到「${other === 'album' ? '画册水印' : '视频截图水印'}」，点击「保存线上配置」后生效。`);
  }

  async function handleLogoUpload(file: File | null | undefined) {
    if (!file) return;
    if (!['image/png', 'image/webp', 'image/svg+xml'].includes(file.type)) {
      setIssue('Logo 水印请上传透明 PNG、WebP 或 SVG 图片。');
      return;
    }
    const url = URL.createObjectURL(file);
    try {
      const img = await loadImage(url);
      objectUrlsRef.current.push(url);
      setLogos(prev => ({...prev, [scene]: img}));
      setLogoDirty(prev => ({...prev, [scene]: true}));
      setConfig(prev => ({...prev, [scene]: {...prev[scene], kind: 'logo'}}));
      setDirty(true);
      setIssue('');
      setNotice(`已载入 Logo（${img.naturalWidth}×${img.naturalHeight}），保存后将烘焙为透明印章。`);
    } catch {
      URL.revokeObjectURL(url);
      setIssue('无法解析所选 Logo 图片。');
    }
  }

  async function handleSaveRemote() {
    setSaving(true);
    setIssue('');
    setNotice('');
    try {
      const buildStampIfNeeded = (key: WatermarkSceneKey): string | undefined => {
        const sc = config[key];
        if (sc.kind === 'logo') {
          if (logoDirty[key] && logos[key]) {
            return bakeWatermarkStamp(sc, logos[key]).toDataURL('image/png');
          }
          if (!sc.stampAttachmentId && sc.enabled) {
            if (!logos[key]) throw Error(`${key === 'album' ? '画册' : '视频截图'}选择了 Logo 水印，请先上传透明 Logo 图片。`);
            return bakeWatermarkStamp(sc, logos[key]).toDataURL('image/png');
          }
          return undefined;
        }
        return bakeWatermarkStamp(sc, null).toDataURL('image/png');
      };

      const albumStampPngBase64 = buildStampIfNeeded('album');
      const shotStampPngBase64 = buildStampIfNeeded('shot');
      const saved = await saveWatermarkSettings({
        baseRevision: revision,
        config,
        ...(albumStampPngBase64 ? {albumStampPngBase64} : {}),
        ...(shotStampPngBase64 ? {shotStampPngBase64} : {}),
      });
      setRevision(saved.revision);
      setConfig(saved.config);
      savedConfigRef.current = saved.config;
      setDirty(false);
      setLogoDirty({album: false, shot: false});
      setNotice('已保存线上水印配置，后续新提交的画册和视频截图发布时自动生效。');
    } catch (err) {
      setIssue((err as Error).message || '保存水印配置失败');
    } finally {
      setSaving(false);
    }
  }

  async function handleEpisodeCoverPolicyChange(nextPolicy: EpisodeCoverPolicy) {
    setSaving(true);
    setIssue('');
    setNotice('');
    try {
      const saved = await saveWatermarkSettings({
        baseRevision: revision,
        config: {...savedConfigRef.current, episodeCoverPolicy: nextPolicy},
      });
      setRevision(saved.revision);
      savedConfigRef.current = saved.config;
      setConfig(prev => ({...prev, episodeCoverPolicy: saved.config.episodeCoverPolicy}));
      setNotice(nextPolicy === 'first_shot'
        ? '已保存：合集发布时将优先取各分集第 1 张截图作为分集封面。'
        : '已保存：合集发布时各分集统一使用合集主封面。');
    } catch (err) {
      setIssue((err as Error).message || '保存合集分集封面策略失败');
    } finally {
      setSaving(false);
    }
  }

  function handleDownloadPreview() {
    if (!landCanvasRef.current) return;
    const link = document.createElement('a');
    link.download = `watermark-${scene}-preview.png`;
    link.href = landCanvasRef.current.toDataURL('image/png');
    link.click();
  }

  return <div className="watermark-page">
    <div className="watermark-toolbar panel">
      <div className="segments" role="tablist" aria-label="水印与封面设计场景">
        <Button type="button" role="tab" aria-pressed={tab === 'album'} onClick={() => setTab('album')}>
          <span className={`wm-dot${config.album.enabled ? ' on' : ''}`}/>画册（相册）水印
        </Button>
        <Button type="button" role="tab" aria-pressed={tab === 'shot'} onClick={() => setTab('shot')}>
          <span className={`wm-dot${config.shot.enabled ? ' on' : ''}`}/>视频 / 合集截图水印
        </Button>
        <Button type="button" role="tab" aria-pressed={tab === 'cover'} onClick={() => setTab('cover')}>
          <Sparkles size={13}/>自动合成封面预设
        </Button>
      </div>
      {tab === 'cover' ? (
        <div className="watermark-toolbar-actions">
          <small className="muted">保存的预设自动同步至编辑台「自动合成封面」与「后台自动合成封面」</small>
        </div>
      ) : (
        <div className="watermark-toolbar-actions">
          <Button type="button" className="small" disabled={loading || saving} onClick={handleSyncOther}>
            <Copy size={13}/>同步样式到{scene === 'album' ? '视频截图' : '画册'}
          </Button>
          <Button type="button" className="small" variant="ghost" disabled={loading || saving} onClick={() => void loadRemote()}>
            <RefreshCw size={13}/>刷新
          </Button>
          <Button type="button" variant="primary" disabled={loading || saving} onClick={() => void handleSaveRemote()}>
            <Save size={14}/>{saving ? '保存中…' : dirty ? '保存线上配置 *' : '保存线上配置'}
          </Button>
        </div>
      )}
    </div>

    {tab === 'cover' ? (
      <>
        {notice && <p className="watermark-feedback ok" role="status">{notice}</p>}
        {issue && <p className="watermark-feedback err" role="alert"><AlertCircle size={14}/>{issue}</p>}
        <CoverPresetStudio
          episodeCoverPolicy={config.episodeCoverPolicy}
          savingPolicy={loading || saving}
          onChangeEpisodeCoverPolicy={handleEpisodeCoverPolicyChange}/>
      </>
    ) : <>
    <div className="watermark-guard panel">
      <div>
        <strong>防双重水印机制：</strong>
        <span>编辑台截图池与自动封面合成器始终读取无水印原图；通过「自动合成封面」生成的封面自带封面水印，后台发布自动跳过二次盖章；单部作品编辑台也可临时勾选跳过水印。</span>
      </div>
      <label className="watermark-check-pill">
        <input type="checkbox" checked={config.singleCoverUsesShot}
          onChange={e => { setConfig(prev => ({...prev, singleCoverUsesShot: e.target.checked})); setDirty(true); }}/>
        <span>单张截图或手动上传单图作封面时，补打视频截图水印（合成封面永不重复打）</span>
      </label>
    </div>

    {(notice || issue) && (
      <div className="feedback" aria-live="polite">
        <span role="status">{notice && <><Check size={14}/>{notice}</>}</span>
        {issue && <span role="alert"><AlertCircle size={14}/>{issue}</span>}
      </div>
    )}

    <div className="watermark-grid">
      <aside className="panel watermark-controls">
        <div className="watermark-switch">
          <label>
            <input type="checkbox" checked={current.enabled} onChange={e => updateScene('enabled', e.target.checked)}/>
            <span>{scene === 'album' ? '开启画册（相册）自动打水印' : '开启视频 / 合集截图自动打水印'}</span>
          </label>
          <span className={`badge${current.enabled ? ' info' : ''}`}>{current.enabled ? '发布时自动盖章' : '已关闭（直出原图）'}</span>
        </div>

        <section className="watermark-sec">
          <h3>1. 水印预设</h3>
          <div className="watermark-chips">
            {allPresets.map(preset => {
              const builtin = preset.id.startsWith('builtin-');
              return <div key={preset.id} className="watermark-preset-item">
                <Button type="button" className="small" onClick={() => applyPreset(preset)}>{preset.name}</Button>
                {!builtin && (
                  <Button type="button" className="icon small" variant="ghost" aria-label={`删除预设 ${preset.name}`}
                    onClick={() => handleDeletePreset(preset.id)}><Trash2 size={12}/></Button>
                )}
              </div>;
            })}
          </div>
          <div className="watermark-save-row">
            <input type="text" value={presetName} maxLength={40} placeholder="输入名称保存当前水印预设…"
              onChange={e => setPresetName(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); handleSavePreset(); } }}/>
            <Button type="button" className="small" onClick={handleSavePreset}>保存预设</Button>
          </div>
        </section>

        <section className="watermark-sec">
          <h3>2. 水印内容</h3>
          <div className="watermark-chips">
            <Button type="button" className="small" aria-pressed={current.kind === 'text'}
              onClick={() => updateScene('kind', 'text')}>文字水印</Button>
            <Button type="button" className="small" aria-pressed={current.kind === 'logo'}
              onClick={() => updateScene('kind', 'logo')}>图片 Logo 水印</Button>
          </div>

          {current.kind === 'text' ? (
            <>
              <label>水印文字
                <input type="text" value={current.text} maxLength={120} placeholder="例如：WWW.BIELAOZAI.TV"
                  onChange={e => updateScene('text', e.target.value)}/>
              </label>
              <div className="watermark-row2">
                <label>字体风格
                  <select value={current.font} onChange={e => updateScene('font', e.target.value as WatermarkSceneConfig['font'])}>
                    {WATERMARK_FONTS.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
                  </select>
                </label>
                <div className="cover-maker-swatches-wrap">
                  <span>文字颜色</span>
                  <div className="cover-maker-swatches">
                    {WATERMARK_COLORS.map(c => (
                      <button key={c.hex} type="button" className="cover-maker-swatch" title={c.name} aria-label={c.name}
                        aria-pressed={current.color.toLowerCase() === c.hex} style={{background: c.hex}}
                        onClick={() => updateScene('color', c.hex)}/>
                    ))}
                  </div>
                </div>
              </div>
              <label className="watermark-check">
                <input type="checkbox" checked={current.stroke} onChange={e => updateScene('stroke', e.target.checked)}/>
                <span>自动添加对比描边与柔和阴影（亮底暗底都清晰）</span>
              </label>
            </>
          ) : (
            <div className="watermark-logo-box">
              <input ref={logoInputRef} type="file" accept="image/png,image/webp,image/svg+xml" hidden
                onChange={e => { void handleLogoUpload(e.target.files?.[0]); e.target.value = ''; }}/>
              <Button type="button" className="small" onClick={() => logoInputRef.current?.click()}>
                <Upload size={13}/>上传透明 PNG / WebP / SVG Logo
              </Button>
              <small className="muted">
                {logos[scene] ? `当前 Logo：${logos[scene]!.naturalWidth}×${logos[scene]!.naturalHeight}` : '尚未上传 Logo 图片，请点击上方按钮选择。'}
              </small>
            </div>
          )}
        </section>

        <section className="watermark-sec">
          <h3>3. 排布模式与定位</h3>
          <div className="watermark-chips">
            {WATERMARK_MODES.map(m => (
              <Button key={m.id} type="button" className="small" aria-pressed={current.mode === m.id}
                onClick={() => {
                  updateScene('mode', m.id);
                  if (m.id === 'tile' && current.angle === 0) updateScene('angle', -24);
                  if (m.id === 'banner' && current.size < 45) updateScene('size', 72);
                }}>
                {m.name}
              </Button>
            ))}
          </div>
          {current.mode === 'corner' && (
            <div className="watermark-anchor-grid" role="group" aria-label="角标九宫格位置">
              {WATERMARK_ANCHORS.map(a => (
                <Button key={a.id} type="button" className="small" aria-pressed={current.anchor === a.id}
                  onClick={() => updateScene('anchor', a.id)}>{a.label}</Button>
              ))}
            </div>
          )}
        </section>

        <section className="watermark-sec">
          <h3>4. 比例、透明度与角度（按图幅自适应）</h3>
          <div className="cover-maker-sliders">
            <label><span>大小占比 <b>{current.size}%</b></span>
              <input type="range" min={10} max={95} value={current.size} onChange={e => updateScene('size', Number(e.target.value))}/>
            </label>
            <label><span>透明度 <b>{current.opacity}%</b></span>
              <input type="range" min={5} max={100} value={current.opacity} onChange={e => updateScene('opacity', Number(e.target.value))}/>
            </label>
            <label><span>旋转角度 <b>{current.angle}°</b></span>
              <input type="range" min={-45} max={45} value={current.angle} onChange={e => updateScene('angle', Number(e.target.value))}/>
            </label>
            <label><span>边距留白 <b>{current.margin}%</b></span>
              <input type="range" min={0} max={25} value={current.margin} onChange={e => updateScene('margin', Number(e.target.value))}/>
            </label>
          </div>
          {current.mode === 'tile' && (
            <label className="watermark-density"><span>斜排平铺密度 <b>{current.density} 列</b></span>
              <input type="range" min={2} max={5} value={current.density} onChange={e => updateScene('density', Number(e.target.value))}/>
            </label>
          )}
        </section>
      </aside>

      <section className="watermark-stage">
        <div className="watermark-stage-head">
          <div>
            <strong>{scene === 'album' ? '画册（相册）水印实时预览' : '视频 / 合集截图水印实时预览'}</strong>
            <span> · 同屏对比横图与竖图自适应效果</span>
          </div>
          <div className="watermark-stage-actions">
            <input ref={testImgInputRef} type="file" accept="image/*" hidden
              onChange={e => { void applyTestFile(e.target.files?.[0]); e.target.value = ''; }}/>
            <Button type="button" className="small" onClick={() => testImgInputRef.current?.click()}>
              <ImagePlus size={13}/>换测试图 / Ctrl+V
            </Button>
            <Button type="button" className="small" onClick={handleDownloadPreview}>
              <Download size={13}/>下载横图预览
            </Button>
          </div>
        </div>

        <div className="watermark-previews">
          <div className="watermark-preview-box">
            <header><span>横屏图片预览</span><span>16:9 / 横图自适应</span></header>
            <canvas ref={landCanvasRef}/>
          </div>
          <div className="watermark-preview-box">
            <header><span>竖屏图片预览</span><span>9:16 / 竖图自适应</span></header>
            <canvas ref={portCanvasRef}/>
          </div>
        </div>

        <div className="watermark-stamp-bar">
          <div>
            <strong>后端同源透明印章 PNG（所见即所得）</strong>
            <small>保存时自动烘焙当前文字/Logo 透明印章并上传至服务端附件库，发布上传 R2 时由后端 FFmpeg 按相同比例叠加，零字体差异。</small>
          </div>
          {stampPreviewUrl && (
            <div className="watermark-stamp-thumb">
              <img src={stampPreviewUrl} alt="透明水印印章预览"/>
            </div>
          )}
        </div>
      </section>
    </div>
    </>}
  </div>;
}
