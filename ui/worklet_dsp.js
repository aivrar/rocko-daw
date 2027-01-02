/* BS.1770-4 stereo program meter and capture processors, usable as an ES module in Node. */
const loudness = power => power > 0 ? -0.691 + 10 * Math.log10(power) : -Infinity;
const mean = values => values.reduce((sum, value) => sum + value, 0) / (values.length || 1);

// The midpoint is linear at zero, with continuous log/exp and inflected curves.
export function fadeCurveValue(t, curve = 0) {
  const x = Math.max(0, Math.min(1, t));
  const c = Math.max(-1, Math.min(1, Number(curve) || 0));
  const shaped = x + c * x * (1 - x) + Math.abs(c) * 0.6 * x * (1 - x) * (2 * x - 1);
  return Math.max(0, Math.min(1, shaped));
}

function kCoefficients(rate) {
  let k = Math.tan(Math.PI * 1681.9744509555319 / rate);
  let damping = k / 0.7071752369554193;
  let d = 1 + damping + k * k;
  const high = 10 ** (3.99984385397 / 20);
  const mid = high ** 0.4996667741545416;
  const shelf = [(high + mid * damping + k * k) / d, 2 * (k * k - high) / d,
    (high - mid * damping + k * k) / d, 2 * (k * k - 1) / d, (1 - damping + k * k) / d];
  k = Math.tan(Math.PI * 38.13547087613982 / rate);
  damping = k / 0.5003270373253953;
  d = 1 + damping + k * k;
  return [...shelf, 2 * (k * k - 1) / d, (1 - damping + k * k) / d];
}

const phases = [0.25, 0.5, 0.75].map(fraction => {
  const taps = Array.from({ length: 16 }, (_, i) => {
    const x = Math.PI * (i - 7 - fraction);
    return (0.42 + 0.5 * Math.cos(x / 8) + 0.08 * Math.cos(x / 4)) * Math.sin(x) / x;
  });
  const total = taps.reduce((a, b) => a + b, 0);
  return taps.map(tap => tap / total);
});

export function computeCorrelation(left, right = left) {
  let ll = 0, rr = 0, lr = 0;
  for (let i = 0; i < Math.min(left.length, right.length); i++) {
    ll += left[i] ** 2;
    rr += right[i] ** 2;
    lr += left[i] * right[i];
  }
  return ll && rr ? Math.max(-1, Math.min(1, lr / Math.sqrt(ll * rr))) : 0;
}

export class ProgramMeter {
  constructor(rate = 48000, { truePeak = true } = {}) {
    this.measureTruePeak = truePeak;
    this.coeffs = kCoefficients(rate);
    this.hop = Math.max(1, Math.round(rate / 10));
    this.channels = Array.from({ length: 2 }, () => ({
      s1: 0, s2: 0, h1: 0, h2: 0, history: new Float32Array(16), pos: 0,
    }));
    this.hops = [];
    this.blocks = [];
    this.partial = 0;
    this.energy = 0;
    this.peak = 0;
    this.left = new Float32Array(256);
    this.right = new Float32Array(256);
    this.ringPos = 0;
  }

  add(left, right = left) {
    const [b0, b1, b2, a1, a2, r1, r2] = this.coeffs;
    const channels = [left, right];
    for (let i = 0; i < left.length; i++) {
      for (let ch = 0; ch < 2; ch++) {
        const state = this.channels[ch];
        const x = channels[ch][i] || 0;
        const y = b0 * x + state.s1;
        state.s1 = b1 * x - a1 * y + state.s2;
        state.s2 = b2 * x - a2 * y;
        const z = y + state.h1;
        state.h1 = state.h2 - 2 * y - r1 * z;
        state.h2 = y - r2 * z;
        this.energy += z * z;
        state.history[state.pos] = x;
        state.pos = (state.pos + 1) & 15;
        this.peak = Math.max(this.peak, Math.abs(x));
        if (this.measureTruePeak) for (const taps of phases) {
          let sample = 0;
          for (let j = 0; j < 16; j++) sample += taps[j] * state.history[(state.pos + j) & 15];
          this.peak = Math.max(this.peak, Math.abs(sample));
        }
      }
      this.left[this.ringPos] = left[i];
      this.right[this.ringPos] = right[i] || 0;
      this.ringPos = (this.ringPos + 1) % this.left.length;
      if (++this.partial === this.hop) {
        this.hops.push(this.energy / this.hop);
        if (this.hops.length > 30) this.hops.shift();
        if (this.hops.length >= 4) {
          const block = mean(this.hops.slice(-4));
          if (loudness(block) >= -70) this.blocks.push(block);
        }
        this.partial = 0;
        this.energy = 0;
      }
    }
  }

  frame() {
    const threshold = mean(this.blocks) / 10;
    let gatedSum = 0, gatedCount = 0;
    for (const block of this.blocks) {
      if (block >= threshold) {
        gatedSum += block;
        gatedCount++;
      }
    }
    const windowPower = count => {
      const hops = this.hops.slice(-count);
      return hops.length ? mean(hops) : this.energy / (this.partial || 1);
    };
    return {
      momentary: loudness(windowPower(4)),
      shortTerm: loudness(windowPower(30)),
      integrated: loudness(gatedSum / (gatedCount || 1)),
      truePeak: 20 * Math.log10(this.peak),
      correlation: computeCorrelation(this.left, this.right),
      left: Float32Array.from(this.left, (_, i) => this.left[(this.ringPos + i) % this.left.length]),
      right: Float32Array.from(this.right, (_, i) => this.right[(this.ringPos + i) % this.right.length]),
    };
  }
}

export function computeKWeightedLufs(left, right = left, sampleRate = 48000) {
  if (typeof right === 'number') {
    sampleRate = right;
    right = left;
  }
  if (Array.isArray(left) && typeof left[0] !== 'number') {
    const channels = left;
    left = channels[0];
    right = channels[1] || new Float32Array(left.length);
  }
  const meter = new ProgramMeter(sampleRate, { truePeak: false });
  meter.add(left, right);
  return meter.frame().integrated;
}

export function encodeWav24(channels, sampleRate = 48000, stereoRate = 48000) {
  if (ArrayBuffer.isView(channels)) {
    if (ArrayBuffer.isView(sampleRate)) {
      channels = [channels, sampleRate];
      sampleRate = stereoRate;
    } else channels = [channels];
  }
  if (channels?.getChannelData) {
    const buffer = channels;
    sampleRate = buffer.sampleRate;
    channels = Array.from({ length: Math.min(2, buffer.numberOfChannels) }, (_, i) => buffer.getChannelData(i));
  }
  if (!Array.isArray(channels) || !channels.length || channels.length > 2) throw new Error('Expected mono or stereo PCM');
  const frames = channels[0].length;
  if (channels.some(ch => ch.length !== frames)) throw new Error('PCM channel lengths differ');
  const size = frames * channels.length * 3;
  const bytes = new Uint8Array(44 + size + (size & 1));
  const view = new DataView(bytes.buffer);
  const label = (offset, value) => {
    for (let i = 0; i < value.length; i++) bytes[offset + i] = value.charCodeAt(i);
  };
  label(0, 'RIFF');
  view.setUint32(4, bytes.length - 8, true);
  label(8, 'WAVE');
  label(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, channels.length, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * channels.length * 3, true);
  view.setUint16(32, channels.length * 3, true);
  view.setUint16(34, 24, true);
  label(36, 'data');
  view.setUint32(40, size, true);
  let offset = 44;
  for (let i = 0; i < frames; i++) {
    for (const channel of channels) {
      const value = Math.max(-8388608, Math.min(8388607, Math.round((channel[i] || 0) * 8388608)));
      bytes[offset++] = value;
      bytes[offset++] = value >> 8;
      bytes[offset++] = value >> 16;
    }
  }
  return bytes;
}

if (typeof AudioWorkletProcessor !== 'undefined' && typeof registerProcessor === 'function') {
  registerProcessor('rocko-meter-processor', class extends AudioWorkletProcessor {
    constructor() {
      super();
      this.meter = new ProgramMeter(sampleRate);
      this.frames = 0;
      this.port.onmessage = event => {
        if (event.data === 'reset') this.meter = new ProgramMeter(sampleRate);
      };
    }
    process(inputs) {
      const [left, right] = inputs[0] || [];
      if (left) {
        this.meter.add(left, right || left);
        this.frames += left.length;
        if (this.frames >= sampleRate / 20) {
          this.frames -= sampleRate / 20;
          this.port.postMessage(this.meter.frame());
        }
      }
      return true;
    }
  });
  registerProcessor('rocko-capture-processor', class extends AudioWorkletProcessor {
    constructor() {
      super();
      this.pending = [];
      this.frames = 0;
      this.port.onmessage = event => {
        if (event.data === 'stop') {
          this.flush();
          this.stopped = true;
          this.port.postMessage({ done: true });
        }
      };
    }
    flush() {
      if (!this.pending.length) return;
      this.port.postMessage({ chunks: this.pending });
      this.pending = [];
      this.frames = 0;
    }
    process(inputs) {
      const channels = inputs[0];
      if (!this.stopped && channels?.length) {
        this.pending.push(channels.slice(0, 2).map(ch => ch.slice()));
        this.frames += channels[0].length;
        if (this.frames >= 2048) this.flush();
      }
      return true;
    }
  });
}
