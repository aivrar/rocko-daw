// Virtualized Multi-track Audio Loop & Automation Arrangement Timeline (Canvas2D).
// Viewport-sized sticky canvas + logical scroll spacer guarantees the canvas NEVER
// exceeds browser dimension ceilings (even for 4-hour 320 BPM arrangements at DPR 2+).
// Strict CSP compliant (zero inline styles/handlers), renders true linear/exp/step curves.

export const TICKS_PER_BAR = 1920;
export const MAX_VIEWPORT_CANVAS_CSS = 4096;

export const AUTOMATION_META = {
  lowpass_hz: { label: 'Lowpass Cutoff (Hz)', min: 20, max: 20000, def: 20000, log: true, unit: 'Hz' },
  lowpass_q: { label: 'Lowpass Resonance (Q)', min: 0.5, max: 18, def: 0.707, log: false, unit: 'Q' },
  highpass_hz: { label: 'Highpass Cutoff (Hz)', min: 20, max: 12000, def: 20, log: true, unit: 'Hz' },
  gain_db: { label: 'Track Gain (dB)', min: -60, max: 12, def: 0, log: false, unit: 'dB' },
  sidechain_depth: { label: 'Sidechain Pump', min: 0, max: 1, def: 0, log: false, unit: '%' },
  delay_wet: { label: 'Dub Delay Send', min: 0, max: 1, def: 0, log: false, unit: '%' },
  reverb_wet: { label: 'Warehouse Reverb', min: 0, max: 1, def: 0, log: false, unit: '%' },
  pan: { label: 'Stereo Pan', min: -1, max: 1, def: 0, log: false, unit: '' },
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

export function formatTimecode(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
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

export class ArrangementTimeline {
  constructor(canvas, scrollEl, { onSeekBar, onEditAutomation, onSelectTrack }) {
    this.canvas = canvas;
    this.scrollEl = scrollEl;
    this.spacerEl = scrollEl?.querySelector?.('.arrange-spacer') || null;
    this.onSeekBar = onSeekBar;
    this.onEditAutomation = onEditAutomation;
    this.onSelectTrack = onSelectTrack;

    this.tracks = [];
    this.clips = [];
    this.automation = [];
    this.selectedTrackId = null;
    this.activeParam = 'lowpass_hz';
    this.bpm = 130;
    this.totalBars = 16;
    this.barWidth = 36;
    this.laneHeight = 56;
    this.rulerHeight = 26;
    this.gutterWidth = 112;
    this.playheadStep = -1;

    this._bindInput();
  }

  _logicalWidth() {
    return Math.max(
      this.scrollEl?.clientWidth || 640,
      this.gutterWidth + this.totalBars * this.barWidth + 24,
    );
  }

  _logicalHeight() {
    return Math.max(
      this.scrollEl?.clientHeight || 260,
      this.rulerHeight + Math.max(1, this.tracks.length) * this.laneHeight + 16,
    );
  }

  _syncSpacer() {
    if (!this.spacerEl) return;
    this.spacerEl.style.width = `${this._logicalWidth()}px`;
    this.spacerEl.style.height = `${this._logicalHeight()}px`;
  }

  setState({ tracks, clips, automation, selectedTrackId, bpm, totalBars }) {
    this.tracks = tracks || [];
    this.clips = clips || [];
    this.automation = automation || [];
    this.selectedTrackId = selectedTrackId || null;
    this.bpm = Math.max(20, Number(bpm) || 130);
    this.totalBars = Math.max(4, Number(totalBars) || 16);
    this._syncSpacer();
    this.draw();
  }

  setParam(param) {
    if (Object.hasOwn(AUTOMATION_META, param)) {
      this.activeParam = param;
      this.draw();
    }
  }

  setZoom(pxPerBar) {
    this.barWidth = Math.max(4, Math.min(120, Math.round(pxPerBar)));
    this._syncSpacer();
    this.draw();
  }

  fitWidth() {
    const avail = Math.max(320, (this.scrollEl?.clientWidth || 720) - this.gutterWidth - 16);
    this.barWidth = Math.max(4, Math.min(72, Math.floor(avail / Math.max(4, this.totalBars))));
    this._syncSpacer();
    this.draw();
  }

  setPlayhead(step) {
    this.playheadStep = step;
    if (!this.canvas || !this.scrollEl || this.scrollEl.hidden || this.canvas.offsetParent === null) return;
    this.draw();
  }

  _bindInput() {
    if (this.scrollEl) {
      this.scrollEl.addEventListener('scroll', () => this.draw(), { passive: true });
      if (typeof ResizeObserver === 'function') {
        this._ro = new ResizeObserver(() => this.draw());
        this._ro.observe(this.scrollEl);
      }
    }
    if (!this.canvas) return;
    this.canvas.addEventListener('pointerdown', (e) => {
      const rect = this.canvas.getBoundingClientRect();
      const vx = e.clientX - rect.left;
      const vy = e.clientY - rect.top;
      const scrollLeft = this.scrollEl?.scrollLeft || 0;
      const scrollTop = this.scrollEl?.scrollTop || 0;

      // Click on ruler -> seek playhead to clicked bar
      if (vy < this.rulerHeight && vx >= this.gutterWidth) {
        const logicalX = vx + scrollLeft;
        const bar = Math.max(0, Math.min(this.totalBars - 1, Math.floor((logicalX - this.gutterWidth) / this.barWidth)));
        this.onSeekBar?.(bar);
        return;
      }

      const logicalY = vy + scrollTop;
      const laneIdx = Math.floor((logicalY - this.rulerHeight) / this.laneHeight);
      if (laneIdx < 0 || laneIdx >= this.tracks.length) return;
      const track = this.tracks[laneIdx];

      // Click sticky track gutter -> select track
      if (vx < this.gutterWidth) {
        this.onSelectTrack?.(track.id);
        return;
      }

      if (track.id !== this.selectedTrackId) {
        this.onSelectTrack?.(track.id);
        return;
      }

      const logicalX = vx + scrollLeft;
      const barFloat = Math.max(0, (logicalX - this.gutterWidth) / this.barWidth);
      const tick = Math.round(barFloat * 4) * 480;
      const laneTop = this.rulerHeight + laneIdx * this.laneHeight + 6;
      const laneInner = this.laneHeight - 12;
      const normY = 1 - Math.max(0, Math.min(1, (logicalY - laneTop) / laneInner));
      const value = normToValue(this.activeParam, normY);
      this.onEditAutomation?.({
        trackId: track.id,
        param: this.activeParam,
        tick,
        value,
        remove: e.shiftKey,
      });
    });
  }

  _drawCurveSegment(ctx, x0, y0, x1, y1, p0, p1, laneTop, innerH) {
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
        const sy = laneTop + (1 - valueToNorm(this.activeParam, v)) * innerH;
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

    // Viewport-culled visible bar & tick range
    const firstVisBar = Math.max(0, Math.floor((scrollLeft - 8) / this.barWidth));
    const lastVisBar = Math.min(this.totalBars, Math.ceil((scrollLeft + cssW - this.gutterWidth + 8) / this.barWidth));
    const visStartTick = Math.max(0, firstVisBar * TICKS_PER_BAR);
    const visEndTick = (lastVisBar + 1) * TICKS_PER_BAR;

    // Recessed chassis background
    ctx.fillStyle = '#0b0e16';
    ctx.fillRect(0, 0, cssW, cssH);

    // Track lanes (only visible rows!)
    const clipsByTrack = new Map();
    for (const c of this.clips) {
      const cs = Number(c.start_tick) || 0;
      const ce = cs + (Number(c.length_ticks) || 0);
      if (ce < visStartTick || cs > visEndTick) continue;
      if (!clipsByTrack.has(c.track_id)) clipsByTrack.set(c.track_id, []);
      clipsByTrack.get(c.track_id).push(c);
    }
    const autoMap = new Map();
    for (const a of this.automation) {
      if (a.enabled !== false) autoMap.set(`${a.track_id}:${a.param}`, a);
    }

    const firstLane = Math.max(0, Math.floor((scrollTop - 4) / this.laneHeight));
    const lastLane = Math.min(this.tracks.length - 1, Math.ceil((scrollTop + cssH - this.rulerHeight) / this.laneHeight));

    // Draw lane backgrounds, clips, and automation curves in timeline space
    ctx.save();
    ctx.beginPath();
    ctx.rect(this.gutterWidth, this.rulerHeight, Math.max(0, cssW - this.gutterWidth), Math.max(0, cssH - this.rulerHeight));
    ctx.clip();

    for (let idx = firstLane; idx <= lastLane; idx += 1) {
      const tr = this.tracks[idx];
      const y0 = this.rulerHeight + idx * this.laneHeight - scrollTop;
      const isSelected = tr.id === this.selectedTrackId;
      ctx.fillStyle = isSelected ? 'rgba(34, 211, 238, 0.06)' : (idx % 2 === 0 ? '#0d111b' : '#0f1420');
      ctx.fillRect(this.gutterWidth, y0, cssW - this.gutterWidth, this.laneHeight);

      ctx.strokeStyle = 'rgba(255,255,255,0.06)';
      ctx.beginPath();
      ctx.moveTo(this.gutterWidth, y0 + this.laneHeight - 0.5);
      ctx.lineTo(cssW, y0 + this.laneHeight - 0.5);
      ctx.stroke();

      // Visible clips
      const laneClips = clipsByTrack.get(tr.id) || [];
      for (const c of laneClips) {
        const rawCx = this.gutterWidth + ((c.start_tick || 0) / TICKS_PER_BAR) * this.barWidth - scrollLeft;
        const rawCw = Math.max(4, ((c.length_ticks || 0) / TICKS_PER_BAR) * this.barWidth);
        const visL = Math.max(this.gutterWidth, rawCx);
        const visR = Math.min(cssW, rawCx + rawCw);
        if (visR <= visL) continue;
        const cy = y0 + 6;
        const ch = this.laneHeight - 12;

        ctx.fillStyle = c.audio_ref_id ? 'rgba(34, 211, 238, 0.18)' : 'rgba(168, 85, 247, 0.18)';
        ctx.fillRect(visL, cy, visR - visL, ch);
        ctx.strokeStyle = tr.color || '#22d3ee';
        ctx.lineWidth = isSelected ? 1.5 : 1;
        ctx.strokeRect(rawCx + 0.5, cy + 0.5, Math.max(1, rawCw - 1), ch - 1);

        if (c.loop_enabled && c.loop_length_ticks > 0) {
          const stepPx = (c.loop_length_ticks / TICKS_PER_BAR) * this.barWidth;
          if (stepPx >= 6) {
            const firstIter = Math.max(1, Math.floor((visL - rawCx) / stepPx));
            ctx.save();
            ctx.strokeStyle = 'rgba(255,255,255,0.22)';
            ctx.setLineDash([2, 3]);
            for (let lx = rawCx + firstIter * stepPx; lx < Math.min(visR, rawCx + rawCw - 2); lx += stepPx) {
              ctx.beginPath();
              ctx.moveTo(lx + 0.5, cy + 2);
              ctx.lineTo(lx + 0.5, cy + ch - 2);
              ctx.stroke();
            }
            ctx.restore();
          }
        }

        const availW = visR - Math.max(rawCx + 5, this.gutterWidth + 4);
        if (availW >= 28) {
          ctx.fillStyle = '#e2e8f0';
          ctx.font = '600 10px ui-monospace, monospace';
          const tag = c.loop_enabled ? `↻ ${c.name || c.id}` : (c.name || c.id);
          ctx.fillText(String(tag).slice(0, Math.floor(availW / 6.5)), Math.max(rawCx + 5, this.gutterWidth + 4), cy + 14);
        }
      }

      // Interactive Automation Curve overlay (true linear/exp/step interpolation, viewport culled)
      const lane = autoMap.get(`${tr.id}:${this.activeParam}`);
      if (lane && Array.isArray(lane.points) && lane.points.length) {
        const pts = lane.points;
        const top = y0 + 6;
        const innerH = this.laneHeight - 12;
        const toX = (tick) => this.gutterWidth + (tick / TICKS_PER_BAR) * this.barWidth - scrollLeft;
        const toY = (val) => top + (1 - valueToNorm(this.activeParam, val)) * innerH;

        ctx.save();
        ctx.strokeStyle = isSelected ? '#22d3ee' : 'rgba(34, 211, 238, 0.45)';
        ctx.lineWidth = isSelected ? 2 : 1.25;
        ctx.beginPath();
        let started = false;
        for (let pIdx = 0; pIdx < pts.length; pIdx += 1) {
          const p = pts[pIdx];
          const next = pts[pIdx + 1];
          const prev = pts[pIdx - 1];
          const inBand = (p.tick >= visStartTick && p.tick <= visEndTick)
            || (next && next.tick >= visStartTick && p.tick <= visEndTick)
            || (prev && prev.tick <= visEndTick && p.tick >= visStartTick);
          if (!inBand) continue;
          const px = toX(p.tick);
          const py = toY(p.value);
          if (!started) {
            ctx.moveTo(px, py);
            started = true;
          } else {
            const pPrev = pts[pIdx - 1];
            this._drawCurveSegment(ctx, toX(pPrev.tick), toY(pPrev.value), px, py, pPrev, p, top, innerH);
          }
        }
        ctx.stroke();

        if (isSelected) {
          for (const pt of pts) {
            if (pt.tick < visStartTick || pt.tick > visEndTick) continue;
            const px = toX(pt.tick);
            const py = toY(pt.value);
            ctx.fillStyle = '#050b14';
            ctx.beginPath();
            ctx.arc(px, py, 4, 0, Math.PI * 2);
            ctx.fill();
            ctx.strokeStyle = '#22d3ee';
            ctx.lineWidth = 1.6;
            ctx.stroke();
          }
        }
        ctx.restore();
      }
    }

    // Visible bar gridlines
    const barStep = this.barWidth >= 32 ? 1 : this.barWidth >= 14 ? 4 : this.barWidth >= 7 ? 8 : 16;
    for (let bar = firstVisBar; bar <= lastVisBar; bar += 1) {
      const x = this.gutterWidth + bar * this.barWidth - scrollLeft;
      const major = bar % Math.max(4, barStep) === 0;
      if (major || this.barWidth >= 20) {
        ctx.strokeStyle = major ? 'rgba(255,255,255,0.10)' : 'rgba(255,255,255,0.035)';
        ctx.beginPath();
        ctx.moveTo(x + 0.5, this.rulerHeight);
        ctx.lineTo(x + 0.5, cssH);
        ctx.stroke();
      }
    }

    // Playhead laser (clipped to timeline area)
    if (this.playheadStep >= 0) {
      const px = this.gutterWidth + (this.playheadStep / 16) * this.barWidth - scrollLeft;
      if (px >= this.gutterWidth && px <= cssW) {
        ctx.strokeStyle = '#22c55e';
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(px + 0.5, this.rulerHeight);
        ctx.lineTo(px + 0.5, cssH);
        ctx.stroke();
      }
    }
    ctx.restore();

    // Pinned left track gutter
    ctx.fillStyle = '#121723';
    ctx.fillRect(0, this.rulerHeight, this.gutterWidth, cssH - this.rulerHeight);
    for (let idx = firstLane; idx <= lastLane; idx += 1) {
      const tr = this.tracks[idx];
      const y0 = this.rulerHeight + idx * this.laneHeight - scrollTop;
      if (y0 + this.laneHeight < this.rulerHeight || y0 > cssH) continue;
      const isSelected = tr.id === this.selectedTrackId;
      ctx.fillStyle = isSelected ? '#172033' : '#121723';
      ctx.fillRect(0, Math.max(this.rulerHeight, y0), this.gutterWidth, this.laneHeight - 1);
      ctx.fillStyle = tr.color || '#22d3ee';
      ctx.fillRect(0, Math.max(this.rulerHeight, y0), 4, this.laneHeight - 1);
      if (y0 >= this.rulerHeight - 6) {
        ctx.fillStyle = isSelected ? '#f8fafc' : '#cbd5e1';
        ctx.font = isSelected ? '700 11px system-ui, sans-serif' : '500 11px system-ui, sans-serif';
        ctx.fillText(String(tr.name || tr.id).slice(0, 14), 10, y0 + 22);
        ctx.fillStyle = '#64748b';
        ctx.font = '500 9.5px ui-monospace, monospace';
        ctx.fillText((tr.role || tr.kind || tr.voice || 'audio').toUpperCase(), 10, y0 + 38);
      }
      ctx.strokeStyle = 'rgba(255,255,255,0.06)';
      ctx.beginPath();
      ctx.moveTo(0, y0 + this.laneHeight - 0.5);
      ctx.lineTo(this.gutterWidth, y0 + this.laneHeight - 0.5);
      ctx.stroke();
    }

    // Pinned top ruler strip
    ctx.fillStyle = '#121723';
    ctx.fillRect(0, 0, cssW, this.rulerHeight);
    ctx.strokeStyle = 'rgba(255,255,255,0.08)';
    ctx.beginPath();
    ctx.moveTo(0, this.rulerHeight - 0.5);
    ctx.lineTo(cssW, this.rulerHeight - 0.5);
    ctx.stroke();

    const barSec = (4 * 60) / this.bpm;
    const firstLabelBar = Math.floor(firstVisBar / barStep) * barStep;
    ctx.save();
    ctx.beginPath();
    ctx.rect(this.gutterWidth, 0, Math.max(0, cssW - this.gutterWidth), this.rulerHeight);
    ctx.clip();
    for (let bar = firstLabelBar; bar <= lastVisBar; bar += barStep) {
      if (bar < 0 || bar >= this.totalBars) continue;
      const x = this.gutterWidth + bar * this.barWidth - scrollLeft;
      ctx.fillStyle = '#94a3b8';
      ctx.font = '600 10px ui-monospace, monospace';
      const label = this.barWidth * barStep >= 64
        ? `${bar + 1} · ${formatTimecode(bar * barSec)}`
        : `${bar + 1}`;
      ctx.fillText(label, x + 4, 16);
    }
    if (this.playheadStep >= 0) {
      const px = this.gutterWidth + (this.playheadStep / 16) * this.barWidth - scrollLeft;
      if (px >= this.gutterWidth && px <= cssW) {
        ctx.fillStyle = '#22c55e';
        ctx.fillRect(px - 2, 0, 5, 6);
      }
    }
    ctx.restore();

    // Pinned corner header + gutter seam
    ctx.fillStyle = '#121723';
    ctx.fillRect(0, 0, this.gutterWidth, this.rulerHeight - 1);
    ctx.fillStyle = '#64748b';
    ctx.font = '600 10px ui-monospace, monospace';
    ctx.fillText('TRACKS / LOOPS', 8, 16);
    ctx.strokeStyle = 'rgba(255,255,255,0.12)';
    ctx.beginPath();
    ctx.moveTo(this.gutterWidth - 0.5, 0);
    ctx.lineTo(this.gutterWidth - 0.5, cssH);
    ctx.stroke();
  }
}
