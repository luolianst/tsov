/* playback.js —— 实时宿主传输、播放头、循环与 sidecar 电平表接线。
   M2：项目播放只走 tsov-host；浏览器不承载项目音频，也不创建 WebAudio 上下文。
   M1：播放 ⇄ 真暂停；停止回本次起播点；双击停止 / Home 回零。 */
import { t } from './i18n.js';

import { api } from './api.js';
import { bus } from './events.js';
import {
  KEYS_W, store, setPlayhead, setPlaying, setLoopOn, setMetronome,
  setView, toast, setError, setMeter, setLiveMetrics, setLiveOperation, resumeFollow,
} from './state.js';
import { noteLiveLoad } from './warnings.js';

let rafId = 0;
let liveBase = 0;        // 最近一帧 SSE 播放头（秒）
let liveAt = 0;          // 该帧到达的 performance.now()
let liveSeen = false;    // 是否已有实时基线，用于 SSE 帧间平滑
let lastPlayStart = 0;   // 本次播放起点（单击停止回这里）
let pausedAt = 0;        // 真暂停位置（续播不改 lastPlayStart）
let isPaused = false;
let hostPending = null;
function cancelPendingPlay() {
  if (!hostPending) return;
  clearInterval(hostPending.timer);
  hostPending = null;
  const btn = document.getElementById('btn-play');
  if (btn) {
    btn.disabled = false;
    const label = btn.querySelector('.btn-txt');
    if (label) label.textContent = t('播放');
  }
}
let operationPill = null;

function renderLiveOperation(operation = store.liveOperation) {
  if (!operationPill) return;
  if (operation?.project && operation.project !== store.project) return;
  const state = String(operation && operation.state || 'idle');
  if (state === 'loading') {
    const seconds = Math.max(0, Math.floor((Number(operation.elapsed_ms) || 0) / 1000));
    const phase = String(operation.phase || '');
    const phaseText = phase === 'waiting_for_prewarm'
      ? t('音源加载中，完成后自动播放')
      : phase === 'graph_patch' || phase === 'loading_plugin_graph' || phase === 'starting_host'
        ? t('正在加载插件图')
        : phase === 'opening_plugin_editor'
          ? t('正在打开插件窗口')
          : phase === 'acquiring_audio_device'
            ? t('正在准备音频设备')
            : t('正在准备实时宿主');
    operationPill.textContent = `${phaseText} · ${seconds}s`;
    operationPill.title = String(operation.error || t('实时插件加载状态'));
    operationPill.className = 'live-operation-pill active';
    operationPill.hidden = false;
    const btnLabel = document.querySelector('#btn-play .btn-txt');
    if (btnLabel && hostPending) btnLabel.textContent = t('加载');
    return;
  }
  if (state === 'failed') {
    operationPill.textContent = operation.retryable
      ? t('实时插件加载失败，可重试')
      : t('实时插件加载失败');
    operationPill.title = String(operation.error || t('实时插件加载失败'));
    operationPill.className = 'live-operation-pill failed';
    operationPill.hidden = false;
    return;
  }
  if (state === 'cancelled') {
    operationPill.textContent = t('实时插件加载已取消');
    operationPill.title = t('实时插件加载已取消');
    operationPill.className = 'live-operation-pill';
    operationPill.hidden = false;
    return;
  }
  operationPill.hidden = true;
  operationPill.textContent = '';
  operationPill.title = t('实时插件加载状态');
  operationPill.className = 'live-operation-pill';
}

/* ---------------- 实时立体声电平表（M3.3 sidecar 峰值入口） ---------------- */

let meterHold = [0, 0], meterClipT = 0, meterLastPush = 0;

function clamp01(v) {
  const n = Number(v);
  return Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : 0;
}

function setFill(sel, v) {
  const el = document.querySelector(sel);
  if (!el) return;
  const value = clamp01(v);
  el.style.width = Math.round(value * 100) + '%';
  el.classList.toggle('hot', value >= 0.85);
}

function setHoldMark(sel, v) {
  const el = document.querySelector(sel);
  if (el) el.style.left = Math.round(clamp01(v) * 100) + '%';
}

/** 将实时宿主发布的左右峰值写入电平表与 __tsovState.meter。 */
export function updateMeter(l, r) {
  const now = performance.now();
  const lv = [clamp01(l), clamp01(r)];
  for (let i = 0; i < 2; i++) meterHold[i] = Math.max(lv[i], meterHold[i] * 0.94);
  if (lv[0] >= 0.999 || lv[1] >= 0.999) meterClipT = now;
  const clip = (now - meterClipT) < 1500;
  setFill('#mt-l', lv[0]);
  setFill('#mt-r', lv[1]);
  setHoldMark('#mt-lh', meterHold[0]);
  setHoldMark('#mt-rh', meterHold[1]);
  const clipEl = document.querySelector('#mt-clip');
  if (clipEl) clipEl.hidden = !clip;
  if (now - meterLastPush > 100) {
    meterLastPush = now;
    setMeter({
      l: Math.round(lv[0] * 1000) / 1000,
      r: Math.round(lv[1] * 1000) / 1000,
      hold_l: Math.round(meterHold[0] * 1000) / 1000,
      hold_r: Math.round(meterHold[1] * 1000) / 1000,
      clip,
    });
  }
}

function decayMeter() {
  updateMeter(0, 0);
}

/* ---------------- 播放头动画 ---------------- */

function followStep() {
  if (!store.playing || store.followPaused || store.followMode === 'off') return;
  const hostEl = store.viewMode === 'single'
    ? document.getElementById('roll')
    : document.getElementById('lanes');
  const w = hostEl ? hostEl.getBoundingClientRect().width : 0;
  const pxPerSec = (store.view && store.view.pxPerSec) || 90;
  const visSec = Math.max(0.5, (w - KEYS_W) / Math.max(1, pxPerSec));
  const sc = (store.view && store.view.scrollSec) || 0;
  const ph = Math.max(0, store.playhead || 0);
  if (store.followMode === 'smooth') {
    const target = Math.max(0, ph - visSec * 0.40);
    if (ph > sc + visSec * 0.40 || ph < sc) setView({ scrollSec: target });
  } else if (ph > sc + visSec * 0.90 || ph < sc) {
    setView({ scrollSec: Math.max(0, ph - visSec * 0.10) });
  }
}

function tick() {
  if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
    if (store.playing === 'host' && liveSeen) {
      /* SSE 30Hz 帧之间按 rAF 插值；循环区间内用本地时间补齐。 */
      let p = liveBase + (performance.now() - liveAt) / 1000;
      const L = store.loop;
      if (store.loopOn && L && L.end > L.start && p >= L.end) {
        p = L.start + ((p - L.start) % (L.end - L.start));
      }
      setPlayhead(Math.max(0, p));
    } else if (!store.playing) {
      decayMeter();
    }
    followStep();
  }
  rafId = requestAnimationFrame(tick);
}

function ensureRaf() {
  if (!rafId) rafId = requestAnimationFrame(tick);
}

/* ---------------- 定位 / 回零 ---------------- */

/** 定位播放轴（标尺点击 / 书签双击）；宿主播放中通过 sidecar seek。 */
export function seekTo(tSec) {
  const v = Math.max(0, Number(tSec) || 0);
  setPlayhead(v);
  lastPlayStart = v;
  pausedAt = v;
  if (store.playing === 'host' && store.project) {
    liveBase = v;
    liveAt = performance.now();
    liveSeen = true;
    api.seek(store.project, v).catch(() => {});
  }
  bus.dispatch('user_seek', v);
}

/** 回零点（Home）。 */
export function rewind() {
  seekTo(0);
}

/* ---------------- 播放控制 ---------------- */

/** 统一播放入口：项目播放只走实时宿主。 */
export async function play() {
  return playHost();
}

/** Space / 播放键：播放 ⇄ 真暂停；续播从当前播放头继续。 */
export async function togglePlay() {
  if (store.playing) {
    await pauseAll();
    return;
  }
  await play();
}

export async function pauseAll() {
  if (store.playing !== 'host') return;
  pausedAt = Math.max(0, Number(store.playhead) || 0);
  try {
    const r = await api.playPause(store.project);
    const value = Number(r && r.playhead);
    if (Number.isFinite(value)) pausedAt = Math.max(0, value);
    isPaused = true;
    liveSeen = false;
    setPlaying(null);
    setPlayhead(pausedAt);
    decayMeter();
  } catch (e) {
    setError(t('暂停失败：') + e.message);
  }
}

/** 只停实时宿主，不改播放头；供换工程等调用方随后自行复位传输态。 */
export async function stopAll() {
  cancelPendingPlay();
  liveSeen = false;
  isPaused = false;
  setPlaying(null);
  decayMeter();
  bus.dispatch('transport_stop');
  if (store.project) {
    try { await api.playStop(store.project); } catch (e) { /* 停止无副作用 */ }
  }
}

/** ⏹ 单击：停止并回到本次播放起点。 */
export async function stopToOrigin() {
  cancelPendingPlay();
  const back = Math.max(0, Number(lastPlayStart) || 0);
  isPaused = false;
  pausedAt = back;
  liveSeen = false;
  setPlaying(null);
  setPlayhead(back);
  decayMeter();
  bus.dispatch('transport_stop');
  if (store.project) {
    try { await api.playStop(store.project, { seek: back }); } catch (e) { /* 停止无副作用 */ }
  }
}

/** ⏹ 双击：停止并回零点。 */
export async function stopToZero() {
  cancelPendingPlay();
  isPaused = false;
  liveSeen = false;
  setPlaying(null);
  rewind();
  decayMeter();
  bus.dispatch('transport_stop');
  if (store.project) {
    try { await api.playStop(store.project, { seek: 0 }); } catch (e) { /* 停止无副作用 */ }
  }
}

export async function playHost() {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  if (hostPending) return;
  const playProject = store.project;
  resumeFollow();
  const pending = hostPending = { timer: null };
  const current = () => hostPending === pending && store.project === playProject;
  const btn = document.getElementById('btn-play');
  const btnLabel = btn ? btn.querySelector('.btn-txt') : null;
  const restoreLabel = btnLabel ? btnLabel.textContent : '';
  if (btn) btn.disabled = true;
  if (btnLabel) btnLabel.textContent = t('加载');
  const resumeFromPause = isPaused;
  const L = store.loop;
  let from = Math.max(0, store.playhead || 0);
  if (!resumeFromPause && store.loopOn && L && (from < L.start || from >= L.end)) from = L.start;
  const body = { start: from, metronome: !!store.metronome };
  if (store.loopOn && L) body.loop = [L.start, L.end];
  if (!resumeFromPause) lastPlayStart = body.start;
  pausedAt = body.start;
  try {
    toast(t('正在启动音频引擎…'));
    let polling = false;
    const refreshOperation = async () => {
      if (!current() || polling) return;
      polling = true;
      try {
        const status = await api.liveStatus(playProject);
        const operation = status && status.plugin_load;
        if (current() && operation && operation.project === playProject && operation.action === 'play') {
          setLiveOperation(operation);
        }
      } catch (e) { /* loading status is advisory; the play request remains authoritative */ }
      finally { polling = false; }
    };
    pending.timer = window.setInterval(() => { void refreshOperation(); }, 700);
    const r = await api.play(playProject, body);
    if (!current() || (r && r.superseded)) return;
    if (r && r.mode === 'live') {
      isPaused = false;
      if (r.device_fallback) {
        toast(t('独占模式不可用，已用共享模式播放（延迟可能略高）'));
      } else {
        toast(t('实时播放中（sidecar；⏹ 停止）…'));
      }
    } else {
      toast(t('宿主播放完毕（') + r.duration + 's）');
    }
  } catch (e) {
    if (current()) setError(String(e && e.message ? e.message : e));
  } finally {
    clearInterval(pending.timer);
    if (current()) {
      hostPending = null;
      if (btn) btn.disabled = false;
      if (btnLabel) btnLabel.textContent = store.playing ? t('暂停') : restoreLabel;
      try {
        const status = await api.liveStatus(playProject);
        if (!hostPending && store.project === playProject && status?.plugin_load?.project === playProject) {
          setLiveOperation(status.plugin_load);
        }
      } catch (e) { /* keep the last observable operation state */ }
    }
  }
}

export function init(opts) {
  const playBtn = opts.playBtn;
  operationPill = opts.operationPill || null;
  bus.on('live_operation', (operation) => renderLiveOperation(operation));
  renderLiveOperation();
  if (playBtn) playBtn.addEventListener('click', togglePlay);

  const syncTransportUi = () => {
    if (!playBtn) return;
    const playing = !!store.playing;
    playBtn.classList.toggle('playing', playing);
    const use = playBtn.querySelector('use');
    if (use) use.setAttribute('href', playing ? 'icons.svg#pause' : 'icons.svg#play');
    const txt = playBtn.querySelector('.btn-txt');
    if (txt && !hostPending) txt.textContent = playing ? t('暂停') : t('播放');
  };
  bus.on('playing', syncTransportUi);
  bus.on('state', syncTransportUi);
  syncTransportUi();

  if (opts.stopBtn) {
    let stopClickTimer = 0;
    opts.stopBtn.addEventListener('click', (e) => {
      if (e.detail > 1) return;
      clearTimeout(stopClickTimer);
      stopClickTimer = setTimeout(() => {
        stopClickTimer = 0;
        stopToOrigin();
      }, 220);
    });
    opts.stopBtn.addEventListener('dblclick', (e) => {
      e.preventDefault();
      clearTimeout(stopClickTimer);
      stopClickTimer = 0;
      stopToZero();
    });
  }

  /* 循环 / 节拍器开关：节拍器声音由 M3.3 sidecar 实现。 */
  const { loopBtn, metroBtn } = opts;
  if (loopBtn) loopBtn.addEventListener('click', () => {
    if (!store.loop) { setError(t('先划循环区间：在标尺上右键拖动')); return; }
    setLoopOn(!store.loopOn);
    toast(store.loopOn
      ? t('循环开（区间 ') + store.loop.start.toFixed(1) + '–' + store.loop.end.toFixed(1) + 's）'
      : t('循环关'));
  });
  if (metroBtn) metroBtn.addEventListener('click', () => {
    setMetronome(!store.metronome);
    if (store.project) {
      api.setMetronome(store.project, store.metronome).catch(() => {});
    }
    toast(store.metronome ? t('节拍器开') : t('节拍器关'));
  });
  bus.on('markers', () => {
    if (loopBtn) loopBtn.classList.toggle('on', store.loopOn);
    if (metroBtn) metroBtn.classList.toggle('on', store.metronome);
  });

  /* 关窗 / 刷新：先停播，避免旧工程 sidecar 继续发声。 */
  window.addEventListener('pagehide', () => {
    if (!store.project) return;
    const url = '/api/projects/' + encodeURIComponent(store.project) + '/play/stop';
    try {
      if (navigator.sendBeacon) navigator.sendBeacon(url, new Blob(['{}'], { type: 'application/json' }));
      else fetch(url, { method: 'POST', keepalive: true });
    } catch (e) { /* 页面已在卸载 */ }
  });

  bus.on('playback_start', (d) => {
    const start = Math.max(0, Number(d && d.start) || 0);
    liveBase = start;
    liveAt = performance.now();
    liveSeen = true;
    isPaused = false;
    setPlaying('host');
    setPlayhead(start);
    updateMeter(0, 0);
    ensureRaf();
  });

  bus.on('playhead', (d) => {
    if (store.playing !== 'host' || !d) return;
    const p = Math.max(0, Number(d.playhead) || 0);
    liveBase = p;
    liveAt = performance.now();
    liveSeen = true;
    setPlayhead(p);
    /* M3.3：sidecar 在 playhead 事件中携带左右 master peak。 */
    const l = Number(d.masterPeakL);
    const r = Number(d.masterPeakR);
    if (Number.isFinite(l) || Number.isFinite(r)) {
      updateMeter(Number.isFinite(l) ? l : 0, Number.isFinite(r) ? r : 0);
    }
    const renderLoad = Number(d.render_load);
    const peakRenderLoad = Number(d.peak_render_load);
    const budgetUs = Number(d.budget_us);
    const blockSize = Number(d.block_size);
    setLiveMetrics({
      renderLoad: Number.isFinite(renderLoad) ? renderLoad : 0,
      peakRenderLoad: Number.isFinite(peakRenderLoad) ? peakRenderLoad : 0,
      overloadedTracks: Array.isArray(d.overloaded_tracks) ? d.overloaded_tracks : [],
      blockSize: Number.isFinite(blockSize) ? blockSize : store.liveBlockSize,
      running: true,
    });
    if (store.playing === 'host' && Number.isFinite(renderLoad)) {
      noteLiveLoad({
        project: store.project,
        renderLoad,
        overloadedTracks: Array.isArray(d.overloaded_tracks) ? d.overloaded_tracks : [],
        budgetUs: Number.isFinite(budgetUs) ? budgetUs : 0,
      });
    }
  });

  bus.on('playback_stop', () => {
    liveSeen = false;
    isPaused = false;
    if (store.playing === 'host') setPlaying(null);
    decayMeter();
  });

  bus.on('playback_pause', (d) => {
    liveSeen = false;
    isPaused = true;
    if (store.playing === 'host') setPlaying(null);
    if (d && Number.isFinite(Number(d.playhead))) {
      pausedAt = Math.max(0, Number(d.playhead));
      setPlayhead(pausedAt);
    }
    decayMeter();
  });

  bus.dispatch('markers');
}
