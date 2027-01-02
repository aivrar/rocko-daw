// High-DPI Canvas2D Tactile Piano Keyboard, Pro Multi-Color Piano Roll & Interactive Velocity Stem Lane.

import { studioRule } from './scope.js';
import { TimeMap, stepsPerBar } from './audio_engine.js';

const NOTE_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
const BLACK_SEMITONES = new Set([1, 3, 6, 8, 10]);
export const SCALE_INTERVALS = {
  major: [0, 2, 4, 5, 7, 9, 11],
  minor: [0, 2, 3, 5, 7, 8, 10],
  dorian: [0, 2, 3, 5, 7, 9, 10],
  phrygian: [0, 1, 3, 5, 7, 8, 10],
  lydian: [0, 2, 4, 6, 7, 9, 11],
  mixolydian: [0, 2, 4, 5, 7, 9, 10],
  harmonic_minor: [0, 2, 3, 5, 7, 8, 11],
  melodic_minor: [0, 2, 3, 5, 7, 9, 11],
  pentatonic_minor: [0, 3, 5, 7, 10],
  pentatonic_major: [0, 2, 4, 7, 9],
  blues: [0, 3, 5, 6, 7, 10],
  whole_tone: [0, 2, 4, 6, 8, 10],
  diminished_hw: [0, 1, 3, 4, 6, 7, 9, 10],
  diminished_wh: [0, 2, 3, 5, 6, 8, 9, 11],
  hirajoshi: [0, 2, 3, 7, 8],
  double_harmonic: [0, 1, 4, 5, 7, 8, 11],
  locrian: [0, 1, 3, 5, 6, 8, 10],
  lydian_dominant: [0, 2, 4, 6, 7, 9, 10],
};
const FLAT_ROOTS = { Db: 1, Eb: 3, Gb: 6, Ab: 8, Bb: 10 };
const DRUM_LABELS = {
  35: 'Acoustic Kick', 36: 'Kick', 37: 'Rim', 38: 'Snare', 39: 'Clap',
  40: 'Electric Snare', 41: 'Low Floor Tom', 42: 'Closed Hat',
  43: 'High Floor Tom', 44: 'Pedal Hat', 45: 'Low Tom', 46: 'Open Hat',
  47: 'Low-Mid Tom', 48: 'Hi-Mid Tom', 49: 'Crash', 50: 'High Tom',
  51: 'Ride', 52: 'Chinese Cymbal', 53: 'Ride Bell', 54: 'Tambourine',
  55: 'Splash Cymbal', 56: 'Cowbell', 57: 'Crash 2', 58: 'Vibraslap',
  59: 'Ride 2', 60: 'High Bongo', 61: 'Low Bongo', 62: 'Mute High Conga',
  63: 'Open High Conga', 64: 'Low Conga', 65: 'High Timbale', 66: 'Low Timbale',
  67: 'High Agogo', 68: 'Low Agogo', 69: 'Cabasa', 70: 'Maracas',
  71: 'Short Whistle', 72: 'Long Whistle', 73: 'Short Guiro', 74: 'Long Guiro',
  75: 'Claves', 76: 'High Wood Block', 77: 'Low Wood Block', 78: 'Mute Cuica',
  79: 'Open Cuica', 80: 'Mute Triangle', 81: 'Open Triangle',
};

export const STEP_TICKS = 120; // 16th note at 480 PPQ

// Source ticks are measured from the untrimmed pattern. Display and schedule
// the first visible occurrence relative to the clip's left edge.
export function patternTick(clip, note) {
  const tick = (note.start_tick || 0) - (clip.offset_ticks || 0);
  const period = clip.loop_enabled && (clip.loop_length_ticks || clip.length_ticks);
  return period ? ((tick % period) + period) % period : tick;
}

export function noteLabel(midi) {
  return NOTE_NAMES[midi % 12] + (Math.floor(midi / 12) - 1);
}

function hexToRgb(hex) {
  const clean = (hex || '#3b82f6').replace('#', '');
  const full = clean.length === 3 ? clean.split('').map((c) => c + c).join('') : clean;
  const num = parseInt(full, 16);
  if (Number.isNaN(num)) return { r: 59, g: 130, b: 246 };
  return { r: (num >> 16) & 255, g: (num >> 8) & 255, b: num & 255 };
}

function rgba(hex, a) {
  const { r, g, b } = hexToRgb(hex);
  return `rgba(${r}, ${g}, ${b}, ${a})`;
}

function shadeHex(hex, factor) {
  const { r, g, b } = hexToRgb(hex);
  const clamp = (v) => Math.max(0, Math.min(255, Math.round(v)));
  return `rgb(${clamp(r * factor)}, ${clamp(g * factor)}, ${clamp(b * factor)})`;
}

function roundRectPath(ctx, x, y, w, h, r) {
  const rad = Math.min(r, w * 0.5, h * 0.5);
  ctx.beginPath();
  ctx.moveTo(x + rad, y);
  ctx.arcTo(x + w, y, x + w, y + h, rad);
  ctx.arcTo(x + w, y + h, x, y + h, rad);
  ctx.arcTo(x, y + h, x, y, rad);
  ctx.arcTo(x, y, x + w, y, rad);
  ctx.closePath();
}

function chordPitchClasses(marker) {
  const pitches = marker.pitches || marker.notes || marker.pitch_classes;
  if (Array.isArray(pitches)) return pitches.map(note => Number(note.pitch ?? note) % 12);
  const match = String(marker.name || marker.label || '').match(/^([A-G])([#b]?)([^ /]*)/);
  if (!match) return [];
  const root = FLAT_ROOTS[match[1] + match[2]] ?? NOTE_NAMES.indexOf(match[1] + match[2]);
  if (root < 0) return [];
  const suffix = match[3].toLowerCase();
  const minor = suffix.startsWith('m') && !suffix.startsWith('maj');
  const third = suffix.includes('sus2') ? 2 : suffix.includes('sus4') ? 5 : minor || suffix.includes('dim') ? 3 : 4;
  const fifth = suffix.includes('dim') || suffix.includes('b5') ? 6 : suffix.includes('aug') || suffix.includes('#5') ? 8 : 7;
  const intervals = [0, third, fifth];
  if (suffix.includes('7')) intervals.push(suffix.includes('maj') ? 11 : suffix.includes('dim') ? 9 : 10);
  if (suffix.includes('9')) intervals.push(2);
  return intervals.map(interval => (root + interval) % 12);
}

export class ProPianoRoll {
  constructor({
    rulerCanvas,
    rulerScroll,
    bodyScroll,
    keysCanvas,
    gridCanvas,
    velocityCanvas,
    velocityScroll,
    statusReadoutEl,
    onToggleNote,
    onMoveNotes,
    onDeleteNotes,
    onResizeNote,
    onChangeVelocity,
    onChangeExpression,
    onChangeProbability,
    onChangeNoteExpressions,
    onAuditionPitch,
    onSeekStep,
  }) {
    this.rulerCanvas = rulerCanvas;
    this.rulerScroll = rulerScroll;
    this.bodyScroll = bodyScroll;
    this.panel = bodyScroll?.closest?.('#dock-panel-roll');
    this.keysCanvas = keysCanvas;
    this.gridCanvas = gridCanvas;
    this.velocityCanvas = velocityCanvas;
    this.velocityScroll = velocityScroll;
    this.statusReadoutEl = statusReadoutEl;

    this.onToggleNote = onToggleNote;
    this.onMoveNotes = onMoveNotes;
    this.onDeleteNotes = onDeleteNotes;
    this.selectedNoteIds = new Set();
    this.gridTicks = STEP_TICKS;
    this.onResizeNote = onResizeNote;
    this.onChangeVelocity = onChangeVelocity;
    this.onChangeExpression = onChangeExpression;
    this.onChangeProbability = onChangeProbability;
    this.onChangeNoteExpressions = onChangeNoteExpressions;
    this.expressionMode = 'velocity';
    this.expressionTool = 'draw';
    this.foldToScale = false;
    this.scaleLock = false;
    this.chords = [];
    this.onAuditionPitch = onAuditionPitch;
    this.onSeekStep = onSeekStep;

    this.minPitch = 48; // C3
    this.maxPitch = 72; // C5
    this.totalSteps = 64;
    this.timeMap = new TimeMap();
    this.rowH = 18;
    this.stepW = 20;
    this.keysW = 74;
    this.rootPitchClass = 0;
    this.scalePitchClasses = new Set(SCALE_INTERVALS.major);
    this.padLabels = new Map();

    this.showGhostNotes = true;
    this.tracks = [];
    this.clips = [];
    this.notes = [];
    this.selectedTrackId = null;

    this.playheadStep = -1; // fractional step during playback, or -1
    this.activePitches = new Map(); // pitch -> expiry timestamp (ms)
    this.pressedKeyPitch = null;
    this.hoverCell = null; // { pitch, step, edgeNote }

    this._resizing = null; // { note, startX, origSteps, previewSteps }
    this._velDragging = null; // { note, velocity }
    this._keyDragging = false;

    this._wireInteractions();
  }

  get pitches() {
    const out = [];
    for (let p = this.maxPitch; p >= this.minPitch; p -= 1) {
      if (!this.foldToScale || this.isDrumMap || this.scalePitchClasses.has(p % 12)) out.push(p);
    }
    return out;
  }

  setFoldToScale(enabled) {
    this.foldToScale = Boolean(enabled);
    this._syncSizes();
    this.draw();
  }

  setScaleLock(enabled) { this.scaleLock = Boolean(enabled); }

  snapPitch(pitch) {
    pitch = Math.max(0, Math.min(127, Math.round(pitch)));
    if (!this.scaleLock || this.isDrumMap || this.scalePitchClasses.has(pitch % 12)) return pitch;
    for (let delta = 1; delta < 12; delta++) {
      if (pitch - delta >= 0 && this.scalePitchClasses.has((pitch - delta) % 12)) return pitch - delta;
      if (pitch + delta <= 127 && this.scalePitchClasses.has((pitch + delta) % 12)) return pitch + delta;
    }
    return pitch;
  }

  setExpressionMode(mode) {
    if (!['velocity', 'cc1', 'cc11', 'cc64', 'pitch_bend', 'probability'].includes(mode)) return;
    this.expressionMode = mode;
    this.draw();
  }

  setExpressionTool(tool) { this.expressionTool = tool === 'ramp' ? 'ramp' : 'draw'; }

  _expressionPoint(event) {
    const rect = this.velocityCanvas.getBoundingClientRect();
    const step = this._gridStep(event.clientX - rect.left + (this.bodyScroll?.scrollLeft || 0));
    const norm = Math.max(0, Math.min(1, 1 - (event.clientY - rect.top - 10) / Math.max(1, rect.height - 18)));
    return { tick: Math.round(step * STEP_TICKS), norm };
  }

  _commitExpression(points) {
    const clip = this.clips.find(c => c.id === this.activeClipId);
    if (!clip || !points.length) return;
    if (this.expressionMode === 'probability' || this.expressionMode === 'velocity') {
      const changes = [];
      for (const { note, step } of this._partitionNotes().active) {
        const point = points.find(p => p.tick === Math.round(step * STEP_TICKS / this.gridTicks) * this.gridTicks);
        if (!point) continue;
        const patch = this.expressionMode === 'probability' ? { probability: point.norm } : { velocity: Math.max(1, Math.round(point.norm * 127)) };
        changes.push({ id: note.id, ...patch });
        if (!this.onChangeNoteExpressions) {
          if (this.expressionMode === 'probability') this.onChangeProbability?.(note, patch.probability);
          else this.onChangeVelocity?.(note, patch.velocity);
        }
      }
      if (changes.length) this.onChangeNoteExpressions?.(changes);
      return;
    }
    const bend = this.expressionMode === 'pitch_bend';
    const field = bend ? 'pitch_bend' : 'cc_events';
    const cc = Number(this.expressionMode.slice(2));
    const events = [...(clip[field] || [])];
    for (const point of points) {
      const rawTick = point.tick + (clip.offset_ticks || 0);
      const period = clip.loop_enabled && (clip.loop_length_ticks || clip.length_ticks);
      const tick = period ? rawTick % period : rawTick;
      const value = bend ? Math.min(8191, Math.round(point.norm * 16384 - 8192))
        : cc === 64 ? (point.norm >= 0.5 ? 127 : 0) : Math.round(point.norm * 127);
      const index = events.findIndex(e => e.tick === tick && (bend || e.cc === cc));
      const record = bend ? { tick, value } : { tick, cc, value };
      if (index >= 0) events[index] = record;
      else events.push(record);
    }
    events.sort((a, b) => a.tick - b.tick);
    this.onChangeExpression?.(clip, { [field]: events });
  }

  _drawExpression() {
    const canvas = this.velocityCanvas;
    if (!canvas) return;
    const { left, width, dpr } = this._viewport(canvas);
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.fillStyle = '#080b11';
    ctx.fillRect(0, 0, width, h);
    const clip = this.clips.find(c => c.id === this.activeClipId);
    const bend = this.expressionMode === 'pitch_bend';
    const probability = this.expressionMode === 'probability';
    const events = probability ? this._partitionNotes().active.map(({ note, step }) => ({ tick: step * STEP_TICKS, value: note.probability ?? 1 }))
      : (clip?.[bend ? 'pitch_bend' : 'cc_events'] || []).filter(event => bend || event.cc === Number(this.expressionMode.slice(2)));
    ctx.strokeStyle = '#4bd5e6';
    ctx.fillStyle = '#4bd5e6';
    for (const event of events) {
      const norm = probability ? event.value : bend ? (event.value + 8192) / 16384 : event.value / 127;
      const x = (event.tick - (probability ? 0 : clip?.offset_ticks || 0)) / STEP_TICKS * this.stepW - left;
      const y = 10 + (1 - norm) * (h - 18);
      ctx.fillRect(x - 2, y - 2, 5, 5);
      ctx.fillRect(x, y, 1, h - y - 4);
    }
    if (this._expressionDrag) {
      ctx.strokeStyle = '#fbbf24';
      ctx.beginPath();
      for (const [index, point] of this._expressionDrag.points.entries()) {
        const x = point.tick / STEP_TICKS * this.stepW - left;
        const y = 10 + (1 - point.norm) * (h - 18);
        if (index === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    ctx.restore();
  }

  setScale(root, scale) {
    const name = String(root).trim();
    const normalized = name.charAt(0).toUpperCase() + name.slice(1).toLowerCase();
    const pc = FLAT_ROOTS[normalized] ?? NOTE_NAMES.indexOf(normalized);
    const intervals = SCALE_INTERVALS[scale];
    if (pc < 0 || !Array.isArray(intervals)) return;
    this.rootPitchClass = pc;
    this.scalePitchClasses = new Set(intervals.map(interval => (pc + interval) % 12));
    if (this.foldToScale) this._syncSizes();
    this.draw();
  }

  setGridDivision(ticks) {
    if (![60, 80, 120, 160, 240].includes(Number(ticks))) return;
    this.gridTicks = Number(ticks);
    this.draw();
  }

  _gridStep(x) {
    const cell = Math.floor(x * STEP_TICKS / (this.stepW * this.gridTicks));
    const last = Math.ceil(this.totalSteps * STEP_TICKS / this.gridTicks) - 1;
    return Math.max(0, Math.min(last, cell)) * this.gridTicks / STEP_TICKS;
  }

  deleteSelectedNotes() {
    if (!this.selectedNoteIds.size) return false;
    const ids = [...this.selectedNoteIds];
    this.selectedNoteIds.clear();
    this.onDeleteNotes?.(ids);
    this.draw();
    return true;
  }

  setZoom(stepW) {
    this.stepW = Math.max(14, Math.min(44, Math.round(stepW)));
    this._syncSizes();
    this.draw();
  }

  fitWidth() {
    const avail = Math.max(320, (this.bodyScroll?.clientWidth || 860) - this.keysW - 4);
    this.stepW = Math.max(14, Math.min(38, Math.floor(avail / Math.max(this.stepsPerBar, this.totalSteps))));
    this._syncSizes();
    this.draw();
  }

  get stepsPerBar() {
    const { numerator, denominator } = this.timeMap.meters[0];
    return Math.max(1, stepsPerBar(numerator, denominator));
  }

  _stepPosition(step) {
    const meter = this.timeMap.meterAtTick(step * STEP_TICKS);
    const s = step - meter.tick / STEP_TICKS;
    const perBar = Math.max(1, stepsPerBar(meter.numerator, meter.denominator));
    const perBeat = meter.ticksPerBeat / STEP_TICKS;
    const offset = s % perBar;
    return {
      isBar: offset === 0, isBeat: offset % perBeat === 0,
      bar: meter.bar + Math.floor(s / perBar) + 1,
      beat: Math.floor(offset / perBeat) + 1, sub: Math.round(offset % perBeat * STEP_TICKS),
    };
  }

  *_visibleBars(left, right) {
    const first = this.timeMap.barAtTick(left / this.stepW * STEP_TICKS);
    for (let bar = first; ; bar++) {
      const start = this.timeMap.barToTick(bar) / STEP_TICKS;
      if (start >= this.totalSteps || start * this.stepW > right) break;
      const end = this.timeMap.barToTick(bar + 1) / STEP_TICKS;
      yield { bar, start, end };
    }
  }

  setData({ tracks, clips, notes, selectedTrackId, activeClipId = null, totalSteps, audioRefs = [], padAssignments = null, chords = [], meterMap, timeMap = new TimeMap(120, [], meterMap) }) {
    this.chords = chords.map(chord => ({ ...chord, tones: chordPitchClasses(chord) })).sort((a, b) => a.tick - b.tick);
    this.tracks = tracks;
    this.clips = clips;
    this.notes = notes;
    this.selectedTrackId = selectedTrackId;
    const patterns = clips.filter(c => c.track_id === selectedTrackId && !c.audio_ref_id);
    const pattern = patterns.find(c => c.id === activeClipId) || patterns[0];
    const nextClipId = pattern?.id ?? null;
    if (this.activeClipId !== nextClipId && this.bodyScroll) this.bodyScroll.scrollLeft = 0;
    this.activeClipId = nextClipId;
    this.originTick = pattern?.start_tick || 0;
    // The editor's first bar is relative to the selected pattern.
    this.timeMap = this.originTick ? new TimeMap(120, [], [
      { ...timeMap.meterAtTick(this.originTick), tick: 0 },
      ...timeMap.meters.filter(m => m.tick > this.originTick).map(m => ({ ...m, tick: m.tick - this.originTick })),
    ]) : timeMap;
    this._marquee = this._moving = null;
    const previous = this.selectedNoteIds;
    this.selectedNoteIds = new Set();
    if (previous?.size) {
      for (const { note } of this._partitionNotes().active) {
        if (previous.has(note.id)) this.selectedNoteIds.add(note.id);
      }
    }
    this._resizing = null;
    this._velDragging = null;
    const maxNoteEnd = notes.reduce((end, note) => {
      if (!pattern || note.clip_id !== this.activeClipId) return end;
      return Math.max(end, patternTick(pattern, note) + (note.length_ticks || STEP_TICKS));
    }, 0);
    const clipSteps = Math.ceil((pattern?.length_ticks || maxNoteEnd) / STEP_TICKS);
    this.totalSteps = Math.max(this.stepsPerBar, clipSteps || Math.ceil(Number(totalSteps) || 2 * this.stepsPerBar));

    const track = this._activeTrack();
    this.isDrumMap = track?.kind === 'sampler' || track?.voice === 'drums';
    this.keysW = this.isDrumMap ? 144 : 74;
    this.padLabels = new Map();
    const refNames = new Map(audioRefs.map(ref => [ref.id, ref.name || ref.id]));
    for (const pad of track?.drum_pads || []) {
      this.padLabels.set(pad.note, refNames.get(pad.audio_ref_id) || pad.name || pad.audio_ref_id);
    }
    for (const [pitch, ref] of padAssignments?.get(selectedTrackId) || []) {
      this.padLabels.set(pitch, refNames.get(ref) || ref);
    }

    // Include the entire standard drum map and any assigned or recorded pitches.
    let lo = this.isDrumMap ? 35 : 48;
    let hi = this.isDrumMap ? 81 : 72;
    for (const pitch of [...notes.map(n => n.pitch), ...this.padLabels.keys()]) {
      if (Number.isFinite(pitch)) {
        lo = Math.min(lo, Math.max(0, pitch));
        hi = Math.max(hi, Math.min(127, pitch));
      }
    }
    this.minPitch = lo;
    this.maxPitch = hi;

    this._syncSizes();
    this.draw();
  }

  flashPitches(events) {
    const now = performance.now();
    for (const ev of events) {
      this.activePitches.set(ev.pitch, now + 180);
    }
  }

  setPlayhead(fractionalStep, animated = false) {
    this.playheadStep = fractionalStep < 0 ? -1 : fractionalStep - (this.originTick || 0) / STEP_TICKS;
    if (this._hidden()) return;
    const now = performance.now();
    if (animated && now - this._lastHeadFrame < 32) return;
    this._lastHeadFrame = now;
    this.draw();
  }

  _activeTrack() {
    return this.tracks.find((t) => t.id === this.selectedTrackId) || null;
  }

  _partitionNotes() {
    const trackMap = new Map(this.tracks.map((t) => [t.id, t]));
    const clipMap = new Map(this.clips.map((c) => [c.id, c]));
    const active = [];
    const ghost = [];
    for (const n of this.notes) {
      const clip = clipMap.get(n.clip_id);
      if (!clip) continue;
      const tr = trackMap.get(clip.track_id);
      if (!tr) continue;
      const tick = patternTick(clip, n);
      const end = clip.length_ticks || Infinity;
      if (tick < 0 || tick >= end) continue;
      const step = tick / STEP_TICKS;
      const lenSteps = Math.min(n.length_ticks || STEP_TICKS, end - tick) / STEP_TICKS;
      const item = { note: n, track: tr, step, lenSteps };
      if (clip.id === this.activeClipId) active.push(item);
      else ghost.push(item);
    }
    return { active, ghost };
  }

  _hidden() {
    return this.panel?.hidden || this.bodyScroll?.hidden || this.gridCanvas?.hidden || globalThis.document?.hidden;
  }

  _syncSizes() {
    if (this._hidden()) return;
    const dpr = Math.min(2, globalThis.window?.devicePixelRatio || 1);
    const numRows = this.pitches.length;
    const availH = this.bodyScroll?.clientHeight || 480;
    // Adapt row height smoothly so dense multi-track arrangements shine at both embedded (468px) and full-screen heights
    this.rowH = availH >= 480 ? 20 : availH >= 320 ? 16 : 13;

    const viewportW = Math.max(200, (this.bodyScroll?.clientWidth || 720) - this.keysW);
    const gridW = Math.max(viewportW, this.totalSteps * this.stepW);
    const wrapRule = studioRule('#roll-canvas-wrap');
    if (wrapRule) wrapRule.width = gridW + 'px';
    const gridRule = studioRule('#piano-roll');
    if (gridRule) {
      gridRule.position = 'sticky';
      gridRule.left = this.keysW + 'px';
    }
    for (const selector of ['#roll-ruler-row', '#velocity-lane']) {
      const rule = studioRule(selector);
      if (rule) rule.gridTemplateColumns = this.keysW + 'px minmax(0, 1fr)';
    }
    const keysRule = studioRule('#roll-keys-wrap');
    if (keysRule) {
      keysRule.width = this.keysW + 'px';
      keysRule.flexBasis = this.keysW + 'px';
    }
    const gridH = numRows * this.rowH;
    const rulerH = this.rulerScroll?.clientHeight || 22;
    const velH = this.velocityScroll?.clientHeight || 78;

    const sizeCanvas = (canvas, w, h) => {
      if (!canvas) return;
      const rule = studioRule('#' + canvas.id);
      if (rule) {
        rule.width = w + 'px';
        rule.height = h + 'px';
      }
      const bw = Math.round(w * dpr);
      const bh = Math.round(h * dpr);
      if (canvas.width !== bw || canvas.height !== bh) {
        canvas.width = bw;
        canvas.height = bh;
      }
    };

    sizeCanvas(this.rulerCanvas, viewportW, rulerH);
    sizeCanvas(this.keysCanvas, this.keysW, gridH);
    sizeCanvas(this.gridCanvas, viewportW, gridH);
    sizeCanvas(this.velocityCanvas, viewportW, velH);
  }

  scrollToCenterNotes() {
    if (!this.bodyScroll) return;
    const { active } = this._partitionNotes();
    const pool = active.length ? active : this.isDrumMap ? [] : this.notes.map((n) => ({ note: n }));
    const pitches = pool.map((x) => x.note.pitch).filter((p) => Number.isFinite(p));
    if (!pitches.length && this.isDrumMap) pitches.push(43);
    if (!pitches.length) return;
    const avg = pitches.reduce((a, b) => a + b, 0) / pitches.length;
    const targetRow = this.pitches.reduce((best, pitch, index) => Math.abs(pitch - avg) < Math.abs(this.pitches[best] - avg) ? index : best, 0);
    const targetY = targetRow * this.rowH - this.bodyScroll.clientHeight * 0.42;
    this.bodyScroll.scrollTop = Math.max(0, targetY);
  }

  draw() {
    if (this._hidden()) return;
    this._drawRuler();
    this._drawKeys();
    const partition = this._partitionNotes();
    this._drawGrid(partition);
    this._drawVelocity(partition);
  }

  _viewport(canvas) {
    const dpr = Math.min(2, globalThis.window?.devicePixelRatio || 1);
    const left = this.bodyScroll?.scrollLeft || 0;
    const width = canvas.width / dpr;
    return { left, right: left + width, width, dpr };
  }

  _drawRuler() {
    const canvas = this.rulerCanvas;
    if (!canvas) return;
    const { left, right, width: w, dpr } = this._viewport(canvas);
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.translate(-left, 0);

    ctx.fillStyle = '#0e121c';
    ctx.fillRect(left, 0, w, h);

    // Loop range accent bar at top
    const loopW = this.totalSteps * this.stepW;
    const grad = ctx.createLinearGradient(0, 0, loopW, 0);
    grad.addColorStop(0, 'rgba(34, 211, 238, 0.42)');
    grad.addColorStop(0.5, 'rgba(59, 130, 246, 0.45)');
    grad.addColorStop(1, 'rgba(168, 85, 247, 0.42)');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, loopW, 3);

    ctx.fillStyle = 'rgba(255, 255, 255, 0.04)';
    ctx.fillRect(0, 3, loopW, h - 3);
    for (let s = Math.ceil(left / this.stepW);
      s < this.totalSteps && s * this.stepW <= right; s += 1) {
      const x = s * this.stepW;
      const { isBar, isBeat, bar, beat } = this._stepPosition(s);
      ctx.strokeStyle = isBar
        ? 'rgba(255, 255, 255, 0.24)'
        : isBeat
          ? 'rgba(255, 255, 255, 0.11)'
          : 'rgba(255, 255, 255, 0.045)';
      ctx.beginPath();
      ctx.moveTo(x + 0.5, isBar ? 3 : isBeat ? 11 : 18);
      ctx.lineTo(x + 0.5, h);
      ctx.stroke();

      if (isBeat) {
        ctx.fillStyle = isBar ? '#e2e8f0' : '#64748b';
        ctx.font = isBar ? '700 10px "Cascadia Mono", ui-monospace, monospace' : '500 9px "Cascadia Mono", ui-monospace, monospace';
        ctx.fillText(isBar ? `${bar}.1` : `${bar}.${beat}`, x + 4, h - 6);
      }
    }

    // Playhead cap in ruler
    const px = this.playheadStep >= 0 ? this.playheadStep * this.stepW : 0;
    ctx.save();
    ctx.fillStyle = this.playheadStep >= 0 ? '#22d3ee' : 'rgba(34, 211, 238, 0.55)';
    ctx.shadowColor = '#22d3ee';
    ctx.shadowBlur = this.playheadStep >= 0 ? 10 : 4;
    ctx.beginPath();
    ctx.moveTo(px - 5, 3);
    ctx.lineTo(px + 5, 3);
    ctx.lineTo(px + 5, h - 9);
    ctx.lineTo(px, h - 1);
    ctx.lineTo(px - 5, h - 9);
    ctx.closePath();
    ctx.fill();
    ctx.restore();

    ctx.restore();
  }

  _drawKeys() {
    const canvas = this.keysCanvas;
    if (!canvas) return;
    const dpr = Math.min(2, globalThis.window?.devicePixelRatio || 1);
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    const now = performance.now();
    const activeTr = this._activeTrack();
    const trColor = activeTr?.color || '#22d3ee';
    ctx.save();
    ctx.scale(dpr, dpr);

    if (this.isDrumMap) {
      ctx.font = '600 10px "Cascadia Mono", ui-monospace, monospace';
      ctx.textAlign = 'left';
      for (const [idx, pitch] of this.pitches.entries()) {
        const y = idx * this.rowH;
        const isLit = (this.activePitches.get(pitch) || 0) > now || this.pressedKeyPitch === pitch;
        ctx.fillStyle = isLit ? trColor : this.hoverCell?.pitch === pitch ? '#334155' : '#18202d';
        ctx.fillRect(0, y, w, this.rowH - 1);
        ctx.fillStyle = isLit ? '#041019' : '#e2e8f0';
        const label = this.padLabels.get(pitch) || DRUM_LABELS[pitch] || noteLabel(pitch);
        ctx.fillText(label, 5, y + this.rowH - 4, w - 10);
      }
      ctx.restore();
      return;
    }

    // Base ivory backdrop behind all keys
    const whiteGrad = ctx.createLinearGradient(0, 0, w, 0);
    whiteGrad.addColorStop(0, '#cfd7e4');
    whiteGrad.addColorStop(0.14, '#e6ebf3');
    whiteGrad.addColorStop(0.86, '#eef2f8');
    whiteGrad.addColorStop(1, '#c3ccd9');
    ctx.fillStyle = whiteGrad;
    ctx.fillRect(0, 0, w, h);

    const pitches = this.pitches;
    // Pass 1: Ivory white key highlights, real white-key seams (C/B and F/E full-width, others at black-key midpoints), and labels
    for (let idx = 0; idx < pitches.length; idx += 1) {
      const pitch = pitches[idx];
      const semi = pitch % 12;
      const isBlack = BLACK_SEMITONES.has(semi);
      const y = idx * this.rowH;
      const flashUntil = this.activePitches.get(pitch) || 0;
      const isLit = flashUntil > now || this.pressedKeyPitch === pitch;
      const isHover = this.hoverCell?.pitch === pitch;

      if (!isBlack) {
        if (isLit) {
          ctx.fillStyle = rgba(trColor, 0.84);
          ctx.fillRect(0, y, w, this.rowH);
        } else if (isHover) {
          ctx.fillStyle = 'rgba(56, 189, 248, 0.22)';
          ctx.fillRect(0, y, w, this.rowH);
        }

        // Real physical white-key boundaries: below C (semi=0, meets B) and below F (semi=5, meets E)
        if (semi === 0 || semi === 5) {
          ctx.fillStyle = 'rgba(15, 23, 42, 0.48)';
          ctx.fillRect(0, y + this.rowH - 1, w, 1);
          ctx.fillStyle = 'rgba(255, 255, 255, 0.55)';
          ctx.fillRect(0, y + this.rowH - 2, w, 1);
        }

        // Pitch labels on C octaves, the scale tonic and hovered keys
        const lbl = noteLabel(pitch);
        const keyFontSz = this.rowH <= 14 ? 8.5 : 9.5;
        const textY = y + Math.round(this.rowH * 0.76);
        if (semi === 0) {
          ctx.fillStyle = isLit ? '#041019' : '#0f172a';
          ctx.font = `700 ${keyFontSz}px "Cascadia Mono", ui-monospace, monospace`;
          ctx.textAlign = 'right';
          ctx.fillText(lbl, w - 5, textY);
        } else if (semi === this.rootPitchClass || isHover) {
          ctx.fillStyle = isLit ? '#041019' : semi === this.rootPitchClass ? '#334155' : '#475569';
          ctx.font = `600 ${Math.max(8, keyFontSz - 1)}px "Cascadia Mono", ui-monospace, monospace`;
          ctx.textAlign = 'right';
          ctx.fillText(lbl, w - 5, textY);
        }

        if (isLit) {
          ctx.fillStyle = trColor;
          ctx.shadowColor = trColor;
          ctx.shadowBlur = 8;
          ctx.fillRect(w - 3, y + 2, 3, this.rowH - 4);
          ctx.shadowBlur = 0;
        }
      } else {
        // White-key divider behind the midpoint of each black key on the right 37%
        ctx.fillStyle = 'rgba(15, 23, 42, 0.36)';
        ctx.fillRect(Math.round(w * 0.6), y + Math.floor(this.rowH * 0.5), w, 1);
      }
    }

    // Pass 2: Recessed 3D dark charcoal black keys layered over the white keybed
    for (let idx = 0; idx < pitches.length; idx += 1) {
      const pitch = pitches[idx];
      const semi = pitch % 12;
      if (!BLACK_SEMITONES.has(semi)) continue;
      const y = idx * this.rowH;
      const flashUntil = this.activePitches.get(pitch) || 0;
      const isLit = flashUntil > now || this.pressedKeyPitch === pitch;
      const isHover = this.hoverCell?.pitch === pitch;

      const bkW = Math.round(w * 0.63);
      const bkH = this.rowH - 1;
      const bkY = y + 0.5;

      // Cast shadow onto adjacent white keys
      ctx.fillStyle = 'rgba(0, 0, 0, 0.42)';
      roundRectPath(ctx, 0, bkY + 1.5, bkW + 2.5, bkH, 3);
      ctx.fill();

      const bkGrad = ctx.createLinearGradient(0, bkY, bkW, bkY);
      if (isLit) {
        bkGrad.addColorStop(0, shadeHex(trColor, 0.72));
        bkGrad.addColorStop(0.84, trColor);
        bkGrad.addColorStop(1, '#ffffff');
      } else if (isHover) {
        bkGrad.addColorStop(0, '#1e293b');
        bkGrad.addColorStop(0.8, '#334155');
        bkGrad.addColorStop(1, '#475569');
      } else {
        bkGrad.addColorStop(0, '#0a0d14');
        bkGrad.addColorStop(0.76, '#171d2a');
        bkGrad.addColorStop(0.91, '#2b3448');
        bkGrad.addColorStop(1, '#0e121b');
      }
      ctx.fillStyle = bkGrad;
      roundRectPath(ctx, 0, bkY, bkW, bkH, 3);
      ctx.fill();

      // Subtle top & right bevel specular catchlight
      ctx.fillStyle = 'rgba(255, 255, 255, 0.16)';
      ctx.fillRect(bkW - 5, bkY + 1.5, 2, bkH - 3);
      ctx.fillStyle = 'rgba(255, 255, 255, 0.08)';
      ctx.fillRect(1, bkY + 1, bkW - 5, 1);

      if (isHover || semi === this.rootPitchClass) {
        ctx.fillStyle = isLit ? '#041019' : '#94a3b8';
        ctx.font = '600 8.5px "Cascadia Mono", ui-monospace, monospace';
        ctx.textAlign = 'left';
        ctx.fillText(noteLabel(pitch), 4, y + this.rowH - 6);
      }

      if (isLit) {
        ctx.fillStyle = trColor;
        ctx.shadowColor = trColor;
        ctx.shadowBlur = 8;
        ctx.fillRect(w - 3, y + 2, 3, this.rowH - 4);
        ctx.shadowBlur = 0;
      }
    }
    ctx.textAlign = 'left';
    ctx.restore();
  }

  _drawGrid(partition = this._partitionNotes()) {
    const canvas = this.gridCanvas;
    if (!canvas) return;
    const { left, right, width: w, dpr } = this._viewport(canvas);
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    const pitches = this.pitches;
    const activeTr = this._activeTrack();
    const activeColor = activeTr?.color || '#3b82f6';

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.translate(-left, 0);

    // Pitch row lanes highlight the tonic and every in-scale pitch, including black keys.
    for (let idx = 0; idx < pitches.length; idx += 1) {
      const pitch = pitches[idx];
      const semi = pitch % 12;
      const y = idx * this.rowH;
      if (!this.isDrumMap && semi === this.rootPitchClass) {
        ctx.fillStyle = '#18263a';
      } else if (!this.isDrumMap && this.scalePitchClasses.has(semi)) {
        ctx.fillStyle = BLACK_SEMITONES.has(semi) ? '#111a29' : '#121d2c';
      } else {
        ctx.fillStyle = BLACK_SEMITONES.has(semi) ? '#090c12' : '#0b0f18';
      }
      ctx.fillRect(left, y, w, this.rowH);
      if (!this.isDrumMap) for (const [index, chord] of this.chords.entries()) {
        const match = (chord.tones || chordPitchClasses(chord)).includes(semi);
        if (!match) continue;
        const start = Math.max(0, (chord.tick - (this.originTick || 0)) / STEP_TICKS * this.stepW);
        const end = ((this.chords[index + 1]?.tick ?? ((this.originTick || 0) + this.totalSteps * STEP_TICKS)) - (this.originTick || 0)) / STEP_TICKS * this.stepW;
        ctx.fillStyle = 'rgba(65, 196, 155, 0.12)';
        if (end > start) ctx.fillRect(start, y, end - start, this.rowH);
      }
    }

    // 2. Alternating bar shading, including partial bars at a meter change.
    for (const { bar, start, end } of this._visibleBars(left, right)) {
      if (bar % 2 === 1) {
        ctx.fillStyle = 'rgba(255, 255, 255, 0.022)';
        ctx.fillRect(start * this.stepW, 0, (end - start) * this.stepW, h);
      }
    }

    // 3. Horizontal lane lines (stronger below C octaves)
    for (let idx = 0; idx <= pitches.length; idx += 1) {
      const y = idx * this.rowH + 0.5;
      const pitch = pitches[idx];
      const isOctaveLine = pitch !== undefined && pitch % 12 === 11;
      ctx.strokeStyle = isOctaveLine ? 'rgba(255, 255, 255, 0.12)' : 'rgba(255, 255, 255, 0.04)';
      ctx.beginPath();
      ctx.moveTo(left, y);
      ctx.lineTo(right, y);
      ctx.stroke();
    }

    // Accumulate integer ticks so triplets always meet the beat.
    const firstTick = Math.ceil(left * STEP_TICKS / this.stepW / this.gridTicks) * this.gridTicks;
    const lastTick = Math.min(this.totalSteps * STEP_TICKS, right * STEP_TICKS / this.stepW);
    const grid = new Set();
    for (let tick = firstTick; tick <= lastTick; tick += this.gridTicks) grid.add(tick);
    // A triplet subdivision can skip a barline in eighth-note meters.
    for (const { start } of this._visibleBars(left, right)) grid.add(start * STEP_TICKS);
    for (const tick of grid) {
      const s = tick / STEP_TICKS;
      const x = s * this.stepW + 0.5;
      const { isBar, isBeat } = this._stepPosition(s);
      ctx.strokeStyle = isBar
        ? 'rgba(255, 255, 255, 0.17)'
        : isBeat
          ? 'rgba(255, 255, 255, 0.075)'
          : 'rgba(255, 255, 255, 0.026)';
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }

    const { active, ghost } = partition;

    // Overlay the other patterns in clip-local coordinates.
    if (this.showGhostNotes) {
      for (const item of ghost) {
        const row = this.pitches.indexOf(item.note.pitch);
        if (row < 0 || row >= pitches.length) continue;
        const x = item.step * this.stepW + 1;
        const y = row * this.rowH + 2;
        const nw = Math.max(6, item.lenSteps * this.stepW - 2);
        if (x + nw < left || x > right) continue;
        const nh = Math.max(6, this.rowH - 4);
        const col = item.track.color || '#64748b';
        ctx.fillStyle = rgba(col, 0.24);
        ctx.strokeStyle = rgba(col, 0.52);
        ctx.lineWidth = 1;
        roundRectPath(ctx, x, y, nw, nh, 3);
        ctx.fill();
        ctx.stroke();
      }
    }

    // 6. Hover cell highlight
    if (this.hoverCell && !this._resizing) {
      const row = this.pitches.indexOf(this.hoverCell.pitch);
      if (row >= 0 && row < pitches.length) {
        ctx.fillStyle = rgba(activeColor, 0.12);
        ctx.fillRect(left, row * this.rowH, w, this.rowH);
        ctx.strokeStyle = rgba(activeColor, 0.45);
        ctx.lineWidth = 1;
        roundRectPath(ctx, this.hoverCell.step * this.stepW + 1.5, row * this.rowH + 1.5, this.stepW * this.gridTicks / STEP_TICKS - 3, this.rowH - 3, 4);
        ctx.stroke();
      }
    }

    // 7. Active track's glowing rounded note capsules with inner velocity bar
    for (const item of active) {
      const selected = this.selectedNoteIds.has(item.note.id);
      const move = selected && this._moving;
      const pitch = move?.dp ? this.snapPitch(item.note.pitch + move.dp) : item.note.pitch;
      const row = this.pitches.indexOf(pitch);
      if (row < 0 || row >= pitches.length) continue;
      const lenSteps = this._resizing?.note.id === item.note.id ? this._resizing.previewSteps : item.lenSteps;
      const vel = this._velDragging?.note.id === item.note.id
        ? this._velDragging.velocity
        : (item.note.velocity ?? 96);
      const velNorm = Math.max(0.12, Math.min(1, vel / 127));

      const x = (item.step + (move?.dt || 0) / STEP_TICKS) * this.stepW + 1.5;
      const y = row * this.rowH + 2;
      const nw = Math.max(8, lenSteps * this.stepW - 3);
      if (x + nw < left || x > right) continue;
      const nh = this.rowH - 4;
      const col = item.track.color || activeColor;
      const isHit = this.playheadStep >= item.step && this.playheadStep < item.step + lenSteps;

      ctx.save();
      ctx.shadowColor = col;
      ctx.shadowBlur = isHit ? 14 : 7;

      const bodyGrad = ctx.createLinearGradient(0, y, 0, y + nh);
      bodyGrad.addColorStop(0, isHit ? '#ffffff' : shadeHex(col, 1.25));
      bodyGrad.addColorStop(0.24, col);
      bodyGrad.addColorStop(1, shadeHex(col, 0.65));
      ctx.fillStyle = bodyGrad;
      roundRectPath(ctx, x, y, nw, nh, 4);
      ctx.fill();

      // Subtle glossy top highlight & crisp rim
      ctx.shadowBlur = 0;
      ctx.strokeStyle = selected ? '#fef08a' : isHit ? '#ffffff' : rgba('#ffffff', 0.42);
      ctx.lineWidth = selected ? 2 : 1;
      roundRectPath(ctx, x + 0.5, y + 0.5, nw - 1, nh - 1, 3.5);
      ctx.stroke();

      // Inner velocity bar along bottom interior of capsule
      const vBarW = Math.max(3, (nw - 6) * velNorm);
      ctx.fillStyle = isHit ? 'rgba(255, 255, 255, 0.95)' : 'rgba(255, 255, 255, 0.72)';
      ctx.fillRect(x + 3, y + nh - 3.5, vBarW, 2);

      // Crisp pitch label on notes wide enough
      if (nw >= 24 && nh >= 10) {
        ctx.fillStyle = '#040b14';
        ctx.font = `700 ${nh <= 11 ? 8 : 9}px "Cascadia Mono", ui-monospace, monospace`;
        ctx.fillText(this.isDrumMap ? (this.padLabels.get(pitch) || DRUM_LABELS[pitch] || noteLabel(pitch)) : noteLabel(pitch), x + 4, y + nh - 4, nw - 8);
      }

      // Subtle resize grip tick on right edge
      if (nw >= 16) {
        ctx.fillStyle = 'rgba(255, 255, 255, 0.45)';
        ctx.fillRect(x + nw - 3.5, y + 4, 1.5, nh - 8);
      }
      ctx.restore();
    }

    if (this._marquee) {
      const { x, y, endX, endY } = this._marquee;
      ctx.fillStyle = 'rgba(103,232,249,0.15)';
      ctx.strokeStyle = '#67e8f9';
      ctx.fillRect(x, y, endX - x, endY - y);
      ctx.strokeRect(x, y, endX - x, endY - y);
    }

    // 8. Neon Playhead Laser Beam with Vertical Glow Trail
    if (this.playheadStep >= 0) {
      const px = this.playheadStep * this.stepW;
      const trailW = 34;
      const trailGrad = ctx.createLinearGradient(px - trailW, 0, px, 0);
      trailGrad.addColorStop(0, 'rgba(34, 211, 238, 0)');
      trailGrad.addColorStop(0.7, 'rgba(34, 211, 238, 0.14)');
      trailGrad.addColorStop(1, 'rgba(34, 211, 238, 0.34)');
      ctx.fillStyle = trailGrad;
      ctx.fillRect(Math.max(0, px - trailW), 0, Math.min(trailW, px), h);

      ctx.save();
      ctx.strokeStyle = '#67e8f9';
      ctx.lineWidth = 2;
      ctx.shadowColor = '#22d3ee';
      ctx.shadowBlur = 12;
      ctx.beginPath();
      ctx.moveTo(px, 0);
      ctx.lineTo(px, h);
      ctx.stroke();
      ctx.restore();
    }

    ctx.restore();
  }

  _drawVelocity(partition = this._partitionNotes()) {
    if (this.expressionMode !== 'velocity') return this._drawExpression();
    const canvas = this.velocityCanvas;
    if (!canvas) return;
    const { left, right, width: w, dpr } = this._viewport(canvas);
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    const activeTr = this._activeTrack();
    const col = activeTr?.color || '#3b82f6';

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.translate(-left, 0);

    ctx.fillStyle = '#080b11';
    ctx.fillRect(left, 0, w, h);

    // Subtle horizontal velocity reference lines (100%, 50%, 25%)
    const padTop = 10;
    const padBot = 8;
    const usableH = h - padTop - padBot;
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.05)';
    ctx.lineWidth = 1;
    for (const frac of [0, 0.5, 1]) {
      const y = Math.round(padTop + usableH * (1 - frac)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(left, y);
      ctx.lineTo(right, y);
      ctx.stroke();
    }

    // Beat / Bar vertical lines synchronized with grid
    for (let s = Math.ceil(left / this.stepW);
      s <= this.totalSteps && s * this.stepW <= right; s++) {
      const { isBar, isBeat } = this._stepPosition(s);
      if (!isBeat) continue;
      const x = s * this.stepW + 0.5;
      ctx.strokeStyle = isBar ? 'rgba(255, 255, 255, 0.13)' : 'rgba(255, 255, 255, 0.045)';
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }

    const { active, ghost } = partition;

    // Subtle ghost velocity ticks
    if (this.showGhostNotes) {
      for (const item of ghost) {
        const vel = Math.max(1, Math.min(127, item.note.velocity ?? 90));
        const x = item.step * this.stepW + this.stepW * 0.5;
        if (x < left - 2 || x > right + 2) continue;
        const topY = padTop + usableH * (1 - vel / 127);
        ctx.strokeStyle = rgba(item.track.color || '#64748b', 0.22);
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(x, h - padBot);
        ctx.lineTo(x, topY);
        ctx.stroke();
      }
    }

    // Active track's glowing velocity stems + lollipop caps
    for (const item of active) {
      const vel = this._velDragging?.note.id === item.note.id
        ? this._velDragging.velocity
        : Math.max(1, Math.min(127, item.note.velocity ?? 96));
      const frac = vel / 127;
      const x = item.step * this.stepW + this.stepW * 0.45;
      if (x < left - 4 || x > right + 4) continue;
      const topY = padTop + usableH * (1 - frac);
      const isHit = this.playheadStep >= item.step && this.playheadStep < item.step + item.lenSteps;

      ctx.save();
      const stemGrad = ctx.createLinearGradient(0, topY, 0, h - padBot);
      stemGrad.addColorStop(0, isHit ? '#ffffff' : shadeHex(col, 1.3));
      stemGrad.addColorStop(1, rgba(col, 0.3));
      ctx.strokeStyle = stemGrad;
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(x, h - padBot);
      ctx.lineTo(x, topY);
      ctx.stroke();

      // Lollipop cap
      ctx.fillStyle = isHit ? '#ffffff' : shadeHex(col, 1.35);
      ctx.shadowColor = col;
      ctx.shadowBlur = isHit ? 10 : 6;
      ctx.beginPath();
      ctx.arc(x, topY, 3.8, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }

    if (this._expressionDrag?.points.length) {
      ctx.strokeStyle = '#fbbf24';
      ctx.beginPath();
      for (const [i, point] of this._expressionDrag.points.entries()) {
        const x = point.tick / STEP_TICKS * this.stepW;
        const y = padTop + (1 - point.norm) * usableH;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    // Synced playhead laser in velocity lane
    if (this.playheadStep >= 0) {
      const px = this.playheadStep * this.stepW;
      ctx.strokeStyle = 'rgba(103, 232, 249, 0.85)';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(px, 0);
      ctx.lineTo(px, h);
      ctx.stroke();
    }

    ctx.restore();
  }

  _hitTestActiveNote(x, y) {
    const pitch = this.pitches[Math.floor(y / this.rowH)];
    const { active } = this._partitionNotes();
    for (const item of active) {
      if (item.note.pitch !== pitch) continue;
      const nx = item.step * this.stepW;
      const nw = item.lenSteps * this.stepW;
      if (x >= nx && x <= nx + nw) {
        const nearRightEdge = x >= nx + nw - Math.min(8, nw * 0.35);
        return { item, nearRightEdge };
      }
    }
    return null;
  }

  _wireInteractions() {
    // All three canvases paint the same horizontal viewport.
    this.bodyScroll?.addEventListener('scroll', () => this.draw());

    this.gridCanvas?.addEventListener('keydown', e => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const navigate = e.code === 'ArrowLeft' || e.code === 'ArrowRight';
      const adjust = e.shiftKey && (e.code === 'BracketLeft' || e.code === 'BracketRight');
      if (!navigate && !adjust) return;
      e.preventDefault();
      if (adjust && e.repeat) return;
      const { active } = this._partitionNotes();
      const announce = text => { if (this.statusReadoutEl) this.statusReadoutEl.textContent = text; };
      if (!active.length) return announce('No notes in this pattern.');
      if (navigate) {
        active.sort((a, b) => a.step - b.step || a.note.pitch - b.note.pitch);
        const i = active.findIndex(({ note }) => this.selectedNoteIds.has(note.id));
        const next = e.code === 'ArrowRight' ? (i + 1) % active.length : (i <= 0 ? active.length : i) - 1;
        const { note, step } = active[next];
        this.selectedNoteIds = new Set([note.id]);
        if (this.bodyScroll) {
          this.bodyScroll.scrollLeft = Math.max(0, step * this.stepW - this.bodyScroll.clientWidth / 2);
          this.bodyScroll.scrollTop = Math.max(0, this.pitches.indexOf(note.pitch) * this.rowH - this.bodyScroll.clientHeight / 2);
        }
        announce(`${noteLabel(note.pitch)} · Note ${next + 1} of ${active.length} · Probability ${Math.round((note.probability ?? 1) * 100)}%`);
        this.draw();
        return;
      }
      const selected = active.filter(({ note }) => this.selectedNoteIds.has(note.id));
      if (!selected.length) return announce('Select a note with Left or Right first.');
      const delta = e.code === 'BracketRight' ? 0.05 : -0.05;
      const changes = selected.map(({ note }) => {
        const probability = Math.max(0, Math.min(1, Number(((note.probability ?? 1) + delta).toFixed(6))));
        if (!this.onChangeNoteExpressions) this.onChangeProbability?.(note, probability);
        return { id: note.id, probability };
      });
      this.onChangeNoteExpressions?.(changes);
      const values = new Set(changes.map(c => Math.round(100 * c.probability)));
      announce(values.size === 1 ? `Probability ${Math.round(changes[0].probability * 100)}%`
        : `Probability ${delta > 0 ? 'increased' : 'decreased'} on ${changes.length} notes.`);
    });

    // Ruler click -> seek playhead
    this.rulerCanvas?.addEventListener('pointerdown', (e) => {
      const rect = this.rulerCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left + (this.bodyScroll?.scrollLeft || 0);
      const step = this._gridStep(x);
      this.onSeekStep?.(step + (this.originTick || 0) / STEP_TICKS);
    });

    // Tactile Piano Keyboard press / glissando audition
    const keyFromEvent = (e) => {
      const rect = this.keysCanvas.getBoundingClientRect();
      const y = e.clientY - rect.top;
      const idx = Math.floor(y / this.rowH);
      return Math.max(this.minPitch, Math.min(this.maxPitch, this.pitches[Math.max(0, Math.min(this.pitches.length - 1, idx))]));
    };

    this.keysCanvas?.addEventListener('pointerdown', (e) => {
      this._keyDragging = true;
      this.keysCanvas.setPointerCapture?.(e.pointerId);
      const pitch = keyFromEvent(e);
      this.pressedKeyPitch = pitch;
      this.onAuditionPitch?.(pitch);
      this._drawKeys();
    });

    this.keysCanvas?.addEventListener('pointermove', (e) => {
      const pitch = keyFromEvent(e);
      if (this._keyDragging && pitch !== this.pressedKeyPitch) {
        this.pressedKeyPitch = pitch;
        this.onAuditionPitch?.(pitch);
        this._drawKeys();
      }
    });

    const endKey = () => {
      if (!this._keyDragging) return;
      this._keyDragging = false;
      this.pressedKeyPitch = null;
      this._drawKeys();
    };
    this.keysCanvas?.addEventListener('pointerup', endKey);
    this.keysCanvas?.addEventListener('pointercancel', endKey);

    // Piano Roll Canvas interactions (add / remove / resize duration)
    this.gridCanvas?.addEventListener('pointermove', (e) => {
      const rect = this.gridCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left + (this.bodyScroll?.scrollLeft || 0);
      const y = e.clientY - rect.top;

      if (this._marquee) {
        const box = this._marquee;
        box.endX = x;
        box.endY = y;
        this.selectedNoteIds = new Set(box.previous);
        for (const item of box.items) {
          const top = (this.pitches.indexOf(item.note.pitch)) * this.rowH;
          if (top >= 0 && top <= Math.max(y, box.y) && top + this.rowH >= Math.min(y, box.y)
              && item.step * this.stepW <= Math.max(x, box.x)
              && (item.step + item.lenSteps) * this.stepW >= Math.min(x, box.x)) {
            this.selectedNoteIds.add(item.note.id);
          }
        }
        this.draw();
        return;
      }
      if (this._moving) {
        const move = this._moving;
        const dt = Math.round((x - move.x) * STEP_TICKS / this.stepW / this.gridTicks) * this.gridTicks;
        const min = Math.ceil(move.minTick / this.gridTicks) * this.gridTicks;
        const max = Math.floor(move.maxTick / this.gridTicks) * this.gridTicks;
        move.dt = Math.max(min, Math.min(max, dt));
        const rows = this.pitches;
        const base = move.items[0].note.pitch;
        const row = Math.max(0, Math.min(rows.length - 1, rows.indexOf(base) + Math.round((y - move.y) / this.rowH)));
        move.dp = Math.max(move.minPitch, Math.min(move.maxPitch, rows[row] - base));
        this.draw();
        return;
      }
      if (this._resizing) {
        const unit = this.gridTicks / STEP_TICKS;
        const deltaSteps = Math.round((x - this._resizing.startX) / this.stepW / unit) * unit;
        this._resizing.previewSteps = Math.max(unit, Math.min(this.totalSteps - this._resizing.step, this._resizing.origSteps + deltaSteps));
        this.draw();
        return;
      }

      const pitch = this.pitches[Math.floor(y / this.rowH)];
      const step = this._gridStep(x);
      const hit = this._hitTestActiveNote(x, y);
      if (this.gridCanvas.dataset) this.gridCanvas.dataset.cursor = hit?.nearRightEdge ? 'ew-resize' : hit ? 'move' : 'crosshair';
      this.hoverCell = { pitch, step };
      if (this.statusReadoutEl && Number.isFinite(pitch) && pitch >= this.minPitch && pitch <= this.maxPitch) {
        const { bar, beat, sub } = this._stepPosition(step);
        const velTxt = hit ? ` · Vel ${hit.item.note.velocity ?? 96}` : '';
        this.statusReadoutEl.textContent = `${noteLabel(pitch)} · ${bar}.${beat}.${sub}${velTxt}`;
      }
      this.draw();
    });

    this.gridCanvas?.addEventListener('pointerleave', () => {
      if (this._resizing || this._moving || this._marquee) return;
      this.hoverCell = null;
      if (this.statusReadoutEl) this.statusReadoutEl.textContent = 'Shift+drag to select · Drag to move · Delete to remove';
      this.draw();
    });

    this.gridCanvas?.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      const rect = this.gridCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left + (this.bodyScroll?.scrollLeft || 0);
      const y = e.clientY - rect.top;
      const hit = this._hitTestActiveNote(x, y);
      this.hoverCell = null;
      if (e.shiftKey) {
        const previous = new Set(this.selectedNoteIds);
        if (hit) {
          const id = hit.item.note.id;
          if (previous.has(id)) this.selectedNoteIds.delete(id);
          else this.selectedNoteIds.add(id);
        }
        this._marquee = { x, y, endX: x, endY: y, previous, items: this._partitionNotes().active };
        this.gridCanvas.setPointerCapture?.(e.pointerId);
        this.draw();
        return;
      }
      if (hit && hit.nearRightEdge) {
        this._resizing = {
          note: hit.item.note,
          startX: x,
          step: hit.item.step,
          origSteps: hit.item.lenSteps,
          previewSteps: hit.item.lenSteps,
        };
        this.gridCanvas.setPointerCapture?.(e.pointerId);
        return;
      }
      if (hit) {
        if (!this.selectedNoteIds.has(hit.item.note.id)) this.selectedNoteIds = new Set([hit.item.note.id]);
        const items = this._partitionNotes().active.filter(i => this.selectedNoteIds.has(i.note.id));
        const clip = this.clips.find(c => c.id === this.activeClipId);
        const period = clip.loop_enabled && clip.loop_length_ticks;
        const limit = Math.min(clip.length_ticks || Infinity, period || Infinity);
        const move = { x, y, dt: 0, dp: 0, items, clip, minTick: -Infinity, maxTick: Infinity, minPitch: -127, maxPitch: 127 };
        for (const item of items) {
          const tick = Math.round(item.step * STEP_TICKS);
          move.minTick = Math.max(move.minTick, -tick);
          move.maxTick = Math.min(move.maxTick, Math.max(0, limit - tick - Math.round(item.lenSteps * STEP_TICKS)));
          move.minPitch = Math.max(move.minPitch, this.minPitch - item.note.pitch);
          move.maxPitch = Math.min(move.maxPitch, this.maxPitch - item.note.pitch);
        }
        this._moving = move;
        this.gridCanvas.setPointerCapture?.(e.pointerId);
        this.draw();
        return;
      }
      this.selectedNoteIds.clear();
      const rawPitch = this.pitches[Math.floor(y / this.rowH)];
      if (!Number.isFinite(rawPitch)) return;
      const pitch = this.snapPitch(rawPitch);
      const step = this._gridStep(x);
      if (pitch < this.minPitch || pitch > this.maxPitch) return;
      this.activePitches.set(pitch, performance.now() + 200);
      this.onToggleNote?.(pitch, step, null);
    });

    this.gridCanvas?.addEventListener('pointercancel', () => {
      if (this._marquee) this.selectedNoteIds = this._marquee.previous;
      this._moving = this._marquee = this._resizing = null;
      this.draw();
    });

    this.gridCanvas?.addEventListener('pointerup', () => {
      if (this._marquee) {
        this._marquee = null;
        this.draw();
        return;
      }
      if (this._moving) {
        const { items, clip, dt, dp } = this._moving;
        this._moving = null;
        if (dt || dp) {
          const period = clip.loop_enabled && (clip.loop_length_ticks || clip.length_ticks);
          this.onMoveNotes?.(items.map(({ note }) => {
            const tick = (note.start_tick || 0) + dt;
            return { id: note.id, pitch: this.snapPitch(note.pitch + dp), start_tick: period ? ((tick % period) + period) % period : tick };
          }));
        }
        this.draw();
        return;
      }
      if (!this._resizing) return;
      const { note, origSteps, previewSteps } = this._resizing;
      this._resizing = null;
      if (previewSteps !== origSteps) {
        this.onResizeNote?.(note, Math.round(previewSteps * STEP_TICKS));
      } else {
        this.draw();
      }
    });

    // Velocity Stem Lane interactive editing
    const pickVelocityTarget = (e) => {
      const rect = this.velocityCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left + (this.bodyScroll?.scrollLeft || 0);
      const y = e.clientY - rect.top;
      const padTop = 10;
      const padBot = 8;
      const usableH = rect.height - padTop - padBot;
      const frac = Math.max(0.08, Math.min(1, 1 - (y - padTop) / usableH));
      const velocity = Math.max(12, Math.min(127, Math.round(frac * 127)));
      const { active } = this._partitionNotes();
      let closest = null;
      let bestDist = this.stepW * 0.9;
      for (const item of active) {
        const sx = item.step * this.stepW + this.stepW * 0.45;
        const dist = Math.abs(sx - x);
        if (dist < bestDist) {
          bestDist = dist;
          closest = item.note;
        }
      }
      return { note: closest, velocity };
    };

    this.velocityCanvas?.addEventListener('pointerdown', (e) => {
      if (this.expressionMode !== 'velocity' || this.expressionTool === 'ramp' || e.shiftKey) {
        const point = this._expressionPoint(e);
        this._expressionDrag = { start: point, points: [point] };
        this.velocityCanvas.setPointerCapture?.(e.pointerId);
        this.draw();
        return;
      }
      const { note, velocity } = pickVelocityTarget(e);
      if (!note) return;
      this._velDragging = { note, velocity };
      this.velocityCanvas.setPointerCapture?.(e.pointerId);
      if (this.statusReadoutEl) this.statusReadoutEl.textContent = `${noteLabel(note.pitch)} · Velocity ${velocity}`;
      this.draw();
    });

    this.velocityCanvas?.addEventListener('pointermove', (e) => {
      if (this._expressionDrag) {
        const point = this._expressionPoint(e);
        const drag = this._expressionDrag;
        const start = this.expressionTool === 'ramp' ? drag.start : drag.points.at(-1);
        const span = Math.abs(point.tick - start.tick);
        const direction = Math.sign(point.tick - start.tick);
        const next = [start];
        for (let delta = this.gridTicks; delta <= span; delta += this.gridTicks) {
          next.push({ tick: start.tick + delta * direction, norm: start.norm + (point.norm - start.norm) * delta / span });
        }
        if (!span) next[0] = point;
        drag.points = this.expressionTool === 'ramp' ? next : [...drag.points.filter(p => !next.some(n => n.tick === p.tick)), ...next];
        this.draw();
        return;
      }
      if (!this._velDragging) return;
      const rect = this.velocityCanvas.getBoundingClientRect();
      const y = e.clientY - rect.top;
      const usableH = rect.height - 18;
      const frac = Math.max(0.08, Math.min(1, 1 - (y - 10) / usableH));
      this._velDragging.velocity = Math.max(12, Math.min(127, Math.round(frac * 127)));
      if (this.statusReadoutEl) {
        this.statusReadoutEl.textContent = `${noteLabel(this._velDragging.note.pitch)} · Velocity ${this._velDragging.velocity}`;
      }
      this.draw();
    });

    this.velocityCanvas?.addEventListener('pointercancel', () => { this._expressionDrag = this._velDragging = null; this.draw(); });
    this.velocityCanvas?.addEventListener('pointerup', () => {
      if (this._expressionDrag) {
        const { points } = this._expressionDrag;
        this._expressionDrag = null;
        this._commitExpression(points);
        this.draw();
        return;
      }
      if (!this._velDragging) return;
      const { note, velocity } = this._velDragging;
      this._velDragging = null;
      this.onChangeVelocity?.(note, velocity);
    });
  }
}
