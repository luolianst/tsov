/* api.js —— REST 封装（docs/05 §三 全部接口；模块间只经本文件访问后端） */
import { t } from './i18n.js';

import { noteUserAction } from './state.js';
import { bus } from './events.js';

async function req(path, opts) {
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    throw new Error(t('网络错误：') + (e && e.message ? e.message : e));
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    /* FastAPI 的 HTTPException 把原因放在 detail（字符串或 {message}），业务错误用 error。
       以前只看 error → 409/400 一律只剩「HTTP 4xx」，用户看不到真正原因。 */
    const detail = body.detail;
    const detailText = typeof detail === 'string'
      ? detail
      : (detail && typeof detail === 'object' ? (detail.message || JSON.stringify(detail)) : '');
    const err = new Error(body.error || detailText || ('HTTP ' + res.status));
    err.status = res.status;
    if (Array.isArray(body.warnings)) err.warnings = body.warnings;   /* P62a：结构化警告（如静音拦截） */
    throw err;
  }
  return body;
}

function post(path, data) {
  return req(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data || {}),
  });
}

export const api = {
  health: () => req('/api/health'),
  compareTracks: (project, args) => post('/api/projects/' + encodeURIComponent(project) + '/compare', args),
  meta: () => req('/api/meta'),
  locations: (project) => req('/api/locations/' + encodeURIComponent(project)),
  openLocation: (project, category) => post('/api/locations/' + encodeURIComponent(project), { category }),
  sources: (params) => {
    const qs = new URLSearchParams();
    if (params && params.q) qs.set('q', params.q);
    if (params && params.kind) qs.set('kind', params.kind);
    if (params && params.favorites) qs.set('favorites', '1');
    if (params && params.limit) qs.set('limit', String(params.limit));
    return req('/api/sources' + (qs.toString() ? '?' + qs.toString() : ''));
  },
  scanSources: (roots) => post('/api/sources/scan', { roots: roots == null ? null : roots, force: false }),
  relinkSource: (sourceId, path) => post('/api/sources/relink', { source_id: sourceId, path }),
  favoriteSource: (sourceId, on) => post('/api/sources/' + encodeURIComponent(sourceId) + '/favorite', { on: !!on }),
  recentSource: (sourceId) => post('/api/sources/' + encodeURIComponent(sourceId) + '/recent', {}),
  templates: () => req('/api/templates'),
  saveTemplate: (project, body) => post('/api/projects/' + encodeURIComponent(project) + '/template', body),
  applyTemplate: (project, name) => post('/api/projects/' + encodeURIComponent(project) + '/template/apply', { name }),
  freeze: (project, track, force) => post('/api/projects/' + encodeURIComponent(project) + '/freeze',
    { track, force: !!force }),
  freezeBatch: (project, data) => post('/api/projects/' + encodeURIComponent(project) + '/freeze/batch', data || {}),
  fastRender: (project, data) => post('/api/projects/' + encodeURIComponent(project) + '/fast-render', data),
  cancelFastRender: (project, id) => post('/api/projects/' + encodeURIComponent(project) + '/fast-render/cancel/' + encodeURIComponent(id), {}),
  fastAudio: (project, token) => '/api/projects/' + encodeURIComponent(project) + '/fast-render/audio/' + encodeURIComponent(token),
  unfreeze: (project, track) => post('/api/projects/' + encodeURIComponent(project) + '/unfreeze', { track }),
  freezeInfo: (project, track) => req('/api/projects/' + encodeURIComponent(project) + '/freeze?track=' + encodeURIComponent(track)),
  repairStaleFreeze: (project) => post('/api/projects/' + encodeURIComponent(project) + '/freeze/repair-stale', {}),
  listProjects: () => req('/api/projects'),
  createProject: (name, score) => post('/api/projects', { name, score: score || null }),
  importCandidates: () => req('/api/import-candidates'),
  importProject: (source, name) => post('/api/projects/import', { source, name: name || null }),

  getState: (name) => req('/api/projects/' + encodeURIComponent(name) + '/state'),
  audition: (name, data) => post('/api/projects/' + encodeURIComponent(name) + '/workbench/audition', data || {}),
  postBatch: (name, label, commands, commitMessage, expectedVersion) => {
    const desc = label || (t('命令层：') + (commands || []).map((c) => c.op).join(' + '));
    bus.dispatch('save_begin', { name });   /* M-V8 E6 段2：保存徽章「保存中…」 */
    return post('/api/projects/' + encodeURIComponent(name) + '/batch',
      { label: label || '', commands, commit_message: commitMessage || null, expected_version: expectedVersion }).then((r) => {
        /* 批B B1-4：实质变更才入历史与松手重渲（open_instrument_editor 等副作用 op changed:false 不触发离线渲染） */
        if (r && r.applied > 0 && r.changed !== false) {
          noteUserAction(desc);
          /* M-V7 D1：手势落盘成功 → 通知播放层「松手即听」（缓存重拼） */
          bus.dispatch('batch_applied', { name });
        }
        bus.dispatch('save_done', { name, ok: true, saved_at: (r && r.saved_at) || null });
        return r;
      }, (e) => {
        bus.dispatch('save_done', { name, ok: false });
        throw e;
      });
  },
  undo: (name) => post('/api/projects/' + encodeURIComponent(name) + '/undo'),
  redo: (name) => post('/api/projects/' + encodeURIComponent(name) + '/redo'),
  rollback: (name, rev) =>
    post('/api/projects/' + encodeURIComponent(name) + '/rollback', { rev: rev || 'HEAD~1' }),
  getLog: (name) => req('/api/projects/' + encodeURIComponent(name) + '/log'),
  getSummary: (name) => req('/api/projects/' + encodeURIComponent(name) + '/summary'),
  /* P62b：插件编辑器状态（前端轮询；live 关窗后同步状态回工程） */
  editorStatus: (name) => req('/api/projects/' + encodeURIComponent(name) + '/instrument/editor-status'),
  /* S2.7 G1：编辑器关窗 state → sidecar 重载（未启动返回 not_started） */
  reloadLiveState: (name, plugin, statePath) => post('/api/projects/' + encodeURIComponent(name) + '/live/reload-state',
    { plugin, state_path: statePath }),
  /* W3：live 多窗口编辑器关窗 state → EditBatch 写回工程 + 免重启缓存失效 */
  syncEditorState: (name, body) => post('/api/projects/' + encodeURIComponent(name) + '/live/sync-editor-state', body || {}),
  liveStatus: (project) => req('/api/live/status' + (project ? '?project=' + encodeURIComponent(project) : '')),
  setLiveDeviceMode: (mode) => post('/api/live/device-mode', { mode: String(mode || 'shared') }),
  setLiveBlockSize: (blockSize) => post('/api/live/block-size', { block_size: Number(blockSize) }),
  releaseLiveDevice: () => post('/api/live/release-device', {}),
  acquireLiveDevice: () => post('/api/live/acquire-device', {}),
  liveBounce: (name, body) => post('/api/projects/' + encodeURIComponent(name) + '/live/bounce', body || {}),
  openLiveEditor: (name, body) => post('/api/projects/' + encodeURIComponent(name) + '/live/open-editor', body || {}),
  play: (name, body) => post('/api/projects/' + encodeURIComponent(name) + '/play', body || {}),
  setMetronome: (name, enabled) => post('/api/projects/' + encodeURIComponent(name) + '/metronome', { enabled: !!enabled }),
  playPause: (name) => post('/api/projects/' + encodeURIComponent(name) + '/play/pause', {}),
  seek: (name, position) => post('/api/projects/' + encodeURIComponent(name) + '/seek', { position: Number(position) || 0 }),
  /* P86j：预热实时宿主（打开工程后后台跑，第一次点宿主播不用等冷启动） */
  prewarmLive: (name) => post('/api/projects/' + encodeURIComponent(name) + '/live/prewarm', {}),
  /* B2：上次全曲预览快照（missing / fresh / stale）与共享重构接口 */
  previewSnapshotStatus: (name) => req('/api/projects/' + encodeURIComponent(name) + '/preview-snapshot/status'),
  rebuildPreviewSnapshot: (name) => post('/api/projects/' + encodeURIComponent(name) + '/preview-snapshot/rebuild', {}),
  previewSnapshotAudioUrl: (name, version) =>
    '/api/projects/' + encodeURIComponent(name) + '/preview-snapshot/audio'
    + (version ? ('?v=' + Math.round(Number(version) * 1000)) : ''),
  auditionHistory: (name, params) => {
    const qs = new URLSearchParams();
    if (params?.offset) qs.set('offset', String(params.offset));
    if (params && params.q) qs.set('q', params.q);
    if (params && params.source) qs.set('source', params.source);
    if (params && params.track != null) qs.set('track', String(params.track));
    if (params && params.limit) qs.set('limit', String(params.limit));
    return req('/api/projects/' + encodeURIComponent(name) + '/audition-history'
      + (qs.toString() ? ('?' + qs.toString()) : ''));
  },
  /* M-V8 E1：停止宿主播放（打断 sounddevice；试听/宿主共用停止按钮；release=true 时立刻释放独占设备） */
  playStop: (name, opts) => {
    const qs = new URLSearchParams();
    if (opts && opts.release) qs.set('release', '1');
    if (opts && opts.seek != null) qs.set('seek', String(opts.seek));
    const suffix = qs.toString() ? '?' + qs.toString() : '';
    return post('/api/projects/' + encodeURIComponent(name) + '/play/stop' + suffix, {});
  },
  chat: (project, message, baseRev, annotations, selection, userActions, refs, playhead, workbench) => post('/api/chat', { project, message, playhead, base_rev: baseRev || 'HEAD', annotations: annotations || null, selection: selection || null, user_actions: userActions || null, refs: refs || null, workbench: workbench || null }),
  chatStop: () => post('/api/chat/stop', {}),
  chatReset: (project) => post('/api/chat/reset', { project }),
  setTitle: (name, title) => post('/api/projects/' + encodeURIComponent(name) + '/title', { title }),
  exportProject: (name, opts) => post('/api/projects/' + encodeURIComponent(name) + '/export', opts || {}),
  favorite: (name, label) => post('/api/projects/' + encodeURIComponent(name) + '/favorite', { name: label || null }),
  renameFavorite: (name, tag, label) => post('/api/projects/' + encodeURIComponent(name) + '/favorites/rename', { tag, name: label }),
  favorites: (name) => req('/api/projects/' + encodeURIComponent(name) + '/favorites'),
  /* 批B B1-2：动作级撤销（快照日志；seq 由 agent_tool 事件给出） */
  actionUndo: (name, seq) =>
    post('/api/projects/' + encodeURIComponent(name) + '/agent-actions/' + encodeURIComponent(seq) + '/undo', {}),
  actions: (name) => req('/api/projects/' + encodeURIComponent(name) + '/agent-actions'),
  /* M-V7 D1（ADR-0018）：stem 缓存 GC（无引用即清 + 清退役 .render-cache） */
  cacheGc: (name) => post('/api/projects/' + encodeURIComponent(name) + '/cache/gc', {}),
  /* M-V7 D2/D3（ADR-0019）：快照窗口 / 留存设置 / 收藏删除 */
  getWindow: (name) => req('/api/projects/' + encodeURIComponent(name) + '/window'),
  windowJump: (name, cursor) => post('/api/projects/' + encodeURIComponent(name) + '/window/jump', { cursor }),
  deleteFavorite: (name, tag) =>
    req('/api/projects/' + encodeURIComponent(name) + '/favorites?tag=' + encodeURIComponent(tag), { method: 'DELETE' }),
  /* M-V8 E6 段3：删除工程（安全删 → .trash） */
  deleteProject: (name) => req('/api/projects/' + encodeURIComponent(name), { method: 'DELETE' }),
  getSettings: (name) => req('/api/projects/' + encodeURIComponent(name) + '/settings'),
  setSettings: (name, patch) => post('/api/projects/' + encodeURIComponent(name) + '/settings', patch),
  setGlobalSettings: (patch) => post('/api/settings', patch),
  /* E2：LLM 接入设置（WebUI 可填 key/地址/模型）+ 连通自检 */
  getLlmSettings: () => req('/api/llm/settings'),
  setLlmSettings: (patch) => post('/api/llm/settings', patch),
  testLlm: (body) => post('/api/llm/test', body || {}),
  listSessions: (project, allProjects) => {
    const q = new URLSearchParams();
    if (project) q.set('project', project);
    if (allProjects) q.set('all_projects', '1');
    const qs = q.toString();
    return req('/api/sessions' + (qs ? '?' + qs : ''));
  },
  loadSession: (project, name) => post('/api/sessions/load', { project, name }),
  renameSession: (name, title) => post('/api/sessions/rename', { name, title }),
  deleteSession: (name) => post('/api/sessions/delete', { name }),

  eventsUrl: (name) => '/api/projects/' + encodeURIComponent(name) + '/events',
  /* M-V8 E2：音频素材（导入双来源 / 波形峰值 / 原文件 URL） */
  importAudioPath: (name, path, label) =>
    post('/api/projects/' + encodeURIComponent(name) + '/audio/import', { path, name: label || null }),
  importAudioUpload: (name, file) => {
    const fd = new FormData();
    fd.append('file', file, file.name);
    fd.append('name', String(file.name || '').replace(/\.[^.]+$/, ''));   // 用原文件名（非临时名）
    return req('/api/projects/' + encodeURIComponent(name) + '/audio/import', { method: 'POST', body: fd });
  },
  /* M-V8 E5：MIDI 导入（双来源，与音频入库同模式） */
  importMidiPath: (name, path, label) =>
    post('/api/projects/' + encodeURIComponent(name) + '/midi/import', { path, name: label || null }),
  importMidiUpload: (name, file) => {
    const fd = new FormData();
    fd.append('file', file, file.name);
    fd.append('name', String(file.name || '').replace(/\.[^.]+$/, ''));
    return req('/api/projects/' + encodeURIComponent(name) + '/midi/import', { method: 'POST', body: fd });
  },
  fetchPeaks: (name, file, buckets) =>
    req('/api/projects/' + encodeURIComponent(name) + '/audio/peaks?file=' + encodeURIComponent(file) +
        '&buckets=' + (buckets || 900)),
  audioUrl: (name, file) =>
    '/api/projects/' + encodeURIComponent(name) + '/audio/file?file=' + encodeURIComponent(file),
  /* M-V8 E2 段 3：录音（设备枚举 / 起停 / 状态） */
  recordDevices: () =>
    req('/api/record/devices'),
  recordStart: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/record/start', body || {}),
  recordStop: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/record/stop', body || {}),
  recordStatus: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/record/status'),
  /* M-V8 E3 段2：处理链（哼唱快车道）——5 工具 / 链运行 / 参数配置 / 产物 */
  chainTools: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/chain/tools'),
  chainStatus: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/chain/status'),
  chainRun: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/chain/run', body || {}),
  chainConfig: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/chain/config', body || {}),
  chainCancel: (name) =>
    post('/api/projects/' + encodeURIComponent(name) + '/chain/cancel', {}),
  chainApply: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/chain/apply', body || {}),
  chainArtifactUrl: (name, file) =>
    '/api/projects/' + encodeURIComponent(name) + '/chain/artifact?file=' + encodeURIComponent(file),
  /* M-V8 E4 段1：暂存区 + 工程上下文（agents.md 双层） */
  stagingList: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/staging'),
  stagingAdopt: (name, itemId) =>
    post('/api/projects/' + encodeURIComponent(name) + '/staging/' + encodeURIComponent(itemId) + '/adopt', {}),
  stagingDiscard: (name, itemId) =>
    post('/api/projects/' + encodeURIComponent(name) + '/staging/' + encodeURIComponent(itemId) + '/discard', {}),
  stagingArtifactUrl: (name, itemId, file) =>
    '/api/projects/' + encodeURIComponent(name) + '/staging/' + encodeURIComponent(itemId) + '/artifact?file=' + encodeURIComponent(file),
  agentsGet: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/agents'),
  agentsSync: (name) =>
    post('/api/projects/' + encodeURIComponent(name) + '/agents/sync', {}),
  agentsContext: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/agents/context', body),

  /* M-V8 E4 段2：AI 调参（事实 / 建议 / 应用 / 试听 / 丢弃；与 agent 同动作路径） */
  tuneAnalyze: (name, pack) =>
    post('/api/projects/' + encodeURIComponent(name) + '/tune/analyze', { pack: pack || null }),
  tuneSuggest: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/tune/suggest', body || {}),
  tuneApply: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/tune/apply', body || {}),
  tuneDiscard: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/tune/discard', body || {}),
  tunePreview: (name, batchTs, id) =>
    post('/api/projects/' + encodeURIComponent(name) + '/tune/preview', { batch_ts: batchTs, id }),
  tuneList: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/tune/list'),
  tuneGet: (name, ts) =>
    req('/api/projects/' + encodeURIComponent(name) + '/tune/' + encodeURIComponent(ts)),
  tuneFileUrl: (name, ts, file) =>
    '/api/projects/' + encodeURIComponent(name) + '/tune/' + encodeURIComponent(ts) + '/file?file=' + encodeURIComponent(file),

  /* M-V8 E4 段3：配器（packs / generate / list / get / preview / apply / discard / file） */
  arrangePacks: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/arrange/packs'),
  arrangeGenerate: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/arrange/generate', body || {}),
  arrangeList: (name) =>
    req('/api/projects/' + encodeURIComponent(name) + '/arrange/list'),
  arrangeGet: (name, ts) =>
    req('/api/projects/' + encodeURIComponent(name) + '/arrange/' + encodeURIComponent(ts)),
  arrangePreview: (name, ts) =>
    post('/api/projects/' + encodeURIComponent(name) + '/arrange/preview', { batch_ts: ts }),
  arrangeApply: (name, body) =>
    post('/api/projects/' + encodeURIComponent(name) + '/arrange/apply', body || {}),
  arrangeDiscard: (name, ts) =>
    post('/api/projects/' + encodeURIComponent(name) + '/arrange/discard', { batch_ts: ts }),
  arrangeFileUrl: (name, ts, file) =>
    '/api/projects/' + encodeURIComponent(name) + '/arrange/' + encodeURIComponent(ts) + '/file?file=' + encodeURIComponent(file),
};
