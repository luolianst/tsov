/* Run from repo root: node --experimental-default-type=module tests/unit/web/workbench_context.mjs */
import assert from 'node:assert/strict';

globalThis.document = {
  documentElement: { dataset: { theme: 'light' }, style: { getPropertyValue: () => '' } },
};
const { store, setState, snapshot } = await import('../../../tsov/web/static/js/state.js');
const { bus } = await import('../../../tsov/web/static/js/events.js');

function state(project, revision, version) {
  return {
    project, project_rev: revision, project_version: version,
    score: { title: project, tempo: 120, tracks: [
      { name: 'keys', notes: [{ start: 0, end: 1, pitch_midi: 60 }] },
      { name: 'strings', notes: [{ start: 1, end: 2, pitch_midi: 64 }] },
    ] },
    history: { can_undo: false, can_redo: false },
  };
}

setState(state('A', 2, '100:2'));
store.focus = 0;
store.partSelection = { project: 'A', track: 1, ids: ['part-1'], primary_id: 'part-1',
  content_version: 'parts-v1', project_revision: 2, project_version: '100:2' };
const scoreBefore = JSON.stringify(store.score);
bus.dispatch('highlight_notes', { project: 'A', project_version: '99:1', track: 1, indices: [0] });
assert.deepEqual(store.selection, { track: 0, indices: [] }, '旧版本的高亮请求必须被忽略');
bus.dispatch('highlight_notes', { project: 'B', project_version: '100:2', track: 1, indices: [0] });
assert.deepEqual(store.selection, { track: 0, indices: [] }, '其他工程的高亮请求必须被忽略');
bus.dispatch('highlight_notes', { project: 'A', project_version: '100:2', track: 1, indices: [0] });
assert.deepEqual(store.selection, { track: 1, indices: [0] }, '同版本有效高亮应设置音符选区');
assert.equal(store.focus, 0, '高亮不切换编辑焦点');
assert.equal(JSON.stringify(store.score), scoreBefore, '高亮只改界面状态，不写谱');
assert.deepEqual(snapshot().partSelection.ids, ['part-1']);

setState(state('A', 3, '101:3'));
assert.equal(store.partSelection, null, '内容版本改变后清除旧片段目标');
assert.deepEqual(store.selection, { track: 0, indices: [] }, '内容版本改变后清除旧音符索引');
assert.equal(snapshot().projectVersion, '101:3');
console.log('PASS current-version highlight, stale/cross-project guard, no score write, version invalidation');
