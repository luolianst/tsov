/* Run from repo root: node --experimental-default-type=module tests/unit/web/project_list_sync.mjs */
import assert from 'node:assert/strict';
globalThis.document = {
  documentElement: {
    dataset: { theme: 'light' },
    style: { getPropertyValue: () => '' },
  },
};

const {
  store,
  snapshot,
  setState,
  beginProjectListLoad,
  isProjectListLoadCurrent,
} = await import('../../../tsov/web/static/js/state.js');

function makeState(project, count, savedAt = 100, notesPerTrack = [count]) {
  return {
    project,
    score: {
      title: project + ' title',
      tempo: 120,
      tracks: notesPerTrack.map((trackCount, trackIndex) => ({
        name: trackIndex ? 'second piano' : 'piano',
        notes: Array.from({ length: trackCount }, (_, i) => ({
          pitch_midi: 60 + i,
          start: i,
          end: i + 0.5,
          velocity: 0.8,
        })),
      })),
    },
    history: { can_undo: count > 0, can_redo: false },
    saved_at: savedAt,
  };
}

function listed(name) {
  return store.projects.find((project) => project.name === name);
}

store.projects = [
  { name: 'A', title: 'A', tracks: 1, notes: 0, mtime: 10 },
  { name: 'B', title: 'B', tracks: 2, notes: 9, mtime: 20 },
];
store.project = 'A';

const delayedList = beginProjectListLoad();
assert.equal(setState(makeState('A', 4, 101)), true);
assert.deepEqual(
  { title: listed('A').title, tracks: listed('A').tracks, notes: listed('A').notes, mtime: listed('A').mtime },
  { title: 'A title', tracks: 1, notes: 4, mtime: 101 },
  '同轮追加 4 音后，下拉摘要应跟状态快照更新',
);
assert.deepEqual(snapshot().projectSummary, listed('A'), '只读快照应暴露当前工程的列表摘要');
assert.equal(isProjectListLoadCurrent(delayedList), false, '状态更新后，早先发出的列表响应应失效');

// 非法命令未产生 state_updated，不应改变摘要；随后追加三音、撤销、重做均复用同一路径。
assert.equal(listed('A').notes, 4, '失败命令不得改摘要');
setState(makeState('A', 7, 102));
assert.equal(listed('A').notes, 7, '追加 3 音后摘要应为 7');
setState(makeState('A', 4, 103));
assert.equal(listed('A').notes, 4, '撤销后摘要应为 4');
setState(makeState('A', 7, 104));
assert.equal(listed('A').notes, 7, '重做后摘要应为 7');
setState(makeState('A', 9, 105, [7, 2]));
assert.deepEqual({ tracks: listed('A').tracks, notes: listed('A').notes }, { tracks: 2, notes: 9 }, '加轨后轨数和音符数应同步');
setState(makeState('A', 7, 106, [7]));
assert.deepEqual({ tracks: listed('A').tracks, notes: listed('A').notes }, { tracks: 1, notes: 7 }, '删轨后轨数和音符数应同步');

const olderList = beginProjectListLoad();
const newerList = beginProjectListLoad();
assert.equal(isProjectListLoadCurrent(olderList), false, '较新的列表请求应淘汰旧请求');
assert.equal(isProjectListLoadCurrent(newerList), true);

assert.equal(setState(makeState('B', 2), { expectedProject: 'A' }), false, '迟到的其他工程状态应被忽略');
assert.equal(store.project, 'A', '迟到状态不能切走当前工程');
assert.equal(listed('A').notes, 7, '其他工程状态不能串改当前摘要');
assert.equal(listed('B').notes, 9, '其他工程摘要应保持原值');

console.log('PASS state summaries, undo/redo, stale list and cross-project guards');
