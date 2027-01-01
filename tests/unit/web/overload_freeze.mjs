/* node --experimental-default-type=module tests/unit/web/overload_freeze.mjs */
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
if (!globalThis.crypto) globalThis.crypto = webcrypto;
const ids = new Map();
const element = () => ({
  appendChild(child) { if (child.id) ids.set(child.id, child); },
  addEventListener(_, fn) { this.click = id => fn({target: {id}}); },
  set innerHTML(value) { ids.clear(); },
  pause() {}, removeAttribute() {}, load() {},
});
globalThis.document = {documentElement: {}, createElement: element,
  getElementById(id) { if (!ids.has(id)) ids.set(id, element()); return ids.get(id); }};
const {store} = await import('../../../tsov/web/static/js/state.js');
const {api} = await import('../../../tsov/web/static/js/api.js');
const {bus} = await import('../../../tsov/web/static/js/events.js');
const {initWarnings, noteLiveLoad} = await import('../../../tsov/web/static/js/warnings.js');
const root = element();
initWarnings(root);
const calls = [];
api.fastRender = async (project, body) => {
  calls.push([project, body.track, body.action, body.expected_version]);
  return {tracks: []};
};
api.getState = async () => ({});
function overload(project, program) {
  store.project = project;
  store.projectVersion = 'v1';
  store.score = {tracks: [{kind: 'audio'}, {name: 'keys', instrument: {program}, notes: [{}]}]};
  bus.dispatch('state');
  const frame = {project, overloadedTracks: [1], renderLoad: 1.4};
  noteLiveLoad(frame);
  assert(!ids.has('warn-fast-freeze'));
  noteLiveLoad(frame);
  assert(ids.has('warn-freeze-overload'));
}
overload('ordinary', 'piano');
assert(!ids.has('warn-fast-freeze'));
overload('editable', 'vst3:PianoPhysics.vst3');
assert(ids.has('warn-fast-freeze'));
store.projectVersion = 'v2';
root.click('warn-fast-freeze');
assert.deepEqual(calls, []);
bus.dispatch('state');
assert(!ids.has('warn-fast-freeze'));
overload('current', 'vst3:plugins/PianoPhysics.vst3');
root.click('warn-fast-freeze');
await new Promise(resolve => setTimeout(resolve, 0));
assert.deepEqual(calls, [['current', 1, 'freeze', 'v1']]);
assert.equal(store.fastRender.state, 'done');
