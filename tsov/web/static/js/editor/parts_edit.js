/* parts_edit.js —— Part 片段手势引擎（总谱 lanes / 单轨 roll 共用）
   UI 手势：拖 Part 顶条 = 移动 ｜ 拖左缘 = 左拉裁剪 ｜ 拖右缘 = 循环延伸/裁剪
            Alt+拖 = 复制到落点
   全部落盘经命令层 move_part / copy_part / resize_part（ADR-0017 同一动作路径）。 */
import { t } from '../i18n.js';
import { bus } from '../events.js';
import { store, tempo, setError, setSelection } from '../state.js';
import { api } from '../api.js';
import { xOf, tOf } from '../geom.js';

const EDGE = 7;        // 左右缘热区（px）
const STRIP = 13;      // Part 顶条高度（px；与 drawPartBands 同口径）
const MIN_LEN = 0.05;  // 最短 Part 长度（秒）

let drag = null;
let sel = null;        // {ti, id}
let selectedIds = [];
let lastDraw = () => {};
let lastCreateGesture = null;

function r6(x) { return Math.round(Number(x) * 1e6) / 1e6; }

/* 设置：音符循环（默认关；开=右缘延伸按原内容 loop，关=只加长不复制） */
function noteLoopEnabled() {
  try { return localStorage.getItem('tsov.noteLoop') === '1'; } catch (e) { return false; }
}

export function partsOf(trk) {
  return (trk && Array.isArray(trk.parts)) ? trk.parts : [];
}
export function partSelOf() { return store.partSelection ? sel : null; }
export function partSelectionOf() { return store.partSelection || null; }
export function clearPartSel() {
  sel = null;
  selectedIds = [];
  store.partSel = null;
  store.partSelection = null;
  bus.dispatch('selection');
  bus.dispatch('partselection');
}
export function isPartDragging() { return !!drag; }
export function partPreviewOf(ti) { return (drag && drag.ti === ti) ? drag.preview : null; }
export function partPreviewFor(ti) {
  if (!drag) return null;
  if (drag.targetTi != null && ti === drag.targetTi) return drag.targetPreview;
  return (drag.ti === ti) ? drag.preview : null;
}
export function partStripH() { return STRIP; }

function partHash(parts) {
  const rows = parts.map((p) => ({
    id: String(p.id), start: Number(p.start) || 0, length: Number(p.length) || 0,
    notes: (p.notes || []).map((n) => [n.start, n.end, n.pitch_midi, n.velocity, n.confidence,
      n.deviation_cents, !!n.is_ornament]),
  }));
  const text = JSON.stringify(rows);
  let h = 2166136261;
  for (let i = 0; i < text.length; i++) h = Math.imul(h ^ text.charCodeAt(i), 16777619);
  return 'pv1-' + (h >>> 0).toString(16).padStart(8, '0');
}

export function publishPartSelection(ti, ids, primaryId) {
  const parts = partsOf(store.score && store.score.tracks[ti]);
  const chosen = new Set((ids || []).map(String));
  const ordered = parts.filter((p) => chosen.has(String(p.id))).map((p) => String(p.id));
  const primary = ordered.includes(String(primaryId)) ? String(primaryId)
    : (ordered.length ? ordered[ordered.length - 1] : null);
  if (!ordered.length || !primary) { clearPartSel(); return null; }
  sel = { ti, id: primary };
  selectedIds = ordered;
  store.partSel = { ...sel };
  store.partSelection = {
    project: store.project,
    track: ti,
    ids: ordered.slice(),
    primary_id: primary,
    content_version: partHash(parts.filter((p) => ordered.includes(String(p.id)))),
    project_revision: store.projectRevision == null ? null : Number(store.projectRevision),
    project_version: store.projectVersion == null ? null : String(store.projectVersion),
  };
  bus.dispatch('selection');
  bus.dispatch('partselection');
  return store.partSelection;
}

export function selectPart(ti, id) { return publishPartSelection(ti, [id], id); }

function togglePartSelection(ti, id) {
  const current = (store.partSelection && store.partSelection.track === ti) ? store.partSelection.ids.slice() : [];
  const at = current.indexOf(String(id));
  if (at >= 0) current.splice(at, 1); else current.push(String(id));
  if (!current.length) { clearPartSel(); return; }
  publishPartSelection(ti, current, id);
}

function rangePartSelection(ti, id) {
  const parts = partsOf(store.score && store.score.tracks[ti]);
  const anchorId = store.partSelection && store.partSelection.track === ti
    ? store.partSelection.primary_id : (sel && sel.ti === ti ? sel.id : id);
  const a = parts.findIndex((p) => String(p.id) === String(anchorId));
  const b = parts.findIndex((p) => String(p.id) === String(id));
  if (a < 0 || b < 0) { selectPart(ti, id); return; }
  publishPartSelection(ti, parts.slice(Math.min(a, b), Math.max(a, b) + 1).map((p) => p.id), id);
}

/* 网格吸附（Alt 只表示复制；网格开关和分度沿用当前设置） */
export function snapPartTime(v) {
  v = Math.max(0, Number(v) || 0);
  if (!(store.snapFrac && store.snapFrac > 0)) return r6(v);
  const beat = 60 / tempo();
  const grid = beat * store.snapFrac;
  return r6(Math.max(0, Math.round(v / grid) * grid));
}

function geom(part) {
  const x0 = xOf(part.start);
  const w = Math.max(8, (Number(part.length) || 0) * store.view.pxPerSec);
  return { x0, w, x1: x0 + w };
}

/* 命中：Part 整块（总谱用 bodyH；单轨可传 header 高，保留音符编辑） */
export function partHitBand(ti, offX, offY, yTop, hitH = STRIP) {
  const trk = store.score && store.score.tracks[ti];
  if (!trk || trk.kind === 'audio') return null;
  if (offY < yTop - 2 || offY > yTop + hitH + 2) return null;
  const list = (drag && drag.ti === ti) ? drag.preview : partsOf(trk);
  for (let idx = list.length - 1; idx >= 0; idx--) {
    const p = list[idx];
    if (String(p.id || '').startsWith('__')) continue;   // 复制预览不参与命中
    const g = geom(p);
    if (offX < g.x0 - 2 || offX > g.x1 + 2) continue;
    let zone = 'move';
    if (Math.abs(offX - g.x0) <= EDGE) zone = 'trim-in';
    else if (Math.abs(offX - g.x1) <= EDGE) zone = 'trim-out';
    return { idx, part: p, zone };
  }
  return null;
}

export function beginPartDrag(ti, hit, e, drawFn, laneResolver = null) {
  const trk = store.score && store.score.tracks[ti];
  if (!trk) return;
  const base = partsOf(trk).map((p) => ({ ...p, notes: (p.notes || []).map((n) => ({ ...n })) }));
  const orig = base.find((p) => String(p.id) === String(hit.part.id));
  if (!orig) return;
  if ((e.ctrlKey || e.metaKey) && !e.altKey) { togglePartSelection(ti, orig.id); return; }
  const stretch = !!e.shiftKey && hit.zone !== 'move' && trk.kind !== 'audio';
  if (stretch && !(orig.length > 0)) return;
  if (e.shiftKey && !stretch) { rangePartSelection(ti, orig.id); return; }
  if (store.viewMode === 'single' && store.tool === 'scissors' && hit.zone === 'move' && !e.altKey) {
    splitPartAt(ti, orig.id, tOf(e.offsetX));
    return;
  }
  if (!store.partSelection || store.partSelection.track !== ti
      || !store.partSelection.ids.includes(String(orig.id))) {
    publishPartSelection(ti, [orig.id], orig.id);
  }
  const selected = hit.zone === 'move' ? selectedIds.slice() : [String(orig.id)];
  const origins = base.filter((p) => selected.includes(String(p.id)));
  if (!origins.length) origins.push(orig);
  drag = {
    ti, stretch, mode: hit.zone, idx: hit.idx, orig, origins, base, preview: base,
    project: store.project, version: store.projectVersion,
    startX: e.clientX, startY: e.clientY, startT: orig.start,
    copy: !!e.altKey && hit.zone === 'move', linked: !!e.altKey && !!(e.ctrlKey || e.metaKey),
    moved: false, delta: 0,
    laneResolver, targetTi: null, targetPreview: null,
  };
  setSelection(ti, []);
  if (typeof drawFn === 'function') lastDraw = drawFn;
}

export function beginPartCreate(ti, e, drawFn, laneResolver = null) {
  const trk = store.score && store.score.tracks[ti];
  if (!trk || trk.kind === 'audio' || !store.project) return;
  const start = snapPartTime(tOf(e.offsetX));
  const defaultLength = Math.max(MIN_LEN, 60 / tempo());
  const base = partsOf(trk).map((p) => ({ ...p, notes: (p.notes || []).map((n) => ({ ...n })) }));
  drag = {
    ti, mode: 'create', idx: -1, orig: { id: '__part_create__', start, length: defaultLength, notes: [] },
    project: store.project, version: store.projectVersion,
    origins: [], base, preview: base,
    startX: e.clientX, startY: e.clientY, startT: start,
    lastX: e.clientX, lastY: e.clientY,
    clickCreates: Number(e.detail) >= 2,
    copy: false, linked: false, moved: false, delta: 0,
    laneResolver, targetTi: null, targetPreview: null,
  };
  if (typeof drawFn === 'function') lastDraw = drawFn;
  updatePartDrag(e);
}

export function updatePartDrag(e) {
  const d = drag;
  if (!d) return;
  d.lastX = e.clientX;
  d.lastY = e.clientY;
  const dt = (e.clientX - d.startX) / store.view.pxPerSec;
  const dy = e.clientY - d.startY;
  if (Math.abs(dt) > 0.002 || Math.abs(dy) > 2) d.moved = true;
  const o = d.orig;
  if (d.mode === 'create') {
    const end = Math.max(d.startT + MIN_LEN, snapPartTime(tOf(e.offsetX)));
    d.preview = d.base.concat([{ id: '__part_create__', start: d.startT,
      length: r6(end - d.startT), notes: [] }]);
    lastDraw();
    return;
  }
  const end = o.start + o.length;
  let part = { ...o };
  if (d.mode === 'move') {
    part.start = snapPartTime(o.start + dt);
    d.delta = part.start - o.start;
  } else if (d.mode === 'trim-in') {
    part.start = Math.min(snapPartTime(o.start + dt), end - MIN_LEN);
    part.length = Math.max(MIN_LEN, end - part.start);
  } else if (d.mode === 'trim-out') {
    const e2 = Math.max(part.start + MIN_LEN, snapPartTime(end + dt));
    part.length = Math.max(MIN_LEN, e2 - part.start);
  }
  if (d.stretch) {
    part.start = r6(Math.max(0, part.start));
    part.length = r6(d.mode === 'trim-in' ? end - part.start : part.length);
    part.notes = o.notes.map(n => ({ ...n, start: r6(n.start / o.length * part.length),
      end: r6(n.end / o.length * part.length) }));
    store.partStretch = { track: d.ti, part: o.id, start: part.start, length: part.length };
  }
  if (d.mode === 'move' && d.copy) {
    // Alt 复制时保留原片段；每个选中片段沿同一位移预览。
    d.preview = d.base.concat(d.origins.map((source, i) => ({
      ...source, id: `__part_copy_${i}__`, start: r6(source.start + d.delta),
    })));
  } else {
    const movingIds = new Set(d.origins.map((x) => String(x.id)));
    d.preview = d.base.map((item) => {
      if (d.mode === 'move' && movingIds.has(String(item.id))) {
        return { ...item, start: r6(item.start + d.delta) };
      }
      return String(item.id) === String(o.id) ? part : item;
    });
  }
  /* 跨轨拖移/复制：鼠标纵向进入另一条 MIDI 轨 */
  d.targetTi = null;
  d.targetPreview = null;
  if (d.mode === 'move' && typeof d.laneResolver === 'function') {
    const target = d.laneResolver(e.offsetY);
    if (target >= 0 && target !== d.ti) {
      const tr = store.score.tracks[target];
      if (tr && tr.kind !== 'audio') {
        d.targetTi = target;
        d.targetPreview = d.origins.map((source, i) => ({
          ...source, id: `__part_target_${i}__`, start: r6(source.start + d.delta),
        }));
      }
    }
  }
  lastDraw();
}

export function stretchNotes(ti) {
  if (!drag?.stretch || drag.ti !== ti) return null;
  return drag.preview.flatMap(p => p.notes.map(n => ({
    ...n, start: p.start + n.start, end: p.start + n.end,
  })));
}

function cancelPartDrag() {
  if (!drag) return;
  drag = null;
  store.partStretch = null;
  lastDraw?.();
}

export async function finishPartDrag() {
  const d = drag;
  drag = null;
  store.partStretch = null;
  const fn = lastDraw;
  if (!d || !store.project) { if (fn) fn(); return; }
  if (d.project !== store.project || d.version !== store.projectVersion) {
    clearPartSel();
    if (fn) fn();
    setError(t('工程已变化，请重新选择片段'));
    return;
  }
  if (d.mode === 'create') {
    if (!d.moved && !d.clickCreates) { if (fn) fn(); return; }
    const ghost = d.preview.find((p) => p.id === '__part_create__') || d.orig;
    const length = Math.max(MIN_LEN, r6(d.moved ? ghost.length : 60 / tempo()));
    const cmd = { op: 'add_part', track: d.ti,
      value: { part: { start: r6(d.startT), length, notes: [] } } };
    try {
      const r = await api.postBatch(store.project, t('新建片段'), [cmd], null, d.version);
      if (!r.applied) setError(t('被拒：') + (r.errors || []).join('；'));
      else {
        lastCreateGesture = { ti: d.ti, x: d.lastX, y: d.lastY, at: Date.now() };
        bus.dispatch('toast', t('已新建空片段'));
      }
    } catch (e) { setError(e.message); }
    if (fn) fn();
    return;
  }
  if (!d.moved) { if (fn) fn(); return; }
  const o = d.orig;
  let label = '';
  let commands = [];
  if (d.mode === 'move') {
    if (d.copy) {
      label = t('复制片段');
      commands = d.origins.map((source) => ({ op: 'copy_part', track: d.ti, value: {
        part: source.id, target_track: d.targetTi == null ? d.ti : d.targetTi,
        start: r6(source.start + d.delta), length: r6(source.length), linked: d.linked,
      } }));
    } else if (d.targetTi != null) {
      label = t('跨轨移动片段');
      commands = d.origins.map((source) => ({ op: 'move_part_to_track', track: d.ti,
        value: { part: source.id, target_track: d.targetTi, start: r6(source.start + d.delta) } }));
    } else {
      label = t('移动片段');
      commands = d.origins.map((source) => ({ op: 'move_part', track: d.ti,
        value: { part: source.id, start: r6(source.start + d.delta) } }));
    }
  } else {
    const p = d.preview.find((x) => String(x.id) === String(o.id));
    if (!p) { if (fn) fn(); return; }
    if (d.stretch && r6(p.length) === r6(o.length) && r6(p.start) === r6(o.start)) {
      if (fn) fn();
      return;
    }
    label = d.stretch ? t('拉伸片段') : d.mode === 'trim-in' ? t('裁剪片段') : t('延伸片段');
    commands = [d.stretch
      ? { op: 'resize_part', track: d.ti,
          value: { part: o.id, start: r6(p.start), length: r6(p.length), mode: 'stretch' } }
      : d.mode === 'trim-in'
      ? { op: 'resize_part', track: d.ti,
          value: { part: o.id, start: r6(p.start), length: r6(p.length), mode: 'crop' } }
      : { op: 'resize_part', track: d.ti,
          value: { part: o.id, length: r6(p.length),
            mode: p.length > o.length ? (noteLoopEnabled() ? 'loop' : 'crop') : 'crop' } }];
  }
  try {
    const r = await api.postBatch(store.project, label, commands, null, d.version);
    if (!r.applied) setError(t('被拒：') + (r.errors || []).join('；'));
    else {
      if (d.targetTi != null && !d.copy) clearPartSel();
      bus.dispatch('toast', label + (d.mode === 'move' ? ' @ ' + r6(o.start + d.delta).toFixed(2) + 's' : ''));
    }
  } catch (e) {
    setError(e.message);
  }
  if (fn) fn();
}

export function wasPartCreateGesture(ti, e) {
  const g = lastCreateGesture;
  return !!(g && Date.now() - g.at < 550 && g.ti === ti
    && Math.abs(g.x - e.clientX) < 12 && Math.abs(g.y - e.clientY) < 12);
}

/* Part 背景绘制（Cubase 心智）：
   - **单层浅色块**：整轨同色淡背景，从上到下；叠在音符下面
   - 不再分 header/body 深浅层；只在左上写 P 标签，左右缘整高把手
   - 叠置 Part：半透明叠加 + 独立描边/标签，音符仍画在其上
   o={list,col,yTop,h,bodyY,bodyH,selId,inDrag,p,v,xLo,xHi} */
export function drawPartBands(ctx, o) {
  const v = o.v || store.view;
  const p = o.p;
  const headH = o.h || STRIP;
  const bodyY = (o.bodyY != null) ? o.bodyY : o.yTop;
  const bodyH = Math.max(headH, o.bodyH || headH);
  (o.list || []).forEach((part, idx) => {
    const g = geom(part);
    if (g.x1 < o.xLo || g.x0 > o.xHi) return;
    const isPreview = String(part.id || '').startsWith('__');
    const isSel = part.id === o.selId || (Array.isArray(o.selIds) && o.selIds.includes(String(part.id)));

    /* 单层极浅 Part 背景（在音符下面，让位给音符前景） */
    ctx.fillStyle = o.col;
    ctx.globalAlpha = isPreview ? 0.14 : (o.inDrag ? 0.14 : (isSel ? 0.12 : 0.07));
    if (ctx.roundRect) {
      ctx.beginPath();
      ctx.roundRect(g.x0, bodyY, g.w, bodyH, 4);
      ctx.fill();
    } else {
      ctx.fillRect(g.x0, bodyY, g.w, bodyH);
    }
    /* 3px 顶部彩条 */
    ctx.fillStyle = isPreview ? p.playhead : o.col;
    ctx.globalAlpha = 0.82;
    ctx.fillRect(g.x0, bodyY, g.w, 3);
    ctx.globalAlpha = 1;
    ctx.strokeStyle = isPreview ? p.playhead : (isSel ? p.selStroke : o.col);
    ctx.globalAlpha = isPreview ? 0.55 : (isSel ? 0.9 : 0.55);
    if (ctx.roundRect) {
      ctx.beginPath();
      ctx.roundRect(g.x0 + 0.5, bodyY + 0.5, Math.max(2, g.w) - 1, bodyH - 1, 3.5);
      ctx.stroke();
    } else {
      ctx.strokeRect(g.x0 + 0.5, bodyY + 0.5, Math.max(2, g.w) - 1, bodyH - 1);
    }
    ctx.globalAlpha = 1;

    /* 左右缘把手（仅选中 / 拖拽 / 预览时显露，静态降噪） */
    if (isPreview || o.inDrag || isSel) {
      ctx.fillStyle = isPreview ? p.playhead : o.col;
      ctx.globalAlpha = 0.70;
      ctx.fillRect(g.x0, bodyY, 3, bodyH);
      ctx.fillRect(Math.max(g.x0 + 3, g.x1 - 3), bodyY, 3, bodyH);
      ctx.globalAlpha = 1;
    }

    if (g.w > 24 && !isPreview) {
      ctx.fillStyle = p.laneLabel;
      ctx.font = '10px "Microsoft YaHei UI","PingFang SC",system-ui,sans-serif';
      ctx.fillText('P' + (idx + 1), g.x0 + 6, bodyY + Math.min(headH, bodyH) - 3);
    }
  });
}

function selectedPartRows() {
  if (!store.partSelection || !store.score) return [];
  const ti = store.partSelection.track;
  const track = store.score.tracks[ti];
  if (!track || !Array.isArray(track.parts)) return [];
  const ids = new Set(store.partSelection.ids.map(String));
  return track.parts.filter((p) => ids.has(String(p.id))).map((part) => ({ ti, part }));
}

export async function deleteSelectedPart() {
  const rows = selectedPartRows();
  if (!rows.length || !store.project) return false;
  try {
    const r = await api.postBatch(store.project, t('删除片段'), rows.map(({ ti, part }) =>
      ({ op: 'delete_part', track: ti, value: { part: part.id } })), null);
    if (!r.applied) { setError(t('被拒：') + (r.errors || []).join('；')); return false; }
    clearPartSel();
    lastDraw();
    return true;
  } catch (err) { setError(err.message); return false; }
}

export async function duplicateSelectedParts(linked = false) {
  const rows = selectedPartRows();
  if (!rows.length || !store.project) return false;
  const lo = Math.min(...rows.map(({ part }) => Number(part.start) || 0));
  const hi = Math.max(...rows.map(({ part }) => (Number(part.start) || 0) + (Number(part.length) || 0)));
  const offset = Math.max(MIN_LEN, hi - lo);
  try {
    const r = await api.postBatch(store.project, linked ? t('关联复制片段') : t('复制片段'),
      rows.map(({ ti, part }) => ({ op: 'copy_part', track: ti, value: {
        part: part.id, start: r6(Number(part.start) + offset), length: r6(part.length), linked: !!linked,
      } })), null);
    if (!r.applied) { setError(t('被拒：') + (r.errors || []).join('；')); return false; }
    bus.dispatch('toast', linked ? t('已关联复制片段') : t('已复制片段'));
    lastDraw();
    return true;
  } catch (err) { setError(err.message); return false; }
}

export async function mergeSelectedParts() {
  const rows = selectedPartRows();
  if (rows.length < 2 || !store.project) return false;
  const ti = rows[0].ti;
  const keep = store.partSelection.primary_id;
  try {
    const r = await api.postBatch(store.project, t('合并片段'), [{
      op: 'merge_parts', track: ti,
      value: { parts: rows.map(({ part }) => part.id), keep_part: keep },
    }], null);
    if (!r.applied) { setError(t('被拒：') + (r.errors || []).join('；')); return false; }
    selectPart(ti, keep);
    bus.dispatch('toast', t('已合并片段'));
    lastDraw();
    return true;
  } catch (err) { setError(err.message); return false; }
}

export async function splitPartAt(ti, id, at) {
  if (!store.project) return false;
  const part = partsOf(store.score && store.score.tracks[ti]).find((p) => String(p.id) === String(id));
  if (!part) return false;
  try {
    const r = await api.postBatch(store.project, t('切分片段'), [{ op: 'split_part', track: ti,
      value: { part: id, at: r6(snapPartTime(at)) } }], null);
    if (!r.applied) { setError(t('被拒：') + (r.errors || []).join('；')); return false; }
    selectPart(ti, id);
    bus.dispatch('toast', t('已切分片段'));
    lastDraw();
    return true;
  } catch (err) { setError(err.message); return false; }
}

let partMenu = null;
export function openPartMenu(ti, id, x, y, splitTime = null) {
  if (!store.project) return;
  if (!store.partSelection || store.partSelection.track !== ti
      || !store.partSelection.ids.includes(String(id))) selectPart(ti, id);
  if (partMenu) partMenu.remove();
  partMenu = document.createElement('div');
  partMenu.className = 'note-menu';
  const project = store.project, version = store.projectVersion;
  const add = (label, run) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.addEventListener('click', async () => {
      if (partMenu) partMenu.remove();
      partMenu = null;
      document.removeEventListener('mousedown', close, true);
      if (project !== store.project || version !== store.projectVersion) return;
      await run();
    });
    partMenu.appendChild(button);
  };
  const rows = selectedPartRows();
  if (rows.length === 1 && Number.isFinite(splitTime)) {
    const p = rows[0].part;
    const cut = snapPartTime(splitTime);
    if (cut > p.start && cut < p.start + p.length) {
      add(t('在此切分片段'), () => splitPartAt(ti, id, cut));
    }
  }
  add(t('向后复制片段'), () => duplicateSelectedParts(false));
  add(t('关联复制到后方'), () => duplicateSelectedParts(true));
  if (rows.length > 1) add(t('合并所选片段'), () => mergeSelectedParts());
  add(t('删除所选片段'), () => deleteSelectedPart());
  partMenu.style.left = Math.min(x, window.innerWidth - 190) + 'px';
  partMenu.style.top = Math.min(y, window.innerHeight - 180) + 'px';
  document.body.appendChild(partMenu);
  const close = (event) => {
    if (partMenu && !partMenu.contains(event.target)) {
      partMenu.remove(); partMenu = null;
      document.removeEventListener('mousedown', close, true);
    }
  };
  document.addEventListener('mousedown', close, true);
}

/* 模块级 mouseup：视图只需在 mousedown 启动；松手统一提交（Delete/Backspace 统一走 keymap.js） */
if (typeof window !== 'undefined') {
  window.addEventListener('blur', cancelPartDrag);
  window.addEventListener('pointercancel', cancelPartDrag);
  window.addEventListener('keydown', e => {
    if (e.key === 'Escape' && drag) {
      e.preventDefault();
      e.stopImmediatePropagation();
      cancelPartDrag();
    }
  }, true);
  window.addEventListener('mouseup', () => { if (drag) finishPartDrag(); });
}

bus.on('state', () => {
  const current = store.partSelection;
  if (!current || !Array.isArray(current.ids) || !current.ids.length) {
    sel = null;
    selectedIds = [];
  } else {
    sel = { ti: current.track, id: current.primary_id };
    selectedIds = current.ids.slice();
  }
});
