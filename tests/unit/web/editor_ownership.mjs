/* node --experimental-default-type=module tests/unit/web/editor_ownership.mjs */
import assert from 'node:assert/strict';
globalThis.document = {documentElement: {}, visibilityState: 'visible'};
const {store} = await import('../../../tsov/web/static/js/state.js');
const {api} = await import('../../../tsov/web/static/js/api.js');
const {openPluginEditor, openEffectEditor} = await import('../../../tsov/web/static/js/warnings.js');
let poll;
globalThis.setInterval = fn => { poll = fn; return 1; };
globalThis.clearInterval = () => { poll = null; };
let status;
const saved = [];
api.postBatch = async () => ({applied: 1});
api.editorStatus = async () => status;
api.syncEditorState = async (project, body) => saved.push([project, body.target, body.track, body.fx_index, body.state_path]);

// The next project may reuse window and track indices. The original owner wins.
const windowA = {window_uid: 'win-0', target: 'track', track: 0, state_path: 'first.state'};
const windowB = {...windowA, state_path: 'second.state'};
store.project = 'A';
status = {open: true, mode: 'live', windows: [windowA]};
await openPluginEditor(0);
store.project = 'B';
status = {open: true, mode: 'live', windows: [windowB]};
await poll();
assert.deepEqual(saved, [['A', 'instrument', 0, 0, 'first.state']]);
status = {open: false, mode: 'live', windows: [], recent_closed: [
  {...windowB, save_attempted: true, saved_ok: false, reason: 'user'},
]};
await poll();
assert.equal(saved.length, 1);
assert.equal(poll, null);

// Offline effect close after a switch must not become an instrument save on B.
store.project = 'A';
status = {mode: 'worker', open: true};
await openEffectEditor('track', 1, 3);
store.project = 'B';
status = {mode: 'worker', open: false, state_path: 'fx.state'};
await poll();
assert.deepEqual(saved[1], ['A', 'effect', 1, 3, 'fx.state']);
assert.equal(poll, null);
// An acknowledged request can fail later. Never sync the intended save path.
status = {mode: 'worker', open: true};
await openPluginEditor(0);
status = {mode: 'worker', open: false, state_path: 'stale.state', editor_error: 'window failed'};
await poll();
assert.match(store.toast, /window failed/);
assert.equal(saved.length, 2);
assert.equal(poll, null);
console.log('PASS owner, reused window id, failed save, offline effect slot, post-ack failure');
