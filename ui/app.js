import { connect } from './bridge.js';
import { DawAudioEngine } from './audio_engine.js';
import { wireLabs } from './labs.js';

const APP_ID = 'rocko-daw';
const STEP_TICKS = 120; // 16th note at 480 PPQ
const TOTAL_STEPS = 32;
const PITCHES = [];
for (let p = 72; p >= 48; p -= 1) PITCHES.push(p); // C5 down to C3
const NOTE_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
const COLORS = ['#60a5fa', '#34d399', '#f472b6', '#fbbf24', '#a78bfa', '#fb7185'];

const engine = new DawAudioEngine();
let host = null;
let projects = [];
let currentProject = null; // { id, name, bpm, revision }
let tracks = [];
let clips = [];
let notes = [];
let selectedTrackId = null;
let currentStep = -1;
let editChain = Promise.resolve();

function enqueueEdit(fn) {
  editChain = editChain.then(fn, fn);
  return editChain;
}

async function applyProjectEdits(prefix, buildEdits) {
  if (!currentProject) return;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const edits = buildEdits();
    if (!edits || !edits.length) return;
    try {
      await api('project_edit', {
        project_id: currentProject.id,
        expected_revision: currentProject.revision,
        request_id: reqId(prefix),
        edits,
      });
      await loadProject(currentProject.id);
      return;
    } catch (err) {
      if (attempt === 0 && (err.code === 'daw.revision_conflict' || /revision/i.test(err.message || ''))) {
        await loadProject(currentProject.id);
        continue;
      }
      showBanner(err.message, true);
      return;
    }
  }
}

const $ = (id) => document.getElementById(id);

function noteLabel(midi) {
  return NOTE_NAMES[midi % 12] + (Math.floor(midi / 12) - 1);
}

function showBanner(msg, danger = false) {
  const el = $('banner');
  el.textContent = msg;
  el.dataset.tone = danger ? 'danger' : 'info';
  el.hidden = !msg;
}

function reqId(prefix) {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

async function api(tool, args = {}) {
  const raw = await host.invoke(tool, args);
  const res =
    raw && typeof raw === 'object' && raw.result && typeof raw.result === 'object' && !Array.isArray(raw.result)
      ? raw.result
      : raw;
  if (res && res.ok === false) {
    const err = new Error(res.error?.message || res.error?.code || 'Tool failed');
    err.code = res.error?.code;
    throw err;
  }
  return res;
}

async function refreshProjects(selectId = null) {
  projects = [];
  let offset = 0;
  do {
    const page = await api('project_list', { offset });
    projects.push(...(page.projects || []));
    offset = page.next_offset;
  } while (offset !== undefined);
  if (projects.length === 0) {
    const created = await api('project_create', { name: 'Untitled Session', bpm: 120 });
    await refreshProjects(created.project_id);
    await seedDefaultTrackIfEmpty();
    return;
  }
  const sel = $('project-select');
  sel.replaceChildren();
  for (const p of projects) {
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = p.name;
    sel.appendChild(opt);
  }
  const target = selectId || (currentProject && projects.find((p) => p.id === currentProject.id)?.id) || projects[0].id;
  sel.value = target;
  await loadProject(target);
}

async function readSection(projectId, section, limit) {
  const records = [];
  let page;
  do {
    page = await api('project_read', { project_id: projectId, section, limit, offset: records.length });
    records.push(...page.records);
  } while (page.records.length && records.length < page.total);
  return records.map((record) => JSON.parse(record));
}

let lastLoad = 0;
async function loadProject(pid) {
  const load = ++lastLoad;
  const [metaR, trR, clR, noR] = await Promise.all([
    api('project_read', { project_id: pid, section: 'meta' }),
    readSection(pid, 'tracks', 200),
    readSection(pid, 'clips', 200),
    readSection(pid, 'notes', 500),
  ]);
  if (load !== lastLoad) return;
  if (currentProject?.id !== pid) {
    selectedTrackId = null;
    engine.stop();
    engine.setTrackRacks([]);
  }
  currentProject = { id: pid, name: metaR.name, bpm: metaR.bpm, revision: metaR.revision };
  tracks = trR.sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
  clips = clR;
  notes = noR;
  engine.setTrackRacks(tracks);
  engine.bpm = currentProject.bpm;
  $('bpm-input').value = String(currentProject.bpm);
  $('rev-pill').textContent = `rev ${currentProject.revision}`;
  if (!selectedTrackId || !tracks.some((t) => t.id === selectedTrackId)) {
    selectedTrackId = tracks[0]?.id || null;
  }
  renderTracks();
  renderRoll();
}

async function seedDefaultTrackIfEmpty() {
  if (!currentProject || tracks.length > 0) return;
  const edits = [
    { op: 'put', section: 'tracks', id: 't-synth', record: JSON.stringify({ id: 't-synth', name: 'Synth Lead', kind: 'midi', voice: 'synth', color: COLORS[0], order: 0, gain: 0.8, mute: false, solo: false }) },
    { op: 'put', section: 'clips', id: 'c-synth', record: JSON.stringify({ id: 'c-synth', track_id: 't-synth', start_tick: 0, length_ticks: 3840, name: 'Main Pattern' }) },
  ];
  await api('project_edit', { project_id: currentProject.id, expected_revision: currentProject.revision, request_id: reqId('init'), edits });
  await loadProject(currentProject.id);
}

function ensureClipForTrack(trackId) {
  let clip = clips.find((c) => c.track_id === trackId);
  if (clip) return { clip, extraEdit: null };
  const cid = `c-${trackId}`;
  clip = { id: cid, track_id: trackId, start_tick: 0, length_ticks: 3840, name: 'Pattern' };
  return { clip, extraEdit: { op: 'put', section: 'clips', id: cid, record: JSON.stringify(clip) } };
}

function renderTracks() {
  updateRack();
  const list = $('tracks-list');
  list.replaceChildren();
  for (const tr of tracks) {
    const card = document.createElement('div');
    card.className = 'track-card' + (tr.id === selectedTrackId ? ' selected' : '');
    card.addEventListener('click', () => {
      selectedTrackId = tr.id;
      renderTracks();
      renderRoll();
    });

    const head = document.createElement('div');
    head.className = 'track-head';
    const left = document.createElement('div');
    left.className = 'row';
    const dot = document.createElement('span');
    dot.className = 'track-dot';
    dot.style.background = tr.color || COLORS[0];
    const title = document.createElement('strong');
    title.textContent = tr.name;
    left.append(dot, title);

    const voiceSel = document.createElement('select');
    voiceSel.className = 'mini-btn';
    for (const v of ['synth', 'piano', 'bass', 'drums']) {
      const o = document.createElement('option');
      o.value = v;
      o.textContent = v;
      if ((tr.voice || 'synth') === v) o.selected = true;
      voiceSel.appendChild(o);
    }
    voiceSel.addEventListener('click', (e) => e.stopPropagation());
    voiceSel.addEventListener('change', async () => {
      await updateTrack(tr.id, { voice: voiceSel.value });
    });
    head.append(left, voiceSel);

    const ctrls = document.createElement('div');
    ctrls.className = 'track-controls';
    const btnM = document.createElement('button');
    btnM.className = 'mini-btn' + (tr.mute ? ' active' : '');
    btnM.textContent = 'M';
    btnM.title = 'Mute';
    btnM.addEventListener('click', async (e) => {
      e.stopPropagation();
      await updateTrack(tr.id, { mute: !tr.mute });
    });

    const btnS = document.createElement('button');
    btnS.className = 'mini-btn' + (tr.solo ? ' active' : '');
    btnS.textContent = 'S';
    btnS.title = 'Solo';
    btnS.addEventListener('click', async (e) => {
      e.stopPropagation();
      await updateTrack(tr.id, { solo: !tr.solo });
    });

    const vol = document.createElement('input');
    vol.type = 'range';
    vol.min = '0';
    vol.max = '100';
    vol.value = String(Math.round((tr.gain ?? 0.8) * 100));
    vol.style.width = '90px';
    vol.addEventListener('click', (e) => e.stopPropagation());
    vol.addEventListener('change', async () => {
      await updateTrack(tr.id, { gain: Number(vol.value) / 100 });
    });

    ctrls.append(btnM, btnS, vol);
    card.append(head, ctrls);
    list.appendChild(card);
  }
}

async function updateTrack(trackId, updated) {
  return enqueueEdit(() =>
    applyProjectEdits('tr', () => {
      const latest = tracks.find((t) => t.id === trackId) || {};
      return [{ op: 'put', section: 'tracks', id: trackId, record: JSON.stringify({ ...latest, ...updated }) }];
    })
  );
}

function renderRoll() {
  const table = $('piano-roll');
  table.replaceChildren();
  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  $('active-track-label').textContent = activeTrack ? `Piano Roll — ${activeTrack.name} (${activeTrack.voice || 'synth'})` : 'Piano Roll';

  const trackClips = new Set(clips.filter((c) => c.track_id === selectedTrackId).map((c) => c.id));
  const cellMap = new Map();
  for (const n of notes) {
    if (!trackClips.has(n.clip_id)) continue;
    const step = Math.round((n.start_tick || 0) / STEP_TICKS);
    cellMap.set(`${n.pitch}:${step}`, n);
  }

  const thead = document.createElement('thead');
  const hrow = document.createElement('tr');
  const corner = document.createElement('th');
  corner.className = 'roll-key';
  corner.textContent = 'Note';
  hrow.appendChild(corner);
  for (let s = 0; s < TOTAL_STEPS; s += 1) {
    const th = document.createElement('th');
    th.className = 'roll-step-hdr' + (s % 4 === 0 ? ' beat' : '') + (s === currentStep ? ' now' : '');
    th.textContent = s % 4 === 0 ? `${Math.floor(s / 16) + 1}.${(Math.floor(s / 4) % 4) + 1}` : '·';
    hrow.appendChild(th);
  }
  thead.appendChild(hrow);
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  for (const pitch of PITCHES) {
    const tr = document.createElement('tr');
    const lbl = document.createElement('th');
    const name = noteLabel(pitch);
    lbl.className = 'roll-key' + (name.includes('#') ? ' sharp' : '');
    lbl.textContent = name;
    tr.appendChild(lbl);
    for (let s = 0; s < TOTAL_STEPS; s += 1) {
      const td = document.createElement('td');
      const existing = cellMap.get(`${pitch}:${s}`);
      td.className = 'roll-cell' + (Math.floor(s / 4) % 2 === 1 ? ' bar-alt' : '') + (existing ? ' on' : '') + (s === currentStep ? ' playhead' : '');
      td.addEventListener('click', () => toggleCell(pitch, s, existing));
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
}

async function toggleCell(pitch, step, existing) {
  if (!currentProject || !selectedTrackId) return;
  const trackId = selectedTrackId;
  const activeTrack = tracks.find((t) => t.id === trackId);
  if (!existing) {
    engine.playNote(activeTrack?.voice || 'synth', pitch, 0.22, 96, activeTrack?.gain ?? 0.8, trackId);
  }
  return enqueueEdit(() =>
    applyProjectEdits('cell', () => {
      const trackClips = new Set(clips.filter((c) => c.track_id === trackId).map((c) => c.id));
      const curExisting = notes.find(
        (n) => trackClips.has(n.clip_id) && n.pitch === pitch && Math.round((n.start_tick || 0) / STEP_TICKS) === step
      );
      const edits = [];
      if (curExisting) {
        edits.push({ op: 'delete', section: 'notes', id: curExisting.id });
      } else {
        const { clip, extraEdit } = ensureClipForTrack(trackId);
        if (extraEdit) edits.push(extraEdit);
        const nid = `n-${trackId}-${pitch}-${step}`;
        edits.push({
          op: 'put',
          section: 'notes',
          id: nid,
          record: JSON.stringify({ id: nid, clip_id: clip.id, pitch, start_tick: step * STEP_TICKS, length_ticks: STEP_TICKS * 2, velocity: 96 }),
        });
      }
      return edits;
    })
  );
}

function scheduleForStep(step) {
  const anySolo = tracks.some((t) => t.solo);
  const trackMap = new Map(tracks.map((t) => [t.id, t]));
  const clipMap = new Map(clips.map((c) => [c.id, c]));
  const out = [];
  for (const n of notes) {
    if (Math.round((n.start_tick || 0) / STEP_TICKS) !== step) continue;
    const clip = clipMap.get(n.clip_id);
    if (!clip) continue;
    const tr = trackMap.get(clip.track_id);
    if (!tr || tr.mute) continue;
    if (anySolo && !tr.solo) continue;
    out.push({ trackId: tr.id, voice: tr.voice || 'synth', pitch: n.pitch, lengthTicks: n.length_ticks || STEP_TICKS, velocity: n.velocity || 90, gain: tr.gain ?? 0.8 });
  }
  return out;
}

async function seedStarterGroove() {
  if (!currentProject) return;
  const edits = [
    { op: 'put', section: 'tracks', id: 't-drums', record: JSON.stringify({ id: 't-drums', name: 'Drums', kind: 'midi', voice: 'drums', color: COLORS[3], order: 0, gain: 0.85, mute: false, solo: false }) },
    { op: 'put', section: 'tracks', id: 't-bass', record: JSON.stringify({ id: 't-bass', name: 'Analog Bass', kind: 'midi', voice: 'bass', color: COLORS[1], order: 1, gain: 0.8, mute: false, solo: false }) },
    { op: 'put', section: 'tracks', id: 't-chords', record: JSON.stringify({ id: 't-chords', name: 'Synth Chords', kind: 'midi', voice: 'synth', color: COLORS[0], order: 2, gain: 0.7, mute: false, solo: false }) },
    { op: 'put', section: 'clips', id: 'c-drums', record: JSON.stringify({ id: 'c-drums', track_id: 't-drums', start_tick: 0, length_ticks: 3840, name: 'Beat' }) },
    { op: 'put', section: 'clips', id: 'c-bass', record: JSON.stringify({ id: 'c-bass', track_id: 't-bass', start_tick: 0, length_ticks: 3840, name: 'Bassline' }) },
    { op: 'put', section: 'clips', id: 'c-chords', record: JSON.stringify({ id: 'c-chords', track_id: 't-chords', start_tick: 0, length_ticks: 3840, name: 'Progression' }) },
  ];
  for (let s = 0; s < 32; s += 1) {
    if (s % 4 === 0) edits.push({ op: 'put', section: 'notes', id: `nd-k-${s}`, record: JSON.stringify({ id: `nd-k-${s}`, clip_id: 'c-drums', pitch: 48, start_tick: s * STEP_TICKS, length_ticks: 120, velocity: 110 }) });
    if (s % 8 === 4) edits.push({ op: 'put', section: 'notes', id: `nd-s-${s}`, record: JSON.stringify({ id: `nd-s-${s}`, clip_id: 'c-drums', pitch: 50, start_tick: s * STEP_TICKS, length_ticks: 120, velocity: 100 }) });
    if (s % 2 === 0) edits.push({ op: 'put', section: 'notes', id: `nd-h-${s}`, record: JSON.stringify({ id: `nd-h-${s}`, clip_id: 'c-drums', pitch: 54, start_tick: s * STEP_TICKS, length_ticks: 120, velocity: 72 }) });
  }
  const bassNotes = [[0, 48], [6, 48], [8, 51], [14, 53], [16, 55], [22, 53], [24, 51], [28, 50]];
  for (const [s, p] of bassNotes) {
    edits.push({ op: 'put', section: 'notes', id: `nb-${s}`, record: JSON.stringify({ id: `nb-${s}`, clip_id: 'c-bass', pitch: p, start_tick: s * STEP_TICKS, length_ticks: 240, velocity: 98 }) });
  }
  const chords = [[0, [60, 63, 67]], [8, [63, 67, 70]], [16, [65, 68, 72]], [24, [62, 67, 70]]];
  for (const [s, ps] of chords) {
    for (const p of ps) {
      edits.push({ op: 'put', section: 'notes', id: `nc-${s}-${p}`, record: JSON.stringify({ id: `nc-${s}-${p}`, clip_id: 'c-chords', pitch: p, start_tick: s * STEP_TICKS, length_ticks: 720, velocity: 82 }) });
    }
  }
  await api('project_edit', { project_id: currentProject.id, expected_revision: currentProject.revision, request_id: reqId('demo'), edits });
  selectedTrackId = 't-chords';
  await loadProject(currentProject.id);
  showBanner('Loaded 3-track Starter Groove (Drums + Analog Bass + Synth Chords). Hit Play!');
}

async function openPacksDrawer() {
  $('drawer-packs').hidden = false;
  const res = await api('pack_list', {});
  const box = $('packs-list');
  box.replaceChildren();
  for (const p of res.packs || []) {
    const card = document.createElement('div');
    card.className = 'pack-item';
    const top = document.createElement('div');
    top.className = 'row';
    top.style.justifyContent = 'space-between';
    const name = document.createElement('strong');
    name.textContent = p.name;
    const badge = document.createElement('span');
    badge.className = 'pill';
    badge.textContent = `${p.license} · ${p.status}`;
    top.append(name, badge);
    const sum = document.createElement('div');
    sum.style.color = 'var(--muted)';
    sum.textContent = p.summary;
    const actions = document.createElement('div');
    actions.className = 'row';
    const btnPlan = document.createElement('button');
    btnPlan.className = 'mini-btn';
    btnPlan.textContent = 'Update Plan';
    btnPlan.addEventListener('click', async () => {
      const plan = await api('pack_update_plan', { pack_id: p.pack_id });
      showBanner(`${p.name}: ${(plan.steps || [])[0] || ''}`);
    });
    const btnToggle = document.createElement('button');
    btnToggle.className = 'mini-btn';
    btnToggle.textContent = p.enabled ? 'Disable' : 'Mark Installed & Enable';
    btnToggle.addEventListener('click', async () => {
      try {
        await api('pack_set', { pack_id: p.pack_id, status: p.enabled ? 'disabled' : 'installed', enabled: !p.enabled });
        await openPacksDrawer();
      } catch (err) {
        showBanner(err.message, true);
      }
    });
    actions.append(btnToggle, btnPlan);
    card.append(top, sum, actions);
    box.appendChild(card);
  }
}

function wireEvents() {
  $('project-select').addEventListener('change', (event) =>
    loadProject(event.target.value).catch((err) => showBanner(err.message, true)));
  for (const drawer of ['sfx', 'fx', 'packs', 'ai']) {
    $('btn-' + drawer).addEventListener('click', () => {
      for (const other of ['sfx', 'fx', 'packs', 'ai']) {
        if (drawer !== other) $('drawer-' + other).hidden = true;
      }
    });
  }
  $('btn-new-proj').addEventListener('click', async () => {
    const name = `Session ${projects.length + 1}`;
    const c = await api('project_create', { name, bpm: 120 });
    await refreshProjects(c.project_id);
    await seedDefaultTrackIfEmpty();
  });
  $('bpm-input').addEventListener('change', async () => {
    const bpm = Math.max(40, Math.min(240, Number($('bpm-input').value) || 120));
    engine.bpm = bpm;
    await api('project_edit', {
      project_id: currentProject.id,
      expected_revision: currentProject.revision,
      request_id: reqId('bpm'),
      edits: [{ op: 'put', section: 'meta', id: currentProject.id, record: JSON.stringify({ name: currentProject.name, bpm }) }],
    });
    await loadProject(currentProject.id);
  });
  $('btn-play').addEventListener('click', () => {
    engine.onStep = (s) => {
      currentStep = s;
      renderRoll();
    };
    engine.start(scheduleForStep);
  });
  $('btn-stop').addEventListener('click', () => engine.stop());
  $('btn-metro').addEventListener('click', () => {
    engine.metronome = !engine.metronome;
    $('btn-metro').textContent = `Click: ${engine.metronome ? 'On' : 'Off'}`;
  });
  $('btn-demo').addEventListener('click', seedStarterGroove);
  $('btn-add-track').addEventListener('click', async () => {
    const n = tracks.length + 1;
    const tid = `t-${Date.now().toString(36)}`;
    const cid = `c-${tid}`;
    await api('project_edit', {
      project_id: currentProject.id,
      expected_revision: currentProject.revision,
      request_id: reqId('addtr'),
      edits: [
        { op: 'put', section: 'tracks', id: tid, record: JSON.stringify({ id: tid, name: `Track ${n}`, kind: 'midi', voice: 'piano', color: COLORS[n % COLORS.length], order: n, gain: 0.8, mute: false, solo: false }) },
        { op: 'put', section: 'clips', id: cid, record: JSON.stringify({ id: cid, track_id: tid, start_tick: 0, length_ticks: 3840, name: 'Pattern' }) },
      ],
    });
    await loadProject(currentProject.id);
    selectedTrackId = tid;
    renderTracks();
    renderRoll();
  });
  $('btn-clear-track').addEventListener('click', async () => {
    const tClips = new Set(clips.filter((c) => c.track_id === selectedTrackId).map((c) => c.id));
    const edits = notes.filter((n) => tClips.has(n.clip_id)).map((n) => ({ op: 'delete', section: 'notes', id: n.id }));
    if (!edits.length) return;
    await api('project_edit', { project_id: currentProject.id, expected_revision: currentProject.revision, request_id: reqId('clr'), edits });
    await loadProject(currentProject.id);
  });
  $('btn-export').addEventListener('click', async () => {
    let chunks = [];
    let off = 0;
    while (true) {
      const r = await api('midi_export', { project_id: currentProject.id, offset: off });
      chunks.push(Uint8Array.from(atob(r.base64), (c) => c.charCodeAt(0)));
      off = r.next_offset;
      if (r.done) break;
    }
    const blob = new Blob(chunks, { type: 'audio/midi' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${currentProject.name.replace(/[^a-z0-9_-]+/gi, '_')}.mid`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showBanner(`Exported Standard MIDI File (${blob.size} bytes).`);
  });
  $('btn-render').addEventListener('click', async () => {
    try {
      const r = await api('midi_render', { project_id: currentProject.id, engine: 'auto' });
      const label = r.engine === 'builtin' ? 'built-in stereo synth' : 'FluidSynth';
      showBanner(`Rendered WAV via ${label}: ${r.relative_path} (${r.bytes} bytes).`);
    } catch (err) {
      showBanner(err.message, true);
    }
  });
  $('btn-packs').addEventListener('click', openPacksDrawer);
  $('close-packs').addEventListener('click', () => { $('drawer-packs').hidden = true; });
  $('btn-ai').addEventListener('click', () => { $('drawer-ai').hidden = false; });
  $('close-ai').addEventListener('click', () => { $('drawer-ai').hidden = true; });
  $('btn-flash-plan').addEventListener('click', async () => {
    if (!currentProject) return;
    const eng = $('ai-engine').value;
    const backend = eng === 'ace-flash-studio' ? 'pytorch' : 'gguf';
    const description = $('ai-prompt').value.trim() || 'Warm analog synthwave groove with crisp drums and expressive lead';
    const lyrics = ($('ai-lyrics')?.value || '').trim();
    try {
      const r = await api('ace_flash_plan', {
        project_id: currentProject.id,
        description,
        lyrics,
        backend,
        quant: 'flash-q4',
      });
      const out = $('ai-brief-out');
      out.textContent =
        `# ACE Music V1 Flash (${r.pack_id})\n` +
        `Runtime detected: ${r.runtime_detected ? r.runtime_binary : 'Not installed yet'}\n` +
        `Command: ${r.cli_command}\n` +
        `Note: ${r.install_note}\n\n` +
        r.plan_json;
      out.hidden = false;
      showBanner(`Generated ACE Music V1 Flash plan (${r.pack_id}) @ ${currentProject.bpm} BPM.`);
    } catch (err) {
      showBanner(err.message, true);
    }
  });
  $('btn-copy-brief').addEventListener('click', () => {
    const eng = $('ai-engine').value;
    const dir = $('ai-prompt').value.trim() || 'Upbeat electronic synth groove';
    const lyrics = ($('ai-lyrics')?.value || '').trim();
    const text =
      `[Rocko DAW -> ${eng}]\n` +
      `Project: ${currentProject?.name} (${currentProject?.id}) @ ${currentProject?.bpm} BPM\n` +
      `Tracks: ${tracks.map((t) => t.name).join(', ')}\n` +
      `Request: ${dir}` +
      (lyrics ? `\nLyrics:\n${lyrics}` : '');
    const out = $('ai-brief-out');
    out.textContent = text;
    out.hidden = false;
    navigator.clipboard?.writeText?.(text).catch(() => {});
    showBanner('AI Track Brief ready (and copied to clipboard if permitted). Paste into Rocko Chat!');
  });
}

const updateRack = wireLabs({
  getProject: () => currentProject,
  getTrack: () => tracks.find((track) => track.id === selectedTrackId),
  api,
  reload: loadProject,
});
wireEvents();
host = connect(APP_ID, {
  onInit: async () => {
    try {
      await refreshProjects();
    } catch (err) {
      showBanner(err.message, true);
    }
  },
  onState: async () => {
    const projectId = $('project-select').value || currentProject?.id;
    if (projectId) await loadProject(projectId).catch((err) => showBanner(err.message, true));
  },
});
