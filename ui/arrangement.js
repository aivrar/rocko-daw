import { fadeCurveValue } from './worklet_dsp.js';
// Pro Tools-Class Virtualized Multi-Track Edit Timeline (Canvas2D).
// Features:
// - 5 Stacked Rulers (Bars|Beats + Loop Brace, Min:Secs, Tempo, Chords, Markers)
// - High-res Audio Waveform Regions (instant precomputed peaks -> full decoded buffer peaks)
// - Inline MIDI note previews on MIDI clips, Fade-In/Out curves, Clip Gain badges, loop notches
// - Per-track Automation curves overlaid directly on waveforms with white-bordered nodes
// - Full Pro Edit Tools: Smart, Selector (Range), Grabber (Move), Trim, Split (Razor), Pencil
// - GRID / SLIP snap modes, 1:1 vertical scroll lock with external Track Headers, strict CSP compliant.

import { studioRule } from './scope.js';
import { patternTick } from './piano_roll.js';
import { TimeMap } from './audio_engine.js';

export const TICKS_PER_BAR = 1920;
export const MAX_VIEWPORT_CANVAS_CSS = 4096;
export const RULER_HEIGHT = 90;
export const LANE_HEIGHT = 92;

export const AUTOMATION_META = {
  gain_db: { label: 'Volume (dB)', short: 'volume', min: -60, max: 12, def: 0, log: false, unit: 'dB' },
  lowpass_hz: { label: 'Lowpass Cutoff (Hz)', short: 'lowpass', min: 20, max: 20000, def: 20000, log: true, unit: 'Hz' },
  lowpass_q: { label: 'Lowpass Res (Q)', short: 'lp-q', min: 0.5, max: 18, def: 0.707, log: false, unit: 'Q' },
  highpass_hz: { label: 'Highpass Cutoff (Hz)', short: 'highpass', min: 20, max: 12000, def: 20, log: true, unit: 'Hz' },
  pan: { label: 'Stereo Pan', short: 'pan', min: -1, max: 1, def: 0, log: false, unit: '' },
  delay_wet: { label: 'Dub Delay Send', short: 'delay', min: 0, max: 1, def: 0, log: false, unit: '%' },
  reverb_wet: { label: 'Reverb Send', short: 'reverb', min: 0, max: 1, def: 0, log: false, unit: '%' },
  sidechain_depth: { label: 'Sidechain Pump', short: 'sidechain', min: 0, max: 1, def: 0, log: false, unit: '%' },
};

export function valueToNorm(param, value) {
  const m = AUTOMATION_META[param] || AUTOMATION_META.lowpass_hz;
  const clamped = Math.max(m.min, Math.min(m.max, Number(value)));
  if (m.log && m.min > 0) {
    return Math.log(clamped / m.min) / Math.log(m.max / m.min);
  }
  return (clamped - m.min) / (m.max - m.min);
}

export function normToValue(param, norm) {
  const m = AUTOMATION_META[param] || AUTOMATION_META.lowpass_hz;
  const n = Math.max(0, Math.min(1, Number(norm)));
  if (m.log && m.min > 0) {
    return Math.round(m.min * Math.pow(m.max / m.min, n) * 10) / 10;
  }
  return Math.round((m.min + (m.max - m.min) * n) * 1000) / 1000;
}

export function formatTimecode(seconds, withMs = false) {
  const safe = Math.max(0, Number(seconds) || 0);
  const total = Math.floor(safe);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const ms = Math.floor((safe - total) * 1000);
  if (withMs) {
    return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}.${String(ms).padStart(3, '0')}`;
  }
  return formatRulerTime(safe);
}

export function formatRulerTime(seconds) {
  const safe = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(safe / 3600);
  const m = Math.floor((safe % 3600) / 60);
  const s = safe % 60;
  if (h > 0) {
    return s > 0 ? `${h}h ${String(m).padStart(2, '0')}m ${String(s).padStart(2, '0')}s` : `${h}h ${String(m).padStart(2, '0')}m`;
  }
  return `${m}m ${String(s).padStart(2, '0')}s`;
}

export function formatDurationCompact(seconds) {
  const safe = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(safe / 3600);
  const m = Math.floor((safe % 3600) / 60);
  const s = safe % 60;
  if (h > 0) return m > 0 ? `${h}h ${String(m).padStart(2, '0')}m` : `${h}h 00m`;
  if (m > 0) return s > 0 ? `${m}m ${String(s).padStart(2, '0')}s` : `${m}m`;
  return `${s}s`;
}

const defaultClock = new TimeMap();

export function formatBarBeatTick(tick, clock = defaultClock) {
  const t = Math.max(0, Math.round(Number(tick) || 0));
  const bar = clock.barAtTick(t) + 1;
  const rem = t - clock.barToTick(bar - 1);
  const { ticksPerBeat } = clock.meterAtTick(t);
  const beat = Math.floor(rem / ticksPerBeat) + 1;
  const sub = rem % ticksPerBeat;
  return `${String(bar).padStart(2, '0')}| ${beat}| ${String(sub).padStart(3, '0')}`;
}

export function computeViewportCanvasSize(viewportW, viewportH, dpr = 1) {
  const safeDpr = Math.max(1, Math.min(2, Number(dpr) || 1));
  const cssW = Math.max(1, Math.min(MAX_VIEWPORT_CANVAS_CSS, Math.round(Number(viewportW) || 720)));
  const cssH = Math.max(1, Math.min(MAX_VIEWPORT_CANVAS_CSS, Math.round(Number(viewportH) || 260)));
  return {
    cssW,
    cssH,
    backingW: Math.round(cssW * safeDpr),
    backingH: Math.round(cssH * safeDpr),
    dpr: safeDpr,
  };
}

function hexToRgba(hex, alpha) {
  if (typeof hex !== 'string' || !hex.startsWith('#') || (hex.length !== 7 && hex.length !== 4)) {
    return `rgba(56, 189, 248, ${alpha})`;
  }
  const full = hex.length === 4
    ? `#${hex[1]}${hex[1]}${hex[2]}${hex[2]}${hex[3]}${hex[3]}`
    : hex;
  const r = parseInt(full.slice(1, 3), 16);
  const g = parseInt(full.slice(3, 5), 16);
  const b = parseInt(full.slice(5, 7), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

const HANDLE_RADIUS = 22;

// Median-split interval tree per track. A long clip crossing the viewport must
// survive a seek even when many shorter clips after it have already ended.
function indexIntervals(entries, lo = 0, hi = entries.length) {
  if (lo >= hi) return null;
  const mid = (lo + hi) >>> 1;
  const node = entries[mid];
  node.left = indexIntervals(entries, lo, mid);
  node.right = indexIntervals(entries, mid + 1, hi);
  node.maxEnd = Math.max(node.end, node.left?.maxEnd ?? 0, node.right?.maxEnd ?? 0);
  return node;
}

function queryIntervals(node, start, end, matches) {
  if (!node || node.maxEnd < start) return;
  queryIntervals(node.left, start, end, matches);
  if (node.start > end) return;
  if (node.end >= start) matches.push(node);
  queryIntervals(node.right, start, end, matches);
}

function sectionAt(markers, tick) {
  let lo = 0, hi = markers.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (markers[mid].tick <= tick) lo = mid + 1;
    else hi = mid;
  }
  return markers[lo - 1]?.name;
}

export class ArrangementTimeline {
  constructor(canvas, scrollEl, callbacks = {}) {
    this.canvas = canvas;
    this.scrollEl = scrollEl;
    this.spacerEl = scrollEl?.querySelector?.('.arrange-spacer') || null;
    this.minimapCanvas = callbacks.minimapCanvas || null;

    this.onSeekBar = callbacks.onSeekBar || null;
    this.onSeekTick = callbacks.onSeekTick || callbacks.onSeek || null;
    this.onScrubTick = callbacks.onScrubTick || null;
    this.onViewChange = callbacks.onViewChange || null;
    this.onSelectTrack = callbacks.onSelectTrack || null;
    this.onSelectClip = callbacks.onSelectClip || null;
    this.onOpenMidiClip = callbacks.onOpenMidiClip || null;
    this.onEditAutomation = callbacks.onEditAutomation || null;
    this.onMutateClip = callbacks.onMutateClip || null;
    this.onSplitClip = callbacks.onSplitClip || null;
    this.onSelectionChange = callbacks.onSelectionChange || null;
    this.onLoopChange = callbacks.onLoopChange || null;
    this.onAddMarker = callbacks.onAddMarker || null;
    this.onScrollVertical = callbacks.onScrollVertical || null;
    this.onCompTakeRange = callbacks.onCompTakeRange;
    this.onStretchClip = callbacks.onStretchClip;
    this.onEditTempoMeter = callbacks.onEditTempoMeter;
    this.onGroupEdit = callbacks.onGroupEdit;
    this.onSpotClip = callbacks.onSpotClip;
    this.onLaneLayout = callbacks.onLaneLayout;
    this.expandedTakes = new Set();
    this.expandedAutomation = new Set();
    this.selectedClipIds = new Set();
    this.warpView = false;
    this.followPlayhead = false;
    this.getPeaks = callbacks.getPeaks || null;

    this.tracks = [];
    this.clips = [];
    this.notes = [];
    this.audioRefs = new Map();
    this.automation = [];
    this.markers = [];
    this.tempoMap = [];
    this.meterMap = [];
    this.trackViews = new Map(); // trackId -> 'waveform' | paramName

    this.selectedTrackId = null;
    this.selectedClipId = null;
    this.activeParam = 'lowpass_hz';
    this.activeTool = 'smart'; // 'smart' | 'selector' | 'grabber' | 'trim' | 'split' | 'pencil'
    this.editMode = 'grid'; // 'grid' | 'slip'
    this.gridTicks = 480; // 1/4 note default

    this.bpm = 128;
    this.timeMap = new TimeMap(this.bpm);
    this.totalBars = 32;
    this.barWidth = 44;
    this.laneHeight = LANE_HEIGHT;
    this.rulerHeight = RULER_HEIGHT;
    // External HTML track headers sit to the left; gutterWidth = 0 keeps canvas 100% timeline!
    this.gutterWidth = callbacks.embeddedGutter ? 112 : 0;

    this.transportTick = 0;
    this.editTick = 0;
    this.scrubTick = null;
    this.isPlaying = false;
    this.selection = null; // { startTick, endTick, trackIds: Set<string> }
    this.loopRegion = null; // { startTick, endTick }

    this._hoverX = -1;
    this._hoverY = -1;
    this._hoverPlayhead = false;
    this._drag = null;
    this._clipIndex = new Map();
    this._notesByClip = new Map();
    this._laneIdxByTrack = new Map();
    this._fallbackPeaks = new WeakMap();
    this._chords = [];
    this._sections = [];
    this._markerHits = [];
    this._dirtyStatic = this._dirtyMinimap = this._dirtyOverlay = true;
    const doc = canvas?.ownerDocument || globalThis.document;
    this._staticCanvas = doc?.createElement('canvas');
    this._minimapStaticCanvas = this.minimapCanvas && doc?.createElement('canvas');
    this._scrollLeft = scrollEl?.scrollLeft || 0;
    this._scrollTop = scrollEl?.scrollTop || 0;
    this.resize();
    this._lastClick = { time: 0, clipId: null };

    this._bindInput();
    this._bindMinimap();
  }

  get selectedClipId() { return this._selectedClipId ?? null; }
  set selectedClipId(id) {
    if (id === this._selectedClipId && id != null) return;
    this._selectedClipId = id ?? null;
    this.selectedClipIds.clear();
    if (id != null) this.selectedClipIds.add(id);
  }

  selectClip(clip, toggle = false) {
    if (!toggle) this.selectedClipId = clip?.id ?? null;
    else if (clip) {
      if (this.selectedClipIds.has(clip.id)) this.selectedClipIds.delete(clip.id);
      else this.selectedClipIds.add(clip.id);
      this._selectedClipId = [...this.selectedClipIds].at(-1) ?? null;
    }
    this.onSelectClip?.(this.clips.find(c => c.id === this.selectedClipId) || null);
    this.invalidateStatic();
  }

  editSelectedClips(action, value) {
    const selected = this.clips.filter(clip => this.selectedClipIds.has(clip.id));
    if (!selected.length) return false;
    this.onGroupEdit?.(action, selected, value);
    return true;
  }

  nudge(direction) {
    const clip = this.clips.find(item => item.id === this.selectedClipId);
    const tick = clip?.start_tick ?? this.cursorTick;
    return this.editSelectedClips('move', direction * (this.editMode === 'slip' ? 1 : this.gridTicksAt(tick)));
  }

  setFollowPlayhead(enabled) { this.followPlayhead = Boolean(enabled); }
  setWarpView(enabled) { this.warpView = Boolean(enabled); this.invalidateStatic(); }
  setLaneHeight(height) {
    this.laneHeight = Math.max(64, Math.min(160, Number(height) || LANE_HEIGHT));
    this._layoutLanes();
  }
  toggleTakeLanes(trackId) {
    if (this.expandedTakes.has(trackId)) this.expandedTakes.delete(trackId);
    else this.expandedTakes.add(trackId);
    this._layoutLanes();
  }
  toggleAutomationLanes(trackId) {
    if (this.expandedAutomation.has(trackId)) this.expandedAutomation.delete(trackId);
    else this.expandedAutomation.add(trackId);
    this._layoutLanes();
  }
  _layoutLanes() {
    let top = this.rulerHeight;
    this._trackRows = this.tracks.map(track => {
      const row = { top, bottom: top + this.laneHeight, sub: [], track };
      top = row.bottom;
      if (this.expandedTakes.has(track.id)) {
        for (const clip of this.clips.filter(c => c.track_id === track.id && c.take_group_id)) {
          row.sub.push({ kind: 'take', clip, top, height: 42 });
          top += 42;
        }
      }
      if (this.expandedAutomation.has(track.id)) {
        for (const lane of this.automation.filter(a => a.track_id === track.id && a.enabled !== false)) {
          row.sub.push({ kind: 'automation', lane, top, height: 54 });
          top += 54;
        }
      }
      row.bottom = top;
      return row;
    });
    this._rowsBottom = top;
    this._syncSpacer();
    this.onLaneLayout?.(this._trackRows);
    this.invalidateStatic();
  }
  _laneTop(index) { return this._trackRows?.[index]?.top ?? this.rulerHeight + index * this.laneHeight; }
  _laneAt(y) {
    if (!this._trackRows) return Math.floor((y - this.rulerHeight) / this.laneHeight);
    return this._trackRows.findIndex(row => y >= row.top && y < row.bottom);
  }
  _visibleLanes(scrollTop, height) {
    const first = this._laneAt(scrollTop + this.rulerHeight);
    const last = this._laneAt(scrollTop + height);
    return [Math.max(0, first), last < 0 ? this.tracks.length - 1 : Math.min(this.tracks.length - 1, last)];
  }

  compTakeRange(clip, startTick, endTick) {
    const start = Math.max(clip.start_tick || 0, Math.min(startTick, endTick));
    const end = Math.min((clip.start_tick || 0) + clip.length_ticks, Math.max(startTick, endTick));
    if (end > start) this.onCompTakeRange?.(clip, start, end, { crossfade: 'equal_power' });
  }

  get cursorTick() { return this.editTick; }
  set cursorTick(tick) {
    this.editTick = Math.max(0, Math.round(Number(tick) || 0));
    this.requestDraw();
  }

  get visualTick() {
    return this.scrubTick ?? (this.isPlaying ? this.transportTick : this.editTick);
  }

  get isScrubbing() {
    return this._drag?.kind === 'scrub' || this._drag?.kind === 'minimap-scrub';
  }

  resize() {
    const width = this.scrollEl?.clientWidth || 720;
    const height = this.scrollEl?.clientHeight || 260;
    const rect = this.minimapCanvas?.getBoundingClientRect?.();
    const mw = Math.round(rect?.width || 600);
    const mh = Math.round(rect?.height || 30);
    const size = computeViewportCanvasSize(width, height, globalThis.window?.devicePixelRatio);
    const dprChanged = size.dpr !== this._size?.dpr;
    const staticLayer = dprChanged || width !== this.viewportW || height !== this.viewportH;
    const minimap = dprChanged || mw !== this._mmW || mh !== this._mmH;
    if (!staticLayer && !minimap) return;
    this._size = size;
    this.viewportW = width;
    this.viewportH = height;
    this._mmW = mw;
    this._mmH = mh;
    if (staticLayer) {
      this._syncSpacer();
      const rule = studioRule('#arrange-canvas');
      if (rule) {
        rule.width = size.cssW + 'px';
        rule.height = size.cssH + 'px';
      }
    }
    this.requestDraw({ staticLayer, minimap });
  }

  // Keep ticks equally spaced across signature changes. Zoom is expressed
  // in pixels per opening bar, subsequent bars take their actual tick width.
  get ticksPerBar() { return this.timeMap.meters[0].ticksPerBar; }
  get totalTicks() { return this.timeMap.barToTick(this.totalBars); }

  minBarWidth() {
    const avail = Math.max(1, this.viewportW - this.gutterWidth - 16);
    return Math.max(0.04, Math.min(4, avail / Math.max(4, this.totalTicks / this.ticksPerBar)));
  }

  getVisibleDurationSec() {
    const avail = Math.max(1, this.viewportW - this.gutterWidth);
    const visBars = avail / Math.max(0.04, this.barWidth);
    return this.timeMap.duration(this._logicalXToTick(this._scrollLeft + this.gutterWidth), visBars * this.ticksPerBar);
  }

  _logicalWidth() {
    return Math.max(
      this.viewportW,
      Math.ceil(this._tickToLogicalX(this.totalTicks) + 48),
    );
  }

  _logicalHeight() {
    return Math.max(
      this.viewportH,
      (this._rowsBottom ?? this.rulerHeight + Math.max(1, this.tracks.length) * this.laneHeight) + 40,
    );
  }

  _syncSpacer() {
    const width = this._logicalWidth();
    const height = this._logicalHeight();
    if (this._spacerWidth === width && this._spacerHeight === height) return;
    this._spacerWidth = width;
    this._spacerHeight = height;
    const rule = this.spacerEl && studioRule('#arrange-spacer');
    if (rule) {
      rule.width = width + 'px';
      rule.height = height + 'px';
    }
  }

  _scrollTo(left) {
    const next = Math.max(0, Math.min(this._spacerWidth - this.viewportW, Math.round(left)));
    if (next === this._scrollLeft || !this.scrollEl) return;
    this._scrollLeft = next;
    this.scrollEl.scrollLeft = next;
    this.invalidateStatic();
  }

  resetViewState() {
    this.cancelDrag();
    this.transportTick = this.editTick = 0;
    this.isPlaying = false;
    this._scrollTop = this._scrollLeft = 0;
    this.invalidateStatic();
    this.selection = null;
    this.loopRegion = null;
    this.selectedClipId = null;
    this.expandedTakes.clear();
    this.expandedAutomation.clear();
    this._drag = null;
    this._lastClick = { time: 0, clipId: null };
    if (this.scrollEl) {
      this.scrollEl.scrollLeft = 0;
      this.scrollEl.scrollTop = 0;
    }
  }

  setState({ tracks, clips, notes, audioRefs, automation, markers, trackViews, selectedTrackId, selectedClipId, bpm, totalBars, loopRegion, tempoMap, meterMap, timeMap }) {
    const oldBars = this.totalBars;
    const oldClock = this.timeMap;
    const oldRows = this.tracks.length;
    const tracksChanged = tracks !== undefined && tracks !== this.tracks;
    const clipsChanged = clips !== undefined && clips !== this.clips;
    const notesChanged = notes !== undefined && notes !== this.notes;
    const markersChanged = markers !== undefined && markers !== this.markers;
    if (tracks !== undefined) this.tracks = tracks || [];
    if (clips !== undefined) this.clips = clips || [];
    if (notes !== undefined) this.notes = notes || [];
    if (audioRefs !== undefined) {
      this.audioRefs = new Map((audioRefs || []).map((r) => [r.id, r]));
    }
    if (automation !== undefined) this.automation = automation || [];
    if (markers !== undefined) this.markers = markers || [];
    if (trackViews !== undefined) this.trackViews = trackViews;
    if (selectedTrackId !== undefined) this.selectedTrackId = selectedTrackId || null;
    if (selectedClipId !== undefined) this.selectedClipId = selectedClipId || null;
    if (clipsChanged) for (const id of this.selectedClipIds) if (!this.clips.some(c => c.id === id)) this.selectedClipIds.delete(id);
    if (bpm !== undefined) this.bpm = Math.max(20, Number(bpm) || 128);
    if (totalBars !== undefined) this.totalBars = Math.max(4, Number(totalBars) || 16);
    if (loopRegion !== undefined) this.loopRegion = loopRegion;
    if (timeMap) {
      this.timeMap = timeMap;
      this.bpm = timeMap.bpm;
    } else if (bpm !== undefined || tempoMap !== undefined || meterMap !== undefined) {
      this.timeMap = new TimeMap(this.bpm, tempoMap === undefined ? this.tempoMap : tempoMap,
        meterMap === undefined ? this.meterMap : meterMap);
    }
    this.tempoMap = this.timeMap.tempoMap;
    this.meterMap = this.timeMap.meterMap;
    if (tracksChanged) this._laneIdxByTrack = new Map(this.tracks.map((tr, i) => [tr.id, i]));
    if (clipsChanged || oldClock !== this.timeMap) {
      this._clipIndex.clear();
      this.clips.forEach((clip, order) => {
        if (!clip) return;
        const start = Number(clip.start_tick) || 0;
        const end = start + (Number(clip.length_ticks) || this.ticksPerBar);
        if (!this._clipIndex.has(clip.track_id)) this._clipIndex.set(clip.track_id, []);
        this._clipIndex.get(clip.track_id).push({ clip, start, end, order });
      });
      for (const [id, entries] of this._clipIndex) {
        this._clipIndex.set(id, indexIntervals(entries.sort((a, b) => a.start - b.start)));
      }
    }
    if (notesChanged) {
      this._notesByClip.clear();
      for (const n of this.notes) {
        if (!n?.clip_id) continue;
        if (!this._notesByClip.has(n.clip_id)) this._notesByClip.set(n.clip_id, []);
        this._notesByClip.get(n.clip_id).push(n);
      }
    }
    if (markersChanged) {
      const sorted = [...this.markers].sort((a, b) => a.tick - b.tick);
      this._chords = sorted.filter(m => m.kind === 'chord');
      this._sections = sorted.filter(m => m.kind !== 'chord');
    }
    if (tracksChanged || clipsChanged || automation !== undefined) this._layoutLanes();
    if (oldBars !== this.totalBars || oldRows !== this.tracks.length || oldClock !== this.timeMap) this._syncSpacer();
    this.requestDraw({
      staticLayer: true,
      minimap: tracksChanged || clipsChanged || markersChanged || oldBars !== this.totalBars || oldClock !== this.timeMap,
    });
    // Standalone canvases without an app frame coordinator can paint on data load.
    if (!this.scrollEl && typeof requestAnimationFrame !== 'function') this.flushFrame();
  }

  _clipsInRange(trackId, start, end) {
    const matches = [];
    queryIntervals(this._clipIndex.get(trackId), start, end, matches);
    return matches.sort((a, b) => a.order - b.order);
  }

  *_visibleClips(firstLane, lastLane, start, end) {
    for (let i = firstLane; i <= lastLane; i++) {
      yield* this._clipsInRange(this.tracks[i].id, start, end);
    }
  }

  setTool(tool) {
    if (['smart', 'selector', 'grabber', 'trim', 'split', 'pencil'].includes(tool)) {
      this.activeTool = tool;
      this.invalidateStatic();
    }
  }

  setEditMode(mode) {
    this.editMode = ['slip', 'shuffle', 'spot'].includes(mode) ? mode : 'grid';
    this.requestDraw();
  }

  setGridTicks(ticks) {
    const val = Number(ticks);
    if (Number.isFinite(val) && val >= 60) {
      this.gridTicks = Math.round(val);
      this.requestDraw();
    }
  }

  gridTicksAt(tick) {
    if (this.gridTicks !== TICKS_PER_BAR) return this.gridTicks;
    const bar = this.timeMap.barAtTick(tick);
    return this.timeMap.barToTick(bar + 1) - this.timeMap.barToTick(bar);
  }

  setParam(param) {
    if (Object.hasOwn(AUTOMATION_META, param)) {
      this.activeParam = param;
      this.invalidateStatic();
    }
  }

  setZoom(pxPerBar, anchorViewX = null) {
    const prevBw = this.barWidth;
    const minBw = this.minBarWidth();
    const nextBw = Math.max(minBw, Math.min(960, Number(pxPerBar) || minBw));
    const scrollEl = this.scrollEl;
    const viewW = this.viewportW;
    const activeTick = this.visualTick;
    let anchorX = anchorViewX;
    let anchorTick = activeTick;
    if (scrollEl) {
      if (anchorX === null || !Number.isFinite(anchorX)) {
        const phViewX = this.gutterWidth + (activeTick / this.ticksPerBar) * prevBw - this._scrollLeft;
        if (phViewX >= this.gutterWidth && phViewX <= viewW) {
          anchorX = phViewX;
          anchorTick = activeTick;
        } else {
          anchorX = this.gutterWidth + (viewW - this.gutterWidth) * 0.5;
          anchorTick = this._logicalXToTick(this._scrollLeft + anchorX);
        }
      } else {
        anchorTick = this._logicalXToTick(this._scrollLeft + anchorX);
      }
    }
    this.barWidth = nextBw;
    this._syncSpacer();
    if (scrollEl && Number.isFinite(anchorX)) {
      const targetScroll = Math.max(0, this.gutterWidth + (anchorTick / this.ticksPerBar) * nextBw - anchorX);
      this._scrollTo(targetScroll);
    }
    this.invalidateStatic();
    this.onViewChange?.();
  }

  fitWidth() {
    const avail = Math.max(1, this.viewportW - this.gutterWidth - 16);
    const ideal = avail / Math.max(4, this.totalTicks / this.ticksPerBar);
    this.barWidth = Math.max(0.04, Math.min(96, ideal));
    this._syncSpacer();
    this._scrollTo(0);
    this.invalidateStatic();
    this.onViewChange?.();
  }

  zoomToSpanSeconds(spanSec, centerTick = null) {
    const avail = Math.max(1, this.viewportW - this.gutterWidth - 16);
    const focusTick = centerTick ?? this.visualTick;
    const start = Math.max(0, this.timeMap.tickToSeconds(focusTick) - spanSec * 0.22);
    const tickSpan = this.timeMap.secondsToTick(start + Number(spanSec)) - this.timeMap.secondsToTick(start);
    const bw = Math.max(this.minBarWidth(), Math.min(960, avail / Math.max(1, tickSpan / this.ticksPerBar)));
    this.barWidth = bw;
    this._syncSpacer();
    this.scrollToTick(focusTick, 0.22);
    this.invalidateStatic();
  }

  scrollToTick(tick, alignFraction = 0.22) {
    if (!this.scrollEl) return;
    const viewW = this.viewportW;
    const logicalX = this._tickToLogicalX(Math.max(0, tick));
    const target = Math.max(0, logicalX - this.gutterWidth - (viewW - this.gutterWidth) * alignFraction);
    this._scrollTo(target);
    this.onViewChange?.();
  }

  setPlayhead(step) {
    this.isPlaying = step >= 0;
    if (this.isPlaying) {
      this.transportTick = step * 120;
      if (!this.isScrubbing) this.editTick = Math.round(this.transportTick);
      if (this.followPlayhead && !this.isScrubbing) {
        const x = this._tickToLogicalX(this.transportTick) - this._scrollLeft;
        if (x > this.viewportW * 0.85 || x < this.gutterWidth) this.scrollToTick(this.transportTick);
      }
    }
    if (!this.isScrubbing) this.requestDraw();
  }

  setSelection(sel) {
    this.selection = sel;
    this.onSelectionChange?.(sel);
    this.requestDraw();
  }

  _tickToLogicalX(tick) {
    return this.gutterWidth + (tick / this.ticksPerBar) * this.barWidth;
  }

  _logicalXToTick(logicalX) {
    return Math.max(0, ((logicalX - this.gutterWidth) / this.barWidth) * this.ticksPerBar);
  }

  _snapBar(tick) {
    const bar = this.timeMap.barAtTick(tick);
    const a = this.timeMap.barToTick(bar), b = this.timeMap.barToTick(bar + 1);
    return tick - a < b - tick ? a : b;
  }

  _warpMarkerTick(clip, marker) {
    const start = clip.start_tick || 0;
    const offset = marker.target_tick ?? marker.tick;
    return offset !== undefined ? start + offset
      : this.timeMap.secondsToTick(this.timeMap.tickToSeconds(start) + (marker.dst_s || 0));
  }

  _snapTick(rawTick, forceGrid = false) {
    const t = Math.max(0, rawTick);
    if (!forceGrid && this.editMode === 'slip') return Math.round(t);
    if (this.gridTicks === TICKS_PER_BAR) return this._snapBar(t);
    const bar = this.timeMap.barAtTick(t);
    const start = this.timeMap.barToTick(bar);
    const g = Math.max(60, this.gridTicks || 480);
    const prev = start + Math.floor((t - start) / g) * g;
    const next = Math.min(prev + g, this.timeMap.barToTick(bar + 1));
    return t - prev < next - t ? prev : next;
  }

  _hitTestClip(logicalX, logicalY) {
    const laneIdx = this._laneAt(logicalY);
    if (laneIdx < 0 || laneIdx >= this.tracks.length) return null;
    const track = this.tracks[laneIdx];
    const laneTop = this._laneTop(laneIdx);
    const relY = logicalY - laneTop;
    const sub = this._trackRows?.[laneIdx]?.sub.find(row => logicalY >= row.top && logicalY < row.top + row.height);
    if (sub) return { clip: sub.clip || null, track, laneIdx, laneTop: sub.top, relY: logicalY - sub.top, sub };
    const tick = this._logicalXToTick(logicalX);
    const hits = this._clipsInRange(track.id, tick, tick);
    for (let i = hits.length - 1; i >= 0; i -= 1) {
      const { clip: c, start: cs, end } = hits[i];
      const cl = end - cs;
      if (tick >= cs && tick <= cs + cl) {
        const cx = this._tickToLogicalX(cs);
        const cw = Math.max(8, (cl / this.ticksPerBar) * this.barWidth);
        const relX = logicalX - cx;
        return { clip: c, track, laneIdx, laneTop, relX, relY, cx, cw };
      }
    }
    return { clip: null, track, laneIdx, laneTop, relX: 0, relY, cx: 0, cw: 0 };
  }

  _resolveSmartSubtool(hit) {
    if (!hit?.clip) return 'selector';
    const { relX, relY, cw, clip } = hit;
    const isAudio = Boolean(clip.audio_ref_id);
    // Top corners -> fade handles (audio clips)
    if (isAudio && relY >= 14 && relY <= 30 && relX <= 14 && cw >= 28) return 'fade_in';
    if (isAudio && relY >= 14 && relY <= 30 && relX >= cw - 14 && cw >= 28) return 'fade_out';
    // Bottom-left clip gain pill -> gain drag
    if (isAudio && relY >= this.laneHeight - 24 && relX >= 2 && relX <= 52 && cw >= 48) return 'clip_gain';
    // Left / right 8px edges -> trim
    if (relX <= 8 && cw >= 20) return 'trim_left';
    if (relX >= cw - 8 && cw >= 20) return 'trim_right';
    // Lower half or title bar -> grabber (move); upper-middle waveform -> selector (Pro Tools Smart Tool!)
    if (relY <= 17 || relY >= this.laneHeight * 0.52) return 'grabber';
    return 'selector';
  }

  _activeLaneParam(trackId) {
    const view = this.trackViews?.get?.(trackId);
    if (!view || view === 'waveform') return null;
    if (Object.hasOwn(AUTOMATION_META, view)) return view;
    return this.activeParam;
  }

  _bindInput() {
    if (this.scrollEl) {
      this.scrollEl.addEventListener('scroll', () => {
        const { scrollLeft, scrollTop } = this.scrollEl;
        if (scrollLeft === this._scrollLeft && scrollTop === this._scrollTop) return;
        if (scrollTop !== this._scrollTop) this.onScrollVertical?.(scrollTop);
        this._scrollLeft = scrollLeft;
        this._scrollTop = scrollTop;
        this.invalidateStatic();
      }, { passive: true });
      if (typeof ResizeObserver === 'function') {
        this._ro = new ResizeObserver(() => this.resize());
        this._ro.observe(this.scrollEl);
        if (this.minimapCanvas) this._ro.observe(this.minimapCanvas);
      }
    }
    if (!this.canvas) return;

    const getCoords = (e) => {
      const rect = this._drag?.rect || this.canvas.getBoundingClientRect();
      const vx = e.clientX - rect.left;
      const vy = e.clientY - rect.top;
      return { vx, vy, logicalX: vx + this._scrollLeft, logicalY: vy + this._scrollTop, rect };
    };

    this.canvas.addEventListener('wheel', (e) => {
      if (!e.ctrlKey && !e.altKey) return;
      e.preventDefault();
      const rect = this.canvas.getBoundingClientRect();
      const vx = e.clientX - rect.left;
      const factor = e.deltaY < 0 ? 1.32 : (1 / 1.32);
      this.setZoom(this.barWidth * factor, vx);
    }, { passive: false });

    this.canvas.addEventListener('pointermove', (e) => {
      if (this._drag && !this._ownsPointer(e, this.canvas)) return;
      const { vx, vy, logicalX, logicalY } = getCoords(e);
      this._hoverX = vx;
      this._hoverY = vy;
      if (this._drag) {
        this._handleDragMove(logicalX, logicalY, e, vx);
        this.requestDraw();
        return;
      }
      const activeTick = this.visualTick;
      const phX = this._tickToLogicalX(activeTick) - this._scrollLeft;
      const nearPh = vy < 54 && phX >= this.gutterWidth && Math.abs(vx - phX) <= HANDLE_RADIUS;
      if (nearPh !== this._hoverPlayhead) {
        this._hoverPlayhead = nearPh;
        this.requestDraw();
      }
      // Update cursor affordance cleanly
      if (vy < this.rulerHeight) {
        this._setCursor(nearPh ? 'grab' : (vy >= 54 ? 'pointer' : 'ew-resize'));
      } else {
        const hit = this._hitTestClip(logicalX, logicalY);
        const tool = this.activeTool === 'smart' ? this._resolveSmartSubtool(hit) : this.activeTool;
        if (tool === 'trim' || tool === 'trim_left' || tool === 'trim_right' || tool === 'fade_in' || tool === 'fade_out') {
          this._setCursor('ew-resize');
        } else if (tool === 'clip_gain') {
          this._setCursor('ns-resize');
        } else if (tool === 'grabber') {
          this._setCursor(hit?.clip ? 'grab' : 'default');
        } else if (tool === 'split') {
          this._setCursor('col-resize');
          this.requestDraw();
        } else if (tool === 'pencil') {
          this._setCursor('crosshair');
        } else {
          this._setCursor('text');
        }
      }
    });

    this.canvas.addEventListener('pointerleave', () => {
      this._hoverX = -1;
      this._hoverY = -1;
      if (this._hoverPlayhead) {
        this._hoverPlayhead = false;
        this.requestDraw();
      }
      if (this.activeTool === 'split') this.requestDraw();
    });

    this.canvas.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || this._drag) return;
      const { vx, vy, logicalX, logicalY, rect } = getCoords(e);
      const capture = () => {
        Object.assign(this._drag, { pointerId: e.pointerId, surface: this.canvas, rect });
        this.canvas.setPointerCapture?.(e.pointerId);
        this.requestDraw();
      };

      // 1. Stacked Rulers interaction
      if (vy < this.rulerHeight && vx >= this.gutterWidth) {
        const rawTick = this._logicalXToTick(logicalX);
        const maxTick = this.totalTicks;
        const clampedRaw = Math.max(0, Math.min(maxTick, rawTick));
        const snapped = Math.min(maxTick, this._snapTick(clampedRaw, e.shiftKey ? false : true));
        const activeTick = this.visualTick;
        const phX = this._tickToLogicalX(activeTick) - this._scrollLeft;
        const grabbedPlayhead = vy < 54 && phX >= this.gutterWidth && Math.abs(vx - phX) <= HANDLE_RADIUS;

        // Chords lane (54..72) or Markers lane (72..90)
        if (vy >= 54 && !grabbedPlayhead) {
          const isChordLane = vy < 72;
          // Check click on existing marker first
          const hitM = this._markerHits.find(hit =>
            hit.chord === isChordLane && vx >= hit.left && vx <= hit.right)?.marker;
          if (hitM && !e.shiftKey) {
            this.cursorTick = hitM.tick;
            this.onSeekTick ? this.onSeekTick(hitM.tick) : this.onSeekBar?.(this.timeMap.barAtTick(hitM.tick));
            this.requestDraw();
            return;
          }
          if (e.shiftKey || !hitM) {
            e.preventDefault(); // keep focus in the name field after pointerdown
            this.onAddMarker?.({ tick: snapped, kind: isChordLane ? 'chord' : 'section' });
            return;
          }
        }
        if (vy >= 40 && vy < 54 && !e.shiftKey && this.onEditTempoMeter) {
          this.onEditTempoMeter(snapped);
          return;
        }
        // Shift+drag sets Loop Brace
        if (e.shiftKey && !grabbedPlayhead) {
          this._drag = { kind: 'loop', anchorTick: snapped, curTick: snapped, previous: this.loopRegion };
          capture();
          return;
        }
        this._drag = { kind: 'scrub', offsetX: grabbedPlayhead ? vx - phX : 0, vx };
        this._previewTick(this._logicalXToTick(logicalX - this._drag.offsetX), e.shiftKey);
        this._setCursor('grabbing');
        capture();
        return;
      }

      // 2. Track lane interaction
      const hit = this._hitTestClip(logicalX, logicalY);
      if (!hit) return;
      const { clip, track, laneIdx, laneTop } = hit;
      if (hit.sub?.kind === 'take') {
        const tick = this.timeMap.barToTick(this.timeMap.barAtTick(this._logicalXToTick(logicalX)));
        this._drag = { kind: 'comp', clip, anchorTick: tick, curTick: tick };
        capture();
        return;
      }
      if (hit.sub?.kind === 'automation') {
        const param = hit.sub.lane.param;
        const value = normToValue(param, 1 - Math.max(0, Math.min(1, (hit.relY - 14) / 32)));
        this.onEditAutomation?.({ trackId: track.id, param, tick: this._snapTick(this._logicalXToTick(logicalX)), value, remove: e.shiftKey });
        return;
      }
      if (clip && e.shiftKey) {
        this.selectClip(clip, true);
        return;
      }
      if (!clip && e.shiftKey) {
        this._drag = { kind: 'marquee', anchorTick: this._logicalXToTick(logicalX), anchorLane: laneIdx, previous: new Set(this.selectedClipIds) };
        capture();
        return;
      }
      if (clip && this.warpView) {
        const markers = clip.warp?.markers || [];
        const markerIndex = markers.findIndex(marker => Math.abs(this._tickToLogicalX(this._warpMarkerTick(clip, marker)) - logicalX) < 6);
        if (markerIndex >= 0) {
          this._drag = { kind: 'warp', clip, markerIndex, markers: markers.map(m => ({ ...m })) };
          capture();
          return;
        }
      }
      if (clip?.audio_ref_id && hit.relY >= 30) {
        for (const field of ['fade_in', 'fade_out']) {
          const length = clip[field + '_ticks'] || 0;
          const mid = field === 'fade_in' ? hit.cx + length / this.ticksPerBar * this.barWidth / 2 : hit.cx + hit.cw - length / this.ticksPerBar * this.barWidth / 2;
          if (length > 40 && Math.abs(logicalX - mid) < 6 && Math.abs(hit.relY - (18 + (this.laneHeight - 24) * (0.5 - (clip[field + '_curve'] || 0) * 0.25))) < 9) {
            this._drag = { kind: 'fade_curve', clip, field, anchorY: logicalY, curve: clip[field + '_curve'] || 0, original: clip[field + '_curve'] || 0 };
            capture();
            return;
          }
        }
      }
      if (this.selectedClipId !== (clip?.id ?? null)) this.invalidateStatic();

      if (e.altKey && !e.shiftKey) {
        const param = this._activeLaneParam(track.id) || (this.activeTool === 'pencil' && this.activeParam);
        const lane = this.automation.find(l => l.track_id === track.id && l.param === param && l.enabled !== false);
        const distance = p => Math.hypot(this._tickToLogicalX(p.tick) - logicalX,
          laneTop + 15 + (1 - valueToNorm(param, p.value)) * (this.laneHeight - 22) - logicalY);
        const point = lane?.points?.reduce((best, p) => distance(p) < (best ? distance(best) : 8) ? p : best, null);
        if (point) {
          const curve = { linear: 'exp', exp: 'step', step: 'linear' }[point.curve || 'linear'];
          this.onEditAutomation?.({ trackId: track.id, param, tick: point.tick, value: point.value, curve });
          return;
        }
      }

      // Embedded gutter click (when embeddedGutter=true)
      if (this.gutterWidth > 0 && vx < this.gutterWidth) {
        this.onSelectTrack?.(track.id);
        return;
      }

      if (track.id !== this.selectedTrackId) {
        this.onSelectTrack?.(track.id);
      }
      if (!clip) {
        this.selectedClipId = null;
        this.onSelectClip?.(null);
      } else if (!this.selectedClipIds.has(clip.id)) {
        this.selectedClipId = clip.id;
        this.onSelectClip?.(clip);
      }

      // Double-click MIDI clip -> open bottom Piano Roll dock
      const nowMs = performance.now();
      if (clip && this._lastClick.clipId === clip.id && (nowMs - this._lastClick.time) < 340) {
        this._lastClick = { time: 0, clipId: null };
        if (!clip.audio_ref_id) {
          this.onOpenMidiClip?.(clip);
          return;
        }
      }
      this._lastClick = { time: nowMs, clipId: clip?.id || null };

      // Check if track lane is showing an automation overlay AND user clicked with Pencil or track view is automation!
      const laneAutoParam = this._activeLaneParam(track.id);
      if (this.activeTool === 'pencil' || (laneAutoParam && this.activeTool === 'smart' && e.altKey)) {
        const param = laneAutoParam || this.activeParam;
        const tick = this._snapTick(this._logicalXToTick(logicalX));
        const innerTop = laneTop + 14;
        const innerH = this.laneHeight - 22;
        const normY = 1 - Math.max(0, Math.min(1, (logicalY - innerTop) / innerH));
        const value = normToValue(param, normY);
        this.onEditAutomation?.({
          trackId: track.id,
          param,
          tick,
          value,
          remove: e.shiftKey,
        });
        return;
      }

      let action = this.activeTool;
      if (action === 'smart') action = this._resolveSmartSubtool(hit);
      if (e.altKey && clip?.audio_ref_id && Math.min(hit.relX, hit.cw - hit.relX) <= 8) action = hit.relX < hit.cw / 2 ? 'trim_left' : 'trim_right';
      if (action === 'trim' && clip) {
        action = hit.relX < hit.cw * 0.5 ? 'trim_left' : 'trim_right';
      }

      if (action === 'split') {
        if (!clip) return;
        const splitTick = this._snapTick(this._logicalXToTick(logicalX));
        const cs = Number(clip.start_tick) || 0;
        const ce = cs + (Number(clip.length_ticks) || this.ticksPerBar);
        if (splitTick > cs + 60 && splitTick < ce - 60) {
          this.onSplitClip?.(clip, splitTick);
        }
        return;
      }

      if (action === 'grabber' && clip) {
        if (this.editMode === 'spot' && this.onSpotClip) { this.onSpotClip(clip); return; }
        this._drag = {
          kind: 'move',
          clip,
          origStart: Number(clip.start_tick) || 0,
          origTrackId: clip.track_id,
          anchorTick: this._logicalXToTick(logicalX),
          previewStart: Number(clip.start_tick) || 0,
          previewTrackId: clip.track_id,
        };
        capture();
        return;
      }

      if ((action === 'trim_left' || action === 'trim_right') && clip) {
        this._drag = {
          kind: action,
          stretch: e.altKey && Boolean(clip.audio_ref_id),
          clip,
          origStart: Number(clip.start_tick) || 0,
          origLen: Number(clip.length_ticks) || this.ticksPerBar,
          origOffset: Number(clip.offset_ticks) || 0,
          previewStart: Number(clip.start_tick) || 0,
          previewLen: Number(clip.length_ticks) || this.ticksPerBar,
          previewOffset: Number(clip.offset_ticks) || 0,
        };
        capture();
        return;
      }

      if ((action === 'fade_in' || action === 'fade_out') && clip) {
        this._drag = {
          kind: action,
          clip,
          previewFi: Number(clip.fade_in_ticks) || 0,
          previewFo: Number(clip.fade_out_ticks) || 0,
        };
        capture();
        return;
      }

      if (action === 'clip_gain' && clip) {
        this._drag = {
          kind: 'clip_gain',
          clip,
          anchorY: logicalY,
          origGain: Number(clip.gain_db) || 0,
          previewGain: Number(clip.gain_db) || 0,
        };
        capture();
        return;
      }

      // Default: Range Selector (Pro Tools red highlight!)
      const anchorTick = this._snapTick(this._logicalXToTick(logicalX));
      this._drag = {
        kind: 'select', previous: this.selection, previousTick: this.editTick,
        anchorTick,
        curTick: anchorTick,
        anchorLane: laneIdx,
        curLane: laneIdx,
      };
      this.cursorTick = anchorTick;
      this.selection = { startTick: anchorTick, endTick: anchorTick, trackIds: new Set([track.id]) };
      this.onSelectionChange?.(this.selection);
      capture();
    });
    this._bindRelease(this.canvas);
    globalThis.window?.addEventListener?.('keydown', e => {
      if (e.key === 'Escape' && this._drag) {
        e.preventDefault();
        this.cancelDrag();
      }
    });
  }

  _setCursor(value) {
    if (this.canvas?.dataset && this.canvas.dataset.cursor !== value) this.canvas.dataset.cursor = value;
  }

  _ownsPointer(e, surface) {
    const d = this._drag;
    return d && d.surface === surface &&
      (e.pointerId == null || d.pointerId == null || e.pointerId === d.pointerId);
  }

  _bindRelease(surface) {
    surface.addEventListener('pointerup', e => {
      if (this._ownsPointer(e, surface)) this.finishDrag(e);
    });
    const cancel = e => {
      if (this._ownsPointer(e, surface)) this.cancelDrag();
    };
    surface.addEventListener('pointercancel', cancel);
    surface.addEventListener('lostpointercapture', cancel);
  }

  _endCapture(d) {
    this._drag = null;
    this.scrubTick = null;
    this._setCursor('default');
    if (d.surface?.hasPointerCapture?.(d.pointerId)) d.surface.releasePointerCapture(d.pointerId);
    this.requestDraw();
  }

  cancelDrag() {
    const d = this._drag;
    if (!d) return;
    const scrub = this.isScrubbing;
    this._endCapture(d);
    if (scrub) this.onScrubTick?.(this.visualTick);
    if (d.kind === 'loop') this.loopRegion = d.previous;
    if (d.kind === 'marquee') { this.selectedClipIds = d.previous; this.invalidateStatic(); }
    if (d.kind === 'select') {
      this.cursorTick = d.previousTick;
      this.setSelection(d.previous);
    }
  }

  finishDrag(e) {
    const d = this._drag;
    if (!d) return;
    if (e?.type === 'pointercancel') return this.cancelDrag();
    if (Number.isFinite(e?.clientX)) {
      const x = e.clientX - d.rect.left;
      const y = Number.isFinite(e?.clientY) ? e.clientY - d.rect.top : 0;
      if (d.surface === this.minimapCanvas) this._moveMinimap(x, e.shiftKey);
      else this._handleDragMove(x + this._scrollLeft, y + this._scrollTop, e, x);
    }
    const finalTick = this.scrubTick;
    this._endCapture(d);
    if (finalTick !== null) {
      this.cursorTick = finalTick;
      if (d.kind === 'minimap-scrub') this.scrollToTick(finalTick, 0.25);
      if (this.onSeekTick) this.onSeekTick(finalTick);
      else this.onSeekBar?.(this.timeMap.barAtTick(finalTick));
    } else if (d.kind === 'loop') {
      const s = Math.min(d.anchorTick, d.curTick);
      const e = Math.max(d.anchorTick, d.curTick);
      this.loopRegion = e > s + 240 ? { startTick: s, endTick: e } : null;
      this.onLoopChange?.(this.loopRegion);
    } else if (d.kind === 'select') {
      if (this.selection && this.selection.endTick <= this.selection.startTick) {
        this.selection = null;
        this.onSelectionChange?.(null);
      }
    } else if (d.kind === 'comp') {
      const end = d.curTick === d.anchorTick ? this.timeMap.barToTick(this.timeMap.barAtTick(d.anchorTick) + 1) : d.curTick;
      this.compTakeRange(d.clip, d.anchorTick, end);
    } else if (d.kind === 'marquee') {
      this._selectedClipId = [...this.selectedClipIds].at(-1) ?? null;
      this.onSelectClip?.(this.clips.find(c => c.id === this.selectedClipId) || null);
      this.invalidateStatic();
    } else if (d.kind === 'warp') {
      this.onMutateClip?.(d.clip, { warp: { ...d.clip.warp, markers: d.markers } });
    } else if (d.kind === 'fade_curve') {
      this.onMutateClip?.(d.clip, { [d.field + '_curve']: d.curve });
    } else if (d.kind === 'move') {
      if (d.previewStart !== d.origStart || d.previewTrackId !== d.origTrackId) {
        if ((this.selectedClipIds.size > 1 || this.editMode === 'shuffle') && this.onGroupEdit) this.editSelectedClips('move', { delta: d.previewStart - d.origStart, trackId: d.previewTrackId, originTrackId: d.origTrackId, shuffle: this.editMode === 'shuffle' });
        else this.onMutateClip?.(d.clip, { start_tick: d.previewStart, track_id: d.previewTrackId });
      }
    } else if (d.kind === 'trim_left' || d.kind === 'trim_right') {
      if (d.previewStart !== d.origStart || d.previewLen !== d.origLen || d.previewOffset !== d.origOffset) {
        const mutate = d.stretch && this.onStretchClip ? this.onStretchClip : this.onMutateClip;
        mutate?.(d.clip, {
          start_tick: d.previewStart,
          length_ticks: d.previewLen,
          offset_ticks: d.previewOffset,
        });
      }
    } else if (d.kind === 'fade_in') {
      this.onMutateClip?.(d.clip, { fade_in_ticks: d.previewFi });
    } else if (d.kind === 'fade_out') {
      this.onMutateClip?.(d.clip, { fade_out_ticks: d.previewFo });
    } else if (d.kind === 'clip_gain') {
      if (Math.abs(d.previewGain - d.origGain) > 0.05) {
        if (this.selectedClipIds.size > 1 && this.onGroupEdit) this.editSelectedClips('gain', d.previewGain - d.origGain);
        else this.onMutateClip?.(d.clip, { gain_db: Math.round(d.previewGain * 10) / 10 });
      }
    }
  }

  _previewTick(raw, snap) {
    const tick = snap ? this._snapTick(raw, true) : Math.round(raw);
    const next = Math.max(0, Math.min(this.totalTicks, tick));
    if (next === this.scrubTick) return;
    this.scrubTick = next;
    this.onScrubTick?.(next);
    this.requestDraw();
  }

  _minimapFrame(w) {
    const max = Math.max(0, this._spacerWidth - this.viewportW);
    const width = Math.min(w, Math.max(10, w * this.viewportW / this._spacerWidth));
    const travel = w - width;
    return { left: max ? this._scrollLeft / max * travel : 0, width, travel, max };
  }

  _bindMinimap() {
    const mm = this.minimapCanvas;
    if (!mm) return;
    mm.addEventListener('pointerdown', e => {
      if (e.button !== 0 || this._drag) return;
      const rect = mm.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const w = Math.max(1, rect.width);
      const frame = this._minimapFrame(w);
      const headX = this.visualTick / (this.totalTicks) * w;
      const grabbed = Math.abs(x - headX) <= 6;
      const pan = !grabbed && frame.width < 0.96 * w && x >= frame.left && x <= frame.left + frame.width;
      this._drag = {
        kind: pan ? 'minimap-pan' : 'minimap-scrub', surface: mm, pointerId: e.pointerId,
        rect, w, offsetX: pan ? x - frame.left : grabbed ? x - headX : 0,
      };
      mm.setPointerCapture?.(e.pointerId);
      this._moveMinimap(x, e.shiftKey);
    });
    mm.addEventListener('pointermove', e => {
      if (this._ownsPointer(e, mm)) this._moveMinimap(e.clientX - this._drag.rect.left, e.shiftKey);
    });
    this._bindRelease(mm);
  }

  _moveMinimap(x, snap) {
    const { kind, w, offsetX } = this._drag;
    if (kind === 'minimap-pan') {
      const { travel, max } = this._minimapFrame(w);
      if (travel) this._scrollTo((x - offsetX) / travel * max);
    } else {
      // Only pan on commit. Scrubbing the overview must not rebuild the viewport.
      this._previewTick((x - offsetX) / w * this.totalTicks, snap);
    }
  }

  _advanceEdgeScroll(now) {
    const d = this._drag;
    if (d?.kind !== 'scrub' || !d.moved) return;
    const elapsed = Math.min(40, now - (d.lastFrame ?? now - 16));
    d.lastFrame = now;
    const edge = Math.min(0, d.vx - this.gutterWidth - 24) + Math.max(0, d.vx - this.viewportW + 24);
    if (edge) this._scrollTo(this._scrollLeft + Math.max(-24, Math.min(24, edge)) * elapsed / 16);
    this._previewTick(this._logicalXToTick(this._scrollLeft + d.vx - d.offsetX), d.snap);
  }

  _handleDragMove(logicalX, logicalY, e = null, vx = null) {
    const d = this._drag;
    if (!d) return;
    if (d.kind === 'scrub') {
      d.vx = vx;
      d.moved = true;
      d.snap = e?.shiftKey;
      this._previewTick(this._logicalXToTick(logicalX - (d.offsetX || 0)), d.snap);
      return;
    }
    const rawTick = this._logicalXToTick(logicalX);
    if (d.kind === 'comp') { d.curTick = this._snapBar(rawTick); return; }
    if (d.kind === 'fade_curve') { d.curve = Math.max(-1, Math.min(1, d.original + (d.anchorY - logicalY) / (this.laneHeight * 0.25))); return; }
    if (d.kind === 'warp') {
      const marker = d.markers[d.markerIndex];
      const field = Object.hasOwn(marker, 'dst_s') ? 'dst_s' : Object.hasOwn(marker, 'target_tick') ? 'target_tick' : 'tick';
      const start = d.clip.start_tick || 0;
      const offset = Math.max(0, Math.min(d.clip.length_ticks, this._snapTick(rawTick) - start));
      const next = field === 'dst_s' ? this.timeMap.duration(start, offset) : offset;
      const gap = field === 'dst_s' ? this.timeMap.duration(start + offset, 1) : 1;
      const before = d.markers[d.markerIndex - 1]?.[field] ?? -1;
      const after = d.markers[d.markerIndex + 1]?.[field] ?? Infinity;
      marker[field] = Math.max(before + gap, Math.min(after - gap, next));
      return;
    }
    if (d.kind === 'marquee') {
      d.curTick = rawTick;
      d.curLane = Math.max(0, Math.min(this.tracks.length - 1, this._laneAt(logicalY)));
      const lo = Math.min(d.anchorLane, d.curLane);
      const hi = Math.max(d.anchorLane, d.curLane);
      this.selectedClipIds = new Set(d.previous);
      for (let i = lo; i <= hi; i++) {
        for (const { clip } of this._clipsInRange(this.tracks[i].id, Math.min(rawTick, d.anchorTick), Math.max(rawTick, d.anchorTick))) this.selectedClipIds.add(clip.id);
      }
      this.invalidateStatic();
      return;
    }
    if (d.kind === 'loop') {
      d.curTick = Math.min(this.totalTicks, this._snapTick(rawTick, true));
      const s = Math.min(d.anchorTick, d.curTick);
      const e = Math.max(d.anchorTick, d.curTick);
      this.loopRegion = e > s ? { startTick: s, endTick: e } : null;
      return;
    }
    if (d.kind === 'select') {
      d.curTick = this._snapTick(rawTick);
      d.curLane = Math.max(0, Math.min(this.tracks.length - 1, this._laneAt(logicalY)));
      const s = Math.min(d.anchorTick, d.curTick);
      const e = Math.max(d.anchorTick, d.curTick);
      const lo = Math.min(d.anchorLane, d.curLane);
      const hi = Math.max(d.anchorLane, d.curLane);
      const tids = new Set();
      for (let i = lo; i <= hi; i += 1) {
        if (this.tracks[i]) tids.add(this.tracks[i].id);
      }
      this.selection = { startTick: s, endTick: e, trackIds: tids };
      this.onSelectionChange?.(this.selection);
      return;
    }
    if (d.kind === 'move') {
      const delta = rawTick - d.anchorTick;
      d.previewStart = this._snapTick(Math.max(0, d.origStart + delta));
      const li = this._laneAt(logicalY);
      if (li >= 0 && li < this.tracks.length) d.previewTrackId = this.tracks[li].id;
      if (this.editMode === 'shuffle') {
        const ends = this.clips.filter(c => c.id !== d.clip.id && c.track_id === d.previewTrackId && !this.selectedClipIds.has(c.id))
          .flatMap(c => [c.start_tick || 0, (c.start_tick || 0) + c.length_ticks]);
        d.previewStart = ends.reduce((best, tick) => Math.abs(tick - d.previewStart) < Math.abs(best - d.previewStart) ? tick : best, 0);
      }
      return;
    }
    if (d.kind === 'trim_right') {
      const newEnd = Math.max(d.origStart + 120, this._snapTick(rawTick));
      d.previewLen = Math.max(120, newEnd - d.origStart);
      return;
    }
    if (d.kind === 'trim_left') {
      const maxStart = d.origStart + d.origLen - 120;
      const newStart = Math.max(0, Math.min(maxStart, this._snapTick(rawTick)));
      const delta = newStart - d.origStart;
      d.previewStart = newStart;
      d.previewLen = Math.max(120, d.origLen - delta);
      d.previewOffset = Math.max(0, d.origOffset + delta);
      return;
    }
    if (d.kind === 'fade_in') {
      const cs = Number(d.clip.start_tick) || 0;
      const cl = Number(d.clip.length_ticks) || this.ticksPerBar;
      d.previewFi = Math.max(0, Math.min(Math.floor(cl * 0.5), Math.round(rawTick - cs)));
      return;
    }
    if (d.kind === 'fade_out') {
      const cs = Number(d.clip.start_tick) || 0;
      const cl = Number(d.clip.length_ticks) || this.ticksPerBar;
      d.previewFo = Math.max(0, Math.min(Math.floor(cl * 0.5), Math.round((cs + cl) - rawTick)));
      return;
    }
    if (d.kind === 'clip_gain') {
      const dy = d.anchorY - logicalY;
      d.previewGain = Math.max(-36, Math.min(12, d.origGain + dy * 0.25));
    }
  }

  _getClipWaveformPeaks(clip) {
    if (!clip.audio_ref_id) return null;
    const decoded = this.getPeaks?.(clip.audio_ref_id, 512);
    if (decoded && decoded.length) return decoded;
    const ref = this.audioRefs.get(clip.audio_ref_id);
    if (Array.isArray(ref?.peaks) && ref.peaks.length) {
      if (!this._fallbackPeaks.has(ref)) {
        this._fallbackPeaks.set(ref, Float32Array.from(ref.peaks, v => (Number(v) || 0) / 100));
      }
      return this._fallbackPeaks.get(ref);
    }
    return null;
  }

  _drawCurveSegment(ctx, x0, y0, x1, y1, p0, p1, laneTop, innerH, param) {
    if (p0.curve === 'step') {
      ctx.lineTo(x1, y0);
      ctx.lineTo(x1, y1);
      return;
    }
    if (p0.curve === 'exp' && Math.abs(x1 - x0) > 6) {
      const steps = Math.min(16, Math.max(6, Math.ceil(Math.abs(x1 - x0) / 14)));
      const expDen = Math.exp(3) - 1;
      for (let s = 1; s <= steps; s += 1) {
        const frac = s / steps;
        const shaped = (Math.exp(3 * frac) - 1) / expDen;
        const v = p0.value + (p1.value - p0.value) * shaped;
        const sx = x0 + (x1 - x0) * frac;
        const sy = laneTop + (1 - valueToNorm(param, v)) * innerH;
        ctx.lineTo(sx, sy);
      }
      return;
    }
    ctx.lineTo(x1, y1);
  }

  // The app's visual loop owns the only frame clock. Input handlers just set flags.
  requestDraw({ staticLayer = false, minimap = false, overlay = true } = {}) {
    this._dirtyStatic ||= staticLayer;
    this._dirtyMinimap ||= minimap;
    this._dirtyOverlay ||= overlay || staticLayer || minimap;
  }

  invalidateStatic() {
    this.requestDraw({ staticLayer: true });
  }

  draw() {
    this.requestDraw();
  }

  _paintSurface(surface, cache, width, height, dirty, paintStatic, paintOverlay) {
    const ctx = surface?.getContext?.('2d');
    if (!ctx) return;
    const { dpr } = this._size;
    if (dirty) {
      const backing = cache || surface;
      const w = Math.round(width * dpr);
      const h = Math.round(height * dpr);
      if (surface.width !== w || surface.height !== h) {
        surface.width = w;
        surface.height = h;
      }
      if (backing.width !== w || backing.height !== h) {
        backing.width = w;
        backing.height = h;
      }
      const layer = backing.getContext('2d');
      layer.setTransform(dpr, 0, 0, dpr, 0, 0);
      paintStatic.call(this, layer, width, height);
    }
    if (cache) {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.drawImage(cache, 0, 0);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    paintOverlay.call(this, ctx, width, height);
  }

  flushFrame(now = performance.now()) {
    if (!this.canvas || this.scrollEl?.hidden) return;
    this._advanceEdgeScroll(now);
    if (!this._dirtyOverlay) return;
    const { cssW, cssH } = this._size;
    this._paintSurface(this.canvas, this._staticCanvas, cssW, cssH,
      this._dirtyStatic, this._drawStatic, this._drawOverlay);
    this._paintSurface(this.minimapCanvas, this._minimapStaticCanvas, this._mmW, this._mmH,
      this._dirtyMinimap, this._drawMinimapStatic, this._drawMinimapOverlay);
    this._dirtyStatic = this._dirtyMinimap = this._dirtyOverlay = false;
  }

  _drawStatic(ctx, cssW, cssH) {
    const scrollLeft = this._scrollLeft;
    const scrollTop = this._scrollTop;
    const gx = this.gutterWidth;
    const firstVisBar = this.timeMap.barAtTick(this._logicalXToTick(scrollLeft + gx - 8));
    const lastVisBar = Math.min(this.totalBars, this.timeMap.barAtTick(this._logicalXToTick(scrollLeft + cssW + 8)) + 1);
    const visStartTick = this._logicalXToTick(scrollLeft + gx);
    const visEndTick = this._logicalXToTick(scrollLeft + cssW);

    // 1. Dark studio canvas backdrop
    ctx.fillStyle = '#0d1018';
    ctx.fillRect(0, 0, cssW, cssH);

    // 2. Track Lanes background + subtle alternating rows + grid lines
    const [firstVisLane, lastVisLane] = this._visibleLanes(scrollTop, cssH);

    ctx.save();
    ctx.beginPath();
    ctx.rect(gx, this.rulerHeight, cssW - gx, cssH - this.rulerHeight);
    ctx.clip();

    for (let i = firstVisLane; i <= lastVisLane; i += 1) {
      const tr = this.tracks[i];
      const vy = this._laneTop(i) - scrollTop;
      const isSel = tr.id === this.selectedTrackId;
      ctx.fillStyle = isSel ? '#141a28' : (i % 2 === 0 ? '#10141e' : '#0d111a');
      ctx.fillRect(gx, vy, cssW - gx, this.laneHeight);
      for (const sub of this._trackRows?.[i]?.sub || []) {
        const y = sub.top - scrollTop;
        ctx.fillStyle = '#172131';
        ctx.fillRect(gx, y, cssW - gx, sub.height - 1);
        ctx.fillStyle = '#9ab3cc';
        ctx.font = '10px sans-serif';
        if (sub.kind === 'take') {
          const x = this._tickToLogicalX(sub.clip.start_tick || 0) - scrollLeft;
          const w = sub.clip.length_ticks / this.ticksPerBar * this.barWidth;
          ctx.fillStyle = 'rgba(56,189,248,0.26)';
          ctx.fillRect(x, y + 3, w, sub.height - 6);
          ctx.fillStyle = '#bce9ff';
          ctx.fillText(sub.clip.name || 'Take', Math.max(gx, x) + 5, y + 13);
          const peaks = this._getClipWaveformPeaks(sub.clip);
          if (peaks?.length && w > 12) {
            ctx.fillStyle = '#6aa9c8';
            const left = Math.max(gx, Math.floor(x));
            const right = Math.min(cssW, Math.ceil(x + w));
            for (let px = left; px < right; px += 2) {
              const peak = Math.abs(peaks[Math.min(peaks.length - 1, Math.max(0, Math.floor((px - x) / w * peaks.length)))]) || 0;
              ctx.fillRect(px, y + 27 - peak * 11, 1, Math.max(1, peak * 22));
            }
          }
        } else ctx.fillText(sub.lane.param, gx + 5, y + 12);
      }
      // Center 0-line for audio waveform clarity
      ctx.fillStyle = 'rgba(255,255,255,0.035)';
      ctx.fillRect(gx, Math.round(vy + 15 + (this.laneHeight - 17) * 0.5), cssW - gx, 1);
      // Lane separator seam
      ctx.fillStyle = 'rgba(255,255,255,0.07)';
      ctx.fillRect(gx, vy + this.laneHeight - 1, cssW - gx, 1);
    }

    // Adaptive vertical bar & beat gridlines (works cleanly from 3h overview to 960 px/bar!)
    const BAR_STEPS = [1, 2, 4, 8, 16, 32, 64, 128, 240, 480, 960];
    const barStep = BAR_STEPS.find((s) => s * this.barWidth >= 68) || 960;
    const drawBeats = this.barWidth >= 48;
    for (let b = Math.floor(firstVisBar / barStep) * barStep; b <= lastVisBar; b += barStep) {
      const tick = this.timeMap.barToTick(b);
      const vx = Math.round(this._tickToLogicalX(tick) - scrollLeft) + 0.5;
      if (vx > cssW + 2) continue;
      const isPhrase = b % Math.max(8, barStep * 2) === 0;
      ctx.strokeStyle = isPhrase ? 'rgba(255,255,255,0.11)' : 'rgba(255,255,255,0.045)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(vx, this.rulerHeight);
      ctx.lineTo(vx, cssH);
      ctx.stroke();

      if (drawBeats && b < this.totalBars) {
        ctx.strokeStyle = 'rgba(255,255,255,0.024)';
        const { ticksPerBeat } = this.timeMap.meterAtTick(tick);
        const end = this.timeMap.barToTick(b + 1);
        for (let bt = tick + ticksPerBeat; bt < end; bt += ticksPerBeat) {
          const bx = Math.round(this._tickToLogicalX(bt) - scrollLeft) + 0.5;
          ctx.beginPath();
          ctx.moveTo(bx, this.rulerHeight);
          ctx.lineTo(bx, cssH);
          ctx.stroke();
        }
      }
    }

    // Render regions in the same stacking order used for hit testing.
    const laneIdxByTrack = this._laneIdxByTrack;
    const audioLanes = new Map();
    for (const { clip, start: cs, end } of this._visibleClips(firstVisLane, lastVisLane, visStartTick, visEndTick)) {
      const laneIdx = laneIdxByTrack.get(clip.track_id);
      const cl = end - cs;
      const tr = this.tracks[laneIdx];
      const color = tr.color || '#38bdf8';
      const vy = this._laneTop(laneIdx) - scrollTop;
      const rx = this._tickToLogicalX(cs) - scrollLeft;
      const rw = Math.max(this.barWidth < 4 ? 2 : 6, (cl / this.ticksPerBar) * this.barWidth);
      const cx0 = Math.max(gx, rx);
      const cx1 = Math.min(cssW, rx + rw);
      const cwVis = cx1 - cx0;
      if (cwVis <= 0) continue;

      const topY = vy + 3;
      const clipH = this.laneHeight - 6;
      const hdrH = cwVis < 10 ? 4 : 15;
      const bodyY = topY + hdrH;
      const bodyH = clipH - hdrH;
      if (clip.audio_ref_id) {
        if (!audioLanes.has(laneIdx)) audioLanes.set(laneIdx, []);
        audioLanes.get(laneIdx).push({ start: rx, end: this._tickToLogicalX(cs + cl) - scrollLeft, bodyY, bodyH });
      }
      const isSelected = this.selectedClipIds.has(clip.id);
      const isMuted = Boolean(clip.muted || tr.mute);

      // Region body fill (richer saturation in overview zoom so staggered blocks read clearly!)
      const overviewMode = this.barWidth < 3;
      ctx.fillStyle = isMuted ? 'rgba(100,116,139,0.14)' : hexToRgba(color, isSelected ? 0.36 : (overviewMode ? 0.34 : 0.20));
      ctx.fillRect(cx0, topY, cwVis, clipH);

      // Region title bar
      ctx.fillStyle = isMuted ? 'rgba(100,116,139,0.34)' : hexToRgba(color, isSelected ? 0.90 : 0.68);
      ctx.fillRect(cx0, topY, cwVis, hdrH);

      // Crisp border (skip when ultra-narrow overview sliver to prevent visual mush)
      if (cwVis >= 6 || isSelected) {
        ctx.strokeStyle = isSelected ? '#f8fafc' : hexToRgba(color, 0.72);
        ctx.lineWidth = isSelected ? 1.5 : 1;
        ctx.strokeRect(cx0 + 0.5, topY + 0.5, cwVis - 1, clipH - 1);
      }

      // Region title text
      if (cwVis > 28) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(cx0 + 2, topY, cwVis - 4, hdrH);
        ctx.clip();
        ctx.font = '600 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
        ctx.fillStyle = '#070a10';
        ctx.fillText(clip.name || (clip.audio_ref_id ? 'Audio Region' : 'MIDI Clip'), rx + 5, topY + 11);
        ctx.restore();
      }

      // Audio Waveform Peaks OR Inline MIDI Notes
      if (clip.audio_ref_id) {
        const peaks = this._getClipWaveformPeaks(clip);
        const midY = bodyY + bodyH * 0.5;
        const maxAmp = (bodyH * 0.44);
        const gainLin = Math.max(0.08, Math.min(2.2, Math.pow(10, (Number(clip.gain_db) || 0) / 20)));
        const loopTicks = (clip.loop_enabled && clip.loop_length_ticks > 0)
          ? Number(clip.loop_length_ticks)
          : cl;
        const refObj = this.audioRefs.get(clip.audio_ref_id);
        const naturalTicks = refObj?.bars > 0 ? refObj.bars * this.timeMap.meterAtTick(cs).ticksPerBar : loopTicks;
        const periodTicks = Math.max(120, clip.loop_enabled ? loopTicks : naturalTicks);
        const offsetTicks = Number(clip.offset_ticks) || 0;

        if (peaks && peaks.length) {
          ctx.strokeStyle = isMuted ? 'rgba(148,163,184,0.35)' : hexToRgba(color, 0.92);
          const pxStart = Math.max(0, Math.floor(cx0));
          const pxEnd = Math.min(cssW, Math.ceil(cx1));
          const stepPx = rw > 240 ? 1.5 : 1;
          ctx.lineWidth = Math.max(1, stepPx - 0.3);
          ctx.beginPath();
          for (let px = pxStart; px < pxEnd; px += stepPx) {
            const relTick = ((px - rx) / rw) * cl;
            const srcTick = clip.loop_enabled
              ? ((relTick + offsetTicks) % periodTicks)
              : (relTick + offsetTicks);
            if (!clip.loop_enabled && srcTick >= naturalTicks) continue;
            let frac = Math.max(0, Math.min(0.9999, srcTick / Math.max(1, naturalTicks)));
            if (clip.reverse) frac = 1 - frac;
            const bIdx = Math.min(peaks.length - 1, Math.floor(frac * peaks.length));
            const pk = Math.min(1, (peaks[bIdx] || 0) * gainLin);
            const halfH = Math.max(1, pk * maxAmp);
            ctx.moveTo(px + 0.5, midY - halfH);
            ctx.lineTo(px + 0.5, midY + halfH);
          }
          ctx.stroke();
        } else {
          // Subtle waveform loading indicator
          ctx.strokeStyle = hexToRgba(color, 0.45);
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(cx0, midY);
          ctx.lineTo(cx1, midY);
          ctx.stroke();
        }

        // Loop repetition notches
        if (clip.loop_enabled && loopTicks > 0 && loopTicks < cl) {
          const lpPx = (loopTicks / this.ticksPerBar) * this.barWidth;
          if (lpPx >= 10) {
            ctx.strokeStyle = 'rgba(255,255,255,0.22)';
            ctx.lineWidth = 1;
            ctx.setLineDash([2, 3]);
            const first = Math.max(1, Math.ceil((cx0 - rx) / lpPx));
            ctx.beginPath();
            for (let lx = rx + first * lpPx; lx < cx1; lx += lpPx) {
              ctx.moveTo(lx, bodyY);
              ctx.lineTo(lx, bodyY + bodyH);
            }
            ctx.stroke();
            ctx.setLineDash([]);
          }
        }

        // Visual Fade-In / Fade-Out curves
        const fiTicks = Number(clip.fade_in_ticks) || 0;
        const foTicks = Number(clip.fade_out_ticks) || 0;
        if (fiTicks > 40) {
          const fiW = Math.min(rw * 0.5, (fiTicks / cl) * rw);
          ctx.fillStyle = 'rgba(7, 10, 18, 0.52)';
          ctx.beginPath();
          ctx.moveTo(rx, bodyY);
          ctx.lineTo(rx + fiW, bodyY);
          ctx.lineTo(rx, bodyY + bodyH);
          ctx.closePath();
          ctx.fill();
          ctx.strokeStyle = 'rgba(255,255,255,0.65)';
          ctx.lineWidth = 1.2;
          ctx.beginPath();
          ctx.moveTo(rx, bodyY + bodyH);
          const curve = clip.fade_in_curve || 0;
          for (let i = 1; i <= 16; i++) {
            const t = i / 16;
            ctx.lineTo(rx + fiW * t, bodyY + bodyH * (1 - fadeCurveValue(t, curve)));
          }
          ctx.stroke();
          if (fiW >= 12) ctx.fillRect(rx + fiW / 2 - 3, bodyY + bodyH * (0.5 - curve * 0.25) - 3, 6, 6);
        }
        if (foTicks > 40) {
          const foW = Math.min(rw * 0.5, (foTicks / cl) * rw);
          const rightX = rx + rw;
          ctx.fillStyle = 'rgba(7, 10, 18, 0.52)';
          ctx.beginPath();
          ctx.moveTo(rightX, bodyY);
          ctx.lineTo(rightX - foW, bodyY);
          ctx.lineTo(rightX, bodyY + bodyH);
          ctx.closePath();
          ctx.fill();
          ctx.strokeStyle = 'rgba(255,255,255,0.65)';
          ctx.lineWidth = 1.2;
          ctx.beginPath();
          ctx.moveTo(rightX - foW, bodyY);
          const curve = clip.fade_out_curve || 0;
          for (let i = 1; i <= 16; i++) {
            const t = i / 16;
            ctx.lineTo(rightX - foW + foW * t, bodyY + bodyH * (1 - fadeCurveValue(1 - t, curve)));
          }
          ctx.stroke();
          if (foW >= 12) ctx.fillRect(rightX - foW / 2 - 3, bodyY + bodyH * (0.5 - curve * 0.25) - 3, 6, 6);
        }

        if (this.warpView) {
          ctx.fillStyle = '#fbbf24';
          for (const marker of clip.warp?.markers || []) {
            const x = this._tickToLogicalX(this._warpMarkerTick(clip, marker)) - scrollLeft;
            ctx.fillRect(x - 1, bodyY, 2, bodyH);
            ctx.fillRect(x - 4, bodyY, 8, 7);
          }
        }
        // Clip Gain pill in bottom-left (just like Pro Tools' "+0 dB" region gain badge!)
        if (cwVis > 46 && rx >= gx - 8) {
          const gDb = Number(clip.gain_db) || 0;
          const gText = `${gDb > 0 ? '+' : ''}${gDb.toFixed(1)} dB`;
          ctx.fillStyle = 'rgba(9, 12, 20, 0.78)';
          ctx.fillRect(rx + 4, bodyY + bodyH - 14, 44, 12);
          ctx.font = '600 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
          ctx.fillStyle = gDb === 0 ? '#cbd5e1' : (gDb > 0 ? '#fbbf24' : '#38bdf8');
          ctx.fillText(gText, rx + 7, bodyY + bodyH - 5);
        }
      } else {
        // Inline MIDI Notes Preview (like Track 11 Pad.01 in Pro Tools!)
        const cNotes = this._notesByClip.get(clip.id) || [];
        if (cNotes.length) {
          let loP = 127;
          let hiP = 0;
          for (const n of cNotes) {
            if (n.pitch < loP) loP = n.pitch;
            if (n.pitch > hiP) hiP = n.pitch;
          }
          const span = Math.max(12, hiP - loP + 4);
          ctx.fillStyle = isMuted ? 'rgba(148,163,184,0.45)' : '#f8fafc';
          for (const n of cNotes) {
            const tick = patternTick(clip, n);
            if (tick < 0 || tick >= cl) continue;
            const nx = rx + (tick / this.ticksPerBar) * this.barWidth;
            const length = Math.min(n.length_ticks || 120, cl - tick);
            const nw = Math.max(2, (length / this.ticksPerBar) * this.barWidth);
            if (nx + nw < cx0 || nx > cx1) continue;
            const normP = (n.pitch - loP + 2) / span;
            const ny = bodyY + bodyH - 5 - normP * (bodyH - 10);
            ctx.fillRect(nx, ny, nw, 3);
          }
        }
      }
    }

    // Paint after both waveforms. Preserve the true fade phase at viewport edges.
    ctx.save();
    ctx.lineWidth = 1.5;
    for (const regions of audioLanes.values()) {
      regions.sort((a, b) => a.start - b.start);
      for (let i = 0; i < regions.length; i++) {
        const { end, bodyY, bodyH } = regions[i];
        for (let j = i + 1; j < regions.length && regions[j].start < end; j++) {
          const left = regions[j].start;
          const width = Math.min(end, regions[j].end) - left;
          if (width <= 0) continue;
          ctx.fillStyle = 'rgba(6,15,30,0.46)';
          ctx.fillRect(left, bodyY, width, bodyH);
          for (const rising of [true, false]) {
            ctx.beginPath();
            for (let k = 0; k <= 40; k++) {
              const phase = k * Math.PI / 80;
              const gain = rising ? Math.sin(phase) : Math.cos(phase);
              const x = left + width * k / 40;
              const y = bodyY + 2 + (1 - gain) * (bodyH - 4);
              if (k) ctx.lineTo(x, y);
              else ctx.moveTo(x, y);
            }
            ctx.strokeStyle = rising ? '#a5f3fc' : '#fde68a';
            ctx.stroke();
          }
        }
      }
    }
    ctx.restore();

    // 4. Per-Track Automation Curves Overlaid Directly on Waveforms (like Track 12 LeadVoxENG!)
    for (const lane of this.automation) {
      if (!lane || lane.enabled === false || !Array.isArray(lane.points) || !lane.points.length) continue;
      const laneIdx = laneIdxByTrack.get(lane.track_id);
      if (laneIdx === undefined || laneIdx < firstVisLane || laneIdx > lastVisLane) continue;
      const viewMode = this._activeLaneParam(lane.track_id);
      // Show curve when track lane is explicitly set to this param, OR when Pencil tool is active on selected track
      const showBold = viewMode === lane.param || (this.activeTool === 'pencil' && lane.param === this.activeParam && lane.track_id === this.selectedTrackId);
      const sub = this._trackRows?.[laneIdx]?.sub.find(row => row.lane === lane);
      if (!showBold && !sub) continue;

      const vy = (sub?.top ?? this._laneTop(laneIdx)) - scrollTop;
      const innerTop = vy + 15;
      const innerH = (sub?.height ?? this.laneHeight) - 22;
      const pts = lane.points;

      // Subtle darkened veil so automation curve pops cleanly over waveform
      ctx.fillStyle = 'rgba(8, 11, 18, 0.34)';
      ctx.fillRect(gx, innerTop, cssW - gx, innerH);

      ctx.strokeStyle = '#f8fafc';
      ctx.lineWidth = 2;
      ctx.beginPath();
      const firstX = this._tickToLogicalX(pts[0].tick) - scrollLeft;
      const firstY = innerTop + (1 - valueToNorm(lane.param, pts[0].value)) * innerH;
      ctx.moveTo(Math.max(gx, firstX), firstY);
      if (firstX > gx) ctx.lineTo(firstX, firstY);
      for (let p = 0; p < pts.length; p += 1) {
        const pt = pts[p];
        const x = this._tickToLogicalX(pt.tick) - scrollLeft;
        const y = innerTop + (1 - valueToNorm(lane.param, pt.value)) * innerH;
        if (p === 0) {
          ctx.lineTo(x, y);
        } else {
          const prev = pts[p - 1];
          const px0 = this._tickToLogicalX(prev.tick) - scrollLeft;
          const py0 = innerTop + (1 - valueToNorm(lane.param, prev.value)) * innerH;
          this._drawCurveSegment(ctx, px0, py0, x, y, prev, pt, innerTop, innerH, lane.param);
        }
      }
      const lastPt = pts[pts.length - 1];
      const lastY = innerTop + (1 - valueToNorm(lane.param, lastPt.value)) * innerH;
      ctx.lineTo(cssW, lastY);
      ctx.stroke();

      // White-bordered dark breakpoint dots (exact Pro Tools look!)
      for (const pt of pts) {
        const x = this._tickToLogicalX(pt.tick) - scrollLeft;
        if (x < gx - 4 || x > cssW + 4) continue;
        const y = innerTop + (1 - valueToNorm(lane.param, pt.value)) * innerH;
        ctx.beginPath();
        ctx.arc(x, y, 3.5, 0, Math.PI * 2);
        ctx.fillStyle = '#0c1018';
        ctx.fill();
        ctx.strokeStyle = '#f8fafc';
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
    }

    ctx.restore();

    // 6. 5 Stacked Pro Tools Rulers at Top (Sticky)
    // Ruler 1: Bars|Beats (0..22)
    ctx.fillStyle = '#181e2c';
    ctx.fillRect(gx, 0, cssW - gx, 22);
    // Ruler 2: Min:Secs (22..40)
    ctx.fillStyle = '#131824';
    ctx.fillRect(gx, 22, cssW - gx, 18);
    // Ruler 3: Tempo (40..54)
    ctx.fillStyle = '#161b26';
    ctx.fillRect(gx, 40, cssW - gx, 14);
    // Ruler 4: Chords (54..72 — iconic subtle dark Pro Tools olive-green chord lane!)
    ctx.fillStyle = '#1e2c1c';
    ctx.fillRect(gx, 54, cssW - gx, 18);
    // Ruler 5: Markers (72..90)
    ctx.fillStyle = '#141926';
    ctx.fillRect(gx, 72, cssW - gx, 18);

    // Ruler dividers
    ctx.fillStyle = 'rgba(255,255,255,0.08)';
    for (const ry of [21, 39, 53, 71, 89]) {
      ctx.fillRect(gx, ry, cssW - gx, 1);
    }

    const textW = (txt) => (typeof ctx.measureText === 'function' ? ctx.measureText(txt).width : String(txt).length * 6.2);
    // Adaptive Bars|Beats & unambiguous Time (h·m·s) labels with zero overlap at ANY zoom!
    const LABEL_STEPS = [1, 2, 4, 8, 16, 32, 64, 128, 240, 480, 960, 1920];
    const labelStep = LABEL_STEPS.find((s) => s * this.barWidth >= 82) || 1920;
    ctx.font = '600 11px ui-monospace, SFMono-Regular, Menlo, monospace';
    let lastLabelRight = -Infinity;
    for (let b = Math.floor(firstVisBar / labelStep) * labelStep; b <= lastVisBar; b += labelStep) {
      const tick = this.timeMap.barToTick(b);
      const vx = this._tickToLogicalX(tick) - scrollLeft;
      if (vx < gx - 4 || vx > cssW + 4) continue;
      ctx.fillStyle = 'rgba(255,255,255,0.26)';
      ctx.fillRect(Math.round(vx), 13, 1, 8);
      ctx.fillStyle = 'rgba(255,255,255,0.18)';
      ctx.fillRect(Math.round(vx), 33, 1, 6);
      if (vx < lastLabelRight + 6) continue;
      const barTxt = `Bar ${b + 1}.1`;
      const timeTxt = formatRulerTime(this.timeMap.tickToSeconds(tick));
      const colW = Math.max(textW(barTxt), textW(timeTxt));
      if (vx + 4 + colW > cssW) continue;
      ctx.fillStyle = '#dbe4f3';
      ctx.fillText(barTxt, vx + (b === 0 ? 15 : 4), 15);
      ctx.fillStyle = '#93c5fd';
      ctx.fillText(timeTxt, vx + 4, 34);
      lastLabelRight = vx + 4 + colW;
    }

    // Tempo + Total Session Length readout
    ctx.font = '500 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillStyle = '#94a3b8';
    const totalDurStr = formatRulerTime(this.timeMap.tickToSeconds(this.totalTicks));
    const tempo = Math.round(this.timeMap.bpmAtTick(visStartTick) * 100) / 100;
    ctx.fillText(`Tempo: ♩${tempo} BPM  ·  Length: ${totalDurStr} (${this.totalBars} bars)`, gx + 8, 50);
    if (this.tempoMap.length || this.meterMap.length) {
      ctx.fillStyle = '#f7c36a';
      for (const point of this.tempoMap) {
        const x = this._tickToLogicalX(point.tick) - scrollLeft;
        if (x > gx + 260 && x < cssW) ctx.fillText(point.bpm + ' BPM', x, 50);
      }
      for (const point of this.timeMap.meters) {
        const x = this._tickToLogicalX(point.tick) - scrollLeft;
        if (x > gx + 260 && x < cssW) ctx.fillText(point.numerator + '/' + point.denominator, x, 43);
      }
    }

    // Chords & Markers flags with collision culling so labels NEVER pile up!
    this._markerHits.length = 0;
    const chordMarkers = this._chords;
    const secMarkers = this._sections;

    ctx.font = '700 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    let lastChordRight = gx - 10;
    for (const cm of chordMarkers) {
      const mx = this._tickToLogicalX(cm.tick) - scrollLeft;
      if (mx < gx - 50 || mx > cssW + 20) continue;
      const boxW = Math.max(32, textW(cm.name) + 10);
      if (mx < lastChordRight + 4) continue;
      ctx.fillStyle = 'rgba(132, 204, 22, 0.26)';
      ctx.fillRect(mx, 55, boxW, 15);
      ctx.fillStyle = '#bef264';
      ctx.fillText(cm.name, mx + 5, 66);
      lastChordRight = mx + boxW;
      this._markerHits.push({ chord: true, left: mx, right: lastChordRight, marker: cm });
    }

    // Prioritize ACT markers when zoomed out so major chapters always show cleanly!
    const overviewMarkers = this.barWidth < 3
      ? secMarkers.filter((m) => /^ACT\b/i.test(m.name || ''))
      : secMarkers;
    const drawMarkers = overviewMarkers.length ? overviewMarkers : secMarkers;
    let lastMarkerRight = gx - 10;
    ctx.font = '600 9.5px ui-sans-serif, system-ui, sans-serif';
    for (const sm of drawMarkers) {
      const mx = this._tickToLogicalX(sm.tick) - scrollLeft;
      if (mx < gx - 60 || mx > cssW + 20) continue;
      const mc = /^ACT\b/i.test(sm.name || '') ? '#38bdf8' : (sm.color || '#f59e0b');
      // Subtle vertical marker hairline through lanes
      ctx.strokeStyle = hexToRgba(mc, /^ACT\b/i.test(sm.name || '') ? 0.36 : 0.18);
      ctx.lineWidth = /^ACT\b/i.test(sm.name || '') ? 1.2 : 1;
      ctx.beginPath();
      ctx.moveTo(Math.round(mx) + 0.5, this.rulerHeight);
      ctx.lineTo(Math.round(mx) + 0.5, cssH);
      ctx.stroke();

      if (mx < lastMarkerRight + 10) continue;
      ctx.fillStyle = mc;
      ctx.beginPath();
      ctx.moveTo(mx, 75);
      ctx.lineTo(mx + 5, 80);
      ctx.lineTo(mx, 86);
      ctx.lineTo(mx - 5, 80);
      ctx.closePath();
      ctx.fill();
      ctx.fillStyle = /^ACT\b/i.test(sm.name || '') ? '#f8fafc' : '#e2e8f0';
      ctx.fillText(sm.name, mx + 8, 84);
      lastMarkerRight = mx + 8 + textW(sm.name);
      this._markerHits.push({ chord: false, left: mx - 5, right: lastMarkerRight, marker: sm });
    }

    // 7. Embedded Gutter (only when used standalone without external HTML Track Headers)
    if (gx > 0) {
      ctx.fillStyle = '#111622';
      ctx.fillRect(0, 0, gx, cssH);
      ctx.fillStyle = '#181e2c';
      ctx.fillRect(0, 0, gx, this.rulerHeight);
      ctx.font = '700 9px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillStyle = '#94a3b8';
      ctx.fillText('BARS|BEATS', 8, 15);
      ctx.fillText('TIME (H:M:S)', 8, 34);
      ctx.fillText('TEMPO', 8, 50);
      ctx.fillText('CHORDS', 8, 66);
      ctx.fillText('MARKERS', 8, 84);
      for (let i = firstVisLane; i <= lastVisLane; i += 1) {
        const tr = this.tracks[i];
        const vy = this._laneTop(i) - scrollTop;
        ctx.fillStyle = tr.id === this.selectedTrackId ? '#1b2436' : '#121724';
        ctx.fillRect(0, vy, gx - 1, this.laneHeight - 1);
        ctx.fillStyle = tr.color || '#38bdf8';
        ctx.fillRect(0, vy, 4, this.laneHeight - 1);
        ctx.font = '600 11px ui-sans-serif, system-ui, sans-serif';
        ctx.fillStyle = '#e2e8f0';
        ctx.fillText((tr.name || tr.id).slice(0, 14), 10, vy + 22);
      }
      ctx.fillStyle = 'rgba(255,255,255,0.12)';
      ctx.fillRect(gx - 1, 0, 1, cssH);
    }

  }

  _drawDragGhost(ctx, scrollLeft, scrollTop) {
    const d = this._drag;
    if (!d) return;
    if (d.kind === 'marquee' && d.curTick != null) {
      const x = this._tickToLogicalX(Math.min(d.anchorTick, d.curTick)) - scrollLeft;
      const y = this._laneTop(Math.min(d.anchorLane, d.curLane)) - scrollTop;
      const w = Math.abs(d.curTick - d.anchorTick) / this.ticksPerBar * this.barWidth;
      const h = this._laneTop(Math.max(d.anchorLane, d.curLane)) - scrollTop + this.laneHeight - y;
      ctx.fillStyle = 'rgba(56,189,248,0.12)';
      ctx.strokeStyle = '#7dd3fc';
      ctx.fillRect(x, y, w, h);
      ctx.strokeRect(x, y, w, h);
      return;
    }
    if (!d.clip) return;
    if (d.kind === 'comp') {
      const sub = this._trackRows?.flatMap(row => row.sub).find(row => row.clip?.id === d.clip.id);
      if (sub) {
        const x = this._tickToLogicalX(Math.min(d.anchorTick, d.curTick)) - scrollLeft;
        const width = Math.max(2, Math.abs(d.curTick - d.anchorTick) / this.ticksPerBar * this.barWidth);
        ctx.fillStyle = 'rgba(251,191,36,0.35)';
        ctx.fillRect(x, sub.top - scrollTop, width, sub.height);
      }
      return;
    }
    const lane = this._laneIdxByTrack.get(d.previewTrackId ?? d.clip.track_id);
    if (lane == null) return;
    const x = this._tickToLogicalX(d.previewStart ?? d.clip.start_tick ?? 0) - scrollLeft;
    const y = this._laneTop(lane) - scrollTop + 3;
    const ticks = d.previewLen ?? d.clip.length_ticks ?? this.ticksPerBar;
    const w = Math.max(2, ticks * this.barWidth / this.ticksPerBar);
    const h = this.laneHeight - 6;
    ctx.strokeStyle = '#e0f2fe';
    ctx.lineWidth = 1.5;
    ctx.fillStyle = 'rgba(56,189,248,0.24)';
    ctx.fillRect(x, y, w, h);
    ctx.strokeRect(x, y, w, h);
    if (d.kind === 'move' && this.selectedClipIds.size > 1) {
      const delta = d.previewStart - d.origStart;
      for (const clip of this.clips) {
        if (clip.id === d.clip.id || !this.selectedClipIds.has(clip.id)) continue;
        const targetId = clip.track_id === d.origTrackId ? d.previewTrackId : clip.track_id;
        const laneIndex = this._laneIdxByTrack.get(targetId);
        if (laneIndex == null) continue;
        const start = this._tickToLogicalX(Math.max(0, (clip.start_tick || 0) + delta)) - scrollLeft;
        const top = this._laneTop(laneIndex) - scrollTop + 3;
        const width = clip.length_ticks / this.ticksPerBar * this.barWidth;
        ctx.fillRect(start, top, width, h);
        ctx.strokeRect(start, top, width, h);
      }
    }
    if (d.kind === 'fade_in' || d.kind === 'fade_out') {
      ctx.beginPath();
      ctx.moveTo(x, y + h);
      if (d.kind === 'fade_in') ctx.lineTo(x + d.previewFi / ticks * w, y + 15);
      else {
        ctx.moveTo(x + w - d.previewFo / ticks * w, y + 15);
        ctx.lineTo(x + w, y + h);
      }
      ctx.stroke();
    }
    if (d.kind === 'clip_gain') {
      ctx.fillStyle = '#07101a';
      ctx.fillRect(x + 3, y + h - 18, 64, 16);
      ctx.fillStyle = '#e0f2fe';
      ctx.font = 'bold 11px monospace';
      ctx.fillText(`${d.previewGain.toFixed(1)} dB`, x + 6, y + h - 6);
    }
  }

  _drawOverlay(ctx, cssW, cssH) {
    const gx = this.gutterWidth;
    const scrollLeft = this._scrollLeft;
    const scrollTop = this._scrollTop;
    const [firstVisLane, lastVisLane] = this._visibleLanes(scrollTop, cssH);
    ctx.save();
    ctx.beginPath();
    ctx.rect(gx, this.rulerHeight, cssW - gx, cssH - this.rulerHeight);
    ctx.clip();
    this._drawDragGhost(ctx, scrollLeft, scrollTop);
    // 5. Pro Tools Red Range Selection Overlay (like Track 9 in screenshot!)
    if (this.selection && this.selection.endTick > this.selection.startTick) {
      const sx0 = Math.max(gx, this._tickToLogicalX(this.selection.startTick) - scrollLeft);
      const sx1 = Math.min(cssW, this._tickToLogicalX(this.selection.endTick) - scrollLeft);
      if (sx1 > sx0) {
        for (let i = firstVisLane; i <= lastVisLane; i += 1) {
          const tr = this.tracks[i];
          if (this.selection.trackIds?.size && !this.selection.trackIds.has(tr.id)) continue;
          const vy = this._laneTop(i) - scrollTop;
          ctx.fillStyle = 'rgba(244, 63, 94, 0.28)';
          ctx.fillRect(sx0, vy + 2, sx1 - sx0, this.laneHeight - 4);
          ctx.strokeStyle = 'rgba(244, 63, 94, 0.85)';
          ctx.lineWidth = 1;
          ctx.strokeRect(sx0 + 0.5, vy + 2.5, sx1 - sx0 - 1, this.laneHeight - 5);
        }
      }
    }

    // Split/Razor hover preview vertical red hairline
    if (this.activeTool === 'split' && this._hoverX >= gx && this._hoverY >= this.rulerHeight) {
      const snapT = this._snapTick(this._logicalXToTick(this._hoverX + scrollLeft));
      const cutX = Math.round(this._tickToLogicalX(snapT) - scrollLeft) + 0.5;
      ctx.strokeStyle = 'rgba(244, 63, 94, 0.9)';
      ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(cutX, this.rulerHeight);
      ctx.lineTo(cutX, cssH);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    ctx.restore();

    // Loop Region Brace in Bars|Beats ruler
    if (this.loopRegion && this.loopRegion.endTick > this.loopRegion.startTick) {
      const lx0 = Math.max(gx, this._tickToLogicalX(this.loopRegion.startTick) - scrollLeft);
      const lx1 = Math.min(cssW, this._tickToLogicalX(this.loopRegion.endTick) - scrollLeft);
      if (lx1 > lx0) {
        ctx.fillStyle = 'rgba(16, 185, 129, 0.28)';
        ctx.fillRect(lx0, 1, lx1 - lx0, 20);
        ctx.fillStyle = '#10b981';
        ctx.fillRect(lx0, 1, lx1 - lx0, 3);
      }
    }

    const activeTick = this.visualTick;
    const phX = this._tickToLogicalX(activeTick) - scrollLeft;
    const isScrubbing = this.scrubTick !== null;
    if (phX >= gx - 12 && phX <= cssW + 12) {
      const phColor = isScrubbing ? '#7dd3fc' : (this.isPlaying ? '#22d3ee' : '#fb5370');
      const halfW = (this._hoverPlayhead || isScrubbing) ? 13 : 11;

      // Subtle glow behind grab handle on hover/scrub
      if (this._hoverPlayhead || isScrubbing) {
        ctx.fillStyle = hexToRgba(phColor, 0.28);
        ctx.fillRect(phX - halfW - 3, 0, (halfW + 3) * 2, 23);
      }

      // The hit area extends past the cap, down through the tempo row.
      ctx.fillStyle = phColor;
      ctx.beginPath();
      ctx.moveTo(phX - halfW, 1);
      ctx.lineTo(phX + halfW, 1);
      ctx.lineTo(phX + halfW, 13);
      ctx.lineTo(phX, 22);
      ctx.lineTo(phX - halfW, 13);
      ctx.closePath();
      ctx.fill();
      ctx.strokeStyle = '#070a10';
      ctx.lineWidth = 1;
      ctx.stroke();

      // Tactile 3-bar grip ridges inside scrub cap
      ctx.fillStyle = 'rgba(7, 10, 16, 0.55)';
      for (const dx of [-3, 0, 3]) {
        ctx.fillRect(Math.round(phX + dx) - 0.5, 4, 1, 7);
      }

      // Whole device pixels and dark edges keep the head legible over bright clips.
      const { dpr } = this._size;
      const x = Math.round((phX - 1) * dpr) / dpr;
      const line = Math.round(2 * dpr) / dpr;
      const edge = 1 / dpr;
      ctx.fillStyle = '#050912';
      ctx.fillRect(x - edge, 22, line + 2 * edge, cssH - 22);
      ctx.fillStyle = phColor;
      ctx.fillRect(x, 22, line, cssH - 22);
    }

    if (isScrubbing) {
      const bar = this.timeMap.barAtTick(activeTick) + 1;
      const { ticksPerBeat } = this.timeMap.meterAtTick(activeTick);
      const beat = Math.floor((activeTick - this.timeMap.barToTick(bar - 1)) / ticksPerBeat) + 1;
      const ms = Math.floor(this.timeMap.tickToSeconds(activeTick) * 1000);
      const time = `${Math.floor(ms / 3600000)}h ${String(Math.floor(ms / 60000) % 60).padStart(2, '0')}m ${String(Math.floor(ms / 1000) % 60).padStart(2, '0')}.${String(ms % 1000).padStart(3, '0')}s`;
      const section = sectionAt(this._sections, activeTick);
      let hud = `Bar ${bar}.${beat} · ${time}`;
      ctx.font = '700 11px ui-monospace, SFMono-Regular, Menlo, monospace';
      if (section && (hud.length + section.length + 3) * 7 + 36 < cssW - gx) hud += ' · ' + section;
      const hudW = Math.min(cssW - gx - 6, Math.ceil(ctx.measureText?.(hud)?.width || hud.length * 6.7) + 14);
      const hudX = Math.max(gx + 3, Math.min(cssW - hudW - 3, phX + hudW + 17 > cssW ? phX - hudW - 14 : phX + 14));
      ctx.fillStyle = 'rgba(7, 12, 22, 0.94)';
      ctx.fillRect(hudX, 24, hudW, 20);
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 1;
      ctx.strokeRect(hudX + 0.5, 24.5, hudW - 1, 19);
      ctx.fillStyle = '#e0f2fe';
      ctx.fillText(hud, hudX + 7, 37, Math.max(1, hudW - 14));
    }
  }

  _drawMinimapStatic(ctx, cssW, cssH) {
    // Dark recessed overview track
    ctx.fillStyle = '#080c14';
    ctx.fillRect(0, 0, cssW, cssH);

    const totalTicks = Math.max(this.ticksPerBar, this.totalTicks);
    const totalSec = this.timeMap.tickToSeconds(totalTicks);

    // Subtle alternating Act bands
    const actMarkers = this._sections.filter(m => /^ACT\b/i.test(m.name || ''));
    for (let i = 0; i < actMarkers.length; i += 1) {
      const x0 = (actMarkers[i].tick / totalTicks) * cssW;
      const x1 = i + 1 < actMarkers.length ? (actMarkers[i + 1].tick / totalTicks) * cssW : cssW;
      if (i % 2 === 1) {
        ctx.fillStyle = 'rgba(255,255,255,0.035)';
        ctx.fillRect(x0, 0, x1 - x0, cssH);
      }
      ctx.fillStyle = 'rgba(56,189,248,0.28)';
      ctx.fillRect(Math.round(x0), 0, 1, cssH);
    }

    // Miniature staggered clips across all playable audio/midi lanes
    const playableTracks = this.tracks.filter((t) => t.kind !== 'bus' && t.kind !== 'aux');
    const rowMap = new Map(playableTracks.map((t, idx) => [t.id, idx]));
    const rows = Math.max(1, playableTracks.length);
    const topPad = 10;
    const bodyH = Math.max(8, cssH - topPad - 2);
    const rowH = bodyH / rows;
    for (const clip of this.clips) {
      if (!clip || clip.muted) continue;
      const rIdx = rowMap.get(clip.track_id);
      if (rIdx === undefined) continue;
      const tr = playableTracks[rIdx];
      const x = ((Number(clip.start_tick) || 0) / totalTicks) * cssW;
      const w = Math.max(1.5, ((Number(clip.length_ticks) || this.ticksPerBar) / totalTicks) * cssW);
      ctx.fillStyle = hexToRgba(tr.color || '#38bdf8', 0.78);
      ctx.fillRect(x, topPad + rIdx * rowH, w, Math.max(1, rowH - 0.5));
    }

    // Top time landmarks (0m, 30m, 1h, 1h30m, ... or 5 evenly spaced marks)
    ctx.font = '600 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillStyle = '#94a3b8';
    const marks = Math.max(1, Math.min(Math.floor(cssW / 88), totalSec >= 3600 ? 6 : 4));
    const mmTextW = (txt) => (typeof ctx.measureText === 'function' ? ctx.measureText(txt).width : String(txt).length * 5.5);
    for (let i = 0; i <= marks; i += 1) {
      const frac = i / marks;
      const lbl = formatDurationCompact(this.timeMap.tickToSeconds(frac * totalTicks));
      const tx = i === marks ? cssW - mmTextW(lbl) - 3 : Math.max(3, frac * cssW + 3);
      ctx.fillText(lbl, tx, 8);
    }

  }

  _drawMinimapOverlay(ctx, cssW, cssH) {
    const totalTicks = this.totalTicks;
    if (this.scrollEl) {
      const { left: vx0, width: vw } = this._minimapFrame(cssW);
      ctx.fillStyle = 'rgba(56, 189, 248, 0.16)';
      ctx.fillRect(vx0, 1, vw, cssH - 2);
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 1.4;
      ctx.strokeRect(vx0 + 0.5, 1.5, Math.max(8, vw - 1), cssH - 3);
    }

    // Live playhead needle inside minimap
    const activeTick = this.visualTick;
    const px = Math.max(1, Math.min(cssW - 1, (activeTick / totalTicks) * cssW));
    ctx.fillStyle = this.isScrubbing ? '#7dd3fc' : this.isPlaying ? '#22d3ee' : '#fb5370';
    ctx.fillRect(Math.round(px) - 1, 0, 2, cssH);
  }
}
