/* P148：固定类别的本机目录快捷表。打开动作统一走 POST /api/locations/{project}。 */

import { api } from './api.js';
import { t } from './i18n.js';
import { store } from './state.js';

const LABELS = {
  project: '当前工程',
  exports: '导出产物',
  presets: '预设卡',
  sources: '音源库配置',
  cache: '工程缓存',
  logs: '启动日志',
};

const $ = (id) => document.getElementById(id);
let requestGeneration = 0;
let initialized = false;

function setStatus(message, kind = '') {
  const status = $('set-locations-status');
  if (!status) return;
  status.textContent = message;
  status.className = 'set-hint' + (kind ? (' ' + kind) : '');
}

async function copyPath(path) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    await navigator.clipboard.writeText(path);
    return;
  }
  const field = document.createElement('textarea');
  field.value = path;
  field.setAttribute('readonly', '');
  field.style.position = 'fixed';
  field.style.opacity = '0';
  document.body.appendChild(field);
  field.select();
  const copied = document.execCommand('copy');
  field.remove();
  if (!copied) throw new Error(t('复制失败，请手动选择路径。'));
}

function renderRows(project, rows) {
  const host = $('set-locations-list');
  if (!host) return;
  host.replaceChildren();
  store.locations = (rows || []).map(({ category, openable, exists, reason }) =>
    ({ category, openable, exists, reason }));
  for (const location of rows || []) {
    const row = document.createElement('div');
    row.className = 'set-location-row';

    const label = document.createElement('span');
    label.className = 'set-location-label';
    label.textContent = t(LABELS[location.category] || location.label || location.category);

    const path = document.createElement('code');
    path.className = 'set-location-path';
    path.textContent = String(location.path || '');
    path.title = path.textContent;

    const open = document.createElement('button');
    open.type = 'button';
    open.textContent = location.reason === 'outside_project' ? t('拒绝')
      : (location.openable ? t('打开') : t('缺失'));
    open.disabled = !location.openable;
    open.title = location.reason === 'outside_project' ? t('路径超出工程目录，已禁用。')
      : (location.openable ? t('在资源管理器中打开') : t('目录尚未创建'));
    open.addEventListener('click', async () => {
      if (project !== store.project) return refreshLocationShortcuts();
      open.disabled = true;
      try {
        await api.openLocation(project, location.category);
        setStatus(t('已打开目录') + '：' + label.textContent, 'ok');
      } catch (error) {
        setStatus(t('打开失败') + '：' + (error?.message || error), 'bad');
      } finally {
        open.disabled = !location.openable;
      }
    });

    const copy = document.createElement('button');
    copy.type = 'button';
    copy.textContent = t('复制');
    copy.title = t('复制路径');
    copy.addEventListener('click', async () => {
      if (project !== store.project) return refreshLocationShortcuts();
      try {
        await copyPath(path.textContent);
        setStatus(t('路径已复制') + '：' + label.textContent, 'ok');
      } catch (error) {
        setStatus(t('复制失败') + '：' + (error?.message || error), 'bad');
      }
    });

    row.append(label, path, open, copy);
    host.appendChild(row);
  }
}

export async function refreshLocationShortcuts() {
  const generation = ++requestGeneration;
  const project = String(store.project || '');
  const host = $('set-locations-list');
  if (!host) return;
  host.replaceChildren();
  if (!project) {
    setStatus(t('请先打开一个工程。'), 'bad');
    return;
  }
  setStatus(t('正在读取目录…'));
  try {
    const result = await api.locations(project);
    if (generation !== requestGeneration || project !== String(store.project || '')) return;
    renderRows(project, result.locations || []);
    setStatus(t('路径仅对运行 TSOV 的本机显示。'));
  } catch (error) {
    if (generation !== requestGeneration) return;
    setStatus(error?.message || String(error), 'bad');
  }
}

export function initLocationShortcuts() {
  if (initialized) return;
  initialized = true;
  const refresh = $('set-locations-refresh');
  if (refresh) refresh.addEventListener('click', refreshLocationShortcuts);

  /* 菜单按钮已由 main.js 展开设置面板；此监听只负责刷新路径表。 */
  for (const id of ['btn-menu-set', 'mi-settings']) {
    const trigger = $(id);
    if (trigger) trigger.addEventListener('click', () => { void refreshLocationShortcuts(); });
  }
}
