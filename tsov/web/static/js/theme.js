/* theme.js —— LIGHT · LIME / DARK · KLEIN（10 色轨道色板 + UI 缩放）
   canvas 绘制读这里（与 app.css 的 CSS 变量同源）；主题切换 = html[data-theme] */

export const TRACK_COLORS_LIGHT = [
  '#3869A8', // Blue
  '#337C79', // Teal
  '#886735', // Ochre
  '#705F9D', // Violet
  '#478063', // Green
  '#367D9B', // Cyan
  '#65803A', // Olive
  '#835F89', // Orchid
  '#475569', // Slate
  '#286E65', // Pine
];
export const TRACK_COLORS_DARK = [
  '#6998E5',
  '#59AFA7',
  '#C6A367',
  '#9A89D0',
  '#69AA86',
  '#57A9CE',
  '#9CB65D',
  '#B28BB4',
  '#91A1B7',
  '#62B8AC',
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
    rollBg: '#ECE9E0', rowWhite: '#F5F2EA', rowBlack: '#E4E1D7',
    barLine: '#B7B5A9', beatLine: '#DCD9CF',
    keyWhite: '#E4E1D7', keyBlack: '#35382E', keySep: '#C9C6BA', keyLabel: '#626559',
    rulerBg: '#E4E1D7', rulerText: '#53564C', rulerTick: '#B7B5A9', rulerBar: '#35382E',
    playhead: '#4F7D00', loopFill: '#35382E', loopBar: '#515348', selStroke: '#111216',
    noteStroke: 'rgba(20,20,20,0.45)',
    diffDelFill: 'rgba(179,39,30,0.16)', diffDelStroke: 'rgba(179,39,30,0.75)',
    diffAddFill: '#2E7D4F', diffAddStroke: '#2E7D4F',
    diffModStroke: '#8A6D1A',
    ghostFillMod: 'rgba(20,20,20,0.10)', ghostStrokeMod: '#141414',
    ghostFillMove: 'rgba(217,58,43,0.16)', ghostStrokeMove: '#D93A2B',
    ghostFillCreate: 'rgba(46,125,79,0.22)', ghostStrokeCreate: '#2E7D4F',
    residual: 'rgba(20,20,20,0.35)',
    segPhrase: 'rgba(217,58,43,0.22)', segPause: 'rgba(20,20,20,0.10)', segBreath: 'rgba(20,20,20,0.05)',
    selSoft: '#DDE5C6', panelBg: '#ECE9E0', laneLabel: '#686B60',
  },
  dark: {
    rollBg: '#0A0B0D', rowWhite: '#101216', rowBlack: '#0D1015',
    barLine: '#303641', beatLine: '#1B2029',
    keyWhite: '#ECE9E2', keyBlack: '#08090B', keySep: '#303641', keyLabel: '#818A98',
    rulerBg: '#101216', rulerText: '#A6ADB8', rulerTick: '#303641', rulerBar: '#818A98',
    playhead: '#648CFF', loopFill: '#ECE9E2', loopBar: '#A6ADB8', selStroke: '#ECE9E2',
    noteStroke: 'rgba(0,0,0,0.5)',
    diffDelFill: 'rgba(255,80,64,0.22)', diffDelStroke: 'rgba(255,80,64,0.85)',
    diffAddFill: '#3FBF8F', diffAddStroke: '#3FBF8F',
    diffModStroke: '#F5C518',
    ghostFillMod: 'rgba(233,235,236,0.12)', ghostStrokeMod: '#E9EBEC',
    ghostFillMove: 'rgba(255,80,64,0.18)', ghostStrokeMove: '#FF5040',
    ghostFillCreate: 'rgba(63,191,143,0.25)', ghostStrokeCreate: '#3FBF8F',
    residual: 'rgba(233,235,236,0.30)',
    segPhrase: 'rgba(255,80,64,0.30)', segPause: 'rgba(233,235,236,0.12)', segBreath: 'rgba(233,235,236,0.06)',
    selSoft: '#1C2947', panelBg: '#101216', laneLabel: '#818A98',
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
