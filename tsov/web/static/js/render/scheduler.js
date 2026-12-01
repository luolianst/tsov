/* render/scheduler.js —— UI v2.1 合帧渲染调度器（一帧至多一次重绘 + 隐藏画布零绘制 + 性能探针） */

function ensurePerf() {
  if (typeof window === 'undefined') return null;
  if (!window.__tsovPerf) {
    window.__tsovPerf = {
      baseDraws: 0,
      playheadMoves: 0,
      reset() {
        this.baseDraws = 0;
        this.playheadMoves = 0;
      },
    };
  }
  return window.__tsovPerf;
}

ensurePerf();

export function bumpBaseDraw() {
  const p = ensurePerf();
  if (p) p.baseDraws += 1;
}

export function bumpPlayheadMove() {
  const p = ensurePerf();
  if (p) p.playheadMoves += 1;
}

export function createScheduler() {
  const pending = new Map();
  let rafId = 0;
  let scheduledCount = 0;
  let executedCount = 0;

  function flushNow() {
    rafId = 0;
    const entries = Array.from(pending.entries());
    pending.clear();
    for (const [, task] of entries) {
      if (task.guardEl && task.guardEl.hidden) continue;
      executedCount += 1;
      task.fn();
    }
  }

  function invalidate(key, fn, guardEl) {
    if (guardEl && guardEl.hidden) return;
    pending.set(key, { fn, guardEl });
    scheduledCount += 1;
    if (rafId) return;
    if (typeof requestAnimationFrame === 'function') {
      rafId = requestAnimationFrame(flushNow);
    } else {
      flushNow();
    }
  }

  function stats() {
    return { scheduledCount, executedCount, pending: pending.size };
  }

  return { invalidate, flushNow, stats };
}
