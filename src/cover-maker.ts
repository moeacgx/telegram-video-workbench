// Pure cover-maker engine: template variables, preset persistence, layout solvers, and Canvas rendering.
// Keep this module free of React/Vite-only imports so Node can import it directly for unit tests.

export type CoverLayoutId = 'comic-hero' | 'polaroid' | 'auto' | 'diagonal';
export type CoverRatioId = '16:9' | '3:4' | '4:3';
export type CoverTextStyleId = 'stroke' | 'magazine' | 'cinema' | 'glass' | 'none';
export type CoverFontId = 'heavy' | 'italic' | 'serif' | 'brush' | 'cinema';

export type CoverConfig = {
  layout: CoverLayoutId;
  ratio: CoverRatioId;
  style: CoverTextStyleId;
  font: CoverFontId;
  mainTitle: string;
  subTitle: string;
  topLeft: string;
  topRight: string;
  watermark: string;
  watermarkOnTop: boolean;
  watermarkFont: CoverFontId;
  watermarkColor: string;
  watermarkStroke: boolean;
  watermarkSize: number;
  watermarkOpacity: number;
  watermarkY: number;
  watermarkAngle: number;
  accent: string;
  gap: number;
  radius: number;
  scrim: number;
  sizeScale: number;
};

export type CoverPreset = {
  id: string;
  name: string;
  builtin?: boolean;
  config: CoverConfig;
};

export type CoverPresetStore = {
  defaultPresetId: string;
  autoCoverByDefault: boolean;
  customPresets: CoverPreset[];
};

export type CoverVariables = {
  标题: string;
  博主: string;
  时长: string;
  分钟: string;
  集数: string;
  总集数: string;
  服装: string;
  玩法: string;
  姿势: string;
  年月: string;
  分类: string;
  标签: string;
  类型: string;
};

export type CoverVariableKey = keyof CoverVariables;

export type CoverVariableMeta = {
  key: CoverVariableKey;
  token: `{${CoverVariableKey}}`;
  label: string;
  hint: string;
};

export const COVER_VARIABLES: CoverVariableMeta[] = [
  {key: '标题', token: '{标题}', label: '完整标题', hint: '当前作品或合集的完整标题'},
  {key: '博主', token: '{博主}', label: '博主', hint: '已选主演或从标题识别的博主名'},
  {key: '时长', token: '{时长}', label: '总时长', hint: '合集总时长或单集时长（如 46分钟）'},
  {key: '分钟', token: '{分钟}', label: '分钟数', hint: '仅总分钟数字（如 46）'},
  {key: '集数', token: '{集数}', label: '集数', hint: '多集合集显示如 17集，单集自动省略'},
  {key: '总集数', token: '{总集数}', label: '总集数', hint: '纯集数数字（单集为 1，合集如 17）'},
  {key: '服装', token: '{服装}', label: '服装', hint: '已选服装标签'},
  {key: '姿势', token: '{姿势}', label: '姿势/玩法', hint: '已选玩法或姿势标签'},
  {key: '年月', token: '{年月}', label: '年月', hint: '识别出的纯年月（如 24年10月 或 2024年10月）'},
  {key: '分类', token: '{分类}', label: '分类', hint: '已选站点分类'},
  {key: '标签', token: '{标签}', label: '标签', hint: '已选站点标签'},
  {key: '类型', token: '{类型}', label: '作品类型', hint: '合集显示「合集」，单集显示「单集」'},
];

export const MAX_DIAGONAL_SHOTS = 8;

export const COVER_LAYOUTS: {id: CoverLayoutId; name: string; maxShots: number}[] = [
  {id: 'comic-hero', name: '漫拼 C 位主图', maxShots: 13},
  {id: 'polaroid', name: '暗夜拍立得叠层', maxShots: 5},
  {id: 'auto', name: '智能横竖无裁切', maxShots: 6},
  {id: 'diagonal', name: '斜切动感分屏', maxShots: MAX_DIAGONAL_SHOTS},
];

export const COVER_RATIOS: {id: CoverRatioId; name: string; w: number; h: number}[] = [
  {id: '16:9', name: '16:9 横版', w: 1280, h: 720},
  {id: '3:4', name: '3:4 竖版', w: 960, h: 1280},
  {id: '4:3', name: '4:3 经典', w: 1200, h: 900},
];

export const COVER_TEXT_STYLES: {id: CoverTextStyleId; name: string}[] = [
  {id: 'stroke', name: '渐变描边大字'},
  {id: 'magazine', name: '杂志底部渐变'},
  {id: 'cinema', name: '居中电影海报'},
  {id: 'glass', name: '左下磨砂卡片'},
  {id: 'none', name: '无文字纯拼图'},
];

export const COVER_FONTS: {id: CoverFontId; name: string}[] = [
  {id: 'heavy', name: '粗黑潮流风'},
  {id: 'italic', name: '潮酷斜体风'},
  {id: 'serif', name: '高级杂志宋体'},
  {id: 'brush', name: '国风行楷体'},
  {id: 'cinema', name: '电影纤细宽距'},
];

export const COVER_COLORS = [
  {name: '樱花粉', hex: '#ff8fb8', bg1: '#f8a5c2', bg2: '#f3c6db'},
  {name: '流光金', hex: '#f5c16c', bg1: '#2d2318', bg2: '#5c4123'},
  {name: '冰川青', hex: '#5ee7df', bg1: '#152d3a', bg2: '#2d6a7a'},
  {name: '绯红', hex: '#ff5d7e', bg1: '#3a1120', bg2: '#8a2346'},
  {name: '纯白', hex: '#ffffff', bg1: '#181b24', bg2: '#2c3242'},
] as const;

export const COVER_WATERMARK_COLORS = [
  {name: '纯白', hex: '#ffffff'},
  {name: '樱花粉', hex: '#ff8fb8'},
  {name: '流光金', hex: '#f5c16c'},
  {name: '冰川青', hex: '#5ee7df'},
  {name: '暗黑', hex: '#111827'},
] as const;

const DEFAULT_WATERMARK_STYLE = {
  watermarkFont: 'serif' as CoverFontId,
  watermarkColor: '#ffffff',
  watermarkStroke: true,
  watermarkSize: 100,
  watermarkOpacity: 42,
  watermarkY: 48,
  watermarkAngle: 0,
};

export const MAX_COVER_SHOTS = 13;
export const COVER_PRESET_STORAGE_KEY = 'winter-workbench-v1:cover-presets:v1';

export const BUILTIN_COVER_PRESETS: CoverPreset[] = [
  {
    id: 'builtin-comic-hero',
    name: '漫拼 C 位主图（樱花粉）',
    builtin: true,
    config: {
      layout: 'comic-hero',
      ratio: '16:9',
      style: 'stroke',
      font: 'heavy',
      mainTitle: '{博主} · {时长}',
      subTitle: '{服装} · {姿势}',
      topLeft: '{类型}',
      topRight: '{时长} · {集数}',
      watermark: 'WWW.BIELAOZAI.TV',
      watermarkOnTop: true,
      ...DEFAULT_WATERMARK_STYLE,
      accent: '#ff8fb8',
      gap: 10,
      radius: 12,
      scrim: 62,
      sizeScale: 100,
    },
  },
  {
    id: 'builtin-polaroid-gold',
    name: '暗夜拍立得 + 流光金',
    builtin: true,
    config: {
      layout: 'polaroid',
      ratio: '16:9',
      style: 'stroke',
      font: 'heavy',
      mainTitle: '{标题}',
      subTitle: '{服装} · {姿势}',
      topLeft: '{类型}',
      topRight: '{时长} · {集数}',
      watermark: '',
      watermarkOnTop: true,
      ...DEFAULT_WATERMARK_STYLE,
      accent: '#f5c16c',
      gap: 10,
      radius: 12,
      scrim: 64,
      sizeScale: 100,
    },
  },
  {
    id: 'builtin-auto-clean',
    name: '智能无裁切拼图',
    builtin: true,
    config: {
      layout: 'auto',
      ratio: '16:9',
      style: 'magazine',
      font: 'heavy',
      mainTitle: '{标题}',
      subTitle: '{服装} · {姿势}',
      topLeft: '{类型}',
      topRight: '{时长} · {集数}',
      watermark: '',
      watermarkOnTop: true,
      ...DEFAULT_WATERMARK_STYLE,
      accent: '#5ee7df',
      gap: 8,
      radius: 10,
      scrim: 68,
      sizeScale: 100,
    },
  },
];

export type CoverVariableSource = {
  title: string;
  author: string;
  month: string;
  date?: string;
  durationText: string;
  episodeCount: number;
  single: boolean;
  people: string[];
  outfits: string[];
  playstyles: string[];
  categories: string[];
  tags: string[];
};

export function buildCoverVariables(source: CoverVariableSource): CoverVariables {
  const duration = source.durationText.trim();
  const minutesMatch = duration.match(/(\d+)/);
  const minutes = minutesMatch ? minutesMatch[1] : '';
  const epCount = Math.max(1, Math.floor(source.episodeCount || 1));
  const author = source.people.filter(Boolean).join('、') || source.author.trim();
  const outfits = source.outfits.filter(Boolean).join('、');
  const playstyles = source.playstyles.filter(Boolean).join('、');
  let month = source.month.trim().replace(/作品$/u, '').trim();
  if (!month && source.date) {
    const m = /^(\d{4})-(\d{2})/.exec(source.date.trim());
    if (m) month = `${m[1]}年${Number(m[2])}月`;
  }
  return {
    标题: source.title.trim(),
    博主: author,
    时长: duration,
    分钟: minutes,
    集数: !source.single && epCount > 1 ? `${epCount}集` : '',
    总集数: String(epCount),
    服装: outfits,
    玩法: playstyles,
    姿势: playstyles,
    年月: month,
    分类: source.categories.filter(Boolean).join('、'),
    标签: source.tags.filter(Boolean).join('、'),
    类型: source.single ? '单集' : '合集',
  };
}

const TOKEN_RE = /\{([^}]+)\}/g;
const SEP_CLASS = '[·•|｜/／、—–\\-]';
const EDGE_SEP_RE = new RegExp(`^(?:\\s*${SEP_CLASS}+\\s*)+|(?:\\s*${SEP_CLASS}+\\s*)+$`, 'gu');
const DOUBLE_SEP_RE = new RegExp(`\\s*(${SEP_CLASS})\\s*(?:${SEP_CLASS}\\s*)+`, 'gu');

/**
 * Resolve `{变量}` tokens in a cover text template.
 * Only cleans up dangling/duplicate separators when an empty token was actually substituted,
 * preserving user-authored literal strings untouched.
 */
export function resolveCoverTemplate(template: string, vars: CoverVariables): string {
  if (!template) return '';
  let hadEmptyVar = false;
  let replaced = template.replace(TOKEN_RE, (full, rawKey: string) => {
    const key = rawKey.trim() as CoverVariableKey;
    if (!Object.prototype.hasOwnProperty.call(vars, key)) return full;
    const val = vars[key];
    if (!val) hadEmptyVar = true;
    return val;
  });
  if (hadEmptyVar) {
    replaced = replaced
      .replace(DOUBLE_SEP_RE, ' $1 ')
      .replace(EDGE_SEP_RE, '')
      .replace(/\s{2,}/g, ' ')
      .trim();
  }
  return replaced.trim();
}

function clamp(n: number, min: number, max: number, fallback: number): number {
  return Number.isFinite(n) ? Math.min(max, Math.max(min, Math.round(n))) : fallback;
}

export function normalizeCoverConfig(raw: Partial<CoverConfig> | null | undefined): CoverConfig {
  const base = BUILTIN_COVER_PRESETS[0].config;
  if (!raw || typeof raw !== 'object') return {...base};
  const layout = COVER_LAYOUTS.some(item => item.id === raw.layout) ? raw.layout! : base.layout;
  const ratio = COVER_RATIOS.some(item => item.id === raw.ratio) ? raw.ratio! : base.ratio;
  const style = COVER_TEXT_STYLES.some(item => item.id === raw.style) ? raw.style! : base.style;
  const font = COVER_FONTS.some(item => item.id === raw.font) ? raw.font! : base.font;
  const accent = typeof raw.accent === 'string' && /^#[0-9a-f]{6}$/i.test(raw.accent) ? raw.accent : base.accent;
  const watermarkFont = COVER_FONTS.some(item => item.id === raw.watermarkFont) ? raw.watermarkFont! : base.watermarkFont;
  const watermarkColor = typeof raw.watermarkColor === 'string' && /^#[0-9a-f]{6}$/i.test(raw.watermarkColor) ? raw.watermarkColor : base.watermarkColor;
  const str = (value: unknown, fallback: string) => typeof value === 'string' ? value.slice(0, 160) : fallback;
  return {
    layout,
    ratio,
    style,
    font,
    mainTitle: str(raw.mainTitle, base.mainTitle),
    subTitle: str(raw.subTitle, base.subTitle),
    topLeft: str(raw.topLeft, base.topLeft),
    topRight: str(raw.topRight, base.topRight),
    watermark: str(raw.watermark, base.watermark),
    watermarkOnTop: typeof raw.watermarkOnTop === 'boolean' ? raw.watermarkOnTop : base.watermarkOnTop,
    watermarkFont,
    watermarkColor,
    watermarkStroke: typeof raw.watermarkStroke === 'boolean' ? raw.watermarkStroke : base.watermarkStroke,
    watermarkSize: clamp(Number(raw.watermarkSize ?? base.watermarkSize), 35, 150, base.watermarkSize),
    watermarkOpacity: clamp(Number(raw.watermarkOpacity ?? base.watermarkOpacity), 10, 100, base.watermarkOpacity),
    watermarkY: clamp(Number(raw.watermarkY ?? base.watermarkY), 15, 85, base.watermarkY),
    watermarkAngle: clamp(Number(raw.watermarkAngle ?? base.watermarkAngle), -30, 30, base.watermarkAngle),
    accent,
    gap: clamp(Number(raw.gap ?? base.gap), 0, 28, base.gap),
    radius: clamp(Number(raw.radius ?? base.radius), 0, 28, base.radius),
    scrim: clamp(Number(raw.scrim ?? base.scrim), 0, 95, base.scrim),
    sizeScale: clamp(Number(raw.sizeScale ?? base.sizeScale), 65, 140, base.sizeScale),
  };
}

export type StorageLike = Pick<Storage, 'getItem' | 'setItem'>;

function defaultStorage(): StorageLike | null {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null;
  } catch {
    return null;
  }
}

export function allCoverPresets(store: CoverPresetStore): CoverPreset[] {
  return [...BUILTIN_COVER_PRESETS, ...store.customPresets];
}

export function loadCoverPresetStore(storage: StorageLike | null = defaultStorage()): CoverPresetStore {
  const fallback: CoverPresetStore = {
    defaultPresetId: BUILTIN_COVER_PRESETS[0].id,
    autoCoverByDefault: true,
    customPresets: [],
  };
  if (!storage) return fallback;
  try {
    const parsed = JSON.parse(storage.getItem(COVER_PRESET_STORAGE_KEY) || 'null');
    if (!parsed || typeof parsed !== 'object') return fallback;
    const customPresets: CoverPreset[] = Array.isArray(parsed.customPresets)
      ? parsed.customPresets
          .filter((item: unknown): item is CoverPreset =>
            !!item && typeof item === 'object'
            && typeof (item as CoverPreset).id === 'string'
            && typeof (item as CoverPreset).name === 'string'
            && !!(item as CoverPreset).name.trim())
          .slice(0, 30)
          .map((item: CoverPreset) => ({
            id: item.id,
            name: item.name.trim().slice(0, 40),
            config: normalizeCoverConfig(item.config),
          }))
      : [];
    const allIds = new Set([...BUILTIN_COVER_PRESETS.map(p => p.id), ...customPresets.map(p => p.id)]);
    const defaultPresetId = typeof parsed.defaultPresetId === 'string' && allIds.has(parsed.defaultPresetId)
      ? parsed.defaultPresetId
      : BUILTIN_COVER_PRESETS[0].id;
    const autoCoverByDefault = typeof parsed.autoCoverByDefault === 'boolean' ? parsed.autoCoverByDefault : true;
    return {defaultPresetId, autoCoverByDefault, customPresets};
  } catch {
    return fallback;
  }
}

export function persistCoverPresetStore(store: CoverPresetStore, storage: StorageLike | null = defaultStorage()): void {
  if (!storage) return;
  try {
    storage.setItem(COVER_PRESET_STORAGE_KEY, JSON.stringify(store));
  } catch {
    // Ignore quota errors in restricted private browsing modes.
  }
}

export function saveCoverPreset(
  store: CoverPresetStore,
  name: string,
  config: CoverConfig,
  storage: StorageLike | null = defaultStorage(),
): {store: CoverPresetStore; preset: CoverPreset; updated: boolean} {
  const cleanName = name.trim().slice(0, 40);
  if (!cleanName) throw Error('请输入预设名称');
  const normalized = normalizeCoverConfig(config);
  const existing = store.customPresets.find(p => p.name === cleanName);
  const preset: CoverPreset = existing
    ? {...existing, config: normalized}
    : {id: `custom-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, name: cleanName, config: normalized};
  const customPresets = existing
    ? store.customPresets.map(p => p.id === existing.id ? preset : p)
    : [...store.customPresets, preset].slice(-30);
  const next: CoverPresetStore = {...store, customPresets};
  persistCoverPresetStore(next, storage);
  return {store: next, preset, updated: !!existing};
}

export function deleteCoverPreset(
  store: CoverPresetStore,
  presetId: string,
  storage: StorageLike | null = defaultStorage(),
): CoverPresetStore {
  const customPresets = store.customPresets.filter(p => p.id !== presetId);
  const defaultPresetId = store.defaultPresetId === presetId ? BUILTIN_COVER_PRESETS[0].id : store.defaultPresetId;
  const next: CoverPresetStore = {...store, defaultPresetId, customPresets};
  persistCoverPresetStore(next, storage);
  return next;
}

export function setDefaultCoverPreset(
  store: CoverPresetStore,
  presetId: string,
  storage: StorageLike | null = defaultStorage(),
): CoverPresetStore {
  const exists = allCoverPresets(store).some(p => p.id === presetId);
  if (!exists) return store;
  const next: CoverPresetStore = {...store, defaultPresetId: presetId};
  persistCoverPresetStore(next, storage);
  return next;
}

export function setAutoCoverByDefault(
  store: CoverPresetStore,
  enabled: boolean,
  storage: StorageLike | null = defaultStorage(),
): CoverPresetStore {
  const next: CoverPresetStore = {...store, autoCoverByDefault: enabled};
  persistCoverPresetStore(next, storage);
  return next;
}

/* ==================== Layout Solvers ==================== */

export type Rect = {x: number; y: number; w: number; h: number};
export type LayoutShot = {
  id: string;
  ratio: number;
  portrait: boolean;
  focusX?: number;
  focusY?: number;
};

export type RenderShot = LayoutShot & {
  name: string;
  img: HTMLImageElement;
};

export function buildComicRowPlan(bgCount: number, isPortraitCanvas: boolean): number[] {
  const m = Math.max(4, Math.min(12, Math.floor(bgCount)));
  if (isPortraitCanvas) {
    const map: Record<number, number[]> = {
      4: [2, 2],
      5: [2, 3],
      6: [2, 2, 2],
      7: [2, 3, 2],
      8: [3, 2, 3],
      9: [3, 3, 3],
      10: [3, 4, 3],
      11: [3, 4, 4],
      12: [3, 3, 3, 3],
    };
    return map[m] ?? [3, 3, 3, 3];
  }
  const map: Record<number, number[]> = {
    4: [2, 2],
    5: [3, 2],
    6: [3, 3],
    7: [4, 3],
    8: [4, 4],
    9: [3, 3, 3],
    10: [4, 3, 3],
    11: [4, 4, 3],
    12: [4, 4, 4],
  };
  return map[m] ?? [4, 4, 4];
}

export function buildSmartCandidates(n: number, W: number, H: number, gap: number): {name: string; rects: Rect[]; backdrop: boolean}[] {
  const pad = gap;
  const iw = W - pad * 2;
  const ih = H - pad * 2;
  const rect = (x: number, y: number, w: number, h: number): Rect => ({
    x: Math.round(x),
    y: Math.round(y),
    w: Math.round(w),
    h: Math.round(h),
  });
  const cands: {name: string; rects: Rect[]; backdrop: boolean}[] = [];
  const add = (name: string, rects: Rect[], backdrop = false) => cands.push({name, rects, backdrop});

  if (n <= 1) {
    add('全幅满屏', [rect(pad, pad, iw, ih)]);
    if (W > H) {
      const cw = Math.round(ih * 0.62);
      add('虚化底图 + 居中竖图', [rect((W - cw) / 2, pad + 16, cw, ih - 32)], true);
    }
    return cands;
  }
  if (n === 2) {
    const hw = (iw - gap) / 2, hh = (ih - gap) / 2;
    add('左右双拼', [rect(pad, pad, hw, ih), rect(pad + hw + gap, pad, hw, ih)]);
    add('上下双拼', [rect(pad, pad, iw, hh), rect(pad, pad + hh + gap, iw, hh)]);
    const wA = (iw - gap) * 0.38, wB = iw - gap - wA;
    add('左竖 + 右横双拼', [rect(pad, pad, wA, ih), rect(pad + wA + gap, pad, wB, ih)]);
    return cands;
  }
  if (n === 3) {
    const w3 = (iw - gap * 2) / 3, hh = (ih - gap) / 2;
    const lw1 = (iw - gap) * 0.40, rw1 = iw - gap - lw1;
    add('三联竖切电影感', [0, 1, 2].map(i => rect(pad + i * (w3 + gap), pad, w3, ih)));
    add('左竖 + 右双横', [rect(pad, pad, lw1, ih), rect(pad + lw1 + gap, pad, rw1, hh), rect(pad + lw1 + gap, pad + hh + gap, rw1, hh)]);
    const lw2 = (iw - gap * 2) * 0.54, rw2 = (iw - gap * 2 - lw2) / 2;
    add('左横 + 右双竖', [rect(pad, pad, lw2, ih), rect(pad + lw2 + gap, pad, rw2, ih), rect(pad + lw2 + gap + rw2 + gap, pad, rw2, ih)]);
    const th = (ih - gap) * 0.58, bh = ih - gap - th, hw = (iw - gap) / 2;
    add('上大横 + 下双横', [rect(pad, pad, iw, th), rect(pad, pad + th + gap, hw, bh), rect(pad + hw + gap, pad + th + gap, hw, bh)]);
    return cands;
  }
  if (n === 4) {
    const hw = (iw - gap) / 2, hh = (ih - gap) / 2, w4 = (iw - gap * 3) / 4;
    add('2×2 四宫格', [
      rect(pad, pad, hw, hh), rect(pad + hw + gap, pad, hw, hh),
      rect(pad, pad + hh + gap, hw, hh), rect(pad + hw + gap, pad + hh + gap, hw, hh),
    ]);
    add('四联竖切画廊', [0, 1, 2, 3].map(i => rect(pad + i * (w4 + gap), pad, w4, ih)));
    const sw = (iw - gap * 2) * 0.27, mw = iw - gap * 2 - sw * 2;
    add('双竖夹双横混排', [
      rect(pad, pad, sw, ih),
      rect(pad + sw + gap, pad, mw, hh),
      rect(pad + sw + gap, pad + hh + gap, mw, hh),
      rect(pad + sw + gap + mw + gap, pad, sw, ih),
    ]);
    return cands;
  }
  if (n === 5) {
    const hh = (ih - gap) / 2, w5 = (iw - gap * 4) / 5;
    add('五联竖切画廊', [0, 1, 2, 3, 4].map(i => rect(pad + i * (w5 + gap), pad, w5, ih)));
    const topW = (iw - gap) / 2, botW = (iw - gap * 2) / 3, th = (ih - gap) * 0.56, bh = ih - gap - th;
    add('上双横 + 下三横', [
      rect(pad, pad, topW, th), rect(pad + topW + gap, pad, topW, th),
      rect(pad, pad + th + gap, botW, bh), rect(pad + botW + gap, pad + th + gap, botW, bh), rect(pad + (botW + gap) * 2, pad + th + gap, botW, bh),
    ]);
    const pw = (iw - gap * 3) * 0.21, mw = iw - gap * 3 - pw * 3;
    add('三竖两横黄金混排', [
      rect(pad, pad, pw, ih),
      rect(pad + pw + gap, pad, pw, ih),
      rect(pad + (pw + gap) * 2, pad, mw, hh),
      rect(pad + (pw + gap) * 2, pad + hh + gap, mw, hh),
      rect(pad + (pw + gap) * 2 + mw + gap, pad, pw, ih),
    ]);
    return cands;
  }
  const hh = (ih - gap) / 2, w3 = (iw - gap * 2) / 3;
  add('3×2 六宫格', [
    ...[0, 1, 2].map(i => rect(pad + i * (w3 + gap), pad, w3, hh)),
    ...[0, 1, 2].map(i => rect(pad + i * (w3 + gap), pad + hh + gap, w3, hh)),
  ]);
  return cands;
}

export function solveSmartLayout<T extends LayoutShot>(chosen: T[], W: number, H: number, gap: number) {
  const list = chosen.slice(0, 6);
  const cands = buildSmartCandidates(list.length, W, H, gap);
  let best: {name: string; backdrop: boolean; pairs: {slot: Rect; shot: T}[]; avgRetained: number; score: number} | null = null;
  for (const cand of cands) {
    const slots = cand.rects.map(r => ({...r, ratio: r.w / r.h})).sort((a, b) => a.ratio - b.ratio);
    const shots = [...list].sort((a, b) => (a.ratio || 1) - (b.ratio || 1));
    let loss = 0;
    let retained = 0;
    const pairs: {slot: Rect; shot: T}[] = [];
    for (let i = 0; i < slots.length; i++) {
      const pr = shots[i].ratio || 1;
      const sr = slots[i].ratio;
      loss += Math.abs(Math.log(pr / sr));
      retained += Math.min(pr / sr, sr / pr);
      pairs.push({slot: slots[i], shot: shots[i]});
    }
    const score = loss / list.length + (cand.backdrop ? 0.15 : 0);
    if (!best || score < best.score) {
      best = {name: cand.name, backdrop: cand.backdrop, pairs, avgRetained: Math.round((retained / list.length) * 100), score};
    }
  }
  return best!;
}

/* ==================== Canvas Renderer ==================== */

function fontSpec(kind: CoverFontId, size: number, weight = 900): string {
  const s = Math.max(12, Math.round(size));
  if (kind === 'serif') return `${weight} ${s}px "STZhongsong","Songti SC","Source Han Serif SC","Noto Serif SC","SimSun",Georgia,serif`;
  if (kind === 'italic') return `italic ${weight} ${s}px "Smiley Sans","Microsoft YaHei UI","PingFang SC","Noto Sans SC",sans-serif`;
  if (kind === 'brush') return `700 ${s}px "STXingkai","Kaiti SC","KaiTi","STKaiti","FangSong",serif`;
  if (kind === 'cinema') return `600 ${s}px "PingFang SC","Microsoft YaHei UI","Helvetica Neue","Noto Sans SC",sans-serif`;
  return `${weight} ${s}px "Microsoft YaHei UI","PingFang SC","Source Han Sans SC","Noto Sans SC","SimHei",sans-serif`;
}

function fitFontSize(
  ctx: CanvasRenderingContext2D,
  text: string,
  makeFont: (size: number) => string,
  baseSize: number,
  minSize: number,
  maxWidth: number,
): number {
  let size = Math.round(baseSize);
  const floor = Math.max(14, Math.round(minSize));
  while (size > floor) {
    ctx.font = makeFont(size);
    if (ctx.measureText(text).width <= maxWidth) return size;
    size -= 3;
  }
  ctx.font = makeFont(floor);
  return floor;
}

function drawRoundedRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number) {
  const rr = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rr, y);
  ctx.arcTo(x + w, y, x + w, y + h, rr);
  ctx.arcTo(x + w, y + h, x, y + h, rr);
  ctx.arcTo(x, y + h, x, y, rr);
  ctx.arcTo(x, y, x + w, y, rr);
  ctx.closePath();
}

function drawCoverImage(ctx: CanvasRenderingContext2D, shot: RenderShot, x: number, y: number, w: number, h: number, radius: number) {
  const img = shot.img;
  if (!img || !img.naturalWidth) return;
  const iw = img.naturalWidth, ih = img.naturalHeight;
  const scale = Math.max(w / iw, h / ih);
  const sw = w / scale, sh = h / scale;
  const sx = Math.max(0, Math.min(iw - sw, (iw - sw) * (shot.focusX ?? 0.5)));
  const sy = Math.max(0, Math.min(ih - sh, (ih - sh) * (shot.focusY ?? 0.30)));
  ctx.save();
  drawRoundedRect(ctx, x, y, w, h, radius);
  ctx.clip();
  ctx.drawImage(img, sx, sy, sw, sh, x, y, w, h);
  ctx.restore();
}

function drawTiltedFrame(
  ctx: CanvasRenderingContext2D,
  shot: RenderShot,
  cx: number,
  cy: number,
  w: number,
  h: number,
  deg: number,
  borderWidth: number,
  borderColor: string,
  radius: number,
  polaroidBottom = false,
) {
  ctx.save();
  ctx.translate(cx, cy);
  ctx.rotate((deg * Math.PI) / 180);
  ctx.shadowColor = 'rgba(0,0,0,0.48)';
  ctx.shadowBlur = 24;
  ctx.shadowOffsetY = 9;
  ctx.fillStyle = borderColor;
  const botExtra = polaroidBottom ? borderWidth * 2.1 : borderWidth;
  drawRoundedRect(ctx, -w / 2 - borderWidth, -h / 2 - borderWidth, w + borderWidth * 2, h + borderWidth + botExtra, radius + 3);
  ctx.fill();
  ctx.shadowColor = 'transparent';
  drawCoverImage(ctx, shot, -w / 2, -h / 2, w, h, Math.max(2, radius - 2));
  ctx.restore();
}

function drawPolygonImage(ctx: CanvasRenderingContext2D, shot: RenderShot, pts: [number, number][]) {
  const img = shot.img;
  if (!img || !img.naturalWidth) return;
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const x = Math.min(...xs), y = Math.min(...ys), w = Math.max(...xs) - x, h = Math.max(...ys) - y;
  const iw = img.naturalWidth, ih = img.naturalHeight, scale = Math.max(w / iw, h / ih);
  const sw = w / scale, sh = h / scale;
  const sx = Math.max(0, Math.min(iw - sw, (iw - sw) * (shot.focusX ?? 0.5)));
  const sy = Math.max(0, Math.min(ih - sh, (ih - sh) * (shot.focusY ?? 0.30)));
  ctx.save();
  ctx.beginPath();
  pts.forEach(([px, py], i) => (i === 0 ? ctx.moveTo(px, py) : ctx.lineTo(px, py)));
  ctx.closePath();
  ctx.clip();
  ctx.drawImage(img, sx, sy, sw, sh, x, y, w, h);
  ctx.restore();
}

function renderDiagonal(ctx: CanvasRenderingContext2D, chosen: RenderShot[], gap: number, width: number, height: number) {
  const used = Math.min(chosen.length, MAX_DIAGONAL_SHOTS);
  const rows = used <= 4 ? 1 : height > width && used >= 7 ? 3 : 2;
  const tilt = Math.round(width * 0.065) / 2;
  let index = 0;
  ctx.save();
  ctx.strokeStyle = '#0d0f14';
  ctx.lineWidth = Math.max(4, gap);
  const dividers = new Path2D();
  for (let row = 0; row < rows; row++) {
    // 按选图顺序均分，多出的图从第一行开始分配。
    const columns = Math.ceil((used - index) / (rows - row));
    const top = Math.round(height * row / rows);
    const bottom = Math.round(height * (row + 1) / rows);
    if (row > 0) {
      dividers.moveTo(0, top);
      dividers.lineTo(width, top);
    }
    for (let col = 0; col < columns; col++) {
      const left = width * col / columns;
      const right = width * (col + 1) / columns;
      const leftTilt = col === 0 ? 0 : tilt;
      const rightTilt = col === columns - 1 ? 0 : tilt;
      drawPolygonImage(ctx, chosen[index], [
        [left + leftTilt, top], [right + rightTilt, top],
        [right - rightTilt, bottom], [left - leftTilt, bottom],
      ]);
      if (col > 0) {
        dividers.moveTo(left + tilt, top);
        dividers.lineTo(left - tilt, bottom);
      }
      index++;
    }
  }
  ctx.stroke(dividers);
  ctx.restore();
  const count = chosen.length > used ? `取前 ${used} 张` : `${used} 张`;
  return {summary: `斜切动感分屏（${count} · ${rows} 行）`, used};
}

function drawBannerWatermark(ctx: CanvasRenderingContext2D, text: string, W: number, H: number, config: CoverConfig, onTop: boolean) {
  if (!text) return;
  ctx.save();
  const fontSize = Math.max(16, Math.round(W * 0.082 * ((config.watermarkSize ?? 100) / 100)));
  const alpha = Math.max(0.05, Math.min(1, ((config.watermarkOpacity ?? 42) / 100) * (onTop ? 1 : 0.85)));
  const y = H * ((config.watermarkY ?? 48) / 100);
  const angleRad = ((config.watermarkAngle ?? 0) * Math.PI) / 180;
  const color = config.watermarkColor || '#ffffff';
  const darkFill = color.toLowerCase() === '#111827' || color.toLowerCase() === '#000000';

  ctx.translate(W / 2, y);
  if (angleRad) ctx.rotate(angleRad);
  ctx.globalAlpha = alpha;
  ctx.font = fontSpec(config.watermarkFont || 'serif', fontSize, 700);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.lineJoin = 'round';
  if (config.watermarkStroke !== false) {
    ctx.strokeStyle = darkFill ? 'rgba(255,255,255,0.78)' : 'rgba(0,0,0,0.72)';
    ctx.lineWidth = Math.max(2, Math.round(fontSize * 0.055));
    ctx.shadowColor = darkFill ? 'rgba(255,255,255,0.45)' : 'rgba(0,0,0,0.55)';
    ctx.shadowBlur = onTop ? 12 : 4;
    ctx.strokeText(text, 0, 0, W * 0.94);
  }
  ctx.fillStyle = color;
  ctx.fillText(text, 0, 0, W * 0.94);
  ctx.restore();
}

function renderComicHero(ctx: CanvasRenderingContext2D, chosen: RenderShot[], config: CoverConfig, watermarkText: string, W: number, H: number) {
  const palette = COVER_COLORS.find(c => c.hex.toLowerCase() === config.accent.toLowerCase()) || COVER_COLORS[0];
  const bg = ctx.createLinearGradient(0, 0, W, H);
  bg.addColorStop(0, palette.bg1);
  bg.addColorStop(0.5, palette.bg2);
  bg.addColorStop(1, palette.bg1);
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, W, H);

  const hero = chosen[0];
  const others = chosen.slice(1, MAX_COVER_SHOTS);
  const m = others.length;
  const isPortraitCanvas = H > W;
  const bW = Math.max(4, Math.round(config.gap * 0.72));
  const panelRadius = Math.max(3, config.radius - 4);
  let summary = '单主图氛围底';

  if (m === 0) {
    ctx.save();
    ctx.filter = 'blur(26px) brightness(0.65) saturate(1.15)';
    drawCoverImage(ctx, hero, -40, -40, W + 80, H + 80, 0);
    ctx.restore();
  } else if (m <= 3) {
    const specs = m === 1
      ? [
          {cx: W * 0.20, cy: H * 0.50, w: W * 0.36, h: H * 0.80, deg: -5.5, shot: others[0]},
          {cx: W * 0.80, cy: H * 0.50, w: W * 0.36, h: H * 0.80, deg: 5.5, shot: others[0]},
        ]
      : m === 2
      ? [
          {cx: W * 0.21, cy: H * 0.50, w: W * 0.38, h: H * 0.82, deg: -5.5, shot: others[0]},
          {cx: W * 0.79, cy: H * 0.50, w: W * 0.38, h: H * 0.82, deg: 5.5, shot: others[1]},
        ]
      : [
          {cx: W * 0.19, cy: H * 0.27, w: W * 0.35, h: H * 0.44, deg: -6.0, shot: others[0]},
          {cx: W * 0.20, cy: H * 0.74, w: W * 0.35, h: H * 0.44, deg: 4.8, shot: others[1]},
          {cx: W * 0.81, cy: H * 0.50, w: W * 0.36, h: H * 0.82, deg: 5.2, shot: others[2]},
        ];
    summary = m === 1 ? '双翼镜像漫拼' : m === 2 ? '左右双翼漫拼' : '左二右一漫画分格';
    specs.forEach(sp => {
      const ar = Math.max(0.65, Math.min(1.65, sp.shot.ratio || 1));
      const boxAr = sp.w / sp.h;
      const blendAr = Math.exp((Math.log(ar) + Math.log(boxAr) * 1.4) / 2.4);
      let pw = sp.w, ph = pw / blendAr;
      if (ph > sp.h) {ph = sp.h; pw = ph * blendAr;}
      drawTiltedFrame(ctx, sp.shot, sp.cx, sp.cy, pw, ph, sp.deg, bW, 'rgba(255,255,255,0.92)', panelRadius, false);
    });
  } else {
    const rowPlan = buildComicRowPlan(m, isPortraitCanvas);
    const rows = rowPlan.length;
    summary = `${rowPlan.join('+')} 共 ${m} 格满铺漫拼墙`;
    const padX = Math.max(8, config.gap * 1.1);
    const padY = Math.max(8, config.gap * 1.1);
    const gapX = Math.max(8, config.gap * 1.35);
    const gapY = Math.max(8, config.gap * 1.35);
    const availH = H - padY * 2 - gapY * (rows - 1);
    const cellH = availH / rows;
    const rawSlots: {cx: number; cy: number; cellW: number; cellH: number; deg: number; dist: number}[] = [];

    rowPlan.forEach((cols, r) => {
      const availW = W - padX * 2 - gapX * (cols - 1);
      const cellW = availW / cols;
      for (let c = 0; c < cols; c++) {
        const cx = padX + c * (cellW + gapX) + cellW / 2;
        const cy = padY + r * (cellH + gapY) + cellH / 2;
        const sign = (r + c) % 2 === 0 ? -1 : 1;
        const deg = sign * (3.2 + ((r * 3 + c * 5) % 4) * 1.05);
        const dist = Math.hypot((cx - W / 2) / (W * 0.5), (cy - H / 2) / (H * 0.5));
        rawSlots.push({cx, cy, cellW, cellH, deg, dist});
      }
    });

    const byOuter = [...rawSlots].sort((a, b) => b.dist - a.dist);
    const assigned = byOuter.map((slot, i) => ({...slot, shot: others[i]}));
    assigned.sort((a, b) => a.dist - b.dist);

    assigned.forEach(({cx, cy, cellW, cellH, deg, shot}) => {
      if (!shot) return;
      const pw = Math.max(60, cellW * 1.03 - bW * 1.2);
      const ph = Math.max(60, cellH * 1.03 - bW * 1.2);
      drawTiltedFrame(ctx, shot, cx, cy, pw, ph, deg, bW, 'rgba(255,255,255,0.92)', panelRadius, false);
    });
  }

  if (watermarkText && !config.watermarkOnTop) {
    drawBannerWatermark(ctx, watermarkText, W, H, config, false);
  }

  const heroAr = Math.max(0.60, Math.min(1.48, hero.ratio || 1));
  const denseFactor = m >= 8 ? 0.90 : m >= 6 ? 0.95 : 1.0;
  const maxHeroH = H * 0.82 * denseFactor;
  const maxHeroW = W * (hero.portrait ? 0.40 : 0.52) * denseFactor;
  let hw = maxHeroH * heroAr;
  let hh = maxHeroH;
  if (hw > maxHeroW) {hw = maxHeroW; hh = hw / heroAr;}
  const heroBorder = Math.max(9, Math.round(W * 0.01));
  drawTiltedFrame(ctx, hero, W * 0.5, H * 0.48, hw, hh, -1.2, heroBorder, '#ffffff', config.radius + 4, false);

  if (watermarkText && config.watermarkOnTop) {
    drawBannerWatermark(ctx, watermarkText, W, H, config, true);
  }
  return {summary, used: 1 + m};
}

function renderPolaroid(ctx: CanvasRenderingContext2D, chosen: RenderShot[], config: CoverConfig, watermarkText: string, W: number, H: number) {
  ctx.save();
  ctx.filter = 'blur(28px) brightness(0.46) saturate(1.25)';
  drawCoverImage(ctx, chosen[0], -40, -40, W + 80, H + 80, 0);
  ctx.restore();
  const list = chosen.slice(0, 5);
  const presets: Record<number, {cx: number; cy: number; deg: number; h: number}[]> = {
    1: [{cx: 0.50, cy: 0.47, deg: -1.5, h: 0.72}],
    2: [{cx: 0.31, cy: 0.47, deg: -5.5, h: 0.64}, {cx: 0.69, cy: 0.46, deg: 4.5, h: 0.64}],
    3: [{cx: 0.21, cy: 0.49, deg: -7, h: 0.58}, {cx: 0.79, cy: 0.49, deg: 7, h: 0.58}, {cx: 0.50, cy: 0.45, deg: -1.5, h: 0.68}],
    4: [{cx: 0.17, cy: 0.49, deg: -8, h: 0.56}, {cx: 0.83, cy: 0.49, deg: 8, h: 0.56}, {cx: 0.62, cy: 0.44, deg: 3.5, h: 0.61}, {cx: 0.38, cy: 0.45, deg: -2.2, h: 0.67}],
    5: [{cx: 0.14, cy: 0.50, deg: -9, h: 0.52}, {cx: 0.86, cy: 0.50, deg: 9, h: 0.52}, {cx: 0.31, cy: 0.47, deg: -4, h: 0.58}, {cx: 0.69, cy: 0.47, deg: 4.5, h: 0.58}, {cx: 0.50, cy: 0.44, deg: -1.2, h: 0.68}],
  };
  const slots = presets[list.length] || presets[5];
  const drawOrder = list.length >= 3 ? [...list.slice(1), list[0]] : list;
  const border = Math.max(8, Math.round(W * 0.009));
  drawOrder.forEach((shot, i) => {
    if (watermarkText && !config.watermarkOnTop && i === drawOrder.length - 1) {
      drawBannerWatermark(ctx, watermarkText, W, H, config, false);
    }
    const p = slots[i];
    const ar = Math.max(0.60, Math.min(1.48, shot.ratio || 1));
    const ph = H * p.h;
    const pw = Math.min(W * 0.40, ph * ar);
    const fh = pw / ar;
    drawTiltedFrame(ctx, shot, W * p.cx, H * p.cy, pw, fh, p.deg, border, 'rgba(255,255,255,0.95)', config.radius, true);
  });
  if (watermarkText && config.watermarkOnTop) {
    drawBannerWatermark(ctx, watermarkText, W, H, config, true);
  }
  return {summary: `暗夜拍立得（${list.length} 张自适应）`, used: list.length};
}

function drawPill(
  ctx: CanvasRenderingContext2D,
  text: string,
  x: number,
  y: number,
  alignRight: boolean,
  bg: string,
  fg: string,
  border: string | null,
  scale: number,
) {
  if (!text) return;
  ctx.save();
  const fontSize = Math.round(21 * scale);
  ctx.font = `700 ${fontSize}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
  const tw = ctx.measureText(text).width;
  const px = Math.round(16 * scale);
  const h = Math.round(38 * scale);
  const w = Math.min(tw + px * 2, ctx.canvas.width * 0.46);
  const rx = alignRight ? x - w : x;
  ctx.fillStyle = bg;
  drawRoundedRect(ctx, rx, y, w, h, 999);
  ctx.fill();
  if (border) {
    ctx.strokeStyle = border;
    ctx.lineWidth = 1.5;
    ctx.stroke();
  }
  ctx.fillStyle = fg;
  ctx.textBaseline = 'middle';
  ctx.textAlign = 'left';
  ctx.fillText(text, rx + px, y + h / 2 + 1, w - px * 2);
  ctx.restore();
}

export type ResolvedCoverTexts = {
  mainTitle: string;
  subTitle: string;
  topLeft: string;
  topRight: string;
  watermark: string;
};

export function resolveAllCoverTexts(config: CoverConfig, vars: CoverVariables): ResolvedCoverTexts {
  return {
    mainTitle: resolveCoverTemplate(config.mainTitle, vars),
    subTitle: resolveCoverTemplate(config.subTitle, vars),
    topLeft: resolveCoverTemplate(config.topLeft, vars),
    topRight: resolveCoverTemplate(config.topRight, vars),
    watermark: resolveCoverTemplate(config.watermark, vars),
  };
}

function drawTypographyOverlay(
  ctx: CanvasRenderingContext2D,
  config: CoverConfig,
  texts: ResolvedCoverTexts,
  W: number,
  H: number,
) {
  if (config.style === 'none') return;
  const wScale = W / 1280;
  const scale = (config.sizeScale / 100) * wScale;
  const alpha = config.scrim / 100;
  const topPad = Math.round(28 * wScale);
  if (texts.topLeft) drawPill(ctx, texts.topLeft, topPad, topPad, false, config.accent, '#111111', null, wScale);
  if (texts.topRight) drawPill(ctx, texts.topRight, W - topPad, topPad, true, 'rgba(12,14,20,0.78)', '#ffffff', 'rgba(255,255,255,0.24)', wScale);

  const title = texts.mainTitle;
  const sub = texts.subTitle;
  if (!title && !sub) return;
  const maxTextW = W * 0.90;
  if (config.style === 'stroke') {
    const grad = ctx.createLinearGradient(0, H * 0.62, 0, H);
    grad.addColorStop(0, 'rgba(0,0,0,0)');
    grad.addColorStop(1, `rgba(0,0,0,${(alpha * 0.85).toFixed(2)})`);
    ctx.fillStyle = grad;
    ctx.fillRect(0, H * 0.60, W, H * 0.40);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'alphabetic';
    const baseY = H - Math.round(38 * (H / 720));
    if (title) {
      const sz = fitFontSize(
        ctx,
        title,
        s => fontSpec(config.font === 'cinema' ? 'heavy' : config.font, s, 900),
        72 * scale,
        34 * scale,
        maxTextW,
      );
      ctx.lineJoin = 'round';
      ctx.lineWidth = Math.max(7, Math.round((sz / 72) * 14));
      ctx.strokeStyle = '#12131a';
      ctx.shadowColor = 'rgba(0,0,0,0.88)';
      ctx.shadowBlur = 18;
      ctx.shadowOffsetY = 6;
      const ty = baseY - (sub ? Math.round(44 * scale) : 4);
      ctx.strokeText(title, W / 2, ty, maxTextW);
      const tg = ctx.createLinearGradient(0, ty - sz, 0, ty);
      tg.addColorStop(0, '#ffffff');
      tg.addColorStop(1, config.accent);
      ctx.fillStyle = tg;
      ctx.fillText(title, W / 2, ty, maxTextW);
    }
    if (sub) {
      ctx.font = `700 ${Math.round(26 * scale)}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
      ctx.lineWidth = Math.max(4, Math.round(6 * scale));
      ctx.strokeStyle = 'rgba(10,12,18,0.92)';
      ctx.strokeText(sub, W / 2, baseY, maxTextW);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(sub, W / 2, baseY, maxTextW);
    }
    ctx.shadowColor = 'transparent';
  } else if (config.style === 'magazine') {
    const grad = ctx.createLinearGradient(0, H * 0.48, 0, H);
    grad.addColorStop(0, 'rgba(8,10,16,0)');
    grad.addColorStop(0.55, `rgba(8,10,16,${(alpha * 0.68).toFixed(2)})`);
    grad.addColorStop(1, `rgba(8,10,16,${Math.min(0.95, alpha * 1.18).toFixed(2)})`);
    ctx.fillStyle = grad;
    ctx.fillRect(0, H * 0.45, W, H * 0.55);
    const padX = Math.round(46 * wScale);
    const baseY = H - Math.round(40 * (H / 720));
    ctx.fillStyle = config.accent;
    drawRoundedRect(ctx, padX, baseY - Math.round(108 * scale), Math.max(6, Math.round(8 * scale)), Math.round(104 * scale), 4);
    ctx.fill();
    ctx.textAlign = 'left';
    ctx.textBaseline = 'alphabetic';
    const tx = padX + Math.round(24 * scale);
    const mw = W - tx - padX;
    if (sub) {
      ctx.font = `500 ${Math.round(26 * scale)}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
      ctx.fillStyle = 'rgba(241,244,249,0.92)';
      ctx.fillText(sub, tx, baseY, mw);
    }
    if (title) {
      fitFontSize(ctx, title, s => fontSpec(config.font, s, 900), 62 * scale, 30 * scale, mw);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(title, tx, baseY - (sub ? Math.round(46 * scale) : 6), mw);
    }
  } else if (config.style === 'cinema') {
    const rg = ctx.createRadialGradient(W / 2, H / 2, W * 0.12, W / 2, H / 2, W * 0.65);
    rg.addColorStop(0, `rgba(8,10,16,${(alpha * 0.45).toFixed(2)})`);
    rg.addColorStop(1, `rgba(8,10,16,${(alpha * 0.82).toFixed(2)})`);
    ctx.fillStyle = rg;
    ctx.fillRect(0, 0, W, H);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    if (title) {
      fitFontSize(
        ctx,
        title,
        s => fontSpec(config.font === 'heavy' ? 'serif' : config.font, s, 700),
        66 * scale,
        32 * scale,
        maxTextW,
      );
      ctx.fillStyle = '#ffffff';
      ctx.fillText(title, W / 2, H * 0.5 - (sub ? Math.round(20 * scale) : 0), maxTextW);
    }
    ctx.fillStyle = config.accent;
    ctx.fillRect(W / 2 - Math.round(70 * scale), H * 0.5 + Math.round(18 * scale), Math.round(140 * scale), 3);
    if (sub) {
      ctx.font = `500 ${Math.round(24 * scale)}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
      ctx.fillStyle = 'rgba(255,255,255,0.92)';
      ctx.fillText(sub, W / 2, H * 0.5 + Math.round(52 * scale), maxTextW);
    }
  } else if (config.style === 'glass') {
    const padX = Math.round(34 * wScale);
    const padY = Math.round(34 * (H / 720));
    const tFont = fontSpec(config.font, Math.round(44 * scale), 800);
    const sFont = `500 ${Math.round(22 * scale)}px "Microsoft YaHei UI","PingFang SC",sans-serif`;
    ctx.font = tFont;
    const tw = title ? ctx.measureText(title).width : 0;
    ctx.font = sFont;
    const sw = sub ? ctx.measureText(sub).width : 0;
    const boxW = Math.min(W - padX * 2, Math.max(tw, sw) + Math.round(56 * scale));
    const boxH = Math.round((title && sub ? 114 : 74) * scale);
    const bx = padX, by = H - padY - boxH;
    ctx.save();
    ctx.fillStyle = `rgba(14,16,24,${Math.max(0.55, alpha).toFixed(2)})`;
    drawRoundedRect(ctx, bx, by, boxW, boxH, 16);
    ctx.fill();
    ctx.strokeStyle = 'rgba(255,255,255,0.22)';
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.fillStyle = config.accent;
    drawRoundedRect(ctx, bx + 14, by + 18, 5, boxH - 36, 3);
    ctx.fill();
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    if (title) {
      ctx.font = tFont;
      ctx.fillStyle = '#ffffff';
      ctx.fillText(title, bx + 32, by + Math.round(16 * scale), boxW - 48);
    }
    if (sub) {
      ctx.font = sFont;
      ctx.fillStyle = 'rgba(225,232,244,0.88)';
      ctx.fillText(sub, bx + 32, by + Math.round((title ? 68 : 24) * scale), boxW - 48);
    }
    ctx.restore();
  }
}

/**
 * Bake transparent PNG overlay(s) (typography, badges, scrim, banner watermark) in the browser
 * so the server-side Pillow compositor reproduces the exact Chinese typography without Linux fonts.
 */
export function bakeCoverOverlayLayers(
  config: CoverConfig,
  vars: CoverVariables,
): {overlayDataUrl?: string; underHeroWatermarkDataUrl?: string} {
  const ratio = COVER_RATIOS.find(r => r.id === config.ratio) || COVER_RATIOS[0];
  const W = ratio.w, H = ratio.h;
  const texts = resolveAllCoverTexts(config, vars);
  const hasUnderHeroWatermark = !!texts.watermark && !config.watermarkOnTop
    && (config.layout === 'comic-hero' || config.layout === 'polaroid');
  const hasTopWatermark = !!texts.watermark && !hasUnderHeroWatermark;
  const hasTypography = config.style !== 'none'
    && !!(texts.mainTitle || texts.subTitle || texts.topLeft || texts.topRight);

  let overlayDataUrl: string | undefined;
  if (hasTopWatermark || hasTypography) {
    const canvas = document.createElement('canvas');
    canvas.width = W;
    canvas.height = H;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      if (hasTopWatermark) drawBannerWatermark(ctx, texts.watermark, W, H, config, config.watermarkOnTop);
      if (hasTypography) drawTypographyOverlay(ctx, config, texts, W, H);
      overlayDataUrl = canvas.toDataURL('image/png');
    }
  }

  let underHeroWatermarkDataUrl: string | undefined;
  if (hasUnderHeroWatermark) {
    const canvas = document.createElement('canvas');
    canvas.width = W;
    canvas.height = H;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      drawBannerWatermark(ctx, texts.watermark, W, H, config, false);
      underHeroWatermarkDataUrl = canvas.toDataURL('image/png');
    }
  }

  return {overlayDataUrl, underHeroWatermarkDataUrl};
}

export function renderCoverCanvas(
  canvas: HTMLCanvasElement,
  chosen: RenderShot[],
  config: CoverConfig,
  vars: CoverVariables,
): {summary: string; used: number; texts: ResolvedCoverTexts} {
  const ratio = COVER_RATIOS.find(r => r.id === config.ratio) || COVER_RATIOS[0];
  canvas.width = ratio.w;
  canvas.height = ratio.h;
  const ctx = canvas.getContext('2d');
  const texts = resolveAllCoverTexts(config, vars);
  if (!ctx) return {summary: '画布初始化失败', used: 0, texts};
  const W = ratio.w, H = ratio.h;

  ctx.fillStyle = '#0a0c11';
  ctx.fillRect(0, 0, W, H);
  if (!chosen.length) {
    ctx.fillStyle = '#9aa3b2';
    ctx.font = '600 28px "Microsoft YaHei UI","PingFang SC",sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('请至少勾选或粘贴 1 张截图', W / 2, H / 2);
    return {summary: '尚未选择截图', used: 0, texts};
  }

  let layoutInfo = {summary: '', used: chosen.length};
  if (config.layout === 'comic-hero') {
    layoutInfo = renderComicHero(ctx, chosen, config, texts.watermark, W, H);
  } else if (config.layout === 'polaroid') {
    layoutInfo = renderPolaroid(ctx, chosen, config, texts.watermark, W, H);
  } else if (config.layout === 'auto') {
    const solved = solveSmartLayout(chosen, W, H, config.gap);
    if (solved.backdrop) {
      ctx.save();
      ctx.filter = 'blur(28px) brightness(0.45)';
      drawCoverImage(ctx, chosen[0], -40, -40, W + 80, H + 80, 0);
      ctx.restore();
    }
    solved.pairs.forEach(({slot, shot}) => drawCoverImage(ctx, shot, slot.x, slot.y, slot.w, slot.h, config.radius));
    if (texts.watermark) drawBannerWatermark(ctx, texts.watermark, W, H, config, config.watermarkOnTop);
    layoutInfo = {summary: `智能匹配「${solved.name}」· 保留率 ${solved.avgRetained}%`, used: solved.pairs.length};
  } else {
    layoutInfo = renderDiagonal(ctx, chosen, config.gap, W, H);
    if (texts.watermark) drawBannerWatermark(ctx, texts.watermark, W, H, config, config.watermarkOnTop);
  }

  drawTypographyOverlay(ctx, config, texts, W, H);

  return {...layoutInfo, texts};
}

const MAX_EXPORT_BYTES = 1_900_000;

function estimateDataUrlBytes(url: string): number {
  const comma = url.indexOf(',');
  if (comma < 0) return Infinity;
  return Math.ceil(((url.length - comma - 1) * 3) / 4);
}

/** Export canvas to a <= 1.9 MB WebP (or JPEG fallback) DataURL accepted by uploadImage(). */
export function exportCoverDataUrl(canvas: HTMLCanvasElement): {dataUrl: string; ext: 'webp' | 'jpg'; bytes: number} {
  const attempts: {mime: string; quality: number; ext: 'webp' | 'jpg'}[] = [
    {mime: 'image/webp', quality: 0.90, ext: 'webp'},
    {mime: 'image/webp', quality: 0.80, ext: 'webp'},
    {mime: 'image/jpeg', quality: 0.90, ext: 'jpg'},
    {mime: 'image/jpeg', quality: 0.78, ext: 'jpg'},
  ];
  for (const {mime, quality, ext} of attempts) {
    const dataUrl = canvas.toDataURL(mime, quality);
    if (!dataUrl.startsWith(`data:${mime};base64,`)) continue;
    const bytes = estimateDataUrlBytes(dataUrl);
    if (bytes <= MAX_EXPORT_BYTES) return {dataUrl, ext, bytes};
  }
  const fallback = canvas.toDataURL('image/jpeg', 0.72);
  return {dataUrl: fallback, ext: 'jpg', bytes: estimateDataUrlBytes(fallback)};
}
