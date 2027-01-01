// High-DPI Canvas2D Stereo Oscilloscope + FFT Frequency Spectrum + LED VU Peak Meters.

export class MasterScopeVisualizer {
  constructor(canvas, modeTagEl) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.modeTagEl = modeTagEl;
    this.timeBuf = new Float32Array(1024);
    this.freqBuf = new Uint8Array(512);
    this.barCount = 32;
    this.barPeaks = new Float32Array(this.barCount);
    this.barSmooth = new Float32Array(this.barCount);
    this.phase = 0;
  }

  render(engine, nowMs) {
    const canvas = this.canvas;
    if (!canvas) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(120, Math.round(rect.width));
    const h = Math.max(36, Math.round(rect.height));
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }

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

    const hasAudio = engine.getScopeBuffers(this.timeBuf, this.freqBuf);
    let signalEnergy = 0;
    if (hasAudio) {
      for (let i = 0; i < this.timeBuf.length; i += 8) {
        signalEnergy += Math.abs(this.timeBuf[i]);
      }
      signalEnergy /= (this.timeBuf.length / 8);
    }
    const isLive = hasAudio && (engine.playing || signalEnergy > 0.0025);

    if (this.modeTagEl) {
      this.modeTagEl.textContent = isLive ? 'LIVE DSP' : 'STANDBY';
      this.modeTagEl.classList.toggle('live', isLive);
    }

    const t = nowMs * 0.001;
    const barGap = 2;
    const padX = 6;
    const topPad = 12; // Reserve clean headroom for OLED tags
    const usableW = w - padX * 2;
    const usableH = Math.max(14, h - topPad - 3);
    const barW = Math.max(2, (usableW - barGap * (this.barCount - 1)) / this.barCount);

    // 1. FFT Frequency Spectrum Layer
    for (let i = 0; i < this.barCount; i += 1) {
      let target = 0;
      if (isLive) {
        // Logarithmic bin mapping across 512 FFT bins
        const startBin = Math.floor(Math.pow(i / this.barCount, 1.55) * 240);
        const endBin = Math.max(startBin + 1, Math.floor(Math.pow((i + 1) / this.barCount, 1.55) * 240));
        let sum = 0;
        for (let b = startBin; b < endBin; b += 1) sum += this.freqBuf[b];
        target = Math.min(1, (sum / (endBin - startBin) / 255) * 1.25);
      } else {
        // Subtle breathing standby spectral preview
        const norm = i / this.barCount;
        const bell = Math.exp(-Math.pow((norm - 0.34) * 3.1, 2));
        const bell2 = 0.55 * Math.exp(-Math.pow((norm - 0.68) * 4.2, 2));
        const ripple = 0.14 * Math.sin(t * 2.1 + i * 0.45) + 0.08 * Math.cos(t * 1.3 - i * 0.28);
        target = Math.max(0.06, Math.min(0.56, (bell + bell2) * 0.38 + ripple * 0.32));
      }

      this.barSmooth[i] += (target - this.barSmooth[i]) * (target > this.barSmooth[i] ? 0.45 : 0.16);
      this.barPeaks[i] = Math.max(this.barPeaks[i] - 0.014, this.barSmooth[i]);

      const barH = Math.max(2, this.barSmooth[i] * usableH);
      const x = padX + i * (barW + barGap);
      const y = h - 3 - barH;
      const frac = i / this.barCount;
      const hue = 188 + frac * 92; // Electric cyan -> cobalt -> violet
      const alpha = isLive ? 0.54 : 0.3;
      ctx.fillStyle = `hsla(${hue}, 92%, 58%, ${alpha})`;
      ctx.fillRect(x, y, barW, barH);

      // Peak-hold micro LED cap
      const peakY = h - 4 - this.barPeaks[i] * usableH;
      ctx.fillStyle = `hsla(${hue}, 98%, 74%, ${isLive ? 0.92 : 0.5})`;
      ctx.fillRect(x, Math.max(topPad, peakY), barW, 1.5);
    }

    // 2. Dual-Trace Stereo Oscilloscope Overlay
    const midY = topPad + usableH * 0.48;
    const ampScale = usableH * 0.46;

    // Secondary R-channel soft violet trace
    ctx.beginPath();
    ctx.lineWidth = 1.25;
    ctx.strokeStyle = isLive ? 'rgba(168, 85, 247, 0.72)' : 'rgba(168, 85, 247, 0.42)';
    const samples = 96;
    for (let i = 0; i < samples; i += 1) {
      const px = padX + (i / (samples - 1)) * usableW;
      let val;
      if (isLive) {
        const idx = Math.floor((i / samples) * (this.timeBuf.length - 16)) + 12;
        val = this.timeBuf[idx] * 1.45;
      } else {
        const u = (i / (samples - 1)) * Math.PI * 2;
        const env = Math.sin((i / (samples - 1)) * Math.PI);
        val = (0.36 * Math.sin(u * 2.0 - t * 2.2) + 0.18 * Math.sin(u * 5.0 + t * 1.6)) * env;
      }
      const py = midY - Math.max(-1, Math.min(1, val)) * ampScale;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.stroke();

    // Primary L-channel bright electric cyan glowing trace
    ctx.save();
    ctx.beginPath();
    ctx.lineWidth = 1.65;
    ctx.strokeStyle = isLive ? '#22d3ee' : 'rgba(34, 211, 238, 0.78)';
    ctx.shadowColor = '#22d3ee';
    ctx.shadowBlur = isLive ? 8 : 5;
    for (let i = 0; i < samples; i += 1) {
      const px = padX + (i / (samples - 1)) * usableW;
      let val;
      if (isLive) {
        const idx = Math.floor((i / samples) * this.timeBuf.length);
        val = this.timeBuf[idx] * 1.55;
      } else {
        const u = (i / (samples - 1)) * Math.PI * 2;
        const env = Math.sin((i / (samples - 1)) * Math.PI);
        val = (0.44 * Math.sin(u * 3.0 + t * 2.7) + 0.2 * Math.cos(u * 6.0 - t * 1.9)) * env;
      }
      const py = midY - Math.max(-1, Math.min(1, val)) * ampScale;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.stroke();
    ctx.restore();

    ctx.restore();
  }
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
  if (!canvas) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(60, Math.round(rect.width));
  const h = Math.max(10, Math.round(rect.height));
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext('2d');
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
  if (!canvas) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(10, Math.round(rect.width));
  const h = Math.max(44, Math.round(rect.height));
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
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
