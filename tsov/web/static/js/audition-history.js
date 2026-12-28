/* 工程内试听历史：人工和 Agent 共用查询与回放入口。 */
import { api } from './api.js';
import { bus } from './events.js';
import { store, setError } from './state.js';
import { t } from './i18n.js';

let els = {};
let requestId = 0;
let openedProject = null;
let audio = null;

function historyState(patch) {
  store.auditionHistory = { ...(store.auditionHistory || {}), ...patch };
}

function sourceLabel(source) {
  return source === 'agent' ? 'Agent' : t('用户');
}

function rangeLabel(range) {
  if (!Array.isArray(range) || range.length !== 2) return '';
  return Number(range[0]).toFixed(2) + '–' + Number(range[1]).toFixed(2) + 's';
}

function stopAudio() {
  if (!audio) return;
  try { audio.pause(); } catch (e) { /* ignore */ }
  audio.removeAttribute('src');
  audio.load();
  audio = null;
  historyState({ playingId: null });
}

function render(records) {
  const list = els.list;
  list.innerHTML = '';
  if (!records.length) {
    const empty = document.createElement('div');
    empty.className = 'fav-none';
    empty.textContent = t('没有符合条件的试听记录');
    list.appendChild(empty);
    return;
  }
  for (const record of records) {
    const row = document.createElement('div');
    row.className = 'audition-history-item';
    row.dataset.id = String(record.id || '');

    const title = document.createElement('strong');
    const when = Number(record.created_at) > 0
      ? new Date(Number(record.created_at) * 1000).toLocaleString() : t('时间未知');
    const side = String(record.comparison || '').split('-').pop();
    const version = side === 'A' ? t('修改前') : side === 'B' ? t('修改后') : '';
    title.textContent = sourceLabel(record.source) + ' · ' + when
      + (record.comparison ? ' · ' + String(record.comparison) + ' ' + version : '');

    const meta = document.createElement('span');
    meta.className = 'ahi-meta';
    const names = Array.isArray(record.track_names) ? record.track_names.filter(Boolean) : [];
    const trackText = names.length ? names.join('、')
      : (Array.isArray(record.tracks) ? record.tracks.map((i) => '#' + i).join('、') : '');
    const ranges = (record.ranges || []).map(rangeLabel).filter(Boolean).join('、');
    const bars = (record.bars || []).map(([a,b]) => a === b ? a : a + '–' + b).join(', ');
    meta.textContent = [trackText, bars ? t('小节') + ' ' + bars : '', ranges, record.revision != null ? ('rev ' + record.revision) : '']
      .filter(Boolean).join(' · ');

    const files = document.createElement('div');
    files.className = 'ahi-files';
    (record.files || []).forEach((file, index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = file.exists ? t('播放片段 ') + (index + 1) : t('文件缺失');
      button.disabled = !file.exists;
      button.addEventListener('click', () => playFile(record.id, file));
      files.appendChild(button);
    });

    row.append(title, meta, files);
    list.appendChild(row);
  }
}

async function refresh(more = false) {
  const project = store.project;
  if (!project) {
    els.status.textContent = t('先打开一个工程');
    render([]);
    return;
  }
  openedProject = project;
  const id = ++requestId;
  const q = String(els.query.value || '').trim();
  const source = els.source.value || '';
  const last = store.auditionHistory;
  const previous = more && last?.project === project && last.query === q && last.source === source
    ? (last.records || []) : [];
  historyState({ open: true, loading: true, query: q, source, project, playingId: store.auditionHistory?.playingId || null });
  els.status.textContent = t('读取中…');
  try {
    const result = await api.auditionHistory(project, { q, source, limit: 100, offset: previous.length });
    if (id !== requestId || project !== store.project) return;
    const records = previous.concat(Array.isArray(result.records) ? result.records : []);
    render(records);
    if (records.length < result.total) {
      const next = document.createElement('button');
      next.textContent = t('加载更早的试听');
      next.onclick = () => { void refresh(true); };
      els.list.appendChild(next);
    }
    historyState({ loading: false, total: Number(result.total) || 0, records });
    els.status.textContent = t('共 ') + (Number(result.total) || 0) + t(' 条记录 · 文件缺失会保留记录提示');
  } catch (error) {
    if (id !== requestId) return;
    historyState({ loading: false, error: error.message || String(error) });
    els.status.textContent = error.message || String(error);
    setError(t('读取试听历史失败：') + (error.message || error));
  }
}

async function playFile(recordId, file) {
  if (!file || !file.exists || !file.url) return;
  stopAudio();
  const current = new Audio(file.url);
  audio = current;
  current.preload = 'metadata';
  current.addEventListener('ended', () => {
    if (audio !== current) return;
    audio = null;
    historyState({ playingId: null });
  }, { once: true });
  current.addEventListener('error', () => {
    if (audio !== current) return;
    audio = null;
    historyState({ playingId: null });
    setError(t('试听历史音频无法播放'));
  }, { once: true });
  historyState({ playingId: recordId });
  try {
    await current.play();
  } catch (error) {
    if (audio === current) stopAudio();
    setError(t('试听历史播放失败：') + (error.message || error));
  }
}

function close() {
  requestId += 1;
  stopAudio();
  if (els.dialog) els.dialog.hidden = true;
  historyState({ open: false, loading: false, playingId: null });
}

export function init(options = {}) {
  els = {
    open: options.open || null,
    closeMenus: options.closeMenus || null,
    dialog: document.getElementById('dlg-audition-history'),
    close: document.getElementById('audition-history-close'),
    refresh: document.getElementById('audition-history-refresh'),
    query: document.getElementById('audition-history-query'),
    source: document.getElementById('audition-history-source'),
    list: document.getElementById('audition-history-list'),
    status: document.getElementById('audition-history-status'),
  };
  if (els.open) els.open.addEventListener('click', () => {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    els.closeMenus?.(null);
    els.dialog.hidden = false;
    void refresh();
  });
  if (els.close) els.close.addEventListener('click', close);
  if (els.refresh) els.refresh.addEventListener('click', () => { void refresh(); });
  if (els.query) els.query.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); void refresh(); }
  });
  if (els.source) els.source.addEventListener('change', () => { void refresh(); });
  if (els.dialog) els.dialog.addEventListener('click', (event) => {
    if (event.target === els.dialog) close();
  });
  bus.on('state', () => {
    if (openedProject && store.project !== openedProject) {
      if (els.dialog && !els.dialog.hidden) close();
      historyState({ project: store.project, records: [], total: 0, playingId: null, loading: false });
      openedProject = store.project;
    }
  });
  historyState({ open: false, loading: false, total: 0, query: '', source: '', project: null, records: [], playingId: null });
}

export function closeDialog() {
  if (els.dialog && !els.dialog.hidden) { close(); return true; }
  return false;
}
