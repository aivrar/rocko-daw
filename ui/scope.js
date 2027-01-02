// High-DPI Canvas2D Stereo Oscilloscope + FFT Frequency Spectrum + LED VU Peak Meters.

// Keep variable geometry and track colours in the linked, same-origin sheet.
// Selectors are fixed UI IDs or numeric row indices, never project text.
const studioRules = new Map();
export function studioRule(selector) {
  let rule = studioRules.get(selector);
  if (rule) return rule;
  const sheet = globalThis.document?.getElementById?.('daw-styles')?.sheet;
  if (!sheet) return null;
  try {
    const i = sheet.insertRule(selector + ' {}', sheet.cssRules.length);
    rule = sheet.cssRules[i].style;
    studioRules.set(selector, rule);
    return rule;
  } catch {
    return null;
  }
}

const sizes = new WeakMap();
let sizeRevision = 0;
export function canvasSizeRevision() { return sizeRevision; }

// Observe each new canvas once. Weak keys and per-element observers let a
// replaced mixer strip and its observer be collected together.
export function canvasSize(canvas) {
  if (!sizes.has(canvas)) {
    const measure = rect => {
      const w = Math.round(rect.width);
      const h = Math.round(rect.height);
      sizes.set(canvas, w && h ? { w, h } : null);
      sizeRevision++;
    };
    if (typeof ResizeObserver === 'function') {
      sizes.set(canvas, null);
      new ResizeObserver(([entry]) => measure(entry.contentRect)).observe(canvas);
    } else {
      measure(canvas.getBoundingClientRect());
    }
  }
  const size = sizes.get(canvas);
  if (!size || canvas.hidden) return null;
  const dpr = Math.min(2, globalThis.window?.devicePixelRatio || 1);
  if (size.dpr !== dpr) {
    size.dpr = dpr;
    canvas.width = Math.round(size.w * dpr);
    canvas.height = Math.round(size.h * dpr);
  }
  return size;
}

export class MasterScopeVisualizer {
  constructor(canvas, modeTagEl, meterElements = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.modeTagEl = modeTagEl;
    this.meterElements = meterElements;
    this.mode = 'combined';
    this.timeBuf = new Float32Array(256);
    this.rightBuf = new Float32Array(256);
    this.freqBuf = new Uint8Array(512);
    this.barCount = 32;
    this.barPeaks = new Float32Array(this.barCount);
    this.barSmooth = new Float32Array(this.barCount);
  }

  setMode(mode) {
    if (['scope', 'spectrum', 'vectorscope', 'combined'].includes(mode)) this.mode = mode;
  }

  renderBroadcastMeter(engine) {
    const { lufs, truePeak, correlation, correlationText, masterStrip } = this.meterElements;
    if (!lufs && !truePeak && !correlation && !masterStrip) return;
    const frame = engine.getBroadcastMeter?.();
    if (!frame) return;
    const show = value => Number.isFinite(value) ? value.toFixed(1) : '—';
    if (lufs) lufs.textContent = 'M ' + show(frame.momentary) + ' / S ' + show(frame.shortTerm) + ' / I ' + show(frame.integrated) + ' LUFS';
    if (truePeak) truePeak.textContent = show(frame.truePeak) + ' dBTP';
    if (correlation) correlation.value = frame.correlation;
    if (correlationText) correlationText.textContent = frame.correlation.toFixed(2);
    if (masterStrip) masterStrip.textContent = show(frame.integrated) + ' LUFS / ' + show(frame.truePeak) + ' dBTP';
    return frame;
  }

  render(engine, now = performance.now()) {
    if (globalThis.document?.hidden) return;
    const broadcastFrame = this.renderBroadcastMeter(engine);
    if (!this.canvas || !this.ctx) return;
    const size = canvasSize(this.canvas);
    if (!size || (this._size === size && now - this._lastFrame < 32)) return;
    this._size = size;
    this._lastFrame = now;
    const { w, h, dpr } = size;
    const ctx = this.ctx;
    ctx.save();
    ctx.scale(dpr, dpr);

    // Recessed OLED background + subtle reticle
    ctx.fillStyle = '#05080e';
    ctx.fillRect(0, 0, w, h);

    ctx.strokeStyle = 'rgba(56, 189, 248, 0.08)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, Math.floor(h * 0.5) + 0.5);
    ctx.lineTo(w, Math.floor(h * 0.5) + 0.5);
    for (let x = 1; x < 6; x += 1) {
      const gx = Math.floor((w / 6) * x) + 0.5;
      ctx.moveTo(gx, 0);
      ctx.lineTo(gx, h);
    }
    ctx.stroke();

    const hasAudio = engine.getScopeBuffers(this.timeBuf, this.freqBuf, this.rightBuf);
    const isLive = hasAudio && (this.timeBuf.some(hasSignal) || this.rightBuf.some(hasSignal));

    if (this.modeTagEl && this._live !== isLive) {
      this._live = isLive;
      this.modeTagEl.textContent = isLive ? 'LIVE DSP' : 'STANDBY';
      this.modeTagEl.classList.toggle('live', isLive);
    }

    if (this.mode === 'vectorscope') {
      const frame = broadcastFrame || engine.getBroadcastMeter?.();
      const left = frame?.left || this.timeBuf;
      const right = frame?.right || this.rightBuf;
      ctx.strokeStyle = '#69e8c7';
      ctx.beginPath();
      const scale = Math.min(w, h) * 0.46;
      for (let i = 0; i < Math.min(left.length, right.length); i++) {
        const x = w / 2 + (left[i] - right[i]) * scale / 2;
        const y = h / 2 - (left[i] + right[i]) * scale / 2;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
      ctx.restore();
      return;
    }

    if (!isLive) {
      this.barSmooth.fill(0);
      this.barPeaks.fill(0);
      ctx.fillStyle = '#286070';
      ctx.fillRect(5, Math.floor(h / 2), w - 10, 1);
      ctx.restore();
      return;
    }
    const barGap = 2;
    const padX = 6;
    const topPad = 12; // Reserve clean headroom for OLED tags
    const usableW = w - padX * 2;
    const usableH = Math.max(14, h - topPad - 3);
    const barW = Math.max(2, (usableW - barGap * (this.barCount - 1)) / this.barCount);

    // 1. FFT Frequency Spectrum Layer
    for (let i = 0; this.mode !== 'scope' && i < this.barCount; i += 1) {
      const startBin = Math.floor(Math.pow(i / this.barCount, 1.55) * 240);
      const endBin = Math.max(startBin + 1, Math.floor(Math.pow((i + 1) / this.barCount, 1.55) * 240));
      let sum = 0;
      for (let b = startBin; b < endBin; b += 1) sum += this.freqBuf[b];
      const target = Math.min(1, (sum / (endBin - startBin) / 255) * 1.25);

      this.barSmooth[i] += (target - this.barSmooth[i]) * (target > this.barSmooth[i] ? 0.45 : 0.16);
      this.barPeaks[i] = Math.max(this.barPeaks[i] - 0.014, this.barSmooth[i]);

      const barH = Math.max(2, this.barSmooth[i] * usableH);
      const x = padX + i * (barW + barGap);
      const y = h - 3 - barH;
      const frac = i / this.barCount;
      const hue = 188 + frac * 92; // Electric cyan -> cobalt -> violet
      const alpha = 0.54;
      ctx.fillStyle = `hsla(${hue}, 92%, 58%, ${alpha})`;
      ctx.fillRect(x, y, barW, barH);

      // Peak-hold micro LED cap
      const peakY = h - 4 - this.barPeaks[i] * usableH;
      ctx.fillStyle = `hsla(${hue}, 98%, 74%, 0.92)`;
      ctx.fillRect(x, Math.max(topPad, peakY), barW, 1.5);
    }

    // 2. Dual-Trace Stereo Oscilloscope Overlay
    const midY = topPad + usableH * 0.48;
    const ampScale = usableH * 0.46;

    for (const samples of this.mode === 'spectrum' ? [] : [this.rightBuf, this.timeBuf]) {
      ctx.beginPath();
      ctx.lineWidth = 1.3;
      ctx.shadowColor = ctx.strokeStyle = samples === this.timeBuf ? '#22d3ee' : '#c084fc';
      ctx.shadowBlur = 5;
      for (let i = 0; i < samples.length; i++) {
        const x = padX + i * usableW / (samples.length - 1);
        const y = midY - Math.max(-1, Math.min(1, samples[i] * 1.5)) * ampScale;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    ctx.restore();
  }
}

function hasSignal(sample) {
  return Math.abs(sample) > 0.0001;
}

export function drawEqSpectrumOverlay(ctx, freqBins, sampleRate, w, h, freqToXFn) {
  if (!freqBins?.length || !sampleRate) return;
  ctx.save();
  const fill = ctx.createLinearGradient(0, 0, 0, h);
  fill.addColorStop(0, 'rgba(103,232,249,0.42)');
  fill.addColorStop(1, 'rgba(56,189,248,0.04)');
  ctx.beginPath();
  ctx.moveTo(0, h);
  for (let i = 1; i < freqBins.length; i++) {
    const hz = i * sampleRate / (2 * freqBins.length);
    if (hz > 20000) break;
    ctx.lineTo(freqToXFn(hz, w), h * (1 - freqBins[i] / 255));
  }
  ctx.lineTo(w, h);
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.shadowBlur = 4;
  ctx.shadowColor = '#38bdf8';
  ctx.strokeStyle = 'rgba(125,211,252,0.6)';
  ctx.stroke();
  ctx.restore();
}

// Reusable Horizontal Stereo Segmented LED VU Peak Meter renderer
export class LedMeterState {
  constructor() {
    this.l = 0;
    this.r = 0;
    this.peakL = 0;
    this.peakR = 0;
    this.holdL = 0;
    this.holdR = 0;
  }

  get settled() {
    return !(this.l || this.r || this.peakL || this.peakR);
  }

  update(inL, inR) {
    // Fast attack, smooth analog ballistic release
    this.l = inL > this.l ? this.l + (inL - this.l) * 0.65 : this.l * 0.86;
    this.r = inR > this.r ? this.r + (inR - this.r) * 0.65 : this.r * 0.86;
    if (this.l < 0.002) this.l = 0;
    if (this.r < 0.002) this.r = 0;

    if (this.l >= this.peakL) {
      this.peakL = this.l;
      this.holdL = 24;
    } else if (this.holdL > 0) {
      this.holdL -= 1;
    } else {
      this.peakL = Math.max(this.l, this.peakL - 0.025);
    }

    if (this.r >= this.peakR) {
      this.peakR = this.r;
      this.holdR = 24;
    } else if (this.holdR > 0) {
      this.holdR -= 1;
    } else {
      this.peakR = Math.max(this.r, this.peakR - 0.025);
    }
  }
}

export function drawStereoLedMeter(canvas, state, segments = 22) {
  const size = canvas && canvasSize(canvas);
  if (!size) return;
  const { w, h, dpr } = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.save();
  ctx.scale(dpr, dpr);

  ctx.fillStyle = '#06080e';
  ctx.fillRect(0, 0, w, h);

  const pad = 2;
  const gapX = 1.5;
  const gapY = 2;
  const segW = (w - pad * 2 - gapX * (segments - 1)) / segments;
  const barH = Math.max(2, (h - pad * 2 - gapY) / 2);

  const drawChannel = (val, peak, y) => {
    const litCount = Math.round(val * segments);
    const peakIdx = peak > 0.03 ? Math.min(segments - 1, Math.floor(peak * segments)) : -1;
    for (let i = 0; i < segments; i += 1) {
      const frac = i / segments;
      const x = pad + i * (segW + gapX);
      const isLit = i < litCount;
      const isPeak = i === peakIdx;
      let color;
      if (frac >= 0.86) {
        color = isLit || isPeak ? '#ef4444' : 'rgba(239, 68, 68, 0.14)';
      } else if (frac >= 0.66) {
        color = isLit || isPeak ? '#f59e0b' : 'rgba(245, 158, 11, 0.13)';
      } else {
        color = isLit || isPeak ? '#22c55e' : 'rgba(34, 197, 94, 0.12)';
      }
      ctx.fillStyle = color;
      ctx.fillRect(x, y, Math.max(1.5, segW), barH);
    }
  };

  drawChannel(state.l, state.peakL, pad);
  drawChannel(state.r, state.peakR, pad + barH + gapY);

  ctx.restore();
}

// Pro Tools-style Vertical Stereo Segmented LED VU Meter (used in Track Headers & Mix Console)
export function drawVerticalStereoLedMeter(canvas, state, segments = 18) {
  const size = canvas && canvasSize(canvas);
  if (!size) return;
  const { w, h, dpr } = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.save();
  ctx.scale(dpr, dpr);

  ctx.fillStyle = '#06080d';
  ctx.fillRect(0, 0, w, h);

  const pad = 1.5;
  const gapX = 1.5;
  const gapY = 1.2;
  const barW = Math.max(2, (w - pad * 2 - gapX) / 2);
  const segH = Math.max(1.5, (h - pad * 2 - gapY * (segments - 1)) / segments);

  const drawCol = (val, peak, x) => {
    const litCount = Math.round(val * segments);
    const peakIdx = peak > 0.03 ? Math.min(segments - 1, Math.floor(peak * segments)) : -1;
    for (let i = 0; i < segments; i += 1) {
      const frac = i / segments;
      const y = h - pad - (i + 1) * segH - i * gapY;
      const isLit = i < litCount;
      const isPeak = i === peakIdx;
      let color;
      if (frac >= 0.86) {
        color = isLit || isPeak ? '#ef4444' : 'rgba(239, 68, 68, 0.14)';
      } else if (frac >= 0.66) {
        color = isLit || isPeak ? '#f59e0b' : 'rgba(245, 158, 11, 0.13)';
      } else {
        color = isLit || isPeak ? '#22c55e' : 'rgba(34, 197, 94, 0.12)';
      }
      ctx.fillStyle = color;
      ctx.fillRect(x, y, barW, segH);
    }
  };

  drawCol(state.l, state.peakL, pad);
  drawCol(state.r, state.peakR, pad + barW + gapX);
  ctx.restore();
}
