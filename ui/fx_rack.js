// Studio Web Audio FX rack with twelve slots, bypass and live metering.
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

// Only the original inserts fit the bridge's structured chain schema.
const legacyTypes = new Set(Object.keys(EFFECTS));
export function fxChainPayload(chain) {
  // VST3 owns params_json itself. Never wrap the plugin's settings inside it.
  const simple = chain.every(fx => legacyTypes.has(fx.type)
    && Object.keys(fx.params || {}).every(key => Object.hasOwn(EFFECTS[fx.type], key)));
  return simple ? { chain } : { chain_json: JSON.stringify(chain) };
}

// Wave 2 parameters mirror the backend pro-effect schema. The sixth item
// supplies enumerated values for the drawer's select controls.
const choices = (values, label) => [values[0], null, null, null, label, values];
const text = label => ['', null, null, null, label];
const check = label => [false, null, null, null, label];
const syncDivisions = ['', ...[1, 2, 4, 8, 16, 32].flatMap(n => ['', 'd', 't'].map(kind => '1/' + n + kind))];
export const EQ_BAND_PARAMS = {
  type: choices(['peak', 'lowshelf', 'highshelf', 'lowpass', 'highpass', 'bandpass', 'notch'], 'Type'),
  freq: [1000, 20, 20000, 10, 'Frequency (Hz)'],
  gain: [0, -24, 24, 0.5, 'Gain (dB)'],
  q: [0.707, 0.1, 24, 0.1, 'Q'],
  mode: choices(['stereo', 'mid', 'side'], 'Channel mode'),
  dyn_thresh: [-24, -80, 0, 1, 'Dynamic threshold (dB)'],
  dyn_ratio: [2, 1, 20, 0.1, 'Dynamic ratio'],
};
const aliases = {
  eq_pro: 'eq3', comp_pro: 'compressor', limiter_tp: 'limiter', reverb_pro: 'reverb',
  delay_pro: 'delay', saturator_os: 'saturator', mod_fx: 'chorus', bitcrusher_pro: 'bitcrusher',
};
Object.assign(EFFECTS, {
  eq_pro: { bands: [[], null, null, null, 'Bands'] },
  comp_pro: {
    mode: choices(['vca', 'opto', 'fet'], 'Mode'),
    threshold: [-24, -100, 0, 1, 'Threshold (dB)'], ratio: [4, 1, 20, 0.1, 'Ratio'],
    knee: [6, 0, 30, 1, 'Knee (dB)'], attack: [0.005, 0, 1, 0.001, 'Attack (s)'],
    release: [0.15, 0, 2, 0.01, 'Release (s)'], lookahead_ms: [0, 0, 10, 0.1, 'Lookahead (ms)'],
    sc_hpf_hz: [0, 0, 500, 5, 'Sidechain HPF (Hz)'], rms_mix: [0, 0, 1, 0.01, 'RMS detection'],
    makeup_db: [0, -12, 24, 0.5, 'Makeup (dB)'], auto_makeup: check('Auto makeup'), mix: [1, 0, 1, 0.01, 'Mix'],
  },
  multiband_comp: {
    xover_low: [120, 40, 500, 5, 'Low crossover (Hz)'],
    xover_mid: [1000, 300, 4000, 10, 'Mid crossover (Hz)'],
    xover_high: [6000, 2000, 16000, 50, 'High crossover (Hz)'],
    ...Object.fromEntries(['low', 'lowmid', 'highmid', 'high'].flatMap(band => [
      [band + '_threshold', [-24, -80, 0, 1, band + ' threshold (dB)']],
      [band + '_ratio', [2, 1, 20, 0.1, band + ' ratio']],
      [band + '_gain', [0, -18, 18, 0.5, band + ' gain (dB)']],
    ])),
    attack: [0.01, 0, 1, 0.001, 'Attack (s)'], release: [0.15, 0, 2, 0.01, 'Release (s)'],
    knee: [6, 0, 30, 1, 'Knee (dB)'], mix: [1, 0, 1, 0.01, 'Mix'],
  },
  limiter_tp: {
    ceiling_dbtp: [-1, -24, 0, 0.1, 'Ceiling (dBTP)'], lookahead_ms: [5, 0.5, 10, 0.1, 'Lookahead (ms)'],
    release_ms: [60, 1, 1000, 1, 'Release (ms)'], oversample: choices([4, 2, 1], 'Oversampling'),
  },
  reverb_pro: {
    mode: choices(['hall', 'plate', 'room', 'shimmer', 'convolution'], 'Mode'),
    decay: [1.8, 0.1, 20, 0.1, 'Decay (s)'], predelay_ms: [20, 0, 250, 1, 'Predelay (ms)'],
    damping_hz: [7000, 500, 20000, 100, 'Damping (Hz)'], lowcut_hz: [120, 20, 1000, 5, 'Low cut (Hz)'],
    mod_depth: [0.3, 0, 1, 0.01, 'Modulation'], shimmer: [0, 0, 1, 0.01, 'Shimmer'],
    ir_path: text('IR path'), wet: [0.25, 0, 1, 0.01, 'Mix'],
  },
  delay_pro: {
    mode: choices(['stereo', 'ping_pong', 'tape'], 'Mode'), sync_div: choices(syncDivisions, 'Tempo sync'),
    delay_time: [0.375, 0.01, 4, 0.001, 'Left delay (s)'], delay_time_r: [0, 0, 4, 0.001, 'Right delay (s)'],
    feedback: [0.35, 0, 0.95, 0.01, 'Feedback'], hpf_hz: [80, 20, 2000, 5, 'High pass (Hz)'],
    lpf_hz: [8000, 500, 20000, 50, 'Low pass (Hz)'], drive: [0, 0, 1, 0.01, 'Drive'],
    wow: [0, 0, 1, 0.01, 'Wow'], duck: [0, 0, 1, 0.01, 'Ducking'], wet: [0.3, 0, 1, 0.01, 'Mix'],
  },
  saturator_os: {
    mode: choices(['tape', 'tube', 'triode', 'fuzz'], 'Mode'), drive: [2.5, 1, 24, 0.1, 'Drive'],
    tone: [12000, 800, 20000, 50, 'Tone (Hz)'], bias: [0, -0.5, 0.5, 0.01, 'Bias'],
    oversample: choices([4, 2, 1], 'Oversampling'), wet: [0.5, 0, 1, 0.01, 'Mix'],
  },
  transient_shaper: { attack_db: [0, -12, 12, 0.5, 'Attack (dB)'], sustain_db: [0, -12, 12, 0.5, 'Sustain (dB)'], mix: [1, 0, 1, 0.01, 'Mix'] },
  ms_imager: {
    width: [1, 0, 2, 0.05, 'Stereo width'], mono_below_hz: [0, 0, 300, 5, 'Mono below (Hz)'],
    side_gain_db: [0, -24, 12, 0.5, 'Side gain (dB)'], balance: [0, -1, 1, 0.01, 'Balance'],
  },
  mod_fx: {
    mode: choices(['chorus', 'flanger', 'phaser', 'autopan'], 'Mode'), rate: [0.8, 0.02, 12, 0.01, 'Rate (Hz)'],
    depth: [0.5, 0, 1, 0.01, 'Depth'], feedback: [0, -0.9, 0.9, 0.01, 'Feedback'],
    stages: [6, 2, 12, 1, 'Stages'], stereo_phase: [90, 0, 180, 1, 'Stereo phase (deg)'], wet: [0.5, 0, 1, 0.01, 'Mix'],
  },
  deesser: {
    freq_hz: [6500, 2000, 12000, 100, 'Frequency (Hz)'], threshold_db: [-30, -60, 0, 1, 'Threshold (dB)'],
    ratio: [4, 1, 20, 0.5, 'Ratio'], range_db: [12, 0, 30, 0.5, 'Range (dB)'],
  },
  amp_cab: {
    model: choices(['clean', 'crunch', 'high_gain', 'bass'], 'Model'), gain: [5, 0, 10, 0.1, 'Gain'],
    bass: [5, 0, 10, 0.1, 'Bass'], mid: [5, 0, 10, 0.1, 'Mid'], treble: [5, 0, 10, 0.1, 'Treble'],
    presence: [5, 0, 10, 0.1, 'Presence'], cab: choices(['4x12', '1x12', 'bass_8x10', 'di'], 'Cabinet'), wet: [1, 0, 1, 0.01, 'Mix'],
  },
  bitcrusher_pro: { bits: [8, 1, 16, 1, 'Bits'], downsample: [1, 1, 64, 1, 'Downsample'], jitter: [0, 0, 1, 0.01, 'Jitter'], wet: [1, 0, 1, 0.01, 'Mix'] },
  vst3_plugin: { plugin_path: text('Plugin path'), preset_name: text('Preset name'), params_json: text('Plugin parameters (JSON)'), wet: [1, 0, 1, 0.01, 'Mix'] },
});
Object.assign(FX_LABELS, {
  eq_pro: 'Pro EQ', comp_pro: 'Pro Compressor', multiband_comp: 'Multiband Comp',
  limiter_tp: 'True Peak Limiter', reverb_pro: 'Pro Reverb', delay_pro: 'Pro Delay',
  saturator_os: 'Oversampled Saturator', transient_shaper: 'Transient Shaper', ms_imager: 'M/S Imager',
  mod_fx: 'Modulation FX', deesser: 'De-esser', amp_cab: 'Amp & Cab',
  bitcrusher_pro: 'Pro Bitcrusher', vst3_plugin: 'VST3 Plugin (offline)',
});

export function defaultParamsFor(type) {
  const spec = EFFECTS[type];
  if (!spec) return {};
  return Object.fromEntries(Object.entries(spec).map(([k, [v]]) => [k, Array.isArray(v) ? [...v] : v]));
}

function effectParams(type, params) {
  return Object.fromEntries(Object.entries(EFFECTS[type]).map(([name, [fallback, min, max, , , opts]]) => {
    const value = params?.[name];
    const valid = opts ? opts.includes(value) : Array.isArray(fallback) ? Array.isArray(value)
      : typeof fallback === 'number' ? Number.isFinite(value) && value >= min && value <= max
      : typeof value === typeof fallback;
    return [name, valid ? value : fallback];
  }));
}

export function sidechainParams(compressor) {
  return effectParams('compressor', compressor ? compressor.params : { threshold: -18, ratio: 4 });
}

export function buildRack(ctx, chain, destination = ctx.destination, { bpm = 120 } = {}) {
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
    if (type === 'comp_pro' || type === 'multiband_comp' || type === 'transient_shaper') p.wet = p.mix;
    if (type === 'limiter_tp') { p.ceiling = p.ceiling_dbtp; p.release = p.release_ms / 1000; }
    if (type === 'transient_shaper') { p.attack = p.attack_db / 12; p.sustain = p.sustain_db / 12; }
    if (type === 'deesser') { p.frequency = p.freq_hz; p.threshold = p.threshold_db; }
    if (type === 'amp_cab') {
      const drive = { clean: 0.4, crunch: 1, high_gain: 2, bass: 0.7 }[p.model];
      p.drive = 1 + p.gain * drive;
      p.tone = p.cab === 'di' ? 16000 : p.cab === 'bass_8x10' ? 2500 : 2500 + p.treble * 450;
    }

    let effectIn = null;
    let effectOut = null;
    const maxFreq = Math.max(100, (ctx.sampleRate || 44100) * 0.45);

    let liveType = aliases[type] || type;
    if (type === 'vst3_plugin') {
      // A native binary cannot execute inside WebAudio. Approximate known insert
      // families by their declared plugin name, and leave other plugins dry.
      const name = String(params?.plugin_path || params?.plugin_id || params?.name || '').toLowerCase();
      if (/reverb|dragonfly/.test(name)) { liveType = 'reverb'; Object.assign(p, effectParams('reverb', params)); }
      else if (/amp|cabinet|nam/.test(name)) { liveType = 'amp_cab'; Object.assign(p, effectParams('saturator', params)); }
      else if (/compressor|dynamics/.test(name)) { liveType = 'compressor'; Object.assign(p, effectParams('compressor', params)); }
      else if (/equalizer|parametric.*eq/.test(name)) { liveType = 'eq3'; Object.assign(p, effectParams('eq3', params)); }
    }
    switch (liveType) {
      case 'eq3': {
        if (type === 'eq_pro') {
          const filters = [];
          for (const band of p.bands) {
            if (band.enabled === false) continue;
            const filter = keep(ctx.createBiquadFilter());
            const kind = band.type || band.kind || band.shape || 'peaking';
            const names = { bell: 'peaking', peak: 'peaking', low_shelf: 'lowshelf', high_shelf: 'highshelf',
              lowpass: 'lowpass', highpass: 'highpass', low_cut: 'highpass', high_cut: 'lowpass' };
            filter.type = names[kind] || (['peaking', 'lowshelf', 'highshelf', 'notch', 'bandpass'].includes(kind) ? kind : 'peaking');
            filter.frequency.value = Math.max(20, Math.min(maxFreq, band.frequency_hz ?? band.freq_hz ?? band.frequency ?? band.freq ?? 1000));
            filter.Q.value = band.q ?? 1;
            filter.gain.value = band.gain_db ?? band.gain ?? 0;
            if (filters.length) filters.at(-1).connect(filter);
            filters.push(filter);
          }
          if (filters.length) {
            effectIn = filters[0];
            effectOut = filters.at(-1);
            eqInput ??= output;
            eqFilters.push(...filters);
            eqSlots.set(slot, { input: output, output: effectOut, filters });
          }
          break;
        }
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
        if (type === 'reverb_pro') {
          const predelay = keep(ctx.createDelay(0.3));
          predelay.delayTime.value = p.predelay_ms / 1000;
          const highpass = keep(ctx.createBiquadFilter());
          highpass.type = 'highpass';
          highpass.frequency.value = p.lowcut_hz;
          const lowpass = keep(ctx.createBiquadFilter());
          lowpass.type = 'lowpass';
          lowpass.frequency.value = Math.min(maxFreq, p.damping_hz);
          predelay.connect(highpass).connect(conv).connect(lowpass);
          effectIn = predelay;
          effectOut = lowpass;
        }
        break;
      }
      case 'delay': {
        let time = p.delay_time;
        if (type === 'delay_pro' && p.sync_div) {
          const match = p.sync_div.match(/^1\/(\d+)([dt]?)$/);
          if (match) time = 240 / bpm / Number(match[1]) * (match[2] === 'd' ? 1.5 : match[2] === 't' ? 2 / 3 : 1);
        }
        const del = keep(ctx.createDelay(Math.max(1.5, time + 0.1)));
        del.delayTime.value = time;
        const damp = keep(ctx.createBiquadFilter());
        damp.type = 'lowpass';
        damp.frequency.value = Math.min(maxFreq, type === 'delay_pro' ? p.lpf_hz : 3400);
        const feedback = keep(ctx.createGain());
        feedback.gain.value = p.feedback;
        del.connect(damp);
        if (type === 'delay_pro') {
          const hp = keep(ctx.createBiquadFilter());
          hp.type = 'highpass';
          hp.frequency.value = p.hpf_hz;
          damp.connect(hp).connect(feedback).connect(del);
        } else damp.connect(feedback).connect(del);
        effectIn = del;
        effectOut = damp;
        break;
      }
      case 'chorus': {
        if (type === 'mod_fx' && p.mode === 'autopan' && ctx.createStereoPanner) {
          const pan = keep(ctx.createStereoPanner());
          const lfo = keep(ctx.createOscillator());
          const depth = keep(ctx.createGain());
          lfo.frequency.value = p.rate;
          depth.gain.value = p.depth;
          lfo.connect(depth).connect(pan.pan);
          lfo.start();
          oscillators.push(lfo);
          effectIn = effectOut = pan;
          break;
        }
        if (type === 'mod_fx' && p.mode === 'phaser') {
          const lfo = keep(ctx.createOscillator());
          const depth = keep(ctx.createGain());
          lfo.frequency.value = p.rate;
          depth.gain.value = 450 * p.depth;
          lfo.connect(depth);
          const stages = Math.round(p.stages);
          for (let i = 0; i < stages; i++) {
            const filter = keep(ctx.createBiquadFilter());
            filter.type = 'allpass';
            filter.frequency.value = 600 + i * 60;
            depth.connect(filter.frequency);
            if (!effectIn) effectIn = filter;
            if (effectOut) effectOut.connect(filter);
            effectOut = filter;
          }
          lfo.start();
          oscillators.push(lfo);
          break;
        }
        const del = keep(ctx.createDelay(0.05));
        del.delayTime.value = type === 'mod_fx' && p.mode === 'flanger' ? 0.004 : 0.016;
        const lfo = keep(ctx.createOscillator());
        const depth = keep(ctx.createGain());
        depth.gain.value = type === 'mod_fx' ? p.depth * (p.mode === 'flanger' ? 0.003 : 0.008) : p.depth;
        lfo.frequency.value = p.rate;
        lfo.connect(depth).connect(del.delayTime);
        lfo.start();
        oscillators.push(lfo);
        if (type === 'mod_fx' && p.feedback) {
          const feedback = keep(ctx.createGain());
          feedback.gain.value = p.feedback;
          del.connect(feedback).connect(del);
        }
        effectIn = del;
        effectOut = del;
        break;
      }
      case 'amp_cab':
      case 'saturator': {
        const shaper = keep(ctx.createWaveShaper());
        const curve = new Float32Array(2048);
        const k = Math.max(1, p.drive);
        const norm = Math.tanh(k);
        for (let i = 0; i < curve.length; i += 1) {
          const x = (i / (curve.length - 1)) * 2 - 1;
          // Warm asymmetric analog tape saturation
          const bias = type === 'saturator_os' ? p.bias : 0;
          const input = k * (x + bias + 0.07 * x * x);
          const shaped = p.mode === 'fuzz' ? Math.max(-1, Math.min(1, input)) : Math.tanh(input);
          curve[i] = (shaped - Math.tanh(k * bias)) / Math.max(0.1, norm);
        }
        shaper.curve = curve;
        shaper.oversample = type === 'saturator_os' ? (p.oversample === 1 ? 'none' : p.oversample + 'x') : '2x';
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
        for (const key of ['threshold', 'ratio', 'attack', 'release']) comp[key].value = key === 'release' ? Math.min(1, p[key]) : p[key];
        if (type === 'comp_pro' && comp.knee) comp.knee.value = params?.knee_db ?? params?.knee ?? 6;
        compressors.push(comp);
        effectIn = comp;
        effectOut = comp;
        if (type === 'comp_pro' && Number.isFinite(params?.makeup_db)) {
          const gain = keep(ctx.createGain());
          gain.gain.value = 10 ** (params.makeup_db / 20);
          comp.connect(gain);
          effectOut = gain;
        }
        break;
      }
      case 'multiband_comp': {
        const sum = keep(ctx.createGain());
        effectIn = keep(ctx.createGain());
        const crossovers = [p.xover_low, p.xover_mid, p.xover_high];
        const branches = Array.from({ length: crossovers.length + 1 }, (_, index) => [
          ...(index > 0 ? [['highpass', crossovers[index - 1]]] : []),
          ...(index < crossovers.length ? [['lowpass', crossovers[index]]] : []),
        ]);
        for (const [index, filters] of branches.entries()) {
          let branch = effectIn;
          for (const [kind, frequency] of filters) {
            const filter = keep(ctx.createBiquadFilter());
            filter.type = kind;
            filter.frequency.value = Math.min(maxFreq, frequency);
            filter.Q.value = Math.SQRT1_2;
            branch.connect(filter);
            branch = filter;
          }
          const comp = keep(ctx.createDynamicsCompressor());
          const band = ['low', 'lowmid', 'highmid', 'high'][index];
          comp.threshold.value = p[band + '_threshold'];
          comp.ratio.value = p[band + '_ratio'];
          comp.attack.value = p.attack;
          comp.release.value = Math.min(1, p.release);
          if (comp.knee) comp.knee.value = p.knee;
          compressors.push(comp);
          branch.connect(comp);
          const gain = keep(ctx.createGain());
          gain.gain.value = 10 ** (p[band + '_gain'] / 20);
          comp.connect(gain).connect(sum);
        }
        effectOut = sum;
        break;
      }
      case 'transient_shaper': {
        const comp = keep(ctx.createDynamicsCompressor());
        comp.threshold.value = -24;
        comp.ratio.value = 1 + Math.abs(p.attack) * 9;
        comp.attack.value = p.attack >= 0 ? 0.035 : 0.001;
        comp.release.value = 0.06;
        const gain = keep(ctx.createGain());
        gain.gain.value = 10 ** (p.sustain * 6 / 20);
        comp.connect(gain);
        effectIn = comp;
        effectOut = gain;
        break;
      }
      case 'deesser': {
        const filter = keep(ctx.createBiquadFilter());
        filter.type = 'peaking';
        filter.frequency.value = Math.min(maxFreq, p.frequency);
        filter.Q.value = 2;
        filter.gain.value = Math.max(-p.range_db, p.threshold / 8 * (p.ratio - 1));
        effectIn = effectOut = filter;
        break;
      }
      case 'ms_imager': {
        if (!ctx.createChannelSplitter || !ctx.createChannelMerger) break;
        const split = keep(ctx.createChannelSplitter(2));
        const merge = keep(ctx.createChannelMerger(2));
        for (let from = 0; from < 2; from++) {
          for (let to = 0; to < 2; to++) {
            const gain = keep(ctx.createGain());
            const width = p.width * 10 ** (p.side_gain_db / 20);
            const balance = to === 0 ? Math.min(1, 1 - p.balance) : Math.min(1, 1 + p.balance);
            gain.gain.value = balance * (1 + (from === to ? width : -width)) / 2;
            split.connect(gain, from);
            gain.connect(merge, 0, to);
          }
        }
        effectIn = split;
        effectOut = merge;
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
        if (type === 'limiter_tp') cap.oversample = p.oversample === 1 ? 'none' : p.oversample + 'x';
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
      const wetMix = Math.max(0, Math.min(1, p.wet));
      dry.gain.value = 1 - wetMix;
      wet.gain.value = wetMix;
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
