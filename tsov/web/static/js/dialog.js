/* dialog.js —— UI v2.1 通用非阻塞模态弹窗（替代原生 prompt / confirm） */
import { t } from './i18n.js';

let activeResolver = null;
let activeWrap = null;

export function isDialogOpen() {
  return !!(activeWrap && activeWrap.isConnected);
}

export function closeActiveDialog() {
  if (activeResolver) activeResolver(null);
}

/**
 * 文本输入弹窗（替代 window.prompt）。确认返回 string（含空串），取消返回 null。
 */
export function askDialog(opts = {}) {
  if (typeof document === 'undefined') return Promise.resolve(null);
  if (activeResolver) activeResolver(null);

  return new Promise((resolve) => {
    const wrap = document.createElement('div');
    wrap.className = 'dlg-wrap js-modal-dlg';

    const dlg = document.createElement('div');
    dlg.className = 'dlg';
    dlg.setAttribute('role', 'dialog');
    dlg.setAttribute('aria-modal', 'true');

    const hd = document.createElement('div');
    hd.className = 'dlg-hd';
    hd.textContent = opts.title || t('输入');

    const body = document.createElement('div');
    body.className = 'dlg-body';

    if (opts.label) {
      const lbl = document.createElement('label');
      lbl.className = 'dlg-lbl';
      lbl.textContent = opts.label;
      body.appendChild(lbl);
    }

    const inp = document.createElement('input');
    inp.type = 'text';
    inp.className = 'dlg-input';
    inp.value = opts.value != null ? String(opts.value) : '';
    if (opts.placeholder) inp.placeholder = String(opts.placeholder);
    const choices = opts.choices?.map(([id, text]) => {
      const row = document.createElement('label');
      row.className = 'dlg-lbl';
      const box = document.createElement('input');
      box.type = 'checkbox';
      row.append(box, document.createTextNode(' ' + text));
      body.appendChild(row);
      return { id, box };
    });
    if (!choices) body.appendChild(inp);
    else {
      body.style.maxHeight = '55vh';
      body.style.overflowY = 'auto';
    }

    if (opts.hint) {
      const h = document.createElement('div');
      h.className = 'dlg-hint';
      h.textContent = opts.hint;
      body.appendChild(h);
    }

    const ft = document.createElement('div');
    ft.className = 'dlg-ft';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.textContent = opts.cancelText || t('取消');
    const ok = document.createElement('button');
    ok.type = 'button';
    ok.className = 'primary';
    ok.textContent = opts.confirmText || t('确定');
    ft.appendChild(cancel);
    ft.appendChild(ok);

    dlg.appendChild(hd);
    dlg.appendChild(body);
    dlg.appendChild(ft);
    wrap.appendChild(dlg);
    document.body.appendChild(wrap);

    let done = false;
    const finish = (val) => {
      if (done) return;
      done = true;
      if (activeResolver === finish) {
        activeResolver = null;
        activeWrap = null;
      }
      wrap.remove();
      resolve(val);
    };
    activeResolver = finish;
    activeWrap = wrap;

    cancel.addEventListener('click', () => finish(null));
    ok.addEventListener('click', () => finish(choices
      ? choices.filter(c => c.box.checked).map(c => c.id) : inp.value));
    wrap.addEventListener('click', (e) => { if (e.target === wrap) finish(null); });
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); finish(inp.value); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(null); }
    });

    dlg.addEventListener('keydown', (e) => {
      if (choices && e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(null); }
    });
    requestAnimationFrame(() => {
      if (choices) (choices[0]?.box || cancel).focus();
      else { inp.focus(); inp.select(); }
    });
  });
}

/**
 * 确认弹窗（替代 window.confirm）。返回 Promise<boolean>。
 */
export function confirmDialog(opts = {}) {
  if (typeof document === 'undefined') return Promise.resolve(false);
  if (activeResolver) activeResolver(false);

  return new Promise((resolve) => {
    const wrap = document.createElement('div');
    wrap.className = 'dlg-wrap js-modal-dlg';

    const dlg = document.createElement('div');
    dlg.className = 'dlg';
    dlg.setAttribute('role', 'dialog');
    dlg.setAttribute('aria-modal', 'true');

    const hd = document.createElement('div');
    hd.className = 'dlg-hd';
    hd.textContent = opts.title || t('确认');

    const body = document.createElement('div');
    body.className = 'dlg-body';
    const msg = document.createElement('div');
    msg.className = 'dlg-msg';
    msg.textContent = opts.message || '';
    body.appendChild(msg);

    const ft = document.createElement('div');
    ft.className = 'dlg-ft';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.textContent = opts.cancelText || t('取消');
    const ok = document.createElement('button');
    ok.type = 'button';
    ok.className = opts.danger ? 'primary mi-danger' : 'primary';
    ok.textContent = opts.confirmText || t('确定');
    ft.appendChild(cancel);
    ft.appendChild(ok);

    dlg.appendChild(hd);
    dlg.appendChild(body);
    dlg.appendChild(ft);
    wrap.appendChild(dlg);
    document.body.appendChild(wrap);

    let done = false;
    const finish = (val) => {
      if (done) return;
      done = true;
      if (activeResolver === finish) {
        activeResolver = null;
        activeWrap = null;
      }
      wrap.remove();
      resolve(!!val);
    };
    activeResolver = (v) => finish(v === true);
    activeWrap = wrap;

    cancel.addEventListener('click', () => finish(false));
    ok.addEventListener('click', () => finish(true));
    wrap.addEventListener('click', (e) => { if (e.target === wrap) finish(false); });
    wrap.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(false); }
    });

    requestAnimationFrame(() => ok.focus());
  });
}
