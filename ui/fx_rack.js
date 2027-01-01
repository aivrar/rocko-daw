// Studio Web Audio FX rack with six slots, bypass and live metering.
export const EFFECTS = {
  eq3: {
    low_gain: [0, -18, 18, 0.5, 'Low Gain (dB)'],
    low_freq: [120, 30, 500, 5, 'Low Freq (Hz)'],
    mid_gain: [0, -18, 18, 0.5, 'Mid Gain (dB)'],
    mid_freq: [1000, 200, 6000, 20, 'Mid Freq (Hz)'],
    mid_q: [1.0, 0.3, 8, 0.1, 'Mid Q'],
    high_gain: [0, -18, 18, 0.5, 'High Gain (dB)'],
    high_freq: [6500, 2000, 16000, 100, 'High Freq (Hz)'],
  },
  compressor: {
    threshold: [-24, -100, 0, 1, 'Threshold (dB)'],
    ratio: [4, 1, 20, 0.1, 'Ratio'],
    attack: [0.003, 0, 1, 0.001, 'Attack (s)'],
    release: [0.25, 0, 1, 0.01, 'Release (s)'],
  },
  lowpass: {
    frequency: [1000, 20, 20000, 10, 'Cutoff (Hz)'],
    q: [0.7, 0, 24, 0.1, 'Q'],
  },
  highpass: {
    frequency: [80, 20, 12000, 5, 'Cutoff (Hz)'],
    q: [0.7, 0, 24, 0.1, 'Q'],
  },
  saturator: {
    drive: [2.5, 1, 16, 0.1, 'Drive'],
    tone: [6000, 800, 18000, 100, 'Tone (Hz)'],
    wet: [0.45, 0, 1, 0.01, 'Mix'],
  },
  delay: {
    delay_time: [0.25, 0.01, 1, 0.01, 'Delay (s)'],
    feedback: [0.35, 0, 0.85, 0.01, 'Feedback'],
    wet: [0.3, 0, 1, 0.01, 'Wet'],
  },
  reverb: {
    decay: [1.4, 0.1, 4, 0.1, 'Decay (s)'],
    wet: [0.25, 0, 1, 0.01, 'Wet'],
  },
  chorus: {
    rate: [1.5, 0.1, 8, 0.1, 'Rate (Hz)'],
    depth: [0.003, 0, 0.01, 0.001, 'Depth (s)'],
    wet: [0.35, 0, 1, 0.01, 'Wet'],
  },
  bitcrusher: {
    bits: [6, 2, 16, 1, 'Bits'],
    wet: [0.65, 0, 1, 0.01, 'Wet'],
  },
  limiter: {
    ceiling: [-1.0, -12, 0, 0.5, 'Ceiling (dB)'],
    release: [0.08, 0.01, 0.5, 0.01, 'Release (s)'],
  },
};

export const FX_LABELS = {
  eq3: 'Pro-EQ 3',
  compressor: 'ProComp',
  lowpass: 'LP Filter',
  highpass: 'HP Filter',
  saturator: 'Tape Sat',
  delay: 'BBD Delay',
  reverb: 'Hall Verb',
  chorus: 'Chorus',
  bitcrusher: 'Lo-Fi Bit',
  limiter: 'Brick Lim',
};

export function defaultParamsFor(type) {
  const spec = EFFECTS[type];
  if (!spec) return {};
  return Object.fromEntries(Object.entries(spec).map(([k, [v]]) => [k, v]));
}

function effectParams(type, params) {
  return Object.fromEntries(Object.entries(EFFECTS[type]).map(([name, [fallback, min, max]]) => {
    const value = params?.[name];
    return [name, Number.isFinite(value) && value >= min && value <= max ? value : fallback];
  }));
}

export function sidechainParams(compressor) {
  return effectParams('compressor', compressor ? compressor.params : { threshold: -18, ratio: 4 });
}

export function buildRack(ctx, chain, destination = ctx.destination) {
  const nodes = [];
  const oscillators = [];
  const compressors = [];
  const eqFilters = [];
  let eqInput = null;
  const eqSlots = new Map();
  const keep = (node) => {
    nodes.push(node);
    return node;
  };
  const input = keep(ctx.createGain());
  let output = input;

  for (const [slot, item] of (chain || []).entries()) {
    if (!item || item.enabled === false) continue;
    const { type, params } = item;
    if (!Object.hasOwn(EFFECTS, type)) continue;
    const p = effectParams(type, params);

    let effectIn = null;
    let effectOut = null;
    const maxFreq = Math.max(100, (ctx.sampleRate || 44100) * 0.45);

    switch (type) {
      case 'eq3': {
        const low = keep(ctx.createBiquadFilter());
        low.type = 'lowshelf';
        low.frequency.value = Math.min(maxFreq, p.low_freq);
        low.gain.value = p.low_gain;

        const mid = keep(ctx.createBiquadFilter());
        mid.type = 'peaking';
        mid.frequency.value = Math.min(maxFreq, p.mid_freq);
        mid.Q.value = p.mid_q;
        mid.gain.value = p.mid_gain;

        const high = keep(ctx.createBiquadFilter());
        high.type = 'highshelf';
        high.frequency.value = Math.min(maxFreq, p.high_freq);
        high.gain.value = p.high_gain;

        eqInput ??= output;
        eqSlots.set(slot, { input: output, output: high, filters: [low, mid, high] });
        eqFilters.push(low, mid, high);
        low.connect(mid).connect(high);
        effectIn = low;
        effectOut = high;
        break;
      }
      case 'reverb': {
        const conv = keep(ctx.createConvolver());
        const length = Math.max(1, Math.ceil(p.decay * ctx.sampleRate));
        const impulse = ctx.createBuffer(2, length, ctx.sampleRate);
        let seed = 0x5f3759df;
        const rand = () => {
          seed = (seed * 1664525 + 1013904223) >>> 0;
          return (seed / 0xffffffff) * 2 - 1;
        };
        const attackFrames = Math.min(length, Math.max(1, Math.round(ctx.sampleRate * 0.012)));
        for (let ch = 0; ch < 2; ch += 1) {
          const samples = impulse.getChannelData(ch);
          let lp = 0;
          for (let i = 0; i < length; i += 1) {
            const attack = i < attackFrames ? i / attackFrames : 1;
            lp = lp * 0.45 + rand() * 0.55;
            samples[i] = lp * attack * Math.pow(1 - i / length, 2.8);
          }
        }
        conv.buffer = impulse;
        effectIn = conv;
        effectOut = conv;
        break;
      }
      case 'delay': {
        const del = keep(ctx.createDelay(1.5));
        del.delayTime.value = p.delay_time;
        const damp = keep(ctx.createBiquadFilter());
        damp.type = 'lowpass';
        damp.frequency.value = 3400;
        const feedback = keep(ctx.createGain());
        feedback.gain.value = p.feedback;
        del.connect(damp);
        damp.connect(feedback).connect(del);
        effectIn = del;
        effectOut = damp;
        break;
      }
      case 'chorus': {
        const del = keep(ctx.createDelay(0.05));
        del.delayTime.value = 0.016;
        const lfo = keep(ctx.createOscillator());
        const depth = keep(ctx.createGain());
        depth.gain.value = p.depth;
        lfo.frequency.value = p.rate;
        lfo.connect(depth).connect(del.delayTime);
        lfo.start();
        oscillators.push(lfo);
        effectIn = del;
        effectOut = del;
        break;
      }
      case 'saturator': {
        const shaper = keep(ctx.createWaveShaper());
        const curve = new Float32Array(2048);
        const k = Math.max(1, p.drive);
        const norm = Math.tanh(k);
        for (let i = 0; i < curve.length; i += 1) {
          const x = (i / (curve.length - 1)) * 2 - 1;
          // Warm asymmetric analog tape saturation
          curve[i] = Math.tanh(k * (x + 0.07 * x * x)) / Math.max(0.1, norm);
        }
        shaper.curve = curve;
        shaper.oversample = '2x';
        const tone = keep(ctx.createBiquadFilter());
        tone.type = 'lowpass';
        tone.frequency.value = Math.min(maxFreq, p.tone);
        shaper.connect(tone);
        effectIn = shaper;
        effectOut = tone;
        break;
      }
      case 'bitcrusher': {
        const shaper = keep(ctx.createWaveShaper());
        const levels = Math.pow(2, Math.floor(p.bits) - 1);
        const curve = new Float32Array(65537);
        for (let i = 0; i < curve.length; i += 1) {
          const sample = i / 32768 - 1;
          curve[i] = Math.round(sample * levels) / levels;
        }
        shaper.curve = curve;
        effectIn = shaper;
        effectOut = shaper;
        break;
      }
      case 'lowpass': {
        const lp = keep(ctx.createBiquadFilter());
        lp.type = 'lowpass';
        lp.frequency.value = Math.min(maxFreq, p.frequency);
        lp.Q.value = 20 * Math.log10(Math.max(0.5, p.q));
        effectIn = lp;
        effectOut = lp;
        break;
      }
      case 'highpass': {
        const hp = keep(ctx.createBiquadFilter());
        hp.type = 'highpass';
        hp.frequency.value = Math.min(maxFreq, p.frequency);
        hp.Q.value = 20 * Math.log10(Math.max(0.5, p.q));
        effectIn = hp;
        effectOut = hp;
        break;
      }
      case 'compressor': {
        const comp = keep(ctx.createDynamicsCompressor());
        for (const [key, value] of Object.entries(p)) comp[key].value = value;
        compressors.push(comp);
        effectIn = comp;
        effectOut = comp;
        break;
      }
      case 'limiter': {
        const lim = keep(ctx.createDynamicsCompressor());
        lim.threshold.value = p.ceiling;
        lim.knee.value = 0;
        lim.ratio.value = 20;
        lim.attack.value = 0.001;
        lim.release.value = p.release;
        compressors.push(lim);
        effectIn = lim;
        const cap = keep(ctx.createWaveShaper());
        const ceiling = 10 ** (p.ceiling / 20);
        // Clamp both polarities after the compressor's automatic makeup gain.
        cap.curve = Float32Array.from({ length: 4097 }, (_, i) =>
          Math.max(-ceiling, Math.min(ceiling, i / 2048 - 1)));
        lim.connect(cap);
        effectOut = cap;
        break;
      }
    }

    if (!effectIn || !effectOut) continue;
    output.connect(effectIn);
    if (p.wet === undefined) {
      output = effectOut;
    } else {
      const dry = keep(ctx.createGain());
      const wet = keep(ctx.createGain());
      const mix = keep(ctx.createGain());
      dry.gain.value = 1 - p.wet;
      wet.gain.value = p.wet;
      output.connect(dry).connect(mix);
      effectOut.connect(wet).connect(mix);
      output = mix;
    }
  }
  output.connect(destination);
  return {
    input,
    eqFilters,
    eqSlots,
    eqInput: eqInput || input,
    eqOutput: eqFilters.at(-1) || output,
    getEqFrequencyResponse(freqs, slot) {
      const filters = eqSlots.get(slot)?.filters || eqFilters;
      if (!filters.length || filters.some(f => typeof f.getFrequencyResponse !== 'function')) return null;
      const product = new Float64Array(freqs.length).fill(1);
      const magnitude = new Float32Array(freqs.length);
      const phase = new Float32Array(freqs.length);
      for (const filter of filters) {
        filter.getFrequencyResponse(freqs, magnitude, phase);
        for (let i = 0; i < product.length; i++) {
          if (Number.isFinite(magnitude[i])) product[i] *= magnitude[i];
        }
      }
      return Float32Array.from(product, mag => 20 * Math.log10(Math.max(1e-12, mag)));
    },
    getReductionDb() {
      let minDb = 0;
      for (const c of compressors) {
        if (Number.isFinite(c.reduction) && c.reduction < minDb) minDb = c.reduction;
      }
      return minDb;
    },
    dispose() {
      for (const oscillator of oscillators) {
        try { oscillator.stop(); } catch { /* ignore */ }
      }
      for (const node of nodes) {
        try { node.disconnect(); } catch { /* ignore */ }
      }
    },
  };
}
