// Pro Tools-Class Virtualized Multi-Track Edit Timeline (Canvas2D).
// Features:
// - 5 Stacked Rulers (Bars|Beats + Loop Brace, Min:Secs, Tempo, Chords, Markers)
// - High-res Audio Waveform Regions (instant precomputed peaks -> full decoded buffer peaks)
// - Inline MIDI note previews on MIDI clips, Fade-In/Out curves, Clip Gain badges, loop notches
// - Per-track Automation curves overlaid directly on waveforms with white-bordered nodes
// - Full Pro Edit Tools: Smart, Selector (Range), Grabber (Move), Trim, Split (Razor), Pencil
// - GRID / SLIP snap modes, 1:1 vertical scroll lock with external Track Headers, strict CSP compliant.

import { patternTick } from './piano_roll.js';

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

export function formatBarBeatTick(tick) {
  const t = Math.max(0, Math.round(Number(tick) || 0));
  const bar = Math.floor(t / TICKS_PER_BAR) + 1;
  const rem = t % TICKS_PER_BAR;
  const beat = Math.floor(rem / 480) + 1;
  const sub = rem % 480;
  return `${String(bar).padStart(2, '0')}| ${beat}| ${String(sub).padStart(3, '0')}`;
}

export function computeViewportCanvasSize(viewportW, viewportH, dpr = 1) {
  const safeDpr = Math.max(1, Math.min(2, Number(dpr) || 1));
  const cssW = Math.max(320, Math.min(MAX_VIEWPORT_CANVAS_CSS, Math.round(Number(viewportW) || 720)));
  const cssH = Math.max(200, Math.min(MAX_VIEWPORT_CANVAS_CSS, Math.round(Number(viewportH) || 260)));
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

export class ArrangementTimeline {
  constructor(canvas, scrollEl, callbacks = {}) {
    this.canvas = canvas;
    this.scrollEl = scrollEl;
    this.spacerEl = scrollEl?.querySelector?.('.arrange-spacer') || null;
    this.minimapCanvas = callbacks.minimapCanvas || null;

    this.onSeekBar = callbacks.onSeekBar || null;
    this.onSeekTick = callbacks.onSeekTick || null;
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
    this.getPeaks = callbacks.getPeaks || null;

    this.tracks = [];
    this.clips = [];
    this.notes = [];
    this.audioRefs = new Map();
    this.automation = [];
    this.markers = [];
    this.trackViews = new Map(); // trackId -> 'waveform' | paramName

    this.selectedTrackId = null;
    this.selectedClipId = null;
    this.activeParam = 'lowpass_hz';
    this.activeTool = 'smart'; // 'smart' | 'selector' | 'grabber' | 'trim' | 'split' | 'pencil'
    this.editMode = 'grid'; // 'grid' | 'slip'
    this.gridTicks = 480; // 1/4 note default

    this.bpm = 128;
    this.totalBars = 32;
    this.barWidth = 44;
    this.laneHeight = LANE_HEIGHT;
    this.rulerHeight = RULER_HEIGHT;
    // External HTML track headers sit to the left; gutterWidth = 0 keeps canvas 100% timeline!
    this.gutterWidth = callbacks.embeddedGutter ? 112 : 0;

    this.playheadStep = -1;
    this.cursorTick = 0;
    this.selection = null; // { startTick, endTick, trackIds: Set<string> }
    this.loopRegion = null; // { startTick, endTick }

    this._hoverX = -1;
    this._hoverY = -1;
    this._hoverPlayhead = false;
    this._drag = null;
    this._minimapDrag = null;
    this._lastClick = { time: 0, clipId: null };

    this._bindInput();
    this._bindMinimap();
  }

  minBarWidth() {
    const avail = Math.max(320, (this.scrollEl?.clientWidth || 720) - this.gutterWidth - 16);
    return Math.max(0.04, Math.min(4, avail / Math.max(4, this.totalBars)));
  }

  getVisibleDurationSec() {
    const avail = Math.max(320, (this.scrollEl?.clientWidth || 720) - this.gutterWidth);
    const visBars = avail / Math.max(0.04, this.barWidth);
    return visBars * ((4 * 60) / Math.max(20, this.bpm));
  }

  _logicalWidth() {
    return Math.max(
      this.scrollEl?.clientWidth || 640,
      Math.ceil(this.gutterWidth + this.totalBars * this.barWidth + 48),
    );
  }

  _logicalHeight() {
    return Math.max(
      this.scrollEl?.clientHeight || 260,
      this.rulerHeight + Math.max(1, this.tracks.length) * this.laneHeight + 40,
    );
  }

  _syncSpacer() {
    if (!this.spacerEl) return;
    this.spacerEl.style.width = `${this._logicalWidth()}px`;
    this.spacerEl.style.height = `${this._logicalHeight()}px`;
  }

  resetViewState() {
    this.cursorTick = 0;
    this.playheadStep = -1;
    this.selection = null;
    this.loopRegion = null;
    this.selectedClipId = null;
    this._drag = null;
    this._lastClick = { time: 0, clipId: null };
    this.scrollEl.scrollLeft = 0;
    this.scrollEl.scrollTop = 0;
  }

  setState({ tracks, clips, notes, audioRefs, automation, markers, trackViews, selectedTrackId, selectedClipId, bpm, totalBars, loopRegion }) {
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
    if (bpm !== undefined) this.bpm = Math.max(20, Number(bpm) || 128);
    if (totalBars !== undefined) this.totalBars = Math.max(4, Number(totalBars) || 16);
    if (loopRegion !== undefined) this.loopRegion = loopRegion;
    this._syncSpacer();
    this.draw();
  }

  setTool(tool) {
    if (['smart', 'selector', 'grabber', 'trim', 'split', 'pencil'].includes(tool)) {
      this.activeTool = tool;
      this.draw();
    }
  }

  setEditMode(mode) {
    this.editMode = mode === 'slip' ? 'slip' : 'grid';
    this.draw();
  }

  setGridTicks(ticks) {
    const val = Number(ticks);
    if (Number.isFinite(val) && val >= 60) {
      this.gridTicks = Math.round(val);
      this.draw();
    }
  }

  setParam(param) {
    if (Object.hasOwn(AUTOMATION_META, param)) {
      this.activeParam = param;
      this.draw();
    }
  }

  setZoom(pxPerBar, anchorViewX = null) {
    const prevBw = this.barWidth;
    const minBw = this.minBarWidth();
    const nextBw = Math.max(minBw, Math.min(960, Number(pxPerBar) || minBw));
    const scrollEl = this.scrollEl;
    const viewW = scrollEl?.clientWidth || 720;
    const activeTick = this.playheadStep >= 0 ? this.playheadStep * 120 : this.cursorTick;
    let anchorX = anchorViewX;
    let anchorTick = activeTick;
    if (scrollEl) {
      if (anchorX === null || !Number.isFinite(anchorX)) {
        const phViewX = this.gutterWidth + (activeTick / TICKS_PER_BAR) * prevBw - scrollEl.scrollLeft;
        if (phViewX >= this.gutterWidth && phViewX <= viewW) {
          anchorX = phViewX;
          anchorTick = activeTick;
        } else {
          anchorX = this.gutterWidth + (viewW - this.gutterWidth) * 0.5;
          anchorTick = this._logicalXToTick(scrollEl.scrollLeft + anchorX);
        }
      } else {
        anchorTick = this._logicalXToTick(scrollEl.scrollLeft + anchorX);
      }
    }
    this.barWidth = nextBw;
    this._syncSpacer();
    if (scrollEl && Number.isFinite(anchorX)) {
      const targetScroll = Math.max(0, this.gutterWidth + (anchorTick / TICKS_PER_BAR) * nextBw - anchorX);
      scrollEl.scrollLeft = Math.min(Math.max(0, scrollEl.scrollWidth - viewW), targetScroll);
    }
    this.draw();
    this.onViewChange?.();
  }

  fitWidth() {
    const avail = Math.max(320, (this.scrollEl?.clientWidth || 720) - this.gutterWidth - 16);
    const ideal = avail / Math.max(4, this.totalBars);
    this.barWidth = Math.max(0.04, Math.min(96, ideal));
    this._syncSpacer();
    if (this.scrollEl) this.scrollEl.scrollLeft = 0;
    this.draw();
    this.onViewChange?.();
  }

  zoomToSpanSeconds(spanSec, centerTick = null) {
    const avail = Math.max(320, (this.scrollEl?.clientWidth || 720) - this.gutterWidth - 16);
    const barSec = (4 * 60) / Math.max(20, this.bpm);
    const targetBars = Math.max(1, Number(spanSec) / barSec);
    const bw = Math.max(this.minBarWidth(), Math.min(960, avail / targetBars));
    const focusTick = centerTick !== null
      ? centerTick
      : (this.playheadStep >= 0 ? this.playheadStep * 120 : this.cursorTick);
    this.barWidth = bw;
    this._syncSpacer();
    this.scrollToTick(focusTick, 0.22);
    this.draw();
    this.onViewChange?.();
  }

  scrollToTick(tick, alignFraction = 0.22) {
    if (!this.scrollEl) return;
    const viewW = this.scrollEl.clientWidth || 720;
    const logicalX = this._tickToLogicalX(Math.max(0, tick));
    const target = Math.max(0, logicalX - this.gutterWidth - (viewW - this.gutterWidth) * alignFraction);
    this.scrollEl.scrollLeft = Math.min(Math.max(0, this.scrollEl.scrollWidth - viewW), target);
    this.draw();
    this.onViewChange?.();
  }

  setPlayhead(step) {
    this.playheadStep = step;
    if (step >= 0) this.cursorTick = Math.round(step * 120);
    if (!this.canvas || !this.scrollEl || this.scrollEl.hidden || this.canvas.offsetParent === null) return;
    this.draw();
  }

  setSelection(sel) {
    this.selection = sel;
    this.onSelectionChange?.(sel);
    this.draw();
  }

  _tickToLogicalX(tick) {
    return this.gutterWidth + (tick / TICKS_PER_BAR) * this.barWidth;
  }

  _logicalXToTick(logicalX) {
    return Math.max(0, ((logicalX - this.gutterWidth) / this.barWidth) * TICKS_PER_BAR);
  }

  _snapTick(rawTick, forceGrid = false) {
    const t = Math.max(0, rawTick);
    if (!forceGrid && this.editMode === 'slip') return Math.round(t);
    const g = Math.max(60, this.gridTicks || 480);
    return Math.max(0, Math.round(t / g) * g);
  }

  _hitTestClip(logicalX, logicalY) {
    const laneIdx = Math.floor((logicalY - this.rulerHeight) / this.laneHeight);
    if (laneIdx < 0 || laneIdx >= this.tracks.length) return null;
    const track = this.tracks[laneIdx];
    const laneTop = this.rulerHeight + laneIdx * this.laneHeight;
    const relY = logicalY - laneTop;
    const tick = this._logicalXToTick(logicalX);
    for (let i = this.clips.length - 1; i >= 0; i -= 1) {
      const c = this.clips[i];
      if (!c || c.track_id !== track.id) continue;
      const cs = Number(c.start_tick) || 0;
      const cl = Number(c.length_ticks) || TICKS_PER_BAR;
      if (tick >= cs && tick <= cs + cl) {
        const cx = this._tickToLogicalX(cs);
        const cw = Math.max(8, (cl / TICKS_PER_BAR) * this.barWidth);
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
        this.onScrollVertical?.(this.scrollEl.scrollTop);
        this.draw();
      }, { passive: true });
      if (typeof ResizeObserver === 'function') {
        this._ro = new ResizeObserver(() => this.draw());
        this._ro.observe(this.scrollEl);
      }
    }
    if (!this.canvas) return;

    const getCoords = (e) => {
      const rect = this.canvas.getBoundingClientRect();
      const vx = e.clientX - rect.left;
      const vy = e.clientY - rect.top;
      const scrollLeft = this.scrollEl?.scrollLeft || 0;
      const scrollTop = this.scrollEl?.scrollTop || 0;
      return { vx, vy, logicalX: vx + scrollLeft, logicalY: vy + scrollTop };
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
      const { vx, vy, logicalX, logicalY } = getCoords(e);
      this._hoverX = vx;
      this._hoverY = vy;
      if (this._drag) {
        this._handleDragMove(logicalX, logicalY, e, vx);
        this.draw();
        return;
      }
      const activeTick = this.playheadStep >= 0 ? this.playheadStep * 120 : this.cursorTick;
      const phX = this.gutterWidth + (activeTick / TICKS_PER_BAR) * this.barWidth - (this.scrollEl?.scrollLeft || 0);
      const nearPh = vy < 54 && Math.abs(vx - phX) <= 18;
      if (nearPh !== this._hoverPlayhead) {
        this._hoverPlayhead = nearPh;
        this.draw();
      }
      // Update cursor affordance cleanly
      if (vy < this.rulerHeight) {
        this.canvas.style.cursor = nearPh ? 'grab' : (vy >= 54 ? 'pointer' : 'ew-resize');
      } else {
        const hit = this._hitTestClip(logicalX, logicalY);
        const tool = this.activeTool === 'smart' ? this._resolveSmartSubtool(hit) : this.activeTool;
        if (tool === 'trim' || tool === 'trim_left' || tool === 'trim_right' || tool === 'fade_in' || tool === 'fade_out') {
          this.canvas.style.cursor = 'ew-resize';
        } else if (tool === 'clip_gain') {
          this.canvas.style.cursor = 'ns-resize';
        } else if (tool === 'grabber') {
          this.canvas.style.cursor = hit?.clip ? 'grab' : 'default';
        } else if (tool === 'split') {
          this.canvas.style.cursor = 'col-resize';
          this.draw();
        } else if (tool === 'pencil') {
          this.canvas.style.cursor = 'crosshair';
        } else {
          this.canvas.style.cursor = 'text';
        }
      }
    });

    this.canvas.addEventListener('pointerleave', () => {
      this._hoverX = -1;
      this._hoverY = -1;
      if (this._hoverPlayhead) {
        this._hoverPlayhead = false;
        this.draw();
      }
      if (this.activeTool === 'split') this.draw();
    });

    this.canvas.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      const { vx, vy, logicalX, logicalY } = getCoords(e);

      // 1. Stacked Rulers interaction
      if (vy < this.rulerHeight && vx >= this.gutterWidth) {
        const rawTick = this._logicalXToTick(logicalX);
        const maxTick = this.totalBars * TICKS_PER_BAR;
        const clampedRaw = Math.max(0, Math.min(maxTick, rawTick));
        const snapped = Math.min(maxTick, this._snapTick(clampedRaw, e.shiftKey ? false : true));
        const activeTick = this.playheadStep >= 0 ? this.playheadStep * 120 : this.cursorTick;
        const phX = this.gutterWidth + (activeTick / TICKS_PER_BAR) * this.barWidth - (this.scrollEl?.scrollLeft || 0);
        const grabbedPlayhead = vy < 54 && Math.abs(vx - phX) <= 18;

        // Chords lane (54..72) or Markers lane (72..90)
        if (vy >= 54 && !grabbedPlayhead) {
          const isChordLane = vy < 72;
          // Check click on existing marker first
          const hitM = this.markers.find((m) => {
            const isC = m.kind === 'chord';
            if (isC !== isChordLane) return false;
            const mx = this._tickToLogicalX(m.tick);
            return Math.abs(logicalX - mx) <= 36;
          });
          if (hitM && !e.shiftKey) {
            this.cursorTick = hitM.tick;
            this.onSeekTick ? this.onSeekTick(hitM.tick) : this.onSeekBar?.(Math.floor(hitM.tick / TICKS_PER_BAR));
            this.draw();
            return;
          }
          if (e.shiftKey || !hitM) {
            e.preventDefault(); // keep focus in the name field after pointerdown
            this.onAddMarker?.({ tick: snapped, kind: isChordLane ? 'chord' : 'section' });
            return;
          }
        }
        // Shift+drag sets Loop Brace
        if (e.shiftKey && !grabbedPlayhead) {
          this._drag = { kind: 'loop', anchorTick: snapped, curTick: snapped };
          this.canvas.setPointerCapture?.(e.pointerId);
          return;
        }
        // Direct click or drag anywhere in Bars|Beats / Time ruler scrubs the playhead smoothly!
        const scrubTick = e.altKey ? Math.round(clampedRaw) : (this.barWidth < 4 ? Math.round(clampedRaw / TICKS_PER_BAR) * TICKS_PER_BAR : snapped);
        this.cursorTick = Math.max(0, Math.min(maxTick, scrubTick));
        this._drag = { kind: 'scrub', startTick: this.cursorTick, moved: false };
        this.canvas.style.cursor = 'grabbing';
        this.canvas.setPointerCapture?.(e.pointerId);
        this.onScrubTick?.(this.cursorTick);
        this.draw();
        return;
      }

      // 2. Track lane interaction
      const hit = this._hitTestClip(logicalX, logicalY);
      if (!hit) return;
      const { clip, track, laneIdx, laneTop } = hit;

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
      } else if (clip.id !== this.selectedClipId) {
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
      if (action === 'trim' && clip) {
        action = hit.relX < hit.cw * 0.5 ? 'trim_left' : 'trim_right';
      }

      if (action === 'split') {
        if (!clip) return;
        const splitTick = this._snapTick(this._logicalXToTick(logicalX));
        const cs = Number(clip.start_tick) || 0;
        const ce = cs + (Number(clip.length_ticks) || TICKS_PER_BAR);
        if (splitTick > cs + 60 && splitTick < ce - 60) {
          this.onSplitClip?.(clip, splitTick);
        }
        return;
      }

      if (action === 'grabber' && clip) {
        this._drag = {
          kind: 'move',
          clip,
          origStart: Number(clip.start_tick) || 0,
          origTrackId: clip.track_id,
          anchorTick: this._logicalXToTick(logicalX),
          previewStart: Number(clip.start_tick) || 0,
          previewTrackId: clip.track_id,
        };
        this.canvas.setPointerCapture?.(e.pointerId);
        this.draw();
        return;
      }

      if ((action === 'trim_left' || action === 'trim_right') && clip) {
        this._drag = {
          kind: action,
          clip,
          origStart: Number(clip.start_tick) || 0,
          origLen: Number(clip.length_ticks) || TICKS_PER_BAR,
          origOffset: Number(clip.offset_ticks) || 0,
          previewStart: Number(clip.start_tick) || 0,
          previewLen: Number(clip.length_ticks) || TICKS_PER_BAR,
          previewOffset: Number(clip.offset_ticks) || 0,
        };
        this.canvas.setPointerCapture?.(e.pointerId);
        this.draw();
        return;
      }

      if ((action === 'fade_in' || action === 'fade_out') && clip) {
        this._drag = {
          kind: action,
          clip,
          previewFi: Number(clip.fade_in_ticks) || 0,
          previewFo: Number(clip.fade_out_ticks) || 0,
        };
        this.canvas.setPointerCapture?.(e.pointerId);
        this.draw();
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
        this.canvas.setPointerCapture?.(e.pointerId);
        this.draw();
        return;
      }

      // Default: Range Selector (Pro Tools red highlight!)
      const anchorTick = this._snapTick(this._logicalXToTick(logicalX));
      this.cursorTick = anchorTick;
      this._drag = {
        kind: 'select',
        anchorTick,
        curTick: anchorTick,
        anchorLane: laneIdx,
        curLane: laneIdx,
      };
      this.selection = { startTick: anchorTick, endTick: anchorTick, trackIds: new Set([track.id]) };
      this.onSelectionChange?.(this.selection);
      this.canvas.setPointerCapture?.(e.pointerId);
      this.draw();
    });

    const finishDrag = () => {
      if (!this._drag) return;
      const d = this._drag;
      this._drag = null;
      this.canvas.style.cursor = 'default';
      if (d.kind === 'scrub') {
        if (this.onSeekTick) this.onSeekTick(this.cursorTick);
        else this.onSeekBar?.(Math.floor(this.cursorTick / TICKS_PER_BAR));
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
      } else if (d.kind === 'move') {
        if (d.previewStart !== d.origStart || d.previewTrackId !== d.origTrackId) {
          this.onMutateClip?.(d.clip, { start_tick: d.previewStart, track_id: d.previewTrackId });
        }
      } else if (d.kind === 'trim_left' || d.kind === 'trim_right') {
        if (d.previewStart !== d.origStart || d.previewLen !== d.origLen || d.previewOffset !== d.origOffset) {
          this.onMutateClip?.(d.clip, {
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
          this.onMutateClip?.(d.clip, { gain_db: Math.round(d.previewGain * 10) / 10 });
        }
      }
      this.draw();
    };

    this.canvas.addEventListener('pointerup', finishDrag);
    this.canvas.addEventListener('pointercancel', finishDrag);
  }

  _bindMinimap() {
    const mm = this.minimapCanvas;
    if (!mm) return;
    const seekFromClientX = (clientX, mode = 'jump') => {
      const rect = mm.getBoundingClientRect();
      const w = Math.max(1, rect.width);
      const frac = Math.max(0, Math.min(1, (clientX - rect.left) / w));
      const totalTicks = this.totalBars * TICKS_PER_BAR;
      if (mode === 'pan' && this._minimapDrag && this.scrollEl) {
        const viewW = this.scrollEl.clientWidth || 720;
        const maxScroll = Math.max(0, this.scrollEl.scrollWidth - viewW);
        const targetStartFrac = Math.max(0, Math.min(1, frac - this._minimapDrag.offsetFrac));
        this.scrollEl.scrollLeft = Math.min(maxScroll, targetStartFrac * this.scrollEl.scrollWidth);
        this.draw();
        return;
      }
      const tick = Math.round((frac * totalTicks) / TICKS_PER_BAR) * TICKS_PER_BAR;
      this.cursorTick = Math.max(0, Math.min(totalTicks, tick));
      this.scrollToTick(this.cursorTick, 0.25);
      this.onScrubTick?.(this.cursorTick);
    };

    mm.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      const rect = mm.getBoundingClientRect();
      const w = Math.max(1, rect.width);
      const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / w));
      const scrollEl = this.scrollEl;
      const totalW = Math.max(1, scrollEl?.scrollWidth || 1);
      const viewW = scrollEl?.clientWidth || 720;
      const v0 = (scrollEl?.scrollLeft || 0) / totalW;
      const v1 = Math.min(1, v0 + viewW / totalW);
      if (frac >= v0 && frac <= v1 && (v1 - v0) < 0.96) {
        this._minimapDrag = { mode: 'pan', offsetFrac: frac - v0 };
      } else {
        this._minimapDrag = { mode: 'jump', offsetFrac: 0 };
        seekFromClientX(e.clientX, 'jump');
      }
      mm.setPointerCapture?.(e.pointerId);
    });
    mm.addEventListener('pointermove', (e) => {
      if (!this._minimapDrag) return;
      seekFromClientX(e.clientX, this._minimapDrag.mode);
    });
    const endMm = () => {
      if (!this._minimapDrag) return;
      const mode = this._minimapDrag.mode;
      this._minimapDrag = null;
      if (mode === 'jump') {
        if (this.onSeekTick) this.onSeekTick(this.cursorTick);
        else this.onSeekBar?.(Math.floor(this.cursorTick / TICKS_PER_BAR));
      }
    };
    mm.addEventListener('pointerup', endMm);
    mm.addEventListener('pointercancel', endMm);
  }

  _handleDragMove(logicalX, logicalY, e = null, vx = null) {
    const d = this._drag;
    if (!d) return;
    if (d.kind === 'scrub') {
      if (this.scrollEl && Number.isFinite(vx)) {
        const vw = this.scrollEl.clientWidth || 720;
        const maxScroll = Math.max(0, this.scrollEl.scrollWidth - vw);
        if (vx < this.gutterWidth + 32 && this.scrollEl.scrollLeft > 0) {
          this.scrollEl.scrollLeft = Math.max(0, this.scrollEl.scrollLeft - 24);
          logicalX = vx + this.scrollEl.scrollLeft;
        } else if (vx > vw - 32 && this.scrollEl.scrollLeft < maxScroll) {
          this.scrollEl.scrollLeft = Math.min(maxScroll, this.scrollEl.scrollLeft + 24);
          logicalX = vx + this.scrollEl.scrollLeft;
        }
      }
      const maxTick = this.totalBars * TICKS_PER_BAR;
      const raw = Math.max(0, Math.min(maxTick, this._logicalXToTick(logicalX)));
      const nextTick = e?.altKey
        ? Math.round(raw)
        : (this.barWidth < 4 ? Math.round(raw / TICKS_PER_BAR) * TICKS_PER_BAR : this._snapTick(raw, false));
      this.cursorTick = Math.max(0, Math.min(maxTick, nextTick));
      d.moved = true;
      this.onScrubTick?.(this.cursorTick);
      return;
    }
    const rawTick = this._logicalXToTick(logicalX);
    if (d.kind === 'loop') {
      d.curTick = this._snapTick(rawTick, true);
      const s = Math.min(d.anchorTick, d.curTick);
      const e = Math.max(d.anchorTick, d.curTick);
      this.loopRegion = e > s ? { startTick: s, endTick: e } : null;
      return;
    }
    if (d.kind === 'select') {
      d.curTick = this._snapTick(rawTick);
      d.curLane = Math.max(0, Math.min(this.tracks.length - 1, Math.floor((logicalY - this.rulerHeight) / this.laneHeight)));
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
      const li = Math.floor((logicalY - this.rulerHeight) / this.laneHeight);
      if (li >= 0 && li < this.tracks.length) d.previewTrackId = this.tracks[li].id;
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
      const cl = Number(d.clip.length_ticks) || TICKS_PER_BAR;
      d.previewFi = Math.max(0, Math.min(Math.floor(cl * 0.5), Math.round(rawTick - cs)));
      return;
    }
    if (d.kind === 'fade_out') {
      const cs = Number(d.clip.start_tick) || 0;
      const cl = Number(d.clip.length_ticks) || TICKS_PER_BAR;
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
      return ref.peaks.map((v) => (Number(v) || 0) / 100);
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

  draw() {
    if (!this.canvas || (this.scrollEl && this.scrollEl.hidden)) return;
    this._syncSpacer();
    const { cssW, cssH, backingW, backingH, dpr } = computeViewportCanvasSize(
      this.scrollEl?.clientWidth || 720,
      this.scrollEl?.clientHeight || 260,
      window.devicePixelRatio || 1,
    );
    if (this.canvas.width !== backingW || this.canvas.height !== backingH) {
      this.canvas.width = backingW;
      this.canvas.height = backingH;
      this.canvas.style.width = `${cssW}px`;
      this.canvas.style.height = `${cssH}px`;
    }
    const ctx = this.canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const scrollLeft = this.scrollEl?.scrollLeft || 0;
    const scrollTop = this.scrollEl?.scrollTop || 0;
    const gx = this.gutterWidth;
    const barSec = (4 * 60) / Math.max(20, this.bpm);

    const firstVisBar = Math.max(0, Math.floor((scrollLeft - 8) / this.barWidth));
    const lastVisBar = Math.min(this.totalBars, Math.ceil((scrollLeft + cssW - gx + 8) / this.barWidth));
    const visStartTick = Math.max(0, firstVisBar * TICKS_PER_BAR);
    const visEndTick = (lastVisBar + 1) * TICKS_PER_BAR;

    // 1. Dark studio canvas backdrop
    ctx.fillStyle = '#0d1018';
    ctx.fillRect(0, 0, cssW, cssH);

    // 2. Track Lanes background + subtle alternating rows + grid lines
    const firstVisLane = Math.max(0, Math.floor((scrollTop - 8) / this.laneHeight));
    const lastVisLane = Math.min(this.tracks.length - 1, Math.ceil((scrollTop + cssH - this.rulerHeight + 8) / this.laneHeight));

    ctx.save();
    ctx.beginPath();
    ctx.rect(gx, this.rulerHeight, cssW - gx, cssH - this.rulerHeight);
    ctx.clip();

    for (let i = firstVisLane; i <= lastVisLane; i += 1) {
      const tr = this.tracks[i];
      const vy = this.rulerHeight + i * this.laneHeight - scrollTop;
      const isSel = tr.id === this.selectedTrackId;
      ctx.fillStyle = isSel ? '#141a28' : (i % 2 === 0 ? '#10141e' : '#0d111a');
      ctx.fillRect(gx, vy, cssW - gx, this.laneHeight);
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
      const vx = Math.round(gx + b * this.barWidth - scrollLeft) + 0.5;
      if (vx < gx - 2 || vx > cssW + 2) continue;
      const isPhrase = b % Math.max(8, barStep * 2) === 0;
      ctx.strokeStyle = isPhrase ? 'rgba(255,255,255,0.11)' : 'rgba(255,255,255,0.045)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(vx, this.rulerHeight);
      ctx.lineTo(vx, cssH);
      ctx.stroke();

      if (drawBeats && b < this.totalBars) {
        ctx.strokeStyle = 'rgba(255,255,255,0.024)';
        for (let bt = 1; bt < 4; bt += 1) {
          const bx = Math.round(gx + (b + bt * 0.25) * this.barWidth - scrollLeft) + 0.5;
          ctx.beginPath();
          ctx.moveTo(bx, this.rulerHeight);
          ctx.lineTo(bx, cssH);
          ctx.stroke();
        }
      }
    }

    // Index MIDI notes by clip_id once for fast inline MIDI previews
    const notesByClip = new Map();
    for (const n of this.notes) {
      if (!n?.clip_id) continue;
      let arr = notesByClip.get(n.clip_id);
      if (!arr) {
        arr = [];
        notesByClip.set(n.clip_id, arr);
      }
      arr.push(n);
    }

    // 3. Render Audio & MIDI Regions with Waveforms, Clip Gain, Fades & Inline MIDI
    const laneIdxByTrack = new Map(this.tracks.map((t, idx) => [t.id, idx]));
    const audioLanes = new Map();
    for (const rawClip of this.clips) {
      if (!rawClip) continue;
      // Apply active drag preview live
      let clip = rawClip;
      if (this._drag && this._drag.clip?.id === rawClip.id) {
        const d = this._drag;
        clip = {
          ...rawClip,
          start_tick: d.previewStart !== undefined ? d.previewStart : rawClip.start_tick,
          track_id: d.previewTrackId !== undefined ? d.previewTrackId : rawClip.track_id,
          length_ticks: d.previewLen !== undefined ? d.previewLen : rawClip.length_ticks,
          offset_ticks: d.previewOffset !== undefined ? d.previewOffset : rawClip.offset_ticks,
          fade_in_ticks: d.previewFi !== undefined ? d.previewFi : rawClip.fade_in_ticks,
          fade_out_ticks: d.previewFo !== undefined ? d.previewFo : rawClip.fade_out_ticks,
          gain_db: d.previewGain !== undefined ? d.previewGain : rawClip.gain_db,
        };
      }
      const laneIdx = laneIdxByTrack.get(clip.track_id);
      if (laneIdx === undefined || laneIdx < firstVisLane || laneIdx > lastVisLane) continue;
      const cs = Number(clip.start_tick) || 0;
      const cl = Number(clip.length_ticks) || TICKS_PER_BAR;
      if (cs + cl < visStartTick || cs > visEndTick) continue;

      const tr = this.tracks[laneIdx];
      const color = tr.color || '#38bdf8';
      const vy = this.rulerHeight + laneIdx * this.laneHeight - scrollTop;
      const rx = gx + (cs / TICKS_PER_BAR) * this.barWidth - scrollLeft;
      const rw = Math.max(this.barWidth < 4 ? 2 : 6, (cl / TICKS_PER_BAR) * this.barWidth);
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
      const isSelected = clip.id === this.selectedClipId;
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
        const naturalTicks = refObj?.bars > 0 ? refObj.bars * TICKS_PER_BAR : loopTicks;
        const periodTicks = Math.max(120, clip.loop_enabled ? loopTicks : naturalTicks);
        const offsetTicks = Number(clip.offset_ticks) || 0;

        if (peaks && peaks.length) {
          ctx.fillStyle = isMuted ? 'rgba(148,163,184,0.35)' : hexToRgba(color, 0.92);
          const pxStart = Math.max(0, Math.floor(cx0));
          const pxEnd = Math.min(cssW, Math.ceil(cx1));
          const stepPx = rw > 240 ? 1.5 : 1;
          for (let px = pxStart; px < pxEnd; px += stepPx) {
            const relTick = ((px - rx) / rw) * cl;
            const srcTick = clip.loop_enabled
              ? ((relTick + offsetTicks) % periodTicks)
              : (relTick + offsetTicks);
            if (!clip.loop_enabled && srcTick >= naturalTicks) continue;
            let frac = Math.max(0, Math.min(0.9999, srcTick / Math.max(1, naturalTicks)));
            if (clip.reverse) frac = 1 - frac;
            const bIdx = Math.floor(frac * peaks.length);
            const pk = Math.min(1, (peaks[bIdx] || 0) * gainLin);
            const halfH = Math.max(1, pk * maxAmp);
            ctx.fillRect(px, midY - halfH, Math.max(1, stepPx - 0.3), halfH * 2);
          }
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
          const lpPx = (loopTicks / TICKS_PER_BAR) * this.barWidth;
          if (lpPx >= 10) {
            ctx.strokeStyle = 'rgba(255,255,255,0.22)';
            ctx.lineWidth = 1;
            ctx.setLineDash([2, 3]);
            for (let lt = loopTicks; lt < cl; lt += loopTicks) {
              const lx = rx + (lt / TICKS_PER_BAR) * this.barWidth;
              if (lx < cx0 || lx > cx1) continue;
              ctx.beginPath();
              ctx.moveTo(lx, bodyY);
              ctx.lineTo(lx, bodyY + bodyH);
              ctx.stroke();
            }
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
          ctx.lineTo(rx + fiW, bodyY);
          ctx.stroke();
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
          ctx.lineTo(rightX, bodyY + bodyH);
          ctx.stroke();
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
        const cNotes = notesByClip.get(clip.id) || [];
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
            const nx = rx + (tick / TICKS_PER_BAR) * this.barWidth;
            const length = Math.min(n.length_ticks || 120, cl - tick);
            const nw = Math.max(2, (length / TICKS_PER_BAR) * this.barWidth);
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
      if (!showBold) continue;

      const vy = this.rulerHeight + laneIdx * this.laneHeight - scrollTop;
      const innerTop = vy + 15;
      const innerH = this.laneHeight - 22;
      const pts = lane.points;

      // Subtle darkened veil so automation curve pops cleanly over waveform
      ctx.fillStyle = 'rgba(8, 11, 18, 0.34)';
      ctx.fillRect(gx, innerTop, cssW - gx, innerH);

      ctx.strokeStyle = '#f8fafc';
      ctx.lineWidth = 2;
      ctx.beginPath();
      const firstX = gx + (pts[0].tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
      const firstY = innerTop + (1 - valueToNorm(lane.param, pts[0].value)) * innerH;
      ctx.moveTo(Math.max(gx, firstX), firstY);
      if (firstX > gx) ctx.lineTo(firstX, firstY);
      for (let p = 0; p < pts.length; p += 1) {
        const pt = pts[p];
        const x = gx + (pt.tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
        const y = innerTop + (1 - valueToNorm(lane.param, pt.value)) * innerH;
        if (p === 0) {
          ctx.lineTo(x, y);
        } else {
          const prev = pts[p - 1];
          const px0 = gx + (prev.tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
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
        const x = gx + (pt.tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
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

    // 5. Pro Tools Red Range Selection Overlay (like Track 9 in screenshot!)
    if (this.selection && this.selection.endTick > this.selection.startTick) {
      const sx0 = Math.max(gx, gx + (this.selection.startTick / TICKS_PER_BAR) * this.barWidth - scrollLeft);
      const sx1 = Math.min(cssW, gx + (this.selection.endTick / TICKS_PER_BAR) * this.barWidth - scrollLeft);
      if (sx1 > sx0) {
        for (let i = firstVisLane; i <= lastVisLane; i += 1) {
          const tr = this.tracks[i];
          if (this.selection.trackIds?.size && !this.selection.trackIds.has(tr.id)) continue;
          const vy = this.rulerHeight + i * this.laneHeight - scrollTop;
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
      const cutX = Math.round(gx + (snapT / TICKS_PER_BAR) * this.barWidth - scrollLeft) + 0.5;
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

    // Loop Region Brace in Bars|Beats ruler
    if (this.loopRegion && this.loopRegion.endTick > this.loopRegion.startTick) {
      const lx0 = Math.max(gx, gx + (this.loopRegion.startTick / TICKS_PER_BAR) * this.barWidth - scrollLeft);
      const lx1 = Math.min(cssW, gx + (this.loopRegion.endTick / TICKS_PER_BAR) * this.barWidth - scrollLeft);
      if (lx1 > lx0) {
        ctx.fillStyle = 'rgba(16, 185, 129, 0.28)';
        ctx.fillRect(lx0, 1, lx1 - lx0, 20);
        ctx.fillStyle = '#10b981';
        ctx.fillRect(lx0, 1, lx1 - lx0, 3);
      }
    }

    const textW = (txt) => (typeof ctx.measureText === 'function' ? ctx.measureText(txt).width : String(txt).length * 6.2);
    // Adaptive Bars|Beats & unambiguous Time (h·m·s) labels with zero overlap at ANY zoom!
    const LABEL_STEPS = [1, 2, 4, 8, 16, 32, 64, 128, 240, 480, 960, 1920];
    const labelStep = LABEL_STEPS.find((s) => s * this.barWidth >= 82) || 1920;
    ctx.font = '600 10px ui-monospace, SFMono-Regular, Menlo, monospace';
    let lastLabelRight = gx - 4;
    for (let b = Math.floor(firstVisBar / labelStep) * labelStep; b <= lastVisBar; b += labelStep) {
      const vx = gx + b * this.barWidth - scrollLeft;
      if (vx < gx - 4 || vx > cssW + 4) continue;
      ctx.fillStyle = 'rgba(255,255,255,0.26)';
      ctx.fillRect(Math.round(vx), 13, 1, 8);
      ctx.fillStyle = 'rgba(255,255,255,0.18)';
      ctx.fillRect(Math.round(vx), 33, 1, 6);
      if (vx < lastLabelRight + 6) continue;
      const barTxt = `Bar ${b + 1}`;
      const timeTxt = formatRulerTime(b * barSec);
      const colW = Math.max(textW(barTxt), textW(timeTxt));
      ctx.fillStyle = '#dbe4f3';
      ctx.fillText(barTxt, vx + 4, 15);
      ctx.fillStyle = '#93c5fd';
      ctx.fillText(timeTxt, vx + 4, 34);
      lastLabelRight = vx + 4 + colW;
    }

    // Tempo + Total Session Length readout
    ctx.font = '500 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillStyle = '#94a3b8';
    const totalDurStr = formatRulerTime(this.totalBars * barSec);
    ctx.fillText(`Manual Tempo: ♩${this.bpm} BPM  ·  Length: ${totalDurStr} (${this.totalBars} bars)`, gx + 8, 50);

    // Chords & Markers flags with collision culling so labels NEVER pile up!
    const chordMarkers = this.markers.filter((m) => m.kind === 'chord').sort((a, b) => a.tick - b.tick);
    const secMarkers = this.markers.filter((m) => m.kind !== 'chord').sort((a, b) => a.tick - b.tick);

    ctx.font = '700 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    let lastChordRight = gx - 10;
    for (const cm of chordMarkers) {
      const mx = gx + (cm.tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
      if (mx < gx - 50 || mx > cssW + 20) continue;
      const boxW = Math.max(32, textW(cm.name) + 10);
      if (mx < lastChordRight + 4) continue;
      ctx.fillStyle = 'rgba(132, 204, 22, 0.26)';
      ctx.fillRect(mx, 55, boxW, 15);
      ctx.fillStyle = '#bef264';
      ctx.fillText(cm.name, mx + 5, 66);
      lastChordRight = mx + boxW;
    }

    // Prioritize ACT markers when zoomed out so major chapters always show cleanly!
    const overviewMarkers = this.barWidth < 3
      ? secMarkers.filter((m) => /^ACT\b/i.test(m.name || ''))
      : secMarkers;
    const drawMarkers = overviewMarkers.length ? overviewMarkers : secMarkers;
    let lastMarkerRight = gx - 10;
    ctx.font = '600 9.5px ui-sans-serif, system-ui, sans-serif';
    for (const sm of drawMarkers) {
      const mx = gx + (sm.tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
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
        const vy = this.rulerHeight + i * this.laneHeight - scrollTop;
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

    // 8. Large, Tactile Playhead Scrub Handle + Live Scrub HUD Pill
    const activeTick = this._drag?.kind === 'scrub'
      ? this.cursorTick
      : (this.playheadStep >= 0 ? this.playheadStep * 120 : this.cursorTick);
    const phX = gx + (activeTick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
    if (phX >= gx - 12 && phX <= cssW + 12) {
      const isPlaying = this.playheadStep >= 0;
      const isScrubbing = this._drag?.kind === 'scrub';
      const phColor = isScrubbing ? '#38bdf8' : (isPlaying ? '#22d3ee' : '#f43f5e');
      const halfW = (this._hoverPlayhead || isScrubbing) ? 10 : 9;

      // Subtle glow behind grab handle on hover/scrub
      if (this._hoverPlayhead || isScrubbing) {
        ctx.fillStyle = hexToRgba(phColor, 0.28);
        ctx.fillRect(phX - halfW - 3, 0, (halfW + 3) * 2, 23);
      }

      // Wide studio pentagon scrub cap (18-20px wide, easy to grab!)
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

      // Crisp vertical playhead needle
      ctx.strokeStyle = phColor;
      ctx.lineWidth = (isPlaying || isScrubbing) ? 2 : 1.5;
      ctx.beginPath();
      ctx.moveTo(Math.round(phX) + 0.5, 22);
      ctx.lineTo(Math.round(phX) + 0.5, cssH);
      ctx.stroke();

      // Live Scrub HUD Pill while dragging the playhead!
      if (isScrubbing) {
        const curBar = Math.floor(activeTick / TICKS_PER_BAR) + 1;
        const curSec = (activeTick / TICKS_PER_BAR) * barSec;
        const curSecM = [...secMarkers].reverse().find((m) => m.tick <= activeTick);
        const hud = `Bar ${curBar} · ${formatRulerTime(curSec)}${curSecM ? ` · ${curSecM.name}` : ''}`;
        ctx.font = '700 10.5px ui-monospace, SFMono-Regular, Menlo, monospace';
        const hudW = textW(hud) + 14;
        const hudX = Math.max(gx + 6, Math.min(cssW - hudW - 6, phX + 14));
        ctx.fillStyle = 'rgba(7, 12, 22, 0.94)';
        ctx.fillRect(hudX, 24, hudW, 20);
        ctx.strokeStyle = '#38bdf8';
        ctx.lineWidth = 1;
        ctx.strokeRect(hudX + 0.5, 24.5, hudW - 1, 19);
        ctx.fillStyle = '#e0f2fe';
        ctx.fillText(hud, hudX + 7, 37);
      }
    }

    this.drawMinimap();
  }

  drawMinimap() {
    const mm = this.minimapCanvas;
    if (!mm) return;
    const rect = mm.getBoundingClientRect?.();
    const cssW = Math.max(180, Math.round(rect?.width || 600));
    const cssH = Math.max(24, Math.round(rect?.height || 30));
    const dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    if (mm.width !== Math.round(cssW * dpr) || mm.height !== Math.round(cssH * dpr)) {
      mm.width = Math.round(cssW * dpr);
      mm.height = Math.round(cssH * dpr);
    }
    const ctx = mm.getContext?.('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // Dark recessed overview track
    ctx.fillStyle = '#080c14';
    ctx.fillRect(0, 0, cssW, cssH);

    const totalTicks = Math.max(TICKS_PER_BAR, this.totalBars * TICKS_PER_BAR);
    const barSec = (4 * 60) / Math.max(20, this.bpm);
    const totalSec = this.totalBars * barSec;

    // Subtle alternating Act bands
    const actMarkers = this.markers.filter((m) => m.kind !== 'chord' && /^ACT\b/i.test(m.name || '')).sort((a, b) => a.tick - b.tick);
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
    const rowH = Math.max(1.5, bodyH / rows);
    for (const clip of this.clips) {
      if (!clip || clip.muted) continue;
      const rIdx = rowMap.get(clip.track_id);
      if (rIdx === undefined) continue;
      const tr = playableTracks[rIdx];
      const x = ((Number(clip.start_tick) || 0) / totalTicks) * cssW;
      const w = Math.max(1.5, ((Number(clip.length_ticks) || TICKS_PER_BAR) / totalTicks) * cssW);
      ctx.fillStyle = hexToRgba(tr.color || '#38bdf8', 0.78);
      ctx.fillRect(x, topPad + rIdx * rowH, w, Math.max(1, rowH - 0.5));
    }

    // Top time landmarks (0m, 30m, 1h, 1h30m, ... or 5 evenly spaced marks)
    ctx.font = '600 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillStyle = '#94a3b8';
    const marks = totalSec >= 3600 ? 6 : 4;
    const mmTextW = (txt) => (typeof ctx.measureText === 'function' ? ctx.measureText(txt).width : String(txt).length * 5.5);
    for (let i = 0; i <= marks; i += 1) {
      const frac = i / marks;
      const lbl = formatDurationCompact(frac * totalSec);
      const tx = i === marks ? cssW - mmTextW(lbl) - 3 : Math.max(3, frac * cssW + 3);
      ctx.fillText(lbl, tx, 8);
    }

    // Viewport frame box (draggable pan indicator!)
    if (this.scrollEl) {
      const totalW = Math.max(1, this.scrollEl.scrollWidth);
      const viewW = this.scrollEl.clientWidth || cssW;
      const vx0 = Math.max(0, (this.scrollEl.scrollLeft / totalW) * cssW);
      const vw = Math.max(10, Math.min(cssW - vx0, (viewW / totalW) * cssW));
      ctx.fillStyle = 'rgba(56, 189, 248, 0.16)';
      ctx.fillRect(vx0, 1, vw, cssH - 2);
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 1.4;
      ctx.strokeRect(vx0 + 0.5, 1.5, Math.max(8, vw - 1), cssH - 3);
    }

    // Live playhead needle inside minimap
    const activeTick = this._drag?.kind === 'scrub'
      ? this.cursorTick
      : (this.playheadStep >= 0 ? this.playheadStep * 120 : this.cursorTick);
    const px = Math.max(1, Math.min(cssW - 1, (activeTick / totalTicks) * cssW));
    ctx.fillStyle = this.playheadStep >= 0 ? '#22d3ee' : '#f43f5e';
    ctx.fillRect(Math.round(px) - 1, 0, 2, cssH);
  }
}
