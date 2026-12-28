// 5-track Cyber-Techno Showcase Project Builder ("Cyber Pulse Anthem (128 BPM)")
const STEP_TICKS = 120; // 16th note at 480 PPQ

export const SHOWCASE_NAME = 'Cyber Pulse Anthem (128 BPM)';
export const SHOWCASE_BPM = 128;
export const SHOWCASE_KEY = 'D MIN';

export const TRACK_PALETTE = [
  '#f59e0b', // Amber — Drums
  '#06b6d4', // Electric Cyan — Sub Bass
  '#3b82f6', // Cobalt — Lead Synth
  '#10b981', // Emerald — Arp Sequence
  '#a855f7', // Violet — Atmospheric Pad
  '#f43f5e', // Rose — Extra
];

export function buildCyberPulseShowcase() {
  const tracks = [
    {
      id: 't-drums',
      name: 'Pulse Drums',
      kind: 'midi',
      voice: 'drums',
      color: '#f59e0b',
      order: 0,
      gain: 0.9,
      pan: 0.0,
      mute: false,
      solo: false,
      fx_chain: [
        { type: 'compressor', params: { threshold: -18, ratio: 5, attack: 0.004, release: 0.16 } },
      ],
    },
    {
      id: 't-bass',
      name: 'Driving Sub Bass',
      kind: 'midi',
      voice: 'bass',
      color: '#06b6d4',
      order: 1,
      gain: 0.86,
      pan: 0.0,
      mute: false,
      solo: false,
      fx_chain: [
        { type: 'lowpass', params: { frequency: 680, q: 1.8 } },
        { type: 'compressor', params: { threshold: -20, ratio: 4, attack: 0.006, release: 0.18 } },
      ],
    },
    {
      id: 't-lead',
      name: 'Dark Lead Riff',
      kind: 'midi',
      voice: 'synth',
      color: '#3b82f6',
      order: 2,
      gain: 0.78,
      pan: -0.14,
      mute: false,
      solo: false,
      fx_chain: [
        { type: 'delay', params: { delay_time: 0.23, feedback: 0.34, wet: 0.24 } },
        { type: 'reverb', params: { decay: 1.6, wet: 0.22 } },
      ],
    },
    {
      id: 't-arp',
      name: 'Neon Arp Sequence',
      kind: 'midi',
      voice: 'arp',
      color: '#10b981',
      order: 3,
      gain: 0.68,
      pan: 0.22,
      mute: false,
      solo: false,
      fx_chain: [
        { type: 'delay', params: { delay_time: 0.18, feedback: 0.36, wet: 0.26 } },
        { type: 'chorus', params: { rate: 1.4, depth: 0.0025, wet: 0.28 } },
      ],
    },
    {
      id: 't-pad',
      name: 'Atmospheric Pad',
      kind: 'midi',
      voice: 'pad',
      color: '#a855f7',
      order: 4,
      gain: 0.62,
      pan: 0.08,
      mute: false,
      solo: false,
      fx_chain: [
        { type: 'chorus', params: { rate: 0.8, depth: 0.004, wet: 0.4 } },
        { type: 'reverb', params: { decay: 2.6, wet: 0.36 } },
      ],
    },
  ];

  const clips = [
    { id: 'c-drums', track_id: 't-drums', start_tick: 0, length_ticks: 7680, name: '4-Bar Techno Kit' },
    { id: 'c-bass', track_id: 't-bass', start_tick: 0, length_ticks: 7680, name: 'Rolling Sub Bass' },
    { id: 'c-lead', track_id: 't-lead', start_tick: 0, length_ticks: 7680, name: 'Cyber Lead Hook' },
    { id: 'c-arp', track_id: 't-arp', start_tick: 0, length_ticks: 7680, name: 'Emerald 16th Arp' },
    { id: 'c-pad', track_id: 't-pad', start_tick: 0, length_ticks: 7680, name: 'Dm-F-Gm-C Pad' },
  ];

  const notes = [];
  const add = (id, clip_id, pitch, step, lenSteps, velocity) => {
    notes.push({
      id,
      clip_id,
      pitch,
      start_tick: step * STEP_TICKS,
      length_ticks: lenSteps * STEP_TICKS,
      velocity,
    });
  };

  // 1. Pulse Drums (62 notes across 4 bars)
  for (let s = 0; s < 64; s += 1) {
    if (s % 4 === 0) add(`nd-k-${s}`, 'c-drums', 48, s, 1, s % 16 === 0 ? 122 : 114);
    if (s === 30 || s === 62) add(`nd-kg-${s}`, 'c-drums', 48, s, 1, 94);
    if (s % 8 === 4) add(`nd-s-${s}`, 'c-drums', 50, s, 1, 108);
    if (s === 12 || s === 28 || s === 44 || s === 60) add(`nd-c-${s}`, 'c-drums', 52, s, 1, 98);
    if (s % 2 === 0) {
      const open = s % 4 === 2;
      add(`nd-h-${s}`, 'c-drums', open ? 56 : 54, s, 1, open ? 86 : 64);
    }
  }

  // 2. Driving Sub Bass (24 notes, Dm -> F -> Gm -> C)
  const bassPattern = [
    // Bar 1 (Dm)
    [0, 50, 2, 112], [3, 50, 2, 94], [6, 50, 2, 104], [8, 50, 2, 110], [11, 53, 2, 92], [14, 52, 2, 98],
    // Bar 2 (F)
    [16, 53, 2, 114], [19, 53, 2, 92], [22, 53, 2, 102], [24, 53, 2, 108], [27, 55, 2, 96], [30, 53, 2, 90],
    // Bar 3 (Gm)
    [32, 55, 2, 115], [35, 55, 2, 94], [38, 55, 2, 104], [40, 55, 2, 110], [43, 58, 2, 96], [46, 57, 2, 100],
    // Bar 4 (C -> A turnaround)
    [48, 48, 2, 114], [51, 48, 2, 92], [54, 52, 2, 102], [56, 55, 2, 108], [59, 53, 2, 96], [62, 52, 2, 104],
  ];
  bassPattern.forEach(([s, p, l, v], i) => add(`nb-${i}`, 'c-bass', p, s, l, v));

  // 3. Dark Lead Riff (24 notes — iconic synth anthem hook)
  const leadPattern = [
    // Bar 1 (Dm)
    [0, 62, 3, 114], [3, 65, 3, 102], [6, 69, 2, 118], [8, 67, 4, 108], [12, 65, 2, 96], [14, 64, 2, 100],
    // Bar 2 (Fmaj7)
    [16, 65, 3, 116], [19, 69, 3, 108], [22, 72, 2, 122], [24, 69, 4, 110], [28, 67, 2, 98], [30, 65, 2, 94],
    // Bar 3 (Gm7)
    [32, 67, 3, 118], [35, 70, 3, 112], [38, 69, 2, 104], [40, 67, 3, 110], [43, 65, 3, 102], [46, 62, 2, 96],
    // Bar 4 (Cadd9 -> resolve)
    [48, 64, 3, 114], [51, 67, 3, 108], [54, 72, 2, 124], [56, 70, 2, 112], [58, 69, 3, 106], [61, 64, 3, 98],
  ];
  leadPattern.forEach(([s, p, l, v], i) => add(`nl-${i}`, 'c-lead', p, s, l, v));

  // 4. Neon Arp Sequence (44 notes — cascading cyber arpeggios)
  const arpBars = [
    [0,  [62, 65, 69, 72, 69, 65, 62, 69, 65, 69, 72]], // Dm9
    [16, [60, 64, 65, 69, 72, 69, 65, 64, 65, 69, 72]], // Fmaj7
    [32, [62, 65, 67, 70, 67, 65, 62, 70, 67, 65, 69]], // Gm7
    [48, [60, 64, 67, 72, 67, 64, 62, 67, 69, 67, 64]], // Cadd9
  ];
  const arpSteps = [0, 1, 2, 4, 6, 7, 8, 10, 12, 14, 15];
  arpBars.forEach(([barStart, pitches], bIdx) => {
    pitches.forEach((p, idx) => {
      const s = barStart + arpSteps[idx];
      const vel = 72 + ((idx * 17 + bIdx * 11) % 36);
      add(`na-${bIdx}-${idx}`, 'c-arp', p, s, 1, vel);
    });
  });

  // 5. Atmospheric Pad (16 notes — 4 lush full-bar chords)
  const padChords = [
    [0,  [50, 57, 60, 65], 82], // Dm7
    [16, [53, 57, 60, 64], 84], // Fmaj7
    [32, [55, 58, 62, 65], 86], // Gm7
    [48, [48, 55, 62, 64], 82], // Cadd9
  ];
  padChords.forEach(([s, ps, vel], ci) => {
    ps.forEach((p) => add(`np-${ci}-${p}`, 'c-pad', p, s, 16, vel));
  });

  return {
    name: SHOWCASE_NAME,
    bpm: SHOWCASE_BPM,
    defaultTrackId: 't-lead',
    tracks,
    clips,
    notes,
  };
}

export function buildShowcaseBatches(projectId, existingTracks = [], existingClips = [], existingNotes = []) {
  const data = buildCyberPulseShowcase();
  const keepNoteIds = new Set(data.notes.map((n) => n.id));
  const keepClipIds = new Set(data.clips.map((c) => c.id));
  const keepTrackIds = new Set(data.tracks.map((t) => t.id));

  // Batch 1+: delete stale records in dependency-safe order (notes -> clips -> tracks)
  const deletes = [];
  for (const n of existingNotes) {
    if (!keepNoteIds.has(n.id)) deletes.push({ op: 'delete', section: 'notes', id: n.id });
  }
  for (const c of existingClips) {
    if (!keepClipIds.has(c.id)) deletes.push({ op: 'delete', section: 'clips', id: c.id });
  }
  for (const t of existingTracks) {
    if (!keepTrackIds.has(t.id)) deletes.push({ op: 'delete', section: 'tracks', id: t.id });
  }

  const batches = [];
  for (let i = 0; i < deletes.length; i += 200) {
    batches.push(deletes.slice(i, i + 200));
  }

  // Final atomic batch: meta + 5 tracks + 5 clips + 170 notes = 181 edits (<= 250 schema limit)
  const puts = [
    { op: 'put', section: 'meta', id: projectId, record: JSON.stringify({ name: data.name, bpm: data.bpm }) },
    ...data.tracks.map((t) => ({ op: 'put', section: 'tracks', id: t.id, record: JSON.stringify(t) })),
    ...data.clips.map((c) => ({ op: 'put', section: 'clips', id: c.id, record: JSON.stringify(c) })),
    ...data.notes.map((n) => ({ op: 'put', section: 'notes', id: n.id, record: JSON.stringify(n) })),
  ];
  batches.push(puts);
  return { batches, data };
}
