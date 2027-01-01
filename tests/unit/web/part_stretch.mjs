import assert from 'node:assert/strict';
globalThis.document = {documentElement: {}};
const { store } = await import('../../../tsov/web/static/js/state.js');
const { api } = await import('../../../tsov/web/static/js/api.js');
globalThis.window = new EventTarget();
const parts = await import('../../../tsov/web/static/js/editor/parts_edit.js');
const clips = await import('../../../tsov/web/static/js/editor/clip_tools.js');
const part = { id: 'p', start: 8, length: 4, notes: [{start: .5, end: 1.75, pitch_midi: 60}] };
const other = { id: 'b', start: 15, length: 1, notes: [] };
const track = { kind: 'midi', parts: [part, other], notes: [] };
Object.assign(store, {score: {tempo: 120, tracks: [track]}, project: 'p', projectVersion: 'v1',
  viewMode: 'lanes', snapFrac: .5, clipTool: 'smart'});
store.view.pxPerSec = 100;
const batches = [];
api.postBatch = async (...args) => { batches.push(args); return {applied: 1}; };
function begin(zone, shiftKey = true) {
  const hit = {idx: 0, part, zone};
  const event = {clientX: 0, clientY: 0, shiftKey};
  assert.equal(clips.down(event, 0, hit), false);
  parts.beginPartDrag(0, hit, event, () => {});
}
const move = clientX => parts.updatePartDrag({clientX, clientY: 0});
begin('trim-out');
move(202);
assert.equal(parts.stretchNotes(0)[0].end, 10.625);
assert.equal(part.notes[0].end, 1.75);
window.dispatchEvent(new Event('blur'));
await parts.finishPartDrag();
assert.equal(batches.length, 0);
begin('trim-in');
move(35);
move(199);
assert.equal(parts.stretchNotes(0)[0].start, 10.25);
await parts.finishPartDrag();
assert.equal(batches.length, 1);
assert.deepEqual(batches[0][2], [{op: 'resize_part', track: 0,
  value: {part: 'p', start: 10, length: 2, mode: 'stretch'}}]);
assert.equal(batches[0][4], 'v1');
parts.beginPartDrag(0, {idx: 1, part: other, zone: 'move'}, {shiftKey: true});
assert.equal(store.partSelection.ids.length, 2);
begin('trim-out', false);
move(-100);
await parts.finishPartDrag();
assert.equal(batches[1][2][0].value.mode, 'crop');
console.log('PASS snapped stretch, preview, cancellation, one request, range selection, crop');
