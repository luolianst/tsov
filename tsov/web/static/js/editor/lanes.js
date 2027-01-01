/* lanes.js —— 总谱预览（Cubase 逻辑，UI 修正轮2）
   每轨一条 lane：行高与左栏轨道行同步（--row-h；滚动联动由 main.js 负责）
   交互：单击选中 ｜ Ctrl/Shift 单击 = 叠加集 ｜ 双击 = 进入单轨写谱
   音频轨（E2/E6）：拖块移动 ｜ 拖缘修剪 ｜ 顶角句柄淡化 ｜ Alt+拖右缘伸缩 ｜ 剪刀/Alt 单击切分
   音符编辑在单轨视图（roll.js）；音频 clip 手势经命令层落盘（ADR-0017） */
import { t } from '../i18n.js';

import { bus } from '../events.js';
import * as clips from './clip_tools.js';
import { beginPartCreate, wasPartCreateGesture } from './parts_edit.js';
import { store, tempo, beatsPerBar, setSelection, setSelectedTracks, toggleSelectedTrack, selectTrackRange, setView, bookmarks, setSelBookmark, setError, audioClipsOf, pauseFollow, lowerBoundStart } from '../state.js';
import { pal, trackColorFor } from '../theme.js';
import { seekTo } from '../playback.js';
import { api } from '../api.js';
import { xOf, tOf } from '../geom.js';   /* v0.2 批C 前段（R2 地基件）：时间↔x 几何共享 */
import { createScheduler, bumpBaseDraw } from '../render/scheduler.js';
import { clipHitBand, beginAudioDrag, updateAudioDrag, finishAudioDrag, isDragging, dragPreviewOf, setAudioDragTarget, clearSel, drawClipBlocks } from './audio_edit.js';
import { partsOf, partPreviewFor, stretchNotes, partHitBand, beginPartDrag, updatePartDrag, isPartDragging, partSelOf, clearPartSel, drawPartBands, partStripH } from './parts_edit.js';   /* S3.3：Part 顶条手势（与单轨共用） */

const KEYS = 56;   // 左侧时间零点锚槽宽（与卷帘 KEYS_W 对齐）
const CLIP_L = 6;  // 左侧轨道色条右缘（音符/Part/音频块统一裁剪与消失线）
const FONT_UI = '11px "Microsoft YaHei UI","PingFang SC","MiSans","HarmonyOS Sans SC",system-ui,sans-serif';

let canvas, ctx, W = 0, H = 0, dpr = 1;
let onEnter = null;   // 双击回调（main.js 注入）
let onDropAudio = null;   // M-V8 E2：文件拖入回调（main.js 注入）
const sched = createScheduler();

let cachedRowH = 46;
let cachedAgentColor = '#141414';

function refreshCssMetrics() {
  if (typeof getComputedStyle === 'undefined') return;
  const st = getComputedStyle(document.documentElement);
  cachedRowH = Math.max(24, parseInt(st.getPropertyValue('--row-h'), 10) || 46);
  cachedAgentColor = st.getPropertyValue('--agent').trim() || '#141414';
}

function rowH() {
  return cachedRowH;
}

/* UI 修正轮3：纵向滚动偏移（由左栏 #tracks-scroll 驱动；卷帘自身滚轮语义不变）
   3.1：maxScrollOv = 左栏滚动上限——卷帘范围与左栏一致（滚过行区后下方留白），任何滚动位置行都逐行匹配 */
let scrollY = 0;
let maxScrollOv = 0;
/* UI 修正轮3.2：左栏真实行布局（文件夹行/折叠/行高差异 → 卷帘逐行匹配；由 main.js 收集推送）
   rowMap[trackIndex] = y（相对卷帘内容顶）｜null = 该轨不占行（折叠/隐藏） */
let rowMap = null;

/* 行布局查询：无表时回退等距假设 */
function rowHidden(ti) {
  return !!(rowMap && Object.prototype.hasOwnProperty.call(rowMap, ti) && rowMap[ti] == null);
}
function rowY(ti) {
  if (rowMap && rowMap[ti] != null) return rowMap[ti];
  return ti * rowH();
}

function resize() {
  dpr = window.devicePixelRatio || 1;
  const r = canvas.getBoundingClientRect();
  W = Math.max(10, Math.floor(r.width));
  H = Math.max(10, Math.floor(r.height));
  canvas.width = Math.floor(W * dpr);
  canvas.height = Math.floor(H * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  /* UI 修正轮3：可视高变化后校正滚动上限（3.1：上限与左栏一致，含 maxScrollOv） */
  const n = (store.score && store.score.tracks.length) || 0;
  scrollY = Math.max(0, Math.min(scrollY, Math.max(maxScrollOv, Math.max(0, n * rowH() - H))));
  store.lanesScroll = scrollY;
}

/* v0.2 批C 前段（R2 地基件）：时间↔x 几何改用共享 geom.js（行为一字不差） */
function laneAt(y) {
  const sc = store.score;
  if (!sc) return -1;
  const yy = y + scrollY;
  for (let i = 0; i < sc.tracks.length; i++) {
    if (rowHidden(i)) continue;
    const ry = rowY(i);
    if (yy >= ry && yy < ry + rowH()) return i;
    if (ry > yy) break;   /* 行按 y 递增；越过即无命中 */
  }
  return -1;
}

/* ---- M-V8 E2/E6：音频素材（多 clip：波形 / 移动 / 修剪 / 淡入淡出 / 伸缩 / 切分） ----
   手势引擎/几何/命中/落盘已抽至 js/editor/audio_edit.js（E6 段1 补：与单轨 roll 共用）。 */

/* 音频轨行内「clip 带」几何（与绘制同口径：行高内缩 ±pad） */
function audioBandOf(ti) {
  const rh = rowH();
  const pad = Math.max(3, rh * 0.10);
  return { yTop: rowY(ti) - scrollY + pad, hh: Math.max(8, rh - pad * 2 - 2) };
}

/* S3.3：Part 整轨背景带（与音符 inner 同高；header 13px 在顶部） */
function partBandOf(ti) {
  const rh = rowH();
  const pad = Math.max(3, rh * 0.10);
  return { yTop: rowY(ti) - scrollY + pad, hh: Math.max(8, rh - pad * 2 - 2) };
}

/* ---- M-V8 E1：书签小旗（轨道/文件夹层）+ 可见性（隐藏/文件夹折叠） ---- */

function trackVisible(ti) {
  if (store.hiddenTracks.has(ti)) return false;
  const tr = store.score && store.score.tracks[ti];
  return !(tr && tr.folder && store.collapsedFolders.has(tr.folder));
}

/** 命中 lane 顶缘的小旗（±9px）→ {i, b} 或 null。 */
function flagAt(offX, offY) {
  const sc = store.score;
  if (!sc) return null;
  const ti = laneAt(offY);
  if (ti < 0 || offY > rowY(ti) - scrollY + 16) return null;   /* UI 修正轮3.2：命中区随行布局 */
  const folderHost = {};
  sc.tracks.forEach((t, i) => { if (t.folder && folderHost[t.folder] === undefined) folderHost[t.folder] = i; });
  const list = [];
  bookmarks().forEach((b, i) => { if (b.scope === 'track' || b.scope === 'folder') list.push({ b, i }); });
  for (const { b, i } of list) {
    let host = -1;
    if (b.scope === 'track') host = sc.tracks.findIndex((t) => t.name === b.ref);
    else host = (folderHost[b.ref] !== undefined) ? folderHost[b.ref] : -1;
    if (host !== ti || !trackVisible(ti)) continue;
    if (Math.abs(offX - xOf(b.start)) <= 9) return { i, b };
  }
  return null;
}

let tipEl = null;

function ensureTip() {
  if (!tipEl) {
    tipEl = document.createElement('div');
    tipEl.className = 'bm-tip';
    document.body.appendChild(tipEl);
  }
  return tipEl;
}

function hideTip() { if (tipEl) tipEl.style.display = 'none'; }

export function draw() {
  if (!ctx) return;
  bumpBaseDraw();
  ctx.clearRect(0, 0, W, H);
  const p = pal();
  const sc = store.score;
  const rh = rowH();

  if (!sc || !sc.tracks.length) {
    ctx.fillStyle = p.laneLabel;
    ctx.font = FONT_UI;
    ctx.fillText(t('（无音轨）'), 12, 22);
    return;
  }

  const v = store.view;
  const beat = 60 / tempo();
  const bq = beatsPerBar();

  /* ---- 行背景 + 选中上下边界（第一遍） ---- */
  for (let ti = 0; ti < sc.tracks.length; ti++) {
    if (rowHidden(ti)) continue;   /* UI 修正轮3.2：折叠/隐藏 → 与左栏一致不占行 */
    const y0 = rowY(ti) - scrollY;   /* UI 修正轮3.2：行布局 y（文件夹行/行高差异已计入） */
    if (y0 + rh < 0) continue;
    if (y0 > H) break;
    const trkObj = sc.tracks[ti];
    const trkCol = trackColorFor(trkObj, ti);
    const selected = (store.selectedTracks && store.selectedTracks.has(ti)) || store.selection.track === ti;
    const ref = store.refs.has(ti);   /* v0.2 C2：参照层（空心线框叠加；仅总谱渲染） */
    ctx.fillStyle = ref ? p.rowBlack : p.rollBg;
    ctx.fillRect(0, y0, W, rh);
    if (selected) {
      ctx.fillStyle = trkCol;
      ctx.fillRect(CLIP_L, y0, W - CLIP_L, 1);
      ctx.fillRect(CLIP_L, y0 + rh - 1, W - CLIP_L, 1);
    }
    /* 行分隔线 */
    ctx.strokeStyle = p.beatLine;
    ctx.beginPath(); ctx.moveTo(0, y0 + rh + 0.5); ctx.lineTo(W, y0 + rh + 0.5); ctx.stroke();
  }

  /* 统一左缘裁剪（CLIP_L = 轨道色条右缘）：网格 / 音符 / Part / 音频块平滑向左滑动至色条边后裁切消失 */
  ctx.save();
  ctx.beginPath();
  ctx.rect(CLIP_L, 0, Math.max(0, W - CLIP_L), H);
  ctx.clip();

  /* ---- 竖网格（第二遍，垫在音符下） ---- */
  const t0 = Math.max(0, tOf(CLIP_L));
  const t1 = tOf(W);
  let tEnd = 0;
  for (const tr of sc.tracks) for (const n of tr.notes) if (n.end > tEnd) tEnd = n.end;
  const tMax = Math.max(t1, tEnd + 2);
  ctx.lineWidth = 1;
  let k = Math.floor(t0 / beat);
  for (; k * beat <= tMax; k++) {
    const t = k * beat;
    const x = Math.round(xOf(t)) + 0.5;
    if (x < CLIP_L) continue;
    if (x > W) break;
    if (Math.abs(k / bq - Math.round(k / bq)) < 1e-6) {
      ctx.strokeStyle = p.barLine;
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke();
    } else if (v.pxPerSec * beat > 7) {
      ctx.strokeStyle = p.beatLine;
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke();
    }
  }

  /* ---- 音符（第三遍；轨内音域自适应行高） ---- */
  const pad = Math.max(3, rh * 0.10);
  const inner = Math.max(8, rh - pad * 2 - 2);
  const nh = Math.max(3, Math.min(9, rh * 0.20));
  for (let ti = 0; ti < sc.tracks.length; ti++) {
    if (rowHidden(ti)) continue;   /* UI 修正轮3.2：折叠/隐藏 → 不占行（与左栏一致） */
    const y0 = rowY(ti) - scrollY;   /* UI 修正轮3.2：行布局 y */
    if (y0 + rh < 0) continue;
    if (y0 > H) break;
    if (!trackVisible(ti)) continue;   // M-V8 E1：隐藏/文件夹折叠 → 不画音符
    const trk = sc.tracks[ti];
    if (trk.kind === 'audio') {   /* M-V8 E2/E6：音频轨 → 多 clip 波形块（与单轨共用绘制引擎）
         拖块=移动 ｜ 拖缘=修剪 ｜ 顶角句柄=淡化 ｜ Alt+右缘=伸缩 ｜ 剪刀/Alt 单击=切分 */
      const prev = dragPreviewOf(ti);
      drawClipBlocks(ctx, {
        list: prev || audioClipsOf(trk),
        col: trackColorFor(trk, ti),
        yTop: y0 + pad,
        hh: inner,
        selIds: new Set(clips.selectedIds(ti)),
        inDrag: !!prev,
        label: (trk.name || t('素材')),
        p, v,
        xLo: CLIP_L, xHi: W,
      });
      continue;
    }
    const stretched = stretchNotes(ti);
    const notes = stretched || trk.notes;
    /* S3.3：Part 顶条（默认 Part 也显示；拖顶条=移动，拖左右缘=裁剪/延伸，Alt=复制） */
    const partPrev = partPreviewFor(ti);
    const partList = partPrev || partsOf(trk);
    if (partList.length) {
      const pb = partBandOf(ti);
      drawPartBands(ctx, {
        list: partList, col: trackColorFor(trk, ti), yTop: pb.yTop, h: partStripH(),
        bodyY: pb.yTop, bodyH: pb.hh,
        selId: (partSelOf() && partSelOf().ti === ti) ? partSelOf().id : null,
        selIds: clips.selectedIds(ti),
        inDrag: !!partPrev, p, v, xLo: CLIP_L, xHi: W,
      });
    }
    if (!notes.length) continue;
    const ref = store.refs.has(ti);   /* v0.2 C2：参照层 */
    const selected = (store.selectedTracks && store.selectedTracks.has(ti)) || store.selection.track === ti;
    const dt = (store.derived && store.derived.perTrack && store.derived.perTrack[ti]) || null;
    let lo = dt ? dt.lo : 127;
    let hi = dt ? dt.hi : 0;
    if (!dt) {
      for (const n of notes) { if (n.pitch_midi < lo) lo = n.pitch_midi; if (n.pitch_midi > hi) hi = n.pitch_midi; }
      if (hi <= lo) hi = lo + 1;
    }
    const yOfM = (m) => y0 + pad + (hi - m) / (hi - lo) * (inner - nh);
    const trkCol = trackColorFor(trk, ti);
    const baseAlpha = selected ? 0.52 : 0.40;
    const visT0 = Math.max(0, tOf(CLIP_L));
    const visT1 = tOf(W);
    const byStart = dt && !stretched ? dt.byStart : null;
    const startIdx = byStart ? lowerBoundStart(byStart, visT0 - dt.maxDur) : 0;
    const endLen = byStart ? byStart.length : notes.length;

    if (typeof Path2D !== 'undefined') {
      if (ref) {
        const refPath = new Path2D();
        for (let k = startIdx; k < endLen; k++) {
          const n = byStart ? byStart[k].n : notes[k];
          if (byStart && n.start > visT1) break;
          const x = xOf(n.start);
          const w = Math.max(2, (n.end - n.start) * v.pxPerSec);
          if (x + w < CLIP_L || x > W) continue;
          const y = yOfM(n.pitch_midi);
          refPath.rect(x + 0.5, y + 0.5, Math.max(1, w - 1), Math.max(1, nh - 1));
        }
        ctx.strokeStyle = trkCol;
        ctx.lineWidth = 1;
        ctx.globalAlpha = 0.45;
        ctx.stroke(refPath);
      } else {
        const buckets = [new Path2D(), new Path2D(), new Path2D(), new Path2D()];
        const alphas = [0.50, 0.65, 0.80, 0.94];
        const hasRR = typeof Path2D.prototype.roundRect === 'function';
        for (let k = startIdx; k < endLen; k++) {
          const n = byStart ? byStart[k].n : notes[k];
          if (byStart && n.start > visT1) break;
          const x = xOf(n.start);
          const w = Math.max(2, (n.end - n.start) * v.pxPerSec);
          if (x + w < CLIP_L || x > W) continue;
          const y = yOfM(n.pitch_midi);
          const vel = (n.velocity != null) ? Math.max(0.15, Math.min(1, Number(n.velocity))) : 0.8;
          const a = Math.max(0.45, Math.min(0.96, baseAlpha + vel * 0.46));
          const bi = a < 0.58 ? 0 : (a < 0.72 ? 1 : (a < 0.87 ? 2 : 3));
          const bp = buckets[bi];
          if (w >= 4 && hasRR) bp.roundRect(x, y, w, nh, 2);
          else bp.rect(x, y, w, nh);
        }
        ctx.fillStyle = trkCol;
        for (let bi = 0; bi < 4; bi++) {
          ctx.globalAlpha = alphas[bi];
          ctx.fill(buckets[bi]);
        }
      }
      ctx.globalAlpha = 1;
    } else {
      ctx.fillStyle = trkCol;
      ctx.strokeStyle = trkCol;
      ctx.lineWidth = 1;
      for (let k = startIdx; k < endLen; k++) {
        const n = byStart ? byStart[k].n : notes[k];
        if (byStart && n.start > visT1) break;
        const x = xOf(n.start);
        const w = Math.max(2, (n.end - n.start) * v.pxPerSec);
        if (x + w < CLIP_L || x > W) continue;
        const y = yOfM(n.pitch_midi);
        if (ref) {
          ctx.globalAlpha = 0.45;
          ctx.strokeRect(x + 0.5, y + 0.5, Math.max(1, w - 1), Math.max(1, nh - 1));
        } else {
          const vel = (n.velocity != null) ? Math.max(0.15, Math.min(1, Number(n.velocity))) : 0.8;
          ctx.globalAlpha = Math.max(0.45, Math.min(0.96, baseAlpha + vel * 0.46));
          ctx.fillRect(x, y, w, nh);
        }
      }
      ctx.globalAlpha = 1;
    }
  }

  /* ---- M-V8 E1：循环区间（整高淡色带；UI v2.1 中性石墨不抢红） ---- */
  const L = store.loop;
  if (L) {
    const xa = Math.max(CLIP_L, xOf(L.start)), xb = Math.min(W, xOf(L.end));
    if (xb > xa) {
      ctx.globalAlpha = store.loopOn ? 0.08 : 0.04;
      ctx.fillStyle = p.loopFill;
      ctx.fillRect(xa, 0, xb - xa, H);
      ctx.globalAlpha = 1;
    }
  }

  /* ---- M-V8 E1：书签小旗（轨道层三角旗 / 文件夹层方旗，挂在 lane 顶缘） ---- */
  {
    const folderHost = {};
    sc.tracks.forEach((tr, i) => { if (tr.folder && folderHost[tr.folder] === undefined) folderHost[tr.folder] = i; });
    for (const b of bookmarks()) {
      if (b.scope !== 'track' && b.scope !== 'folder') continue;   // 项目层在段道
      let host = -1;
      if (b.scope === 'track') host = sc.tracks.findIndex((t) => t.name === b.ref);
      else host = (folderHost[b.ref] !== undefined) ? folderHost[b.ref] : -1;
      if (host < 0 || rowHidden(host) || rowY(host) - scrollY > H || rowY(host) - scrollY + 16 < 0 || !trackVisible(host)) continue;
      const x = Math.round(xOf(b.start));
      if (x < CLIP_L || x > W) continue;
      const y0 = rowY(host) - scrollY;   /* UI 修正轮3.2：随行布局 */
      const isFolder = b.scope === 'folder';
      ctx.fillStyle = isFolder ? p.rulerText : trackColorFor(sc.tracks[host], host);
      ctx.fillRect(x, y0 + 2, 1, 10);
      if (isFolder) {
        ctx.fillRect(x + 1, y0 + 2, 7, 6);
      } else {
        ctx.beginPath();
        ctx.moveTo(x + 1, y0 + 2); ctx.lineTo(x + 9, y0 + 5); ctx.lineTo(x + 1, y0 + 8);
        ctx.closePath(); ctx.fill();
      }
    }
  }

  ctx.restore();   /* 结束左缘裁剪 */

  /* ---- 左侧轨道色条与紧凑状态点（第四遍：始终前景封口不遮字） ---- */
  for (let ti = 0; ti < sc.tracks.length; ti++) {
    if (rowHidden(ti)) continue;
    const y0 = rowY(ti) - scrollY;
    if (y0 + rh < 0) continue;
    if (y0 > H) break;
    const trkObj = sc.tracks[ti];
    const trkCol = trackColorFor(trkObj, ti);
    const selected = (store.selectedTracks && store.selectedTracks.has(ti)) || store.selection.track === ti;
    const ref = store.refs.has(ti);
    const touched = store.agentTracks.has(ti);
    ctx.fillStyle = p.panelBg;
    ctx.fillRect(0, y0, CLIP_L, rh);
    ctx.fillStyle = trkCol;
    ctx.fillRect(0, y0, selected ? 6 : 4, rh);
    const dotY = y0 + Math.round(rh / 2);
    let dotX = 14;
    if (trkObj.mute) {
      ctx.fillStyle = p.diffModStroke;
      ctx.fillRect(dotX, dotY - 4, 8, 8);
      dotX += 11;
    }
    if (trkObj.solo) {
      ctx.fillStyle = p.playhead;
      ctx.fillRect(dotX, dotY - 4, 8, 8);
      dotX += 11;
    }
    if (ref) {
      ctx.strokeStyle = p.laneLabel;
      ctx.lineWidth = 1;
      ctx.strokeRect(dotX + 0.5, dotY - 4.5, 7, 7);
      dotX += 11;
    }
    if (!trackVisible(ti)) {
      ctx.fillStyle = p.laneLabel;
      ctx.globalAlpha = 0.4;
      ctx.fillRect(dotX, dotY - 1, 8, 2);
      ctx.globalAlpha = 1;
    }
    if (touched) {
      ctx.fillStyle = cachedAgentColor || trkCol;
      ctx.fillRect(KEYS - 9, dotY - 3, 5, 6);
    }
  }

  /* 播放头已由 GPU DOM 层 #stage-playhead 独立渲染，底布不再重绘播放头 */
  clips.overlay(ctx);
}

export function init(el, opts) {
  canvas = el;
  onEnter = (opts && opts.onEnter) || null;
  onDropAudio = (opts && opts.onDropAudio) || null;
  ctx = canvas.getContext('2d');
  clips.init(canvas, { draw, band: partBandOf, at: laneAt, visible: i => !rowHidden(i) && trackVisible(i) });
  refreshCssMetrics();
  resize();
  new ResizeObserver(() => { refreshCssMetrics(); resize(); sched.invalidate('lanes', draw, canvas); }).observe(canvas);
  if (typeof window !== 'undefined') {
    window.addEventListener('tsov-theme', refreshCssMetrics);
    window.addEventListener('tsov-scale', () => { refreshCssMetrics(); sched.invalidate('lanes', draw, canvas); });
  }

  canvas.addEventListener('wheel', (e) => {
    e.preventDefault();
    if (store.wheelMode === 'daw') {
      if (e.ctrlKey || e.altKey) {
        const anchorT = tOf(e.offsetX);
        const f = e.deltaY < 0 ? 1.15 : 1 / 1.15;
        const px = Math.min(600, Math.max(8, store.view.pxPerSec * f));
        setView({ pxPerSec: px, scrollSec: Math.max(0, anchorT - (e.offsetX - KEYS) / px) });
      } else if (e.shiftKey) {
        const dx = e.deltaY !== 0 ? e.deltaY : e.deltaX;
        if (store.playing) pauseFollow();
        setView({ scrollSec: Math.max(0, store.view.scrollSec + dx * 0.02) });
      } else {
        const sc = typeof document !== 'undefined' ? document.getElementById('tracks-scroll') : null;
        if (sc) sc.scrollTop = Math.max(0, sc.scrollTop + e.deltaY);
        else setScrollY(scrollY + e.deltaY);
      }
      return;
    }
    if (e.ctrlKey) {
      const anchorT = tOf(e.offsetX);
      const f = e.deltaY < 0 ? 1.15 : 1 / 1.15;
      const px = Math.min(600, Math.max(8, store.view.pxPerSec * f));
      setView({ pxPerSec: px, scrollSec: Math.max(0, anchorT - (e.offsetX - KEYS) / px) });
    } else {
      if (store.playing) pauseFollow();
      setView({ scrollSec: Math.max(0, store.view.scrollSec + e.deltaY * 0.02) });
    }
  }, { passive: false });

  canvas.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    if (isDragging()) return;   // 拖动中不重入
    if (store.clipTool === 'range') { clips.down(e, -1, null); return; }
    const fl = flagAt(e.offsetX, e.offsetY);   // M-V8 E1：小旗 → 选中 + 跳转
    if (fl) { setSelBookmark(fl.i); seekTo(fl.b.start); return; }
    const ti = laneAt(e.offsetY);
    if (ti < 0) return;
    const trk = store.score && store.score.tracks[ti];
    if (!trackVisible(ti)) return;
    const band = partBandOf(ti);
    const hit = (trk.kind === 'audio' ? clipHitBand : partHitBand)(ti, e.offsetX, e.offsetY, band.yTop, band.hh);
    if (clips.down(e, ti, hit)) return;
    /* S3.3：Part 整块命中（总谱内不可编辑音符，整块都可拖） */
    if (trk && trk.kind !== 'audio' && !isPartDragging()) {
      const ph = hit;
      if (ph) {
        beginPartDrag(ti, ph, e, draw, (offY) => laneAt(offY));
        canvas.style.cursor = ph.zone === 'move' ? 'grabbing' : 'ew-resize';
        return;
      }
    }
    /* D6=A：Ctrl/Shift+空白单击管理轨道；片段上的修饰键管理 Part 选区。 */
    if (e.ctrlKey || e.metaKey) { toggleSelectedTrack(ti); return; }
    if (e.shiftKey) { selectTrackRange(ti); return; }
    if (trk && trk.kind === 'audio') {   /* M-V8 E2/E6：音频轨手势（移动/修剪/淡化/伸缩/切分） */
      if (hit) {
        beginAudioDrag(ti, hit, e, draw);
        canvas.style.cursor = 'grabbing';
        return;
      }
      clearSel();
      setSelectedTracks([ti]);
      setSelection(ti, []);
      return;
    }
    if (trk && trk.kind !== 'audio') {
      setSelectedTracks([ti]);
      setSelection(ti, []);
      clearPartSel();
      beginPartCreate(ti, e, draw, (offY) => laneAt(offY));
      return;
    }
    setSelectedTracks([ti]);
    setSelection(ti, []);
    clearPartSel();
  });

  /* M-V8 E1：小旗悬停提示 ｜ E6：音频块手势与光标反馈 */
  canvas.addEventListener('mousemove', (e) => {
    if (isPartDragging()) {   /* S3.3：Part 预览跟手 */
      updatePartDrag(e);
      canvas.style.cursor = 'grabbing';
      return;
    }
    if (isDragging()) {   /* M-V8 E6：音频手势（预览跟手，松手提交；S3 残留：可跨音频轨） */
      const t2 = laneAt(e.offsetY);
      const tr2 = (t2 >= 0 && store.score) ? store.score.tracks[t2] : null;
      setAudioDragTarget(tr2 && tr2.kind === 'audio' ? t2 : -1);
      updateAudioDrag(e);
      return;
    }
    const fl = flagAt(e.offsetX, e.offsetY);
    if (fl) {
      const tp = ensureTip();
      tp.textContent = (fl.b.scope === 'folder' ? '📁 ' : '') + (fl.b.label || t('（未命名）')) +
        ' @ ' + fl.b.start.toFixed(2) + t('s ｜ 单击跳转');
      tp.style.display = 'block';
      tp.style.left = (e.clientX + 12) + 'px';
      tp.style.top = (e.clientY + 14) + 'px';
      canvas.style.cursor = 'pointer';
      return;
    }
    hideTip();
    /* M-V8 E6：音频块命中 → 光标语义（grab 移动 / ew-resize 修剪 / col-resize 伸缩 / cell 切分） */
    const ti = laneAt(e.offsetY);
    const trk = ti >= 0 && store.score ? store.score.tracks[ti] : null;
    let cur = '';
    if (trk && trk.kind !== 'audio') {
      const pb = partBandOf(ti);
      const ph = partHitBand(ti, e.offsetX, e.offsetY, pb.yTop, pb.hh);
      if (ph) cur = ph.zone === 'move' ? 'grab' : 'ew-resize';
    }
    if (trk && trk.kind === 'audio') {
      const bd = audioBandOf(ti);
      const hit = clipHitBand(ti, e.offsetX, e.offsetY, bd.yTop, bd.hh);
      if (hit) {
        if (e.altKey && hit.zone === 'trim-out') cur = 'col-resize';
        else if (hit.zone === 'move') cur = e.altKey ? 'cell' : 'grab';
        else cur = 'ew-resize';
      }
    }
    canvas.style.cursor = ({ range: 'crosshair', scissors: 'col-resize', glue: 'pointer', eraser: 'cell' })[store.clipTool] || cur;
  });
  canvas.addEventListener('mouseleave', hideTip);

  canvas.addEventListener('dblclick', (e) => {
    if (store.clipTool !== 'smart') return;
    const ti = laneAt(e.offsetY);
    if (ti < 0) return;
    const trk = store.score && store.score.tracks[ti];
    if (trk && trk.kind === 'audio') { if (onEnter) onEnter(ti); return; }
    if (wasPartCreateGesture(ti, e)) return;
    const band = partBandOf(ti);
    const hit = partHitBand(ti, e.offsetX, e.offsetY, band.yTop, band.hh);
    if (hit) { if (onEnter) onEnter(ti, hit.part.id); return; }
  });

  canvas.addEventListener('contextmenu', (e) => {
    const ti = laneAt(e.offsetY);
    if (ti < 0) return;
    const trk = store.score && store.score.tracks[ti];
    if (!trk || !trackVisible(ti)) return;
    const band = partBandOf(ti);
    const hit = (trk.kind === 'audio' ? clipHitBand : partHitBand)(ti, e.offsetX, e.offsetY, band.yTop, band.hh);
    if (!hit) return;
    e.preventDefault();
    clips.context(e, ti, hit);
  });

  /* M-V8 E2/E6：音频手势（松手提交） + 文件拖入导入 */
  window.addEventListener('mouseup', () => { if (isDragging()) finishAudioDrag(); });
  canvas.addEventListener('dragover', (e) => { e.preventDefault(); });
  canvas.addEventListener('drop', (e) => {
    e.preventDefault();
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f && onDropAudio) {
      const ti = laneAt(e.offsetY);
      const at = Math.max(0, tOf(e.offsetX));
      onDropAudio(f, ti, at);
    }
  });

  for (const topic of ['state', 'view', 'selection', 'partselection', 'viewmode', 'playing', 'agenttracks', 'markers', 'peaks']) {
    bus.on(topic, () => sched.invalidate('lanes', draw, canvas));
  }
}

/* 修正轮2：外部（main.js 切换显隐后）主动重算尺寸 + 重绘 */
export function resizeNow() {
  if (!canvas) return;
  refreshCssMetrics();
  resize();
  sched.invalidate('lanes', draw, canvas);
}

/* UI 修正轮3：总谱纵向滚动偏移（左栏轨道面板驱动；__tsovState 快照观测用）
   3.1：maxOverride = 左栏滚动上限（含信息区）→ 卷帘范围与左栏一致，滚到底两边仍逐行匹配 */
export function setScrollY(y, maxOverride) {
  if (maxOverride != null) maxScrollOv = Math.max(0, Number(maxOverride) || 0);
  const n = (store.score && store.score.tracks.length) || 0;
  const max = Math.max(maxScrollOv, Math.max(0, n * rowH() - H));
  const v = Math.max(0, Math.min(Number(y) || 0, max));
  store.lanesScroll = v;
  if (v === scrollY) return;
  scrollY = v;
  sched.invalidate('lanes', draw, canvas);
}

/* UI 修正轮3.2：左栏真实行布局（main.js 收集推送；文件夹行/折叠/行高差异 → 两栏逐行匹配） */
export function setRowLayout(map) {
  rowMap = (map && typeof map === 'object') ? map : null;
  store.laneRows = rowMap;   /* __tsovState 快照观测用 */
  refreshCssMetrics();
  sched.invalidate('lanes', draw, canvas);
}
