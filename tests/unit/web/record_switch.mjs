/* Run from repo root: node --experimental-default-type=module tests/unit/web/record_switch.mjs */
import assert from 'node:assert/strict';
globalThis.document = { documentElement: {} };
const { api } = await import('../../../tsov/web/static/js/api.js');
const { store } = await import('../../../tsov/web/static/js/state.js');

const { finishBeforeSwitch } = await import('../../../tsov/web/static/js/dock.js');

store.project = 'B';
store.projects = [{ name: 'B', tracks: 1, notes: 7 }, { name: 'A', tracks: 1, notes: 2 }];
const calls = [];
let active = true, added = true;
api.recordStatus = async name => ({ recording: active && name === 'B' });
api.recordStop = async (name, body) => {
  calls.push(['stop', name, body]);
  return { added };
};
async function refresh() {
  calls.push('list');
  store.projects = [{ name: 'B', tracks: 2, notes: 7 }, store.projects[1]];
}
assert.equal(await finishBeforeSwitch('B', refresh), true);
assert.deepEqual(calls, [['stop', 'B', { add_track: true }], 'list']);
assert.deepEqual(store.projects.map(p => p.tracks), [2, 1]);
calls.length = 0;
active = false;
assert.equal(await finishBeforeSwitch('B', refresh), true);
assert.deepEqual(calls, []);
active = true;
added = false;
assert.equal(await finishBeforeSwitch('B', refresh), true);
assert.equal(calls.length, 1);
api.recordStop = async () => { throw new Error('stop failed'); };
assert.equal(await finishBeforeSwitch('B', refresh), false);
assert.equal(calls.length, 1);
console.log('PASS added, idle, no track, stop failed');
