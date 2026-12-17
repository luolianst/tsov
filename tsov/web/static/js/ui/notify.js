/* notify.js —— UI v2.1 统一反馈栈（toast + 动作按钮 + sticky 错误卡） */
import { t } from '../i18n.js';

const MAX_ITEMS = 3;
let stackEl = null;

function ensureStack() {
  if (stackEl && stackEl.isConnected) return stackEl;
  stackEl = document.getElementById('notify-stack');
  if (!stackEl) {
    stackEl = document.createElement('div');
    stackEl.id = 'notify-stack';
    stackEl.setAttribute('aria-live', 'polite');
    document.body.appendChild(stackEl);
  }
  return stackEl;
}

export function clearNotifies() {
  if (!stackEl) return;
  stackEl.innerHTML = '';
}

/**
 * 弹出非阻塞通知。
 * @param {string} msg
 * @param {{ level?: 'info'|'ok'|'warn'|'err', duration?: number, action?: { label: string, onClick: () => void } }} [opts]
 */
export function notify(msg, opts = {}) {
  const text = String(msg || '').trim();
  if (!text || typeof document === 'undefined') return null;
  const stack = ensureStack();
  const level = opts.level || 'info';
  const defaultMs = level === 'err' ? 0 : (level === 'warn' ? 5500 : 3600);
  const duration = (opts.duration != null) ? Number(opts.duration) : defaultMs;

  while (stack.children.length >= MAX_ITEMS) {
    stack.removeChild(stack.firstElementChild);
  }

  const card = document.createElement('div');
  card.className = 'notify-toast ' + level;
  card.dataset.level = level;

  const body = document.createElement('span');
  body.className = 'nt-msg';
  body.textContent = text;
  if (level === 'err') {
    body.title = t('点击复制错误信息');
    body.addEventListener('click', () => {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(() => {});
      }
    });
  }
  card.appendChild(body);

  let timer = 0;
  let hovered = false;
  const dismiss = () => {
    clearTimeout(timer);
    if (card.parentNode) card.parentNode.removeChild(card);
  };
  const arm = () => {
    clearTimeout(timer);
    if (duration > 0 && !hovered) timer = setTimeout(dismiss, duration);
  };

  if (opts.action && opts.action.label && typeof opts.action.onClick === 'function') {
    const act = document.createElement('button');
    act.className = 'nt-act';
    act.type = 'button';
    act.textContent = opts.action.label;
    act.addEventListener('click', (e) => {
      e.stopPropagation();
      try { opts.action.onClick(); } finally { dismiss(); }
    });
    card.appendChild(act);
  }

  const close = document.createElement('button');
  close.className = 'nt-close';
  close.type = 'button';
  close.setAttribute('aria-label', t('关闭'));
  close.textContent = '×';
  close.addEventListener('click', (e) => { e.stopPropagation(); dismiss(); });
  card.appendChild(close);

  card.addEventListener('mouseenter', () => { hovered = true; clearTimeout(timer); });
  card.addEventListener('mouseleave', () => { hovered = false; arm(); });

  stack.appendChild(card);
  arm();
  return { dismiss, el: card };
}

export const notifyInfo = (msg, opts = {}) => notify(msg, { ...opts, level: 'info' });
export const notifyOk = (msg, opts = {}) => notify(msg, { ...opts, level: 'ok' });
export const notifyWarn = (msg, opts = {}) => notify(msg, { ...opts, level: 'warn' });
export const notifyErr = (msg, opts = {}) => notify(msg, { ...opts, level: 'err', duration: opts.duration != null ? opts.duration : 0 });

if (typeof window !== 'undefined') {
  window.__tsovNotify = {
    notify,
    clear: clearNotifies,
    count: () => (stackEl ? stackEl.children.length : 0),
    messages: () => (stackEl ? Array.from(stackEl.querySelectorAll('.nt-msg')).map((e) => e.textContent) : []),
  };
}
