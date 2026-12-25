const updateDate = /(?<!\d)((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日?)?/u;
const membership = /^(?:s?vip\d*|会员|付费群|付费资源|群内资源)$/iu;

export type DurationSummary = {
  totalSeconds: number;
  knownCount: number;
  missingCount: number;
  totalMinutesText: string;
};

export function summarizeDurations(durations: number[]): DurationSummary {
  let totalMs = 0;
  let knownCount = 0;
  let missingCount = 0;
  for (const seconds of durations) {
    if (!Number.isFinite(seconds) || seconds <= 0) {
      missingCount++;
      continue;
    }
    knownCount++;
    // 先累计各集的原始毫秒数，避免逐集取整丢掉凑满一分钟的零头。
    totalMs += Math.round(seconds * 1000);
  }
  return {
    totalSeconds: totalMs / 1000,
    knownCount,
    missingCount,
    totalMinutesText: totalMs > 0 ? Math.max(1, Math.floor(totalMs / 60_000)) + '分钟' : '',
  };
}

export function workTitleDuration(durations: number[]) {
  return summarizeDurations(durations).totalMinutesText;
}

export function titleTags(text: string) {
  const tags = Array.from(text.matchAll(/#\s*([\p{L}\p{M}\p{N}_-]+)/gu), match => match[1]);
  return [...new Set(tags.filter(tag => !membership.test(tag) && !/^\d+$/.test(tag)))];
}

function readSource(text: string) {
  const line = text.normalize('NFKC').trim().split(/\r?\n/, 1)[0];
  const formatted = line.match(/^(.{1,48}?)\s+(\d{2}年(?:[1-9]|1[0-2])月作品)/u);
  if (formatted) return {author: formatted[1], month: formatted[2]};
  const date = updateDate.exec(line);
  const head = date ? line.slice(0, date.index) : line;
  const names = titleTags(head);
  const plain = head.split(/[【[(#]/u, 1)[0].trim();
  let author = names.length === 1 ? names[0] : '';
  if (!names.length && date && /^[\p{L}\p{M}\p{N}_-]{1,48}$/u.test(plain) && !membership.test(plain)) {
    author = plain;
  }
  let month = '';
  if (date) {
    const [, year, value, day] = date;
    const lastDay = new Date(Date.UTC(Number(year), Number(value), 0)).getUTCDate();
    if (Number(value) >= 1 && Number(value) <= 12 && (!day || Number(day) >= 1 && Number(day) <= lastDay)) {
      month = year.slice(-2) + '年' + Number(value) + '月作品';
    }
  }
  return {author, month};
}

// 旧草稿可能只存了文件名，优先从同一条素材的原文恢复博主与年月。
export function workTitleParts(sources: string[]) {
  const parts = sources.filter(Boolean).map(readSource);
  const author = parts.find(part => part.author)?.author || '';
  const month = parts.find(part => part.month && (!part.author || part.author === author))?.month || '';
  return {author, month, suggested: author && month ? author + ' ' + month : ''};
}

// 从标题、来源名、话题名等文本中提取可用于匹配博主/合集的候选名。
export function modelCandidates(sources: string[]) {
  const names = new Set<string>();
  const add = (value?: string | null) => {
    const text = value?.trim();
    if (text) names.add(text);
  };
  for (const raw of sources) {
    if (!raw) continue;
    const line = raw.normalize('NFKC').trim().split(/\r?\n/, 1)[0];
    if (!line) continue;
    add(line);
    add(workTitleParts([line]).author);
    for (const tag of titleTags(line)) add(tag);
    // 去掉开头井号/竖线后，取第一个分隔符/空白之前的名称（如「#紫蛋 | zidan670…」或「# | zidan670…」）。
    const head = line.replace(/^[#\s|｜]+/, '');
    add(head.split(/[\s|｜/\\【[(（]+/u, 1)[0].replace(/^#+/, ''));
    // 带年月、时长或张数的标题，取这些字段之前的名称（如「胖爷的奇妙旅行 12分钟」→「胖爷的奇妙旅行」）。
    const prefix = head.match(/^(.{1,48}?)\s*(?=(?:19|20)\d{2}\s*年|\d+\s*(?:分钟|张))/u);
    add(prefix?.[1]);
  }
  return [...names];
}

export function isUpdateTitle(title: string) {
  const line = title.normalize('NFKC').trim();
  const date = updateDate.exec(line);
  return !!date && line.startsWith('#') && /^\s*更新/u.test(line.slice(date.index + date[0].length));
}

export function isVideoFilename(title: string) {
  return /\.(?:mp4|m4v|mov|mkv|webm|avi|ts)$/i.test(title.trim());
}

export function isPlaceholderCollectionTitle(title: string) {
  return /^\d+\s*条素材的小合集$/.test(title.trim());
}
