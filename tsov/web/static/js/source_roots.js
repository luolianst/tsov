/* source_roots.js — P152 本机 VST/SFZ/SF2 扫描目录编辑与反馈。 */
import { t } from './i18n.js';

function button(label, className, onClick) {
  const el = document.createElement('button');
  el.type = 'button';
  el.className = className;
  el.textContent = t(label);
  el.onclick = onClick;
  return el;
}

export function renderSourceRoots({
  roots = [], draftRoots = null, busy = false, lastScan = null, error = null,
  onDraftChange = () => {}, onSubmit = () => {},
} = {}) {
  let working = Array.isArray(draftRoots) ? draftRoots.slice() : roots.slice();
  const panel = document.createElement('section');
  panel.className = 'src-roots';
  panel.dataset.testid = 'source-roots';
  panel.dataset.scanning = busy ? 'true' : 'false';

  const heading = document.createElement('div');
  heading.className = 'src-roots-heading';
  const title = document.createElement('b');
  title.textContent = t('扫描目录');
  const count = document.createElement('span');
  count.className = 'src-roots-count';
  count.textContent = t('{count} 个', { count: working.filter((x) => String(x || '').trim()).length });
  heading.appendChild(title);
  heading.appendChild(count);

  const note = document.createElement('div');
  note.className = 'src-roots-note';
  note.textContent = t('可填写本机 VST3 / SFZ / SF2 文件夹；目录变更会保存到本机 sources.json。');

  const rows = document.createElement('div');
  rows.className = 'src-roots-list';
  rows.dataset.testid = 'source-root-list';

  function readRows() {
    return Array.from(rows.querySelectorAll('input[data-source-root]')).map((input) => input.value);
  }

  function publish(next, redraw = true) {
    working = next;
    onDraftChange(working.slice());
    count.textContent = t('{count} 个', { count: working.filter((x) => String(x || '').trim()).length });
    if (redraw) renderRows();
  }

  function renderRows() {
    rows.replaceChildren();
    if (!working.length) {
      const empty = document.createElement('div');
      empty.className = 'src-roots-empty';
      empty.textContent = t('当前没有扫描目录；可以添加目录，也可以保存空列表。');
      rows.appendChild(empty);
      return;
    }
    working.forEach((root, index) => {
      const row = document.createElement('div');
      row.className = 'src-root-row';
      const input = document.createElement('input');
      input.type = 'text';
      input.value = String(root || '');
      input.placeholder = t('例如：D:/SoundFonts');
      input.setAttribute('aria-label', t('扫描目录路径 {index}', { index: index + 1 }));
      input.dataset.sourceRoot = 'true';
      input.dataset.testid = 'source-root';
      input.autocomplete = 'off';
      input.spellcheck = false;
      input.disabled = busy;
      input.addEventListener('input', () => publish(readRows(), false));
      const remove = button('移除', 'src-root-remove', () => {
        const next = readRows();
        next.splice(index, 1);
        publish(next);
      });
      remove.dataset.testid = 'source-root-remove';
      remove.disabled = busy;
      row.appendChild(input);
      row.appendChild(remove);
      rows.appendChild(row);
    });
  }

  renderRows();

  const actions = document.createElement('div');
  actions.className = 'src-roots-actions';
  const add = button('添加目录', 'src-root-add', () => publish([...readRows(), '']));
  add.dataset.testid = 'source-root-add';
  add.disabled = busy;
  const save = button(busy ? '扫描中…' : '保存目录并扫描', 'src-root-submit', () => {
    onSubmit(readRows().map((x) => String(x || '').trim()).filter(Boolean));
  });
  save.dataset.testid = 'source-root-submit';
  save.disabled = busy;
  actions.appendChild(add);
  actions.appendChild(save);

  panel.appendChild(heading);
  panel.appendChild(note);
  panel.appendChild(rows);
  panel.appendChild(actions);

  if (error) {
    const err = document.createElement('div');
    err.className = 'src-roots-error';
    err.textContent = t('扫描失败：') + error;
    panel.appendChild(err);
  }
  if (lastScan) {
    const report = document.createElement('div');
    report.className = 'src-scan-report';
    report.dataset.testid = 'source-scan-report';
    report.textContent = t('最近扫描：新增 {added} · 更新 {updated} · 缺失 {missing} · 总计 {total}', {
      added: Number(lastScan.added) || 0,
      updated: Number(lastScan.updated) || 0,
      missing: Number(lastScan.missing) || 0,
      total: Number(lastScan.total) || 0,
    });
    const errors = Array.isArray(lastScan.errors) ? lastScan.errors : [];
    if (errors.length) {
      const details = document.createElement('details');
      details.className = 'src-scan-errors';
      const summary = document.createElement('summary');
      summary.textContent = t('扫描问题：{count}', { count: errors.length });
      const list = document.createElement('ul');
      for (const message of errors) {
        const item = document.createElement('li');
        item.textContent = String(message);
        list.appendChild(item);
      }
      details.appendChild(summary);
      details.appendChild(list);
      panel.appendChild(details);
    }
    panel.appendChild(report);
  }
  return panel;
}
