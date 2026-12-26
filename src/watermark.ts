// Shared watermark designer types, transparent PNG stamp baker, Canvas preview renderer, and API client.

export type WatermarkKind = 'text' | 'logo';
export type WatermarkFont = 'serif' | 'heavy' | 'italic' | 'brush';
export type WatermarkMode = 'corner' | 'banner' | 'tile' | 'dual';
export type WatermarkAnchor = 'tl' | 'tc' | 'tr' | 'ml' | 'mc' | 'mr' | 'bl' | 'bc' | 'br';
export type WatermarkSceneKey = 'album' | 'shot';
export type EpisodeCoverPolicy = 'collection' | 'first_shot';

export type WatermarkStyle = {
  kind: WatermarkKind;
  text: string;
  font: WatermarkFont;
  color: string;
  stroke: boolean;
  mode: WatermarkMode;
  anchor: WatermarkAnchor;
  size: number;
  opacity: number;
  angle: number;
  margin: number;
  density: number;
};

export type WatermarkSceneConfig = WatermarkStyle & {
  enabled: boolean;
  stampAttachmentId?: string | null;
  stampSha256?: string | null;
  stampUrl?: string | null;
};

export type WatermarkPreset = {
  id: string;
  name: string;
  config: WatermarkStyle;
};

export type WatermarkConfig = {
  album: WatermarkSceneConfig;
  shot: WatermarkSceneConfig;
  singleCoverUsesShot: boolean;
  episodeCoverPolicy: EpisodeCoverPolicy;
  presets: WatermarkPreset[];
};

export type WatermarkSettingsResponse = {
  revision: number;
  config: WatermarkConfig;
};

export const WATERMARK_COLORS = [
  {name: '纯白', hex: '#ffffff'},
  {name: '樱花粉', hex: '#ff9ec2'},
  {name: '流光金', hex: '#f5c16c'},
  {name: '冰川青', hex: '#67e8f9'},
  {name: '暗黑', hex: '#111827'},
] as const;

export const WATERMARK_FONTS: {id: WatermarkFont; name: string}[] = [
  {id: 'serif', name: '高级杂志宋体'},
  {id: 'heavy', name: '粗黑潮流无衬线'},
  {id: 'italic', name: '潮酷斜体'},
  {id: 'brush', name: '国风行楷'},
];

export const WATERMARK_MODES: {id: WatermarkMode; name: string}[] = [
  {id: 'corner', name: '角标 / 九宫格'},
  {id: 'banner', name: '居中大横幅'},
  {id: 'tile', name: '斜排满屏平铺'},
  {id: 'dual', name: '对角双水印'},
];

export const WATERMARK_ANCHORS: {id: WatermarkAnchor; label: string}[] = [
  {id: 'tl', label: '左上'}, {id: 'tc', label: '上中'}, {id: 'tr', label: '右上'},
  {id: 'ml', label: '左中'}, {id: 'mc', label: '正中'}, {id: 'mr', label: '右中'},
  {id: 'bl', label: '左下'}, {id: 'bc', label: '下中'}, {id: 'br', label: '右下'},
];

export const BUILTIN_WATERMARK_PRESETS: WatermarkPreset[] = [
  {
    id: 'builtin-wm-corner',
    name: '右下角精致水印',
    config: {
      kind: 'text', text: 'WWW.BIELAOZAI.TV', font: 'serif', color: '#ffffff', stroke: true,
      mode: 'corner', anchor: 'br', size: 26, opacity: 58, angle: 0, margin: 4, density: 3,
    },
  },
  {
    id: 'builtin-wm-banner',
    name: '居中杂志横幅',
    config: {
      kind: 'text', text: 'WWW.BIELAOZAI.TV', font: 'serif', color: '#ffffff', stroke: true,
      mode: 'banner', anchor: 'mc', size: 72, opacity: 36, angle: 0, margin: 4, density: 3,
    },
  },
  {
    id: 'builtin-wm-tile',
    name: '轻薄斜排防盗墙',
    config: {
      kind: 'text', text: 'BIELAOZAI.TV', font: 'heavy', color: '#ffffff', stroke: false,
      mode: 'tile', anchor: 'mc', size: 24, opacity: 22, angle: -24, margin: 6, density: 3,
    },
  },
  {
    id: 'builtin-wm-dual',
    name: '左上+右下双角标',
    config: {
      kind: 'text', text: '@bielaozai.tv', font: 'italic', color: '#ff9ec2', stroke: true,
      mode: 'dual', anchor: 'br', size: 22, opacity: 65, angle: 0, margin: 4, density: 3,
    },
  },
];

export function defaultWatermarkConfig(): WatermarkConfig {
  return {
    album: {enabled: false, ...BUILTIN_WATERMARK_PRESETS[0].config},
    shot: {enabled: false, ...BUILTIN_WATERMARK_PRESETS[1].config},
    singleCoverUsesShot: true,
    episodeCoverPolicy: 'collection',
    presets: [],
  };
}

export function extractStyle(scene: WatermarkSceneConfig): WatermarkStyle {
  return {
    kind: scene.kind,
    text: scene.text,
    font: scene.font,
    color: scene.color,
    stroke: scene.stroke,
    mode: scene.mode,
    anchor: scene.anchor,
    size: scene.size,
    opacity: scene.opacity,
    angle: scene.angle,
    margin: scene.margin,
    density: scene.density,
  };
}

function stampFont(kind: WatermarkFont, px: number): string {
  if (kind === 'serif') return `700 ${px}px "STZhongsong","Songti SC","Source Han Serif SC","Noto Serif SC","SimSun",Georgia,serif`;
  if (kind === 'italic') return `italic 900 ${px}px "Smiley Sans","Microsoft YaHei UI","PingFang SC","Noto Sans SC",sans-serif`;
  if (kind === 'brush') return `700 ${px}px "STXingkai","Kaiti SC","KaiTi","STKaiti",serif`;
  return `900 ${px}px "Microsoft YaHei UI","PingFang SC","Source Han Sans SC","Noto Sans SC",sans-serif`;
}

/** Bake the current text or Logo watermark into a crisp transparent PNG canvas. */
export function bakeWatermarkStamp(scene: WatermarkStyle, logoImg: HTMLImageElement | null): HTMLCanvasElement {
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  if (!ctx) return canvas;

  if (scene.kind === 'logo') {
    if (logoImg && logoImg.naturalWidth > 0 && logoImg.naturalHeight > 0) {
      const maxW = 900;
      const scale = Math.min(1, maxW / logoImg.naturalWidth);
      canvas.width = Math.max(40, Math.round(logoImg.naturalWidth * scale));
      canvas.height = Math.max(24, Math.round(logoImg.naturalHeight * scale));
      ctx.drawImage(logoImg, 0, 0, canvas.width, canvas.height);
      return canvas;
    }
    canvas.width = 560;
    canvas.height = 128;
    ctx.fillStyle = scene.color;
    ctx.strokeStyle = 'rgba(0,0,0,0.45)';
    ctx.lineWidth = 4;
    ctx.beginPath();
    ctx.roundRect(12, 16, 96, 96, 22);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = '#111827';
    ctx.font = '900 44px "Microsoft YaHei UI",sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('LOGO', 60, 66);
    ctx.font = stampFont('serif', 48);
    ctx.textAlign = 'left';
    if (scene.stroke) ctx.strokeText('请上传透明 Logo', 128, 66);
    ctx.fillStyle = scene.color;
    ctx.fillText('请上传透明 Logo', 128, 66);
    return canvas;
  }

  const text = scene.text.trim() || 'BIELAOZAI.TV';
  const fontSize = 96;
  ctx.font = stampFont(scene.font, fontSize);
  const tw = Math.ceil(ctx.measureText(text).width);
  const pad = 28;
  canvas.width = Math.max(120, Math.min(2400, tw + pad * 2));
  canvas.height = Math.ceil(fontSize * 1.45 + pad * 2);
  ctx.font = stampFont(scene.font, fontSize);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.lineJoin = 'round';
  const maxW = canvas.width - pad * 2;
  if (scene.stroke) {
    ctx.shadowColor = 'rgba(0,0,0,0.55)';
    ctx.shadowBlur = 14;
    ctx.shadowOffsetY = 4;
    ctx.strokeStyle = scene.color.toLowerCase() === '#111827' ? 'rgba(255,255,255,0.72)' : 'rgba(0,0,0,0.58)';
    ctx.lineWidth = 8;
    ctx.strokeText(text, canvas.width / 2, canvas.height / 2, maxW);
  }
  ctx.fillStyle = scene.color;
  ctx.fillText(text, canvas.width / 2, canvas.height / 2, maxW);
  return canvas;
}

function drawStampCentered(
  ctx: CanvasRenderingContext2D,
  stamp: HTMLCanvasElement,
  cx: number,
  cy: number,
  targetW: number,
  targetH: number,
  angleDeg: number,
  alpha: number,
) {
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.translate(cx, cy);
  ctx.rotate((angleDeg * Math.PI) / 180);
  ctx.drawImage(stamp, -targetW / 2, -targetH / 2, targetW, targetH);
  ctx.restore();
}

/** Render a live watermark preview using the exact same placement math as the backend FFmpeg filter. */
export function renderWatermarkPreview(
  canvas: HTMLCanvasElement,
  source: HTMLImageElement | HTMLCanvasElement,
  scene: WatermarkSceneConfig,
  stamp: HTMLCanvasElement,
) {
  const srcW = source instanceof HTMLImageElement ? source.naturalWidth : source.width;
  const srcH = source instanceof HTMLImageElement ? source.naturalHeight : source.height;
  if (!srcW || !srcH || !stamp.width || !stamp.height) return;

  const maxDim = 960;
  const sc = Math.min(1, maxDim / Math.max(srcW, srcH));
  const W = Math.round(srcW * sc);
  const H = Math.round(srcH * sc);
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.drawImage(source, 0, 0, W, H);
  if (!scene.enabled) return;

  const alpha = Math.max(0.05, Math.min(1, scene.opacity / 100));
  const marginX = Math.round(W * (scene.margin / 100));
  const marginY = Math.round(H * (scene.margin / 100));
  const baseSpan = Math.min(W, Math.max(Math.min(W, H) * 1.35, W * 0.72));

  let targetW = scene.mode === 'banner'
    ? Math.max(24, Math.round(W * Math.min(0.94, Math.max(0.35, scene.size / 100))))
    : Math.max(24, Math.round(Math.min(W * 0.94, baseSpan * (scene.size / 100))));

  const rad = (scene.angle * Math.PI) / 180;
  const rotBox = (w: number, h: number) => ({
    rw: Math.abs(Math.cos(rad)) * w + Math.abs(Math.sin(rad)) * h,
    rh: Math.abs(Math.sin(rad)) * w + Math.abs(Math.cos(rad)) * h,
  });

  if (scene.mode === 'banner') {
    const targetH = Math.max(8, Math.round(targetW * (stamp.height / stamp.width)));
    drawStampCentered(ctx, stamp, W / 2, H / 2, targetW, targetH, scene.angle, alpha);
    return;
  }

  if (scene.mode === 'corner') {
    const targetH = Math.max(8, Math.round(targetW * (stamp.height / stamp.width)));
    const {rw, rh} = rotBox(targetW, targetH);
    const vy = scene.anchor[0], hx = scene.anchor[1];
    const cx = hx === 'l' ? marginX + rw / 2 : hx === 'r' ? W - marginX - rw / 2 : W / 2;
    const cy = vy === 't' ? marginY + rh / 2 : vy === 'b' ? H - marginY - rh / 2 : H / 2;
    drawStampCentered(ctx, stamp, cx, cy, targetW, targetH, scene.angle, alpha);
    return;
  }

  if (scene.mode === 'dual') {
    const targetH = Math.max(8, Math.round(targetW * (stamp.height / stamp.width)));
    const {rw, rh} = rotBox(targetW, targetH);
    drawStampCentered(ctx, stamp, marginX + rw / 2, marginY + rh / 2, targetW, targetH, scene.angle, alpha);
    drawStampCentered(ctx, stamp, W - marginX - rw / 2, H - marginY - rh / 2, targetW, targetH, scene.angle, alpha);
    return;
  }

  const cols = Math.max(2, Math.min(5, Math.round(scene.density)));
  const rows = Math.max(2, Math.min(8, Math.round(cols * (H / W))));
  const stepX = W / cols;
  const stepY = H / rows;
  targetW = Math.max(24, Math.round(Math.min(stepX * 0.88, targetW)));
  const targetH = Math.max(8, Math.round(targetW * (stamp.height / stamp.width)));
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const offsetX = r % 2 === 1 ? stepX * 0.35 : 0;
      const cx = (c + 0.5) * stepX + offsetX - (offsetX && c === cols - 1 ? stepX * 0.5 : 0);
      const cy = (r + 0.5) * stepY;
      drawStampCentered(ctx, stamp, cx, cy, targetW, targetH, scene.angle, alpha);
    }
  }
}

/** Generate a clean built-in contrast test canvas (bright + dark areas) for instant preview. */
export function createSamplePreviewCanvas(landscape: boolean): HTMLCanvasElement {
  const c = document.createElement('canvas');
  c.width = landscape ? 960 : 540;
  c.height = landscape ? 540 : 960;
  const ctx = c.getContext('2d');
  if (!ctx) return c;
  const W = c.width, H = c.height;
  const grad = ctx.createLinearGradient(0, 0, W, H);
  grad.addColorStop(0, '#f3d5e5');
  grad.addColorStop(0.45, '#596380');
  grad.addColorStop(1, '#141720');
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, W, H);

  // Subtle geometric contrast cards to test readability over both bright and dark regions.
  ctx.fillStyle = 'rgba(255,255,255,0.22)';
  ctx.beginPath();
  ctx.arc(W * 0.28, H * 0.30, Math.min(W, H) * 0.26, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = 'rgba(12,15,24,0.42)';
  ctx.beginPath();
  ctx.roundRect(W * 0.48, H * 0.48, W * 0.44, H * 0.42, 22);
  ctx.fill();
  ctx.fillStyle = 'rgba(255,255,255,0.52)';
  ctx.font = '600 18px "Microsoft YaHei UI","PingFang SC",sans-serif';
  ctx.textAlign = 'left';
  ctx.fillText(landscape ? '默认横屏示例图（可 Ctrl+V 贴实图对比）' : '默认竖屏示例图（可贴实图）', 22, 34);
  return c;
}

async function apiDetail(res: Response): Promise<string> {
  const body = await res.json().catch(() => null);
  return typeof body?.detail === 'string' ? body.detail : `请求失败（HTTP ${res.status}）`;
}

export async function readWatermarkSettings(): Promise<WatermarkSettingsResponse> {
  const res = await fetch('/api/watermark/settings', {cache: 'no-store'});
  if (!res.ok) throw Error(await apiDetail(res));
  const data = (await res.json()) as WatermarkSettingsResponse;
  return {
    revision: data.revision,
    config: {
      ...defaultWatermarkConfig(),
      ...data.config,
      episodeCoverPolicy: data.config?.episodeCoverPolicy === 'first_shot' ? 'first_shot' : 'collection',
    },
  };
}

export async function saveWatermarkSettings(payload: {
  baseRevision: number;
  config: WatermarkConfig;
  albumStampPngBase64?: string;
  shotStampPngBase64?: string;
}): Promise<WatermarkSettingsResponse> {
  const res = await fetch('/api/watermark/settings', {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw Error(await apiDetail(res));
  return res.json();
}
