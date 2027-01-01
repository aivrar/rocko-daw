// High-DPI Canvas2D Tactile Piano Keyboard, Pro Multi-Color Piano Roll & Interactive Velocity Stem Lane.

const NOTE_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
const BLACK_SEMITONES = new Set([1, 3, 6, 8, 10]);
const D_MINOR_SCALE = new Set([2, 4, 5, 7, 9, 10, 0]); // D E F G A Bb C
const DRUM_LABELS = {
  0: 'KICK',
  1: 'SUB',
  2: 'SNARE',
  4: 'CLAP',
  6: 'CHH',
  8: 'OHH',
  10: 'PERC',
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
    onResizeNote,
    onChangeVelocity,
    onAuditionPitch,
    onSeekStep,
  }) {
    this.rulerCanvas = rulerCanvas;
    this.rulerScroll = rulerScroll;
    this.bodyScroll = bodyScroll;
    this.keysCanvas = keysCanvas;
    this.gridCanvas = gridCanvas;
    this.velocityCanvas = velocityCanvas;
    this.velocityScroll = velocityScroll;
    this.statusReadoutEl = statusReadoutEl;

    this.onToggleNote = onToggleNote;
    this.onResizeNote = onResizeNote;
    this.onChangeVelocity = onChangeVelocity;
    this.onAuditionPitch = onAuditionPitch;
    this.onSeekStep = onSeekStep;

    this.minPitch = 48; // C3
    this.maxPitch = 72; // C5
    this.totalSteps = 64;
    this.rowH = 18;
    this.stepW = 20;
    this.keysW = 74;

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
    for (let p = this.maxPitch; p >= this.minPitch; p -= 1) out.push(p);
    return out;
  }

  setZoom(stepW) {
    this.stepW = Math.max(14, Math.min(44, Math.round(stepW)));
    this._syncSizes();
    this.draw();
  }

  fitWidth() {
    const avail = Math.max(320, (this.bodyScroll?.clientWidth || 860) - this.keysW - 4);
    this.stepW = Math.max(14, Math.min(38, Math.floor(avail / Math.max(16, this.totalSteps))));
    this._syncSizes();
    this.draw();
  }

  setData({ tracks, clips, notes, selectedTrackId, activeClipId = null, totalSteps }) {
    this.tracks = tracks;
    this.clips = clips;
    this.notes = notes;
    this.selectedTrackId = selectedTrackId;
    const patterns = clips.filter(c => c.track_id === selectedTrackId && !c.audio_ref_id);
    const pattern = patterns.find(c => c.id === activeClipId) || patterns[0];
    this.activeClipId = pattern?.id ?? null;
    this.originTick = pattern?.start_tick || 0;
    this._resizing = null;
    this._velDragging = null;
    // Cap Piano Roll pattern canvas to 16 bars (256 steps) so backing width stays well under browser limits
    this.totalSteps = Math.max(16, Math.min(256, Number(totalSteps) || 32));

    // Expand pitch bounds cleanly if notes fall outside C3..C5
    let lo = 48;
    let hi = 72;
    for (const n of notes) {
      if (Number.isFinite(n.pitch)) {
        if (n.pitch < lo) lo = Math.max(24, n.pitch);
        if (n.pitch > hi) hi = Math.min(96, n.pitch);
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

  setPlayhead(fractionalStep) {
    this.playheadStep = fractionalStep < 0 ? -1 : fractionalStep - (this.originTick || 0) / STEP_TICKS;
    if (this.bodyScroll?.hidden || this.gridCanvas?.offsetParent === null) return;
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

  _syncSizes() {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const numRows = this.maxPitch - this.minPitch + 1;
    const availH = this.bodyScroll?.clientHeight || 480;
    // Adapt row height smoothly so dense multi-track arrangements shine at both embedded (468px) and full-screen heights
    this.rowH = availH >= 480 ? 20 : availH >= 320 ? 16 : 13;

    const minGridW = Math.max(200, (this.bodyScroll?.clientWidth || 720) - this.keysW);
    const gridW = Math.min(16000, Math.max(minGridW, this.totalSteps * this.stepW));
    const gridH = numRows * this.rowH;
    const rulerH = this.rulerScroll?.clientHeight || 22;
    const velH = this.velocityScroll?.clientHeight || 78;

    const sizeCanvas = (canvas, w, h) => {
      if (!canvas) return;
      canvas.style.width = `${w}px`;
      canvas.style.height = `${h}px`;
      const bw = Math.round(w * dpr);
      const bh = Math.round(h * dpr);
      if (canvas.width !== bw || canvas.height !== bh) {
        canvas.width = bw;
        canvas.height = bh;
      }
    };

    sizeCanvas(this.rulerCanvas, gridW, rulerH);
    sizeCanvas(this.keysCanvas, this.keysW, gridH);
    sizeCanvas(this.gridCanvas, gridW, gridH);
    sizeCanvas(this.velocityCanvas, gridW, velH);
  }

  scrollToCenterNotes() {
    if (!this.bodyScroll) return;
    const { active } = this._partitionNotes();
    const pool = active.length ? active : this.notes.map((n) => ({ note: n }));
    if (!pool.length) return;
    const pitches = pool.map((x) => x.note.pitch).filter((p) => Number.isFinite(p));
    if (!pitches.length) return;
    const avg = pitches.reduce((a, b) => a + b, 0) / pitches.length;
    const targetRow = this.maxPitch - avg;
    const targetY = targetRow * this.rowH - this.bodyScroll.clientHeight * 0.42;
    this.bodyScroll.scrollTop = Math.max(0, targetY);
  }

  draw() {
    this._drawRuler();
    this._drawKeys();
    this._drawGrid();
    this._drawVelocity();
  }

  _drawRuler() {
    const canvas = this.rulerCanvas;
    if (!canvas) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    ctx.save();
    ctx.scale(dpr, dpr);

    ctx.fillStyle = '#0e121c';
    ctx.fillRect(0, 0, w, h);

    // Loop range accent bar at top
    const loopW = this.totalSteps * this.stepW;
    const grad = ctx.createLinearGradient(0, 0, loopW, 0);
    grad.addColorStop(0, 'rgba(34, 211, 238, 0.42)');
    grad.addColorStop(0.5, 'rgba(59, 130, 246, 0.45)');
    grad.addColorStop(1, 'rgba(168, 85, 247, 0.42)');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, loopW, 3);

    for (let s = 0; s < this.totalSteps; s += 1) {
      const x = s * this.stepW;
      const isBar = s % 16 === 0;
      const isBeat = s % 4 === 0;
      if (isBar) {
        ctx.fillStyle = 'rgba(255, 255, 255, 0.04)';
        ctx.fillRect(x, 3, this.stepW * 16, h - 3);
      }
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
        const bar = Math.floor(s / 16) + 1;
        const beat = (Math.floor(s / 4) % 4) + 1;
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
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    const now = performance.now();
    const activeTr = this._activeTrack();
    const trColor = activeTr?.color || '#22d3ee';
    const isDrums = activeTr?.voice === 'drums';

    ctx.save();
    ctx.scale(dpr, dpr);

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

        // Pitch labels on C octaves, tonic D, hover, or drum kit pads
        const lbl = noteLabel(pitch);
        const keyFontSz = this.rowH <= 14 ? 8.5 : 9.5;
        const textY = y + Math.round(this.rowH * 0.76);
        if (semi === 0) {
          ctx.fillStyle = isLit ? '#041019' : '#0f172a';
          ctx.font = `700 ${keyFontSz}px "Cascadia Mono", ui-monospace, monospace`;
          ctx.textAlign = 'right';
          ctx.fillText(isDrums ? (DRUM_LABELS[semi] || lbl) : lbl, w - 5, textY);
        } else if (semi === 2 || isHover || (isDrums && DRUM_LABELS[semi])) {
          ctx.fillStyle = isLit ? '#041019' : semi === 2 ? '#334155' : '#475569';
          ctx.font = `600 ${Math.max(8, keyFontSz - 1)}px "Cascadia Mono", ui-monospace, monospace`;
          ctx.textAlign = 'right';
          ctx.fillText(isDrums && DRUM_LABELS[semi] ? DRUM_LABELS[semi] : lbl, w - 5, textY);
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

      if (isHover || (isDrums && DRUM_LABELS[semi])) {
        ctx.fillStyle = isLit ? '#041019' : '#94a3b8';
        ctx.font = '600 8.5px "Cascadia Mono", ui-monospace, monospace';
        ctx.textAlign = 'left';
        ctx.fillText(isDrums && DRUM_LABELS[semi] ? DRUM_LABELS[semi] : noteLabel(pitch), 4, y + this.rowH - 6);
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

  _drawGrid() {
    const canvas = this.gridCanvas;
    if (!canvas) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    const pitches = this.pitches;
    const activeTr = this._activeTrack();
    const activeColor = activeTr?.color || '#3b82f6';

    ctx.save();
    ctx.scale(dpr, dpr);

    // 1. Pitch row lanes (black-key recessed lanes + D-minor scale guidance)
    for (let idx = 0; idx < pitches.length; idx += 1) {
      const pitch = pitches[idx];
      const semi = pitch % 12;
      const y = idx * this.rowH;
      if (BLACK_SEMITONES.has(semi)) {
        ctx.fillStyle = '#090c12';
      } else if (semi === 2) {
        // Tonic D subtle tint
        ctx.fillStyle = '#111827';
      } else if (D_MINOR_SCALE.has(semi)) {
        ctx.fillStyle = '#0e131e';
      } else {
        ctx.fillStyle = '#0b0f18';
      }
      ctx.fillRect(0, y, w, this.rowH);
    }

    // 2. Alternating bar shading (every 16 steps = 1 bar)
    for (let bar = 0; bar * 16 < this.totalSteps; bar += 1) {
      if (bar % 2 === 1) {
        ctx.fillStyle = 'rgba(255, 255, 255, 0.022)';
        ctx.fillRect(bar * 16 * this.stepW, 0, 16 * this.stepW, h);
      }
    }

    // 3. Horizontal lane lines (stronger below C octaves)
    for (let idx = 0; idx <= pitches.length; idx += 1) {
      const y = idx * this.rowH + 0.5;
      const pitch = pitches[idx];
      const isOctaveLine = pitch !== undefined && pitch % 12 === 11;
      ctx.strokeStyle = isOctaveLine ? 'rgba(255, 255, 255, 0.12)' : 'rgba(255, 255, 255, 0.04)';
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }

    // 4. Vertical beat / bar / 16th grid lines
    for (let s = 0; s <= this.totalSteps; s += 1) {
      const x = s * this.stepW + 0.5;
      const isBar = s % 16 === 0;
      const isBeat = s % 4 === 0;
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

    const { active, ghost } = this._partitionNotes();

    // Overlay the other patterns in clip-local coordinates.
    if (this.showGhostNotes) {
      for (const item of ghost) {
        const row = this.maxPitch - item.note.pitch;
        if (row < 0 || row >= pitches.length) continue;
        const x = item.step * this.stepW + 1;
        const y = row * this.rowH + 2;
        const nw = Math.max(6, item.lenSteps * this.stepW - 2);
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
      const row = this.maxPitch - this.hoverCell.pitch;
      if (row >= 0 && row < pitches.length) {
        ctx.fillStyle = rgba(activeColor, 0.12);
        ctx.fillRect(0, row * this.rowH, w, this.rowH);
        ctx.strokeStyle = rgba(activeColor, 0.45);
        ctx.lineWidth = 1;
        roundRectPath(ctx, this.hoverCell.step * this.stepW + 1.5, row * this.rowH + 1.5, this.stepW - 3, this.rowH - 3, 4);
        ctx.stroke();
      }
    }

    // 7. Active track's glowing rounded note capsules with inner velocity bar
    for (const item of active) {
      const row = this.maxPitch - item.note.pitch;
      if (row < 0 || row >= pitches.length) continue;
      const lenSteps = this._resizing?.note.id === item.note.id ? this._resizing.previewSteps : item.lenSteps;
      const vel = this._velDragging?.note.id === item.note.id
        ? this._velDragging.velocity
        : (item.note.velocity ?? 96);
      const velNorm = Math.max(0.12, Math.min(1, vel / 127));

      const x = item.step * this.stepW + 1.5;
      const y = row * this.rowH + 2;
      const nw = Math.max(8, lenSteps * this.stepW - 3);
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
      ctx.strokeStyle = isHit ? '#ffffff' : rgba('#ffffff', 0.42);
      ctx.lineWidth = 1;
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
        ctx.fillText(noteLabel(item.note.pitch), x + 4, y + nh - 4);
      }

      // Subtle resize grip tick on right edge
      if (nw >= 16) {
        ctx.fillStyle = 'rgba(255, 255, 255, 0.45)';
        ctx.fillRect(x + nw - 3.5, y + 4, 1.5, nh - 8);
      }
      ctx.restore();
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

  _drawVelocity() {
    const canvas = this.velocityCanvas;
    if (!canvas) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    const ctx = canvas.getContext('2d');
    const activeTr = this._activeTrack();
    const col = activeTr?.color || '#3b82f6';

    ctx.save();
    ctx.scale(dpr, dpr);

    ctx.fillStyle = '#080b11';
    ctx.fillRect(0, 0, w, h);

    // Subtle horizontal velocity reference lines (100%, 50%, 25%)
    const padTop = 10;
    const padBot = 8;
    const usableH = h - padTop - padBot;
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.05)';
    ctx.lineWidth = 1;
    for (const frac of [0, 0.5, 1]) {
      const y = Math.round(padTop + usableH * (1 - frac)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }

    // Beat / Bar vertical lines synchronized with grid
    for (let s = 0; s <= this.totalSteps; s += 4) {
      const x = s * this.stepW + 0.5;
      ctx.strokeStyle = s % 16 === 0 ? 'rgba(255, 255, 255, 0.13)' : 'rgba(255, 255, 255, 0.045)';
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }

    const { active, ghost } = this._partitionNotes();

    // Subtle ghost velocity ticks
    if (this.showGhostNotes) {
      for (const item of ghost) {
        const vel = Math.max(1, Math.min(127, item.note.velocity ?? 90));
        const x = item.step * this.stepW + this.stepW * 0.5;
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
    const pitch = this.maxPitch - Math.floor(y / this.rowH);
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
    // Sync horizontal scroll across ruler, grid body, and velocity lane
    this.bodyScroll?.addEventListener('scroll', () => {
      const sl = this.bodyScroll.scrollLeft;
      if (this.rulerScroll) this.rulerScroll.scrollLeft = sl;
      if (this.velocityScroll) this.velocityScroll.scrollLeft = sl;
    });

    // Ruler click -> seek playhead
    this.rulerCanvas?.addEventListener('pointerdown', (e) => {
      const rect = this.rulerCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const step = Math.max(0, Math.min(this.totalSteps - 1, Math.floor(x / this.stepW)));
      this.onSeekStep?.(step + (this.originTick || 0) / STEP_TICKS);
    });

    // Tactile Piano Keyboard press / glissando audition
    const keyFromEvent = (e) => {
      const rect = this.keysCanvas.getBoundingClientRect();
      const y = e.clientY - rect.top;
      const idx = Math.floor(y / this.rowH);
      return Math.max(this.minPitch, Math.min(this.maxPitch, this.maxPitch - idx));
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
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;

      if (this._resizing) {
        const deltaSteps = Math.round((x - this._resizing.startX) / this.stepW);
        this._resizing.previewSteps = Math.max(1, Math.min(32, this._resizing.origSteps + deltaSteps));
        this.draw();
        return;
      }

      const pitch = this.maxPitch - Math.floor(y / this.rowH);
      const step = Math.max(0, Math.min(this.totalSteps - 1, Math.floor(x / this.stepW)));
      const hit = this._hitTestActiveNote(x, y);
      this.gridCanvas.style.cursor = hit?.nearRightEdge ? 'ew-resize' : hit ? 'pointer' : 'crosshair';
      this.hoverCell = { pitch, step };
      if (this.statusReadoutEl && pitch >= this.minPitch && pitch <= this.maxPitch) {
        const bar = Math.floor(step / 16) + 1;
        const beat = (Math.floor(step / 4) % 4) + 1;
        const sub = (step % 4) + 1;
        const velTxt = hit ? ` · Vel ${hit.item.note.velocity ?? 96}` : '';
        this.statusReadoutEl.textContent = `${noteLabel(pitch)} · ${bar}.${beat}.${sub}${velTxt}`;
      }
      this.draw();
    });

    this.gridCanvas?.addEventListener('pointerleave', () => {
      if (this._resizing) return;
      this.hoverCell = null;
      if (this.statusReadoutEl) this.statusReadoutEl.textContent = '16th Grid · Click to draw · Drag edge to resize';
      this.draw();
    });

    this.gridCanvas?.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      const rect = this.gridCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const hit = this._hitTestActiveNote(x, y);
      if (hit && hit.nearRightEdge) {
        this._resizing = {
          note: hit.item.note,
          startX: x,
          origSteps: hit.item.lenSteps,
          previewSteps: hit.item.lenSteps,
        };
        this.gridCanvas.setPointerCapture?.(e.pointerId);
        return;
      }
      if (hit) {
        this.onToggleNote?.(hit.item.note.pitch, hit.item.step, hit.item.note);
        return;
      }
      const pitch = this.maxPitch - Math.floor(y / this.rowH);
      const step = Math.max(0, Math.min(this.totalSteps - 1, Math.floor(x / this.stepW)));
      if (pitch < this.minPitch || pitch > this.maxPitch) return;
      this.activePitches.set(pitch, performance.now() + 200);
      this.onToggleNote?.(pitch, step, null);
    });

    this.gridCanvas?.addEventListener('pointerup', () => {
      if (!this._resizing) return;
      const { note, origSteps, previewSteps } = this._resizing;
      this._resizing = null;
      if (previewSteps !== origSteps) {
        this.onResizeNote?.(note, previewSteps * STEP_TICKS);
      } else {
        this.draw();
      }
    });

    // Velocity Stem Lane interactive editing
    const pickVelocityTarget = (e) => {
      const rect = this.velocityCanvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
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
      const { note, velocity } = pickVelocityTarget(e);
      if (!note) return;
      this._velDragging = { note, velocity };
      this.velocityCanvas.setPointerCapture?.(e.pointerId);
      if (this.statusReadoutEl) this.statusReadoutEl.textContent = `${noteLabel(note.pitch)} · Velocity ${velocity}`;
      this.draw();
    });

    this.velocityCanvas?.addEventListener('pointermove', (e) => {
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

    this.velocityCanvas?.addEventListener('pointerup', () => {
      if (!this._velDragging) return;
      const { note, velocity } = this._velDragging;
      this._velDragging = null;
      this.onChangeVelocity?.(note, velocity);
    });
  }
}
