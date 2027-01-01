/* warnings.js —— 插件静音警告卡（播放 / 导出拦截共用）。
   编辑器入口统一走命令层；live 多窗口关窗时同步状态回工程。 */
import { t } from './i18n.js';
import { store, toast, setLiveMetrics } from './state.js';
import { api } from './api.js';
import { bus } from './events.js';
import { canFastFreeze, fastRender } from './fast-render.js';

let el = null;
let liveOverloadNotice = null;
let liveLoadProject = '';
let liveLoadStreak = 0;
const liveLoadNotifiedAt = new Map();
let staleFreezeDismissedKey = '';
let staleFreezeBusy = false;

export function showWarnings(list) {
  store.warnings = Array.isArray(list) ? list.slice() : [];
  render();
}

function clearWarnings() { showWarnings([]); }

/** Track consecutive overloaded playhead frames and surface one actionable card. */
export function noteLiveLoad({ project, renderLoad, overloadedTracks } = {}) {
  const name = String(project || '');
  const load = Number(renderLoad);
  if (!name || !Number.isFinite(load) || load < 0.90) {
    liveLoadStreak = 0;
    return;
  }
  if (name !== liveLoadProject) {
    liveLoadProject = name;
    liveLoadStreak = 0;
  }
  liveLoadStreak++;
  if (liveLoadStreak < 2) return;
  const now = Date.now();
  if (now - Number(liveLoadNotifiedAt.get(name) || 0) < 30_000) return;
  liveLoadNotifiedAt.set(name, now);
  liveLoadStreak = 0;
  liveOverloadNotice = {
    project: name,
    version: store.projectVersion,
    renderLoad: load,
    tracks: Array.from(new Set(
      (Array.isArray(overloadedTracks) ? overloadedTracks : [])
        .map((track) => Number(track))
        .filter((track) => Number.isInteger(track) && track >= 0)
    )),
  };
  render();
}

async function freezeOverloadedTrack(fast = false) {
  const notice = liveOverloadNotice;
  if (
    !notice
    || !notice.project
    || notice.project !== store.project
    || notice.version !== store.projectVersion
    || !notice.tracks.length
  ) return;
  const trackIdx = notice.tracks[0];
  if (fast) {
    const track = store.score?.tracks?.[trackIdx];
    if (!canFastFreeze(track) || track.freeze) return;
    await fastRender('freeze', trackIdx);
    return;
  }
  try {
    await api.freeze(store.project, trackIdx, false);
    setLiveMetrics({
      overloadedTracks: notice.tracks.filter((track) => track !== trackIdx),
    });
    liveOverloadNotice = null;
    render();
    toast(t('已冻结过载轨：轨 {index}', { index: trackIdx }));
  } catch (e) {
    toast(t('冻结失败：') + ((e && e.message) || e));
  }
}

async function enlargeLiveBuffer() {
  try {
    const result = await api.setLiveBlockSize(512);
    if (result && result.ok === false) {
      throw new Error(result.error || '');
    }
    const blockSize = Number(result && result.block_size) || 512;
    setLiveMetrics({ blockSize });
    const select = document.querySelector('#set-live-block-size');
    if (select) select.value = String(blockSize);
    liveOverloadNotice = null;
    render();
    toast(t('已调大音频缓冲到 512 样本。'));
  } catch (e) {
    toast(t('调节音频缓冲失败：') + ((e && e.message) || e));
  }
}

function getStaleFreezeNotice() {
  if (!store.project || !store.score || !Array.isArray(store.score.tracks)) return null;
  const statuses = store.freezeStatuses || {};
  const items = [];
  store.score.tracks.forEach((tr, ti) => {
    if (!tr || !tr.freeze) return;
    const st = statuses[String(ti)];
    if (st && st !== 'frozen') {
      items.push({ index: ti, name: tr.name || ('track ' + ti), state: st });
    }
  });
  if (!items.length) return null;
  const key = store.project + ':' + items.map((x) => x.index + ':' + x.state).join(',');
  if (staleFreezeDismissedKey === key) return null;
  return { project: store.project, key, items };
}

async function repairStaleFreeze() {
  if (!store.project || staleFreezeBusy) return;
  staleFreezeBusy = true;
  render();
  try {
    const res = await api.repairStaleFreeze(store.project);
    if (res && res.state) bus.dispatch('state_updated', res.state);
    else api.getState(store.project).then((s) => bus.dispatch('state_updated', s)).catch(() => {});
    const repairedCount = Array.isArray(res && res.repaired) ? res.repaired.length : 0;
    const failed = Array.isArray(res && res.failed) ? res.failed : [];
    if (failed.length) {
      toast(t('部分冻结轨重冻失败（成功 {ok} / 失败 {fail}）：{err}', {
        ok: repairedCount,
        fail: failed.length,
        err: failed[0].error || failed[0].name || '',
      }));
    } else if (repairedCount > 0) {
      toast(t('已重冻 {count} 条过期冻结轨', { count: repairedCount }));
    }
  } catch (e) {
    toast(t('重冻过期轨失败：') + ((e && e.message) || e));
  } finally {
    staleFreezeBusy = false;
    render();
  }
}

function render() {
  if (!el) return;
  const ws = store.warnings || [];
  const staleNotice = getStaleFreezeNotice();
  el.hidden = !ws.length && !liveOverloadNotice && !staleNotice;
  if (el.hidden) { el.innerHTML = ''; return; }
  el.innerHTML = '';
  if (staleNotice) {
    const section = document.createElement('div');
    section.className = 'warn-section';
    const hd = document.createElement('div');
    hd.className = 'warn-hd';
    hd.textContent = '❄ ' + t('冻结资产已过期/缺失');
    section.appendChild(hd);
    const row = document.createElement('div');
    row.className = 'warn-row';
    row.textContent = t('{n} 条冻结轨的音频资产已过期或缺失：{names}', {
      n: staleNotice.items.length,
      names: staleNotice.items.map((x) => x.name).join('、'),
    });
    const hint = document.createElement('div');
    hint.className = 'warn-hint';
    hint.textContent = t('重冻后即可恢复实时播放与全工程缓存；你也可在轨道右键单独解冻或重冻。');
    row.appendChild(hint);
    const actions = document.createElement('div');
    actions.className = 'warn-actions';
    const bRepair = document.createElement('button');
    bRepair.id = 'warn-repair-stale';
    bRepair.textContent = staleFreezeBusy ? t('重冻中…') : t('一键重冻过期轨');
    bRepair.disabled = staleFreezeBusy;
    const bDismiss = document.createElement('button');
    bDismiss.id = 'warn-stale-close';
    bDismiss.textContent = t('忽略');
    actions.appendChild(bRepair);
    actions.appendChild(bDismiss);
    row.appendChild(actions);
    section.appendChild(row);
    el.appendChild(section);
  }
  if (liveOverloadNotice) {
    const section = document.createElement('div');
    section.className = 'warn-section';
    const hd = document.createElement('div');
    hd.className = 'warn-hd';
    hd.textContent = '⚠ ' + t('实时渲染负载过高');
    section.appendChild(hd);
    const row = document.createElement('div');
    row.className = 'warn-row';
    row.textContent = t('当前渲染负载 {load}%，已连续两帧超过安全阈值。', {
      load: Math.round((Number(liveOverloadNotice.renderLoad) || 0) * 100),
    });
    const hint = document.createElement('div');
    hint.className = 'warn-hint';
    hint.textContent = t('渲染负载回落后可继续工作；也可先冻结重载轨或增大音频缓冲。');
    row.appendChild(hint);
    const actions = document.createElement('div');
    actions.className = 'warn-actions';
    const bFreeze = document.createElement('button');
    bFreeze.id = 'warn-freeze-overload';
    bFreeze.textContent = t('冻结过载轨');
    bFreeze.disabled = !liveOverloadNotice.tracks.length;
    bFreeze.title = liveOverloadNotice.tracks.length
      ? t('冻结首个过载轨（走命令层，保留工程可恢复性）')
      : t('实时宿主尚未报告具体过载轨');
    const bBuffer = document.createElement('button');
    bBuffer.id = 'warn-buffer-512';
    bBuffer.textContent = t('调大缓冲 (512)');
    bBuffer.title = t('立即把实时音频缓冲调到 512 样本，降低过载风险');
    const bDismiss = document.createElement('button');
    bDismiss.id = 'warn-overload-close';
    bDismiss.textContent = t('忽略');
    const index = liveOverloadNotice.tracks[0];
    const target = store.score?.tracks?.[index];
    if (target) {
      hint.textContent = '#' + (index + 1) + ' ' + (target.name || '') + ' · ' + hint.textContent;
    }
    if (canFastFreeze(target) && !target.freeze) {
      const quick = document.createElement('button');
      quick.id = 'warn-fast-freeze';
      quick.textContent = t('快速冻结');
      actions.appendChild(quick);
    }
    actions.appendChild(bFreeze);
    actions.appendChild(bBuffer);
    actions.appendChild(bDismiss);
    row.appendChild(actions);
    section.appendChild(row);
    el.appendChild(section);
  }
  if (ws.length) {
    const section = document.createElement('div');
    section.className = 'warn-section';
    const hd = document.createElement('div');
    hd.className = 'warn-hd';
    hd.textContent = '⚠ ' + t('插件无输出提醒');
    section.appendChild(hd);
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
      section.appendChild(row);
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
    section.appendChild(ft);
    el.appendChild(section);
  }
}

/* ---- P62b / W3：打开插件界面（乐器 + VST3 效果器，live 多窗口边播边调） ---- */

let watchTimer = 0;
let settledOpenCount = 0;
let pendingOpenCount = 0;
let knownClosedEpoch = 0;
let lastWorkerTarget = null;
const seenLiveWindows = new Map();

function liveWinKey(w) {
  if (!w) return '';
  if (w.state_path) return String(w.state_path);
  if (w.window_uid) return String(w.window_uid);
  if (w.slot_uid) {
    return String(w.slot_uid) + '@' + Number(w.instance_generation || 1);
  }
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
  if (a.state_path && b.state_path) return a.state_path === b.state_path;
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
    if (!sameLiveWindow(w, record)) continue;
    if (record.save_attempted && !record.saved_ok) {
      toast(t('插件状态保存失败，原预设未改变'));
      return 'save_failed';
    }
    return String(record.reason || '');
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
  if (!w || !w.project || !w.state_path) return;
  const target = toSyncTarget(w.target);
  try {
    await api.syncEditorState(w.project, {
      target,
      track: Number(w.track || 0),
      fx_index: Number(w.fx_index || 0),
      state_path: String(w.state_path),
      window_uid: w.window_uid || null,
      slot_uid: w.slot_uid || null,
      instance_generation: Number(w.instance_generation || 1),
    });
    toast(t('已保存插件状态（免重启同步）'));
  } catch (e) { toast(e.message); return; }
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
  const project = store.project;
  pendingOpenCount++;
  startEditorWatch(() => pendingOpenCount === 0 && settledOpenCount > 0);
  let ok = false;
  let errMsg = '';
  try {
    const r = await api.postBatch(project, label, ops, null);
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
      const st = await api.editorStatus(project);
      if (st && st.mode === 'live') {
        knownClosedEpoch = Number(st.closed_epoch || knownClosedEpoch || 0);
        for (const w of (st.windows || [])) {
          if (w && w.state_path) seenLiveWindows.set(liveWinKey(w), { ...w, project });
        }
        toast(liveHint || t('实时插件界面已打开 —— 可直接点播放/循环边听边调，支持多窗口同时打开'));
        return;
      }
    } catch (e) { /* 查状态异常仍保留监视 */ }
    const op = ops[0];
    lastWorkerTarget = { project, track: op.track, fx_index: op.value?.index || 0,
      target: op.op === 'open_instrument_editor' ? 'instrument' : (op.value.target === 'master' ? 'master' : 'effect') };
    toast(t('已请求打开插件界面，关窗后同步保存的状态'));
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
      const project = lastWorkerTarget?.project || store.project;
      const r = await api.editorStatus(project);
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
          seenLiveWindows.set(k, { ...oldWindow, ...w, project: oldWindow?.project || project });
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
        const owner = lastWorkerTarget;
        lastWorkerTarget = null;
        if (r.editor_error) {
          toast(t('插件界面或保存失败：') + r.editor_error);
          return;
        }
        if (owner && payload.state_path) {
          const { project: origin, ...slot } = owner;
          try {
            await api.syncEditorState(origin, { ...slot, state_path: payload.state_path });
          } catch (e) { toast(e.message); return; }
        }
        bus.dispatch('editor_closed', payload);
      }
    } catch (e) { /* 静默重试（服务重启等瞬时） */ }
  }, 1500);
}

export function initWarnings(root) {
  el = root;
  if (!el) return;
  bus.on('state', () => {
    if (liveOverloadNotice && (liveOverloadNotice.project !== store.project
        || liveOverloadNotice.version !== store.projectVersion)) {
      liveOverloadNotice = null;
    }
    if (staleFreezeDismissedKey && store.project && !staleFreezeDismissedKey.startsWith(store.project + ':')) {
      staleFreezeDismissedKey = '';
    }
    render();
  });
  el.addEventListener('click', (e) => {
    const id = e.target && e.target.id;
    if (id === 'warn-close') clearWarnings();
    if (id === 'warn-open') openEditorFor(store.warnings || []);
    if (id === 'warn-overload-close') { liveOverloadNotice = null; render(); }
    if (id === 'warn-freeze-overload') freezeOverloadedTrack();
    if (id === 'warn-fast-freeze') freezeOverloadedTrack(true);
    if (id === 'warn-buffer-512') enlargeLiveBuffer();
    if (id === 'warn-repair-stale') repairStaleFreeze();
    if (id === 'warn-stale-close') {
      const n = getStaleFreezeNotice();
      if (n) staleFreezeDismissedKey = n.key;
      render();
    }
  });
  render();
}
