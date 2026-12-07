/* warnings.js —— 插件静音警告卡（播放 / 导出拦截共用）。
   编辑器入口统一走命令层；live 多窗口关窗时同步状态回工程。 */
import { t } from './i18n.js';
import { store, toast } from './state.js';
import { api } from './api.js';
import { bus } from './events.js';

let el = null;

export function showWarnings(list) {
  store.warnings = Array.isArray(list) ? list.slice() : [];
  render();
}

function clearWarnings() { showWarnings([]); }

function render() {
  if (!el) return;
  const ws = store.warnings || [];
  el.hidden = !ws.length;
  if (!ws.length) { el.innerHTML = ''; return; }
  el.innerHTML = '';
  const hd = document.createElement('div');
  hd.className = 'warn-hd';
  hd.textContent = '⚠ ' + t('插件无输出提醒');
  el.appendChild(hd);
  for (const w of ws) {
    const row = document.createElement('div');
    row.className = 'warn-row';
    row.textContent = t('「{name}」{plugin}：有音符但无输出（{n} 音符）', {
      name: w.name || ('track ' + w.track),
      plugin: w.plugin_name || w.plugin || '',
      n: w.notes_count || 0,
    });
    if (w.hint) {
      const hint = document.createElement('div');
      hint.className = 'warn-hint';
      hint.textContent = w.hint;
      row.appendChild(hint);
    }
    el.appendChild(row);
  }
  const ft = document.createElement('div');
  ft.className = 'warn-ft';
  const bOpen = document.createElement('button');
  bOpen.id = 'warn-open';
  bOpen.textContent = t('打开插件界面');
  bOpen.disabled = !ws.some((w) => typeof w.track === 'number');
  bOpen.title = t('打开该轨的插件界面（实时宿主中修改参数直接生效，无需重渲）');
  const bClose = document.createElement('button');
  bClose.id = 'warn-close';
  bClose.textContent = t('忽略');
  ft.appendChild(bOpen);
  ft.appendChild(bClose);
  el.appendChild(ft);
}

/* ---- P62b / W3：打开插件界面（乐器 + VST3 效果器，live 多窗口边播边调） ---- */

let watchTimer = 0;
let settledOpenCount = 0;
let pendingOpenCount = 0;
let knownClosedEpoch = 0;
const seenLiveWindows = new Map();

function liveWinKey(w) {
  if (!w) return '';
  if (w.window_uid) return String(w.window_uid);
  if (w.slot_uid) {
    return String(w.slot_uid) + '@' + Number(w.instance_generation || 1);
  }
  if (w.state_path) return String(w.target || 'track') + ':state:' + String(w.state_path);
  return String(w.target || 'track') + ':' + Number(w.track || 0) + ':' + Number(w.fx_index || 0);
}

function liveWinAliases(w) {
  const out = new Set();
  if (!w) return out;
  out.add(liveWinKey(w));
  if (w.window_uid) out.add(String(w.window_uid));
  if (w.slot_uid) {
    out.add(String(w.slot_uid));
    out.add(String(w.slot_uid) + '@' + Number(w.instance_generation || 1));
  }
  if (w.state_path) out.add(String(w.target || 'track') + ':state:' + String(w.state_path));
  out.add(String(w.target || 'track') + ':' + Number(w.track || 0) + ':' + Number(w.fx_index || 0));
  return out;
}

function sameLiveWindow(a, b) {
  const aa = liveWinAliases(a);
  for (const key of liveWinAliases(b)) if (aa.has(key)) return true;
  return false;
}

function recentCloseReason(w, status) {
  const records = [];
  for (const source of [status && status.recent_closed, status && status.closed_windows]) {
    if (Array.isArray(source)) records.push(...source.filter((x) => x && typeof x === 'object'));
  }
  for (const record of records) {
    if (sameLiveWindow(w, record)) return String(record.reason || '');
  }
  return String((status && status.reason) || '');
}

function toSyncTarget(rawTarget) {
  const s = String(rawTarget || 'track');
  if (s === 'master_effect' || s === 'master') return 'master';
  if (s === 'effect' || s === 'track_effect') return 'effect';
  return 'instrument';
}

async function syncClosedLiveWindow(w, reason) {
  if (!store.project || !w || !w.state_path) return;
  const target = toSyncTarget(w.target);
  try {
    await api.syncEditorState(store.project, {
      target,
      track: Number(w.track || 0),
      fx_index: Number(w.fx_index || 0),
      state_path: String(w.state_path),
      window_uid: w.window_uid || null,
      slot_uid: w.slot_uid || null,
      instance_generation: Number(w.instance_generation || 1),
    });
    toast(t('已保存插件状态（免重启同步）'));
  } catch (e) { /* 静默：状态同步失败不阻断关窗流程 */ }
  bus.dispatch('editor_closed', {
    mode: 'live',
    target,
    track: Number(w.track || 0),
    fx_index: Number(w.fx_index || 0),
    plugin: w.plugin || null,
    state_path: w.state_path || null,
    window_uid: w.window_uid || null,
    slot_uid: w.slot_uid || null,
    instance_generation: Number(w.instance_generation || 1),
    reason: reason || 'user',
  });
}

function notifyClosedLiveWindow(w, reason) {
  bus.dispatch('editor_closed', {
    mode: 'live',
    target: toSyncTarget(w && w.target),
    track: Number((w && w.track) || 0),
    fx_index: Number((w && w.fx_index) || 0),
    plugin: (w && w.plugin) || null,
    state_path: (w && w.state_path) || null,
    window_uid: (w && w.window_uid) || null,
    slot_uid: (w && w.slot_uid) || null,
    instance_generation: Number((w && w.instance_generation) || 1),
    reason: reason || 'removed',
  });
}

async function openEditorCommand(label, ops, liveHint) {
  if (!store.project) return;
  pendingOpenCount++;
  startEditorWatch(() => pendingOpenCount === 0 && settledOpenCount > 0);
  let ok = false;
  let errMsg = '';
  try {
    const r = await api.postBatch(store.project, label, ops, null);
    ok = !!(r && r.applied > 0);   /* 命令层拒绝 = HTTP 200 + applied:0（不 reject） */
    if (!ok && r && Array.isArray(r.errors) && r.errors.length) errMsg = String(r.errors[0]);
  } catch (e) {
    errMsg = (e && e.message) || String(e);
  } finally {
    pendingOpenCount = Math.max(0, pendingOpenCount - 1);
  }
  if (ok) {
    settledOpenCount++;
    try {
      const st = await api.editorStatus(store.project);
      if (st && st.mode === 'live') {
        knownClosedEpoch = Number(st.closed_epoch || knownClosedEpoch || 0);
        for (const w of (st.windows || [])) {
          if (w && w.state_path) seenLiveWindows.set(liveWinKey(w), w);
        }
        toast(liveHint || t('实时插件界面已打开 —— 可直接点播放/循环边听边调，支持多窗口同时打开'));
        return;
      }
    } catch (e) { /* 查状态异常仍保留监视 */ }
    toast(t('插件界面已打开 —— 完成界面内操作后关闭窗口，实时状态会同步回工程'));
    return;
  }
  let open = false;
  let mode = 'worker';
  try {
    const st = await api.editorStatus(store.project);
    open = !!(st && st.open);
    mode = (st && st.mode) || 'worker';
  } catch (e) { /* 查不到按失败处理 */ }
  if (open && mode !== 'live') {
    toast(t('已有插件界面打开中 —— 请先完成该窗口的操作并关闭（一次只能开一个）'));
    return;
  }
  if (!open && seenLiveWindows.size === 0 && pendingOpenCount === 0) stopEditorWatch();
  toast(t('打开插件界面失败：') + errMsg);
}

async function openEditorFor(ws) {
  const w = ws.find((x) => typeof x.track === 'number');
  if (!w) return;
  await openPluginEditor(w.track);
}

/* P62b-5a（c+）：vst3 音源轨常驻开窗入口 */
export async function openPluginEditor(trackIndex) {
  if (typeof trackIndex !== 'number' || !store.project) return;
  await openEditorCommand(
    t('打开插件界面'),
    [{ op: 'open_instrument_editor', track: trackIndex }],
    t('实时插件界面已打开 —— 可直接点播放/循环边听边调，支持多窗口同时打开')
  );
}

/* W3（P63）：VST3 效果器轨/Master 常驻开窗入口 */
export async function openEffectEditor(target, trackIndex, fxIndex) {
  if (!store.project || typeof fxIndex !== 'number') return;
  const tgt = target === 'master' ? 'master' : 'track';
  const trk = tgt === 'master' ? 0 : Number(trackIndex || 0);
  await openEditorCommand(
    t('打开效果器界面'),
    [{ op: 'open_effect_editor', track: trk, value: { target: tgt, index: fxIndex } }],
    t('实时效果器界面已打开 —— 可直接边播边调箱模/参数，支持多窗口同时打开')
  );
}

function stopEditorWatch() {
  clearInterval(watchTimer);
  watchTimer = 0;
  settledOpenCount = 0;
  seenLiveWindows.clear();
}

function startEditorWatch(isSettled) {
  if (watchTimer) return;
  const t0 = Date.now();
  watchTimer = setInterval(async () => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    if (!store.project || Date.now() - t0 > 15 * 60 * 1000) { stopEditorWatch(); return; }
    try {
      const r = await api.editorStatus(store.project);
      if (!isSettled()) return;   /* C1：落定前 open=false 是「加载中」正常态，不得判关窗 */
      if (r && r.syncing) return; /* 热同步/重排期间窗口列表是暂态，不能当关窗 */
      if (r && r.mode === 'live') {
        const matched = new Set();
        for (const raw of (r.windows || [])) {
          const w = raw || {};
          let oldKey = '';
          let oldWindow = null;
          for (const [key, previous] of seenLiveWindows.entries()) {
            if (!matched.has(key) && sameLiveWindow(previous, w)) {
              oldKey = key;
              oldWindow = previous;
              break;
            }
          }
          if (oldKey) {
            seenLiveWindows.delete(oldKey);
          }
          const k = liveWinKey(w);
          seenLiveWindows.set(k, { ...(oldWindow || {}), ...w });
          matched.add(k);
        }
        const closedList = [];
        for (const [k, prev] of seenLiveWindows.entries()) {
          if (!matched.has(k)) closedList.push([k, prev]);
        }
        for (const [k, prev] of closedList) {
          seenLiveWindows.delete(k);
          const reason = recentCloseReason(prev, r);
          if (reason && reason !== 'user') {
            /* replaced/removed/degraded：只通知 UI 索引变化，不把旧窗口
               state 回写到新插件或已移动的新槽。 */
            notifyClosedLiveWindow(prev, reason);
          } else {
            await syncClosedLiveWindow(prev, reason || 'user');
          }
        }
        const ep = Number(r.closed_epoch || 0);
        if (ep > knownClosedEpoch) knownClosedEpoch = ep;
        if (!r.open && seenLiveWindows.size === 0 && pendingOpenCount === 0) {
          stopEditorWatch();
        }
        return;
      }
      if (!r.open) {
        if (r.syncing) return;
        if (seenLiveWindows.size > 0) {
          const leftover = Array.from(seenLiveWindows.values());
          seenLiveWindows.clear();
          for (const prev of leftover) {
            const reason = recentCloseReason(prev, r);
            if (reason && reason !== 'user') notifyClosedLiveWindow(prev, reason);
            else await syncClosedLiveWindow(prev, reason || 'user');
          }
        }
        stopEditorWatch();
        const payload = { mode: 'worker', plugin: r.plugin || null, state_path: r.state_path || null };
        /* S2.7 G1：P62b 关窗已保存 state；若 live sidecar 在跑，重启并加载同一 state。 */
        if (payload.plugin && payload.state_path && store.project) {
          try { await api.reloadLiveState(store.project, payload.plugin, payload.state_path); } catch (e) { /* 静默：live 未运行时无需重载 */ }
        }
        bus.dispatch('editor_closed', payload);
      }
    } catch (e) { /* 静默重试（服务重启等瞬时） */ }
  }, 1500);
}

export function initWarnings(root) {
  el = root;
  if (!el) return;
  el.addEventListener('click', (e) => {
    const id = e.target && e.target.id;
    if (id === 'warn-close') clearWarnings();
    if (id === 'warn-open') openEditorFor(store.warnings || []);
  });
  render();
}
