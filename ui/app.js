import { connect } from './bridge.js';
import { DawAudioEngine } from './audio_engine.js';
import { ArrangementTimeline, TICKS_PER_BAR } from './arrangement.js';
import { wireLabs } from './labs.js';
import { ProPianoRoll, STEP_TICKS } from './piano_roll.js';
import { MasterScopeVisualizer, LedMeterState, drawStereoLedMeter } from './scope.js';
import { SHOWCASE_NAME, SHOWCASE_BPM, SHOWCASE_KEY, TRACK_PALETTE, buildShowcaseBatches } from './showcase.js';

const APP_ID = 'rocko-daw';
const VOICES = ['drums', 'bass', 'synth', 'arp', 'pad', 'piano'];

const engine = new DawAudioEngine();
let host = null;
let projects = [];
let currentProject = null; // { id, name, bpm, revision }
let tracks = [];
let clips = [];
let notes = [];
let audioRefs = [];
let automation = [];
let selectedTrackId = null;
let transportTotalSteps = 64;
let rollTotalSteps = 64;
let activeView = 'roll'; // 'roll' | 'arrange'
let transportGen = 0;
let activeRenderJobId = null;
let renderCancelRequested = false;
let midiStepBuckets = new Map();
let editChain = Promise.resolve();

const trackMeterStates = new Map(); // trackId -> LedMeterState
const trackMeterEls = new Map(); // trackId -> { canvas, dbEl }
const masterMeterState = new LedMeterState();

const $ = (id) => document.getElementById(id);

const scopeViz = new MasterScopeVisualizer($('master-scope'), $('scope-mode-tag'));

function enqueueEdit(fn) {
  editChain = editChain.then(fn, fn);
  return editChain;
}

async function applyProjectEdits(prefix, buildEdits) {
  if (!currentProject) return false;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const edits = buildEdits();
    if (!edits || !edits.length) return true;
    try {
      await api('project_edit', {
        project_id: currentProject.id,
        expected_revision: currentProject.revision,
        request_id: reqId(prefix),
        edits,
      });
      await loadProject(currentProject.id);
      return true;
    } catch (err) {
      if (attempt === 0 && (err.code === 'daw.revision_conflict' || /revision/i.test(err.message || ''))) {
        await loadProject(currentProject.id);
        continue;
      }
      showBanner(err.message, true);
      return false;
    }
  }
  return false;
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

function gainToDbText(gain) {
  if (!Number.isFinite(gain) || gain <= 0.004) return '-∞ dB';
  const db = 20 * Math.log10(gain);
  return `${db >= 0 ? '+' : ''}${db.toFixed(1)} dB`;
}

function panToText(pan) {
  const pct = Math.round((pan || 0) * 100);
  if (Math.abs(pct) < 3) return 'C';
  return pct < 0 ? `L${Math.abs(pct)}` : `R${pct}`;
}

function formatBarBeat(step) {
  const s = Math.max(0, Math.floor(step));
  const bar = Math.floor(s / 16) + 1;
  const beat = (Math.floor(s / 4) % 4) + 1;
  const sub = (s % 4) + 1;
  return `${String(bar).padStart(2, '0')}:${beat}.${sub}`;
}

async function api(tool, args = {}, options = {}) {
  const raw = await host.invoke(tool, args, options);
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
    const created = await api('project_create', { name: SHOWCASE_NAME, bpm: SHOWCASE_BPM });
    await refreshProjects(created.project_id);
    await seedCyberPulseShowcase();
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
  let rev = null;
  let page;
  do {
    page = await api('project_read', { project_id: projectId, section, limit, offset: records.length });
    if (rev === null) rev = page.revision;
    else if (page.revision !== rev) {
      const err = new Error('Concurrent project update during paginated read');
      err.code = 'daw.revision_skew';
      throw err;
    }
    records.push(...page.records);
  } while (page.records.length && records.length < page.total);
  return { revision: rev, items: records.map((record) => JSON.parse(record)) };
}

function computeTotalSteps(clipList, noteList, forArrangement = false) {
  let maxTick = 3840; // minimum 2 bars (32 steps)
  const clipMap = new Map();
  for (const c of clipList) {
    if (!c || c.muted) continue;
    clipMap.set(c.id, c);
    const end = (c.start_tick || 0) + (c.length_ticks || 0);
    if (end > maxTick) maxTick = end;
  }
  for (const n of noteList) {
    const clip = clipMap.get(n.clip_id);
    if (!clip) continue;
    const end = (clip.start_tick || 0) + (n.start_tick || 0) + (n.length_ticks || STEP_TICKS);
    if (end > maxTick) maxTick = end;
  }
  const rawBars = Math.max(2, Math.ceil(maxTick / TICKS_PER_BAR));
  const bars = forArrangement ? Math.min(20000, rawBars) : Math.min(8, rawBars);
  return bars * 16;
}

function rebuildMidiStepIndex() {
  midiStepBuckets = new Map();
  const anySolo = tracks.some((t) => t.solo);
  const trackMap = new Map(tracks.map((t) => [t.id, t]));
  const clipMap = new Map(clips.map((c) => [c.id, c]));
  const maxStep = Math.max(1, transportTotalSteps);
  const pushStep = (step, ev) => {
    if (step < 0 || step >= maxStep) return;
    let list = midiStepBuckets.get(step);
    if (!list) {
      list = [];
      midiStepBuckets.set(step, list);
    }
    list.push(ev);
  };
  for (const n of notes) {
    const clip = clipMap.get(n.clip_id);
    if (!clip || clip.muted) continue;
    const tr = trackMap.get(clip.track_id);
    if (!tr || tr.mute) continue;
    if (anySolo && !tr.solo) continue;
    const cStart = Number(clip.start_tick) || 0;
    const cLen = Number(clip.length_ticks) || 0;
    const cEnd = cLen > 0 ? cStart + cLen : Infinity;
    const relStart = Number(n.start_tick) || 0;
    const nLen = Math.max(STEP_TICKS, Number(n.length_ticks) || STEP_TICKS);
    const baseEv = {
      trackId: tr.id,
      voice: tr.voice || 'synth',
      pitch: n.pitch,
      lengthTicks: nLen,
      velocity: n.velocity || 90,
      gain: tr.gain ?? 0.8,
    };
    if (clip.loop_enabled && cLen > 0) {
      const loopTicks = Math.max(STEP_TICKS, Number(clip.loop_length_ticks) || TICKS_PER_BAR);
      for (let iter = 0; cStart + iter * loopTicks + relStart < cEnd; iter += 1) {
        const absTick = cStart + iter * loopTicks + relStart;
        const step = Math.round(absTick / STEP_TICKS);
        if (step >= maxStep) break;
        pushStep(step, baseEv);
      }
    } else {
      const absTick = cStart + relStart;
      if (absTick >= cEnd) continue;
      pushStep(Math.round(absTick / STEP_TICKS), baseEv);
    }
  }
}

function setEditorView(mode) {
  activeView = mode === 'arrange' ? 'arrange' : 'roll';
  const isArrange = activeView === 'arrange';
  $('btn-view-roll')?.classList.toggle('active', !isArrange);
  $('btn-view-arrange')?.classList.toggle('active', isArrange);
  $('btn-view-roll')?.setAttribute('aria-selected', String(!isArrange));
  $('btn-view-arrange')?.setAttribute('aria-selected', String(isArrange));
  if ($('arrange-scroll')) $('arrange-scroll').hidden = !isArrange;
  if ($('arrange-auto-param')) $('arrange-auto-param').hidden = !isArrange;
  if ($('roll-ruler-row')) $('roll-ruler-row').hidden = isArrange;
  if ($('roll-body-scroll')) $('roll-body-scroll').hidden = isArrange;
  if ($('velocity-lane')) $('velocity-lane').hidden = isArrange;
  if ($('btn-ghost-toggle')) $('btn-ghost-toggle').hidden = isArrange;
  if ($('btn-clear-track')) $('btn-clear-track').hidden = isArrange;
  // Never alter transport duration solely because the user toggled views!
  if (isArrange) {
    syncArrangementView();
    arrangement.fitWidth();
  } else {
    renderRoll();
  }
}

function syncArrangementView() {
  arrangement.setState({
    tracks,
    clips,
    automation,
    selectedTrackId,
    bpm: currentProject?.bpm || 128,
    totalBars: Math.max(4, Math.ceil(transportTotalSteps / 16)),
  });
}

function renderSampleBankList() {
  const box = $('sample-bank-list');
  const sel = $('sp-aref');
  if (sel) {
    const prev = sel.value;
    sel.replaceChildren();
    const none = document.createElement('option');
    none.value = '';
    none.textContent = '— None —';
    sel.appendChild(none);
    for (const ref of audioRefs) {
      const opt = document.createElement('option');
      opt.value = ref.id;
      opt.textContent = `${ref.name || ref.id} [${ref.role || 'other'} · ${ref.bars || '?'}b]`;
      sel.appendChild(opt);
    }
    if (audioRefs.some((r) => r.id === prev)) sel.value = prev;
  }
  if (!box) return;
  box.replaceChildren();
  for (const ref of audioRefs) {
    const chip = document.createElement('span');
    chip.className = 'sample-chip';
    const role = document.createElement('span');
    role.className = 'sample-chip-role';
    role.textContent = ref.role || 'audio';
    const lbl = document.createElement('span');
    lbl.textContent = `${ref.name || ref.id} (${ref.bars ? `${ref.bars}b` : `${ref.duration_s || '?'}s`})`;
    chip.append(role, lbl);
    box.appendChild(chip);
  }
}

async function preloadProjectAudioBuffers(
  projectId,
  myGen,
  { onProgress = null, silent = false, refIds = null, startStep = 0 } = {},
) {
  if (!projectId || !audioRefs.length) return { ok: true, cancelled: false, failed: [] };
  const activeClips = clips.filter((c) => !c.muted && c.audio_ref_id);
  const allNeeded = new Set(activeClips.map((c) => c.audio_ref_id));
  const targetSet = refIds ? new Set(refIds) : allNeeded;
  // Prioritize refs nearest to startStep so immediate playback starts fast and streams ahead!
  const startTick = Math.max(0, Number(startStep) || 0) * STEP_TICKS;
  const earliestDist = new Map();
  for (const c of activeClips) {
    if (!targetSet.has(c.audio_ref_id)) continue;
    const cStart = Number(c.start_tick) || 0;
    const cEnd = cStart + (Number(c.length_ticks) || 0);
    const dist = (cEnd > startTick && cStart <= startTick)
      ? 0
      : (cStart >= startTick ? (cStart - startTick) : (1e12 + cStart));
    const prev = earliestDist.get(c.audio_ref_id);
    if (prev === undefined || dist < prev) earliestDist.set(c.audio_ref_id, dist);
  }
  const refsToLoad = audioRefs
    .filter((ref) => targetSet.has(ref.id))
    .sort((a, b) => (earliestDist.get(a.id) ?? 1e13) - (earliestDist.get(b.id) ?? 1e13));
  if (!refsToLoad.length) return { ok: true, cancelled: false, failed: [] };

  const failed = [];
  let loadedCount = 0;
  const totalCount = refsToLoad.length;
  let nextIdx = 0;

  const isCancelled = () => (
    (!silent && myGen !== null && myGen !== transportGen) || currentProject?.id !== projectId
  );

  const worker = async () => {
    while (true) {
      if (isCancelled()) return;
      const idx = nextIdx;
      nextIdx += 1;
      if (idx >= refsToLoad.length) return;
      const ref = refsToLoad[idx];
      try {
        await engine.loadAudioBuffer(
          ref,
          (audioRefId, offset) => api('audio_read', {
            project_id: projectId,
            audio_ref_id: audioRefId,
            offset,
            limit: 25500,
            preview: true,
          }),
          allNeeded,
        );
      } catch (err) {
        failed.push(`${ref.name || ref.id}: ${err.message || 'load failed'}`);
      }
      loadedCount += 1;
      if (!isCancelled()) onProgress?.(loadedCount, totalCount);
    }
  };

  // Match bridge MAX_IN_FLIGHT = 4 for fast parallel stem loading
  const workers = Array.from({ length: Math.min(4, refsToLoad.length) }, () => worker());
  await Promise.all(workers);
  return { ok: failed.length === 0, cancelled: isCancelled(), failed };
}

let lastLoad = 0;
async function loadProject(pid) {
  const load = ++lastLoad;
  let snapshot = null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const [metaR, trR, clR, noR, arR, auR] = await Promise.all([
        api('project_read', { project_id: pid, section: 'meta' }),
        readSection(pid, 'tracks', 200),
        readSection(pid, 'clips', 200),
        readSection(pid, 'notes', 500),
        readSection(pid, 'audio_refs', 200),
        readSection(pid, 'automation', 200),
      ]);
      const revs = [metaR.revision, trR.revision, clR.revision, noR.revision, arR.revision, auR.revision]
        .filter((r) => r !== null && r !== undefined);
      const consistent = revs.every((r) => r === metaR.revision);
      if (!consistent) continue;
      snapshot = { metaR, trR: trR.items, clR: clR.items, noR: noR.items, arR: arR.items, auR: auR.items };
      break;
    } catch (err) {
      if (attempt < 2 && err.code === 'daw.revision_skew') continue;
      throw err;
    }
  }
  if (load !== lastLoad) return;
  if (!snapshot) {
    throw new Error('Concurrent project edits prevented a consistent snapshot; retry load.');
  }

  const { metaR, trR, clR, noR, arR, auR } = snapshot;
  const switchedProject = currentProject?.id !== pid;
  if (switchedProject) {
    selectedTrackId = null;
    stopTransport();
    engine.setTrackRacks([]);
    engine.clearAudioBuffers();
  }

  currentProject = { id: pid, name: metaR.name, bpm: metaR.bpm, revision: metaR.revision };
  tracks = trR.sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
  clips = clR;
  notes = noR;
  audioRefs = arR;
  automation = auR;
  transportTotalSteps = computeTotalSteps(clips, notes, true);
  rollTotalSteps = computeTotalSteps(clips, notes, false);
  rebuildMidiStepIndex();

  engine.setTrackRacks(tracks);
  engine.setAutomationLanes(automation);
  engine.setBpm(currentProject.bpm);
  engine.totalSteps = transportTotalSteps;
  if (!switchedProject && engine.playing) {
    engine.resyncPlayingClips();
  }

  $('bpm-input').value = String(currentProject.bpm);
  $('rev-pill').textContent = `rev ${currentProject.revision}`;
  $('lcd-key').textContent = SHOWCASE_KEY;

  if (!selectedTrackId || !tracks.some((t) => t.id === selectedTrackId)) {
    const preferredLead = tracks.find((t) => t.id === 't-lead' || t.voice === 'synth');
    selectedTrackId = preferredLead?.id || tracks[0]?.id || null;
  }

  if (switchedProject) {
    const hasAudioClips = clips.some((c) => !c.muted && Boolean(c.audio_ref_id));
    if (hasAudioClips && notes.length === 0 && activeView !== 'arrange') {
      setEditorView('arrange');
    }
  }

  renderTracks();
  if (activeView === 'arrange') {
    syncArrangementView();
  } else {
    renderRoll();
  }
  renderSampleBankList();
  if (switchedProject) {
    if (rollTotalSteps <= 32) pianoRoll.fitWidth();
    else pianoRoll.setZoom(20);
    requestAnimationFrame(() => {
      if (activeView === 'arrange') {
        arrangement.fitWidth();
      } else {
        pianoRoll._syncSizes();
        pianoRoll.draw();
        pianoRoll.scrollToCenterNotes();
      }
    });
  }
  // Silently warm any uncached compact Opus preview buffers in background so pressing Play is instant!
  const missingPreview = clips.some((c) => !c.muted && c.audio_ref_id && !engine.audioBuffers.has(c.audio_ref_id));
  if (missingPreview) {
    preloadProjectAudioBuffers(pid, null, { silent: true }).catch(() => {});
  }
}

async function seedDefaultTrackIfEmpty() {
  if (!currentProject || tracks.length > 0) return;
  const edits = [
    {
      op: 'put',
      section: 'tracks',
      id: 't-synth',
      record: JSON.stringify({
        id: 't-synth',
        name: 'Synth Lead',
        kind: 'midi',
        voice: 'synth',
        color: TRACK_PALETTE[2],
        order: 0,
        gain: 0.8,
        pan: 0,
        mute: false,
        solo: false,
      }),
    },
    {
      op: 'put',
      section: 'clips',
      id: 'c-synth',
      record: JSON.stringify({ id: 'c-synth', track_id: 't-synth', start_tick: 0, length_ticks: 3840, name: 'Main Pattern' }),
    },
  ];
  await api('project_edit', {
    project_id: currentProject.id,
    expected_revision: currentProject.revision,
    request_id: reqId('init'),
    edits,
  });
  await loadProject(currentProject.id);
}

function ensureClipForTrack(trackId) {
  let clip = clips.find((c) => c.track_id === trackId);
  if (clip) return { clip, extraEdit: null };
  const cid = `c-${trackId}`;
  clip = { id: cid, track_id: trackId, start_tick: 0, length_ticks: rollTotalSteps * STEP_TICKS, name: 'Pattern' };
  return { clip, extraEdit: { op: 'put', section: 'clips', id: cid, record: JSON.stringify(clip) } };
}

function renderInlineFxStrip() {
  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  $('fx-strip-track').textContent = activeTrack ? activeTrack.name : '—';
  const slotsEl = $('fx-strip-slots');
  slotsEl.replaceChildren();
  const chain = Array.isArray(activeTrack?.fx_chain) ? activeTrack.fx_chain : [];
  if (!chain.length) {
    const empty = document.createElement('span');
    empty.className = 'fx-slot-empty';
    empty.textContent = 'Bypass · No inserts loaded';
    slotsEl.appendChild(empty);
    return;
  }
  for (const fx of chain) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'fx-slot-chip';
    chip.title = `Open FX Rack (${fx.type})`;
    const dot = document.createElement('span');
    dot.className = 'fx-slot-dot';
    const lbl = document.createElement('span');
    lbl.textContent = fx.type;
    chip.append(dot, lbl);
    chip.addEventListener('click', () => $('btn-fx').click());
    slotsEl.appendChild(chip);
  }
}

function renderTracks() {
  updateRack();
  renderInlineFxStrip();
  const list = $('tracks-list');
  list.replaceChildren();
  trackMeterEls.clear();

  tracks.forEach((tr, index) => {
    const color = tr.color || TRACK_PALETTE[index % TRACK_PALETTE.length];
    const card = document.createElement('div');
    card.className = 'track-card' + (tr.id === selectedTrackId ? ' selected' : '') + (tr.mute ? ' muted' : '');
    card.style.setProperty('--tr-color', color);
    card.addEventListener('click', () => {
      selectedTrackId = tr.id;
      renderTracks();
      renderRoll();
      syncArrangementView();
      pianoRoll.scrollToCenterNotes();
    });

    // Row 1: Index + LED Dot + Name + Voice + FX count badge
    const head = document.createElement('div');
    head.className = 'track-head';

    const left = document.createElement('div');
    left.className = 'track-id-row';
    const idxEl = document.createElement('span');
    idxEl.className = 'track-idx';
    idxEl.textContent = String(index + 1).padStart(2, '0');
    const dot = document.createElement('span');
    dot.className = 'track-dot';
    dot.style.background = color;
    dot.style.color = color;
    const title = document.createElement('span');
    title.className = 'track-name';
    title.textContent = tr.name;
    left.append(idxEl, dot, title);

    const right = document.createElement('div');
    right.className = 'track-head-right';

    const voiceSel = document.createElement('select');
    voiceSel.className = 'voice-select';
    voiceSel.setAttribute('aria-label', `${tr.name} voice`);
    const voiceOpts = VOICES.includes(tr.voice) ? VOICES : [...VOICES, tr.voice || 'synth'];
    for (const v of voiceOpts) {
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

    const fxCount = Array.isArray(tr.fx_chain) ? tr.fx_chain.length : 0;
    const fxBtn = document.createElement('button');
    fxBtn.type = 'button';
    fxBtn.className = 'fx-badge' + (fxCount === 0 ? ' empty' : '');
    fxBtn.textContent = fxCount ? `FX ${fxCount}` : 'FX';
    fxBtn.title = 'Open Track FX Rack';
    fxBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      selectedTrackId = tr.id;
      renderTracks();
      renderRoll();
      $('btn-fx').click();
    });

    right.append(voiceSel, fxBtn);
    head.append(left, right);

    // Row 2: Live Stereo LED VU Peak Meter
    const vuWrap = document.createElement('div');
    vuWrap.className = 'vu-meter-wrap';
    const vuCanvas = document.createElement('canvas');
    vuCanvas.className = 'vu-canvas';
    const vuDb = document.createElement('span');
    vuDb.className = 'vu-db';
    vuDb.textContent = gainToDbText(tr.gain ?? 0.8);
    vuWrap.append(vuCanvas, vuDb);
    if (!trackMeterStates.has(tr.id)) trackMeterStates.set(tr.id, new LedMeterState());
    trackMeterEls.set(tr.id, { canvas: vuCanvas, dbEl: vuDb });

    // Row 3: Hardware M/S pills + Volume fader + Pan slider
    const ctrls = document.createElement('div');
    ctrls.className = 'track-controls';

    const msGroup = document.createElement('div');
    msGroup.className = 'ms-group';
    const btnM = document.createElement('button');
    btnM.type = 'button';
    btnM.className = 'pill-ms' + (tr.mute ? ' mute-on' : '');
    btnM.textContent = 'M';
    btnM.title = 'Mute Track';
    btnM.addEventListener('click', async (e) => {
      e.stopPropagation();
      await updateTrack(tr.id, { mute: !tr.mute });
    });

    const btnS = document.createElement('button');
    btnS.type = 'button';
    btnS.className = 'pill-ms' + (tr.solo ? ' solo-on' : '');
    btnS.textContent = 'S';
    btnS.title = 'Solo Track';
    btnS.addEventListener('click', async (e) => {
      e.stopPropagation();
      await updateTrack(tr.id, { solo: !tr.solo });
    });
    msGroup.append(btnM, btnS);

    const volBox = document.createElement('div');
    volBox.className = 'fader-box';
    const volLbl = document.createElement('span');
    volLbl.className = 'fader-lbl';
    volLbl.textContent = 'VOL';
    const vol = document.createElement('input');
    vol.type = 'range';
    vol.className = 'hw-slider';
    vol.min = '0';
    vol.max = '100';
    vol.value = String(Math.round((tr.gain ?? 0.8) * 100));
    vol.setAttribute('aria-label', `${tr.name} volume`);
    vol.addEventListener('click', (e) => e.stopPropagation());
    vol.addEventListener('input', () => {
      const g = Number(vol.value) / 100;
      engine.setTrackGain(tr.id, g);
      vuDb.textContent = gainToDbText(g);
    });
    vol.addEventListener('change', async () => {
      await updateTrack(tr.id, { gain: Number(vol.value) / 100 });
    });
    volBox.append(volLbl, vol);

    const panBox = document.createElement('div');
    panBox.className = 'fader-box pan-box';
    const pan = document.createElement('input');
    pan.type = 'range';
    pan.className = 'hw-slider';
    pan.min = '-100';
    pan.max = '100';
    pan.value = String(Math.round((tr.pan ?? 0) * 100));
    pan.setAttribute('aria-label', `${tr.name} pan`);
    const panVal = document.createElement('span');
    panVal.className = 'fader-val';
    panVal.textContent = panToText(tr.pan ?? 0);
    pan.addEventListener('click', (e) => e.stopPropagation());
    pan.addEventListener('input', () => {
      const p = Number(pan.value) / 100;
      engine.setTrackPan(tr.id, p);
      panVal.textContent = panToText(p);
    });
    pan.addEventListener('change', async () => {
      await updateTrack(tr.id, { pan: Number(pan.value) / 100 });
    });
    panBox.append(pan, panVal);

    ctrls.append(msGroup, volBox, panBox);
    card.append(head, vuWrap, ctrls);
    list.appendChild(card);
  });
}

async function updateTrack(trackId, updated) {
  return enqueueEdit(() =>
    applyProjectEdits('tr', () => {
      const latest = tracks.find((t) => t.id === trackId) || {};
      return [{ op: 'put', section: 'tracks', id: trackId, record: JSON.stringify({ ...latest, ...updated }) }];
    }),
  );
}

const pianoRoll = new ProPianoRoll({
  rulerCanvas: $('roll-ruler-canvas'),
  rulerScroll: $('roll-ruler-scroll'),
  bodyScroll: $('roll-body-scroll'),
  keysCanvas: $('piano-keys-canvas'),
  gridCanvas: $('piano-roll'),
  velocityCanvas: $('velocity-canvas'),
  velocityScroll: $('velocity-scroll'),
  statusReadoutEl: $('roll-status-readout'),
  onAuditionPitch: (pitch) => {
    const activeTrack = tracks.find((t) => t.id === selectedTrackId);
    engine.playNote(activeTrack?.voice || 'synth', pitch, 0.28, 104, activeTrack?.gain ?? 0.8, activeTrack?.id);
    $('lcd-sr').textContent = engine.getSampleRateKhz();
  },
  onSeekStep: (step) => {
    $('lcd-pos').textContent = formatBarBeat(step);
    if (engine.playing) {
      startTransport(step).catch((err) => showBanner(err.message || 'Playback failed', true));
    } else {
      pianoRoll.setPlayhead(step);
    }
  },
  onToggleNote: (pitch, step, existing) => toggleCell(pitch, step, existing),
  onResizeNote: (note, newLengthTicks) => resizeNote(note, newLengthTicks),
  onChangeVelocity: (note, newVelocity) => changeNoteVelocity(note, newVelocity),
});

function renderRoll() {
  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  const swatch = $('roll-color-swatch');
  const col = activeTrack?.color || '#22d3ee';
  swatch.style.background = col;
  swatch.style.color = col;
  $('active-track-label').textContent = activeTrack
    ? `${activeTrack.name} · ${(activeTrack.voice || 'synth').toUpperCase()}`
    : 'Piano Roll';

  pianoRoll.setData({
    tracks,
    clips,
    notes,
    selectedTrackId,
    totalSteps: rollTotalSteps,
  });
}

function defaultNoteLengthSteps(voice) {
  if (voice === 'drums' || voice === 'arp') return 1;
  if (voice === 'pad') return 4;
  return 2;
}

async function toggleCell(pitch, step, existing) {
  if (!currentProject || !selectedTrackId) return;
  const trackId = selectedTrackId;
  const activeTrack = tracks.find((t) => t.id === trackId);
  if (!existing) {
    engine.playNote(activeTrack?.voice || 'synth', pitch, 0.24, 100, activeTrack?.gain ?? 0.8, trackId);
    $('lcd-sr').textContent = engine.getSampleRateKhz();
  }
  return enqueueEdit(() =>
    applyProjectEdits('cell', () => {
      const trackClips = new Set(clips.filter((c) => c.track_id === trackId).map((c) => c.id));
      const curExisting = existing
        ? notes.find((n) => n.id === existing.id)
        : notes.find((n) => trackClips.has(n.clip_id) && n.pitch === pitch && Math.round((n.start_tick || 0) / STEP_TICKS) === step);
      const edits = [];
      if (curExisting) {
        edits.push({ op: 'delete', section: 'notes', id: curExisting.id });
      } else {
        const { clip, extraEdit } = ensureClipForTrack(trackId);
        if (extraEdit) edits.push(extraEdit);
        const nid = `n-${trackId}-${pitch}-${step}`;
        const lenSteps = defaultNoteLengthSteps(activeTrack?.voice);
        edits.push({
          op: 'put',
          section: 'notes',
          id: nid,
          record: JSON.stringify({
            id: nid,
            clip_id: clip.id,
            pitch,
            start_tick: step * STEP_TICKS,
            length_ticks: STEP_TICKS * lenSteps,
            velocity: 100,
          }),
        });
      }
      return edits;
    }),
  );
}

async function resizeNote(note, newLengthTicks) {
  if (!currentProject || !note) return;
  return enqueueEdit(() =>
    applyProjectEdits('nlen', () => {
      const latest = notes.find((n) => n.id === note.id);
      if (!latest) return [];
      return [
        {
          op: 'put',
          section: 'notes',
          id: latest.id,
          record: JSON.stringify({ ...latest, length_ticks: Math.max(STEP_TICKS, newLengthTicks) }),
        },
      ];
    }),
  );
}

async function changeNoteVelocity(note, newVelocity) {
  if (!currentProject || !note) return;
  return enqueueEdit(() =>
    applyProjectEdits('nvel', () => {
      const latest = notes.find((n) => n.id === note.id);
      if (!latest) return [];
      return [
        {
          op: 'put',
          section: 'notes',
          id: latest.id,
          record: JSON.stringify({ ...latest, velocity: Math.max(1, Math.min(127, Math.round(newVelocity))) }),
        },
      ];
    }),
  );
}

function scheduleForStep(step) {
  return midiStepBuckets.get(step) || [];
}

async function startTransport(startStep = 0) {
  if (!currentProject) return;
  // Unlock Web Audio synchronously inside the user gesture BEFORE any await!
  engine.ensureCtx();
  const targetPid = currentProject.id;
  const myGen = ++transportGen;
  engine.stop();
  const hasAudioClips = clips.some((c) => !c.muted && Boolean(c.audio_ref_id));
  if (hasAudioClips) {
    // Load refs active within the first 20 bars from startStep immediately so Play starts in ~1-2s,
    // then keep streaming any remaining sections silently in the background while audio plays!
    const startTick = Math.max(0, Number(startStep) || 0) * STEP_TICKS;
    const immediateHorizon = startTick + 20 * TICKS_PER_BAR;
    const activeClips = clips.filter((c) => !c.muted && c.audio_ref_id);
    const allNeeded = new Set(activeClips.map((c) => c.audio_ref_id));
    const immediateRefs = new Set(
      activeClips
        .filter((c) => {
          const cs = Number(c.start_tick) || 0;
          const ce = cs + (Number(c.length_ticks) || 0);
          return ce > startTick && cs < immediateHorizon;
        })
        .map((c) => c.audio_ref_id),
    );
    const firstBatch = immediateRefs.size > 0 ? immediateRefs : allNeeded;
    const missingCount = audioRefs.filter((r) => firstBatch.has(r.id) && !engine.audioBuffers.has(r.id)).length;
    if (missingCount > 0) {
      showBanner(`Loading ${missingCount} audio stem${missingCount === 1 ? '' : 's'}…`);
    }
    const pre = await preloadProjectAudioBuffers(targetPid, myGen, {
      refIds: firstBatch,
      startStep,
      onProgress: (done, total) => {
        if (missingCount > 0 && myGen === transportGen) {
          showBanner(`Loading audio stems (${done}/${total})…`);
        }
      },
    });
    if (pre.cancelled || myGen !== transportGen || currentProject?.id !== targetPid) return;
    if (pre.failed.length) {
      showBanner(`Some audio samples failed to load: ${pre.failed.slice(0, 2).join('; ')}`, true);
    } else {
      showBanner('');
    }
    // Stream remaining timeline sections silently in background so playback never stalls
    const remaining = [...allNeeded].filter((id) => !engine.audioBuffers.has(id));
    if (remaining.length > 0) {
      preloadProjectAudioBuffers(targetPid, null, {
        refIds: remaining,
        startStep,
        silent: true,
      }).catch(() => {});
    }
  }
  if (myGen !== transportGen || currentProject?.id !== targetPid) return;
  if (engine.ctx?.state === 'suspended') {
    await engine.ctx.resume().catch(() => {});
  }
  if (myGen !== transportGen || currentProject?.id !== targetPid) return;
  transportTotalSteps = computeTotalSteps(clips, notes, true);
  rebuildMidiStepIndex();
  engine.totalSteps = transportTotalSteps;
  engine.setAutomationLanes(automation);
  engine.onStep = (step, events) => {
    if (step < 0) {
      $('btn-play').classList.remove('playing');
      $('lcd-pos').textContent = '01:1.1';
      if (activeView === 'arrange') arrangement.setPlayhead(-1);
      else pianoRoll.setPlayhead(-1);
      return;
    }
    $('lcd-pos').textContent = formatBarBeat(step);
    if (activeView === 'roll') {
      const activeEvents = events.filter((ev) => ev.trackId === selectedTrackId);
      if (activeEvents.length) pianoRoll.flashPitches(activeEvents);
    }
  };
  engine.start(scheduleForStep, startStep, () => ({ clips, tracks }));
  $('btn-play').classList.add('playing');
  $('lcd-sr').textContent = engine.getSampleRateKhz();
}

function stopTransport() {
  transportGen += 1;
  engine.stop();
  $('btn-play').classList.remove('playing');
  $('lcd-pos').textContent = '01:1.1';
  if (activeView === 'arrange') arrangement.setPlayhead(-1);
  else pianoRoll.setPlayhead(-1);
}

async function seedCyberPulseShowcase() {
  if (!currentProject) return;
  const { batches, data } = buildShowcaseBatches(currentProject.id, tracks, clips, notes);
  await enqueueEdit(async () => {
    for (const batch of batches) {
      await applyProjectEdits('showcase', () => batch);
    }
  });
  selectedTrackId = data.defaultTrackId;
  await loadProject(currentProject.id);
  showBanner(`Loaded 5-track "${data.name}" (${data.tracks.length} tracks · ${data.notes.length} notes · 4 bars in D minor). Hit Play!`);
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

  for (const drawer of ['sfx', 'fx', 'arrangement', 'studio-tools', 'engines', 'packs', 'ai']) {
    $('btn-' + drawer)?.addEventListener('click', () => {
      for (const other of ['sfx', 'fx', 'arrangement', 'studio-tools', 'engines', 'packs', 'ai']) {
        if (drawer !== other && $('drawer-' + other)) $('drawer-' + other).hidden = true;
      }
      if (drawer === 'arrangement') $('drawer-arrangement').hidden = false;
    });
  }
  $('close-arrangement')?.addEventListener('click', () => { $('drawer-arrangement').hidden = true; });
  $('btn-view-roll')?.addEventListener('click', () => setEditorView('roll'));
  $('btn-view-arrange')?.addEventListener('click', () => setEditorView('arrange'));
  $('arrange-auto-param')?.addEventListener('change', (e) => arrangement.setParam(e.target.value));

  $('sample-prep-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!currentProject) return;
    const out = $('sample-prep-result');
    const preset = $('sp-preset').value;
    const aref = $('sp-aref').value;
    const payload = {
      project_id: currentProject.id,
      bpm: currentProject.bpm,
      target_bars: Number($('sp-bars').value) || 2,
      seamless_loop_ms: Number($('sp-loop-ms').value) || 0,
      reverse: Boolean($('sp-reverse').checked),
    };
    if (preset) payload.synth_preset = preset;
    else if (aref) payload.audio_ref_id = aref;
    else {
      out.textContent = 'Choose a synth preset or an existing project sample.';
      return;
    }
    if ($('sp-hp').value) payload.highpass_hz = Number($('sp-hp').value);
    if ($('sp-norm').value) payload.normalize_peak_db = Number($('sp-norm').value);
    $('btn-sample-prep').disabled = true;
    out.textContent = 'Conditioning sample loop…';
    try {
      const r = await api('sample_prep', payload);
      await loadProject(currentProject.id);
      out.textContent = `Saved ${r.name} [${r.role}] · ${r.bars} bars @ ${r.bpm} BPM (${r.duration_s}s) · ${r.relative_path}`;
    } catch (err) {
      out.textContent = err.message;
    } finally {
      $('btn-sample-prep').disabled = false;
    }
  });

  async function applyArrangementFromPlan(genre, durationMinutes, root, scale) {
    if (!currentProject) return;
    const targetPid = currentProject.id;
    const out = $('arr-plan-result');
    out.textContent = `Applying ${durationMinutes} min ${genre} arrangement atomically…`;
    let res = null;
    await enqueueEdit(async () => {
      for (let attempt = 0; attempt < 2; attempt += 1) {
        if (!currentProject || currentProject.id !== targetPid) {
          throw new Error('Project changed before arrangement apply completed.');
        }
        try {
          res = await api('arrangement_apply', {
            project_id: targetPid,
            expected_revision: currentProject.revision,
            request_id: reqId('arrapply'),
            genre,
            duration_minutes: durationMinutes,
            bpm: currentProject.bpm,
            root,
            scale,
            replace_generated: true,
          });
          await loadProject(targetPid);
          return;
        } catch (err) {
          if (attempt === 0 && (err.code === 'daw.revision_conflict' || /revision/i.test(err.message || ''))) {
            await loadProject(targetPid);
            continue;
          }
          throw err;
        }
      }
    });
    if (!res || currentProject?.id !== targetPid) return;
    setEditorView('arrange');
    $('lcd-key').textContent = `${root} ${scale.slice(0, 3).toUpperCase()}`;
    out.textContent = `Arranged ${res.total_bars} bars (${Math.round(res.duration_s)}s) · ${res.tracks_applied} tracks · ${res.clips_applied} loop clips · ${res.automation_lanes_applied} automation lanes (rev ${res.revision}).`;
  }

  $('btn-seed-techno-kit')?.addEventListener('click', async () => {
    if (!currentProject) return;
    const targetPid = currentProject.id;
    const out = $('arr-plan-result');
    $('btn-seed-techno-kit').disabled = true;
    try {
      const root = $('arr-root').value;
      const scale = $('arr-scale').value;
      const specs = [
        ['techno_kick_4x4', 2],
        ['sub_rumble', 2],
        ['minimal_hats', 2],
        ['industrial_perc', 2],
        ['phrygian_stab', 4],
        ['acid_ostinato', 2],
        ['dark_drone', 4],
        ['noise_riser', 4],
        ['sub_impact', 2],
      ];
      for (const [preset, bars] of specs) {
        if (currentProject?.id !== targetPid) throw new Error('Project changed during kit synthesis.');
        out.textContent = `Synthesizing ${preset} (${bars} bars)…`;
        await api('sample_prep', {
          project_id: targetPid,
          synth_preset: preset,
          bpm: currentProject.bpm,
          target_bars: bars,
          root,
          scale,
          seamless_loop_ms: preset === 'noise_riser' || preset === 'sub_impact' ? 0 : 12,
          normalize_peak_db: -1.5,
        });
      }
      if (currentProject?.id !== targetPid) return;
      await loadProject(targetPid);
      await applyArrangementFromPlan($('arr-genre').value, Number($('arr-minutes').value) || 4, root, scale);
    } catch (err) {
      out.textContent = err.message;
    } finally {
      $('btn-seed-techno-kit').disabled = false;
    }
  });

  $('arrangement-plan-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!currentProject) return;
    $('btn-apply-arrangement').disabled = true;
    try {
      await applyArrangementFromPlan(
        $('arr-genre').value,
        Number($('arr-minutes').value) || 4,
        $('arr-root').value,
        $('arr-scale').value,
      );
    } catch (err) {
      $('arr-plan-result').textContent = err.message;
    } finally {
      $('btn-apply-arrangement').disabled = false;
    }
  });

  $('btn-arr-render-cancel')?.addEventListener('click', () => {
    renderCancelRequested = true;
    $('arr-render-result').textContent = 'Cancelling render job…';
  });

  $('arrangement-render-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!currentProject) return;
    const targetPid = currentProject.id;
    const out = $('arr-render-result');
    const basePayload = {
      project_id: targetPid,
      format: $('arr-render-fmt').value,
      sample_rate: Number($('arr-render-sr').value) || 44100,
      max_wall_seconds: 8,
    };
    if ($('arr-render-start').value !== '') basePayload.start_seconds = Number($('arr-render-start').value);
    if ($('arr-render-end').value !== '') basePayload.end_seconds = Number($('arr-render-end').value);

    renderCancelRequested = false;
    activeRenderJobId = null;
    $('btn-arr-render').disabled = true;
    if ($('btn-arr-render-cancel')) $('btn-arr-render-cancel').hidden = false;
    out.textContent = 'Streaming mixdown to disk…';
    try {
      let r = await api('arrangement_render', basePayload, { timeoutMs: 360000 });
      activeRenderJobId = r.job_id || null;
      while (!r.done && !r.cancelled && activeRenderJobId) {
        if (renderCancelRequested || currentProject?.id !== targetPid) {
          await api('arrangement_render', { project_id: targetPid, job_id: activeRenderJobId, cancel: true });
          out.textContent = 'Render cancelled and temporary files cleaned up.';
          return;
        }
        out.textContent = `Rendering ${r.progress_pct}% · ${Math.round(r.rendered_seconds)}s / ${Math.round(r.total_seconds)}s (${r.backend_accel || 'stream'})…`;
        r = await api(
          'arrangement_render',
          { project_id: targetPid, job_id: activeRenderJobId, max_wall_seconds: 8 },
          { timeoutMs: 360000 },
        );
      }
      if (r.done) {
        labs.setLastWav(r.relative_path);
        out.textContent = `${r.relative_path} (${r.format.toUpperCase()} · ${r.duration_s}s · ${r.chunks_streamed} chunks · Peak ${r.peak_dbfs} dBFS · RMS ${r.rms_dbfs} dBFS · ${r.backend_accel})`;
      }
    } catch (err) {
      out.textContent = err.message;
    } finally {
      activeRenderJobId = null;
      renderCancelRequested = false;
      $('btn-arr-render').disabled = false;
      if ($('btn-arr-render-cancel')) $('btn-arr-render-cancel').hidden = true;
    }
  });

  $('btn-open-fx-inline').addEventListener('click', () => $('btn-fx').click());

  $('btn-new-proj').addEventListener('click', async () => {
    try {
      const name = `Session ${projects.length + 1}`;
      const c = await api('project_create', { name, bpm: 128 });
      await refreshProjects(c.project_id);
      await seedDefaultTrackIfEmpty();
    } catch (err) {
      showBanner(err.message, true);
    }
  });

  $('bpm-input').addEventListener('change', async () => {
    const bpm = Math.max(20, Math.min(320, Math.round(Number($('bpm-input').value) || 128)));
    engine.setBpm(bpm);
    $('bpm-input').value = String(bpm);
    await enqueueEdit(() =>
      applyProjectEdits('bpm', () => [
        { op: 'put', section: 'meta', id: currentProject.id, record: JSON.stringify({ name: currentProject.name, bpm }) },
      ]),
    );
  });

  $('btn-play').addEventListener('click', () => {
    if (engine.playing) stopTransport();
    else startTransport(0).catch((err) => showBanner(err.message || 'Playback failed', true));
  });

  $('btn-stop').addEventListener('click', () => stopTransport());

  $('btn-loop').addEventListener('click', () => {
    engine.loop = !engine.loop;
    $('btn-loop').classList.toggle('loop-on', engine.loop);
  });

  $('btn-metro').addEventListener('click', () => {
    engine.metronome = !engine.metronome;
    $('btn-metro').classList.toggle('toggle-on', engine.metronome);
    $('metro-label').textContent = engine.metronome ? 'Click ON' : 'Click';
  });

  $('btn-demo').addEventListener('click', () =>
    seedCyberPulseShowcase().catch((err) => showBanner(err.message, true)));

  // Master output fader
  $('master-gain').addEventListener('input', (e) => {
    const pct = Number(e.target.value);
    const gain = pct / 100;
    engine.setMasterGain(gain);
    $('master-pct').textContent = `${pct}%`;
    $('master-db').textContent = gainToDbText(gain);
  });

  // Piano roll view controls
  $('btn-ghost-toggle').addEventListener('click', () => {
    pianoRoll.showGhostNotes = !pianoRoll.showGhostNotes;
    $('btn-ghost-toggle').classList.toggle('active', pianoRoll.showGhostNotes);
    pianoRoll.draw();
  });
  $('btn-zoom-in').addEventListener('click', () => {
    if (activeView === 'arrange') arrangement.setZoom(arrangement.barWidth + 8);
    else pianoRoll.setZoom(pianoRoll.stepW + 4);
  });
  $('btn-zoom-out').addEventListener('click', () => {
    if (activeView === 'arrange') arrangement.setZoom(arrangement.barWidth - 8);
    else pianoRoll.setZoom(pianoRoll.stepW - 4);
  });
  $('btn-zoom-fit').addEventListener('click', () => {
    if (activeView === 'arrange') arrangement.fitWidth();
    else pianoRoll.fitWidth();
  });

  $('btn-add-track').addEventListener('click', async () => {
    const n = tracks.length + 1;
    const tid = `t-${Date.now().toString(36)}`;
    const cid = `c-${tid}`;
    await enqueueEdit(() =>
      applyProjectEdits('addtr', () => [
        {
          op: 'put',
          section: 'tracks',
          id: tid,
          record: JSON.stringify({
            id: tid,
            name: `Synth ${n}`,
            kind: 'midi',
            voice: 'synth',
            color: TRACK_PALETTE[(n - 1) % TRACK_PALETTE.length],
            order: n,
            gain: 0.8,
            pan: 0,
            mute: false,
            solo: false,
          }),
        },
        {
          op: 'put',
          section: 'clips',
          id: cid,
          record: JSON.stringify({ id: cid, track_id: tid, start_tick: 0, length_ticks: rollTotalSteps * STEP_TICKS, name: 'Pattern' }),
        },
      ]),
    );
    selectedTrackId = tid;
    renderTracks();
    renderRoll();
  });

  $('btn-clear-track').addEventListener('click', async () => {
    await enqueueEdit(async () => {
      const CHUNK_SIZE = 200;
      while (currentProject) {
        const tClips = new Set(clips.filter((c) => c.track_id === selectedTrackId).map((c) => c.id));
        const ids = notes.filter((n) => tClips.has(n.clip_id)).map((n) => n.id);
        if (!ids.length) break;
        const batchIds = new Set(ids.slice(0, CHUNK_SIZE));
        const ok = await applyProjectEdits('clr', () => {
          const curClips = new Set(clips.filter((c) => c.track_id === selectedTrackId).map((c) => c.id));
          return notes
            .filter((n) => curClips.has(n.clip_id) && batchIds.has(n.id))
            .slice(0, CHUNK_SIZE)
            .map((n) => ({ op: 'delete', section: 'notes', id: n.id }));
        });
        if (!ok) break;
      }
    });
  });

  $('btn-export').addEventListener('click', async () => {
    if (!currentProject) return;
    try {
      const chunks = [];
      let off = 0;
      let expectedRev = null;
      while (true) {
        const r = await api('midi_export', { project_id: currentProject.id, offset: off });
        if (expectedRev === null) expectedRev = r.revision;
        else if (r.revision !== expectedRev) {
          throw new Error('Project changed during MIDI export; retry export.');
        }
        chunks.push(Uint8Array.from(atob(r.base64), (c) => c.charCodeAt(0)));
        if (r.done) break;
        if (!(r.next_offset > off)) {
          throw new Error('MIDI export stalled at repeated offset.');
        }
        off = r.next_offset;
      }
      const blob = new Blob(chunks, { type: 'audio/midi' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${currentProject.name.replace(/[^a-z0-9_-]+/gi, '_')}.mid`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showBanner(`Exported Standard MIDI File (${blob.size} bytes).`);
    } catch (err) {
      showBanner(err.message, true);
    }
  });

  $('btn-render').addEventListener('click', async () => {
    try {
      const r = await api('midi_render', { project_id: currentProject.id, engine: 'auto' });
      labs.setLastWav(r.relative_path);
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
    const description = $('ai-prompt').value.trim() || 'Dark driving cyber-techno groove with punchy drums and expressive lead';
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
    const dir = $('ai-prompt').value.trim() || 'Driving cyber-techno synth groove';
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

  // Keyboard shortcut: Spacebar to toggle playback
  window.addEventListener('keydown', (e) => {
    if (e.code !== 'Space') return;
    const tag = document.activeElement?.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON') return;
    e.preventDefault();
    if (engine.playing) stopTransport();
    else startTransport(0).catch((err) => showBanner(err.message || 'Playback failed', true));
  });

  window.addEventListener('resize', () => {
    if (activeView === 'arrange') {
      arrangement.draw();
    } else {
      pianoRoll._syncSizes();
      pianoRoll.draw();
    }
  });
  if (typeof ResizeObserver === 'function' && $('roll-body-scroll')) {
    const ro = new ResizeObserver(() => {
      if (activeView !== 'roll') return;
      pianoRoll._syncSizes();
      pianoRoll.draw();
    });
    ro.observe($('roll-body-scroll'));
  }
}

// 60fps Hardware Visualization & Smooth Playhead Loop (skips hidden editor completely!)
function startVisualLoop() {
  const frame = (nowMs) => {
    // 1. Live Stereo Oscilloscope + FFT Spectrum Visualizer
    scopeViz.render(engine, nowMs);

    // 2. Per-Track Stereo LED VU Peak Meters
    for (const [tid, els] of trackMeterEls) {
      const st = trackMeterStates.get(tid);
      if (!st) continue;
      const sample = engine.getTrackMeter(tid);
      st.update(sample.l, sample.r);
      drawStereoLedMeter(els.canvas, st, 22);
    }

    // 3. Master Stereo LED VU Peak Meter
    const mSample = engine.getMasterMeter();
    masterMeterState.update(mSample.l, mSample.r);
    drawStereoLedMeter($('master-vu'), masterMeterState, 28);

    // 4. Smooth interpolated Playhead Laser (ONLY redraws active visible editor!)
    if (engine.playing) {
      const fracStep = engine.getFractionalStep();
      if (activeView === 'arrange') arrangement.setPlayhead(fracStep);
      else pianoRoll.setPlayhead(fracStep);
    } else if (activeView === 'roll' && pianoRoll.activePitches.size > 0) {
      const now = performance.now();
      let changed = false;
      for (const [pitch, until] of pianoRoll.activePitches) {
        if (until <= now) {
          pianoRoll.activePitches.delete(pitch);
          changed = true;
        }
      }
      if (changed) pianoRoll._drawKeys();
    }

    requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
}

async function insertChordEventsIntoActiveTrack(progression) {
  if (!currentProject) throw new Error('Select a project first.');
  if (!selectedTrackId) throw new Error('Select a MIDI track first.');
  const events = Array.isArray(progression?.events) ? progression.events : [];
  if (!events.length) throw new Error('No chord note events to insert.');
  const trackId = selectedTrackId;
  const tag = Date.now().toString(36).slice(-5);
  let inserted = 0;

  await enqueueEdit(async () => {
    const ok = await applyProjectEdits('chords', () => {
      const { clip, extraEdit } = ensureClipForTrack(trackId);
      const edits = [];
      const maxEndTick = events.reduce((m, ev) => Math.max(m, (ev.start_tick || 0) + (ev.length_ticks || STEP_TICKS)), clip.length_ticks || 3840);
      if (extraEdit || maxEndTick > (clip.length_ticks || 0)) {
        edits.push({
          op: 'put',
          section: 'clips',
          id: clip.id,
          record: JSON.stringify({ ...clip, length_ticks: maxEndTick }),
        });
      }
      const batch = events.slice(0, 200);
      inserted = batch.length;
      batch.forEach((ev, idx) => {
        const nid = `n-ch-${tag}-${idx}`;
        edits.push({
          op: 'put',
          section: 'notes',
          id: nid,
          record: JSON.stringify({
            id: nid,
            clip_id: clip.id,
            pitch: ev.pitch,
            start_tick: ev.start_tick,
            length_ticks: ev.length_ticks,
            velocity: ev.velocity || 92,
          }),
        });
      });
      return edits;
    });
    if (!ok) throw new Error('Failed to write chord events to track.');
  });

  if (progression?.root && progression?.scale) {
    $('lcd-key').textContent = `${progression.root} ${progression.scale.slice(0, 3).toUpperCase()}`;
  }
  showBanner(`Inserted ${inserted} chord notes (${progression.root} ${progression.scale}) into active track.`);
  return inserted;
}

const arrangement = new ArrangementTimeline($('arrange-canvas'), $('arrange-scroll'), {
  onSeekBar: (bar) => startTransport(bar * 16).catch((err) => showBanner(err.message, true)),
  onSelectTrack: (trackId) => {
    selectedTrackId = trackId;
    renderTracks();
    renderRoll();
    syncArrangementView();
  },
  onEditAutomation: async ({ trackId, param, tick, value, remove }) => {
    if (!currentProject) return;
    const targetPid = currentProject.id;
    await enqueueEdit(async () => {
      if (!currentProject || currentProject.id !== targetPid) return;
      const existing = automation.find((a) => a.track_id === trackId && a.param === param);
      let pts = existing ? existing.points.map((p) => ({ ...p })) : [];
      if (remove) {
        // Remove ONLY the single nearest breakpoint within +-480 ticks
        let bestIdx = -1;
        let bestDist = 481;
        for (let i = 0; i < pts.length; i += 1) {
          const d = Math.abs(pts[i].tick - tick);
          if (d < bestDist) {
            bestDist = d;
            bestIdx = i;
          }
        }
        if (bestIdx < 0) return;
        pts.splice(bestIdx, 1);
      } else {
        pts = pts.filter((p) => p.tick !== tick);
        pts.push({ tick, value, curve: 'linear' });
        pts.sort((a, b) => a.tick - b.tick);
      }
      try {
        const payload = {
          project_id: targetPid,
          track_id: trackId,
          param,
          expected_revision: currentProject.revision,
          enabled: existing ? existing.enabled !== false : true,
          points: pts,
        };
        if (existing?.id) payload.lane_id = existing.id;
        await api('automation_set', payload);
        await loadProject(targetPid);
      } catch (err) {
        showBanner(err.message, true);
      }
    });
  },
});

const labs = wireLabs({
  getProject: () => currentProject,
  getTrack: () => tracks.find((track) => track.id === selectedTrackId),
  api,
  reload: loadProject,
  insertChordEvents: insertChordEventsIntoActiveTrack,
  auditionNotes: (midiNotes) => {
    const activeTrack = tracks.find((t) => t.id === selectedTrackId);
    for (const pitch of (midiNotes || []).slice(0, 6)) {
      engine.playNote(activeTrack?.voice || 'synth', pitch, 0.45, 92, (activeTrack?.gain ?? 0.8) * 0.65, activeTrack?.id);
    }
  },
});
const updateRack = labs.updateRack;

wireEvents();
startVisualLoop();

host = connect(APP_ID, {
  onInit: async () => {
    try {
      await refreshProjects();
      labs.refreshEngines().catch(() => {});
    } catch (err) {
      showBanner(err.message, true);
    }
  },
  onState: async () => {
    try {
      const latest = [];
      let offset = 0;
      do {
        const page = await api('project_list', { offset });
        latest.push(...(page.projects || []));
        offset = page.next_offset;
      } while (offset !== undefined);
      if (latest.length) {
        const prevKey = projects.map((p) => `${p.id}:${p.name}`).join('|');
        const nextKey = latest.map((p) => `${p.id}:${p.name}`).join('|');
        if (prevKey !== nextKey) {
          projects = latest;
          const sel = $('project-select');
          const curId = sel.value || currentProject?.id;
          sel.replaceChildren();
          for (const p of projects) {
            const opt = document.createElement('option');
            opt.value = p.id;
            opt.textContent = p.name;
            sel.appendChild(opt);
          }
          const keep = projects.find((p) => p.id === curId)?.id || projects[0].id;
          sel.value = keep;
        }
      }
      const projectId = $('project-select').value || currentProject?.id;
      if (projectId) await loadProject(projectId);
    } catch (err) {
      showBanner(err.message, true);
    }
  },
});
