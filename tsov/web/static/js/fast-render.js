import { api } from './api.js';
import { bus } from './events.js';
import { t } from './i18n.js';
import { store, setError } from './state.js';

const el = id => document.getElementById(id);
let active = null;

export function canFastFreeze(track) {
  return !!track?.notes?.length && /(?:^vst3:|[\\/])PianoPhysics\.vst3$/i.test(track.instrument?.program || '');
}

function dismiss() {
  const audio = el('fast-audio');
  audio.pause();
  audio.removeAttribute('src');
  audio.load();
  audio.hidden = true;
  el('fast-save').hidden = true;
  el('fast-panel').hidden = true;
}

export async function leaveFastRender() {
  if (active) await cancel(active);
  dismiss();
}

async function cancel(job) {
  if (!job || active !== job) return;
  job.state = 'cancelling';
  el('fast-status').textContent = t('正在取消…');
  el('fast-close').disabled = true;
  try {
    // An immediate click can reach the server before the render request.
    for (let attempt = 0; active === job && attempt < 4; attempt++) {
      const ack = await api.cancelFastRender(job.project, job.id);
      if (ack.requested) return;
      await new Promise(resolve => setTimeout(resolve, 150));
    }
    if (active === job) throw new Error(t('取消未确认，请重试'));
  } catch (e) {
    if (active === job) {
      job.state = 'running';
      el('fast-close').disabled = false;
      setError(e.message);
    }
  }
}

function summary(result) {
  const tracks = result.tracks || [];
  const fast = tracks.filter(x => x.mode === 'fast');
  if (fast.length) {
    const sum = key => fast.reduce((n, x) => n + x[key], 0);
    return t('复用 {hit}/{all} 段 · 重算 {new} 段', {
      hit: sum('reused'), all: sum('segments'), new: sum('segments') - sum('reused'),
    });
  }
  if (tracks.some(x => x.mode === 'frozen')) return t('已复用冻结音频');
  return t('连续渲染');
}

export async function fastRender(action, track = null, opts = {}) {
  if (!store.project || !store.projectVersion) return;
  if (active) { setError(t('已有快速渲染任务')); return; }
  dismiss();
  const project = store.project;
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
  const job = { id, project, action, track, state: 'running', tracks: [] };
  store.fastRender = active = job;
  const panel = el('fast-panel'), close = el('fast-close'), status = el('fast-status');
  const name = track === null ? t('混音') : (store.score.tracks[track].name || '#' + (track + 1));
  el('fast-title').textContent = t(action === 'freeze' ? '快速冻结' : '快速试听导出') + ' · ' + name;
  panel.hidden = false;
  close.disabled = false;
  close.textContent = t('取消');
  close.onclick = () => cancel(job);
  const start = performance.now();
  const clock = () => ((performance.now() - start) / 1000).toFixed(1) + ' s';
  const tick = () => {
    if (active === job && job.state === 'running') status.textContent = t('渲染中…') + ' ' + clock();
  };
  tick();
  const timer = setInterval(tick, 500);
  try {
    const r = await api.fastRender(project, {
      action, track, request_id: id, expected_version: store.projectVersion, workers: 6, ...opts,
    });
    if (store.project !== project || store.fastRender !== job) return;
    Object.assign(job, {state: 'done', mode: r.mode, tracks: r.tracks, file: r.file, frames: r.frames});
    const reasons = r.tracks.filter(x => x.reason).map(x => t({
      no_safe_cut: '没有安全切点', performance_events: '含演奏控制曲线',
      unsupported_source: '音源设置不支持分段',
    }[x.reason] || x.reason));
    status.textContent = summary(r) + ' · ' + clock() + (reasons.length ? ' · ' + reasons.join(', ') : '');
    const why = { cold: '无可比的历史段', body: '段内音符变化', preroll: '预演音符变化',
      both: '预演与段内音符变化', boundary: '切点变化', context: '音源或渲染设置变化',
      damaged: '缓存校验失败', evicted: '缓存缺失' };
    const changes = r.tracks.flatMap(row => (row.spans || []).filter(s => s.reason !== 'hit')
      .map(s => '#' + (row.track + 1) + ' ' + s.start.toFixed(2) + '–' + s.stop.toFixed(2)
        + 's ' + t(why[s.reason] || s.reason)));
    if (changes.length) status.textContent += ' · ' + changes.join(' / ');
    if (r.silent_tracks?.length) {
      job.silentTracks = r.silent_tracks.map(row => row.name).join('、');
      status.textContent += ' · ' + t('未出声：{tracks}', {tracks: job.silentTracks});
    }
    if (r.token) {
      const url = api.fastAudio(project, r.token);
      const audio = el('fast-audio'), link = el('fast-save');
      audio.src = link.href = url;
      link.download = 'preview-' + r.token.slice(0, 8) + '.wav';
      link.title = r.file;
      audio.hidden = link.hidden = false;
    } else {
      try {
        const state = await api.getState(project);
        if (store.project === project && store.fastRender === job) bus.dispatch('state_updated', state);
      } catch { /* The commit succeeded. SSE can still refresh the track. */ }
    }
  } catch (e) {
    if (store.project !== project || store.fastRender !== job) return;
    job.state = job.state === 'cancelling' ? 'cancelled' : 'error';
    job.message = e.message;
    status.textContent = e.message;
  } finally {
    clearInterval(timer);
    if (active === job) active = null;
    if (store.fastRender === job && store.project === project) {
      close.disabled = false;
      close.textContent = t('关闭');
      close.onclick = dismiss;
    }
  }
}
