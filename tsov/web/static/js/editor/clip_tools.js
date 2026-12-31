/* Arrangement selection is project-local. Persist only EditBatch commands. */
import { store, audioClipsOf, setError, setSelection, setSelectedTracks } from '../state.js';
import { t } from '../i18n.js';
import { api } from '../api.js';
import { bus } from '../events.js';
import { xOf, tOf } from '../geom.js';
import { partsOf, publishPartSelection, clearPartSel, snapPartTime, duplicateSelectedParts } from './parts_edit.js';
import { clearSel, spanOf, r6 } from './audio_edit.js';

const modes = [
  ['smart', '指针', 'mouse-pointer-2', '1'], ['range', '框选', 'box-select', '2'],
  ['scissors', '剪刀', 'scissors', '3'], ['glue', '胶水', 'link-2', '4'],
  ['eraser', '橡皮', 'eraser', '5'],
];
const edits = [
  ['cut', '剪切', 'clip-cut', 'Ctrl+X'], ['copy', '复制', 'clip-copy', 'Ctrl+C'],
  ['paste', '粘贴', 'clip-paste', 'Ctrl+V'], ['duplicate', '再制', 'layers', 'Ctrl+D'],
  ['delete', '删除', 'trash-2', 'Delete'],
];
const hints = {
  smart: '拖动片段，Ctrl 增减选择，Shift 连选',
  range: '拖框选择多轨片段，按住 Ctrl 追加',
  scissors: '点击切分，按住 Alt 取消吸附',
  glue: '点击合并右邻或所选片段，跨素材音频将生成新文件',
  eraser: '点击删除一个片段',
  paste: '从播放头粘贴，点左侧轨道可指定起始轨',
};
const $ = id => document.getElementById(id);
const key = r => r.track + ':' + r.id;
const ref = ({ track, kind, id }) => ({ track, kind, id });
const group = list => {
  const map = new Map();
  for (const item of list) {
    if (!map.has(item.track)) map.set(item.track, []);
    map.get(item.track).push(item);
  }
  return map;
};
let clipboard = [], project, gesture, canvas, geometry, busy = false, menu;
function rows(track) {
  const tr = store.score?.tracks[track];
  if (!tr) return [];
  if (tr.kind === 'audio') return audioClipsOf(tr).map((item, i) => ({
    track, kind: 'audio', id: item.clip_id || '@' + i, item, start: item.start,
  }));
  return partsOf(tr).map(item => ({ track, kind: 'midi', id: item.id, item, start: item.start }));
}
const span = row => row.kind === 'audio' ? spanOf(row.item) : row.item.length;
const byTime = (a, b) => a.start - b.start;
function allRows() {
  return (store.score?.tracks || []).flatMap((_, i) => geometry.visible(i) ? rows(i) : []);
}
function selected() {
  const list = [];
  for (const [ti, refs] of group(store.clipSelection)) {
    const ids = new Set(refs.map(r => r.id));
    list.push(...rows(ti).filter(r => ids.has(r.id)));
  }
  return list;
}
export function selectedIds(ti) {
  return store.clipSelection.filter(r => r.track === ti).map(r => r.id);
}
function select(list) {
  clearSel();
  const refs = [...new Map(list.map(r => [key(r), ref(r)])).values()];
  const primary = refs.at(-1);
  if (primary) {
    setSelection(primary.track, []);
    setSelectedTracks([...new Set(refs.map(r => r.track))]);
  }
  store.clipSelection = refs;
  if (primary?.kind === 'midi' && refs.every(r => r.track === primary.track))
    publishPartSelection(primary.track, refs.map(r => r.id), primary.id);
  else clearPartSel();
}
function remember(list) {
  clipboard = structuredClone(list);
  store.clipClipboardCount = list.length;
  render();
}
function fail(msg) { setError(t(msg)); return false; }
async function apply(label, commands) {
  if (busy || !commands.length || !store.project) return false;
  const name = store.project;
  busy = true;
  render();
  try {
    const result = await api.postBatch(name, t(label), commands, null, store.projectVersion);
    if (store.project !== name) return false;
    if (!result.applied || result.errors?.length) return fail((result.errors || []).join('；') || '操作失败');
    setError('');
    select([]);
    bus.dispatch('toast', t(label));
    return true;
  } catch (err) { return fail(err.message); }
  finally { busy = false; render(); }
}
function replacement(ti, clips) {
  return { op: 'set_audio_clips', track: ti, value: { clips } };
}
function without(list) {
  const commands = [];
  for (const [ti, items] of group(list)) {
    if (items[0].kind === 'midi') {
      for (const r of items) commands.push({ op: 'delete_part', track: ti, value: { part: r.id } });
    } else {
      const ids = new Set(items.map(r => r.id));
      commands.push(replacement(ti, rows(ti).filter(r => !ids.has(r.id)).map(r => r.item)));
    }
  }
  return commands;
}
function validTarget(list, shift) {
  return list.every(r => {
    const dest = store.score.tracks[r.track + shift];
    return dest && (dest.kind === 'audio') === (r.kind === 'audio') && !dest.freeze;
  });
}
function paste(list, dt, shift, label) {
  if (!validTarget(list, shift)) return fail('目标轨类型不匹配、已冻结或超出范围');
  return apply(label, list.map(r => {
    const start = r6(r.start + dt), track = r.track + shift;
    if (r.kind === 'audio') return { op: 'add_audio_clip', track, value: { ...r.item, clip_id: '', start } };
    return { op: 'add_part', track, value: { part: { ...r.item, id: '', start, preserve_length: true } } };
  }));
}
function merge(list) {
  const commands = [];
  for (const [track, items] of group(list)) {
    if (items.length < 2) return fail('合并时每轨至少选两个片段');
    const ids = items.map(r => r.id);
    commands.push(items[0].kind === 'audio'
      ? { op: 'merge_audio_clips', track, value: { clip_ids: ids } }
      : { op: 'merge_parts', track, value: { parts: ids } });
  }
  return apply('合并所选片段', commands);
}
function split(row, time, free) {
  const at = free ? r6(time) : snapPartTime(time);
  const length = span(row);
  if (length == null || at <= row.start + .001 || at >= row.start + length - .001)
    return fail('切点须在片段内部，可按住 Alt 取消吸附');
  return apply('切分片段', [row.kind === 'audio'
    ? { op: 'split_audio_clip', track: row.track, value: { clip_id: row.item.clip_id, at } }
    : { op: 'split_part', track: row.track, value: { part: row.id, at } }]);
}
export async function action(id) {
  if (busy || !store.project || store.viewMode !== 'lanes') return false;
  if (modes.some(m => m[0] === id)) {
    gesture = null;
    store.clipTool = id;
    render();
    geometry.draw();
    return true;
  }
  if (id === 'all') { select(allRows()); return true; }
  if (id === 'paste') {
    if (!clipboard.length) return false;
    const top = Math.min(...clipboard.map(r => r.track));
    const shift = store.clipSelection.length || store.selectedTracks.size !== 1 ? 0 : [...store.selectedTracks][0] - top;
    return paste(clipboard, store.playhead - Math.min(...clipboard.map(r => r.start)), shift, '粘贴片段');
  }
  const list = selected();
  if (!list.length) return false;
  if (id === 'copy') {
    remember(list);
    bus.dispatch('toast', t('已复制 {n} 个片段', { n: list.length }));
    return true;
  }
  if (id === 'cut' || id === 'delete') {
    const ok = await apply(id === 'cut' ? '剪切片段' : '删除所选片段', without(list));
    if (ok && id === 'cut') remember(list);
    return ok;
  }
  if (id === 'merge') return merge(list);
  if (id === 'duplicate') {
    if (list.some(r => span(r) == null)) return fail('正在读取音频时长');
    const dt = Math.max(...list.map(r => r.start + span(r))) - Math.min(...list.map(r => r.start));
    return paste(list, dt, 0, '向后复制片段');
  }
  return false;
}

function render() {
  const bar = $('clip-bar');
  bar.hidden = !store.project || store.viewMode !== 'lanes';
  if (bar.hidden) return;
  const count = store.clipSelection.length;
  for (const b of bar.querySelectorAll('[data-clip]')) {
    const id = b.dataset.clip;
    const mode = modes.some(m => m[0] === id);
    b.disabled = busy || (!mode && !(id === 'paste' ? clipboard.length : count));
    if (mode) {
      b.classList.toggle('on', store.clipTool === id);
      b.setAttribute('aria-pressed', String(store.clipTool === id));
    }
  }
  $('clip-count').textContent = count ? t('{n} 段 · {m} 轨', { n: count, m: group(store.clipSelection).size })
    : t('Ctrl 多选 · Shift 连选');
}
export function cancel() {
  if (menu) { closeMenu(); return true; }
  if (gesture || store.clipTool !== 'smart') { action('smart'); return true; }
  if (store.clipSelection.length) { select([]); return true; }
  return false;
}
export function register(reg) {
  for (const [id, label, , keys] of [...modes, ...edits.slice(0, 3), ['all', '全选片段', '', 'Ctrl+A']]) {
    reg({ id: 'clips_' + id, keys, ctx: 'lanes', group: t('片段编辑'), label: t(label), run: () => action(id) });
  }
}
function closeMenu() {
  menu?.remove(); menu = null;
  document.removeEventListener('mousedown', dismiss, true);
}
function dismiss(e) { if (!menu?.contains(e.target)) closeMenu(); }
export function context(e, ti, hit) {
  const row = rows(ti)[hit.idx];
  if (!row) return;
  e.preventDefault();
  if (!store.clipSelection.some(r => key(r) === key(row))) select([row]);
  closeMenu();
  menu = document.createElement('div');
  menu.className = 'note-menu';
  const add = (label, run) => {
    const b = document.createElement('button');
    b.textContent = t(label);
    b.onclick = () => { closeMenu(); run(); };
    menu.appendChild(b);
  };
  const at = tOf(e.offsetX);
  if (store.clipSelection.length === 1) add('在此切分片段', () => split(row, at, e.altKey));
  add('剪切片段', () => action('cut'));
  add('复制片段', () => action('copy'));
  if (clipboard.length) add('粘贴片段', () => action('paste'));
  add('向后复制片段', () => action('duplicate'));
  if (row.kind === 'midi' && store.partSelection?.track === ti)
    add('关联复制到后方', () => duplicateSelectedParts(true));
  if (store.clipSelection.length > 1) add('合并所选片段', () => action('merge'));
  add('删除所选片段', () => action('delete'));
  document.body.appendChild(menu);
  menu.style.left = Math.max(0, Math.min(e.clientX, window.innerWidth - menu.offsetWidth)) + 'px';
  menu.style.top = Math.max(0, Math.min(e.clientY, window.innerHeight - menu.offsetHeight)) + 'px';
  document.addEventListener('mousedown', dismiss, true);
}

function rect(row, dt = 0, shift = 0) {
  const band = geometry.band(row.track + shift);
  return { x: xOf(row.start + dt), y: band.yTop, w: Math.max(3, (span(row) ?? 3) * store.view.pxPerSec), h: band.hh };
}
function inBox(d) {
  const a = Math.min(d.x, d.x1), b = Math.max(d.x, d.x1);
  const top = Math.min(d.y, d.y1), bottom = Math.max(d.y, d.y1);
  return d.list.filter(row => {
    const r = rect(row);
    return r.x < b && r.x + r.w > a && r.y < bottom && r.y + r.h > top;
  });
}
function begin(e, options) {
  gesture = { x: e.offsetX, y: e.offsetY, x1: e.offsetX, y1: e.offsetY,
    version: store.projectVersion, ...options };
  canvas.style.cursor = options.box ? 'crosshair' : 'grabbing';
}
// Return false for the existing trim, fade, stretch and single-item drag engines.
export function down(e, ti, hit) {
  if (busy) return true;
  const ctrl = e.ctrlKey || e.metaKey;
  const tool = store.clipTool;
  if (tool === 'range') {
    begin(e, { box: true, list: allRows(), base: ctrl || e.shiftKey ? store.clipSelection : [] });
    return true;
  }
  if (!hit) {
    select([]);
    return tool !== 'smart';
  }
  const row = rows(ti)[hit.idx];
  const has = store.clipSelection.some(r => key(r) === key(row));
  if (tool === 'scissors' || (row.kind === 'audio' && e.altKey && hit.zone !== 'trim-out')) {
    split(row, tOf(e.offsetX), e.altKey);
    return true;
  }
  if (tool === 'eraser') { apply('删除片段', without([row])); return true; }
  if (tool === 'glue') {
    if (has && store.clipSelection.length > 1) merge(selected());
    else {
      const ordered = rows(ti).sort(byTime);
      const next = ordered[ordered.findIndex(r => r.id === row.id) + 1];
      if (next) merge([row, next]); else fail('右侧没有可合并的片段');
    }
    return true;
  }
  if (ctrl && !e.altKey) {
    select(has ? store.clipSelection.filter(r => key(r) !== key(row)) : [...store.clipSelection, row]);
    return true;
  }
  if (e.shiftKey && !(row.kind === 'midi' && hit.zone !== 'move')) {
    const anchor = store.clipSelection.at(-1) || row;
    const list = allRows().sort((a, b) => a.track - b.track || byTime(a, b));
    const i = list.findIndex(r => key(r) === key(anchor)), j = list.findIndex(r => key(r) === key(row));
    select(i < 0 || j < 0 ? [row] : list.slice(Math.min(i, j), Math.max(i, j) + 1));
    return true;
  }
  if (has && store.clipSelection.length > 1 && hit.zone === 'move' &&
      (row.kind === 'audio' || group(store.clipSelection).size > 1)) {
    begin(e, { list: selected(), origin: row, copy: e.altKey });
    return true;
  }
  if (!has || hit.zone !== 'move') select([row]);
  return false;
}
function move(e) {
  const d = gesture;
  if (!d) return;
  const bounds = canvas.getBoundingClientRect();
  d.x1 = e.clientX - bounds.left;
  d.y1 = e.clientY - bounds.top;
  if (!d.box) {
    const min = Math.min(...d.list.map(r => r.start));
    d.dt = Math.max(-min, snapPartTime(d.origin.start + (d.x1 - d.x) / store.view.pxPerSec) - d.origin.start);
    const lane = geometry.at(d.y1);
    d.shift = lane < 0 ? 0 : lane - d.origin.track;
    d.valid = validTarget(d.list, d.shift);
  }
  geometry.draw();
}
function finish(e) {
  const d = gesture;
  if (!d) return;
  move(e);
  gesture = null;
  geometry.draw();
  if (d.version !== store.projectVersion) return;
  if (d.box) return select([...d.base, ...inBox(d)]);
  if (Math.hypot(d.x1 - d.x, d.y1 - d.y) < 3) return;
  if (!d.valid) return fail('目标轨类型不匹配、已冻结或超出范围');
  if (d.copy) return paste(d.list, d.dt, d.shift, '复制片段');
  const commands = [];
  const audio = new Map();
  function audioAt(ti) {
    if (!audio.has(ti)) audio.set(ti, audioClipsOf(store.score.tracks[ti]));
    return audio.get(ti);
  }
  for (const r of d.list) {
    const track = r.track, target = track + d.shift, start = r6(r.start + d.dt);
    if (r.kind === 'midi') {
      commands.push({ op: d.shift ? 'move_part_to_track' : 'move_part', track,
        value: { part: r.id, start, target_track: target } });
    } else {
      const src = audioAt(track);
      const i = src.findIndex(c => c.clip_id === r.item.clip_id);
      if (i < 0) return fail('工程已变化，请重新选择片段');
      src.splice(i, 1);
      audioAt(target).push({ ...r.item, start });
    }
  }
  for (const [ti, clips] of audio) commands.push(replacement(ti, clips));
  apply('移动片段', commands);
}
export function overlay(ctx) {
  const d = gesture;
  if (!d) return;
  ctx.save();
  ctx.fillStyle = d.valid === false ? '#ed655532' : '#55b8fb33';
  ctx.strokeStyle = d.valid === false ? '#ed6555' : '#52b6fa';
  ctx.lineWidth = 1.5;
  const box = (x, y, w, h) => { ctx.fillRect(x, y, w, h); ctx.strokeRect(x, y, w, h); };
  if (d.box) {
    box(d.x, d.y, d.x1 - d.x, d.y1 - d.y);
    for (const r of inBox(d)) {
      const b = rect(r);
      ctx.strokeRect(b.x, b.y, b.w, b.h);
    }
  } else if (d.dt != null) {
    for (const r of d.list) {
      const b = rect(r, d.dt, d.valid ? d.shift : 0);
      box(b.x, b.y, b.w, b.h);
    }
  }
  ctx.restore();
}
export function init(el, layout) {
  canvas = el;
  geometry = layout;
  for (const [id, label, icon, shortcut] of [...modes, ...edits]) {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.clip = id;
    b.className = 'tool-btn';
    b.title = t(label) + ' · ' + shortcut + (hints[id] ? ' — ' + t(hints[id]) : '');
    b.setAttribute('aria-label', t(label));
    b.innerHTML = '<svg class="ic" aria-hidden="true"><use href="icons.svg#' + icon + '"/></svg><span class="clip-caption"></span>';
    b.lastChild.textContent = t(label);
    b.onclick = () => action(id);
    $(modes.some(m => m[0] === id) ? 'clip-modes' : 'clip-ops').appendChild(b);
  }
  const grid = $('clip-grid'), snap = $('clip-snap');
  grid.innerHTML = $('tl-grid').innerHTML;
  for (const [input, target] of [[grid, $('tl-grid')], [snap, $('tl-snap')]]) {
    input.onchange = () => {
      if (input === grid) target.value = input.value; else target.checked = input.checked;
      target.dispatchEvent(new Event('change'));
      input.blur();
    };
  }
  function syncGrid() {
    snap.checked = !!store.snapFrac;
    grid.value = store.snapGrid || '16';
  }
  syncGrid();
  bus.on('view', syncGrid);
  bus.on('state', () => {
    if (project !== store.project) { project = store.project; gesture = null; remember([]); }
    if (gesture && gesture.version !== store.projectVersion) gesture = null;
    closeMenu();
    render();
  });
  bus.on('viewmode', () => { gesture = null; closeMenu(); render(); });
  bus.on('selection', render);
  window.addEventListener('mousemove', move);
  window.addEventListener('mouseup', finish);
  window.addEventListener('blur', () => { gesture = null; geometry.draw(); });
  render();
}
