/* dock.js —— 下方面板：效果器 / 音源 / 混音台（UI 批A；可折叠 + localStorage 记忆）
   与命令层 op 直连：add_effect / remove_effect / set_instrument / set_track_mix */
import { t } from './i18n.js';

import { bus } from './events.js';
import { api } from './api.js';
import { store, setError, setSelection, refTag, setSourceLibraryState } from './state.js';
import { themeName, trackColorFor } from './theme.js';
import { initChain, enterChain } from './chain.js';
import { openEffectEditor, openPluginEditor } from './warnings.js';
import { askDialog } from './dialog.js';
import { renderSourceRoots } from './source_roots.js';

let dockEl = null, chanPane = null, fxPane = null, srcPane = null, mixPane = null, hintEl = null;
let recPane = null;
let chainPane = null;
let meta = { programs: [], effect_kinds: [] };
let metaLoaded = false;
/* S4.1：全局音源库（懒加载；扫描/挂载/重链只在源面板发生） */
let srcLib = null;
let srcLibLoading = false;
let srcLibBusy = false;
let srcLibQuery = '';
let tplLib = null;
let tplLoading = false;
let tplName = '';
/* M-V8 E5 段2：效果目标（当前轨 / 各总线 / master） */
let fxTarget = { mode: 'track', ref: '' };
let fxEdit = null;   // v0.2 批C 后段（P26）：效果参数编辑器槽位（null = 关闭）

function selectedTrack() {
  const i = (store.selection && store.selection.track) || 0;
  return store.score && store.score.tracks[i] ? { track: store.score.tracks[i], index: i } : null;
}

async function post(label, commands) {
  if (!store.project) { setError(t('先打开一个工程')); return null; }
  try {
    const r = await api.postBatch(store.project, label, commands, t('面板：') + label);
    if (r.applied) bus.dispatch('toast', t('已执行 ') + label + ' ' + refTag(r));
    else setError(t('被拒：') + (r.errors || []).join('；'));
    return r;
  } catch (e) { setError(e.message); return null; }
}

async function loadMeta() {
  if (metaLoaded) return;
  try {
    const r = await api.meta();
    meta = { programs: r.programs || [], effect_kinds: r.effect_kinds || [] };
    metaLoaded = true;
  } catch (e) { /* 端点缺失时用兜底列表 */ }
  if (!meta.effect_kinds.length) {
    meta.effect_kinds = ['reverb', 'delay', 'compressor', 'chorus', 'distortion', 'gain', 'highpass', 'lowpass', 'limiter', 'brickwall', 'phaser', 'vst3'];
  }
}

/* ---------------- 效果器 tab ---------------- */
function renderFx() {
  if (!fxPane) return;
  fxPane.innerHTML = '';
  const cur = selectedTrack();
  if (!cur) {
    fxPane.innerHTML = t('<div class="fx-none">（先选一条轨道）</div>');
    return;
  }
  /* E5 段2：目标解析——当前轨 / 各总线 / master */
  const busList = (store.score && store.score.buses) || [];
  if (fxTarget.mode === 'bus' && !busList.some((b) => b.name === fxTarget.ref)) fxTarget = { mode: 'track', ref: '' };
  const targetBus = fxTarget.mode === 'bus' ? busList.find((b) => b.name === fxTarget.ref) : null;
  const isTrackTarget = fxTarget.mode === 'track';
  const chain = isTrackTarget
    ? ((cur.track.instrument && cur.track.instrument.effects) || [])
    : (fxTarget.mode === 'master'
      ? ((store.score.master && store.score.master.effects) || [])
      : ((targetBus && targetBus.effects) || []));
  const tbase = isTrackTarget
    ? { target: 'track' }
    : (fxTarget.mode === 'master' ? { target: 'master' } : { target: 'bus', ref: fxTarget.ref });
  const wrap = document.createElement('div');
  wrap.className = 'fx-chain';
  chain.forEach((fx, i) => {
    const slot = document.createElement('div');
    slot.className = 'fx-slot';
    const hd = document.createElement('div');
    hd.className = 'fx-hd';
    const dot = document.createElement('span');
    dot.className = 'fx-dot';
    const nm = document.createElement('span');
    nm.className = 'fx-name';
    nm.textContent = fx.type;
    hd.appendChild(dot);
    hd.appendChild(nm);
    const sub = document.createElement('div');
    sub.className = 'fx-sub';
    const keys = Object.keys(fx.params || {});
    sub.textContent = keys.slice(0, 3).map((k) => k.replace(/_db|_hz|_seconds|_level/g, '') + ' ' + fx.params[k]).join(' · ') || t('默认参数');
    const x = document.createElement('button');
    x.className = 'fx-x';
    x.textContent = '✕';
    x.title = t('移除该效果（一个 commit，可撤销）');
    x.onclick = () => post(t('移除效果 ') + fx.type, [{ op: 'remove_effect', track: cur.index, index: i, value: Object.assign({}, tbase) }]);
    slot.appendChild(hd);
    slot.appendChild(sub);
    /* v0.2 批D（P6）：效果器卡 = 对象引用源（拖到对话栏 = 效果器引用） */
    slot.draggable = true;
    slot.addEventListener('dragstart', (e) => {
      const ref = { kind: 'fx', scope: isTrackTarget ? 'track' : fxTarget.mode, index: i };
      if (ref.scope === 'track') ref.track = cur.index;
      if (ref.scope === 'bus') ref.ref = fxTarget.ref;
      try { e.dataTransfer.setData('application/x-tsov-ref', JSON.stringify(ref)); e.dataTransfer.effectAllowed = 'copy'; } catch (err) { /* ignore */ }
      slot.classList.add('dragging');
    });
    slot.addEventListener('dragend', () => slot.classList.remove('dragging'));
    /* v0.2 批C 后段（P26）：⚙ 参数编辑（注册表驱动；一命令 set_effect_params） */
    const gear = document.createElement('button');
    gear.className = 'fx-gear';
    gear.textContent = '⚙';
    gear.title = t('编辑该效果参数（范围=注册表；一命令提交，可撤销）');
    gear.onclick = (e) => { e.stopPropagation(); fxEdit = (fxEdit === i ? null : i); renderFx(); };
    slot.appendChild(gear);
    if (fx.type === 'vst3' && (isTrackTarget || fxTarget.mode === 'master')) {
      const edBtn = document.createElement('button');
      edBtn.className = 'fx-ed';
      edBtn.textContent = '🎛';
      edBtn.title = t('打开该 VST3 效果器界面（支持边播边调与多窗口同时打开）');
      edBtn.onclick = (e) => {
        e.stopPropagation();
        openEffectEditor(tbase.target, isTrackTarget ? cur.index : 0, i);
      };
      slot.appendChild(edBtn);
    }
    slot.appendChild(x);
    wrap.appendChild(slot);
    if (i < chain.length - 1) {
      const ar = document.createElement('span');
      ar.className = 'fx-arrow';
      ar.textContent = '›';
      wrap.appendChild(ar);
    }
  });
  const tgtSel = document.createElement('select');
  tgtSel.className = 'fx-kind';
  tgtSel.title = t('效果目标：当前轨 / 总线 / master（E5）');
  {
    const ot = document.createElement('option');
    ot.value = 'track'; ot.textContent = t('当前轨'); tgtSel.appendChild(ot);
    for (const b of busList) {
      const ob = document.createElement('option');
      ob.value = 'bus:' + b.name; ob.textContent = t('总线 ') + b.name; tgtSel.appendChild(ob);
    }
    const om = document.createElement('option');
    om.value = 'master'; om.textContent = 'master'; tgtSel.appendChild(om);
    tgtSel.value = isTrackTarget ? 'track' : (fxTarget.mode === 'master' ? 'master' : 'bus:' + fxTarget.ref);
    tgtSel.onchange = () => {
      const v = tgtSel.value;
      fxTarget = v.indexOf('bus:') === 0 ? { mode: 'bus', ref: v.slice(4) } : { mode: v, ref: '' };
      renderFx();
    };
  }
  const kindSel = document.createElement('select');
  kindSel.className = 'fx-kind';
  kindSel.title = t('选择效果类型后点「＋」加入链尾');
  for (const k of meta.effect_kinds) {
    const o = document.createElement('option');
    o.value = k; o.textContent = k;
    kindSel.appendChild(o);
  }
  const add = document.createElement('button');
  add.className = 'fx-add';
  add.textContent = '＋';
  add.title = t('添加效果（默认参数，可在检查器/预设里再调）');
  add.onclick = async () => {
    const v = Object.assign({}, tbase, { type: kindSel.value });
    if (kindSel.value === 'vst3') {
      const p = await askDialog({
        title: t('添加 VST3 效果器'),
        label: t('vst3 效果：内层二进制路径（相对仓库或绝对路径）'),
        value: 'vendor/vst3/TAL-Chorus-LX.vst3/Contents/x86_64-win/TAL-Chorus-LX.vst3',
      });
      if (!p || !p.trim()) return;
      v.params = { path: p.trim() };
    }
    await post(t('添加效果 ') + kindSel.value, [{ op: 'add_effect', track: cur.index, value: v }]);
  };
  wrap.appendChild(tgtSel);
  wrap.appendChild(kindSel);
  wrap.appendChild(add);
  fxPane.appendChild(wrap);

  /* v0.2 批C 后段（P26）：效果参数编辑器（注册表驱动；仅作用于目标链的选中槽） */
  if (fxEdit != null && fxEdit >= 0 && fxEdit < chain.length) {
    const fxe = chain[fxEdit];
    const specs = ((store.metaParams && store.metaParams.effects) || {})[String(fxe.type || '')] || {};
    const ed = document.createElement('div');
    ed.className = 'fx-edit';
    const ttl = document.createElement('div');
    ttl.className = 'fx-edit-ttl';
    ttl.textContent = t('参数编辑：') + fxe.type + t('（第 ') + (fxEdit + 1) + t(' 槽；范围=注册表）');
    ed.appendChild(ttl);
    const keys = Object.keys(specs);
    const inputs = {};
    if (!keys.length) {
      const none = document.createElement('div');
      none.className = 'fx-none';
      none.textContent = t('（该类型无注册表参数——vst3 动态参数请走插件面）');
      ed.appendChild(none);
    }
    for (const k of keys) {
      const row = document.createElement('div');
      row.className = 'fx-edit-row';
      const lb = document.createElement('label');
      lb.textContent = k;
      const rng = Array.isArray(specs[k]) ? specs[k] : null;
      const sld = document.createElement('input');
      sld.type = 'range'; sld.className = 'fx-edit-sld';
      if (rng) { sld.min = rng[0]; sld.max = rng[1]; sld.step = ((rng[1] - rng[0]) / 100) || 0.01; }
      const num = document.createElement('input');
      num.type = 'number'; num.step = 'any'; num.className = 'fx-edit-num';
      if (rng) { num.min = rng[0]; num.max = rng[1]; }
      const curVal = (fxe.params || {})[k];
      num.value = (curVal == null ? '' : String(curVal));
      num.placeholder = rng ? ('[' + rng[0] + '~' + rng[1] + ']') : t('默认');
      sld.value = (curVal == null ? (rng ? (rng[0] + rng[1]) / 2 : 0) : curVal);
      sld.oninput = () => { num.value = String(Math.round(Number(sld.value) * 1000) / 1000); };
      num.oninput = () => { const vv = Number(num.value); if (Number.isFinite(vv)) sld.value = String(vv); };
      row.appendChild(lb); row.appendChild(sld); row.appendChild(num);
      ed.appendChild(row);
      inputs[k] = num;
    }
    const ft = document.createElement('div');
    ft.className = 'fx-edit-ft';
    const applyB = document.createElement('button');
    applyB.className = 'primary fx-edit-apply';
    applyB.textContent = t('应用');
    applyB.onclick = async () => {
      const patch = {};
      let n = 0;
      for (const [k, el] of Object.entries(inputs)) {
        const raw = el.value.trim();
        if (raw === '') continue;
        const vv = Number(raw);
        if (!Number.isFinite(vv)) continue;
        const oldV = (fxe.params || {})[k];
        if (oldV == null || Math.abs(vv - Number(oldV)) > 1e-9) { patch[k] = vv; n += 1; }
      }
      if (!n) { bus.dispatch('toast', t('无改动')); return; }
      const idxEdit = fxEdit;
      await post(t('参数编辑 ') + fxe.type, [{ op: 'set_effect_params', track: cur.index, value: Object.assign({}, tbase, { index: idxEdit, params: patch }) }]);
      fxEdit = null;
      renderFx();
      setTimeout(renderFx, 450);   /* 批处理回包后刷新显示值 */
    };
    const closeB = document.createElement('button');
    closeB.textContent = t('收起');
    closeB.onclick = () => { fxEdit = null; renderFx(); };
    /* v0.2 批C 后段（P26）：重置 = 回填引擎默认（注册表 effect_defaults；点「应用」才写入） */
    const resetB = document.createElement('button');
    resetB.className = 'fx-edit-reset';
    resetB.textContent = t('重置（回默认）');
    resetB.title = t('各参数填回引擎默认值（/api/meta params.effect_defaults）；点「应用」才落盘');
    resetB.onclick = () => {
      const defs = ((store.metaParams && store.metaParams.effect_defaults) || {})[String(fxe.type || '')] || {};
      if (!Object.keys(defs).length) { bus.dispatch('toast', t('该类型无默认值表（vst3 走插件面）')); return; }
      let n = 0;
      for (const [k, el] of Object.entries(inputs)) {
        if (defs[k] == null) continue;
        el.value = String(defs[k]);
        const sld = el.parentElement && el.parentElement.querySelector('.fx-edit-sld');
        if (sld) sld.value = String(defs[k]);
        n += 1;
      }
      bus.dispatch('toast', n ? (t('已回填 ') + n + t(' 项默认值（点「应用」写入）')) : t('无默认值可回填'));
    };
    ft.appendChild(applyB);
    ft.appendChild(resetB);
    ft.appendChild(closeB);
    ed.appendChild(ft);
    fxPane.appendChild(ed);
  } else if (fxEdit != null) {
    fxEdit = null;
  }
}

/* ---------------- 音源 tab ---------------- */

/* S4.1：全局音源库（懒加载；scan 可能较慢，用户点按钮才跑） */
async function loadSourceLibrary() {
  if (srcLibLoading) return;
  srcLibLoading = true;
  if (srcPane) renderSrc();
  try {
    /* P91：分组视图要全量（后端默认 limit=200 会截断，469 件里只回 200） */
    srcLib = await api.sources({ limit: 5000 });
    const roots = Array.isArray(srcLib.summary?.roots) ? srcLib.summary.roots.slice() : [];
    const prior = store.sourceLibrary || {};
    const draftRoots = prior.dirty ? (prior.draftRoots || []).slice() : roots.slice();
    setSourceLibraryState({
      loaded: true,
      roots,
      draftRoots,
      dirty: !!prior.dirty && JSON.stringify(draftRoots) !== JSON.stringify(roots),
      lastScan: srcLib.summary?.last_scan ? {
        ...srcLib.summary.last_scan,
        errors: (srcLib.summary.last_scan.errors || []).slice(),
      } : null,
      error: null,
    });
  } catch (e) {
    srcLib = { sources: [], summary: null, error: e.message };
    setSourceLibraryState({ loaded: true, error: e.message });
    setError(t('音源库：') + e.message);
  } finally {
    srcLibLoading = false;
    if (srcPane) renderSrc();
  }
}

async function scanSourceLibrary(roots = null) {
  if (srcLibBusy) return;
  srcLibBusy = true;
  setSourceLibraryState({ scanning: true, error: null });
  if (srcPane) renderSrc();
  try {
    const r = await api.scanSources(roots);
    const savedRoots = Array.isArray(r.summary?.roots) ? r.summary.roots.slice() : (roots || []);
    const result = {
      added: Number(r.added) || 0,
      updated: Number(r.updated) || 0,
      missing: Number(r.missing) || 0,
      total: Number(r.total) || 0,
      errors: Array.isArray(r.errors) ? r.errors.slice() : [],
    };
    setSourceLibraryState({
      loaded: true,
      roots: savedRoots,
      draftRoots: savedRoots.slice(),
      dirty: false,
      lastScan: result,
      scanning: false,
      error: null,
    });
    bus.dispatch('toast', t('扫描完成：新增 {added} · 更新 {updated} · 缺失 {missing} · 问题 {errors}', {
      added: result.added, updated: result.updated, missing: result.missing, errors: result.errors.length,
    }));
    srcLib = await api.sources({ limit: 5000 });
  } catch (e) {
    setSourceLibraryState({ scanning: false, error: e.message });
    setError(t('音源库扫描：') + e.message);
  } finally {
    srcLibBusy = false;
    if (srcPane) renderSrc();
  }
}

/* S4.2：全局轨模板（只存轨布局；应用走 /template/apply → 命令层） */
async function loadTemplates() {
  if (tplLoading) return;
  tplLoading = true;
  try {
    tplLib = await api.templates();
  } catch (e) {
    tplLib = { templates: [], errors: [e.message] };
    setError(t('模板库：') + e.message);
  } finally {
    tplLoading = false;
    if (srcPane) renderSrc();
  }
}

async function saveCurrentTemplate() {
  if (!store.project) return;
  const name = await askDialog({
    title: t('保存轨道模板'),
    label: t('模板名称（只存轨布局，不存音符）'),
    value: tplName || (store.project + '-layout'),
  });
  if (!name || !name.trim()) return;
  try {
    const r = await api.saveTemplate(store.project, { name, title: name, overwrite: false });
    tplName = name;
    bus.dispatch('toast', t('已保存轨模板：') + (r.template?.name || name));
    await loadTemplates();
  } catch (e) { setError(t('保存模板：') + e.message); }
}

async function applySelectedTemplate() {
  if (!store.project || !tplName) return;
  try {
    const r = await api.applyTemplate(store.project, tplName);
    if (r.applied) bus.dispatch('toast', t('已应用轨模板：') + tplName);
    else setError(t('模板应用被拒：') + (r.errors || []).join('；'));
    await loadTemplates();
  } catch (e) { setError(t('应用模板：') + e.message); }
}

function renderTemplateBar() {
  const bar = document.createElement('div');
  bar.className = 'src-template-bar';
  const lab = document.createElement('span');
  lab.className = 'src-template-label';
  lab.textContent = t('轨模板');
  const sel = document.createElement('select');
  sel.className = 'src-template-select';
  const rows = (tplLib && tplLib.templates) || [];
  for (const row of rows) {
    const o = document.createElement('option');
    o.value = row.name;
    o.textContent = row.name + (row.tracks ? ' · ' + row.tracks + t(' 轨') : '');
    sel.appendChild(o);
  }
  if (!rows.length) {
    const o = document.createElement('option');
    o.value = '';
    o.textContent = tplLoading ? t('载入中…') : t('（暂无模板）');
    sel.appendChild(o);
  }
  if (!rows.some((x) => x.name === tplName)) tplName = rows[0]?.name || '';
  sel.value = tplName;
  sel.onchange = () => { tplName = sel.value; };
  const save = document.createElement('button');
  save.textContent = t('存为模板');
  save.disabled = !store.project;
  save.onclick = saveCurrentTemplate;
  const apply = document.createElement('button');
  apply.textContent = t('应用');
  apply.disabled = !store.project || !sel.value;
  apply.onclick = applySelectedTemplate;
  bar.appendChild(lab);
  bar.appendChild(sel);
  bar.appendChild(save);
  bar.appendChild(apply);
  if (tplLib == null && !tplLoading) loadTemplates();
  return bar;
}

function _sourceRows() {
  const q = srcLibQuery.trim().toLowerCase();
  const rows = (srcLib && srcLib.sources) || [];
  if (!q) return rows;
  return rows.filter((s) => (s.name + ' ' + s.path + ' ' + (s.class_id || '')).toLowerCase().includes(q));
}

/* P91：音源列表分组（库 → 乐器族 → 演奏法）。纯前端分组，sources.json / API 不动。 */
const SRC_ART_TOKENS = new Set(['SOLO', 'SEC', 'PERF', 'KS', 'DXF']);
const SRC_LIB_ORDER = ['lib:vst3', 'lib:vpo', 'lib:sfz', 'lib:sf2'];
let srcOpen = new Set();          // 折叠态：key 在集合里 = 展开（默认全体收起）

function _libOf(s) {
  const p = (s.path || '').replace(/\\/g, '/').toLowerCase();
  if (s.kind === 'vst3') return { key: 'lib:vst3', label: t('VST3 插件') };
  if (s.kind === 'sf2') return { key: 'lib:sf2', label: t('SoundFont') };
  if (p.includes('virtual-playing-orchestra') || p.includes('/vpo/')) {
    return { key: 'lib:vpo', label: t('VPO 管弦') };
  }
  return { key: 'lib:sfz', label: t('SFZ 采样') };
}

/* 乐器族 = 文件名里演奏法标记（SOLO/SEC/PERF/KS/DXF）之前的部分，如 cello-SOLO-staccato → cello */
function _familyOf(s) {
  if (s.kind !== 'sfz') return '';
  const fam = [];
  for (const p of String(s.name || '').split('-')) {
    if (SRC_ART_TOKENS.has(p.toUpperCase())) break;
    fam.push(p);
  }
  return fam.join('-') || t('其它');
}

function _srcCaret(open) {
  const c = document.createElement('span');
  c.className = 'src-caret';
  c.textContent = open ? '▾' : '▸';
  return c;
}

function _srcCount(n) {
  const c = document.createElement('span');
  c.className = 'src-cnt';
  c.textContent = '(' + n + ')';
  return c;
}

function _groupEl(g, listEl) {
  const wrap = document.createElement('div');
  wrap.className = 'src-group';
  const open = srcOpen.has(g.key);
  const total = (g.items ? g.items.length : 0)
    + [...(g.fams || new Map()).values()].reduce((a, b) => a + b.length, 0);
  const head = document.createElement('button');
  head.type = 'button';
  head.className = 'src-group-head' + (open ? ' open' : '');
  const label = document.createElement('span');
  label.textContent = g.label;
  head.appendChild(_srcCaret(open));
  head.appendChild(label);
  head.appendChild(_srcCount(total));
  head.onclick = () => {
    if (open) srcOpen.delete(g.key); else srcOpen.add(g.key);
    fillSourceRows(listEl);
  };
  wrap.appendChild(head);
  if (!open) return wrap;

  const body = document.createElement('div');
  body.className = 'src-group-body';
  const byName = (a, b) => (a.name || '').localeCompare(b.name || '', 'en');
  for (const s of (g.items || []).slice().sort(byName)) {
    body.appendChild(_sourceRowEl(s, listEl));
  }
  const fams = [...(g.fams || new Map()).entries()].sort((a, b) => a[0].localeCompare(b[0], 'en'));
  for (const [fam, items] of fams) {
    const fkey = g.key + '|' + fam;
    const fOpen = srcOpen.has(fkey);
    const fh = document.createElement('button');
    fh.type = 'button';
    fh.className = 'src-fam-head' + (fOpen ? ' open' : '');
    const fl = document.createElement('span');
    fl.textContent = fam;
    fh.appendChild(_srcCaret(fOpen));
    fh.appendChild(fl);
    fh.appendChild(_srcCount(items.length));
    fh.onclick = () => {
      if (fOpen) srcOpen.delete(fkey); else srcOpen.add(fkey);
      fillSourceRows(listEl);
    };
    body.appendChild(fh);
    if (!fOpen) continue;
    const fb = document.createElement('div');
    fb.className = 'src-fam-body';
    for (const s of items.slice().sort(byName)) {
      fb.appendChild(_sourceRowEl(s, listEl));
    }
    body.appendChild(fb);
  }
  wrap.appendChild(body);
  return wrap;
}

function fillSourceRows(listEl) {
  if (!listEl) return;
  const keepScroll = listEl.scrollTop;
  listEl.innerHTML = '';
  const rows = _sourceRows();
  if (!rows.length) {
    const none = document.createElement('div');
    none.className = 'src-lib-empty';
    none.textContent = srcLibLoading ? t('正在载入音源库…')
      : ((srcLib && srcLib.sources && srcLib.sources.length) ? t('没有匹配的音源')
        : t('音源库为空——点「扫描音源库」'));
    listEl.appendChild(none);
    return;
  }
  if (srcLibQuery.trim()) {
    // 搜索态：扁平列表，命中项直接可见
    for (const s of rows) listEl.appendChild(_sourceRowEl(s, listEl));
    listEl.scrollTop = keepScroll;
    return;
  }
  const groups = new Map();
  for (const s of rows) {
    const lib = _libOf(s);
    if (!groups.has(lib.key)) groups.set(lib.key, { ...lib, fams: new Map(), items: [] });
    const g = groups.get(lib.key);
    const fam = _familyOf(s);
    if (!fam) { g.items.push(s); continue; }
    if (!g.fams.has(fam)) g.fams.set(fam, []);
    g.fams.get(fam).push(s);
  }
  for (const key of SRC_LIB_ORDER) {
    const g = groups.get(key);
    if (!g) continue;
    listEl.appendChild(_groupEl(g, listEl));
    groups.delete(key);
  }
  for (const g of groups.values()) listEl.appendChild(_groupEl(g, listEl));
  listEl.scrollTop = keepScroll;
}

function _sourceRowEl(s, listEl) {
  const cur = selectedTrack();
  {
    const row = document.createElement('div');
    row.className = 'src-lib-item' + (s.missing ? ' missing' : '');
    /* S4.2：音源条目可拖到轨道行（替换）或轨道列表空白（新建轨） */
    row.draggable = !s.missing;
    row.addEventListener('dragstart', (e) => {
      if (s.missing) { e.preventDefault(); return; }
      try {
        e.dataTransfer.setData('application/x-tsov-source', s.id);
        e.dataTransfer.effectAllowed = 'copy';
      } catch (err) { /* ignore */ }
    });

    const fav = document.createElement('button');
    fav.className = 'src-fav' + (s.favorite ? ' on' : '');
    fav.title = t('收藏');
    fav.textContent = s.favorite ? '★' : '☆';
    fav.onclick = async (ev) => {
      ev.stopPropagation();
      try {
        await api.favoriteSource(s.id, !s.favorite);
        s.favorite = !s.favorite;
        fillSourceRows(listEl);
      } catch (e) { setError(e.message); }
    };

    const kind = document.createElement('span');
    kind.className = 'src-kind';
    kind.textContent = s.kind.toUpperCase();

    const body = document.createElement('span');
    body.className = 'src-lib-name';
    const nm = document.createElement('b');
    nm.textContent = s.name || s.id;
    const pth = document.createElement('span');
    pth.className = 'src-lib-path';
    pth.textContent = s.missing ? t('缺失：') + s.path : s.path;
    pth.title = s.path;
    body.appendChild(nm);
    body.appendChild(pth);

    const act = document.createElement('span');
    act.className = 'src-lib-act';
    if (s.missing) {
      const rl = document.createElement('button');
      rl.textContent = t('重链');
      rl.onclick = async () => {
        const p = await askDialog({
          title: t('重链音源'),
          label: t('输入新路径（VST3 bundle / SFZ / SF2）'),
          value: s.path,
        });
        if (!p || !p.trim()) return;
        try {
          await api.relinkSource(s.id, p.trim());
          bus.dispatch('toast', t('已重链：') + s.name);
          await loadSourceLibrary();
        } catch (e) { setError(t('重链：') + e.message); }
      };
      act.appendChild(rl);
    } else {
      const mount = document.createElement('button');
      mount.textContent = t('挂载');
      mount.disabled = !cur;
      mount.title = !cur ? t('先选一条轨道') : t('把此音源挂到当前轨');
      mount.onclick = async (ev) => {
        ev.stopPropagation();
        if (!cur) return;
        const r = await post(t('挂载音源 '), [{ op: 'mount_source', track: cur.index,
          value: { source_id: s.id } }]);
        if (r && r.applied) await loadSourceLibrary();
      };
      act.appendChild(mount);
    }
    row.appendChild(fav);
    row.appendChild(kind);
    row.appendChild(body);
    row.appendChild(act);
    return row;
  }
}

function renderSourceLib(host) {
  const head = document.createElement('div');
  head.className = 'src-lib-head';
  const title = document.createElement('span');
  title.className = 'src-lib-title';
  const sum = (srcLib && srcLib.summary) || {};
  const counts = sum.counts || {};
  title.textContent = t('音源库') + (srcLib && srcLib.sources
    ? (' · ' + (sum.total || srcLib.sources.length) + t(' 件') + ' · VST3 ' + (counts.vst3 || 0)
       + ' / SFZ ' + (counts.sfz || 0) + ' / SF2 ' + (counts.sf2 || 0)
       + (sum.missing ? (' · ' + t('缺失 ') + sum.missing) : ''))
    : '');
  const scan = document.createElement('button');
  scan.textContent = srcLibBusy ? t('扫描中…')
    : (srcLibLoading ? t('正在载入音源库…') : t('扫描音源库'));
  scan.disabled = srcLibBusy || srcLibLoading;
  scan.onclick = () => scanSourceLibrary();
  head.appendChild(title);
  head.appendChild(scan);

  const sourceState = store.sourceLibrary || {};
  const rootsPanel = renderSourceRoots({
    roots: sourceState.roots || (srcLib?.summary?.roots || []),
    draftRoots: sourceState.draftRoots,
    busy: srcLibBusy || srcLibLoading,
    lastScan: sourceState.lastScan,
    error: sourceState.error,
    onDraftChange: (draftRoots) => {
      const saved = (store.sourceLibrary && store.sourceLibrary.roots) || [];
      setSourceLibraryState({
        draftRoots,
        dirty: JSON.stringify(draftRoots) !== JSON.stringify(saved),
      });
    },
    onSubmit: (draftRoots) => scanSourceLibrary(draftRoots),
  });

  const search = document.createElement('input');
  search.className = 'src-search';
  search.placeholder = t('搜索名称 / 路径');
  search.value = srcLibQuery;
  search.oninput = () => { srcLibQuery = search.value; fillSourceRows(list); };

  const list = document.createElement('div');
  list.className = 'src-lib-list';
  fillSourceRows(list);

  host.appendChild(head);
  host.appendChild(rootsPanel);
  host.appendChild(renderTemplateBar());
  host.appendChild(search);
  host.appendChild(list);
  if (srcLib && srcLib.error) {
    const err = document.createElement('div');
    err.className = 'src-note';
    err.textContent = srcLib.error;
    host.appendChild(err);
  }
  if (srcLib == null && !srcLibLoading) loadSourceLibrary();
}

function renderSrc() {
  if (!srcPane) return;
  srcPane.innerHTML = '';
  const cur = selectedTrack();
  if (!cur) {
    const note = document.createElement('div');
    note.className = 'fx-none';
    note.textContent = t('先选一条轨道可挂载音源；扫描目录仍可在右侧管理。');
    srcPane.appendChild(note);
  } else {
  const inst = cur.track.instrument || {};
  const form = document.createElement('div');
  form.className = 'src-form';

  const row1 = document.createElement('div');
  row1.className = 'src-row';
  const l1 = document.createElement('label');
  l1.textContent = t('音源');
  const sel = document.createElement('select');
  const curProg = inst.program || '';
  const isPreset = meta.programs.includes(curProg);
  const o0 = document.createElement('option');
  o0.value = ''; o0.textContent = isPreset ? t('（默认钢琴）') : (t('当前：') + (curProg || t('默认')));
  if (!isPreset) { o0.value = curProg; }
  sel.appendChild(o0);
  for (const name of meta.programs) {
    const o = document.createElement('option');
    o.value = name; o.textContent = name;
    if (name === curProg) o.selected = true;
    sel.appendChild(o);
  }
  sel.onchange = () => post(t('音源 ') + (sel.value || t('默认')), [{ op: 'set_instrument', track: cur.index, value: { program: sel.value } }]);
  row1.appendChild(l1);
  row1.appendChild(sel);
  if (String(inst.program || '').startsWith('vst3:')) {
    const bEd = document.createElement('button');
    bEd.id = 'btn-src-open-plugin';
    bEd.textContent = t('打开插件界面');
    bEd.title = t('打开该轨的插件界面（实时宿主中修改参数直接生效，无需重渲）');
    bEd.onclick = () => openPluginEditor(cur.index);
    row1.appendChild(bEd);
  }

  const row2 = document.createElement('div');
  row2.className = 'src-row';
  const l2 = document.createElement('label');
  l2.textContent = t('路径');
  const pth = document.createElement('input');
  pth.placeholder = t('vst3:<内层二进制路径> 或 sfz:<路径>（回车应用）');
  pth.value = (curProg.startsWith('vst3:') || curProg.startsWith('sfz:')) ? curProg : '';
  pth.onkeydown = (e) => {
    if (e.key === 'Enter' && pth.value.trim()) {
      post(t('音源路径'), [{ op: 'set_instrument', track: cur.index, value: { program: pth.value.trim() } }]);
    }
  };
  row2.appendChild(l2);
  row2.appendChild(pth);

  const note = document.createElement('div');
  note.className = 'src-note';
  note.textContent = 'backend=' + (inst.backend || 'fluidsynth') + t(' ｜ GM 名 / vst3: / sfz: / 空串=默认 ｜ 改动一个 commit、可撤销');

  form.appendChild(row1);
  form.appendChild(row2);
  form.appendChild(note);
  srcPane.appendChild(form);
  }

  /* S4.1：全局音源库浏览器（懒加载；挂载走命令层） */
  const libHost = document.createElement('div');
  libHost.className = 'src-lib';
  srcPane.appendChild(libHost);
  renderSourceLib(libHost);
}

/* ---------------- 通道 tab（修正轮2：总谱=项目 profile ｜ 单轨=该轨通道条） ---------------- */
function renderChan() {
  if (!chanPane) return;
  chanPane.innerHTML = '';
  const strip = document.createElement('div');
  strip.className = 'chan';

  if (store.viewMode !== 'single') {
    /* UI v2.1 D8=B：总览交互矩阵（工程汇总 + 逐轨快捷卡与 M/S） */
    const sc = store.score;
    const ov = document.createElement('div');
    ov.className = 'chan-overview';

    const head = document.createElement('div');
    head.className = 'ov-head';
    const title = document.createElement('b');
    title.textContent = t('项目总览');
    const summary = document.createElement('span');
    summary.className = 'chan-sub muted small';
    if (sc && sc.tracks) {
      const totalNotes = sc.tracks.reduce((a, tr) => a + (tr.notes ? tr.notes.length : 0), 0);
      summary.textContent =
        'tempo ' + Math.round(sc.tempo || 120) + ' · ' + (sc.time_signature || '4/4') + ' · ' +
        sc.tracks.length + t(' 轨 · ') + totalNotes + t(' 音');
    } else {
      summary.textContent = t('（未打开工程）');
    }
    const hint2 = document.createElement('span');
    hint2.className = 'ch-hint';
    hint2.textContent = t('双击轨进单轨 · M/S 直连命令层');
    head.appendChild(title);
    head.appendChild(summary);
    head.appendChild(hint2);
    ov.appendChild(head);

    if (sc && sc.tracks && sc.tracks.length) {
      const strips = document.createElement('div');
      strips.className = 'ov-strips';
      const selTi = store.selection ? store.selection.track : -1;
      sc.tracks.forEach((tr, ti) => {
        const card = document.createElement('div');
        card.className = 'ov-strip' + (ti === selTi ? ' sel' : '');
        card.title = t('单击选中 · 双击进入单轨写谱');
        card.addEventListener('click', () => setSelection({ track: ti, indices: [] }));
        card.addEventListener('dblclick', () => bus.dispatch('enter_single', ti));

        const chip = document.createElement('span');
        chip.className = 'ov-chip';
        chip.style.background = trackColorFor(tr, ti);

        const body = document.createElement('div');
        body.className = 'ov-body';
        const rowTop = document.createElement('div');
        rowTop.className = 'ov-top';
        const nm = document.createElement('span');
        nm.className = 'ov-name';
        nm.textContent = tr.name || ('track ' + ti);
        rowTop.appendChild(chip);
        rowTop.appendChild(nm);

        const rowBot = document.createElement('div');
        rowBot.className = 'ov-bot';
        const metaTxt = document.createElement('span');
        metaTxt.className = 'ov-meta';
        const inst = tr.instrument || {};
        const volPct = Math.round((inst.volume != null ? inst.volume : 1) * 100);
        const countTxt = tr.kind === 'audio'
          ? t('音频')
          : ((tr.notes ? tr.notes.length : 0) + t(' 音'));
        metaTxt.textContent = countTxt + ' · ' + volPct + '%';

        const msBox = document.createElement('span');
        msBox.className = 'ov-ms';
        const m = document.createElement('button');
        m.className = 'ms' + (tr.mute ? ' on' : '');
        m.textContent = 'M';
        m.title = tr.mute ? t('取消静音') : t('静音');
        m.addEventListener('click', (e) => {
          e.stopPropagation();
          post(tr.mute ? t('取消静音') : t('静音'), [{ op: 'set_track_mix', track: ti, value: { mute: !tr.mute } }]);
        });
        const s = document.createElement('button');
        s.className = 'ms solo' + (tr.solo ? ' on' : '');
        s.textContent = 'S';
        s.title = tr.solo ? t('取消独奏') : t('独奏');
        s.addEventListener('click', (e) => {
          e.stopPropagation();
          post(tr.solo ? t('取消独奏') : t('独奏'), [{ op: 'set_track_mix', track: ti, value: { solo: !tr.solo } }]);
        });
        msBox.appendChild(m);
        msBox.appendChild(s);

        rowBot.appendChild(metaTxt);
        rowBot.appendChild(msBox);
        body.appendChild(rowTop);
        body.appendChild(rowBot);
        card.appendChild(body);
        strips.appendChild(card);
      });
      ov.appendChild(strips);
    }

    chanPane.appendChild(ov);
    return;
  }

  /* 单轨：该轨通道条（音源 + 音量/声像/M/S + 效果链摘要） */
  const cur = selectedTrack();
  if (!cur) { chanPane.innerHTML = t('<div class="fx-none">（先选一条轨道）</div>'); return; }
  const inst = cur.track.instrument || {};

  const nm = document.createElement('span');
  nm.className = 'ch-name';
  const chip = document.createElement('span');
  chip.className = 'track-chip';
  chip.style.background = trackColorFor(cur.track, cur.index);
  chip.style.width = '4px'; chip.style.height = '16px'; chip.style.flex = 'none';
  const nameB = document.createElement('b');
  nameB.textContent = cur.track.name || ('track ' + cur.index);
  nm.appendChild(chip); nm.appendChild(nameB);

  /* 音源 */
  const srcCell = document.createElement('span');
  srcCell.className = 'ch-cell';
  const srcLb = document.createElement('label'); srcLb.textContent = t('音源');
  const srcSel = document.createElement('select');
  const curProg = inst.program || '';
  const o0 = document.createElement('option');
  o0.value = ''; o0.textContent = meta.programs.includes(curProg) ? t('（默认钢琴）') : (t('当前：') + (curProg || t('默认')));
  if (!meta.programs.includes(curProg)) o0.value = curProg;
  srcSel.appendChild(o0);
  for (const p of meta.programs) {
    const o = document.createElement('option');
    o.value = p; o.textContent = p;
    if (p === curProg) o.selected = true;
    srcSel.appendChild(o);
  }
  srcSel.onchange = () => post(t('音源 ') + (srcSel.value || t('默认')), [{ op: 'set_instrument', track: cur.index, value: { program: srcSel.value } }]);
  srcCell.appendChild(srcLb); srcCell.appendChild(srcSel);

  /* P62b-5a（c+）：vst3 音源轨常驻「打开插件界面」入口（DAW FX 窗口等价物；开窗期可渲可调） */
  if (String(inst.program || '').startsWith('vst3:')) {
    const bEd = document.createElement('button');
    bEd.id = 'btn-open-plugin';
    bEd.textContent = t('打开插件界面');
    bEd.title = t('打开该轨的插件界面（实时宿主中修改参数直接生效，无需重渲）');
    bEd.onclick = () => openPluginEditor(cur.index);
    srcCell.appendChild(bEd);
  }

  /* 音量 / 声像 */
  const mkRange = (label, min, max, val, fmt, op) => {
    const cell = document.createElement('span');
    cell.className = 'ch-cell';
    const lb = document.createElement('label'); lb.textContent = label;
    const rg = document.createElement('input');
    rg.type = 'range'; rg.min = String(min); rg.max = String(max); rg.value = String(val);
    const vv = document.createElement('span'); vv.className = 'ch-val'; vv.textContent = fmt(val);
    rg.addEventListener('input', () => { vv.textContent = fmt(Number(rg.value)); });
    rg.addEventListener('change', () => post(label + ' ' + fmt(Number(rg.value)), [{ op: 'set_track_mix', track: cur.index, value: op(Number(rg.value)) }]));
    cell.appendChild(lb); cell.appendChild(rg); cell.appendChild(vv);
    return cell;
  };
  const volCell = mkRange(t('音量'), 0, 200, Math.round((inst.volume != null ? inst.volume : 1) * 100),
    (v) => v + '%', (v) => ({ volume: v / 100 }));
  const panCell = mkRange(t('声像'), -100, 100, Math.round((cur.track.pan || 0) * 100),
    (v) => (v === 0 ? 'C' : (v > 0 ? 'R' + v : 'L' + (-v))), (v) => ({ pan: v / 100 }));

  /* M/S */
  const msCell = document.createElement('span');
  msCell.className = 'ch-cell';
  const m = document.createElement('button');
  m.className = 'ms' + (cur.track.mute ? ' on' : '');
  m.textContent = 'M';
  m.onclick = () => post(cur.track.mute ? t('取消静音') : t('静音'), [{ op: 'set_track_mix', track: cur.index, value: { mute: !cur.track.mute } }]);
  const s = document.createElement('button');
  s.className = 'ms solo' + (cur.track.solo ? ' on' : '');
  s.textContent = 'S';
  s.onclick = () => post(cur.track.solo ? t('取消独奏') : t('独奏'), [{ op: 'set_track_mix', track: cur.index, value: { solo: !cur.track.solo } }]);
  msCell.appendChild(m); msCell.appendChild(s);

  /* 效果链摘要 */
  const fxCell = document.createElement('span');
  fxCell.className = 'ch-fx';
  const fxs = (inst.effects || []);
  const fxLb = document.createElement('label');
  fxLb.textContent = t('效果链');
  fxLb.style.color = 'var(--muted)';
  fxLb.style.fontSize = 'var(--fs-xs)';
  fxCell.appendChild(fxLb);
  if (!fxs.length) {
    const none = document.createElement('span'); none.className = 'cf off'; none.textContent = t('（空）');
    fxCell.appendChild(none);
  } else {
    fxs.forEach((fx, i) => {
      if (i) { const ar = document.createElement('span'); ar.className = 'chan-sub muted small'; ar.textContent = '›'; fxCell.appendChild(ar); }
      const c = document.createElement('span');
      c.className = 'cf';
      c.textContent = fx.type;
      fxCell.appendChild(c);
    });
  }

  strip.appendChild(nm);
  strip.appendChild(srcCell);
  strip.appendChild(volCell);
  strip.appendChild(panCell);
  strip.appendChild(msCell);
  strip.appendChild(fxCell);
  chanPane.appendChild(strip);
}

/* ---------------- 混音台 tab ---------------- */
function renderMix() {
  if (!mixPane) return;
  mixPane.innerHTML = '';
  if (!store.score || !store.score.tracks.length) {
    mixPane.innerHTML = t('<div class="fx-none">（无音轨）</div>');
    return;
  }
  const wrap = document.createElement('div');
  wrap.className = 'mix-strip';
  const selTi = store.viewMode === 'single' ? store.singleTrack : (store.selection.track || 0);
  store.score.tracks.forEach((tr, ti) => {
    const inst = tr.instrument || {};
    const cell = document.createElement('div');
    cell.className = 'fader' + (ti === selTi ? ' sel' : '');
    cell.title = t('选中轨：') + (tr.name || ('track ' + ti));
    const nm = document.createElement('div');
    nm.className = 'f-name';
    nm.textContent = tr.name || ('track ' + ti);
    nm.title = nm.textContent;
    const val = Math.round((inst.volume != null ? inst.volume : 1) * 100);
    const rg = document.createElement('input');
    rg.type = 'range'; rg.min = '0'; rg.max = '200'; rg.value = String(val);
    rg.title = t('音量（%）');
    const vv = document.createElement('div');
    vv.className = 'f-val';
    vv.textContent = val + '%';
    rg.addEventListener('input', () => { vv.textContent = rg.value + '%'; });
    rg.addEventListener('change', () => post(t('音量 ') + rg.value + '%', [{ op: 'set_track_mix', track: ti, value: { volume: Number(rg.value) / 100 } }]));
    const ms = document.createElement('div');
    ms.className = 'f-ms';
    const m = document.createElement('button');
    m.className = 'ms' + (tr.mute ? ' on' : '');
    m.textContent = 'M';
    m.onclick = () => post(tr.mute ? t('取消静音') : t('静音'), [{ op: 'set_track_mix', track: ti, value: { mute: !tr.mute } }]);
    const s = document.createElement('button');
    s.className = 'ms solo' + (tr.solo ? ' on' : '');
    s.textContent = 'S';
    s.onclick = () => post(tr.solo ? t('取消独奏') : t('独奏'), [{ op: 'set_track_mix', track: ti, value: { solo: !tr.solo } }]);
    ms.appendChild(m);
    ms.appendChild(s);
    cell.appendChild(nm);
    cell.appendChild(rg);
    cell.appendChild(vv);
    cell.appendChild(ms);

    /* M-V8 E5 段2：Send 支路（post-fader → 目标总线；✕ = 移除） */
    const busNames = ((store.score && store.score.buses) || []).map((b) => b.name);
    const sends = tr.sends || {};
    const sendCell = document.createElement('div');
    sendCell.className = 'f-send';
    for (const sname of Object.keys(sends)) {
      const row = document.createElement('div');
      row.className = 'fs-row';
      const nmx = document.createElement('span');
      nmx.className = 'fs-nm';
      nmx.textContent = '→' + sname;
      nmx.title = t('Send 支路：post-fader → 总线 ') + sname;
      const rng = document.createElement('input');
      rng.type = 'range'; rng.min = '0'; rng.max = '100';
      rng.value = String(Math.round(Number(sends[sname]) * 100));
      rng.title = t('Send 量（%）：改动一个 commit、可撤销');
      rng.addEventListener('change', () => {
        const next = Object.assign({}, sends);
        next[sname] = Number(rng.value) / 100;
        post('Send ' + sname + ' ' + rng.value + '%', [{ op: 'set_track_mix', track: ti, value: { sends: next } }]);
      });
      const x = document.createElement('button');
      x.className = 'fs-x';
      x.textContent = '✕';
      x.title = t('移除该 Send 支路');
      x.onclick = () => {
        const next = Object.assign({}, sends);
        delete next[sname];
        post(t('移除 Send ') + sname, [{ op: 'set_track_mix', track: ti, value: { sends: next } }]);
      };
      row.appendChild(nmx); row.appendChild(rng); row.appendChild(x);
      sendCell.appendChild(row);
    }
    if (busNames.some((bn) => sends[bn] == null)) {
      const addSel = document.createElement('select');
      addSel.title = t('添加 Send：选目标总线（默认量 50%）');
      const o0 = document.createElement('option');
      o0.value = ''; o0.textContent = '＋ Send →';
      addSel.appendChild(o0);
      for (const bn of busNames) {
        if (sends[bn] != null) continue;
        const ob = document.createElement('option');
        ob.value = bn; ob.textContent = bn;
        addSel.appendChild(ob);
      }
      addSel.onchange = () => {
        if (!addSel.value) return;
        const next = Object.assign({}, sends);
        next[addSel.value] = 0.5;
        post(t('新增 Send ') + addSel.value, [{ op: 'set_track_mix', track: ti, value: { sends: next } }]);
      };
      sendCell.appendChild(addSel);
    }
    cell.appendChild(sendCell);
    wrap.appendChild(cell);
  });
  mixPane.appendChild(wrap);
}

function renderTabs() {
  const cur = selectedTrack();
  if (hintEl) hintEl.textContent = cur ? ((cur.track.name || ('track ' + cur.index)) + t(' · 轨道参数')) : '';
}

/* M-V8 E2 段 3：录音面板（设备 / 录制 / 监听 → 录完直进时间线） */
const recState = { devs: null, recording: false, startedAt: 0, timer: null, busy: false, project: null };

function recFmt(sec) {
  sec = Math.max(0, sec || 0);
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0') + '.' +
    String(Math.floor((sec % 1) * 10));
}

function renderRec() {
  if (!recPane) return;
  if (recState.recording) return;   // 录音中不重建（计时器原地更新）
  if (!store.project) { recPane.innerHTML = t('<div class="fx-none">先打开一个工程</div>'); return; }
  recPane.innerHTML =
    '<div class="rec-wrap">' +
      t('<div class="rec-row"><label>输入</label><select id="rec-in"></select>') +
      t('<label>输出·监听</label><select id="rec-out"></select></div>') +
      '<div class="rec-row"><label class="rec-mon"><input type="checkbox" id="rec-monitor">' +
      t(' 监听（软件直通，实测延迟约 30-90ms）</label></div>') +
      t('<div class="rec-row"><button id="rec-btn" class="rec-btn">● 开始录制</button>') +
      '<span id="rec-timer" class="rec-timer">00:00.0</span>' +
      t('<span class="rec-hint">录完自动入库（44.1k flac）并加入时间线</span></div>') +
      t('<div class="rec-row"><button id="rec-v2s" class="chain-btn">转乐谱 ◈实验性</button>') +
      t('<span class="rec-hint">录音 / 任意音频轨 → 哼唱快车道（降噪→响度→转录→量化→吸附）</span></div>') +
    '</div>';
  const selIn = recPane.querySelector('#rec-in');
  const selOut = recPane.querySelector('#rec-out');
  const btn = recPane.querySelector('#rec-btn');
  const fill = (sel, list, defIdx) => {
    sel.innerHTML = list.map((d) =>
      '<option value="' + d.index + '"' + (d.index === defIdx ? ' selected' : '') + '>' +
      d.index + ': ' + d.name + '</option>').join('');
  };
  (async () => {
    try {
      btn.disabled = true;
      recState.devs = await api.recordDevices();
      fill(selIn, recState.devs.inputs, recState.devs.default_in);
      fill(selOut, recState.devs.outputs, recState.devs.default_out);
      if (!recState.devs.inputs.length) {
        btn.textContent = t('未找到输入设备，连接后重新打开录音页');
      } else btn.disabled = false;
    } catch (e) { setError(t('设备枚举失败：') + e.message); }
  })();
  btn.addEventListener('click', () => recToggle(btn, selIn, selOut));
  /* E3 段2：「转乐谱」——切到处理链面板（voice2score 在 init 里接） */
  const v2s = recPane.querySelector('#rec-v2s');
  if (v2s) v2s.addEventListener('click', () => bus.dispatch('voice2score', {}));
}

function resetRecording() {
  clearInterval(recState.timer);
  recState.timer = null;
  recState.recording = false;
  store.recording = null;
  renderRec();
}

export async function finishBeforeSwitch(project, refreshProjects) {
  if (recState.busy) {
    setError(t('录音操作进行中，请稍后切换工程'));
    return false;
  }
  recState.busy = true;
  try {
    const status = await api.recordStatus(project);
    if (status.recording) {
      const result = await api.recordStop(project, { add_track: true });
      // P158：入轨后重读列表，切换时旧工程的轨数、音符数与修改时间一起更新。
      if (result.added) await refreshProjects();
    }
    if (recState.recording) resetRecording();
    return true;
  } catch (e) {
    if (e.status === 404 && !recState.recording) return true;
    setError(t('无法确认录音已停止，暂留在当前工程。') + e.message);
    return false;
  } finally { recState.busy = false; }
}

function showRecording(btn) {
  clearInterval(recState.timer);
  recState.recording = true;
  recState.startedAt = Date.now();
  const project = recState.project;
  store.recording = { project, startedAt: recState.startedAt };
  btn.textContent = t('■ 停止');
  btn.classList.add('recording');
  let ticks = 0;
  let checking = false;
  const timer = recState.timer = setInterval(async () => {
    const el = recPane.querySelector('#rec-timer');
    if (el) el.textContent = recFmt((Date.now() - recState.startedAt) / 1000);
    if (++ticks % 5 || checking || recState.busy) return;
    checking = true;
    try {
      const s = await api.recordStatus(project);
      if (timer !== recState.timer || recState.busy) return;
      if (s.error && s.recording) {
        try { await api.recordStop(project, {}); }
        catch (e) { setError(e.message); return; }
      }
      if (!s.recording || s.error) resetRecording();
      if (s.error) setError(t('录音：') + s.error);
    } catch (e) { setError(t('录音状态未知：') + e.message); }
    finally { checking = false; }
  }, 200);
}

bus.on('agent_record', (d) => {
  if (!d.active) {
    resetRecording();
    return;
  }
  bus.dispatch('focus-rec');
  const btn = recPane?.querySelector('#rec-btn');
  if (btn) {
    recState.project = store.project;
    showRecording(btn);
  }
  bus.dispatch('toast', t('开始录制'));
});

async function recToggle(btn, selIn, selOut) {
  if (recState.busy) return;
  recState.busy = true;
  try {
    if (!recState.recording) {
      const monitor = recPane.querySelector('#rec-monitor').checked;
      recState.project = store.project;   // 记住开始时的工程（stop 用它）
      await api.recordStart(recState.project, {
        device: Number(selIn.value),
        out_device: monitor ? Number(selOut.value) : null,
        monitor,
      });
      showRecording(btn);
      bus.dispatch('toast', monitor ? t('开始录制（监听已开）') : t('开始录制'));
    } else {
      btn.disabled = true;
      const r = await api.recordStop(recState.project, {});
      resetRecording();
      const secs = Number(r.seconds || 0);
      bus.dispatch('toast', t('已录音 ') + secs.toFixed(1) + t('s → 时间线') + (r.added ? t('（已入轨）') : t('（未加轨）')));
    }
  } catch (e) {
    if (!recState.recording) resetRecording();
    else btn.disabled = false;
    setError(t('录音：') + e.message);
  } finally {
    recState.busy = false;
  }
}

export function renderAll() {
  renderChan();
  renderFx();
  renderSrc();
  renderMix();
  renderTabs();
}

function applyFold(folded) {
  if (!dockEl) return;
  dockEl.classList.toggle('folded', folded);
  const btn = dockEl.querySelector('#dock-fold');
  if (btn) btn.textContent = folded ? t('▸ 展开') : t('▾ 收起');
  try { localStorage.setItem('tsov.dock', folded ? 'folded' : 'open'); } catch (e) { /* ignore */ }
}

export function init(el) {
  dockEl = el;
  chanPane = dockEl.querySelector('#dock-chan');
  fxPane = dockEl.querySelector('#dock-fx');
  srcPane = dockEl.querySelector('#dock-src');
  mixPane = dockEl.querySelector('#dock-mix');
  recPane = dockEl.querySelector('#dock-rec');
  chainPane = dockEl.querySelector('#dock-chain');
  hintEl = dockEl.querySelector('#dock-hint');

  /* tab 切换 */
  const tabs = Array.from(dockEl.querySelectorAll('.dock-tab'));
  const panes = { chan: chanPane, fx: fxPane, src: srcPane, mix: mixPane, rec: recPane, chain: chainPane };
  const activateTab = (name) => {
    for (const x of tabs) x.classList.toggle('active', x.dataset.pane === name);
    for (const k of Object.keys(panes)) panes[k].classList.toggle('active', k === name);
    dockEl.dataset.pane = name;   // P91：音源页签要更高（三级分组需要纵向空间）
    if (name === 'rec') renderRec();   // E2 段 3：录音面板懒渲染
    if (name === 'chain') enterChain();   // E3 段 2：处理链面板懒渲染
  };
  /* P91：初始页签同步 dataset（HTML 默认 chan） */
  dockEl.dataset.pane = (dockEl.querySelector('.dock-tab.active') || { dataset: { pane: 'chan' } }).dataset.pane;
  for (const t of tabs) t.addEventListener('click', () => activateTab(t.dataset.pane));
  bus.on('focus-chain', () => { applyFold(false); activateTab('chain'); });   // D 件：chips「＋跑处理链」聚焦链页签
  bus.on('focus-rec', () => { applyFold(false); activateTab('rec'); });       // U5 Hero：「哼一段」聚焦录音页签
  /* E3 段2：「转乐谱」入口（录音面板按钮 / 音频轨右键）→ 切处理链 tab（#3 验收；链 = 预设默认挂载） */
  bus.on('voice2score', () => {
    applyFold(false);
    activateTab('chain');
    const hasAudio = !!(store.score && store.score.tracks.some((t) => t.kind === 'audio'));
    bus.dispatch('toast', hasAudio
      ? t('已挂链「哼唱快车道」：降噪→响度→转录→量化→吸附——点「运行全链」开始')
      : t('本工程暂无音频轨：先录音或导入音频，链会以它为首环'));
  });

  /* 折叠（记忆；无记忆时：紧凑档默认折叠） */
  dockEl.querySelector('#dock-fold').addEventListener('click', () => {
    applyFold(!dockEl.classList.contains('folded'));
  });
  let saved = null;
  try { saved = localStorage.getItem('tsov.dock'); } catch (e) { /* ignore */ }
  const compact = window.matchMedia('(max-width: 1439px)').matches;
  const folded = saved ? saved === 'folded' : compact;
  dockEl.classList.toggle('folded', folded);
  const btn = dockEl.querySelector('#dock-fold');
  if (btn) btn.textContent = folded ? t('▸ 展开') : t('▾ 收起');

  /* UI v2.1 U4：#dock-resize 纵向高度拖拽（120–460px，localStorage['tsov.dockH']） */
  const clampDockH = (px) => Math.max(120, Math.min(460, Math.round(px)));
  try {
    const rawH = Number(localStorage.getItem('tsov.dockH'));
    if (Number.isFinite(rawH) && rawH > 0) {
      document.documentElement.style.setProperty('--dock-h', clampDockH(rawH) + 'px');
    }
  } catch (e) { /* ignore */ }
  const rz = dockEl.querySelector('#dock-resize');
  if (rz) {
    rz.addEventListener('mousedown', (e) => {
      e.preventDefault();
      if (dockEl.classList.contains('folded')) applyFold(false);
      const startY = e.clientY;
      const startH = dockEl.getBoundingClientRect().height || 228;
      let curH = clampDockH(startH);
      document.body.classList.add('dock-resizing');
      const onMove = (ev) => {
        curH = clampDockH(startH + (startY - ev.clientY));
        document.documentElement.style.setProperty('--dock-h', curH + 'px');
      };
      const onUp = () => {
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
        document.body.classList.remove('dock-resizing');
        try { localStorage.setItem('tsov.dockH', String(curH)); } catch (err) { /* ignore */ }
        window.dispatchEvent(new Event('resize'));
      };
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
  }

  initChain(chainPane);   // E3 段2：处理链面板（自挂 bus；tab 打开时懒渲染）
  bus.on('state', renderAll);
  bus.on('selection', renderAll);
  bus.on('viewmode', renderAll);   // 修正轮2：总谱 ↔ 单轨切换 → 通道条跟随上下文
  loadMeta().then(renderAll);
  renderAll();
}
