import assert from 'node:assert/strict';
import { applyStateDelta } from '../../../tsov/web/static/js/state-delta.js';
import { bus, connectEvents, disconnectEvents } from '../../../tsov/web/static/js/events.js';

const before = {
  project: 'A', project_version: '1900000000000000000:2',
  score: { tracks: [{ notes: [{ velocity: 0.5 }, { velocity: 0.1 }] }] },
};
const after = '1900000000000000001:1';
const patch = {
  project: 'A', base_version: before.project_version, project_version: after,
  changes: [
    { op: 'set', path: ['project_version'], value: after },
    { op: 'set', path: ['score', 'tracks', 0, 'notes', 0, 'velocity'], value: 0.75 },
    { op: 'set', path: ['score', 'tracks', 0, 'notes', 1, 'velocity'], value: 0.22 },
  ],
};
const next = applyStateDelta(before, patch);
assert.equal(applyStateDelta({ ...before, live_sync: { state: 'syncing' } }, patch).live_sync, undefined);
assert.deepEqual(next.score.tracks[0].notes.map(n => n.velocity), [0.75, 0.22]);
assert.equal(before.score.tracks[0].notes[0].velocity, 0.5);
assert.equal(applyStateDelta(next, patch), null);
assert.equal(applyStateDelta(before, { ...patch, project: 'B' }), null);
assert.equal(applyStateDelta(before, { ...patch, project_version: '1:1' }), null);
for (const path of [['__proto__', 'a'], ['project'], ['score', 'tracks', 7, 'notes']]) {
  assert.equal(applyStateDelta(before, { ...patch, changes: [...patch.changes,
    { op: 'set', path, value: 'B' }] }), null);
}
globalThis.EventSource = class extends EventTarget {
  constructor(url) { super(); this.url = url; }
  close() {}
  emit(data) { this.dispatchEvent(new MessageEvent('state_delta', { data })); }
};
const received = [], mismatches = [];
bus.on('state_updated', state => received.push(state));
bus.on('state_delta_mismatch', state => mismatches.push(state));
const first = connectEvents('A', before);
assert.match(first.url, /state_delta=1/);
first.emit(JSON.stringify(patch));
assert.deepEqual(received, [next]);
first.emit(JSON.stringify(patch));
first.emit('{');
assert.equal(mismatches.length, 2);
const second = connectEvents('B');
assert.ok(second.url.endsWith('/events'));
first.emit(JSON.stringify(patch));
assert.equal(mismatches.length, 2);
disconnectEvents();
console.log('PASS delta apply, immutable base, stale/cross-project, invalid frame, legacy client');
