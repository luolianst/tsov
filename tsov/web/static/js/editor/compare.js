/* P76-C5 · Journal-backed summaries. Never mutate the live score to audition A/B. */
import { api } from '../api.js';
import { bus } from '../events.js';
import { confirmDialog } from '../dialog.js';
import { t } from '../i18n.js';
import { store, setError, setView, setPlayhead, clearDiff } from '../state.js';

function barsLabel(row) {
  return row.bars.map(([a, b]) => a === b ? String(a) : a + '–' + b).join(', ');
}

function button(label, run) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = label;
  btn.onclick = async e => {
    e.stopPropagation();
    btn.disabled = true;
    try { await run(); }
    catch (err) { setError(err.message); }
    finally { btn.disabled = false; }
  };
  return btn;
}

export function initComparison() {
  const summary = document.getElementById('compare-summary');
  const panel = document.getElementById('compare-panel');
  let generation = 0, playback = 0, audio = null, key = null;

  function stop() {
    playback++;
    audio?.pause();
    audio = null;
  }

  function hide() {
    generation++;
    stop();
    store.comparison = null;
    store.comparisonDetail = null;
    panel.hidden = summary.hidden = true;
    panel.replaceChildren();
    bus.dispatch('comparison');
  }

  function show(selected) {
    const info = store.comparison;
    if (!info) return;
    const project = store.project;
    panel.replaceChildren();
    const head = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = t('改动对比') + ' #' + info.seq;
    head.append(title, button(t('隐藏差异'), clearDiff), button('×', () => { stop(); panel.hidden = true; }));
    panel.append(head);
    for (const row of info.tracks) {
      if (selected != null && row.track !== selected) continue;
      const base = { token: info.token, seq: info.seq, track: row.track };
      for (const [index, [lo, hi]] of row.bars.entries()) {
        const line = document.createElement('div');
        const label = row.name + ' · ' + t('小节') + ' ' + (lo === hi ? lo : lo + '–' + hi);
        const locate = button(label, () => {
          const start = (lo - 1) * info.bar_seconds;
          store.comparisonDetail = row.track;
          bus.dispatch('enter_single', row.track);
          setPlayhead(start);
          setView({ scrollSec: Math.max(0, start - info.bar_seconds / 2) });
          bus.dispatch('comparison');
          panel.hidden = true;
        });
        locate.disabled = !row.exists;
        line.append(locate);
        for (const side of ['A', 'B']) {
          line.append(button(side + ' · ' + t(side === 'A' ? '修改前' : '修改后'), async () => {
            stop();
            const request = playback;
            const result = await api.compareTracks(project, { ...base, action: 'compare_audio', side, range_index: index });
            if (request !== playback || store.project !== project || store.comparison !== info) return;
            bus.dispatch('audition_changed');
            audio = new Audio(result.clips[0].url);
            await audio.play();
          }));
        }
        if (!index && row.exists) line.append(button(t('恢复此轨'), async () => {
          if (!await confirmDialog({ title: t('恢复此轨的整轨内容？'), message: row.name })) return;
          if (store.comparison !== info || store.project !== project) return;
          await api.compareTracks(project, { ...base, action: 'restore_track' });
          if (store.comparison === info) clearDiff();
        }));
        panel.append(line);
      }
    }
    panel.hidden = false;
  }

  summary.onclick = () => {
    if (panel.hidden) show();
    else { stop(); panel.hidden = true; }
  };
  bus.on('compare_track', show);
  bus.on('diff', () => { if (!store.diff) hide(); });
  bus.on('state', async () => {
    const project = store.project, seq = store.comparisonSeq;
    const next = JSON.stringify([project, seq, store.projectVersion]);
    if (key === next) return;
    key = next;
    hide();
    if (!seq || !project) return;
    const request = generation;
    try {
      const result = await api.compareTracks(project, { action: 'compare', seq });
      if (request !== generation || project !== store.project || !result.tracks.length) return;
      store.comparison = result;
      summary.textContent = result.tracks.map(row => row.name + ' · ' + barsLabel(row)).join(' / ');
      summary.title = t('改动对比') + ' · ' + summary.textContent;
      summary.hidden = false;
      bus.dispatch('comparison');
    } catch (e) {
      if (request === generation) { key = null; setError(e.message); }
    }
  });
}
