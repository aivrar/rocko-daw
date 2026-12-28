// Parameter defaults mirror src/fx.py. Web Audio nodes keep the rack offline.
export const EFFECTS = {
  reverb: { decay: [1.4, .1, 4, .1, 'Decay (s)'], wet: [.25, 0, 1, .01, 'Wet'] },
  delay: { delay_time: [.25, .01, 1, .01, 'Delay (s)'], feedback: [.35, 0, .85, .01, 'Feedback'], wet: [.3, 0, 1, .01, 'Wet'] },
  chorus: { rate: [1.5, .1, 8, .1, 'Rate (Hz)'], depth: [.003, 0, .01, .001, 'Depth (s)'], wet: [.35, 0, 1, .01, 'Wet'] },
  bitcrusher: { bits: [6, 2, 16, 1, 'Bits'], wet: [.65, 0, 1, .01, 'Wet'] },
  lowpass: { frequency: [1000, 20, 20000, 1, 'Cutoff (Hz)'], q: [.7, 0, 24, .1, 'Q'] },
  compressor: { threshold: [-24, -100, 0, 1, 'Threshold (dB)'], ratio: [4, 1, 20, .1, 'Ratio'],
    attack: [.003, 0, 1, .001, 'Attack (s)'], release: [.25, 0, 1, .01, 'Release (s)'] },
};

export function buildRack(ctx, chain, destination = ctx.destination) {
  const nodes = [];
  const oscillators = [];
  const keep = (node) => {
    nodes.push(node);
    return node;
  };
  const input = keep(ctx.createGain());
  let output = input;
  for (const { type, params } of chain) {
    if (!Object.hasOwn(EFFECTS, type)) continue;
    const p = Object.fromEntries(Object.entries(EFFECTS[type]).map(([name, [fallback, min, max]]) => {
      const value = params?.[name];
      return [name, Number.isFinite(value) && value >= min && value <= max ? value : fallback];
    }));
    let effect;
    switch (type) {
      case 'reverb': {
        effect = keep(ctx.createConvolver());
        const length = Math.max(1, Math.ceil(p.decay * ctx.sampleRate));
        const impulse = ctx.createBuffer(2, length, ctx.sampleRate);
        for (let ch = 0; ch < 2; ch++) {
          const samples = impulse.getChannelData(ch);
          for (let i = 0; i < length; i++) samples[i] = (Math.random() * 2 - 1) * (1 - i / length) ** 3;
        }
        effect.buffer = impulse;
        break;
      }
      case 'delay': {
        effect = keep(ctx.createDelay(1));
        effect.delayTime.value = p.delay_time;
        const feedback = keep(ctx.createGain());
        feedback.gain.value = p.feedback;
        effect.connect(feedback).connect(effect);
        break;
      }
      case 'chorus': {
        effect = keep(ctx.createDelay(.05));
        effect.delayTime.value = .016;
        const lfo = keep(ctx.createOscillator());
        const depth = keep(ctx.createGain());
        depth.gain.value = p.depth;
        lfo.frequency.value = p.rate;
        lfo.connect(depth).connect(effect.delayTime);
        lfo.start();
        oscillators.push(lfo);
        break;
      }
      case 'bitcrusher': {
        effect = keep(ctx.createWaveShaper());
        const levels = 2 ** (Math.floor(p.bits) - 1);
        const curve = new Float32Array(65537);
        for (let i = 0; i < curve.length; i++) {
          const sample = i / 32768 - 1;
          curve[i] = Math.round(sample * levels) / levels;
        }
        effect.curve = curve;
        break;
      }
      case 'lowpass':
        effect = keep(ctx.createBiquadFilter());
        effect.type = 'lowpass';
        effect.frequency.value = Math.min(p.frequency, ctx.sampleRate / 2);
        effect.Q.value = p.q;
        break;
      case 'compressor':
        effect = keep(ctx.createDynamicsCompressor());
        for (const [key, value] of Object.entries(p)) effect[key].value = value;
        break;
    }

    output.connect(effect);
    if (p.wet === undefined) {
      output = effect;
    } else {
      const dry = keep(ctx.createGain());
      const wet = keep(ctx.createGain());
      const mix = keep(ctx.createGain());
      dry.gain.value = 1 - p.wet;
      wet.gain.value = p.wet;
      output.connect(dry).connect(mix);
      effect.connect(wet).connect(mix);
      output = mix;
    }
  }
  output.connect(destination);
  return {
    input,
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
