/* preview-snapshot.js —— 冷启动 B1 后台热身进度胶囊 + B2 上次全曲预览快照播放器（ADR-0017）. */

import { t } from './i18n.js';
import { api } from './api.js';
import { bus } from './events.js';
import {
  store,
  setPlayhead,
  setError,
  toast,
  setLiveWarmup,
  setPreviewSnapshot,
} from './state.js';
import { playHost } from './playback.js';

let audioEl = null;
let rafId = 0;
let els = { snapBtn: null, switchBtn: null, rebuildBtn: null, warmupPill: null };
let wasWarmupActive = false;
let readyHideTimer = 0;
let statusRefreshTimer = 0;
let rebuilding = false;

function stopSnapshotAudio({ keepPlayhead = true } = {}) {
  if (rafId) {
    cancelAnimationFrame(rafId);
    rafId = 0;
  }
  const pos = audioEl ? Math.max(0, Number(audioEl.currentTime) || 0) : Math.max(0, store.playhead || 0);
  if (audioEl) {
    try {
      audioEl.pause();
    } catch (e) { /* ignore */ }
  }
  const wasPlaying = !!store.previewSnapshot.playingSnapshot;
  setPreviewSnapshot({ playingSnapshot: false, sourceMode: 'live' });
  if (keepPlayhead && wasPlaying) setPlayhead(pos);
  renderControls();
  return pos;
}

function tickSnapshotPlayhead() {
  if (!store.previewSnapshot.playingSnapshot || !audioEl) {
    rafId = 0;
    return;
  }
  if (!audioEl.paused && Number.isFinite(audioEl.currentTime)) {
    setPlayhead(Math.max(0, audioEl.currentTime));
  }
  rafId = requestAnimationFrame(tickSnapshotPlayhead);
}

function ensureAudioElement() {
  if (audioEl) return audioEl;
  audioEl = document.createElement('audio');
  audioEl.preload = 'none';
  audioEl.addEventListener('ended', () => {
    stopSnapshotAudio({ keepPlayhead: false });
    setPlayhead(0);
    toast(t('预览快照播放完毕'));
  });
  audioEl.addEventListener('error', () => {
    if (!store.previewSnapshot.playingSnapshot) return;
    stopSnapshotAudio({ keepPlayhead: true });
    setError(t('预览快照音频加载失败'));
  });
  return audioEl;
}

function renderWarmupPill() {
  const pill = els.warmupPill;
  if (!pill) return;
  const w = store.liveWarmup || { active: false, ready: 0, total: 0, currentTrack: '' };
  const active = !!w.active;
  const total = Number(w.total) || 0;
  const ready = Number(w.ready) || 0;
  const trackName = String(w.currentTrack || '').trim();

  if (active && total > 0) {
    clearTimeout(readyHideTimer);
    readyHideTimer = 0;
    wasWarmupActive = true;
    pill.hidden = false;
    pill.className = 'live-warmup-pill active';
    pill.textContent = trackName
      ? t('热身中 {ready}/{total} 轨（{name}）', { ready, total, name: trackName })
      : t('热身中 {ready}/{total} 轨', { ready, total });
    renderControls();
    return;
  }

  if (wasWarmupActive && total > 0 && ready >= total) {
    wasWarmupActive = false;
    pill.hidden = false;
    pill.className = 'live-warmup-pill ready';
    pill.textContent = t('已唤醒 {ready}/{total} 轨 · 实时就绪', { ready, total });
    clearTimeout(readyHideTimer);
    readyHideTimer = setTimeout(() => {
      readyHideTimer = 0;
      if (!(store.liveWarmup && store.liveWarmup.active)) {
        pill.hidden = true;
      }
    }, 4500);
    renderControls();
    return;
  }

  if (!readyHideTimer) pill.hidden = true;
  renderControls();
}

function renderControls() {
  const snap = store.previewSnapshot || {};
  const warmup = store.liveWarmup || {};
  const exists = !!snap.exists;
  const stale = snap.state === 'stale';
  const playingSnap = !!snap.playingSnapshot;

  if (els.snapBtn) {
    els.snapBtn.hidden = !exists;
    els.snapBtn.classList.toggle('playing', playingSnap);
    els.snapBtn.classList.toggle('stale', exists && stale);
    const txt = els.snapBtn.querySelector('.btn-txt');
    if (txt) {
      if (playingSnap) {
        txt.textContent = stale ? t('快照小样 · 旧进度') : t('快照小样 · 暂停');
      } else {
        txt.textContent = stale ? t('快照试听（旧）') : t('快照试听');
      }
    }
    els.snapBtn.title = stale
      ? t('上次混音快照基于较早进度（不含刚改内容）；实时宿主就绪前可先秒听')
      : t('秒播上次保存的全曲混音快照（不等插件冷启动）');
  }

  if (els.switchBtn) {
    const liveReady = !!store.liveRunning && !warmup.active;
    els.switchBtn.hidden = !(playingSnap && liveReady);
  }
}

export function applySnapshotStatus(raw) {
  if (!raw || typeof raw !== 'object') return;
  const nextState = String(raw.state || (raw.exists ? 'stale' : 'missing'));
  setPreviewSnapshot({
    state: nextState,
    exists: !!raw.exists,
    rev: raw.rev != null ? Number(raw.rev) : null,
    duration: Number(raw.duration) || 0,
    updatedAt: raw.updated_at != null ? Number(raw.updated_at) : null,
    url: raw.url || null,
  });
  renderControls();
}

export async function refreshSnapshotStatus(project = store.project) {
  if (!project) {
    applySnapshotStatus({ state: 'missing', exists: false });
    return null;
  }
  try {
    const res = await api.previewSnapshotStatus(project);
    if (project === store.project) applySnapshotStatus(res);
    return res;
  } catch (e) {
    return null;
  }
}

export async function toggleSnapshotPlayback() {
  const snap = store.previewSnapshot || {};
  if (!snap.exists || !store.project) {
    setError(t('当前工程还没有可用的全曲预览快照，可先在「文件 → 生成/刷新预览快照」生成'));
    return;
  }
  if (snap.playingSnapshot) {
    stopSnapshotAudio({ keepPlayhead: true });
    toast(t('已暂停快照试听'));
    return;
  }
  if (store.playing === 'host' && store.project) {
    try {
      await api.playStop(store.project);
    } catch (e) { /* ignore */ }
  }
  const el = ensureAudioElement();
  const targetUrl = snap.url || api.previewSnapshotAudioUrl(store.project, snap.updatedAt);
  if (el.getAttribute('data-src') !== targetUrl) {
    el.setAttribute('data-src', targetUrl);
    el.src = targetUrl;
  }
  const startAt = Math.max(0, Number(store.playhead) || 0);
  if (snap.duration > 0 && startAt < snap.duration) {
    try {
      el.currentTime = startAt;
    } catch (e) { /* seek before metadata handled in loadedmetadata */ }
  }
  setPreviewSnapshot({ playingSnapshot: true, sourceMode: 'snapshot' });
  renderControls();
  try {
    await el.play();
    rafId = requestAnimationFrame(tickSnapshotPlayhead);
    toast(
      snap.state === 'stale'
        ? t('正在播放快照小样（基于较早进度，可能不含刚刚的编辑）')
        : t('正在播放快照小样（零等待预览 · 非实时引擎）'),
    );
  } catch (e) {
    stopSnapshotAudio({ keepPlayhead: true });
    setError(t('预览快照播放失败：') + ((e && e.message) || e));
  }
}

export async function switchToLiveFromSnapshot() {
  const pos = stopSnapshotAudio({ keepPlayhead: true });
  setPlayhead(pos);
  await playHost();
}

export async function rebuildSnapshotNow() {
  if (!store.project) {
    setError(t('先打开一个工程'));
    return null;
  }
  if (rebuilding) return null;
  rebuilding = true;
  if (els.rebuildBtn) els.rebuildBtn.disabled = true;
  toast(t('正在生成全曲预览快照，请稍候…'));
  try {
    const res = await api.rebuildPreviewSnapshot(store.project);
    applySnapshotStatus(res);
    toast(t('预览快照已更新，后续打开工程可秒播试听'));
    return res;
  } catch (e) {
    setError(t('生成预览快照失败：') + ((e && e.message) || e));
    return null;
  } finally {
    rebuilding = false;
    if (els.rebuildBtn) els.rebuildBtn.disabled = false;
  }
}

export function resetForProjectSwitch() {
  stopSnapshotAudio({ keepPlayhead: false });
  wasWarmupActive = false;
  clearTimeout(readyHideTimer);
  readyHideTimer = 0;
  setLiveWarmup({ active: false, ready: 0, total: 0, currentTrack: '', pendingTracks: [] });
  applySnapshotStatus({ state: 'missing', exists: false });
}

export function init(opts) {
  els = {
    snapBtn: (opts && opts.snapBtn) || null,
    switchBtn: (opts && opts.switchBtn) || null,
    rebuildBtn: (opts && opts.rebuildBtn) || null,
    warmupPill: (opts && opts.warmupPill) || null,
  };
  if (els.snapBtn) els.snapBtn.addEventListener('click', toggleSnapshotPlayback);
  if (els.switchBtn) els.switchBtn.addEventListener('click', switchToLiveFromSnapshot);
  if (els.rebuildBtn) els.rebuildBtn.addEventListener('click', rebuildSnapshotNow);

  bus.on('live_warmup', renderWarmupPill);
  bus.on('live_sync', (d) => {
    if (d && d.warmup) setLiveWarmup(d.warmup);
  });
  bus.on('preview_snapshot', (d) => {
    applySnapshotStatus(d);
  });
  bus.on('playback_start', () => {
    if (store.previewSnapshot.playingSnapshot) stopSnapshotAudio({ keepPlayhead: false });
    else renderControls();
  });
  bus.on('transport_stop', () => {
    if (store.previewSnapshot.playingSnapshot) {
      stopSnapshotAudio({ keepPlayhead: false });
      setPlayhead(0);
    }
  });
  bus.on('user_seek', (sec) => {
    if (!store.previewSnapshot.playingSnapshot || !audioEl) return;
    const tSec = Math.max(0, Number(sec) || 0);
    try {
      audioEl.currentTime = tSec;
    } catch (e) { /* ignore */ }
  });
  bus.on('state_updated', () => {
    if (!store.project || !store.previewSnapshot.exists) return;
    clearTimeout(statusRefreshTimer);
    statusRefreshTimer = setTimeout(() => {
      statusRefreshTimer = 0;
      refreshSnapshotStatus(store.project);
    }, 150);
  });

  renderWarmupPill();
  renderControls();
}
