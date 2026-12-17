/* keymap.js —— UI v2.1 全局键位中枢（唯一 document keydown 分发器 + ? 速查表生成 + window.__tsovKeys） */
import { t } from '../i18n.js';

const actions = [];
const byId = new Map();
let bound = false;
let hooks = {
  getContext: () => ({ hasProject: false, viewMode: 'lanes', selCount: 0, hasPartSel: false, modalOpen: false }),
  isDialogOpen: () => false,
  onAltDown: () => false,
  onToggleKeys: () => false,
};

function isEditableTarget(tgt) {
  if (!tgt) return false;
  const tag = String(tgt.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!tgt.isContentEditable;
}

export function normalizeCombo(e) {
  const parts = [];
  if (e.ctrlKey || e.metaKey) parts.push('Ctrl');
  if (e.altKey) parts.push('Alt');
  const k0 = String(e.key || '');
  const literalShift = (k0 === '?' || k0 === '+' || k0 === '_');
  if (e.shiftKey && !literalShift) parts.push('Shift');

  let key = k0;
  if (k0 === ' ') key = 'Space';
  else if (k0.length === 1 && /[a-z]/.test(k0)) key = k0.toUpperCase();
  parts.push(key);
  return parts.join('+');
}

function ctxMatches(act, ctx) {
  if (typeof act.when === 'function' && !act.when(ctx)) return false;
  const c = act.ctx || 'global';
  if (c === 'global') return true;
  if (c === 'dialog') return !!ctx.modalOpen;
  if (c === 'project') return !!ctx.hasProject;
  if (c === 'lanes') return !!ctx.hasProject && ctx.viewMode === 'lanes';
  if (c === 'single') return !!ctx.hasProject && ctx.viewMode === 'single';
  if (c === 'selection') return !!ctx.hasProject && (ctx.selCount > 0 || ctx.hasPartSel);
  return true;
}

export function clearActions() {
  actions.length = 0;
  byId.clear();
}

export function registerAction(spec) {
  if (!spec || !spec.id) throw new Error('registerAction requires spec.id');
  const keys = Array.isArray(spec.keys) ? spec.keys.slice() : (spec.keys ? [spec.keys] : []);
  const entry = {
    id: spec.id,
    keys,
    displayKeys: spec.displayKeys || keys.join(' / '),
    label: spec.label || spec.id,
    group: spec.group || t('其他'),
    ctx: spec.ctx || 'global',
    when: spec.when || null,
    allowInInput: !!spec.allowInInput,
    run: spec.run,
  };
  if (byId.has(entry.id)) {
    const idx = actions.findIndex((a) => a.id === entry.id);
    if (idx >= 0) actions[idx] = entry;
  } else {
    actions.push(entry);
  }
  byId.set(entry.id, entry);
  return entry;
}

export function listActions() {
  return actions.slice();
}

export function runAction(id, ...args) {
  const act = byId.get(id);
  if (!act || typeof act.run !== 'function') return false;
  return act.run(...args);
}

export function renderKeysDialog(bodyEl, dlgEl) {
  if (!bodyEl) return 0;
  bodyEl.innerHTML = '';
  const groups = new Map();
  for (const act of actions) {
    if (!groups.has(act.group)) groups.set(act.group, []);
    groups.get(act.group).push(act);
  }
  let n = 0;
  for (const [group, rows] of groups.entries()) {
    const h = document.createElement('div');
    h.className = 'k-group';
    h.textContent = group;
    bodyEl.appendChild(h);
    for (const act of rows) {
      const row = document.createElement('div');
      row.className = 'k-row';
      row.dataset.actionId = act.id;
      const kb = document.createElement('kbd');
      kb.textContent = act.displayKeys || '—';
      const dd = document.createElement('span');
      dd.textContent = act.label;
      row.appendChild(kb);
      row.appendChild(dd);
      bodyEl.appendChild(row);
      n += 1;
    }
  }
  if (dlgEl) dlgEl.dataset.rows = String(n);
  return n;
}

function onGlobalKeydown(e) {
  const editable = isEditableTarget(e.target);
  if (e.key === 'Alt' && !e.ctrlKey && !e.metaKey && !editable) {
    if (hooks.onAltDown && hooks.onAltDown()) e.preventDefault();
    return;
  }

  const combo = normalizeCombo(e);
  const ctx = hooks.getContext ? hooks.getContext() : {};
  const inModal = !!(hooks.isDialogOpen && hooks.isDialogOpen());

  if (editable && !(combo === 'Escape' && inModal)) return;

  for (let i = actions.length - 1; i >= 0; i--) {
    const act = actions[i];
    if (!act.keys.includes(combo)) continue;
    if (editable && !act.allowInInput) continue;
    if (!ctxMatches(act, ctx)) continue;
    if (inModal && act.id !== 'cancel' && act.ctx !== 'dialog') continue;
    e.preventDefault();
    Promise.resolve(act.run(e)).catch(() => {});
    return;
  }
}

export function initKeymap(opts = {}) {
  hooks = { ...hooks, ...opts };
  if (!bound && typeof document !== 'undefined') {
    document.addEventListener('keydown', onGlobalKeydown);
    bound = true;
  }
  if (typeof window !== 'undefined') {
    window.__tsovKeys = {
      run: runAction,
      list: listActions,
      toggle: (force) => (hooks.onToggleKeys ? hooks.onToggleKeys(force) : false),
      count: () => actions.length,
    };
  }
}
