/* theme.js —— UI v2.1 母版色板（10 色非红轨道色板 + 浅色默认/深色石墨 + UI 缩放）
   canvas 绘制读这里（与 app.css 的 CSS 变量同源）；主题切换 = html[data-theme] */

export const TRACK_COLORS_LIGHT = [
  '#2563EB', // Cobalt Blue
  '#0D9488', // Teal
  '#A16207', // Gold Ochre
  '#7C3AED', // Violet
  '#059669', // Emerald
  '#0284C7', // Sky Cyan
  '#65A30D', // Olive Moss
  '#9333EA', // Orchid
  '#475569', // Cool Slate
  '#0F766E', // Deep Pine
];
export const TRACK_COLORS_DARK = [
  '#60A5FA',
  '#2DD4BF',
  '#FACC15',
  '#A78BFA',
  '#34D399',
  '#38BDF8',
  '#A3E635',
  '#C084FC',
  '#94A3B8',
  '#5EEAD4',
];

export const UI_SCALES = [0.9, 1, 1.15, 1.3];

function fnv1a(str) {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

function familySlot(prog, kind, name) {
  const s = `${prog} ${kind} ${name}`.toLowerCase();
  if (/(vocal|voice|choir|sing|人声|合唱)/.test(s)) return 1;
  if (/(piano|keys|ep\b|clav|harpsi|organ|钢琴|键盘)/.test(s)) return 0;
  if (/(bass|sub|贝斯|低音)/.test(s)) return 2;
  if (/(string|violin|viola|cello|pad|弦乐)/.test(s)) return 3;
  if (/(flute|clarinet|oboe|sax|reed|woodwind|木管)/.test(s)) return 4;
  if (/(brass|trumpet|horn|trombone|synth|lead|铜管|合成)/.test(s)) return 5;
  if (/(drum|perc|kit|snare|kick|鼓|打击)/.test(s)) return 6;
  if (/(guitar|harp|pluck|ukulele|吉他|弹拨)/.test(s)) return 8;
  if (kind === 'audio') return 9;
  return -1;
}

export function trackColorFor(track, fallbackIdx = 0) {
  const tc = trackColors();
  if (typeof track === 'number') return tc[Math.abs(track) % tc.length];
  const inst = (track && track.instrument) || {};
  const prog = String(inst.program || inst.family || '');
  const kind = String((track && track.kind) || '');
  const name = String((track && track.name) || '');
  const fam = familySlot(prog, kind, name);
  const seed = name || ('#' + fallbackIdx);
  if (fam >= 0) return tc[(fam + (fnv1a(seed) % 3)) % tc.length];
  return tc[fnv1a(seed + '|' + prog + '|' + kind) % tc.length];
}

const P = {
  light: {
    rollBg: '#FAFAF8', rowWhite: '#FFFFFF', rowBlack: '#F1F1EE',
    barLine: '#C9C9C5', beatLine: '#ECECEA',
    keyWhite: '#F1F1EE', keyBlack: '#3B3B38', keySep: '#E3E3DF', keyLabel: '#9B9B96',
    rulerBg: '#F3F3F0', rulerText: '#5F5F5C', rulerTick: '#C9C9C5', rulerBar: '#3B3B38',
    playhead: '#D93A2B', loopFill: '#141414', loopBar: '#3B3B38', selStroke: '#141414',
    noteStroke: 'rgba(20,20,20,0.45)',
    diffDelFill: 'rgba(179,39,30,0.16)', diffDelStroke: 'rgba(179,39,30,0.75)',
    diffAddFill: '#2E7D4F', diffAddStroke: '#2E7D4F',
    diffModStroke: '#8A6D1A',
    ghostFillMod: 'rgba(20,20,20,0.10)', ghostStrokeMod: '#141414',
    ghostFillMove: 'rgba(217,58,43,0.16)', ghostStrokeMove: '#D93A2B',
    ghostFillCreate: 'rgba(46,125,79,0.22)', ghostStrokeCreate: '#2E7D4F',
    residual: 'rgba(20,20,20,0.35)',
    segPhrase: 'rgba(217,58,43,0.22)', segPause: 'rgba(20,20,20,0.10)', segBreath: 'rgba(20,20,20,0.05)',
    selSoft: '#E9E9E5', panelBg: '#FAFAF8', laneLabel: '#9B9B96',
  },
  dark: {
    rollBg: '#1D1F21', rowWhite: '#212325', rowBlack: '#17181A',
    barLine: '#383C40', beatLine: '#282B2E',
    keyWhite: '#E9EBEC', keyBlack: '#101112', keySep: '#33373B', keyLabel: '#6B737A',
    rulerBg: '#232527', rulerText: '#9AA2A8', rulerTick: '#383C40', rulerBar: '#6B737A',
    playhead: '#FF5040', loopFill: '#E9EBEC', loopBar: '#9AA2A8', selStroke: '#E9EBEC',
    noteStroke: 'rgba(0,0,0,0.5)',
    diffDelFill: 'rgba(255,80,64,0.22)', diffDelStroke: 'rgba(255,80,64,0.85)',
    diffAddFill: '#3FBF8F', diffAddStroke: '#3FBF8F',
    diffModStroke: '#F5C518',
    ghostFillMod: 'rgba(233,235,236,0.12)', ghostStrokeMod: '#E9EBEC',
    ghostFillMove: 'rgba(255,80,64,0.18)', ghostStrokeMove: '#FF5040',
    ghostFillCreate: 'rgba(63,191,143,0.25)', ghostStrokeCreate: '#3FBF8F',
    residual: 'rgba(233,235,236,0.30)',
    segPhrase: 'rgba(255,80,64,0.30)', segPause: 'rgba(233,235,236,0.12)', segBreath: 'rgba(233,235,236,0.06)',
    selSoft: '#26292C', panelBg: '#212325', laneLabel: '#6B737A',
  },
};

export function themeName() { return document.documentElement.dataset.theme || 'light'; }
export function pal() { return themeName() === 'dark' ? P.dark : P.light; }
export function trackColors() { return themeName() === 'dark' ? TRACK_COLORS_DARK : TRACK_COLORS_LIGHT; }

export function initTheme() {
  const q = new URLSearchParams(location.search).get('theme');
  const saved = localStorage.getItem('tsov.theme');
  const t = (q === 'dark' || q === 'light') ? q : (saved === 'dark' ? 'dark' : 'light');
  document.documentElement.dataset.theme = t;
}

export function setTheme(t) {
  document.documentElement.dataset.theme = (t === 'dark' ? 'dark' : 'light');
  localStorage.setItem('tsov.theme', document.documentElement.dataset.theme);
  window.dispatchEvent(new Event('tsov-theme'));
}

function normalizeScale(raw) {
  const n = Number(raw);
  if (!Number.isFinite(n)) return 1;
  let best = 1;
  let dist = Infinity;
  for (const s of UI_SCALES) {
    const d = Math.abs(s - n);
    if (d < dist) { dist = d; best = s; }
  }
  return best;
}

export function uiScale() {
  const raw = document.documentElement.style.getPropertyValue('--ui-scale')
    || document.documentElement.dataset.uiScale
    || (typeof localStorage !== 'undefined' ? localStorage.getItem('tsov.uiScale') : '1');
  return normalizeScale(raw);
}

export function initUiScale() {
  const q = new URLSearchParams(location.search).get('scale');
  const saved = typeof localStorage !== 'undefined' ? localStorage.getItem('tsov.uiScale') : null;
  const val = normalizeScale(q != null ? q : (saved != null ? saved : 1));
  document.documentElement.style.setProperty('--ui-scale', String(val));
  document.documentElement.dataset.uiScale = String(val);
  return val;
}

export function setUiScale(s) {
  const val = normalizeScale(s);
  document.documentElement.style.setProperty('--ui-scale', String(val));
  document.documentElement.dataset.uiScale = String(val);
  try { localStorage.setItem('tsov.uiScale', String(val)); } catch (e) { /* ignore */ }
  window.dispatchEvent(new Event('tsov-scale'));
  return val;
}
