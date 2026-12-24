export type ModelOption = {id: string; name: string};
export type MatchTier = 1 | 2 | 3;
export type ModelMatch<T extends ModelOption = ModelOption> = {
  best?: T;
  matches: T[];
  ambiguous: boolean;
  tier?: MatchTier;
};

const ignored = /[\s\p{P}\p{S}]+/gu;

/** 归一化：去空白、忽略大小写、去掉常见标点/井号/括号/分隔符。 */
export function normalizeModelText(value: string) {
  return value.normalize('NFKC').toLowerCase().replace(ignored, '');
}

/** Levenshtein 编辑距离（按 Unicode 字符计）。 */
export function editDistance(left: string, right: string, limit = Infinity) {
  const a = Array.from(left), b = Array.from(right);
  if (!a.length) return b.length;
  if (!b.length) return a.length;
  if (Math.abs(a.length - b.length) > limit) return limit + 1;
  let previous = Array.from({length: b.length + 1}, (_, index) => index);
  let current = new Array<number>(b.length + 1);
  for (let i = 1; i <= a.length; i++) {
    current[0] = i;
    for (let j = 1; j <= b.length; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      current[j] = Math.min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost);
    }
    [previous, current] = [current, previous];
  }
  return previous[b.length];
}

type MatchQuality = {
  tier: MatchTier;
  // 包含匹配：较短/较长方长度比；容错匹配：编辑距离/较长方长度。
  numerator: number;
  denominator: number;
  distance: number;
  shorter: number;
};

function compareMatch(a: MatchQuality, b: MatchQuality) {
  if (a.tier !== b.tier) return a.tier - b.tier;
  if (a.tier === 1) return 0;
  const ratio = a.numerator * b.denominator - b.numerator * a.denominator;
  if (a.tier === 2) {
    // 包含命中：覆盖比例越大越贴近，其次匹配的名称更长。
    return ratio ? -ratio : b.shorter - a.shorter;
  }
  // 容错命中：距离/长度比越小越相似，其次编辑距离更小。
  return ratio ? ratio : a.distance - b.distance;
}

function pairMatch(candidate: string, model: string, fuzzy: boolean): MatchQuality | undefined {
  if (!candidate || !model) return undefined;
  const shorter = Math.min(Array.from(candidate).length, Array.from(model).length);
  if (candidate === model) return {tier: 1, numerator: 1, denominator: 1, distance: 0, shorter};
  if (shorter < 2) return undefined;
  const longer = Math.max(Array.from(candidate).length, Array.from(model).length);
  if (candidate.includes(model) || model.includes(candidate)) {
    return {tier: 2, numerator: shorter, denominator: longer, distance: 0, shorter};
  }
  // 两字短名只允许精确或包含匹配，避免「小岚」被编辑距离 1 错配成「小兰」。
  if (!fuzzy || shorter < 3) return undefined;
  const limit = shorter >= 4 ? 2 : 1;
  if (longer - shorter > limit) return undefined;
  const distance = editDistance(candidate, model, limit);
  if (distance > limit) return undefined;
  return {tier: 3, numerator: distance, denominator: longer, distance, shorter};
}

/** 按精确、包含、编辑距离三档依次匹配，只返回最高档的唯一最优或并列候选。 */
export function matchModels<T extends ModelOption>(candidates: string[], models: T[], options: {fuzzy?: boolean} = {}): ModelMatch<T> {
  const fuzzy = options.fuzzy !== false;
  const normalized = [...new Set(candidates.map(normalizeModelText).filter(Boolean))];
  if (!normalized.length || !models.length) return {matches: [], ambiguous: false};
  const ranked: {model: T; quality: MatchQuality}[] = [];
  for (const model of models) {
    const name = normalizeModelText(model.name);
    if (!name) continue;
    let quality: MatchQuality | undefined;
    for (const candidate of normalized) {
      const next = pairMatch(candidate, name, fuzzy);
      if (next && (!quality || compareMatch(next, quality) < 0)) quality = next;
    }
    if (quality) ranked.push({model, quality});
  }
  if (!ranked.length) return {matches: [], ambiguous: false};
  ranked.sort((a, b) => compareMatch(a.quality, b.quality));
  const top = ranked[0].quality;
  const ties = ranked.filter(entry => compareMatch(entry.quality, top) === 0);
  const matches = ties.map(entry => entry.model);
  return ties.length === 1
    ? {best: matches[0], matches, ambiguous: false, tier: top.tier}
    : {matches, ambiguous: true, tier: top.tier};
}
