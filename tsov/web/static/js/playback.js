/* playback.js —— 播放：浏览器 wav 试听（驱动播放头）+ 后端宿主播放（sounddevice）
   M-V8 E1：播放轴定位（seekTo/rewind）、循环区间（wav 过界回跳 / 宿主 loop 参数）、
   节拍器（WebAudio 合成，随播放走拍、强拍高音）、停止停在原地（Home 回零点）。 */
import { t } from './i18n.js';

import { api } from './api.js';
import { bus } from './events.js';
import { KEYS_W, store, setPlayhead, setPlaying, setLoopOn, setMetronome, setView, toast, setError, setMeter, resumeFollow, togglePlayEngine } from './state.js';
import { isEditorWatchActive, showWarnings } from './warnings.js';

let audio = null;        // <audio> wav 试听
let rafId = 0;
let hostT0 = 0;          // 后端播放起始时刻（playback_start；含 start 偏移）
let hostMode = 'host';   // S2.3：'live'=sidecar SSE 驱动；'wav'=旧阻塞路径（rAF 插值）
let liveBase = 0;        // S2.4：最近一帧 SSE 播放头（秒）
let liveAt = 0;          // S2.4：该帧到达的 performance.now()
let liveSeen = false;    // live 模式下是否已有基线，用于 30Hz 之间的平滑插值
let playGen = 0;         // E1 修复：起播代际——停止作废在途起播（加载中点⏹不再事后冒播）
let lastPlayStart = 0;   // 本次播放的起始点（Space 再按一下回到这里，不是 0/不是停下处）

/* ---------------- E5 段2：电平表（试听通路；MediaElementSource 单次绑定） ---------------- */

let meterCtx = null, meterSrc = null, meterSplit = null;
let meterAn = [null, null], meterBuf = [null, null];
let meterHold = [0, 0], meterClipT = 0, meterLastPush = 0, meterErr = null;
let meterBoundAudio = null, meterBypassed = false;

function ensureMeter() {
  if (meterBypassed) return null;
  if (meterCtx) return meterCtx;
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return null;
  try {
    const targetAudio = ensureAudio();
    meterCtx = new AC();
    meterSrc = meterCtx.createMediaElementSource(targetAudio);   // 单次绑定（audio 为单例）
    meterBoundAudio = targetAudio;
    meterSrc.connect(meterCtx.destination);                        // 监听原样出声
    meterSplit = meterCtx.createChannelSplitter(2);
    meterSrc.connect(meterSplit);
    for (let i = 0; i < 2; i++) {
      meterAn[i] = meterCtx.createAnalyser();
      meterAn[i].fftSize = 1024;
      meterBuf[i] = new Float32Array(meterAn[i].fftSize);
      meterSplit.connect(meterAn[i], i);
    }
  } catch (e) {
    meterErr = String((e && e.message) || e);
    try { console.error('[meter]', e); } catch (_) { /* 忽略 */ }
    meterCtx = null;   // 绑定失败（旧内核）→ 弃表，不影响播放
    meterBypassed = true;
  }
  return meterCtx;
}

/* CDP 诊断口：表初始化状态/错误 + 音频元素状态（不影响播放） */
export function meterDebug() {
  return {
    ok: !!meterCtx && !meterBypassed, bypassed: meterBypassed, err: meterErr,
    state: meterCtx ? meterCtx.state : null, an: !!meterAn[0],
    audio: audio ? {
      paused: audio.paused, ct: Math.round((audio.currentTime || 0) * 1000) / 1000,
      dur: Math.round((audio.duration || 0) * 1000) / 1000, ready: audio.readyState,
      err: audio.error ? ("code " + audio.error.code) : null, src: String(audio.src || "").slice(-24),
    } : null,
  };
}

function setFill(sel, v) {
  const el = document.querySelector(sel);
  if (!el) return;
  el.style.width = Math.round(Math.min(1, v) * 100) + '%';
  el.classList.toggle('hot', v >= 0.85);
}

function setHoldMark(sel, v) {
  const el = document.querySelector(sel);
  if (el) el.style.left = Math.round(Math.min(1, v) * 100) + '%';
}

function meterTick() {
  const on = store.playing === 'wav';
  if (meterBypassed || !meterCtx || !meterAn[0]) return;
  const now = performance.now();
  const lv = [0, 0];
  if (on && meterCtx.state === 'running') {
    for (let i = 0; i < 2; i++) {
      meterAn[i].getFloatTimeDomainData(meterBuf[i]);
      let m = 0;
      const b = meterBuf[i];
      for (let j = 0; j < b.length; j++) { const a = Math.abs(b[j]); if (a > m) m = a; }
      lv[i] = Math.min(1, m);
    }
  }
  for (let i = 0; i < 2; i++) meterHold[i] = Math.max(lv[i], meterHold[i] * 0.94);   // 保持：~12dB/s 衰减
  if (lv[0] >= 0.999 || lv[1] >= 0.999) meterClipT = now;
  const clip = (now - meterClipT) < 1500;
  setFill('#mt-l', lv[0]); setFill('#mt-r', lv[1]);
  setHoldMark('#mt-lh', meterHold[0]); setHoldMark('#mt-rh', meterHold[1]);
  const clipEl = document.querySelector('#mt-clip');
  if (clipEl) clipEl.hidden = !clip;
  if (now - meterLastPush > 100) {   // store 快照 10Hz 节流（CDP 断言口）
    meterLastPush = now;
    setMeter({ l: Math.round(lv[0] * 1000) / 1000, r: Math.round(lv[1] * 1000) / 1000,
               hold_l: Math.round(meterHold[0] * 1000) / 1000, hold_r: Math.round(meterHold[1] * 1000) / 1000,
               clip });
  }
}

function onAudioEnded() { setPlaying(null); }
function onAudioPause() { if (store.playing === 'wav') setPlaying(null); }

function disposeAudio() {
  if (!audio) return;
  audio.removeEventListener('ended', onAudioEnded);
  audio.removeEventListener('pause', onAudioPause);
  try { audio.pause(); } catch (e) { /* 忽略 */ }
  try { audio.removeAttribute('src'); audio.load(); } catch (e) { /* 忽略 */ }
  audio = null;
}

function ensureAudio() {
  if (audio) return audio;
  audio = new Audio();
  audio.preload = 'auto';
  /* E1：播完停在原地（不再自动回零；Home 回零点） */
  audio.addEventListener('ended', onAudioEnded);
  audio.addEventListener('pause', onAudioPause);
  return audio;
}

/** 确认 AudioContext 可正常推进；若被浏览器挂起或设备曾被锁死导致卡在非 running，
 *  改用未绑定 MediaElementSource 的原生 <audio> 直接播放，防止整页试听永久静音。 */
async function ensurePlayableAudio(resumePromise) {
  if (!meterBypassed && meterCtx) {
    const waitResume = (p) => Promise.race([
      Promise.resolve(p).catch(() => {}),
      new Promise((res) => setTimeout(res, 150)),
    ]);
    await waitResume(resumePromise);
    if (meterCtx.state !== 'running') {
      await waitResume(meterCtx.resume().catch(() => {}));
    }
    if (meterCtx.state !== 'running') {
      meterErr = 'AudioContext ' + meterCtx.state + ' (fallback direct audio)';
      meterBypassed = true;
      try { console.warn('[meter] bypass dead AudioContext:', meterCtx.state); } catch (_) { /* 忽略 */ }
    }
  }
  if (meterBypassed && audio && audio === meterBoundAudio) {
    disposeAudio();
  }
  return ensureAudio();
}

/** 等 <audio> 真正完成 seek 再开始播放与推播放头，避免 0 ↔ from 弹跳。 */
function seekAudio(a, targetSec) {
  if (!(targetSec > 0)) return Promise.resolve();
  return new Promise((res) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      a.removeEventListener('seeked', finish);
      a.removeEventListener('error', finish);
      clearTimeout(tid);
      res();
    };
    const tid = setTimeout(finish, 1500);
    a.addEventListener('seeked', finish, { once: true });
    a.addEventListener('error', finish, { once: true });
    a.currentTime = targetSec;
    if (!a.seeking && Math.abs((a.currentTime || 0) - targetSec) < 0.02) finish();
  });
}

/* ---------------- E1：节拍器（WebAudio 合成） ---------------- */

let mctx = null, mNext = 0, mLast = 0;

function ensureMctx() {
  if (!mctx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    mctx = new AC();
  }
  return mctx;
}

function clickAt(ctx, when, strong) {
  const o = ctx.createOscillator(), g = ctx.createGain();
  o.type = 'square';
  o.frequency.value = strong ? 1660 : 1100;
  g.gain.setValueAtTime(0.0001, when);
  g.gain.exponentialRampToValueAtTime(strong ? 0.5 : 0.28, when + 0.003);
  g.gain.exponentialRampToValueAtTime(0.0001, when + 0.05);
  o.connect(g).connect(ctx.destination);
  o.start(when);
  o.stop(when + 0.07);
}

/** 拍 = 拍号分母单位：beat = (60/BPM)·(4/den)；强拍 = 每小节第 1 拍。 */
function beatInfo() {
  const sig = (store.score && store.score.time_signature) || '4/4';
  const m = /^\s*(\d+)\s*\/\s*(\d+)\s*$/.exec(String(sig));
  const num = m ? parseInt(m[1], 10) : 4;
  const den = m ? parseInt(m[2], 10) : 4;
  const bpm = (store.score && store.score.tempo) || 120;
  return { dur: (60 / bpm) * (4 / (den || 4)), num: Math.max(1, num || 4) };
}

function metroTick() {
  if (!store.metronome) { mNext = 0; return; }
  const ctx = ensureMctx();
  if (!ctx) return;
  if (ctx.state === 'suspended') ctx.resume().catch(() => {});
  const { dur, num } = beatInfo();
  const now = store.playhead;
  /* 起播 / 定位 / 循环回跳后重同步 */
  if (now + 0.02 < mLast || mNext < now - 0.02 || mNext > now + 2) mNext = Math.ceil(now / dur) * dur;
  mLast = now;
  while (mNext < now + 0.15) {
    const idx = Math.round(mNext / dur);
    clickAt(ctx, ctx.currentTime + (mNext - now), idx % num === 0);
    mNext += dur;
  }
}

/* ---------------- 播放头动画 ---------------- */

/** 宿主播放头展示用：循环区间内回卷。 */
function loopedPos(t) {
  const L = store.loop;
  if (!store.loopOn || !L || t <= L.end) return t;
  const len = L.end - L.start;
  if (len <= 0) return t;
  return L.start + ((t - L.start) % len);
}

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
  } else {
    if (ph > sc + visSec * 0.90 || ph < sc) {
      setView({ scrollSec: Math.max(0, ph - visSec * 0.10) });
    }
  }
}

function tick() {
  if (store.playing === 'wav' && audio) {
    /* E1：wav 循环过界回跳 */
    const L = store.loop;
    if (store.loopOn && L && audio.currentTime >= L.end) {
      try { audio.currentTime = L.start; } catch (e) { /* 忽略 */ }
    }
    setPlayhead(audio.currentTime);
  } else if (store.playing === 'host' && hostMode === 'live' && liveSeen) {
    /* C1：SSE 30Hz 帧之间按 rAF 插值；循环区间内用本地时间补齐。 */
    let p = liveBase + (performance.now() - liveAt) / 1000;
    const L = store.loop;
    if (store.loopOn && L && L.end > L.start && p >= L.end) {
      p = L.start + ((p - L.start) % (L.end - L.start));
    }
    setPlayhead(Math.max(0, p));
  } else if (store.playing === 'host' && hostMode !== 'live') {
    setPlayhead(loopedPos((performance.now() - hostT0) / 1000));
  }
  followStep();
  if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
    if (store.playing) metroTick();
    meterTick();                    // E5 段2：电平表（试听通路；后台标签页节流跳过）
  }
  rafId = requestAnimationFrame(tick);
}

function ensureRaf() { if (!rafId) rafId = requestAnimationFrame(tick); }

/* ---------------- E1：定位 / 回零 ---------------- */

/** 定位播放轴（标尺点击 / 书签双击）。播放中（wav）直接跳；宿主播放在跑时忽略（不可直播跳）。 */
export function seekTo(t) {
  const v = Math.max(0, Number(t) || 0);
  setPlayhead(v);
  mNext = 0;
  if (store.playing === 'wav' && audio) {
    try { audio.currentTime = v; } catch (e) { /* 忽略 */ }
  } else if (store.playing === 'host' && hostMode === 'live' && store.project) {
    /* S2.3：sidecar 定位（不等待；失败由 SSE/状态提示） */
    liveBase = v;
    liveAt = performance.now();
    liveSeen = true;
    api.seek(store.project, v).catch(() => {});
  }
}

/** 回零点（Home）。 */
export function rewind() {
  seekTo(0);
}

/* ---------------- 播放控制 ---------------- */

export async function playWav() {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  resumeFollow();
  /* P62b-6（Ⓐ）：播放前提示（不阻断）——① 插件界面打开中（离线 WAV 模式不会反映活窗未重渲的新调音）；
     ② 已知静音警告未处理（复显警告卡 + 提示）。 */
  if (isEditorWatchActive()) {
    toast(t('离线试听播的是旧 WAV（请切到「LIVE ●」实时边调边听，或关窗后点「渲染」更新 WAV）'));
  } else if (store.warnings && store.warnings.length) {
    showWarnings(store.warnings);
    toast(t('试听可能无声：存在未处理的插件静音警告（见卡片）'));
  }
  if (!meterBypassed) ensureMeter(); // E5：在用户手势内建 AudioContext 并立即激活
  const resumePromise = (meterCtx && meterCtx.state !== 'running')
    ? meterCtx.resume().catch(() => {})
    : Promise.resolve();
  const gen = ++playGen;            // E1：本次起播代际（stop/新起播会作废）
  if (audio && !audio.paused) { try { audio.pause(); } catch (e) { /* 忽略 */ } }
  if (store.playing === 'wav') setPlaying(null);
  let from = Math.max(0, store.playhead || 0);
  const L = store.loop;
  /* E1：循环开启且播放轴在区间外 → 从区间头起播 */
  if (store.loopOn && L && (from < L.start || from >= L.end)) from = L.start;
  lastPlayStart = from;             /* Space 再按一下 = 停在这里 */
  try {
    /* 起播前先停掉宿主并立刻释放 GP-50 独占设备，避免声卡被抢占 */
    await api.playStop(store.project, { release: true }).catch(() => {});
    if (store.playing === 'host') setPlaying(null);
    if (gen !== playGen) return;
    const a = await ensurePlayableAudio(resumePromise);
    if (gen !== playGen) return;
    /* src 带时间戳：工程每次变化（渲染自动更新）后强制刷新流 */
    const load = (url) => new Promise((res, rej) => {
      const cleanup = () => {
        a.removeEventListener('loadedmetadata', ok);
        a.removeEventListener('error', bad);
      };
      const ok = () => { cleanup(); res(); };
      const bad = () => { cleanup(); rej(new Error(t('wav 加载失败（先「渲染」生成试听 wav）'))); };
      a.addEventListener('loadedmetadata', ok);
      a.addEventListener('error', bad);
      a.src = url;
    });
    try {
      await load(api.wavUrl(store.project) + '?v=' + Date.now());
    } catch (e) {
      /* A1：GET /wav 只读（缺失/过期 → 404/409）——先重渲，再重试一次 */
      toast(t('渲染中…'));
      await api.render(store.project);
      if (gen !== playGen) return;
      await load(api.wavUrl(store.project) + '?v=' + Date.now());
    }
    if (gen !== playGen) return;      // 加载期间已按停止/改播 → 不冒播
    if (from > 0) {
      const dur = a.duration;
      const target = (Number.isFinite(dur) && dur > 0) ? Math.min(from, Math.max(0, dur - 0.05)) : from;
      await seekAudio(a, target);
      if (gen !== playGen) return;
    }
    await a.play();
    if (gen !== playGen) { try { a.pause(); } catch (e) { /* 忽略 */ } return; }
    setPlaying('wav');
    ensureRaf();
  } catch (e) {
    setError(t('试听失败：') + e.message);
  }
}

export function stopWav() {
  playGen++;                        // 作废在途起播
  if (audio) audio.pause();
  if (store.playing === 'wav') setPlaying(null);
  mNext = 0;
}

/** E1：停止（试听 + 宿主共用）；停在原地（Home 回零）。 */
export async function stopAll() {
  stopWav();
  /* 服务端停止无副作用（没在播也回 ok）——总是发一次，防「前端状态过期但 sidecar 还在响」。 */
  if (store.project) {
    try { await api.playStop(store.project); } catch (e) { /* 忽略 */ }
  }
}

/* S6 perf：播放请求在途标志——连点不重复起播；也让「松手即听」避开播放启动。 */
let hostPending = false;

/** 统一播放入口（D2=A）：按引擎开关走实时宿主 / 离线试听。 */
export async function play() {
  if (store.playEngine === 'wav') return playWav();
  return playHost();
}

/** Space 默认动作：播放当前工程 ⇄ 停止并回到本次播放的起始点（DAW 手感）。 */
export async function togglePlay() {
  if (store.playing) {
    const back = Math.max(0, Number(lastPlayStart) || 0);
    await stopAll();
    setPlayhead(back);
    mNext = 0;
    if (audio) {
      try { audio.currentTime = back; } catch (e) { /* 忽略 */ }
    }
    return;
  }
  await play();
}

export async function playHost() {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  if (hostPending) return;                  // 启动中：连点忽略
  resumeFollow();
  stopWav();                                // 切到宿主播放前停掉浏览器试听
  hostPending = true;
  clearTimeout(freshTimer);                 // 起播优先，取消排队中的 wav 重渲
  const btn = document.getElementById('btn-play') || document.getElementById('btn-play-host');
  const btnLabel = btn ? btn.querySelector('.btn-txt') : null;
  const restoreLabel = btnLabel ? btnLabel.textContent : '';
  if (btn) btn.disabled = true;
  if (btnLabel) btnLabel.textContent = t('启动中…');
  const L = store.loop;
  const body = { start: Math.max(0, store.playhead || 0) };
  if (store.loopOn && L) {
    body.loop = [L.start, L.end];
    body.start = L.start;
  }
  lastPlayStart = body.start;       /* Space 再按一下 = 回到这里 */
  try {
    toast(t('正在启动音频引擎…'));
    const r = await api.play(store.project, body);
    if (r && r.mode === 'live') {
      if (Array.isArray(r.skipped_offline_effects) && r.skipped_offline_effects.length) {
        toast(t('实时播放中（内置效果仅离线导出生效：') + r.skipped_offline_effects.join('、') + t('）'));
      } else if (r.device_fallback) {
        toast(t('独占模式不可用，已用共享模式播放（延迟可能略高）'));
      } else {
        toast(t('实时播放中（sidecar；⏹ 停止）…'));
      }
    } else {
      toast(t('宿主播放完毕（') + r.duration + 's）');
    }
  } catch (e) {
    const msg = String(e && e.message ? e.message : e);
    setError(msg);
    /* P86e：SFZ/VST 轨缺插件状态时实时宿主会明确拒绝——直接切到离线试听，
       别让「挂上音源后点播放只看到一条红字」。试听走的是同一条 render/wav 通路。 */
    if (msg.includes('实时引擎不支持')) {
      toast(t('实时宿主不支持该工程，已切到离线试听'));
      await playWav();
    }
  } finally {
    hostPending = false;
    if (btn) btn.disabled = false;
    if (btnLabel) btnLabel.textContent = restoreLabel;
  }
}

export async function rerender(opts = {}) {
  if (!store.project) return false;
  try {
    const r = await api.render(store.project);
    toast(t('已渲染：') + r.wav + t('（') + r.duration + 's / ' + r.sr + t('Hz）'));
    showWarnings(r.warnings || []);   /* P62a：插件静音体检结果 → 警告卡 */
    if (audio) audio.src = api.wavUrl(store.project) + '?v=' + Date.now();
    if (opts && opts.autoPlay === true) {
      await playWav();                /* P62b-6（Ⓑ）：关窗自动重渲后自动试听 */
    }
    return true;
  } catch (e) { setError(e.message); return false; }
}

/* M-V7 D1（ADR-0018）：松手即听——手势落盘后自动重拼混音（缓存命中为亚秒级），播放中位置保持续播 */
let freshTimer = 0;
let lastWavMtime = 0;   /* B4：最近一次已知 wav 内容代际（后端 mtime_ns） */

export function scheduleFresh() {
  clearTimeout(freshTimer);
  /* LIVE 模式改动已直接同步活图，不必在每次编辑/开窗时后台拉起离线渲染与 live 抢 CPU/磁盘。 */
  if (store.playEngine !== 'wav' || store.playing === 'host' || hostPending) return;
  freshTimer = setTimeout(ensureFresh, 400);
}

export async function ensureFresh() {
  if (!store.project) return;
  const a = ensureAudio();
  const wasPlaying = store.playing === 'wav' && !a.paused;
  const pos = a.currentTime || 0;
  const t0 = performance.now();
  try {
    const r = await api.render(store.project);
    const n = (r.rendered || []).length;
    if (n > 0) toast(t('已重渲 ') + r.rendered.join(t('、')) + t('（') + Math.round(performance.now() - t0) + t('ms）'));
    showWarnings(r.warnings || []);   /* P62a：松手即听重渲后同步静音警告面 */
    /* B4：只有音频内容真的变化才换源（合并命中不重下整段 wav；暂停时不预载） */
    const mt = Number(r.wav_mtime || 0);
    const changed = !!mt && mt !== lastWavMtime;
    lastWavMtime = mt;
    if (changed && wasPlaying) {
      a.src = api.wavUrl(store.project) + '?v=' + Date.now();
      a.addEventListener('loadedmetadata', () => {
        try { a.currentTime = pos; a.play(); } catch (e) { /* 忽略 */ }
      }, { once: true });
    }
  } catch (e) { /* 静默：失败不打扰（下次手动试听会重试） */ }
}

export function init(opts) {
  const playBtn = opts.playBtn || opts.playHostBtn;
  const engineBtn = opts.engineBtn;
  if (opts.playWavBtn) opts.playWavBtn.addEventListener('click', playWav);
  if (opts.playHostBtn) opts.playHostBtn.addEventListener('click', playHost);
  if (playBtn) playBtn.addEventListener('click', togglePlay);
  if (engineBtn) {
    engineBtn.addEventListener('click', () => {
      const next = togglePlayEngine();
      toast(next === 'live' ? t('已切换播放引擎：实时宿主 LIVE') : t('已切换播放引擎：离线试听渲染'));
    });
  }
  const syncTransportUi = () => {
    if (playBtn) {
      const playing = !!store.playing;
      playBtn.classList.toggle('playing', playing);
      const use = playBtn.querySelector('use');
      if (use) use.setAttribute('href', playing ? 'icons.svg#square' : 'icons.svg#play');
      const txt = playBtn.querySelector('.btn-txt');
      if (txt && !hostPending) txt.textContent = playing ? t('停止') : t('播放');
    }
    if (engineBtn) {
      const live = store.playEngine !== 'wav';
      engineBtn.classList.toggle('live', live);
      engineBtn.textContent = live ? 'LIVE ●' : t('试听 WAV');
    }
  };
  bus.on('playing', syncTransportUi);
  bus.on('state', syncTransportUi);
  syncTransportUi();
  if (opts.stopBtn) opts.stopBtn.addEventListener('click', () => { stopAll(); });
  if (opts.renderBtn) opts.renderBtn.addEventListener('click', rerender);

  /* E1：循环 / 节拍器开关按钮（状态类随 markers 事件同步） */
  const { loopBtn, metroBtn } = opts;
  if (loopBtn) loopBtn.addEventListener('click', () => {
    if (!store.loop) { setError(t('先划循环区间：在标尺上右键拖动')); return; }
    setLoopOn(!store.loopOn);
    toast(store.loopOn ? t('循环开（区间 ') + store.loop.start.toFixed(1) + '–' + store.loop.end.toFixed(1) + 's）' : t('循环关'));
  });
  if (metroBtn) metroBtn.addEventListener('click', () => {
    setMetronome(!store.metronome);
    toast(store.metronome ? t('节拍器开') : t('节拍器关'));
  });
  bus.on('editor_closed', (d) => {
    if (d && d.mode === 'live' && store.playEngine !== 'wav') return;
    rerender({ autoPlay: store.playEngine === 'wav' });
  });   /* P62b：离线 WAV 模式关窗后重渲；LIVE 模式已实时生效、不打断播放也不重渲 */
  bus.on('markers', () => {
    if (loopBtn) loopBtn.classList.toggle('on', store.loopOn);
    if (metroBtn) metroBtn.classList.toggle('on', store.metronome);
  });

  /* 关窗/刷新：先停播（否则旧工程的 sidecar 会继续响——重开页面就像“在放别的工程”）。 */
  window.addEventListener('pagehide', () => {
    if (!store.project) return;
    const url = '/api/projects/' + encodeURIComponent(store.project) + '/play/stop';
    try {
      if (navigator.sendBeacon) navigator.sendBeacon(url, new Blob(['{}'], { type: 'application/json' }));
      else fetch(url, { method: 'POST', keepalive: true });
    } catch (e) { /* 忽略：页面已在卸载 */ }
  });

  window.__tsovMeterDebug = meterDebug;   // E5 段2：CDP 诊断口
  /* M-V7 D1：命令层落盘（手势/面板参数）→ 松手即听；渲染进度轻提示 */
  bus.on('batch_applied', () => scheduleFresh());
  /* 批B2 C3：跟随重渲（默认关；开关在对话面板头部「边跑边听」）——agent 逐工具采用后自动重渲试听 */
  bus.on('diff_applied', (d) => {
    if (d && d.live) {
      try { if (localStorage.getItem('tsov.autorender') === '1') scheduleFresh(); } catch (e) { /* 忽略 */ }
    }
  });
  bus.on('render_progress', (ev) => { if (ev && ev.state === 'render') toast(t('重渲 ') + ev.name + '…'); });

  /* SSE：后端播放事件驱动播放头动画 */
  bus.on('playback_start', (d) => {
    const st = (d && d.start) || 0;
    hostMode = (d && d.mode) || 'host';
    hostT0 = performance.now() - st * 1000;
    liveBase = st;
    liveAt = performance.now();
    liveSeen = hostMode === 'live';
    mNext = 0;
    setPlaying('host');
    setPlayhead(st);
    ensureRaf();
  });
  bus.on('playhead', (d) => {
    if (store.playing !== 'host' || hostMode !== 'live' || !d) return;
    const p = Math.max(0, Number(d.playhead) || 0);
    liveBase = p;
    liveAt = performance.now();
    liveSeen = true;
    setPlayhead(p);
  });
  bus.on('playback_stop', () => {
    /* E1：停在原地（不再回零） */
    liveSeen = false;
    if (store.playing === 'host') setPlaying(null);
  });

  bus.dispatch('markers');
}
