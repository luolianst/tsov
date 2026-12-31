/* main.js —— 启动：加载工程列表 → 打开工程 → 挂各模块（模块间只经 api/state/events 交互） */

import { t, initI18n, getLang, setLang } from './i18n.js';
import { api } from './api.js';
import { fastRender, leaveFastRender } from './fast-render.js';
import { initLocationShortcuts } from './location-shortcuts.js';
import { bus, connectEvents, updateEventBaseline } from './events.js';
import { KEYS_W, store, setState, setError, toast, setLiveSync, setLiveOperation, setLiveMetrics, fitView, setView, clearDiff, setDiff, setAnnotations, clearAnnotations, setSnap, setViewMode, setSingleTrack, fitViewTrack, refTag, favSource, bookmarks, setSelBookmark, setLoopOn, setLoop, setPlayhead, setSelection, splitPartner, setPartner, clearPartner, audioClipsOf, setMetaParams, paramLabel, setSplitSameAxis, setRefs, clearRefs, tempo, beatsPerBar, cycleFollowMode, setRowHeightPx, setLaneHeightMode, setWheelMode, beginProjectListLoad, isProjectListLoadCurrent } from './state.js';
import { xOf } from './geom.js';
import { bumpPlayheadMove } from './render/scheduler.js';
import * as roll from './editor/roll.js';
import * as timeline from './timeline.js';
import * as dock from './dock.js';
import * as lanes from './editor/lanes.js';
import * as clipTools from './editor/clip_tools.js';
import { initTheme, setTheme, themeName, initUiScale, setUiScale, uiScale, trackColorFor } from './theme.js';
import { initDiffBadge } from './editor/diff.js';
import { initComparison } from './editor/compare.js';
import * as chat from './agent/chat.js';
import * as playback from './playback.js';
import * as previewSnapshot from './preview-snapshot.js';
import * as auditionHistory from './audition-history.js';
import * as tools from './editor/tools.js';
import * as autoroll from './editor/autoroll.js';
import { initStepsPanel } from './agent/steps.js';
import { initWarnings, showWarnings } from './warnings.js';
import { notify, notifyOk, notifyWarn } from './ui/notify.js';
import { askDialog, confirmDialog, isDialogOpen, closeActiveDialog } from './dialog.js';
import { initKeymap, registerAction, renderKeysDialog } from './ui/keymap.js';
import { deleteSelectedPart, duplicateSelectedParts, selectPart } from './editor/parts_edit.js';

const $ = (id) => document.getElementById(id);

/* ---------------- 状态栏 / 工具栏 ---------------- */

function refreshStatusBar() {
  if (!store.project) {
    $('status-summary').textContent = t('未打开工程');
    return;
  }
  if (!store.score) {
    const first = (store.summary || '').split('\n')[0] || t('（无摘要）');
    $('status-summary').textContent = store.project + ' · ' + first;
    return;
  }
  const tracks = store.score.tracks || [];
  let noteCount = 0;
  for (const tr of tracks) noteCount += (tr.notes ? tr.notes.length : 0);
  const parts = [store.project];
  if (store.score.title && store.score.title !== store.project) parts.push(store.score.title);
  const bpm = Math.round(Number(store.score.tempo || 120) * 10) / 10;
  parts.push('♩' + bpm);
  const kc = store.score.key_candidates && store.score.key_candidates[0];
  if (kc && kc.key) parts.push(kc.key);
  parts.push(tracks.length + t(' 轨 / ') + noteCount + t(' 音'));
  $('status-summary').textContent = parts.join(' · ');
}

function refreshToolbar() {
  $('btn-undo').disabled = !store.history.can_undo;
  $('btn-redo').disabled = !store.history.can_redo;
  const sel = $('project-select');
  sel.innerHTML = '';
  if (!store.projects.length) {
    /* M-V6 批1：空列表引导（不再是无信息的空下拉） */
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = t('（无工程——点 ☰ 文件 → 新建 / 导入）');
    sel.appendChild(opt);
    return;
  }
  for (const p of store.projects) {
    const opt = document.createElement('option');
    opt.value = p.name;
    const title = (p.title && p.title !== p.name) ? ' — ' + p.title : '';
    opt.textContent = p.name + title + ' · ' + p.tracks + t('轨 · ') + p.notes + t('音');
    opt.title = t('最近修改：') + new Date((p.mtime || 0) * 1000).toLocaleString();
    if (p.name === store.project) opt.selected = true;
    sel.appendChild(opt);
  }
}

let toastTimer = 0;
let errTimer = 0;
let errHover = false;
function clearErrorBar() {
  clearTimeout(errTimer);
  errTimer = 0;
  const el = $('status-error');
  if (el) {
    el.textContent = '';
    el.title = '';
    el.style.cursor = '';
  }
}
function scheduleErrorClear() {
  clearTimeout(errTimer);
  const el = $('status-error');
  if (!el || !el.textContent || errHover) return;
  errTimer = setTimeout(() => {
    if (!errHover) clearErrorBar();
  }, 8000);
}
function showError(msg) {
  const el = $('status-error');
  if (el) {
    el.textContent = msg || '';
    if (msg) {
      console.warn('[tsov]', msg);
      el.style.cursor = 'pointer';
      el.title = t('点击复制错误信息（8 秒后自动淡出）');
      scheduleErrorClear();
    } else {
      clearErrorBar();
    }
  }
  if (msg) notify(msg, { level: 'err', duration: 0 });
}
function showToast(msg, opts) {
  if (!msg) return;
  notify(msg, { level: (opts && opts.level) || 'info', ...(opts || {}) });
}

/* 实时图同步状态：syncing 只做温和提示，不锁界面；degraded 明示原因。 */
let lastLiveSyncNotice = '';

function announceLiveSync(status) {
  if (!status || typeof status !== 'object') return;
  const state = String(status.state || 'idle');
  const reason = String(status.error || '').trim();
  const noticeKey = state + '|' + reason;
  if (noticeKey === lastLiveSyncNotice) return;
  lastLiveSyncNotice = noticeKey;
  if (state === 'syncing') {
    toast(t('插件正在后台加载，界面可继续操作'));
  } else if (state === 'degraded') {
    notifyWarn(t('实时插件同步已降级：') + (reason || t('后台返回未提供原因')));
  }
}

/* ---------------- 工程列表 / 打开 ---------------- */

function syncEmptyHero() {
  const hero = $('empty-hero');
  if (hero) hero.hidden = !!store.project;
}

async function syncLiveSettings(project = store.project) {
  try {
    const currentProject = project || store.project;
    const status = currentProject === store.project
      ? await api.liveStatus(store.project)
      : await api.liveStatus(currentProject);
    const blockSize = [132, 256, 512].includes(Number(status && status.block_size))
      ? Number(status.block_size)
      : 256;
    const deviceMode = (status && String(status.device_mode || '').toLowerCase() === 'exclusive')
      ? 'exclusive'
      : 'shared';
    const deviceType = (status && status.device_type)
      ? String(status.device_type)
      : (deviceMode === 'exclusive' ? 'Exclusive' : 'Windows Audio');
    setLiveMetrics({
      blockSize,
      deviceMode,
      deviceType,
      dormantTracks: Array.isArray(status && status.dormant_tracks)
        ? status.dormant_tracks
        : [],
      warmup: status && status.warmup ? status.warmup : undefined,
      renderLoad: Number(status && status.render_load) || 0,
      peakRenderLoad: Number(status && status.peak_render_load) || 0,
      overloadedTracks: Array.isArray(status && status.overloaded_tracks)
        ? status.overloaded_tracks
        : [],
      running: !!(status && status.running),
    });
    if (status && status.plugin_load) setLiveOperation(status.plugin_load);
    const outSel = $('set-out');
    if (outSel) outSel.value = deviceMode;
    const devLabel = $('set-device');
    if (devLabel) {
      const devName = status && status.device_name ? String(status.device_name).trim() : '';
      devLabel.textContent = devName || t('系统默认设备');
    }
    const select = $('set-live-block-size');
    if (select) select.value = String(blockSize);
  } catch (e) { /* status is advisory; playing remains available */ }
}

async function loadProjects(keep) {
  const request = beginProjectListLoad();
  try {
    const r = await api.listProjects();
    if (!isProjectListLoadCurrent(request)) return;
    store.projects = r.projects || [];
    const names = store.projects.map((p) => p.name);
    if (!keep && store.projects.length && !names.includes(store.project)) {
      /* M-V6 批1：后端按 mtime 倒序 → [0] = 最近修改工程（不再无脑开列表第一个）
         P86c：优先恢复【上次打开的工程】——按 mtime 自动开会被别处的编辑（agent/草图）
         抢走默认位：刷新后突然停在别人的/测试的工程上，按空格就放那首。 */
      const remembered = localStorage.getItem('tsov.lastProject');
      const target = names.includes(remembered) ? remembered : store.projects[0].name;
      await openProject(target);
    } else {
      refreshToolbar();
    }
  } catch (e) {
    if (isProjectListLoadCurrent(request)) setError(e.message);
  }
  syncEmptyHero();
}

let projectOpenId = 0;
async function openProject(name) {
  if (!name) return;
  const id = ++projectOpenId;
  /* 换工程必须先收掉上一工程的实时宿主播放——
     否则旧工程的音乐会在新工程界面下继续响（P86 保活后尤其明显），
     且播放轴/循环区间会带到新工程上（B 从 A 停下的位置起播的旧 bug）。 */
  if (store.project && store.project !== name) {
    if (!(await dock.finishBeforeSwitch(store.project, () => loadProjects(true)))) {
      refreshToolbar();
      return;
    }
    await leaveFastRender();
    try { await playback.stopAll(); } catch (e) { /* 停播失败不阻断切工程 */ }
    setPlayhead(0);
    setLoop(null);
    setLoopOn(false);
  }
  if (id !== projectOpenId) return;
  try {
    const s = await api.getState(name);
    if (id !== projectOpenId || s.project !== name) return;
    clearDiff();   // 审计修 M-V2.3：清掉上一个工程的 diff 徽章（切工程残留实测）
    setState(s, { preserveSelection: false });
    store.project = name;
    /* P86c：记住上次打开的工程，刷新/重开页面时恢复（而不是谁 mtime 新就开谁） */
    try { localStorage.setItem('tsov.lastProject', name); } catch (e) { /* 隐私模式忽略 */ }
    lastLiveSyncNotice = '';
    connectEvents(name, s);
    chat.switchProject(name);
    /* P86j：后台预热实时宿主（失败静默），就绪后回刷设备与休眠轨状态。 */
    previewSnapshot.resetForProjectSwitch();
    api.prewarmLive(name).then(() => syncLiveSettings(name)).catch(() => {});
    syncLiveSettings(name);
    previewSnapshot.refreshSnapshotStatus(name);
    /* 修正轮2：切工程 → 回到总谱视图（单轨态不带过去） */
    setViewMode('lanes');
    $('stage-head').hidden = true;
    $('tools-bar').hidden = true;   /* E3 段1 修：工具条残留（+30px 占位/遮挡） */
    $('lanes').hidden = false;
    $('roll').hidden = true;
    bus.dispatch('state');
    requestAnimationFrame(() => {
      const rc = $('stage-body').getBoundingClientRect();
      fitView(rc.width, rc.height);
      lanes.resizeNow();
    });
    toast(t('已打开工程 ') + name);
    syncEmptyHero();
    /* M-V7 D1：打开工程时做一次 stem 缓存 GC（无引用即清 + 清退役 .render-cache） */
    api.cacheGc(name).catch(() => {});
  } catch (e) {
    if (id === projectOpenId) { refreshToolbar(); setError(e.message); }
  }
}

async function newProject() {
  const name = await askDialog({
    title: t('新建工程'),
    label: t('新工程名（将创建 output/<name>/ 并 git init）：'),
    value: '',
  });
  if (!name || !name.trim()) return;
  try {
    await api.createProject(name.trim());
    await loadProjects(false);
    await openProject(name.trim());
  } catch (e) { setError(e.message); }
}

/* ---------------- M-V6 批1：导入 score json → 工程 ---------------- */

function applyImportCandidate(c) {
  if (!c) return;
  $('import-project-path').value = c.path;
  $('import-project-name').value = c.name_hint || '';
}

async function showImportRow() {
  const row = $('import-project-row');
  const sel = $('import-project-select');
  row.hidden = false;
  sel.innerHTML = t('<option value="">（扫描中…）</option>');
  try {
    const r = await api.importCandidates();
    const cands = r.candidates || [];
    sel.innerHTML = '';
    if (!cands.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = t('（output/ 下没有可导入的 score json——可手动填路径）');
      sel.appendChild(opt);
      return;
    }
    for (const c of cands) {
      const opt = document.createElement('option');
      opt.value = c.path;
      opt.dataset.nameHint = c.name_hint || '';
      opt.textContent = c.path + '（' + c.title + ' · ' + c.tracks + t('轨 · ') + c.notes + t('音）');
      sel.appendChild(opt);
    }
    applyImportCandidate(cands[0]);
  } catch (e) { setError(e.message); }
}

async function doImportProject() {
  const source = $('import-project-path').value.trim() || $('import-project-select').value;
  const name = $('import-project-name').value.trim();
  if (!source) { setError(t('先选候选，或填 output/ 内的 json 路径')); return; }
  try {
    const r = await api.importProject(source, name || null);
    $('import-project-row').hidden = true;
    toast(t('已导入「') + r.source + t('」→ 工程 ') + r.name);
    await loadProjects(true);
    await openProject(r.name);
  } catch (e) { setError(e.message); }
}

async function renameProject() {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  const cur = (store.score && store.score.title) || store.project;
  const title = await askDialog({
    title: t('重命名工程'),
    label: t('新的工程显示名（score 标题，一个 commit，可撤销）：'),
    value: cur,
  });
  if (!title || !title.trim()) return;
  try {
    const r = await api.setTitle(store.project, title.trim());
    toast(t('已改名：') + r.title + ' ' + refTag(r));
  } catch (e) { setError(e.message); }
}

/* ---------------- M-V8 E2：音频素材导入（本机路径 / 浏览器文件 / 拖拽） ---------------- */

/* P39 共用件：双来源选择器——prompt 路径（{path}）或文件框（{file}）；取消 null。
   音频 / MIDI / 成品歌拆解三个入口共用（E1-6 新口必用；旧口顺迁，不加第四份拷贝）。 */
async function pickFileSource(promptText, inputId) {
  const p = await askDialog({
    title: t('选择文件'),
    label: promptText,
    value: '',
    placeholder: t('留空点确定 → 打开本机文件选择器'),
  });
  if (p === null) return null;
  if (p.trim()) {
    return { path: p.trim(), label: p.trim().split(/[\\/]/).pop() };
  }
  const inp = $(inputId);
  if (!inp) return null;
  return await new Promise((resolve) => {
    const onChange = () => {
      inp.removeEventListener('change', onChange);
      const f = inp.files && inp.files[0];
      inp.value = '';
      resolve(f ? { file: f, label: f.name } : null);
    };
    inp.addEventListener('change', onChange);
    inp.click();
  });
}

async function openAudioImport() {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  const src = await pickFileSource(t('本机音频路径（留空则打开文件选择框；支持 wav/mp3/flac/m4a/ogg…）：'), 'audio-file-input');
  if (!src) return;
  if (src.path) importAudioByPath(src.path); else importAudioFile(src.file);
}

async function importAudioByPath(path) {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  try {
    const info = await api.importAudioPath(store.project, path);
    await attachAudio(info, String(path).split(/[\\/]/).pop());
  } catch (e) { setError(t('导入失败：') + e.message); }
}

async function importAudioFile(file, track, at) {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  try {
    const info = await api.importAudioUpload(store.project, file);
    await attachAudio(info, file.name, track, at);
  } catch (e) { setError(t('导入失败：') + e.message); }
}

/** 入库成功后接命令层：音频轨上拖入 = add_audio_clip（同轨多片段）；否则 add_audio_track。 */
async function attachAudio(info, fallbackName, track, at) {
  const nm = String(info.title || fallbackName || '').replace(/\.[^.]+$/, '');
  const ti = Number.isInteger(track) ? track : -1;
  const trk = (ti >= 0 && store.score && store.score.tracks[ti]) || null;
  const append = !!(trk && trk.kind === 'audio');
  const cmd = append
    ? { op: 'add_audio_clip', track: ti,
        value: { file: info.file, start: Math.max(0, Number(at) || 0), src_len: info.seconds } }
    : { op: 'add_audio_track', value: { file: info.file, name: nm || null } };
  const r = await api.postBatch(store.project, t(append ? '追加音频片段' : '导入音频'), [cmd],
    t('素材：') + info.file);
  if (!r.applied) { setError(t('被拒：') + (r.errors || []).join('；')); return; }
  bus.dispatch('toast', t(append ? '已追加音频片段「' : '已导入素材「') + (nm || info.file) + '」' +
    (info.deduped ? t('（复用已有文件）') : '') + ' · ' + Number(info.seconds).toFixed(2) + 's');
}

/* ---------------- M-V8 E5：MIDI 导入（本机路径 / 浏览器文件） ---------------- */

async function openMidiImport() {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  const src = await pickFileSource(t('本机 MIDI 路径（留空则打开文件选择框；支持 .mid/.midi）：'), 'midi-file-input');
  if (!src) return;
  if (src.path) importMidiByPath(src.path); else importMidiFile(src.file);
}

async function importMidiByPath(path) {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  try {
    const r = await api.importMidiPath(store.project, path);
    afterMidiImport(r);
  } catch (e) { setError(t('MIDI 导入失败：') + e.message); }
}

async function importMidiFile(file) {
  if (!store.project) { setError(t('先打开一个工程')); return; }
  try {
    const r = await api.importMidiUpload(store.project, file);
    afterMidiImport(r);
  } catch (e) { setError(t('MIDI 导入失败：') + e.message); }
}

function afterMidiImport(r) {
  const names = (r.tracks || []).join('、');
  bus.dispatch('toast', t('已导入 MIDI：+') + r.added + t(' 轨 / ') + r.notes + t(' 音') +
    (names ? '（' + names + '）' : '') + (r.adopted ? t(' · 已采纳文件元数据') : '') +
    (r.skipped ? t(' · 跳过空轨 ') + r.skipped : ''));
}

/* ---------------- 批E 段1（E1-6）：导入成品歌拆解（新工程流） ---------------- */

async function importDecompose() {
  const src = await pickFileSource(t('成品歌路径（留空则打开文件选择框；支持 wav/mp3/flac/m4a…）：'), 'audio-file-input');
  if (!src) return;
  const base = String(src.label || t('拆解')).replace(/\.[^.]+$/, '');
  const name = await askDialog({
    title: t('导入成品歌拆解'),
    label: t('新工程名（成品歌拆解）：'),
    value: base,
  });
  if (!name || !name.trim()) return;
  const project = name.trim();
  try {
    await api.createProject(project);
    /* ① 素材入库（与「导入音频素材」同动作路径） */
    const info = src.path ? await api.importAudioPath(project, src.path)
                          : await api.importAudioUpload(project, src.file);
    /* ② 清建工程自带空 melody 轨 + 落音频轨（一条命令层 batch；agent 同径） */
    const rb = await api.postBatch(project, t('拆解素材入库'), [
      { op: 'remove_track', track: 0 },
      { op: 'add_audio_track', value: { file: info.file, name: base || null } },
    ], t('拆解：素材入库'));
    if (!rb.applied) { setError(t('素材入库被拒：') + (rb.errors || []).join('；')); return; }
    /* ③ 自动开跑（source_track=0 = 刚落的音频轨） */
    await api.chainRun(project, { preset: 'song-decompose', source_track: 0 });
    await loadProjects(false);
    await openProject(project);
    bus.dispatch('focus-chain');
    bus.dispatch('toast', t('已建工程「') + project + t('」并开跑拆解链——完成后点「⇥ 进工程」落位'));
  } catch (e) { setError(t('成品歌拆解：') + e.message); }
}

/* ---------------- 启动 ---------------- */

function boot() {
  initI18n();   /* 批H：语言（最先；?lang=/localStorage 已在 i18n.js 模块层解析） */
  const langSel = $('set-lang');
  if (langSel) {
    langSel.value = getLang();
    langSel.addEventListener('change', () => { setLang(langSel.value); location.reload(); });
  }
  initTheme();   // UI 批A：浅色默认（?theme= / localStorage 可覆盖）
  initUiScale(); // UI v2.1：界面缩放（?scale= / localStorage 可覆盖）
  setRowHeightPx(store.rowHeightPx);   // UI v2.1 U4：恢复轨道行高
  function syncRowHeightBtns() {
    document.querySelectorAll('.row-h-btn[data-rowh]').forEach((b) => {
      b.classList.toggle('active', b.dataset.rowh === store.laneHeightMode);
    });
  }
  syncRowHeightBtns();
  document.querySelectorAll('.row-h-btn[data-rowh]').forEach((b) => {
    b.addEventListener('click', () => { setLaneHeightMode(b.dataset.rowh); syncRowHeightBtns(); });
  });
  if ($('btn-row-fit')) {
    $('btn-row-fit').addEventListener('click', () => {
      const box = $('lanes') || $('stage-body');
      const h = box ? box.getBoundingClientRect().height : 360;
      const n = Math.max(1, (store.score && store.score.tracks && store.score.tracks.length) || 1);
      setRowHeightPx(Math.floor(h / n));
      syncRowHeightBtns();
    });
  }
  roll.init($('roll'));
  lanes.init($('lanes'), { onEnter: enterSingle, onDropAudio: importAudioFile });
  /* UI 修正轮3.2：把左栏真实行布局（文件夹行/折叠/行高差异）推给卷帘——两栏逐行匹配 */
  function syncLaneRows() {
    const sc = $('tracks-scroll'); const list = $('track-list');
    if (!sc || !list) return;
    const scTop = sc.getBoundingClientRect().top;
    const base = sc.scrollTop;   /* 行内容坐标（相对 scroller 内容顶）= rect.top - scTop + scrollTop */
    const map = {};
    for (const el of list.querySelectorAll('.track-item')) {
      const ti = Number(el.dataset.track);
      if (!Number.isFinite(ti)) continue;
      if (!el.getClientRects().length) { map[ti] = null; continue; }   // 折叠/隐藏：不占行
      map[ti] = Math.round(el.getBoundingClientRect().top - scTop + base);
    }
    lanes.setRowLayout(Object.keys(map).length ? map : null);
  }
  bus.on('rowlayout', () => { syncRowHeightBtns(); syncLaneRows(); });   /* 须在 timeline.init 前注册（捕获首渲染） */
  window.addEventListener('resize', () => requestAnimationFrame(syncLaneRows));
  timeline.init($('ruler'), $('track-list'), $('segments-info'), $('meta-info'), { onEnter: enterSingle });
  /* UI 修正轮3：左栏滚动 → 卷帘同步纵向滚动；U4：左栏 Shift+滚轮无级微调轨道行高 */
  $('tracks-scroll').addEventListener('scroll', () => { const ts = $('tracks-scroll'); lanes.setScrollY(ts.scrollTop, ts.scrollHeight - ts.clientHeight); });
  $('tracks-scroll').addEventListener('wheel', (e) => {
    if (!e.shiftKey) return;
    e.preventDefault();
    setRowHeightPx(store.rowHeightPx + (e.deltaY < 0 ? 4 : -4));
    syncRowHeightBtns();
  }, { passive: false });
  timeline.initMarkers($('markers'));   // M-V8 E1：段道
  /* 修正轮2.1：段轨已删（洛怜：段落/和弦两行可以删；后续以「书签」替代，见 Q46） */
  dock.init($('dock'));
  initLocationShortcuts();
  initDiffBadge($('status-diff'));
  initComparison();
  chat.init({
    logEl: $('chat-log'),
    inputEl: $('chat-input'),
    sendBtn: $('btn-send'),
    undoRoundBtn: $('btn-undo-round'),
    rollbackSel: $('rollback-select'),
    rollbackBtn: $('btn-rollback'),
    stopBtn: $('btn-stop-agent'),
    newSessionBtn: $('btn-new-session'),
    importBtn: $('btn-import-session'),
    importRow: $('import-row'),
    importRenameBtn: $('btn-import-rename'),
    importDeleteBtn: $('btn-import-delete'),
    importAllChk: $('chk-import-all'),
    importTitleInp: $('import-title'),
    sessionBar: $('chat-session-bar'),
    csbTitle: $('csb-title'),
    csbMeta: $('csb-meta'),
    importSelect: $('import-select'),
    importConfirm: $('btn-import-confirm'),
    importCancel: $('btn-import-cancel'),
    chipsEl: $('chat-chips'),
    cmpSel: $('cmp-base'),
  });
  playback.init({
    playBtn: $('btn-play'),
    operationPill: $('live-operation-pill'),
    followBtn: $('btn-follow'),
    stopBtn: $('btn-stop'),
    loopBtn: $('btn-loop'),      // M-V8 E1：循环开关
    metroBtn: $('btn-metro'),    // M-V8 E1：节拍器开关
  });
  previewSnapshot.init({
    snapBtn: $('btn-preview-snapshot'),
    switchBtn: $('btn-switch-live'),
    rebuildBtn: $('mi-rebuild-snapshot'),
    warmupPill: $('live-warmup-pill'),
  });
  auditionHistory.init({ open: $('mi-audition-history'), closeMenus });
  const btnReleaseAudio = $('btn-release-audio');
  if (btnReleaseAudio) {
    btnReleaseAudio.addEventListener('click', async () => {
      try {
        if (store.playing) await playback.stopAll();
        const r = await api.releaseLiveDevice();
        toast(r && r.released ? t('已释放音频驱动') : t('音频驱动当前未占用'));
        await refreshLiveStatus();
      } catch (e) {
        setError(t('释放音频驱动失败：') + e.message);
      }
    });
  }
  /* M-V8 E5：编辑工具集（工具条 / 快捷键 / 剪贴板 / 状态栏 chips） */
  tools.init({
    bar: $('tools-bar'),
    snap: $('tl-snap'),
    grid: $('tl-grid'),
    swing: $('tl-swing'),
    quant: $('tl-quant'),
    chips: $('status-chips'),
  });
  autoroll.init($('autolanes'));   // v0.2 批C 前段（R2）：道宿主容器（原 #autoroll 泛化，逐道 canvas 堆叠）

  /* ================= 修正轮2：菜单 / 面板收起 / 视图模式 / 导出 / 收藏 ================= */

  /* ---- 二级菜单（文件 / 设置）；点外部或 Esc 关闭 ---- */
  const menuFile = $('menu-file'), menuSet = $('menu-set');
  function closeMenus(except) {
    for (const m of [menuFile, menuSet]) if (m && m !== except) m.hidden = true;
  }
  function toggleMenu(pop) {
    const show = pop.hidden;
    closeMenus(pop);
    pop.hidden = !show;
  }
  $('btn-menu-file').addEventListener('click', (e) => { e.stopPropagation(); toggleMenu(menuFile); });
  $('btn-menu-set').addEventListener('click', (e) => { e.stopPropagation(); toggleMenu(menuSet); if (!menuSet.hidden) { loadRetentionSet(); loadLlmSet(); syncLiveSettings(); } });
  document.addEventListener('click', (e) => {
    if (!e.target.closest('.menu-pop') && !e.target.closest('.menu-btn')) closeMenus(null);
  });

  $('mi-new').addEventListener('click', () => { closeMenus(null); newProject(); });
  $('mi-rename').addEventListener('click', () => { closeMenus(null); renameProject(); });
  $('mi-import').addEventListener('click', (e) => { e.stopPropagation(); showImportRow(); });
  $('mi-import-audio').addEventListener('click', () => { closeMenus(null); openAudioImport(); });
  $('mi-import-midi').addEventListener('click', () => { closeMenus(null); openMidiImport(); });
  /* E1-6：导入成品歌拆解（新工程流：建工程 → 素材入库 → 自动开跑拆解链） */
  $('mi-import-decompose').addEventListener('click', () => { closeMenus(null); importDecompose(); });
  $('mi-refresh').addEventListener('click', () => { closeMenus(null); loadProjects(true); });
  $('mi-export').addEventListener('click', () => { closeMenus(null); openExport(); });
  if ($('mi-rebuild-snapshot')) {
    $('mi-rebuild-snapshot').addEventListener('click', () => { closeMenus(null); });
  }
  $('mi-fav').addEventListener('click', () => { closeMenus(null); doFavorite(); });
  $('mi-fav-restore').addEventListener('click', () => { closeMenus(null); openFavDlg(); });
  $('mi-settings').addEventListener('click', () => { closeMenus(null); menuSet.hidden = false; loadRetentionSet(); loadLlmSet(); syncLiveSettings(); });

  /* ---- UI v2.1 U5：首屏 Hero (P35) CTA 与音频自检 ---- */
  syncEmptyHero();
  bus.on('state', syncEmptyHero);
  const ensureHeroProject = async () => {
    if (store.project) return true;
    await newProject();
    return !!store.project;
  };
  if ($('hero-hum')) {
    $('hero-hum').addEventListener('click', async () => {
      if (!await ensureHeroProject()) return;
      bus.dispatch('focus-rec', {});
    });
  }
  if ($('hero-demo')) {
    $('hero-demo').addEventListener('click', async () => {
      if (store.projects && store.projects.length) await openProject(store.projects[0].name);
      else await newProject();
    });
  }
  if ($('hero-import-midi')) {
    $('hero-import-midi').addEventListener('click', async () => {
      if (!await ensureHeroProject()) return;
      openMidiImport();
    });
  }
  if ($('hero-import-audio')) {
    $('hero-import-audio').addEventListener('click', async () => {
      if (!await ensureHeroProject()) return;
      openAudioImport();
    });
  }
  if ($('hero-decompose')) $('hero-decompose').addEventListener('click', () => importDecompose());
  if ($('hero-audio-check')) {
    $('hero-audio-check').addEventListener('click', async () => {
      try {
        await api.meta();
        notifyOk(t('后端服务连通正常'));
      } catch (e) {
        notifyWarn(t('后端服务连通检查失败：') + ((e && e.message) || e));
      }
    });
  }

  /* ---- 主题（◐ 与设置菜单同步） + UI 缩放 ---- */
  $('btn-theme').addEventListener('click', () => { setTheme(themeName() === 'dark' ? 'light' : 'dark'); closeMenus(null); });
  const setThemeSel = $('set-theme');
  function syncThemeSel() { if (setThemeSel) setThemeSel.value = (themeName() === 'dark') ? 'dark' : 'light'; }
  if (setThemeSel) setThemeSel.addEventListener('change', () => setTheme(setThemeSel.value));
  window.addEventListener('tsov-theme', () => { syncThemeSel(); bus.dispatch('view'); });
  syncThemeSel();

  const setScaleSel = $('set-ui-scale');
  function syncScaleSel() { if (setScaleSel) setScaleSel.value = String(uiScale()); }
  if (setScaleSel) setScaleSel.addEventListener('change', () => setUiScale(setScaleSel.value));
  window.addEventListener('tsov-scale', () => {
    syncScaleSel();
    bus.dispatch('view');
    bus.dispatch('rowlayout');
    requestAnimationFrame(() => { roll.resizeNow(); lanes.resizeNow(); });
  });
  syncScaleSel();

  /* ---- 音符循环开关（默认关；只影响 Part 右缘延伸的重复音符） ---- */
  const setNoteLoop = $('set-note-loop');
  if (setNoteLoop) {
    try { setNoteLoop.checked = localStorage.getItem('tsov.noteLoop') === '1'; } catch (e) { /* ignore */ }
    setNoteLoop.addEventListener('change', () => {
      try { localStorage.setItem('tsov.noteLoop', setNoteLoop.checked ? '1' : '0'); } catch (e) { /* ignore */ }
    });
  }
  const setOut = $('set-out');
  if (setOut) {
    setOut.value = store.liveDeviceMode || 'shared';
    setOut.addEventListener('change', async () => {
      const prevMode = store.liveDeviceMode || 'shared';
      const val = String(setOut.value || 'shared').toLowerCase() === 'exclusive'
        ? 'exclusive'
        : 'shared';
      setOut.disabled = true;
      try {
        const result = await api.setLiveDeviceMode(val);
        if (result && result.ok === false) {
          throw new Error(result.error || '');
        }
        const appliedMode = (result && result.device_mode) || val;
        const appliedType = (result && result.device_type)
          || (appliedMode === 'exclusive' ? 'Exclusive' : 'Windows Audio');
        setLiveMetrics({
          deviceMode: appliedMode,
          deviceType: appliedType,
          running: store.liveRunning,
        });
        setOut.value = appliedMode;
        const modeText = appliedMode === 'exclusive'
          ? t('WASAPI 独占模式')
          : t('系统共享模式');
        if (result && result.pending_restart) {
          toast(t('音频输出已切换为 {mode}（停止播放后生效）', { mode: modeText }));
        } else if (result && result.restarted) {
          toast(t('音频输出已切换为 {mode}（已重启生效）', { mode: modeText }));
        } else {
          toast(t('音频输出已切换为 {mode}', { mode: modeText }));
        }
      } catch (e) {
        setOut.value = prevMode;
        setError(t('音频输出切换失败：') + ((e && e.message) || e));
      } finally {
        setOut.disabled = false;
      }
    });
  }

  /* 批1 切屏无缝音频：仅在独占模式下切走空闲 1.5s 自动释放，切回自动预占。 */
  let visibilityReleaseTimer = null;
  document.addEventListener('visibilitychange', () => {
    const isExclusive = store.liveDeviceMode === 'exclusive'
      || String(store.liveDeviceType || '').toLowerCase().includes('exclusive');
    if (document.hidden) {
      if (visibilityReleaseTimer) clearTimeout(visibilityReleaseTimer);
      if (!isExclusive || store.playing || !store.liveRunning) return;
      visibilityReleaseTimer = setTimeout(() => {
        visibilityReleaseTimer = null;
        if (document.hidden && !store.playing && store.liveRunning) {
          api.releaseLiveDevice().catch(() => {});
        }
      }, 1500);
    } else {
      if (visibilityReleaseTimer) {
        clearTimeout(visibilityReleaseTimer);
        visibilityReleaseTimer = null;
      }
      if (!isExclusive || store.playing || !store.liveRunning) return;
      api.acquireLiveDevice().catch(() => {});
    }
  });
  const setLiveBlockSize = $('set-live-block-size');
  if (setLiveBlockSize) {
    setLiveBlockSize.value = String(store.liveBlockSize || 256);
    setLiveBlockSize.addEventListener('change', async () => {
      const val = Number(setLiveBlockSize.value);
      try {
        const result = await api.setLiveBlockSize(val);
        if (result && result.ok === false) {
          throw new Error(result.error || '');
        }
        const applied = Number(result && result.block_size) || val;
        setLiveMetrics({ blockSize: applied, running: store.liveRunning });
        store.liveBlockSize = applied;
        if (result && result.pending_restart) {
          toast(t('音频缓冲已切换为 {size} 样本（停止播放后生效）', { size: applied }));
        } else if (result && result.restarted) {
          toast(t('音频缓冲已切换为 {size} 样本（已重启生效）', { size: applied }));
        } else {
          toast(t('音频缓冲已切换为 {size} 样本', { size: applied }));
        }
      } catch (e) {
        setLiveBlockSize.value = String(store.liveBlockSize || 256);
        setError(t('音频缓冲切换失败：') + ((e && e.message) || e));
      }
    });
  }
  const setWheelSel = $('set-wheel-mode');
  if (setWheelSel) {
    setWheelSel.value = store.wheelMode;
    setWheelSel.addEventListener('change', () => setWheelMode(setWheelSel.value));
  }

  /* ---- 面板收起（窄边条；默认全开；独立不互斥；记忆 localStorage） ---- */
  function applyFold(panel, folded) {
    document.body.classList.toggle(panel === 'tracks' ? 'tracks-folded' : 'chat-folded', folded);
    try { localStorage.setItem('tsov.fold.' + panel, folded ? '1' : '0'); } catch (e) { /* ignore */ }
    // 中栏尺寸变化 → 画布重算
    requestAnimationFrame(() => { roll.resizeNow(); lanes.resizeNow(); });
  }
  for (const [panel, btnId, railId] of [['tracks', 'btn-fold-tracks', 'rail-tracks'], ['chat', 'btn-fold-chat', 'rail-chat']]) {
    let saved = null;
    try { saved = localStorage.getItem('tsov.fold.' + panel); } catch (e) { /* ignore */ }
    applyFold(panel, saved === '1');
    $(btnId).addEventListener('click', () => applyFold(panel, true));
    $(railId).addEventListener('click', () => applyFold(panel, false));
  }

  /* ---- 总谱 ↔ 单轨写谱（修正轮2） ---- */
  function renderSingleHead() {
    const ti = store.singleTrack;
    const tr = store.score && store.score.tracks[ti];
    $('single-name').textContent = tr ? (tr.name || ('track ' + ti)) : '—';
    $('single-chip').style.background = trackColorFor(tr, ti);
    const inst = (tr && tr.instrument) || {};
    let info = '';
    if (tr) {
      if (tr.kind === 'audio') {
        const cls = audioClipsOf(tr);
        const fn = cls.length ? String(cls[0].file).split('/').pop() : '';
        info = t('音频轨 · ') + fn + (cls.length > 1 ? ' ×' + cls.length : '');
      } else {
        info = tr.notes.length + t(' 音 · ') + (inst.program || 'default');
      }
    }
    /* v0.2 批C2：副区 + 焦点（编辑：X） */
    const sp = splitPartner();
    if (tr && sp) {
      let pn;
      if (sp.kind === 'lane') {
        const ow = store.score.tracks[sp.ti];
        pn = t('曲线：') + paramLabel(sp.param) + '@' + ((ow && ow.name) || ('track ' + sp.ti));
      } else {
        const ov = store.score.tracks[sp.ti];
        pn = (ov && ov.name) || ('track ' + sp.ti);
      }
      info += t(' ｜ 副区：') + pn;
    }
    if (tr && store.focus !== store.singleTrack && store.score.tracks[store.focus]) {
      const fk = store.score.tracks[store.focus];
      info += t(' ｜ 编辑：') + (fk.name || ('track ' + store.focus));
    }
    $('single-info').textContent = info;
    /* v0.2 批C2：副区下拉 + 音轴切换钮（U2-6） */
    const spSel = $('split-partner-sel');
    if (spSel && store.score) {
      const wantVal = sp ? (sp.kind === 'track' || sp.kind === 'midi' || sp.kind === 'audio' ? String(sp.ti) : '') : '';
      spSel.innerHTML = '';
      const o0 = document.createElement('option');
      o0.value = ''; o0.textContent = t('副区：无');
      spSel.appendChild(o0);
      store.score.tracks.forEach((tk, idx) => {
        if (idx === ti) return;
        const o = document.createElement('option');
        o.value = String(idx);
        o.textContent = t('副区：') + (tk.name || ('track ' + idx));
        if (wantVal === String(idx)) o.selected = true;
        spSel.appendChild(o);
      });
    }
    const btn = $('btn-split-axis');
    if (btn) {
      const show = !!(tr && tr.kind !== 'audio' && sp && sp.kind === 'midi');
      btn.hidden = !show;
      btn.textContent = store.splitSameAxis ? t('同音轴') : t('自适配');
      btn.classList.toggle('on', !store.splitSameAxis);
    }
  }
  function enterSingle(ti, partId = null) {
    setViewMode('single', ti);
    setSingleTrack(ti);
    if (partId != null) selectPart(ti, partId);
    $('stage-head').hidden = false;
    $('tools-bar').hidden = false;
    $('lanes').hidden = true;
    $('roll').hidden = false;
    const h = $('stage-body').getBoundingClientRect().height;
    /* E3 段1：分屏时卷帘按上区高适配；音频主轨跳过音域适配（波形区自适应当前区高） */
    const trk = store.score && store.score.tracks[ti];
    if (trk && trk.kind !== 'audio') {
      const sp = splitPartner();
      fitViewTrack(ti, sp ? Math.max(60, h * store.splitRatio) : h);
    }
    roll.resizeNow();
    renderSingleHead();
  }
  function backToLanes() {
    if (store.viewMode !== 'single') return;
    setViewMode('lanes');
    $('stage-head').hidden = true;
    $('tools-bar').hidden = true;
    $('lanes').hidden = false;
    $('roll').hidden = true;
    /* P121：退回总谱时保留当前水平滚动与缩放，不再强制 fitView 重置回起点 */
    setView({ scrollSec: Math.max(0, store.view.scrollSec || 0) });
    lanes.resizeNow();
  }
  $('btn-back-lanes').addEventListener('click', backToLanes);
  bus.on('enter_single', (ti) => { if (typeof ti === 'number') enterSingle(ti); });
  if ($('split-partner-sel')) {
    $('split-partner-sel').addEventListener('change', (e) => {
      const v = e.target.value;
      if (v === '') clearPartner();
      else setPartner(Number(v));
      renderSingleHead();
    });
  }
  /* v0.2 C2：副区音轴切换（同音轴 ↔ 自适配概览） */
  $('btn-split-axis').addEventListener('click', () => {
    setSplitSameAxis(!store.splitSameAxis);
    renderSingleHead();
  });
  /* 播放头跟随模式按钮（U2-2） */
  const followLabels = { page: t('跟随：翻页'), smooth: t('跟随：平滑'), off: t('跟随：关') };
  const renderFollowBtn = () => {
    const fb = $('btn-follow');
    if (!fb) return;
    fb.textContent = followLabels[store.followMode] || followLabels.page;
    fb.classList.toggle('on', store.followMode !== 'off');
    fb.classList.toggle('paused', !!store.followPaused);
  };
  if ($('btn-follow')) {
    $('btn-follow').addEventListener('click', () => {
      const m = cycleFollowMode();
      renderFollowBtn();
      toast(followLabels[m] || m);
    });
  }
  bus.on('viewmode', renderFollowBtn);
  renderFollowBtn();
  /* E3 段1 / v0.2 C2：单轨内主/副变化（手势交换等）→ 头部同步 */
  bus.on('viewmode', () => { if (store.viewMode === 'single') renderSingleHead(); });

  /* M-V8 E1：M 键建旗（选中文件夹 > 单轨选中 > 项目层；Shift+M 强制项目层） */
  async function addFlag(forceProject) {
    if (!store.project || !store.score) { setError(t('先打开一个工程')); return; }
    const tSec = Math.round(Math.max(0, store.playhead) * 1000) / 1000;
    let scope = 'project', ref = '';
    if (!forceProject) {
      if (store.selFolder) { scope = 'folder'; ref = store.selFolder; }
      else {
        const ti = (store.viewMode === 'single') ? store.singleTrack : store.selection.track;
        const tr = (ti >= 0 && store.score.tracks[ti]) ? store.score.tracks[ti] : null;
        if (tr) { scope = 'track'; ref = tr.name; }
      }
    }
    const len = bookmarks().length;
    const label = scope === 'project' ? t('项目记号') : (scope === 'folder' ? (t('文件夹记号 ') + ref) : (t('轨道记号 ') + ref));
    try {
      const r = await api.postBatch(store.project, t('书签'), [{ op: 'add_bookmark', track: 0, value: { scope, ref, kind: 'mark', start: tSec, label: '' } }], null);
      if (!r.applied) { setError(t('被拒：') + (r.errors || []).join('；')); return; }
      toast(t('已建旗：') + label + ' @ ' + tSec + t('s（回车命名）'));
      const mr = $('markers').getBoundingClientRect();
      timeline.openRenameAt(len, mr.left + 120, Math.max(40, mr.top - 30));
    } catch (e) { setError(e.message); }
  }
  window.__tsovAddFlag = addFlag;   // CDP 实测用（等价键盘路径）
  /* 所有全局快捷键在下方统一经 registerAction + initKeymap() 注册（唯一 keydown 分发器） */

  /* ---- M-V8 E6 段2：保存状态徽章（每次编辑即写盘；异常中断可经「回滚」恢复） ---- */
  const saveEl = $('save-state');
  let saveDirty = 0;
  function renderSaved() {
    if (saveDirty > 0) { saveEl.textContent = t('保存中…'); saveEl.classList.add('saving'); return; }
    saveEl.classList.remove('saving');
    const at = store.savedAt;
    if (!at) { saveEl.textContent = '—'; return; }
    const d = new Date(at * 1000);
    const z = (n) => String(n).padStart(2, '0');
    saveEl.textContent = t('已保存 ') + z(d.getHours()) + ':' + z(d.getMinutes()) + ':' + z(d.getSeconds());
    saveEl.title = t('每次编辑即写盘（score.json）· 异常中断可用「版本/回滚」恢复');
  }
  bus.on('state', renderSaved);
  bus.on('save_begin', () => { saveDirty += 1; renderSaved(); });
  bus.on('save_done', (d) => {
    saveDirty = Math.max(0, saveDirty - 1);
    if (d && d.ok && d.saved_at) store.savedAt = Number(d.saved_at) || store.savedAt;
    renderSaved();
  });
  renderSaved();

  /* ---- M-V8 E6 段3：删除工程（安全删 → output/.trash；二次确认） ---- */
  const dlgDel = $('dlg-del');
  function openDelete() {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    $('del-name').textContent = store.project;
    const res = $('del-result');
    res.hidden = true; res.textContent = '';
    dlgDel.hidden = false;
  }
  $('mi-delete').addEventListener('click', () => { closeMenus(null); openDelete(); });
  $('del-cancel').addEventListener('click', () => { dlgDel.hidden = true; });
  $('del-run').addEventListener('click', async () => {
    if (!store.project) return;
    const name = store.project;
    const btn = $('del-run');
    btn.disabled = true; btn.textContent = t('删除中…');
    try {
      await api.deleteProject(name);
      dlgDel.hidden = true;
      toast(t('已删除「') + name + t('」→ .trash（可找回）'));
      await loadProjects(false);   /* 当前工程已不在列表 → 自动打开最近一个 */
      if (!store.projects.length) location.reload();   /* 一个不剩 → 冷启动空态 */
    } catch (e) {
      const res = $('del-result');
      res.hidden = false; res.textContent = '✗ ' + e.message;
    } finally {
      btn.disabled = false; btn.textContent = t('删除工程');
    }
  });

  /* ---- U2-1：键位中枢 + 快捷键速查浮层（从同一注册表自动生成；零脱节） ---- */
  const dlgKeys = $('dlg-keys');
  function toggleKeys(force) {
    const show = force === undefined ? dlgKeys.hidden : !!force;
    if (show) renderKeysDialog($('keys-body'), dlgKeys);
    dlgKeys.hidden = !show;
    return show;
  }
  $('btn-keys').addEventListener('click', () => toggleKeys());
  $('keys-close').addEventListener('click', () => toggleKeys(false));

  const reg = registerAction;
  clipTools.register(reg);
  reg({ id: 'cancel', keys: 'Escape', allowInInput: true, group: t('全局 / 对话'), label: t('关闭弹窗/菜单 · 回智能指针 · 清选区 · 退单轨'), ctx: 'global', run: () => {
    if (isDialogOpen()) { closeActiveDialog(); return true; }
    if (auditionHistory.closeDialog()) return true;
    closeMenus(null);
    timeline.closeBmMenu();
    if (!$('dlg-export').hidden) { $('dlg-export').hidden = true; return true; }
    if (!$('dlg-fav').hidden) { $('dlg-fav').hidden = true; return true; }
    if (!$('dlg-del').hidden) { $('dlg-del').hidden = true; return true; }
    if (!dlgKeys.hidden) { dlgKeys.hidden = true; return true; }
    if (store.viewMode === 'lanes' && clipTools.cancel()) return true;
    if (tools.cancelTool()) return true;
    if (store.viewMode === 'single' && store.selection && store.selection.indices && store.selection.indices.length) {
      setSelection(store.singleTrack, []);
      return true;
    }
    backToLanes();
    return true;
  }});
  reg({ id: 'toggle_keys', keys: '?', group: t('全局 / 对话'), label: t('打开 / 关闭快捷键速查'), ctx: 'global', run: () => toggleKeys() });
  reg({ id: 'play_toggle', keys: 'Space', group: t('播放 / 定位'), label: t('播放 / 暂停（停在当前位置）'), ctx: 'project', run: () => playback.togglePlay() });
  reg({ id: 'rewind', keys: 'Home', group: t('播放 / 定位'), label: t('回到起点'), ctx: 'project', run: () => playback.rewind() });
  reg({ id: 'loop_toggle', keys: 'L', group: t('播放 / 定位'), label: t('循环开 / 关（先划区间）'), ctx: 'project', run: () => {
    if (!store.loop) { setError(t('先在标尺上右键拖动划循环区间')); return false; }
    setLoopOn(!store.loopOn);
    toast(store.loopOn ? t('循环开') : t('循环关'));
    return true;
  }});
  reg({ id: 'follow_cycle', keys: 'F', group: t('播放 / 定位'), label: t('切换播放头跟随（翻页 / 平滑 / 关）'), ctx: 'project', run: () => {
    const m = cycleFollowMode();
    renderFollowBtn();
    toast(followLabels[m] || m);
    return m;
  }});
  reg({ id: 'bookmark_track', keys: 'M', group: t('播放 / 定位'), label: t('在当前轨插书签旗'), ctx: 'project', run: () => addFlag(false) });
  reg({ id: 'bookmark_project', keys: 'Shift+M', group: t('播放 / 定位'), label: t('插项目级记号'), ctx: 'project', run: () => addFlag(true) });
  reg({ id: 'undo', keys: 'Ctrl+Z', group: t('历史 / 视图'), label: t('撤销一步（快照窗口）'), ctx: 'project', run: async () => {
    if (!store.project) return false;
    try { await api.undo(store.project); return true; } catch (e) { setError(e.message); return false; }
  }});
  reg({ id: 'redo', keys: ['Ctrl+Shift+Z', 'Ctrl+Y'], displayKeys: 'Ctrl+Shift+Z / Ctrl+Y', group: t('历史 / 视图'), label: t('重做一步'), ctx: 'project', run: async () => {
    if (!store.project) return false;
    try { await api.redo(store.project); return true; } catch (e) { setError(e.message); return false; }
  }});
  reg({ id: 'zoom_in', keys: ['Ctrl+=', 'Ctrl++'], displayKeys: 'Ctrl+=', group: t('历史 / 视图'), label: t('放大时间轴'), ctx: 'project', run: () => setView({ pxPerSec: Math.min(600, store.view.pxPerSec * 1.25) }) });
  reg({ id: 'zoom_out', keys: 'Ctrl+-', group: t('历史 / 视图'), label: t('缩小时间轴'), ctx: 'project', run: () => setView({ pxPerSec: Math.max(8, store.view.pxPerSec / 1.25) }) });
  reg({ id: 'fit_view', keys: 'Ctrl+0', group: t('历史 / 视图'), label: t('适配整谱'), ctx: 'project', run: () => {
    const rc = $('roll').getBoundingClientRect();
    fitView(rc.width, rc.height);
  }});
  reg({ id: 'enter_single', keys: 'Enter', group: t('历史 / 视图'), label: t('总谱进入当前选中轨单轨写谱'), ctx: 'lanes', run: () => {
    const ti = Number.isInteger(store.selection.track) ? store.selection.track : 0;
    enterSingle(ti);
  }});
  reg({ id: 'tool_smart', keys: '1', group: t('单轨工具与选区'), label: t('智能指针'), ctx: 'single', run: () => tools.setTool('smart') });
  reg({ id: 'tool_range', keys: '2', group: t('单轨工具与选区'), label: t('范围框选'), ctx: 'single', run: () => tools.setTool('range') });
  reg({ id: 'tool_scissors', keys: '3', group: t('单轨工具与选区'), label: t('剪刀切分'), ctx: 'single', run: () => tools.setTool('scissors') });
  reg({ id: 'tool_glue', keys: '4', group: t('单轨工具与选区'), label: t('胶水合并'), ctx: 'single', run: () => tools.setTool('glue') });
  reg({ id: 'tool_eraser', keys: '5', group: t('单轨工具与选区'), label: t('橡皮擦除'), ctx: 'single', run: () => tools.setTool('eraser') });
  reg({ id: 'select_all_notes', keys: 'Ctrl+A', group: t('单轨工具与选区'), label: t('全选当前轨音符'), ctx: 'single', run: () => {
    const ti = store.singleTrack;
    const tr = store.score && store.score.tracks[ti];
    if (!tr || !tr.notes) return 0;
    const all = tr.notes.map((_, i) => i);
    setSelection(ti, all);
    return all.length;
  }});
  reg({ id: 'deselect_notes', keys: 'Ctrl+Shift+A', group: t('单轨工具与选区'), label: t('取消音符选区'), ctx: 'single', run: () => {
    if (!store.selection || !store.selection.indices || !store.selection.indices.length) return false;
    setSelection(store.singleTrack, []);
    return true;
  }});
  reg({ id: 'quantize', keys: 'Q', group: t('单轨工具与选区'), label: t('量化选区 / 整轨'), ctx: 'single', run: () => tools.doQuantize() });
  reg({ id: 'nudge_left', keys: 'ArrowLeft', group: t('单轨工具与选区'), label: t('左微推一格'), ctx: 'single', run: () => tools.nudge(-tools.gridStepSec()) });
  reg({ id: 'nudge_right', keys: 'ArrowRight', group: t('单轨工具与选区'), label: t('右微推一格'), ctx: 'single', run: () => tools.nudge(tools.gridStepSec()) });
  reg({ id: 'nudge_bar_left', keys: 'Shift+ArrowLeft', group: t('单轨工具与选区'), label: t('左微推一小节'), ctx: 'single', run: () => tools.nudge(-(60 / tempo()) * beatsPerBar()) });
  reg({ id: 'nudge_bar_right', keys: 'Shift+ArrowRight', group: t('单轨工具与选区'), label: t('右微推一小节'), ctx: 'single', run: () => tools.nudge((60 / tempo()) * beatsPerBar()) });
  reg({ id: 'transpose_up', keys: 'ArrowUp', group: t('单轨工具与选区'), label: t('选中音升 1 半音'), ctx: 'selection', when: (c) => c.selCount > 0, run: () => applySelectionOp('pitch+1') });
  reg({ id: 'transpose_down', keys: 'ArrowDown', group: t('单轨工具与选区'), label: t('选中音降 1 半音'), ctx: 'selection', when: (c) => c.selCount > 0, run: () => applySelectionOp('pitch-1') });
  reg({ id: 'transpose_oct_up', keys: 'Shift+ArrowUp', group: t('单轨工具与选区'), label: t('选中音升八度 (+12)'), ctx: 'selection', when: (c) => c.selCount > 0, run: () => applySelectionOp('oct+1') });
  reg({ id: 'transpose_oct_down', keys: 'Shift+ArrowDown', group: t('单轨工具与选区'), label: t('选中音降八度 (-12)'), ctx: 'selection', when: (c) => c.selCount > 0, run: () => applySelectionOp('oct-1') });
  reg({ id: 'velocity_up', keys: 'Alt+ArrowUp', group: t('单轨工具与选区'), label: t('选中音力度 +0.1'), ctx: 'selection', when: (c) => c.selCount > 0, run: () => applySelectionOp('vel+') });
  reg({ id: 'velocity_down', keys: 'Alt+ArrowDown', group: t('单轨工具与选区'), label: t('选中音力度 -0.1'), ctx: 'selection', when: (c) => c.selCount > 0, run: () => applySelectionOp('vel-') });
  reg({ id: 'delete', keys: ['Delete', 'Backspace'], displayKeys: 'Delete / Backspace', group: t('单轨工具与选区'), label: t('删除选中音符或选中片段'), ctx: 'selection', run: async () => {
    const hasNotes = !!(store.selection && store.selection.indices && store.selection.indices.length);
    const hasParts = !!(store.partSelection && store.partSelection.ids.length);
    if (store.viewMode === 'lanes' && store.clipSelection.length) return clipTools.action('delete');
    if (store.viewMode === 'single' && hasNotes) return applySelectionOp('delete');
    if (hasParts) return deleteSelectedPart();
    if (hasNotes) return applySelectionOp('delete');
    return false;
  }});
  reg({ id: 'copy', keys: 'Ctrl+C', group: t('单轨工具与选区'), label: t('复制选区音符'), ctx: 'single', run: () => tools.copySel() });
  reg({ id: 'cut', keys: 'Ctrl+X', group: t('单轨工具与选区'), label: t('剪切选区音符'), ctx: 'single', run: () => tools.cutSel() });
  reg({ id: 'paste', keys: 'Ctrl+V', group: t('单轨工具与选区'), label: t('粘贴到播放头'), ctx: 'single', run: () => tools.pasteTo(store.playhead) });
  reg({ id: 'duplicate', keys: 'Ctrl+D', group: t('单轨工具与选区'), label: t('紧跟选区再制'), ctx: 'project', run: () => {
    if (store.viewMode === 'lanes' && store.clipSelection.length) return clipTools.action('duplicate');
    if (store.viewMode === 'single' && store.selection && store.selection.indices.length) return tools.duplicateSel();
    if (store.partSelection && store.partSelection.ids.length) return duplicateSelectedParts(false);
    if (store.viewMode === 'single') return tools.duplicateSel();
    return false;
  } });

  initKeymap({
    getContext: () => ({
      hasProject: !!store.project,
      viewMode: store.viewMode,
      selCount: (store.selection && store.selection.indices) ? store.selection.indices.length : 0,
      hasPartSel: !!store.partSel || !!store.clipSelection.length,
      modalOpen: isDialogOpen() || !dlgKeys.hidden || !$('dlg-export').hidden || !$('dlg-fav').hidden || !$('dlg-del').hidden || !$('dlg-audition-history').hidden,
    }),
    isDialogOpen: () => isDialogOpen() || !dlgKeys.hidden || !$('dlg-export').hidden || !$('dlg-fav').hidden || !$('dlg-del').hidden || !$('dlg-audition-history').hidden,
    onAltDown: () => tools.setAltTempScissors(),
    onToggleKeys: toggleKeys,
  });
  renderKeysDialog($('keys-body'), dlgKeys);

  /* ---- 导出弹窗（三级；接 host export_matrix） ---- */
  const dlgExport = $('dlg-export');
  function openExport() {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    /* E6 段2：选段 = 循环区间（无循环则禁用；先用标尺右键拖出区间） */
    const hasLoop = !!(store.loop && store.loop.end - store.loop.start > 1e-3);
    const rangeEl = $('ex-range');
    rangeEl.disabled = !hasLoop;
    if (!hasLoop) rangeEl.checked = false;
    $('ex-range-hint').textContent = hasLoop
      ? '（' + store.loop.start.toFixed(2) + ' – ' + store.loop.end.toFixed(2) + ' s）'
      : t('（先右键在标尺拖出循环区间）');
    $('ex-result').hidden = true;
    $('ex-result').textContent = '';
    dlgExport.hidden = false;
  }
  $('ex-cancel').addEventListener('click', () => { dlgExport.hidden = true; });
  $('ex-fast').addEventListener('click', () => {
    dlgExport.hidden = true;
    fastRender('preview', null, {
      bit_depth: $('ex-depth').value,
      range: ($('ex-range').checked && store.loop) ? [store.loop.start, store.loop.end] : null,
    });
  });
  $('ex-run').addEventListener('click', async () => {
    if (!store.project) return;
    const btn = $('ex-run');
    btn.disabled = true; btn.textContent = t('导出中…');
    try {
      const r = await api.exportProject(store.project, {
        mix: $('ex-mix').checked, stems: $('ex-stems').checked, buses: $('ex-buses').checked,
        midi: $('ex-midi').checked, midi_stems: $('ex-midi-stems').checked,
        bit_depth: $('ex-depth').value,
        range: ($('ex-range').checked && store.loop) ? [store.loop.start, store.loop.end] : null,
        allow_silent: !!($('ex-force') && $('ex-force').checked),   /* P62a：强制导出（跳过静音拦截） */
      });
      const files = r.files || [];
      $('ex-result').hidden = false;
      $('ex-result').textContent = t('✓ 已导出 ') + files.length + t(' 个文件 → ') + r.out_dir +
        (r.render_mode === 'continuous' ? '\n· ' + t('连续渲染') : '') +
        (r.range ? t('\n· 选段 ') + r.range[0] + ' – ' + r.range[1] + t(' s（音频产物）') : '') +
        t('\n· 位深 ') + (r.bit_depth || 'PCM_16') + '\n' +
        files.map((f) => '· ' + f).join('\n');
      toast(t('导出完成：') + files.length + t(' 个文件'));
    } catch (e) {
      $('ex-result').hidden = false;
      $('ex-result').textContent = '✗ ' + e.message;
      if (e.warnings && e.warnings.length) showWarnings(e.warnings);   /* P62a：静音拦截 → 警告卡 */
    } finally {
      btn.disabled = false; btn.textContent = t('开始导出');
    }
  });

  /* ---- 收藏版本（强留存 = git tag；恢复走现有 rollback） ---- */
  const dlgFav = $('dlg-fav');
  let favPick = null;
  async function doFavorite() {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    let label = '';
    try {
      const r0 = await askDialog({
        title: t('收藏当前版本 ★'),
        label: t('收藏命名（可留空 = 默认）：'),
        value: '',
      });
      if (r0 === null) return;
      label = r0.trim();
    } catch (e) { label = ''; }
    /* v0.2 批D（P15）：留空/取消 = 原行为（不带尾标） */
    try {
      const r = await api.favorite(store.project, label || null);
      toast(t('已收藏 ') + r.tag + t('（git tag，可随时恢复）'));
    } catch (e) { setError(e.message); }
  }
  async function openFavDlg() {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    favPick = null;
    const list = $('fav-list');
    list.innerHTML = t('<div class="fav-none">读取中…</div>');
    dlgFav.hidden = false;
    try {
      const r = await api.favorites(store.project);
      const favs = r.favorites || [];
      list.innerHTML = '';
      if (!favs.length) { list.innerHTML = t('<div class="fav-none">（暂无收藏——用「收藏当前版本 ★」创建）</div>'); return; }
      for (const f of favs) {
        const it = document.createElement('div');
        it.className = 'fav-item';
        const src = document.createElement('span');
        src.className = 'fav-src';
        src.textContent = favSource(f.tag);
        const tg = document.createElement('span');
        tg.className = 'fav-tag';
        tg.textContent = String(f.tag).replace(/^fav\//, '');
        const inf = document.createElement('span');
        inf.textContent = f.info || '';
        const del = document.createElement('button');
        del.className = 'fav-del';
        del.textContent = '✕';
        del.title = t('删除该收藏（只删标签，不影响版本内容）');
        del.addEventListener('click', async (ev) => {
          ev.stopPropagation();
          if (!await confirmDialog({ title: t('删除收藏'), message: t('删除收藏 ') + f.tag + ' ？', danger: true })) return;
          try {
            await api.deleteFavorite(store.project, f.tag);
            toast(t('已删除 ') + f.tag);
            openFavDlg();
          } catch (e) { setError(e.message); }
        });
        /* v0.2 批D（P15）：行内改名 ✎（Enter 确认 / Esc 取消；冲突/非法 → 报错并还原） */
        const ren = document.createElement('button');
        ren.className = 'fav-ren';
        ren.textContent = '✎';
        ren.title = t('重命名该收藏（保留时间戳前缀，替换/追加尾标）');
        ren.addEventListener('click', (ev2) => { ev2.stopPropagation(); startFavRename(it, f); });
        it.appendChild(src); it.appendChild(tg); it.appendChild(inf); it.appendChild(ren); it.appendChild(del);
        it.addEventListener('click', () => {
          favPick = f.tag;
          for (const x of Array.from(list.children)) x.classList.toggle('picked', x === it);
        });
        list.appendChild(it);
      }
    } catch (e) {
      list.innerHTML = '';
      const err = document.createElement('div');
      err.className = 'fav-none';
      err.textContent = t('读取失败：') + e.message;
      list.appendChild(err);
    }
  }
  /* v0.2 批D（P15）：行内改名——编辑框（Enter 确认 / Esc 取消） */
  function startFavRename(row, f) {
    if (row.querySelector('.fav-edit')) return;
    const cur = String(f.tag).replace(/^fav\//, '');
    const edit = document.createElement('input');
    edit.className = 'fav-edit';
    edit.placeholder = t('新名（中英文/数字/-/_，≤32）');
    edit.title = t('当前：fav/') + cur;
    edit.value = cur.split('-').slice(2).join('-').replace(/-(auto|time)$/, '');
    row.innerHTML = '';
    row.appendChild(edit);
    edit.focus();
    edit.addEventListener('click', (ev2) => ev2.stopPropagation());
    edit.addEventListener('keydown', async (e) => {
      if (e.key === 'Escape') { openFavDlg(); return; }
      if (e.key !== 'Enter') return;
      e.preventDefault();
      try {
        await api.renameFavorite(store.project, f.tag, edit.value.trim());
        toast(t('已重命名收藏'));
        openFavDlg();
        bus.dispatch('state');   /* 回滚下拉同源刷新 */
      } catch (err) {
        setError(t('改名失败：') + err.message);
        openFavDlg();
      }
    });
  }
  $('fav-cancel').addEventListener('click', () => { dlgFav.hidden = true; });
  $('fav-restore').addEventListener('click', async () => {
    if (!favPick || !store.project) { setError(t('先点选一个收藏版本')); return; }
    try {
      await api.rollback(store.project, favPick);
      dlgFav.hidden = true;
      toast(t('已恢复到 ') + favPick);
      await openProject(store.project);
    } catch (e) { setError(e.message); }
  });

  /* ---- 版本留存设置（M-V7 D3）：⚙设置面板读写 /settings（默认本工程 + 应用到全部工程） ---- */
  async function loadRetentionSet() {
    if (!store.project) return;
    try {
      const r = await api.getSettings(store.project);
      const s = r.settings || {};
      const tf = s.timed_favorite || {};
      $('set-rt-iters').value = (s.auto_favorite_iters != null) ? s.auto_favorite_iters : 40;
      $('set-rt-timer').checked = !!tf.enabled;
      $('set-rt-min').value = (tf.interval_min != null) ? tf.interval_min : 30;
      $('set-rt-count').textContent = (r.counter || 0) + t(' 轮（自上次收藏以来）');
    } catch (e) { /* 忽略：面板保持旧值 */ }
  }
  function retentionPatch() {
    return {
      auto_favorite_iters: Math.max(1, parseInt($('set-rt-iters').value || '40', 10)),
      timed_favorite: {
        enabled: $('set-rt-timer').checked,
        interval_min: Math.max(1, parseFloat($('set-rt-min').value || '30')),
      },
    };
  }
  async function saveRetentionSet() {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    try {
      await api.setSettings(store.project, retentionPatch());
      toast(t('留存设置已保存（本工程）'));
    } catch (e) { setError(e.message); }
  }
  for (const id of ['set-rt-iters', 'set-rt-min', 'set-rt-timer']) {
    $(id).addEventListener('change', saveRetentionSet);
  }
  $('set-rt-apply-all').addEventListener('click', async () => {
    try {
      await api.setGlobalSettings(retentionPatch());
      toast(t('已应用到全部工程（全局档 tsov-settings.json）'));
    } catch (e) { setError(e.message); }
  });

  /* ---- LLM 接入设置（E2）：⚙面板「对话 / LLM」——设置档 llm.* + 连通自检 ---- */
  const LLM_SRC_TXT = { env: t('环境变量/.env'), file: t('设置界面'), dsh: t('dsh 凭据'), default: t('默认'), none: t('未配置') };
  async function loadLlmSet() {
    try {
      const r = await api.getLlmSettings();
      const key = r.key || {}, ep = r.endpoint || {}, md = r.model || {}, fl = r.file || {}, def = r.defaults || {};
      const kInp = $('set-llm-key');
      kInp.value = '';
      kInp.placeholder = key.configured ? (t('已配置 ') + key.hint + t(' · 留空不改动')) : t('未配置（粘贴 API Key）');
      const epInp = $('set-llm-endpoint');
      epInp.value = fl.endpoint || '';
      epInp.placeholder = t('默认：') + (def.endpoint || '');
      const mdInp = $('set-llm-model');
      mdInp.value = fl.model || '';
      mdInp.placeholder = t('默认：') + (def.model || '');
      $('set-llm-src').textContent = t('当前生效 — ') + [
        'Key：' + (LLM_SRC_TXT[key.source] || key.source),
        t('地址：') + (LLM_SRC_TXT[ep.source] || ep.source),
        t('模型：') + (LLM_SRC_TXT[md.source] || md.source),
      ].join(' · ');
      const st0 = $('set-llm-status');
      st0.textContent = '';
      st0.className = 'set-hint';
    } catch (e) { /* 忽略：面板保持旧值 */ }
  }
  async function saveLlmSet() {
    const body = { endpoint: $('set-llm-endpoint').value.trim(), model: $('set-llm-model').value.trim() };
    const kv = $('set-llm-key').value.trim();
    if (kv) body.api_key = kv;
    try {
      await api.setLlmSettings(body);
      $('set-llm-key').value = '';
      toast(t('LLM 设置已保存（本机设置档）'));
      await loadLlmSet();
    } catch (e) { setError(e.message); }
  }
  $('set-llm-save').addEventListener('click', saveLlmSet);
  $('set-llm-clear').addEventListener('click', async () => {
    try {
      await api.setLlmSettings({ clear_key: true });
      toast(t('已清除设置档里的 Key'));
      await loadLlmSet();
    } catch (e) { setError(e.message); }
  });
  $('set-llm-test').addEventListener('click', async () => {
    const st = $('set-llm-status');
    const body = {};
    const kv = $('set-llm-key').value.trim(); if (kv) body.api_key = kv;
    const ev = $('set-llm-endpoint').value.trim(); if (ev) body.endpoint = ev;
    const mv = $('set-llm-model').value.trim(); if (mv) body.model = mv;
    st.className = 'set-hint';
    st.textContent = t('测试中…');
    try {
      const r = await api.testLlm(body);
      st.className = 'set-hint ' + (r.ok ? 'ok' : 'bad');
      st.textContent = (r.ok ? '✓ ' : '✗ ') + (r.message || '');
      toast(r.ok ? t('连接成功') : t('连接失败'));
    } catch (e) {
      st.className = 'set-hint bad';
      st.textContent = '✗ ' + e.message;
    }
  });

  /* SSE → store（本地直接消费事件负载，契约 §六 数据流） */
  let stateDeltaRecoveryId = 0;
  bus.on('state_updated', (s) => {
    if (!s || s.project !== store.project) return;
    stateDeltaRecoveryId += 1;
    updateEventBaseline(s);
    setState(s, { preserveSelection: true, expectedProject: store.project });
  });
  bus.on('state_delta_mismatch', async (patch) => {
    const project = store.project;
    if (!project || !patch || patch.project !== project) return;
    const requestId = ++stateDeltaRecoveryId;
    try {
      const state = await api.getState(project);
      if (requestId !== stateDeltaRecoveryId || store.project !== project) return;
      updateEventBaseline(state);
      setState(state, { preserveSelection: true, expectedProject: project });
    } catch (e) { /* the next SSE delta retries recovery against its base version */ }
  });
  bus.on('live_sync', (d) => {
    setLiveSync(d, { silent: true });
    announceLiveSync(d);
  });
  bus.on('live_operation', (d) => setLiveOperation(d, { silent: true }));
  bus.on('sse_reconnected', async () => {
    /* 断线期间事件已丢——重连回补：重拉一次全量 state（修「文件夹 M/S 点击看似无反应」根因链）。 */
    try {
      const project = store.project;
      if (!project) return;
      const request = beginProjectListLoad();
      const s = await api.getState(project);
      if (store.project !== project || !isProjectListLoadCurrent(request)) return;
      updateEventBaseline(s);
      setState(s, { preserveSelection: true, expectedProject: project });
      bus.dispatch('toast', t('已重新连接（状态已同步）'));
    } catch (e) { /* 拉取失败：留给下一次事件或手动刷新 */ }
  });
  bus.on('diff_applied', (d) => {
    /* 批B2：重接线——数据进 store.diff，由 'diff' 主题统一驱动徽章（diff.js）与卷帘三色叠层 */
    setDiff(d);
  });

  /* 版本对比（议题 ④；M-V7 D3 加收藏段）：左槽选对比版本；base_rev 由 chat.js 读取 */
  let cmpGen = 0;
  async function refreshCmpBase() {
    const gen = ++cmpGen;
    const sel = $('cmp-base');
    sel.innerHTML = '';
    try {
      const r = await api.favorites(store.project);
      if (gen !== cmpGen) return;   // 过期帧
      if ((r.favorites || []).length) {
        const g = document.createElement('optgroup');
        g.label = t('收藏版本');
        for (const f of r.favorites) {
          const opt = document.createElement('option');
          opt.value = f.tag;
          opt.textContent = '★ ' + favSource(f.tag) + ' · ' + String(f.tag).replace(/^fav\//, '');
          g.appendChild(opt);
        }
        sel.appendChild(g);
      }
    } catch (e) { /* 忽略 */ }
    const g2 = document.createElement('optgroup');
    g2.label = t('git 版本');
    (store.gitLog || []).forEach((line, i) => {
      const opt = document.createElement('option');
      opt.value = line.split(' ')[0];
      opt.textContent = (i === 0 ? '★ HEAD · ' : '') + (line.length > 36 ? line.slice(0, 36) + '…' : line);
      g2.appendChild(opt);
    });
    if (gen !== cmpGen) return;   // 过期帧
    if (g2.children.length) sel.appendChild(g2);
    $('cmp-head').textContent = '↔ ' + ((store.gitLog && store.gitLog[0] && store.gitLog[0].split(' ')[0]) || 'HEAD');
  }
  bus.on('state', refreshCmpBase);
  bus.on('state_updated', refreshCmpBase);

  /* 工具栏（修正轮2：择要保留顶栏；新建/导入/改名/刷新/收藏等在「☰ 文件」二级菜单） */
  $('project-select').addEventListener('change', (e) => openProject(e.target.value));
  $('import-project-select').addEventListener('change', (e) => {
    const opt = e.target.selectedOptions[0];
    if (!opt || !e.target.value) return;
    applyImportCandidate({ path: e.target.value, name_hint: opt.dataset.nameHint || '' });
  });
  $('btn-import-project-confirm').addEventListener('click', doImportProject);
  $('btn-import-project-cancel').addEventListener('click', () => { $('import-project-row').hidden = true; });
  $('btn-undo').addEventListener('click', async () => {
    if (!store.project) return;
    try { await api.undo(store.project); } catch (e) { setError(e.message); }
  });
  $('btn-redo').addEventListener('click', async () => {
    if (!store.project) return;
    try { await api.redo(store.project); } catch (e) { setError(e.message); }
  });
  $('btn-zoom-in').addEventListener('click', () => setView({ pxPerSec: Math.min(600, store.view.pxPerSec * 1.25) }));
  $('btn-zoom-out').addEventListener('click', () => setView({ pxPerSec: Math.max(8, store.view.pxPerSec / 1.25) }));
  $('btn-fit').addEventListener('click', () => {
    const rc = $('roll').getBoundingClientRect();
    fitView(rc.width, rc.height);
  });
  $('btn-clear-diff').addEventListener('click', () => {
    clearDiff();   /* 批B2：统一走 clearDiff（置空 store.diff → 'diff' 主题刷新徽章与叠层） */
  });

  /* 工程改名：见 renameProject（「☰ 文件 → 重命名工程…」） */

  /* 选区工具条（M-V3 雏形：点音符 → 命令层直编） */
  const selBar = $('sel-bar');
  function refreshSelBar() {
    const sel = store.selection;
    if (!sel || !sel.indices.length) { selBar.hidden = true; return; }
    selBar.hidden = false;
    $('sel-info').textContent = t('选区：') + (sel.track + 1) + t(' 轨 · ') + sel.indices.length + t(' 音（Ctrl+点 加减选）');
  }
  bus.on('selection', refreshSelBar);
  bus.on('state', refreshSelBar);

  function selCommands(fn) {
    const sel = store.selection;
    const indices = (sel && sel.indices) || [];
    if (!indices.length) { setError(t('先点选音符')); return null; }
    return indices.map((idx) => fn(sel.track, idx));
  }

  /* M-V3：标注模式——选区操作挂起为 annotation（随下条对话发送，不发即时请求）
     同（音+动作）重复点击 = 在已挂起值上继续累加（♯+1 点两次 = +2）；删除去重 */
  const ANN_LABELS = { 'pitch-1': '♭−1', 'pitch+1': '♯+1', 'oct-1': '−8', 'oct+1': '+8', 'vel-': t('力度−'), 'vel+': t('力度+'), 'delete': t('删除') };
  function pendingBase(index, action, track) {
    let v = null;
    for (const it of store.pendingAnnotations) {
      /* v0.2 批C 后段（P40）：累加口径含轨（同编号不同轨的标注互不串扰） */
      if (it.ann.index === index && it.ann.action === action && (it.ann.track || 0) === (track || 0)) v = it.ann.value;
    }
    return v;
  }
  function makeAnnotations(op, sel) {
    const tr = store.score ? store.score.tracks[sel.track] : null;
    if (!tr) return null;
    const out = [];
    for (const i of sel.indices) {
      const n = tr.notes[i];
      if (!n) continue;
      if (op === 'pitch-1' || op === 'pitch+1' || op === 'oct-1' || op === 'oct+1') {
        const d = op === 'pitch-1' ? -1 : op === 'pitch+1' ? 1 : op === 'oct-1' ? -12 : 12;
        const base = pendingBase(i, 'pitch', sel.track);
        const cur = (base === null) ? n.pitch_midi : base;
        out.push({ index: i, track: sel.track, action: 'pitch', value: Math.max(0, Math.min(127, cur + d)) });
      } else if (op === 'vel-' || op === 'vel+') {
        const d = op === 'vel-' ? -0.1 : 0.1;
        const base = pendingBase(i, 'velocity', sel.track);
        const cur = (base === null) ? n.velocity : base;
        out.push({ index: i, track: sel.track, action: 'velocity', value: Math.round(Math.max(0, Math.min(1, cur + d)) * 100) / 100 });
      } else if (op === 'delete') {
        const dup = store.pendingAnnotations.some((it) => it.ann.index === i && it.ann.action === 'delete' && (it.ann.track || 0) === (sel.track || 0));
        if (!dup) out.push({ index: i, track: sel.track, action: 'delete' });
      }
    }
    if (op === 'delete') out.sort((a, b) => b.index - a.index);   // 删除从后往前（index 不漂移）
    return out;
  }

  async function applySelectionOp(op) {
    if (op === 'close') { refreshSelBar(); selBar.hidden = true; return true; }
    if (!store.project) return false;
    if ($('ann-mode') && $('ann-mode').checked) {
      const anns = makeAnnotations(op, store.selection);
      if (!anns) { setError(t('先点选音符')); return false; }
      if (!anns.length) { toast(t('已存在相同标注（未重复挂起）')); return false; }
      const keys = new Set(anns.map((a) => (a.track || 0) + '|' + a.index + '|' + a.action));
      const kept = store.pendingAnnotations.filter((it) => !keys.has((it.ann.track || 0) + '|' + it.ann.index + '|' + it.ann.action));
      setAnnotations(kept.concat(anns.map((a) => ({ ann: a, label: ANN_LABELS[op] || op }))));
      toast(t('已挂起 ') + anns.length + t(' 条标注（') + (ANN_LABELS[op] || op) + t('），随下条对话发送'));
      return true;
    }
    let commands = null, label = '';
    const count = (store.selection && store.selection.indices) ? store.selection.indices.length : 0;
    if (op === 'delete') {
      commands = selCommands((t, i) => ({ op: 'remove', track: t, index: i }));
      commands = commands ? commands.slice().sort((a, b) => b.index - a.index) : null;  // 降序删，索引不漂移
      label = t('删除选中音');
    } else if (op === 'pitch-1') { commands = selCommands((t, i) => ({ op: 'set_pitch', track: t, index: i, value: '@pitch-1' })); label = t('-1 半音');
    } else if (op === 'pitch+1') { commands = selCommands((t, i) => ({ op: 'set_pitch', track: t, index: i, value: '@pitch+1' })); label = t('+1 半音');
    } else if (op === 'oct-1') { commands = selCommands((t, i) => ({ op: 'set_pitch', track: t, index: i, value: '@pitch-12' })); label = t('-12 半音');
    } else if (op === 'oct+1') { commands = selCommands((t, i) => ({ op: 'set_pitch', track: t, index: i, value: '@pitch+12' })); label = t('+12 半音');
    } else if (op === 'vel-') { commands = selCommands((t, i) => ({ op: 'set_velocity', track: t, index: i, value: '@vel-0.1' })); label = t('力度 -0.1');
    } else if (op === 'vel+') { commands = selCommands((t, i) => ({ op: 'set_velocity', track: t, index: i, value: '@vel+0.1' })); label = t('力度 +0.1');
    }
    if (!commands) return false;
    const tr = store.score ? store.score.tracks[commands[0].track] : null;
    if (!tr) return false;
    commands.forEach((c) => {
      const n = tr.notes[c.index];
      if (!n) return;
      const v = String(c.value || '');
      if (v.startsWith('@pitch')) {
        c.value = Math.max(0, Math.min(127, n.pitch_midi + parseInt(v.slice(6), 10)));
      } else if (v.startsWith('@vel')) {
        c.value = Math.round(Math.max(0, Math.min(1, n.velocity + parseFloat(v.slice(4)))) * 100) / 100;
      }
    });
    try {
      const r = await api.postBatch(store.project, label, commands, t('标注：') + label);
      if (r.applied) {
        if (op === 'delete') {
          notifyOk(t('已删除 ') + count + t(' 个音符'), { action: { label: t('撤销'), onClick: () => api.undo(store.project) } });
        } else {
          toast(t('已执行 ') + label + ' ' + refTag(r));
        }
        return true;
      } else {
        setError(t('被拒：') + (r.errors || []).join('；'));
        return false;
      }
    } catch (err) { setError(err.message); return false; }
  }

  if ($('btn-fav-now')) $('btn-fav-now').addEventListener('click', () => doFavorite());

  selBar.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-op]');
    if (!btn) return;
    await applySelectionOp(btn.dataset.op);
  });

  /* M-V3：待发送标注队列（输入框上方） */
  function refreshAnnQueue() {
    const wrap = $('ann-queue');
    const list = $('ann-queue-list');
    const q = store.pendingAnnotations;
    if (!q.length) { wrap.hidden = true; list.innerHTML = ''; return; }
    wrap.hidden = false;
    const counts = {};
    for (const it of q) counts[it.label] = (counts[it.label] || 0) + 1;
    list.innerHTML = '';
    for (const [label, n] of Object.entries(counts)) {
      const chip = document.createElement('span');
      chip.className = 'ann-chip';
      chip.textContent = label + ' ×' + n;
      list.appendChild(chip);
    }
  }
  bus.on('annotations', refreshAnnQueue);
  bus.on('state', refreshAnnQueue);
  $('btn-ann-clear').addEventListener('click', () => { clearAnnotations(); toast(t('已清空待发送标注')); });

  /* v0.2 批D（P6）：对象引用队列（拖入对话栏）——chips 渲染（单个 ✕ / 整行清空）+ 选区拖柄 */
  function refLabel(r) {
    const sc = store.score;
    try {
      if (r.kind === 'track') {
        const tr = sc && sc.tracks[r.track];
        return '🎵 ' + (tr ? (tr.name || ('track ' + r.track)) : ('track[' + r.track + ']'));
      }
      if (r.kind === 'notes') {
        const tr = sc && sc.tracks[r.track];
        return t('♪ 音符 ×') + ((r.indices || []).length) + (tr ? (' @' + (tr.name || ('track ' + r.track))) : '');
      }
      if (r.kind === 'fx') {
        let host = '？';
        let fx = null;
        if (r.scope === 'track' && sc && sc.tracks[r.track]) {
          host = sc.tracks[r.track].name || ('track ' + r.track);
          fx = (((sc.tracks[r.track].instrument || {}).effects) || [])[r.index];
        } else if (r.scope === 'bus' && sc && (sc.buses || []).some((b) => b.name === r.ref)) {
          host = r.ref;
          fx = (((sc.buses.find((x) => x.name === r.ref) || {}).effects) || [])[r.index];
        } else if (r.scope === 'master' && sc && sc.master) {
          host = 'master';
          fx = ((sc.master.effects) || [])[r.index];
        } else if (r.scope === 'bus') {
          host = r.ref || 'bus';
        }
        return '◈ ' + ((fx && fx.type) || 'fx') + ' @' + host;
      }
    } catch (e) { /* 显示态失配不致命——发送时以后端现场解析为准 */ }
    return t('◈ 引用');
  }
  /* 挂载卡片三件（图标 / 主行 / 副行）——从当前工程态尽力解析（失配不致命；发送时以后端现场解析为准） */
  function refCardInfo(r) {
    const sc = store.score;
    try {
      if (r.kind === 'track') {
        const tr = sc && sc.tracks[r.track];
        const prog = (tr && tr.instrument && tr.instrument.program) || '';
        const n = tr && tr.notes ? tr.notes.length : null;
        return { icon: '🎵', title: (tr && tr.name) || ('track ' + r.track),
                 sub: t('轨道 track[') + r.track + ']' + (n != null ? ' · ' + n + t(' 音符') : '') + (prog ? ' · ' + prog : '') };
      }
      if (r.kind === 'notes') {
        const tr = sc && sc.tracks[r.track];
        const idx = r.indices || [];
        return { icon: '♪', title: t('音符 ×') + idx.length,
                 sub: ((tr && tr.name) || ('track ' + r.track)) + ' · track[' + r.track + ']' };
      }
      if (r.kind === 'fx') {
        let host = '？';
        let fx = null;
        if (r.scope === 'track' && sc && sc.tracks[r.track]) {
          host = sc.tracks[r.track].name || ('track ' + r.track);
          fx = (((sc.tracks[r.track].instrument || {}).effects) || [])[r.index];
        } else if (r.scope === 'bus' && sc && (sc.buses || []).some((b) => b.name === r.ref)) {
          host = r.ref;
          fx = (((sc.buses.find((x) => x.name === r.ref) || {}).effects) || [])[r.index];
        } else if (r.scope === 'master' && sc && sc.master) {
          host = 'master';
          fx = ((sc.master.effects) || [])[r.index];
        } else if (r.scope === 'bus') {
          host = r.ref || 'bus';
        }
        return { icon: '◈', title: (fx && fx.type) || 'fx', sub: t('效果器 · ') + r.scope + ' · ' + host + ' · #' + r.index };
      }
    } catch (e) { /* ignore */ }
    return { icon: '◈', title: t('引用'), sub: '' };
  }
  function refreshRefQueue() {
    const wrap = $('ref-queue');
    const list = $('ref-queue-list');
    if (!wrap || !list) return;
    const q = store.pendingRefs || [];
    if (!q.length) { wrap.hidden = true; list.innerHTML = ''; return; }
    wrap.hidden = false;
    list.innerHTML = '';
    q.forEach((r, i) => {
      /* 挂载卡片（10-08 修复补充：Hermes 式反馈——拖入必须「看得见」）。
         ref-chip / ref-x class 保留（历史验收脚本选择器兼容） */
      const info = refCardInfo(r);
      const card = document.createElement('div');
      card.className = 'ref-chip ref-card';
      const ico = document.createElement('span');
      ico.className = 'ref-ico';
      ico.textContent = info.icon;
      const main = document.createElement('div');
      main.className = 'ref-main';
      const ttl = document.createElement('div');
      ttl.className = 'ref-title';
      ttl.textContent = info.title;
      const sub = document.createElement('div');
      sub.className = 'ref-sub';
      sub.textContent = info.sub;
      main.appendChild(ttl); main.appendChild(sub);
      const x = document.createElement('span');
      x.className = 'ref-x';
      x.textContent = '✕';
      x.title = t('移除该引用');
      x.addEventListener('click', () => { const arr = store.pendingRefs.slice(); arr.splice(i, 1); setRefs(arr); });
      card.appendChild(ico); card.appendChild(main); card.appendChild(x);
      list.appendChild(card);
    });
  }
  bus.on('refs', refreshRefQueue);
  bus.on('state', refreshRefQueue);
  $('btn-ref-clear').addEventListener('click', () => { clearRefs(); toast(t('已清空对象引用')); });
  const refDragBtn = $('ref-drag');
  if (refDragBtn) {
    refDragBtn.addEventListener('dragstart', (e) => {
      const sel = store.selection;
      if (!sel || !sel.indices.length) { e.preventDefault(); return; }
      try {
        e.dataTransfer.setData('application/x-tsov-ref', JSON.stringify({ kind: 'notes', track: sel.track, indices: sel.indices.slice(0, 24) }));
        e.dataTransfer.effectAllowed = 'copy';
      } catch (err) { /* ignore */ }
    });
  }

  /* U0-5：吸附控件统一归工具条 #tl-snap + #tl-grid；U0-8：报错栏悬停保活与点击复制 */
  const errEl = $('status-error');
  if (errEl) {
    errEl.addEventListener('mouseenter', () => { errHover = true; clearTimeout(errTimer); });
    errEl.addEventListener('mouseleave', () => { errHover = false; scheduleErrorClear(); });
    errEl.addEventListener('click', () => {
      const txt = errEl.textContent;
      if (!txt) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(() => showToast(t('已复制错误信息'))).catch(() => {});
      }
    });
  }

  /* UI 批A：速度 / 拍号（命令层 set_tempo；只在此处编辑——段轨与顶栏不重复） */
  /* M-V8 小修包（Q47）：改速度默认「跟速重排」——同事务追加 scale_time（全谱时间等比缩放）；复选可关（记忆） */
  const rescaleChk = $('tempo-rescale');
  try {
    const saved = localStorage.getItem('tsov.tempoRescale');
    if (saved !== null) rescaleChk.checked = (saved === '1');
  } catch (e) { /* localStorage 不可用：保持默认勾选 */ }
  rescaleChk.addEventListener('change', () => {
    try { localStorage.setItem('tsov.tempoRescale', rescaleChk.checked ? '1' : '0'); } catch (e) { /* ignore */ }
    toast(rescaleChk.checked ? t('改速度 = 跟速重排（音符随动）') : t('改速度 = 仅改谱面（音符不动）'));
  });

  async function postTempo(cmds, label) {
    if (!store.project) { setError(t('先打开一个工程')); return; }
    try {
      const r = await api.postBatch(store.project, label, cmds, t('参数：') + label);
      if (r.applied) toast(t('已更新 ') + label + ' ' + refTag(r));
      else setError(t('被拒：') + (r.errors || []).join('；'));
    } catch (e) { setError(e.message); }
  }
  const tempoIn = $('tempo-input');
  const sigIn = $('sig-input');
  function syncMetro() {
    const sc = store.score;
    tempoIn.value = sc ? String(Math.round(sc.tempo * 10) / 10) : '';
    sigIn.value = sc ? (sc.time_signature || '4/4') : '';
  }
  tempoIn.addEventListener('change', () => {
    const bpm = Number(tempoIn.value);
    if (!bpm || bpm < 20 || bpm > 400) { syncMetro(); return; }
    const old = store.score ? Number(store.score.tempo) : null;
    if (store.score && Math.abs(bpm - old) < 1e-6) return;
    if (rescaleChk.checked && old && Math.abs(bpm - old) > 1e-9) {
      /* 单命令原子：set_tempo_remap（BPM + 缩放同生共死） */
      const nNotes = (store.score.tracks || []).reduce((a, tr) => a + ((tr.notes || []).length), 0);
      const label = t('速度 ♩=') + bpm + t(' · 跟速重排') + (nNotes ? '（' + nNotes + t(' 音）') : '');
      postTempo([{ op: 'set_tempo_remap', track: 0, value: { tempo: bpm } }], label);
    } else {
      postTempo([{ op: 'set_tempo', track: 0, value: { tempo: bpm } }], t('速度 ♩=') + bpm);
    }
  });
  tempoIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { tempoIn.blur(); } });
  sigIn.addEventListener('change', () => {
    const v = (sigIn.value || '').trim();
    const cur = (store.score && store.score.time_signature) || '4/4';
    if (!v || v === cur) return;
    postTempo([{ op: 'set_tempo', track: 0, value: { time_signature: v } }], t('拍号 ') + v);
  });
  sigIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { sigIn.blur(); } });
  bus.on('state', syncMetro);
  syncMetro();

  bus.on('state', () => { refreshStatusBar(); refreshToolbar(); });

  /* ===== M-V8 E1：书签面板（三层树：项目 / 文件夹 / 轨道） ===== */
  function bmTime(b) {
    return b.kind === 'section'
      ? (b.start.toFixed(1) + '–' + b.end.toFixed(1) + 's')
      : (b.start.toFixed(2) + 's');
  }

  function refreshBookmarks() {
    const el = $('bm-list');
    if (!store.score) { el.className = 'muted small bm-list'; el.textContent = t('（未打开）'); return; }
    const bms = bookmarks();
    if (!bms.length) { el.className = 'muted small bm-list'; el.textContent = t('（无书签——M 建旗 / 段道拖建段）'); return; }
    el.className = 'bm-list';
    el.innerHTML = '';

    const mkItem = (i) => {
      const b = bms[i];
      const row = document.createElement('div');
      row.className = 'bm-item' + (i === store.selBookmark ? ' sel' : '');
      const pre = document.createElement('span');
      pre.className = 'bm-pre';
      pre.textContent = (b.scope === 'folder' ? '📁' : (b.scope === 'track' ? '🎵' : (b.kind === 'section' ? '▭' : '⚑')));
      const lb = document.createElement('span');
      lb.className = 'bm-label';
      lb.textContent = b.label || (b.kind === 'section' ? t('（未命名段）') : t('（未命名记号）'));
      const tm = document.createElement('span');
      tm.className = 'bm-time';
      tm.textContent = bmTime(b);
      row.appendChild(pre);
      row.appendChild(lb);
      row.appendChild(tm);
      if (b.kind === 'section') {
        const lp = document.createElement('button');
        lp.className = 'bm-loop';
        lp.textContent = '🔁';
        lp.title = t('设循环区间 = 此段');
        lp.addEventListener('click', (e) => { e.stopPropagation(); timeline.loopFromBookmark(i); });
        row.appendChild(lp);
      }
      const del = document.createElement('button');
      del.className = 'bm-x';
      del.textContent = '✕';
      del.title = t('删除书签');
      del.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (!await confirmDialog({ title: t('删除书签'), message: t('删除书签「') + (b.label || t('（未命名）')) + '」？', danger: true })) return;
        try {
          const r = await api.postBatch(store.project, t('删除书签'), [{ op: 'remove_bookmark', track: 0, index: i }], null);
          if (!r.applied) setError(t('被拒：') + (r.errors || []).join('；'));
          else { setSelBookmark(-1); toast(t('已删除书签')); }
        } catch (err) { setError(err.message); }
      });
      row.appendChild(del);
      row.title = t('单击：跳转 ｜ 双击：改名');
      row.addEventListener('click', () => { setSelBookmark(i); playback.seekTo(b.start); });
      row.addEventListener('dblclick', () => {
        const r2 = row.getBoundingClientRect();
        timeline.openRenameAt(i, r2.left + 60, r2.bottom + 4);
      });
      return row;
    };

    const addGroup = (title, idxs) => {
      if (!idxs.length) return;
      const g = document.createElement('div');
      g.className = 'bm-group';
      const h = document.createElement('div');
      h.className = 'bm-group-title';
      h.textContent = title;
      g.appendChild(h);
      for (const i of idxs) g.appendChild(mkItem(i));
      el.appendChild(g);
    };

    const projIdx = [];
    const byFolder = {};
    const byTrack = {};
    bms.forEach((b, i) => {
      if (b.scope === 'project') projIdx.push(i);
      else if (b.scope === 'folder') (byFolder[b.ref] = byFolder[b.ref] || []).push(i);
      else if (b.scope === 'track') (byTrack[b.ref] = byTrack[b.ref] || []).push(i);
    });
    addGroup(t('项目'), projIdx);
    for (const f of Object.keys(byFolder)) addGroup('📁 ' + f, byFolder[f]);
    for (const tn of Object.keys(byTrack)) addGroup('🎵 ' + tn, byTrack[tn]);
  }
  bus.on('state', refreshBookmarks);
  bus.on('markers', refreshBookmarks);
  refreshBookmarks();

  bus.on('error', showError);
  bus.on('toast', showToast);

  initStepsPanel();   // 对话产物流 C 件：右栏 tab + 步骤/历史视图

  /* U3-1：GPU DOM 播放头同步（只更新 transform，零重绘底布） */
  const phEl = $('stage-playhead');
  function syncPlayheadDom() {
    if (!phEl) return;
    if (!store.score) { phEl.hidden = true; return; }
    const stage = $('stage-body');
    const sw = stage ? stage.getBoundingClientRect().width : 0;
    const px = xOf(store.playhead || 0);
    if (!Number.isFinite(px) || px < KEYS_W || (sw > 0 && px > sw)) {
      phEl.hidden = true;
      return;
    }
    phEl.hidden = false;
    phEl.style.transform = `translate3d(${Math.round(px)}px, 0, 0)`;
    bumpPlayheadMove();
  }
  for (const topic of ['playhead', 'view', 'viewmode', 'playing', 'state']) bus.on(topic, syncPlayheadDom);

  initWarnings($('warn-card'));   // P62a（10-14）：插件静音警告卡
  syncLiveSettings();

  /* v0.2 批C 前段（R2 地基件）：拉一次参数注册表快照（前端同源的唯一来源；失败静默 → 回退内置） */
  api.meta().then((r) => { if (r && r.params) setMetaParams(r.params); }).catch(() => {});

  loadProjects(false);
}

boot();
