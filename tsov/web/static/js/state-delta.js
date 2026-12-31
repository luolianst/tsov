/* Immutable, version-checked patch application for opt-in state_updated SSE. */

function validKey(key) {
  return (typeof key === 'string' || (Number.isInteger(key) && key >= 0))
    && key !== '__proto__' && key !== 'prototype' && key !== 'constructor';
}

export function applyStateDelta(state, patch) {
  if (!state || !patch || state.project !== patch.project
      || state.project_version !== patch.base_version
      || typeof patch.project_version !== 'string' || !Array.isArray(patch.changes)
      || !/^\d+:\d+$/.test(patch.project_version) || !/^\d+:\d+$/.test(patch.base_version)) return null;
  const [oldTime, oldRev] = patch.base_version.split(':').map(BigInt);
  const [newTime, newRev] = patch.project_version.split(':').map(BigInt);
  if (newTime < oldTime || (newTime === oldTime && newRev <= oldRev)) return null;

  const next = { ...state };
  // GET adds live_sync outside project_state. Never replay that old status
  // over a newer live_sync event when reconstructing a score update.
  delete next.live_sync;
  const cloned = new WeakSet();
  for (const change of patch.changes) {
    if (!change || !['set', 'delete'].includes(change.op)
        || !Array.isArray(change.path) || !change.path.length
        || change.path.some((key) => !validKey(key)) || change.path[0] === 'project'
        || (change.op === 'set' && !Object.hasOwn(change, 'value'))) return null;
    let target = next;
    for (let i = 0; i < change.path.length - 1; i += 1) {
      const key = change.path[i];
      if (!Object.hasOwn(target, key)) return null;
      const current = target[key];
      if (!current || typeof current !== 'object') return null;
      if (cloned.has(current)) { target = current; continue; }
      const clone = Array.isArray(current) ? current.slice() : { ...current };
      cloned.add(clone);
      target[key] = clone;
      target = clone;
    }
    const key = change.path[change.path.length - 1];
    if (!Object.hasOwn(target, key) && change.op === 'delete') return null;
    if (Array.isArray(target)) {
      if (!Number.isInteger(key) || key >= target.length) return null;
      if (change.op === 'delete') target.splice(key, 1);
      else target[key] = change.value;
    } else if (change.op === 'delete') {
      delete target[key];
    } else {
      target[key] = change.value;
    }
  }
  if (next.project_version !== patch.project_version) return null;
  return next;
}
