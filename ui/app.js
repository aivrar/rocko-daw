import { connect } from './bridge.js';
import { DawAudioEngine } from './audio_engine.js';
import {
  ArrangementTimeline,
  TICKS_PER_BAR,
  AUTOMATION_META,
  formatBarBeatTick,
  formatTimecode,
} from './arrangement.js';
import { FX_LABELS, defaultParamsFor } from './fx_rack.js';
import { wireLabs } from './labs.js';
import { ProPianoRoll, STEP_TICKS } from './piano_roll.js';
import {
  MasterScopeVisualizer,
  LedMeterState,
  drawStereoLedMeter,
  drawVerticalStereoLedMeter,
} from './scope.js';
import { SHOWCASE_NAME, SHOWCASE_BPM, SHOWCASE_KEY, TRACK_PALETTE, buildShowcaseBatches } from './showcase.js';

const APP_ID = 'rocko-daw';
const VOICES = ['drums', 'bass', 'synth', 'arp', 'pad', 'piano'];
const MAX_UNDO = 30;
const KEY_MIDI_MAP = {
  KeyA: 60, KeyW: 61, KeyS: 62, KeyE: 63, KeyD: 64, KeyF: 65,
  KeyT: 66, KeyG: 67, KeyY: 68, KeyH: 69, KeyU: 70, KeyJ: 71, KeyK: 72,
};

const engine = new DawAudioEngine();
let host = null;
let projects = [];
let currentProject = null; // { id, name, bpm, revision }
let tracks = [];
let clips = [];
let notes = [];
let audioRefs = [];
let automation = [];
let markers = [];
let selectedTrackId = null;
let selectedClipId = null;
let transportTotalSteps = 64;
let rollTotalSteps = 64;
let transportGen = 0;
let activeRenderJobId = null;
let renderCancelRequested = false;
let midiStepBuckets = new Map();
let editChain = Promise.resolve();

// Pro Tools Edit & Studio Dock State
const armedTrackIds = new Set();
const monitorTrackIds = new Set();
const trackViews = new Map(); // trackId -> 'waveform' | paramName
let recording = false;
let recordedNotesBuffer = [];
let dockOpen = false;
let dockTab = 'mix'; // 'mix' | 'roll' | 'fx' | 'ai'
let loopRegion = null; // { startTick, endTick }
let currentSelection = null; // { startTick, endTick, trackIds }
let undoStack = [];
let redoStack = [];
let eqDragBand = null; // 'low' | 'mid' | 'high' | null

const trackMeterStates = new Map(); // trackId -> LedMeterState
const trackMeterEls = new Map(); // trackId -> { vertCanvas, mixCanvas }
const masterMeterState = new LedMeterState();

const $ = (id) => document.getElementById(id);
const scopeViz = new MasterScopeVisualizer($('master-scope'), $('scope-mode-tag'));

function enqueueEdit(fn) {
  editChain = editChain.then(fn, fn);
  return editChain;
}

function showBanner(msg, danger = false) {
  const el = $('banner');
  if (!el) return;
  el.textContent = msg;
  el.dataset.tone = danger ? 'danger' : 'info';
  el.hidden = !msg;
}

function reqId(prefix) {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

function cloneSnapshot() {
  return {
    tracks: tracks.map((x) => ({ ...x })),
    clips: clips.map((x) => ({ ...x })),
    notes: notes.map((x) => ({ ...x })),
    markers: markers.map((x) => ({ ...x })),
  };
}

function pushUndoSnapshot() {
  if (!currentProject) return;
  undoStack.push(cloneSnapshot());
  if (undoStack.length > MAX_UNDO) undoStack.shift();
  redoStack = [];
  syncUndoButtons();
}

function syncUndoButtons() {
  if ($('btn-undo')) $('btn-undo').disabled = undoStack.length === 0;
  if ($('btn-redo')) $('btn-redo').disabled = redoStack.length === 0;
}

function buildDiffEdits(curSnap, targetSnap) {
  const edits = [];
  const sectionsPutOrder = ['tracks', 'clips', 'notes', 'markers'];
  const sectionsDelOrder = ['notes', 'clips', 'markers', 'tracks'];

  // Deletes first (children before parents so dangling references never happen)
  for (const sec of sectionsDelOrder) {
    const targetIds = new Set((targetSnap[sec] || []).map((r) => r.id));
    for (const r of (curSnap[sec] || [])) {
      if (!targetIds.has(r.id)) {
        edits.push({ op: 'delete', section: sec, id: r.id });
      }
    }
  }
  // Puts next (parents before children)
  for (const sec of sectionsPutOrder) {
    const curMap = new Map((curSnap[sec] || []).map((r) => [r.id, JSON.stringify(r)]));
    for (const r of (targetSnap[sec] || [])) {
      const encoded = JSON.stringify(r);
      if (curMap.get(r.id) !== encoded) {
        edits.push({ op: 'put', section: sec, id: r.id, record: encoded });
      }
    }
  }
  return edits;
}

async function applySnapshot(targetSnap, label) {
  if (!currentProject || !targetSnap) return;
  await enqueueEdit(async () => {
    const edits = buildDiffEdits(cloneSnapshot(), targetSnap);
    if (!edits.length) return;
    // Apply in chunks of 200 edits to stay inside backend batch limits
    for (let i = 0; i < edits.length; i += 200) {
      const batch = edits.slice(i, i + 200);
      await applyProjectEdits(label, () => batch);
    }
  });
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

function gainToDbText(gain) {
  if (!Number.isFinite(gain) || gain <= 0.004) return '-∞ dB';
  const db = 20 * Math.log10(gain);
  return `${db >= 0 ? '+' : ''}${db.toFixed(1)} dB`;
}

function gainToShortDb(gain) {
  if (!Number.isFinite(gain) || gain <= 0.004) return '-∞';
  const db = 20 * Math.log10(gain);
  return `${db >= 0 ? '+' : ''}${db.toFixed(1)}`;
}

function panToText(pan) {
  const pct = Math.round((pan || 0) * 100);
  if (Math.abs(pct) < 3) return 'C';
  return pct < 0 ? `L${Math.abs(pct)}` : `R${pct}`;
}

function ticksToSeconds(tick) {
  const bpm = Math.max(20, currentProject?.bpm || engine.bpm || 128);
  return (Math.max(0, Number(tick) || 0) / 480) * (60 / bpm);
}

function updateOledCounter(tick) {
  const t = Math.max(0, Math.round(Number(tick) || 0));
  if ($('lcd-pos')) $('lcd-pos').textContent = formatBarBeatTick(t);
  if ($('lcd-sub')) $('lcd-sub').textContent = formatTimecode(ticksToSeconds(t), true);
}

function updateSelectionOled(sel) {
  currentSelection = sel;
  const s = sel ? sel.startTick : arrangement.cursorTick;
  const e = sel ? sel.endTick : arrangement.cursorTick;
  const len = Math.max(0, e - s);
  if ($('lcd-sel-start')) $('lcd-sel-start').textContent = formatBarBeatTick(s);
  if ($('lcd-sel-end')) $('lcd-sel-end').textContent = formatBarBeatTick(e);
  if ($('lcd-sel-len')) {
    const bars = Math.floor(len / TICKS_PER_BAR);
    const rem = len % TICKS_PER_BAR;
    const beats = Math.floor(rem / 480);
    const sub = rem % 480;
    $('lcd-sel-len').textContent = `${String(bars).padStart(2, '0')}| ${beats}| ${String(sub).padStart(3, '0')}`;
  }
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
  let maxTick = 3840; // minimum 2 bars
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
  const rawBars = Math.max(4, Math.ceil(maxTick / TICKS_PER_BAR));
  const bars = forArrangement ? Math.min(20000, rawBars) : Math.min(16, rawBars);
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

// ============================================================================
// Bottom Collapsible Studio Dock Controller (Mix | Piano Roll | Visual EQ | AI)
// ============================================================================
function setDock(open, tab = null) {
  if (tab) dockTab = tab;
  dockOpen = Boolean(open);
  const dockEl = $('studio-dock');
  if (!dockEl) return;
  dockEl.classList.toggle('collapsed', !dockOpen);
  const toggleBtn = $('btn-dock-toggle');
  if (toggleBtn) toggleBtn.textContent = dockOpen ? 'Collapse ▾' : 'Expand ▴';

  for (const t of ['mix', 'roll', 'fx', 'ai']) {
    const btn = $('dock-tab-' + t);
    const panel = $('dock-panel-' + t);
    const isActive = dockOpen && dockTab === t;
    btn?.classList.toggle('active', isActive);
    btn?.setAttribute('aria-selected', String(isActive));
    if (panel) panel.hidden = !isActive;
  }

  requestAnimationFrame(() => {
    arrangement.draw();
    if (dockOpen && dockTab === 'roll') {
      renderRoll();
      pianoRoll._syncSizes();
      pianoRoll.draw();
      pianoRoll.scrollToCenterNotes();
    } else if (dockOpen && dockTab === 'mix') {
      renderMixConsole();
    } else if (dockOpen && dockTab === 'fx') {
      renderVisualFxDock();
    }
  });
}

function updateClipInspectorBar() {
  const clip = clips.find((c) => c.id === selectedClipId) || null;
  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  const swatch = $('roll-color-swatch');
  const col = activeTrack?.color || '#22d3ee';
  if (swatch) {
    swatch.style.background = col;
    swatch.style.color = col;
  }
  if ($('active-track-label')) {
    $('active-track-label').textContent = activeTrack ? activeTrack.name : 'Edit Window';
  }
  const readout = $('clip-inspector-readout');
  const loopBtn = $('btn-clip-loop');
  const revBtn = $('btn-clip-rev');
  if (clip) {
    const isAudio = Boolean(clip.audio_ref_id);
    const bars = ((clip.length_ticks || 0) / TICKS_PER_BAR).toFixed(2);
    const gDb = Number(clip.gain_db) || 0;
    if (readout) {
      readout.textContent = `${clip.name || clip.id} · ${isAudio ? 'Audio' : 'MIDI'} · ${bars}b · ${gDb >= 0 ? '+' : ''}${gDb.toFixed(1)} dB${clip.loop_enabled ? ' · LOOP' : ''}${clip.reverse ? ' · REV' : ''}`;
    }
    if (loopBtn) {
      loopBtn.disabled = false;
      loopBtn.classList.toggle('active', Boolean(clip.loop_enabled));
    }
    if (revBtn) {
      revBtn.disabled = !isAudio;
      revBtn.classList.toggle('active', Boolean(clip.reverse));
    }
  } else {
    if (readout) {
      readout.textContent = 'Smart Tool: upper=Select · lower=Move · edges=Trim · corners=Fade · S=Split';
    }
    if (loopBtn) {
      loopBtn.disabled = true;
      loopBtn.classList.remove('active');
    }
    if (revBtn) {
      revBtn.disabled = true;
      revBtn.classList.remove('active');
    }
  }
}

function syncArrangementView() {
  arrangement.setState({
    tracks,
    clips,
    notes,
    audioRefs,
    automation,
    markers,
    trackViews,
    selectedTrackId,
    selectedClipId,
    bpm: currentProject?.bpm || 128,
    totalBars: Math.max(4, Math.ceil(transportTotalSteps / 16)),
    loopRegion,
  });
  updateClipInspectorBar();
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
        // Refresh waveform canvas as each full decoded AudioBuffer lands!
        if (!isCancelled()) arrangement.draw();
      } catch (err) {
        failed.push(`${ref.name || ref.id}: ${err.message || 'load failed'}`);
      }
      loadedCount += 1;
      if (!isCancelled()) onProgress?.(loadedCount, totalCount);
    }
  };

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
      const [metaR, trR, clR, noR, arR, auR, mkR] = await Promise.all([
        api('project_read', { project_id: pid, section: 'meta' }),
        readSection(pid, 'tracks', 200),
        readSection(pid, 'clips', 200),
        readSection(pid, 'notes', 500),
        readSection(pid, 'audio_refs', 200),
        readSection(pid, 'automation', 200),
        readSection(pid, 'markers', 200),
      ]);
      const revs = [metaR.revision, trR.revision, clR.revision, noR.revision, arR.revision, auR.revision, mkR.revision]
        .filter((r) => r !== null && r !== undefined);
      if (!revs.every((r) => r === metaR.revision)) continue;
      snapshot = {
        metaR,
        trR: trR.items,
        clR: clR.items,
        noR: noR.items,
        arR: arR.items,
        auR: auR.items,
        mkR: mkR.items,
      };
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

  const { metaR, trR, clR, noR, arR, auR, mkR } = snapshot;
  const switchedProject = currentProject?.id !== pid;
  if (switchedProject) {
    selectedTrackId = null;
    selectedClipId = null;
    loopRegion = null;
    currentSelection = null;
    undoStack = [];
    redoStack = [];
    armedTrackIds.clear();
    monitorTrackIds.clear();
    trackViews.clear();
    stopTransport();
    engine.setLoopRegion(0, 0);
    engine.setTrackRacks([]);
    engine.clearAudioBuffers();
    syncUndoButtons();
  }

  currentProject = { id: pid, name: metaR.name, bpm: metaR.bpm, revision: metaR.revision };
  tracks = trR.sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
  clips = clR;
  notes = noR;
  audioRefs = arR;
  automation = auR;
  markers = mkR;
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

  if ($('bpm-input')) $('bpm-input').value = String(currentProject.bpm);
  if ($('rev-pill')) $('rev-pill').textContent = `rev ${currentProject.revision}`;
  if ($('lcd-key')) {
    const keyMatch = String(currentProject.name || '').match(/\b([A-G][#b]?)\s+(Minor|Major|Phrygian|Dorian|Mixolydian|Lydian|Min|Maj)\b/i);
    const firstChord = markers.find((m) => m.kind === 'chord')?.name;
    $('lcd-key').textContent = keyMatch
      ? `${keyMatch[1].toUpperCase()} ${keyMatch[2].slice(0, 3).toUpperCase()}`
      : (firstChord ? firstChord.slice(0, 6).toUpperCase() : SHOWCASE_KEY);
  }

  if (!selectedTrackId || !tracks.some((t) => t.id === selectedTrackId)) {
    selectedTrackId = tracks[0]?.id || null;
  }
  if (selectedClipId && !clips.some((c) => c.id === selectedClipId)) {
    selectedClipId = null;
  }

  renderTracks();
  syncArrangementView();
  renderSampleBankList();
  if (dockOpen) {
    if (dockTab === 'mix') renderMixConsole();
    else if (dockTab === 'roll') renderRoll();
    else if (dockTab === 'fx') renderVisualFxDock();
  }

  if (switchedProject) {
    updateOledCounter(0);
    updateSelectionOled(null);
    requestAnimationFrame(() => {
      arrangement.fitWidth();
    });
  }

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
  let clip = clips.find((c) => c.track_id === trackId && !c.audio_ref_id);
  if (clip) return { clip, extraEdit: null };
  const cid = `c-${trackId}-${Date.now().toString(36).slice(-4)}`;
  clip = { id: cid, track_id: trackId, start_tick: 0, length_ticks: Math.max(3840, rollTotalSteps * STEP_TICKS), name: 'MIDI Pattern' };
  return { clip, extraEdit: { op: 'put', section: 'clips', id: cid, record: JSON.stringify(clip) } };
}

// ============================================================================
// Pro Tools Track Headers (92px exact height, 1:1 locked to Timeline Canvas!)
// ============================================================================
async function toggleInsertBypass(track, slotIndex) {
  if (!currentProject || !track) return;
  const chain = Array.isArray(track.fx_chain) ? track.fx_chain.map((fx) => ({ ...fx, params: { ...(fx.params || {}) } })) : [];
  if (!chain[slotIndex]) return;
  pushUndoSnapshot();
  chain[slotIndex].enabled = chain[slotIndex].enabled === false;
  await enqueueEdit(async () => {
    try {
      await api('fx_chain_set', {
        project_id: currentProject.id,
        track_id: track.id,
        expected_revision: currentProject.revision,
        chain,
      });
      await loadProject(currentProject.id);
    } catch (err) {
      showBanner(err.message, true);
    }
  });
}

function buildInsertsColumn(tr, extraClass = '') {
  const col = document.createElement('div');
  col.className = extraClass || 'pt-inserts-col';
  const chain = Array.isArray(tr.fx_chain) ? tr.fx_chain : [];
  for (let slot = 0; slot < 5; slot += 1) {
    const fx = chain[slot] || null;
    const btn = document.createElement('button');
    btn.type = 'button';
    const isBypassed = fx && fx.enabled === false;
    btn.className = 'pt-ins-slot' + (fx ? (isBypassed ? ' bypassed' : ' loaded') : '');
    btn.textContent = fx ? (FX_LABELS[fx.type] || fx.type) : `${String.fromCharCode(65 + slot)} ·`;
    btn.title = fx
      ? `${FX_LABELS[fx.type] || fx.type} (Click: Visual FX/EQ · Right-click: Bypass)`
      : `Empty Insert Slot ${String.fromCharCode(65 + slot)} (Click to add effect)`;
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      selectedTrackId = tr.id;
      renderTracks();
      syncArrangementView();
      if (fx && fx.type === 'eq3') {
        setDock(true, 'fx');
      } else if (fx) {
        setDock(true, 'fx');
      } else {
        $('btn-fx').click();
      }
    });
    btn.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (fx) toggleInsertBypass(tr, slot);
    });
    col.appendChild(btn);
  }
  return col;
}

function renderTracks() {
  updateRack();
  const list = $('tracks-list');
  if (!list) return;
  const savedScroll = list.scrollTop;
  list.replaceChildren();
  trackMeterEls.clear();

  tracks.forEach((tr, index) => {
    const color = tr.color || TRACK_PALETTE[index % TRACK_PALETTE.length];
    const row = document.createElement('div');
    row.className = 'pt-track-hdr' + (tr.id === selectedTrackId ? ' selected' : '') + (tr.mute ? ' muted' : '');
    row.style.setProperty('--tr-color', color);
    row.addEventListener('click', () => {
      selectedTrackId = tr.id;
      renderTracks();
      syncArrangementView();
      if (dockOpen && dockTab === 'roll') {
        renderRoll();
        pianoRoll.scrollToCenterNotes();
      } else if (dockOpen && dockTab === 'fx') {
        renderVisualFxDock();
      } else if (dockOpen && dockTab === 'mix') {
        renderMixConsole();
      }
    });

    // Col 1: Color Stripe
    const stripe = document.createElement('div');
    stripe.className = 'pt-tr-stripe';

    // Col 2: Name + R/I/S/M + Lane View selector
    const core = document.createElement('div');
    core.className = 'pt-tr-core';

    const titleRow = document.createElement('div');
    titleRow.className = 'pt-tr-title-row';
    const idxEl = document.createElement('span');
    idxEl.className = 'track-idx';
    idxEl.textContent = String(index + 1).padStart(2, '0');
    const nameEl = document.createElement('span');
    nameEl.className = 'track-name';
    nameEl.textContent = tr.name;
    nameEl.title = tr.name;
    titleRow.append(idxEl, nameEl);

    const rism = document.createElement('div');
    rism.className = 'pt-rism-row';

    const btnR = document.createElement('button');
    btnR.type = 'button';
    btnR.className = 'pt-rism-btn' + (armedTrackIds.has(tr.id) ? ' rec-on' : '');
    btnR.textContent = 'R';
    btnR.title = 'Record Arm (live MIDI keyboard A–K / Piano Roll)';
    btnR.addEventListener('click', (e) => {
      e.stopPropagation();
      if (armedTrackIds.has(tr.id)) armedTrackIds.delete(tr.id);
      else armedTrackIds.add(tr.id);
      selectedTrackId = tr.id;
      renderTracks();
      if (dockOpen && dockTab === 'mix') renderMixConsole();
    });

    const btnI = document.createElement('button');
    btnI.type = 'button';
    btnI.className = 'pt-rism-btn' + (monitorTrackIds.has(tr.id) ? ' mon-on' : '');
    btnI.textContent = 'I';
    btnI.title = 'Input Monitor (audition keyboard A–K live)';
    btnI.addEventListener('click', (e) => {
      e.stopPropagation();
      if (monitorTrackIds.has(tr.id)) monitorTrackIds.delete(tr.id);
      else monitorTrackIds.add(tr.id);
      renderTracks();
    });

    const btnS = document.createElement('button');
    btnS.type = 'button';
    btnS.className = 'pt-rism-btn' + (tr.solo ? ' solo-on' : '');
    btnS.textContent = 'S';
    btnS.title = 'Solo Track';
    btnS.addEventListener('click', async (e) => {
      e.stopPropagation();
      await updateTrack(tr.id, { solo: !tr.solo });
    });

    const btnM = document.createElement('button');
    btnM.type = 'button';
    btnM.className = 'pt-rism-btn' + (tr.mute ? ' mute-on' : '');
    btnM.textContent = 'M';
    btnM.title = 'Mute Track';
    btnM.addEventListener('click', async (e) => {
      e.stopPropagation();
      await updateTrack(tr.id, { mute: !tr.mute });
    });
    rism.append(btnR, btnI, btnS, btnM);

    // Track Lane View Selector (waveform OR automation lane overlay!)
    const viewRow = document.createElement('div');
    viewRow.className = 'pt-tr-view-row';
    const curView = trackViews.get(tr.id) || 'waveform';
    const viewSel = document.createElement('select');
    viewSel.className = 'pt-view-select' + (curView !== 'waveform' ? ' auto-active' : '');
    viewSel.setAttribute('aria-label', `${tr.name} lane display`);
    const viewOpts = [
      ['waveform', tr.kind === 'midi' ? 'clips / midi' : 'waveform'],
      ...Object.entries(AUTOMATION_META).map(([k, m]) => [k, `auto: ${m.short}`]),
    ];
    for (const [val, lbl] of viewOpts) {
      const o = document.createElement('option');
      o.value = val;
      o.textContent = lbl;
      if (val === curView) o.selected = true;
      viewSel.appendChild(o);
    }
    viewSel.addEventListener('click', (e) => e.stopPropagation());
    viewSel.addEventListener('change', () => {
      trackViews.set(tr.id, viewSel.value);
      viewSel.classList.toggle('auto-active', viewSel.value !== 'waveform');
      if (viewSel.value !== 'waveform') {
        arrangement.setParam(viewSel.value);
        if ($('arrange-auto-param')) $('arrange-auto-param').value = viewSel.value;
      }
      arrangement.draw();
    });
    viewRow.appendChild(viewSel);
    core.append(titleRow, rism, viewRow);

    // Col 3: Live Vertical Stereo Meter
    const meterCol = document.createElement('div');
    meterCol.className = 'pt-tr-meter-col';
    const vertCanvas = document.createElement('canvas');
    vertCanvas.className = 'pt-vert-vu';
    meterCol.appendChild(vertCanvas);
    if (!trackMeterStates.has(tr.id)) trackMeterStates.set(tr.id, new LedMeterState());
    trackMeterEls.set(tr.id, { vertCanvas, mixCanvas: null });

    // Col 4: Inserts A-E 5-Slot Rack
    const insertsCol = buildInsertsColumn(tr);

    // Col 5: I/O Badge + Mini Vol & Pan Sliders
    const ioCol = document.createElement('div');
    ioCol.className = 'pt-io-col';

    if (tr.kind === 'audio') {
      const ioBadge = document.createElement('div');
      ioBadge.className = 'pt-io-badge';
      ioBadge.textContent = 'A 1-2';
      ioCol.appendChild(ioBadge);
    } else {
      const voiceSel = document.createElement('select');
      voiceSel.className = 'pt-view-select';
      voiceSel.setAttribute('aria-label', `${tr.name} synth voice`);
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
      ioCol.appendChild(voiceSel);
    }

    const volWrap = document.createElement('div');
    volWrap.className = 'pt-mini-fader-row';
    const volHdr = document.createElement('div');
    volHdr.className = 'pt-mini-fader-hdr';
    const vL = document.createElement('span');
    vL.textContent = 'vol';
    const vV = document.createElement('span');
    vV.textContent = gainToShortDb(tr.gain ?? 0.8);
    volHdr.append(vL, vV);
    const volSlider = document.createElement('input');
    volSlider.type = 'range';
    volSlider.className = 'hw-slider';
    volSlider.min = '0';
    volSlider.max = '115';
    volSlider.value = String(Math.round((tr.gain ?? 0.8) * 100));
    volSlider.setAttribute('aria-label', `${tr.name} volume`);
    volSlider.addEventListener('click', (e) => e.stopPropagation());
    volSlider.addEventListener('input', () => {
      const g = Number(volSlider.value) / 100;
      engine.setTrackGain(tr.id, g);
      vV.textContent = gainToShortDb(g);
    });
    volSlider.addEventListener('change', async () => {
      await updateTrack(tr.id, { gain: Number(volSlider.value) / 100 });
    });
    volWrap.append(volHdr, volSlider);

    const panWrap = document.createElement('div');
    panWrap.className = 'pt-mini-fader-row';
    const panHdr = document.createElement('div');
    panHdr.className = 'pt-mini-fader-hdr';
    const pL = document.createElement('span');
    pL.textContent = 'pan';
    const pV = document.createElement('span');
    pV.textContent = panToText(tr.pan ?? 0);
    panHdr.append(pL, pV);
    const panSlider = document.createElement('input');
    panSlider.type = 'range';
    panSlider.className = 'hw-slider';
    panSlider.min = '-100';
    panSlider.max = '100';
    panSlider.value = String(Math.round((tr.pan ?? 0) * 100));
    panSlider.setAttribute('aria-label', `${tr.name} pan`);
    panSlider.addEventListener('click', (e) => e.stopPropagation());
    panSlider.addEventListener('input', () => {
      const p = Number(panSlider.value) / 100;
      engine.setTrackPan(tr.id, p);
      pV.textContent = panToText(p);
    });
    panSlider.addEventListener('change', async () => {
      await updateTrack(tr.id, { pan: Number(panSlider.value) / 100 });
    });
    panWrap.append(panHdr, panSlider);

    ioCol.append(volWrap, panWrap);
    row.append(stripe, core, meterCol, insertsCol, ioCol);
    list.appendChild(row);
  });

  list.scrollTop = $('arrange-scroll')?.scrollTop ?? savedScroll;
  if (dockOpen && dockTab === 'mix') renderMixConsole();
  if (dockOpen && dockTab === 'fx') renderVisualFxDock();
}

// ============================================================================
// Dock Panel 1: Pro Tools Mix Console
// ============================================================================
function renderMixConsole() {
  const board = $('mix-console-strips');
  if (!board) return;
  board.replaceChildren();

  tracks.forEach((tr, idx) => {
    const color = tr.color || TRACK_PALETTE[idx % TRACK_PALETTE.length];
    const strip = document.createElement('div');
    strip.className = 'pt-mix-strip' + (tr.id === selectedTrackId ? ' selected' : '');
    strip.style.setProperty('--tr-color', color);
    strip.addEventListener('click', () => {
      selectedTrackId = tr.id;
      renderTracks();
      syncArrangementView();
    });

    const nameEl = document.createElement('div');
    nameEl.className = 'pt-mix-name';
    nameEl.textContent = `${String(idx + 1).padStart(2, '0')} ${tr.name}`;

    const inserts = buildInsertsColumn(tr, 'pt-mix-inserts');

    const mid = document.createElement('div');
    mid.className = 'pt-mix-mid';
    const mixVu = document.createElement('canvas');
    mixVu.className = 'pt-vert-vu';
    const entry = trackMeterEls.get(tr.id);
    if (entry) entry.mixCanvas = mixVu;
    else trackMeterEls.set(tr.id, { vertCanvas: null, mixCanvas: mixVu });

    const faderCol = document.createElement('div');
    faderCol.className = 'pt-mix-fader-col';
    const dbBox = document.createElement('div');
    dbBox.className = 'pt-mix-db';
    dbBox.textContent = gainToDbText(tr.gain ?? 0.8);

    const vol = document.createElement('input');
    vol.type = 'range';
    vol.className = 'hw-slider';
    vol.min = '0';
    vol.max = '115';
    vol.value = String(Math.round((tr.gain ?? 0.8) * 100));
    vol.setAttribute('aria-label', `${tr.name} console volume`);
    vol.addEventListener('click', (e) => e.stopPropagation());
    vol.addEventListener('input', () => {
      const g = Number(vol.value) / 100;
      engine.setTrackGain(tr.id, g);
      dbBox.textContent = gainToDbText(g);
    });
    vol.addEventListener('change', async () => {
      await updateTrack(tr.id, { gain: Number(vol.value) / 100 });
    });

    const pan = document.createElement('input');
    pan.type = 'range';
    pan.className = 'hw-slider';
    pan.min = '-100';
    pan.max = '100';
    pan.value = String(Math.round((tr.pan ?? 0) * 100));
    pan.setAttribute('aria-label', `${tr.name} console pan`);
    pan.addEventListener('click', (e) => e.stopPropagation());
    pan.addEventListener('input', () => engine.setTrackPan(tr.id, Number(pan.value) / 100));
    pan.addEventListener('change', async () => updateTrack(tr.id, { pan: Number(pan.value) / 100 }));

    const rsm = document.createElement('div');
    rsm.className = 'pt-rism-row';
    for (const [lbl, cls, onClick] of [
      ['R', armedTrackIds.has(tr.id) ? 'rec-on' : '', () => {
        if (armedTrackIds.has(tr.id)) armedTrackIds.delete(tr.id);
        else armedTrackIds.add(tr.id);
        renderTracks();
      }],
      ['S', tr.solo ? 'solo-on' : '', () => updateTrack(tr.id, { solo: !tr.solo })],
      ['M', tr.mute ? 'mute-on' : '', () => updateTrack(tr.id, { mute: !tr.mute })],
    ]) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'pt-rism-btn ' + cls;
      b.textContent = lbl;
      b.addEventListener('click', (e) => {
        e.stopPropagation();
        onClick();
      });
      rsm.appendChild(b);
    }

    faderCol.append(dbBox, vol, pan, rsm);
    mid.append(mixVu, faderCol);
    strip.append(nameEl, inserts, mid);
    board.appendChild(strip);
  });
}

// ============================================================================
// Dock Panel 3: Interactive Visual Pro-EQ 3 Frequency Curve + Track Inserts
// ============================================================================
function getActiveEqParams(track) {
  const chain = Array.isArray(track?.fx_chain) ? track.fx_chain : [];
  const eq = chain.find((fx) => fx && fx.type === 'eq3' && fx.enabled !== false);
  const def = defaultParamsFor('eq3');
  return { ...def, ...(eq?.params || {}) };
}

function evalEqDbAtFreq(freq, p) {
  // Smooth acoustic bell/shelf response approximation matching Web Audio BiquadFilterNode curves
  const lf = Math.max(30, p.low_freq || 120);
  const mf = Math.max(200, p.mid_freq || 1000);
  const mq = Math.max(0.3, p.mid_q || 1.0);
  const hf = Math.max(2000, p.high_freq || 6500);

  const lowShelf = (p.low_gain || 0) / (1 + Math.pow(freq / lf, 2.2));
  const highShelf = (p.high_gain || 0) / (1 + Math.pow(hf / freq, 2.2));
  const logRatio = Math.log2(freq / mf);
  const midBell = (p.mid_gain || 0) * Math.exp(-0.5 * Math.pow(logRatio * mq * 1.45, 2));
  return Math.max(-18, Math.min(18, lowShelf + midBell + highShelf));
}

function freqToEqX(freq, w) {
  const norm = Math.log(Math.max(20, Math.min(20000, freq)) / 20) / Math.log(20000 / 20);
  return 26 + norm * (w - 38);
}

function eqXToFreq(x, w) {
  const norm = Math.max(0, Math.min(1, (x - 26) / (w - 38)));
  return Math.round(20 * Math.pow(20000 / 20, norm));
}

function dbToEqY(db, h) {
  const norm = (18 - Math.max(-18, Math.min(18, db))) / 36;
  return 12 + norm * (h - 28);
}

function eqYToDb(y, h) {
  const norm = Math.max(0, Math.min(1, (y - 12) / (h - 28)));
  return Math.round((18 - norm * 36) * 2) / 2;
}

function drawVisualEqCurve(overrideParams = null) {
  const canvas = $('visual-eq-canvas');
  if (!canvas) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(280, Math.round(rect.width || 460));
  const h = Math.max(120, Math.round(rect.height || 148));
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  const p = overrideParams || getActiveEqParams(activeTrack);

  ctx.fillStyle = '#060910';
  ctx.fillRect(0, 0, w, h);

  // Frequency vertical gridlines
  ctx.font = '600 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
  for (const [f, lbl] of [[50, '50'], [100, '100'], [250, '250'], [1000, '1k'], [4000, '4k'], [10000, '10k']]) {
    const x = Math.round(freqToEqX(f, w)) + 0.5;
    ctx.strokeStyle = 'rgba(148, 163, 184, 0.13)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, 8);
    ctx.lineTo(x, h - 14);
    ctx.stroke();
    ctx.fillStyle = '#64748b';
    ctx.fillText(lbl, x - 7, h - 3);
  }

  // dB horizontal gridlines
  for (const db of [-12, 0, 12]) {
    const y = Math.round(dbToEqY(db, h)) + 0.5;
    ctx.strokeStyle = db === 0 ? 'rgba(148, 163, 184, 0.34)' : 'rgba(148, 163, 184, 0.1)';
    ctx.beginPath();
    ctx.moveTo(24, y);
    ctx.lineTo(w - 8, y);
    ctx.stroke();
    ctx.fillStyle = '#64748b';
    ctx.fillText(`${db > 0 ? '+' : ''}${db}`, 2, y + 3);
  }

  // Composite EQ magnitude curve + subtle cyan fill
  const zeroY = dbToEqY(0, h);
  ctx.beginPath();
  ctx.moveTo(26, zeroY);
  const steps = 120;
  for (let i = 0; i <= steps; i += 1) {
    const f = 20 * Math.pow(20000 / 20, i / steps);
    const x = freqToEqX(f, w);
    const y = dbToEqY(evalEqDbAtFreq(f, p), h);
    ctx.lineTo(x, y);
  }
  ctx.lineTo(freqToEqX(20000, w), zeroY);
  ctx.closePath();
  ctx.fillStyle = 'rgba(34, 211, 238, 0.16)';
  ctx.fill();

  ctx.beginPath();
  for (let i = 0; i <= steps; i += 1) {
    const f = 20 * Math.pow(20000 / 20, i / steps);
    const x = freqToEqX(f, w);
    const y = dbToEqY(evalEqDbAtFreq(f, p), h);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  }
  ctx.strokeStyle = '#22d3ee';
  ctx.lineWidth = 2;
  ctx.stroke();

  // Draggable Band Handles: Low (amber), Mid (cyan), High (violet)
  const handles = [
    { id: 'low', lbl: 'L', f: p.low_freq, g: p.low_gain, col: '#f59e0b' },
    { id: 'mid', lbl: 'M', f: p.mid_freq, g: p.mid_gain, col: '#22d3ee' },
    { id: 'high', lbl: 'H', f: p.high_freq, g: p.high_gain, col: '#a855f7' },
  ];
  for (const hd of handles) {
    const hx = freqToEqX(hd.f, w);
    const hy = dbToEqY(hd.g, h);
    ctx.beginPath();
    ctx.arc(hx, hy, eqDragBand === hd.id ? 8 : 6.5, 0, Math.PI * 2);
    ctx.fillStyle = hd.col;
    ctx.fill();
    ctx.strokeStyle = '#060910';
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.fillStyle = '#05080f';
    ctx.font = '800 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillText(hd.lbl, hx - 2.6, hy + 3);
  }
}

function renderVisualFxDock() {
  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  if ($('fx-strip-track')) $('fx-strip-track').textContent = activeTrack ? activeTrack.name : '—';
  const slotsEl = $('fx-strip-slots');
  if (slotsEl) {
    slotsEl.replaceChildren();
    const chain = Array.isArray(activeTrack?.fx_chain) ? activeTrack.fx_chain : [];
    if (!chain.length) {
      const empty = document.createElement('span');
      empty.className = 'fx-slot-empty';
      empty.textContent = 'No inserts on track — drag an EQ handle on the left or click + Add Insert.';
      slotsEl.appendChild(empty);
    } else {
      chain.forEach((fx, idx) => {
        const chip = document.createElement('button');
        chip.type = 'button';
        const bypassed = fx.enabled === false;
        chip.className = 'fx-slot-chip' + (bypassed ? ' bypassed' : '');
        chip.title = 'Click to open FX Rack parameters · Right-click to toggle Bypass';
        const dot = document.createElement('span');
        dot.className = 'fx-slot-dot';
        const lbl = document.createElement('span');
        lbl.textContent = `${String.fromCharCode(65 + idx)}: ${FX_LABELS[fx.type] || fx.type}`;
        chip.append(dot, lbl);
        chip.addEventListener('click', () => $('btn-fx').click());
        chip.addEventListener('contextmenu', (e) => {
          e.preventDefault();
          toggleInsertBypass(activeTrack, idx);
        });
        slotsEl.appendChild(chip);
      });
    }
  }
  drawVisualEqCurve();
}

function wireVisualEqCanvas() {
  const canvas = $('visual-eq-canvas');
  if (!canvas) return;
  let liveParams = null;

  canvas.addEventListener('pointerdown', (e) => {
    const activeTrack = tracks.find((t) => t.id === selectedTrackId);
    if (!activeTrack) return;
    const rect = canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    liveParams = getActiveEqParams(activeTrack);
    const pts = [
      ['low', freqToEqX(liveParams.low_freq, rect.width), dbToEqY(liveParams.low_gain, rect.height)],
      ['mid', freqToEqX(liveParams.mid_freq, rect.width), dbToEqY(liveParams.mid_gain, rect.height)],
      ['high', freqToEqX(liveParams.high_freq, rect.width), dbToEqY(liveParams.high_gain, rect.height)],
    ];
    let best = null;
    let bestD = 26;
    for (const [band, hx, hy] of pts) {
      const d = Math.hypot(x - hx, y - hy);
      if (d < bestD) {
        bestD = d;
        best = band;
      }
    }
    if (!best) return;
    eqDragBand = best;
    canvas.setPointerCapture?.(e.pointerId);
    drawVisualEqCurve(liveParams);
  });

  canvas.addEventListener('pointermove', (e) => {
    if (!eqDragBand || !liveParams) return;
    const rect = canvas.getBoundingClientRect();
    const f = eqXToFreq(e.clientX - rect.left, rect.width);
    const g = eqYToDb(e.clientY - rect.top, rect.height);
    if (eqDragBand === 'low') {
      liveParams.low_freq = Math.max(30, Math.min(500, f));
      liveParams.low_gain = g;
    } else if (eqDragBand === 'mid') {
      liveParams.mid_freq = Math.max(200, Math.min(6000, f));
      liveParams.mid_gain = g;
    } else if (eqDragBand === 'high') {
      liveParams.high_freq = Math.max(2000, Math.min(16000, f));
      liveParams.high_gain = g;
    }
    drawVisualEqCurve(liveParams);
  });

  const finishEqDrag = async () => {
    if (!eqDragBand || !liveParams || !currentProject) return;
    const savedParams = { ...liveParams };
    eqDragBand = null;
    liveParams = null;
    const activeTrack = tracks.find((t) => t.id === selectedTrackId);
    if (!activeTrack) return;
    pushUndoSnapshot();
    const chain = Array.isArray(activeTrack.fx_chain)
      ? activeTrack.fx_chain.map((fx) => ({ ...fx, params: { ...(fx.params || {}) } }))
      : [];
    const eqIdx = chain.findIndex((fx) => fx.type === 'eq3');
    if (eqIdx >= 0) {
      chain[eqIdx].params = savedParams;
      chain[eqIdx].enabled = true;
    } else if (chain.length < 6) {
      chain.unshift({ type: 'eq3', params: savedParams, enabled: true });
    }
    await enqueueEdit(async () => {
      try {
        await api('fx_chain_set', {
          project_id: currentProject.id,
          track_id: activeTrack.id,
          expected_revision: currentProject.revision,
          chain,
        });
        await loadProject(currentProject.id);
      } catch (err) {
        showBanner(err.message, true);
      }
    });
  };
  canvas.addEventListener('pointerup', finishEqDrag);
  canvas.addEventListener('pointercancel', finishEqDrag);
}

// ============================================================================
// Clip Mutations: Move, Trim, Fade, Gain, Split, Duplicate, Delete, Audio Import
// ============================================================================
async function updateTrack(trackId, updated) {
  return enqueueEdit(() =>
    applyProjectEdits('tr', () => {
      const latest = tracks.find((t) => t.id === trackId) || {};
      return [{ op: 'put', section: 'tracks', id: trackId, record: JSON.stringify({ ...latest, ...updated }) }];
    }),
  );
}

async function mutateClip(clip, patch) {
  if (!currentProject || !clip) return;
  pushUndoSnapshot();
  return enqueueEdit(() =>
    applyProjectEdits('clmut', () => {
      const latest = clips.find((c) => c.id === clip.id);
      if (!latest) return [];
      return [{ op: 'put', section: 'clips', id: latest.id, record: JSON.stringify({ ...latest, ...patch }) }];
    }),
  );
}

async function splitClipAtTick(clip, splitTick) {
  if (!currentProject || !clip) return;
  const cs = Number(clip.start_tick) || 0;
  const cl = Number(clip.length_ticks) || TICKS_PER_BAR;
  const ce = cs + cl;
  const cut = Math.round(splitTick);
  if (cut <= cs + 60 || cut >= ce - 60) {
    showBanner('Place playhead or Split tool inside the clip to slice it.');
    return;
  }
  pushUndoSnapshot();
  const leftLen = cut - cs;
  const rightLen = ce - cut;
  const newClipId = `c-sp-${Date.now().toString(36).slice(-5)}`;

  await enqueueEdit(() =>
    applyProjectEdits('split', () => {
      const latest = clips.find((c) => c.id === clip.id);
      if (!latest) return [];
      const edits = [];
      const leftRec = { ...latest, length_ticks: leftLen, fade_out_ticks: 0 };
      const origOff = Number(latest.offset_ticks) || 0;
      const loopLen = Number(latest.loop_length_ticks) || 0;
      const newOff = latest.loop_enabled && loopLen > 0
        ? (origOff + leftLen) % loopLen
        : origOff + leftLen;
      const rightRec = {
        ...latest,
        id: newClipId,
        name: `${latest.name || 'Region'} B`,
        start_tick: cut,
        length_ticks: rightLen,
        offset_ticks: latest.audio_ref_id ? newOff : 0,
        fade_in_ticks: 0,
      };
      edits.push({ op: 'put', section: 'clips', id: latest.id, record: JSON.stringify(leftRec) });
      edits.push({ op: 'put', section: 'clips', id: newClipId, record: JSON.stringify(rightRec) });

      // If MIDI clip, redistribute notes across left & right clips!
      if (!latest.audio_ref_id) {
        const cNotes = notes.filter((n) => n.clip_id === latest.id);
        for (const n of cNotes) {
          const ns = Number(n.start_tick) || 0;
          const nl = Number(n.length_ticks) || STEP_TICKS;
          if (ns >= leftLen) {
            edits.push({
              op: 'put',
              section: 'notes',
              id: n.id,
              record: JSON.stringify({ ...n, clip_id: newClipId, start_tick: ns - leftLen }),
            });
          } else if (ns + nl > leftLen) {
            edits.push({
              op: 'put',
              section: 'notes',
              id: n.id,
              record: JSON.stringify({ ...n, length_ticks: Math.max(60, leftLen - ns) }),
            });
          }
        }
      }
      return edits;
    }),
  );
  selectedClipId = newClipId;
  syncArrangementView();
  showBanner(`Split "${clip.name || clip.id}" at ${formatBarBeatTick(cut)}.`);
}

async function duplicateSelectedClip() {
  const clip = clips.find((c) => c.id === selectedClipId);
  if (!currentProject || !clip) {
    showBanner('Click a clip on the timeline first to duplicate it.');
    return;
  }
  pushUndoSnapshot();
  const newId = `c-dup-${Date.now().toString(36).slice(-5)}`;
  const nextStart = (Number(clip.start_tick) || 0) + (Number(clip.length_ticks) || TICKS_PER_BAR);
  await enqueueEdit(() =>
    applyProjectEdits('dup', () => {
      const latest = clips.find((c) => c.id === clip.id);
      if (!latest) return [];
      const edits = [
        { op: 'put', section: 'clips', id: newId, record: JSON.stringify({ ...latest, id: newId, start_tick: nextStart }) },
      ];
      if (!latest.audio_ref_id) {
        notes
          .filter((n) => n.clip_id === latest.id)
          .slice(0, 180)
          .forEach((n, idx) => {
            const nid = `n-dup-${newId}-${idx}`;
            edits.push({ op: 'put', section: 'notes', id: nid, record: JSON.stringify({ ...n, id: nid, clip_id: newId }) });
          });
      }
      return edits;
    }),
  );
  selectedClipId = newId;
  syncArrangementView();
}

async function deleteSelectedClip() {
  const clip = clips.find((c) => c.id === selectedClipId);
  if (!currentProject || !clip) {
    showBanner('Select a clip first to delete it.');
    return;
  }
  pushUndoSnapshot();
  await enqueueEdit(() =>
    applyProjectEdits('delcl', () => {
      const edits = notes
        .filter((n) => n.clip_id === clip.id)
        .slice(0, 195)
        .map((n) => ({ op: 'delete', section: 'notes', id: n.id }));
      edits.push({ op: 'delete', section: 'clips', id: clip.id });
      return edits;
    }),
  );
  selectedClipId = null;
  syncArrangementView();
}

async function addMarkerFlag(tick, kind = 'section') {
  if (!currentProject) return;
  const count = markers.filter((m) => (m.kind === 'chord') === (kind === 'chord')).length + 1;
  const defaultName = kind === 'chord' ? 'Fm9' : `Section ${count}`;
  const entered = window.prompt(kind === 'chord' ? 'Chord symbol (e.g. Fm9, DbMaj7, Eb6):' : 'Section marker name:', defaultName);
  if (!entered || !entered.trim()) return;
  pushUndoSnapshot();
  const mid = `m-${Date.now().toString(36).slice(-5)}`;
  const palette = ['#f59e0b', '#22d3ee', '#a855f7', '#10b981', '#f43f5e', '#38bdf8'];
  const rec = {
    id: mid,
    tick: Math.max(0, Math.round(tick)),
    name: entered.trim().slice(0, 64),
    kind: kind === 'chord' ? 'chord' : 'section',
    color: kind === 'chord' ? '#a3e635' : palette[(count - 1) % palette.length],
  };
  await enqueueEdit(() =>
    applyProjectEdits('mark', () => [{ op: 'put', section: 'markers', id: mid, record: JSON.stringify(rec) }]),
  );
}

// ============================================================================
// Local Audio File Import (WAV / MP3 / OGG / FLAC -> PCM16 Stereo -> Backend)
// ============================================================================
function encodeStereoWavPcm16(audioBuffer) {
  const sr = audioBuffer.sampleRate;
  const n = audioBuffer.length;
  const ch0 = audioBuffer.getChannelData(0);
  const ch1 = audioBuffer.numberOfChannels > 1 ? audioBuffer.getChannelData(1) : ch0;
  const dataBytes = n * 4;
  const buf = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(buf);
  const writeStr = (off, s) => { for (let i = 0; i < s.length; i += 1) view.setUint8(off + i, s.charCodeAt(i)); };
  writeStr(0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  writeStr(8, 'WAVE');
  writeStr(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 2, true); // stereo
  view.setUint32(24, sr, true);
  view.setUint32(28, sr * 4, true);
  view.setUint16(32, 4, true);
  view.setUint16(34, 16, true);
  writeStr(36, 'data');
  view.setUint32(40, dataBytes, true);
  let pos = 44;
  for (let i = 0; i < n; i += 1) {
    const l = Math.max(-1, Math.min(1, ch0[i]));
    const r = Math.max(-1, Math.min(1, ch1[i]));
    view.setInt16(pos, Math.round(l * 32767), true);
    view.setInt16(pos + 2, Math.round(r * 32767), true);
    pos += 4;
  }
  return new Uint8Array(buf);
}

function bytesToBase64(bytes) {
  let bin = '';
  const step = 8192;
  for (let i = 0; i < bytes.length; i += step) {
    bin += String.fromCharCode(...bytes.subarray(i, Math.min(bytes.length, i + step)));
  }
  return btoa(bin);
}

async function importLocalAudioFile(file) {
  if (!currentProject || !file) return;
  showBanner(`Decoding "${file.name}"…`);
  try {
    const ctx = engine.ensureCtx();
    const rawBuf = await file.arrayBuffer();
    const decoded = await ctx.decodeAudioData(rawBuf.slice(0));
    const wavBytes = encodeStereoWavPcm16(decoded);
    const uploadId = `up-${Date.now().toString(36)}`;
    const CHUNK = 21000; // safe base64 chunk size (< 30 KB JSON)
    let off = 0;
    let rev = currentProject.revision;
    let res = null;
    while (off < wavBytes.length) {
      const end = Math.min(wavBytes.length, off + CHUNK);
      const done = end >= wavBytes.length;
      const pct = Math.round((end / wavBytes.length) * 100);
      showBanner(`Uploading "${file.name}" (${pct}%)…`);
      const payload = {
        project_id: currentProject.id,
        expected_revision: rev,
        request_id: reqId('aup'),
        upload_id: uploadId,
        name: file.name.replace(/\.[^.]+$/, '').slice(0, 64),
        offset: off,
        base64: bytesToBase64(wavBytes.subarray(off, end)),
        done,
        start_tick: Math.max(0, Math.round(arrangement.cursorTick || 0)),
      };
      if (selectedTrackId) payload.track_id = selectedTrackId;
      res = await api('audio_import_chunk', payload);
      off = res.next_offset;
      if (Number.isFinite(res.revision)) rev = res.revision;
    }
    await loadProject(currentProject.id);
    showBanner(`Imported "${file.name}" (${res?.duration_s || '?'}s) onto timeline!`);
  } catch (err) {
    showBanner(`Audio import failed: ${err.message}`, true);
  }
}

// ============================================================================
// Live MIDI Keyboard / Piano Recording (R-armed + ● Rec)
// ============================================================================
async function flushRecordedMidiNotes() {
  if (!recordedNotesBuffer.length || !currentProject) return;
  const captured = recordedNotesBuffer.slice();
  recordedNotesBuffer = [];
  const byTrack = new Map();
  for (const ev of captured) {
    if (!byTrack.has(ev.trackId)) byTrack.set(ev.trackId, []);
    byTrack.get(ev.trackId).push(ev);
  }
  pushUndoSnapshot();
  await enqueueEdit(() =>
    applyProjectEdits('rec', () => {
      const edits = [];
      for (const [tid, list] of byTrack) {
        const { clip, extraEdit } = ensureClipForTrack(tid);
        const maxEnd = list.reduce((m, e) => Math.max(m, e.tick + e.lengthTicks), clip.length_ticks || 3840);
        if (extraEdit || maxEnd > (clip.length_ticks || 0)) {
          edits.push({ op: 'put', section: 'clips', id: clip.id, record: JSON.stringify({ ...clip, length_ticks: maxEnd }) });
        }
        list.forEach((ev, idx) => {
          const nid = `n-rec-${Date.now().toString(36).slice(-4)}-${idx}`;
          edits.push({
            op: 'put',
            section: 'notes',
            id: nid,
            record: JSON.stringify({
              id: nid,
              clip_id: clip.id,
              pitch: ev.pitch,
              start_tick: Math.max(0, ev.tick - (clip.start_tick || 0)),
              length_ticks: ev.lengthTicks,
              velocity: ev.velocity,
            }),
          });
        });
      }
      return edits;
    }),
  );
  showBanner(`Recorded ${captured.length} quantized MIDI note${captured.length === 1 ? '' : 's'}!`);
}

function triggerLiveMidiPitch(pitch, velocity = 104) {
  const armedId = armedTrackIds.size > 0
    ? [...armedTrackIds][0]
    : (monitorTrackIds.size > 0 ? [...monitorTrackIds][0] : selectedTrackId);
  const tr = tracks.find((t) => t.id === armedId);
  if (!tr) return;
  engine.playNote(tr.voice || 'synth', pitch, 0.34, velocity, tr.gain ?? 0.8, tr.id);
  if ($('lcd-sr')) $('lcd-sr').textContent = engine.getSampleRateKhz();
  if (dockOpen && dockTab === 'roll') pianoRoll.flashPitches([{ pitch }]);
  if (recording && engine.playing && armedTrackIds.has(tr.id)) {
    const rawTick = Math.max(0, engine.getFractionalStep() * STEP_TICKS);
    const grid = Math.max(120, arrangement.gridTicks || 240);
    const snappedTick = Math.round(rawTick / grid) * grid;
    recordedNotesBuffer.push({
      trackId: tr.id,
      pitch,
      tick: snappedTick,
      lengthTicks: Math.max(STEP_TICKS, grid),
      velocity,
    });
  }
}

// ============================================================================
// Piano Roll & Transport Engine Wiring
// ============================================================================
const pianoRoll = new ProPianoRoll({
  rulerCanvas: $('roll-ruler-canvas'),
  rulerScroll: $('roll-ruler-scroll'),
  bodyScroll: $('roll-body-scroll'),
  keysCanvas: $('piano-keys-canvas'),
  gridCanvas: $('piano-roll'),
  velocityCanvas: $('velocity-canvas'),
  velocityScroll: $('velocity-scroll'),
  statusReadoutEl: $('roll-status-readout'),
  onAuditionPitch: (pitch) => triggerLiveMidiPitch(pitch, 104),
  onSeekStep: (step) => {
    const tick = Math.round(step * STEP_TICKS);
    arrangement.cursorTick = tick;
    updateOledCounter(tick);
    if (engine.playing) {
      startTransport(step).catch((err) => showBanner(err.message || 'Playback failed', true));
    } else {
      pianoRoll.setPlayhead(step);
      arrangement.draw();
    }
  },
  onToggleNote: (pitch, step, existing) => toggleCell(pitch, step, existing),
  onResizeNote: (note, newLengthTicks) => resizeNote(note, newLengthTicks),
  onChangeVelocity: (note, newVelocity) => changeNoteVelocity(note, newVelocity),
});

function renderRoll() {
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
    if ($('lcd-sr')) $('lcd-sr').textContent = engine.getSampleRateKhz();
  }
  pushUndoSnapshot();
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
  pushUndoSnapshot();
  return enqueueEdit(() =>
    applyProjectEdits('nlen', () => {
      const latest = notes.find((n) => n.id === note.id);
      if (!latest) return [];
      return [{ op: 'put', section: 'notes', id: latest.id, record: JSON.stringify({ ...latest, length_ticks: Math.max(STEP_TICKS, newLengthTicks) }) }];
    }),
  );
}

async function changeNoteVelocity(note, newVelocity) {
  if (!currentProject || !note) return;
  pushUndoSnapshot();
  return enqueueEdit(() =>
    applyProjectEdits('nvel', () => {
      const latest = notes.find((n) => n.id === note.id);
      if (!latest) return [];
      return [{ op: 'put', section: 'notes', id: latest.id, record: JSON.stringify({ ...latest, velocity: Math.max(1, Math.min(127, Math.round(newVelocity))) }) }];
    }),
  );
}

function scheduleForStep(step) {
  return midiStepBuckets.get(step) || [];
}

async function startTransport(startStep = null) {
  if (!currentProject) return;
  engine.ensureCtx();
  const resolvedStartStep = startStep !== null
    ? Math.max(0, Number(startStep) || 0)
    : (currentSelection && currentSelection.endTick > currentSelection.startTick
      ? currentSelection.startTick / STEP_TICKS
      : (arrangement.cursorTick || 0) / STEP_TICKS);

  const targetPid = currentProject.id;
  const myGen = ++transportGen;
  engine.stop();

  const hasAudioClips = clips.some((c) => !c.muted && Boolean(c.audio_ref_id));
  if (hasAudioClips) {
    const startTick = resolvedStartStep * STEP_TICKS;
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
      startStep: resolvedStartStep,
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
    const remaining = [...allNeeded].filter((id) => !engine.audioBuffers.has(id));
    if (remaining.length > 0) {
      preloadProjectAudioBuffers(targetPid, null, {
        refIds: remaining,
        startStep: resolvedStartStep,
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
  if (loopRegion && loopRegion.endTick > loopRegion.startTick) {
    engine.setLoopRegion(loopRegion.startTick / STEP_TICKS, loopRegion.endTick / STEP_TICKS);
  } else {
    engine.setLoopRegion(0, 0);
  }

  engine.onStep = (step, events) => {
    if (step < 0) {
      $('btn-play')?.classList.remove('playing');
      arrangement.setPlayhead(-1);
      if (dockOpen && dockTab === 'roll') pianoRoll.setPlayhead(-1);
      return;
    }
    updateOledCounter(step * STEP_TICKS);
    if (dockOpen && dockTab === 'roll') {
      const activeEvents = events.filter((ev) => ev.trackId === selectedTrackId);
      if (activeEvents.length) pianoRoll.flashPitches(activeEvents);
    }
  };

  engine.start(scheduleForStep, resolvedStartStep, () => ({ clips, tracks }));
  $('btn-play')?.classList.add('playing');
  if ($('lcd-sr')) $('lcd-sr').textContent = engine.getSampleRateKhz();
}

function stopTransport() {
  transportGen += 1;
  engine.stop();
  $('btn-play')?.classList.remove('playing');
  if (recording) {
    recording = false;
    $('btn-record')?.classList.remove('recording');
    flushRecordedMidiNotes().catch((err) => showBanner(err.message, true));
  }
  arrangement.setPlayhead(-1);
  if (dockOpen && dockTab === 'roll') pianoRoll.setPlayhead(-1);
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
    top.className = 'row row-between';
    const name = document.createElement('strong');
    name.textContent = p.name;
    const badge = document.createElement('span');
    badge.className = 'pill';
    badge.textContent = `${p.license} · ${p.status}`;
    top.append(name, badge);
    const sum = document.createElement('div');
    sum.className = 'engine-meta';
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

// ============================================================================
// Pro Tools Arrangement Timeline Instance
// ============================================================================
const arrangement = new ArrangementTimeline($('arrange-canvas'), $('arrange-scroll'), {
  onSeekTick: (tick) => {
    updateOledCounter(tick);
    if (engine.playing) {
      startTransport(tick / STEP_TICKS).catch((err) => showBanner(err.message, true));
    }
  },
  onSeekBar: (bar) => startTransport(bar * 16).catch((err) => showBanner(err.message, true)),
  onSelectTrack: (trackId) => {
    selectedTrackId = trackId;
    renderTracks();
    syncArrangementView();
    if (dockOpen && dockTab === 'roll') {
      renderRoll();
      pianoRoll.scrollToCenterNotes();
    } else if (dockOpen && dockTab === 'fx') {
      renderVisualFxDock();
    }
  },
  onSelectClip: (clip) => {
    selectedClipId = clip?.id || null;
    updateClipInspectorBar();
  },
  onOpenMidiClip: (clip) => {
    selectedTrackId = clip.track_id;
    selectedClipId = clip.id;
    renderTracks();
    syncArrangementView();
    setDock(true, 'roll');
  },
  onMutateClip: (clip, patch) => mutateClip(clip, patch),
  onSplitClip: (clip, splitTick) => splitClipAtTick(clip, splitTick),
  onSelectionChange: (sel) => updateSelectionOled(sel),
  onLoopChange: (region) => {
    loopRegion = region;
    if (region && region.endTick > region.startTick) {
      engine.setLoopRegion(region.startTick / STEP_TICKS, region.endTick / STEP_TICKS);
      engine.loop = true;
      $('btn-loop')?.classList.add('loop-on');
      showBanner(`Loop region set: ${formatBarBeatTick(region.startTick)} → ${formatBarBeatTick(region.endTick)}`);
    } else {
      engine.setLoopRegion(0, 0);
    }
  },
  onAddMarker: ({ tick, kind }) => addMarkerFlag(tick, kind),
  onScrollVertical: (top) => {
    const list = $('tracks-list');
    if (list) list.scrollTop = top;
  },
  getPeaks: (audioRefId, bins) => engine.getWaveformPeaks(audioRefId, bins),
  onEditAutomation: async ({ trackId, param, tick, value, remove }) => {
    if (!currentProject) return;
    const targetPid = currentProject.id;
    await enqueueEdit(async () => {
      if (!currentProject || currentProject.id !== targetPid) return;
      const existing = automation.find((a) => a.track_id === trackId && a.param === param);
      let pts = existing ? existing.points.map((p) => ({ ...p })) : [];
      if (remove) {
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

function setEditModeUI(mode) {
  const isSlip = mode === 'slip';
  arrangement.setEditMode(isSlip ? 'slip' : 'grid');
  $('btn-mode-grid')?.classList.toggle('active', !isSlip);
  $('btn-mode-slip')?.classList.toggle('active', isSlip);
}

function setToolUI(tool) {
  arrangement.setTool(tool);
  document.querySelectorAll('.pt-tool-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tool === tool);
  });
}

function wireEvents() {
  $('project-select').addEventListener('change', (event) =>
    loadProject(event.target.value).catch((err) => showBanner(err.message, true)));

  // Mouse wheel over Track Headers forwards directly into timeline scroll (1:1 lockstep!)
  $('tracks-list')?.addEventListener('wheel', (e) => {
    const sc = $('arrange-scroll');
    if (!sc) return;
    sc.scrollTop += e.deltaY;
    e.preventDefault();
  }, { passive: false });

  // Edit Mode & Tool Strip
  $('btn-mode-grid')?.addEventListener('click', () => setEditModeUI('grid'));
  $('btn-mode-slip')?.addEventListener('click', () => setEditModeUI('slip'));
  document.querySelectorAll('.pt-tool-btn').forEach((btn) => {
    btn.addEventListener('click', () => setToolUI(btn.dataset.tool));
  });
  $('grid-select')?.addEventListener('change', (e) => arrangement.setGridTicks(Number(e.target.value)));

  // Marker & Chord Flags in Ruler Legends
  $('btn-add-marker-flag')?.addEventListener('click', () => addMarkerFlag(arrangement.cursorTick || 0, 'section'));
  $('btn-add-chord-flag')?.addEventListener('click', () => addMarkerFlag(arrangement.cursorTick || 0, 'chord'));

  // Edit History & Clip Action Toolbar
  $('btn-undo')?.addEventListener('click', async () => {
    const prev = undoStack.pop();
    if (!prev) return;
    redoStack.push(cloneSnapshot());
    syncUndoButtons();
    await applySnapshot(prev, 'undo');
    showBanner('Undid last edit.');
  });
  $('btn-redo')?.addEventListener('click', async () => {
    const next = redoStack.pop();
    if (!next) return;
    undoStack.push(cloneSnapshot());
    syncUndoButtons();
    await applySnapshot(next, 'redo');
    showBanner('Redid edit.');
  });
  $('btn-split-now')?.addEventListener('click', () => {
    const clip = clips.find((c) => c.id === selectedClipId)
      || clips.find((c) => c.track_id === selectedTrackId && arrangement.cursorTick > (c.start_tick || 0) && arrangement.cursorTick < (c.start_tick || 0) + (c.length_ticks || 0));
    if (!clip) {
      showBanner('Select a clip and position the playhead inside it to split.');
      return;
    }
    const cut = arrangement.cursorTick > (clip.start_tick || 0) + 60 && arrangement.cursorTick < (clip.start_tick || 0) + (clip.length_ticks || 0) - 60
      ? arrangement.cursorTick
      : Math.round((clip.start_tick || 0) + (clip.length_ticks || TICKS_PER_BAR) * 0.5);
    splitClipAtTick(clip, cut);
  });
  $('btn-dup-clip')?.addEventListener('click', () => duplicateSelectedClip());
  $('btn-del-clip')?.addEventListener('click', () => deleteSelectedClip());

  $('btn-clip-loop')?.addEventListener('click', () => {
    const clip = clips.find((c) => c.id === selectedClipId);
    if (clip) mutateClip(clip, { loop_enabled: !clip.loop_enabled });
  });
  $('btn-clip-rev')?.addEventListener('click', () => {
    const clip = clips.find((c) => c.id === selectedClipId);
    if (clip && clip.audio_ref_id) mutateClip(clip, { reverse: !clip.reverse });
  });

  // 1-Click 3-Stem Split on Selected Audio Clip
  $('btn-stem-split-sel')?.addEventListener('click', async () => {
    if (!currentProject) return;
    const clip = clips.find((c) => c.id === selectedClipId && c.audio_ref_id)
      || clips.find((c) => c.track_id === selectedTrackId && c.audio_ref_id)
      || clips.find((c) => c.audio_ref_id);
    if (!clip) {
      showBanner('Select an audio clip first to run 3-Stem Split.', true);
      return;
    }
    $('btn-stem-split-sel').disabled = true;
    showBanner(`Splitting "${clip.name || clip.audio_ref_id}" into 3 exact stems (Sub & Kick, Drums & Perc, Harmonic)…`);
    try {
      const res = await api('stem_split', {
        project_id: currentProject.id,
        audio_ref_id: clip.audio_ref_id,
        start_tick: clip.start_tick || 0,
        place_on_tracks: true,
      }, { timeoutMs: 300000 });
      await loadProject(currentProject.id);
      showBanner(`Split "${res.source_name || clip.name}" into ${res.stems.length} exact additive stems (Sub & Kick, Drums & Perc, Harmonic).`);
    } catch (err) {
      showBanner(`Stem split failed: ${err.message}`, true);
    } finally {
      $('btn-stem-split-sel').disabled = false;
    }
  });

  // Local Audio File Import
  $('btn-import-audio')?.addEventListener('click', () => $('audio-file-input')?.click());
  $('audio-file-input')?.addEventListener('change', (e) => {
    const file = e.target.files?.[0];
    if (file) importLocalAudioFile(file);
    e.target.value = '';
  });

  // Bottom Studio Dock Tabs & Collapse Toggle
  for (const t of ['mix', 'roll', 'fx', 'ai']) {
    $('dock-tab-' + t)?.addEventListener('click', () => {
      if (dockOpen && dockTab === t) setDock(false);
      else setDock(true, t);
    });
  }
  $('btn-dock-toggle')?.addEventListener('click', () => setDock(!dockOpen));

  // Dock Panel 3: Quick + Add Insert
  $('btn-quick-add-fx')?.addEventListener('click', async () => {
    const activeTrack = tracks.find((t) => t.id === selectedTrackId);
    if (!currentProject || !activeTrack) return;
    const type = $('quick-add-fx-type')?.value || 'eq3';
    const chain = Array.isArray(activeTrack.fx_chain)
      ? activeTrack.fx_chain.map((fx) => ({ ...fx, params: { ...(fx.params || {}) } }))
      : [];
    if (chain.length >= 6) {
      showBanner('Track already has maximum 6 inserts.', true);
      return;
    }
    pushUndoSnapshot();
    chain.push({ type, params: defaultParamsFor(type), enabled: true });
    await enqueueEdit(async () => {
      try {
        await api('fx_chain_set', {
          project_id: currentProject.id,
          track_id: activeTrack.id,
          expected_revision: currentProject.revision,
          chain,
        });
        await loadProject(currentProject.id);
        renderVisualFxDock();
      } catch (err) {
        showBanner(err.message, true);
      }
    });
  });

  // Dock Panel 4: AI Producer (ACE-Step 1.5 Generate & Auto 3-Stem Split!)
  $('btn-dock-ai-gen')?.addEventListener('click', async () => {
    if (!currentProject) return;
    const out = $('dock-ai-out');
    const prompt = ($('dock-ai-prompt')?.value || '').trim();
    if (!prompt) {
      if (out) out.textContent = 'Enter a musical prompt first.';
      return;
    }
    const dur = Number($('dock-ai-dur')?.value) || 30;
    const autoSplit = Boolean($('dock-ai-autosplit')?.checked);
    $('btn-dock-ai-gen').disabled = true;
    if (out) out.textContent = `Generating ${dur}s studio track with local ACE-Step 1.5 GPU…`;
    try {
      const r = await api('ace_flash_render', {
        project_id: currentProject.id,
        prompt,
        lyrics: '[Instrumental]',
        duration_seconds: dur,
        bpm: currentProject.bpm || 128,
      }, { timeoutMs: 600000 });
      labs.setLastWav(r.relative_path);
      if (autoSplit && r.audio_ref_id) {
        if (out) out.textContent = `Generated ${r.duration_s}s master — auto-splitting into 3 colored stems…`;
        const spRes = await api('stem_split', {
          project_id: currentProject.id,
          audio_ref_id: r.audio_ref_id,
          start_tick: arrangement.cursorTick || 0,
          place_on_tracks: true,
        }, { timeoutMs: 300000 });
        await loadProject(currentProject.id);
        if (out) out.textContent = `Generated ${r.duration_s}s (${r.source}) & auto-split into ${spRes.stems.length} stem tracks!`;
      } else {
        await loadProject(currentProject.id);
        if (out) out.textContent = `Placed ${r.duration_s}s clip on track ${r.track_id} (${r.source}).`;
      }
    } catch (err) {
      if (out) out.textContent = err.message;
    } finally {
      $('btn-dock-ai-gen').disabled = false;
    }
  });

  // Dock Panel 4: Instant Special Sound Drop (20 Studio Presets)
  $('btn-dock-sound-drop')?.addEventListener('click', async () => {
    if (!currentProject) return;
    const out = $('dock-sound-out');
    const preset = $('dock-sound-preset')?.value || 'techno_kick_4x4';
    const bars = Number($('dock-sound-bars')?.value) || 2;
    $('btn-dock-sound-drop').disabled = true;
    if (out) out.textContent = `Synthesizing ${preset} (${bars} bars @ ${currentProject.bpm} BPM)…`;
    try {
      const noWrap = ['noise_riser', 'sub_impact', 'metallic_bell_hit', 'reverse_cymbal_swell', 'tape_stop_downer'].includes(preset);
      const dropPayload = {
        project_id: currentProject.id,
        synth_preset: preset,
        bpm: currentProject.bpm,
        target_bars: bars,
        seamless_loop_ms: noWrap ? 0 : 12,
        normalize_peak_db: -1.5,
      };
      if (selectedTrackId) dropPayload.place_on_track_id = selectedTrackId;
      const r = await api('sample_prep', dropPayload);
      await loadProject(currentProject.id);
      if (out) out.textContent = `Dropped ${r.name} [${r.role}] (${r.bars}b, ${r.duration_s}s) onto track!`;
    } catch (err) {
      if (out) out.textContent = err.message;
    } finally {
      $('btn-dock-sound-drop').disabled = false;
    }
  });

  // Drawers mutual exclusivity
  for (const drawer of ['sfx', 'fx', 'arrangement', 'studio-tools', 'engines', 'packs', 'ai']) {
    $('btn-' + drawer)?.addEventListener('click', () => {
      for (const other of ['sfx', 'fx', 'arrangement', 'studio-tools', 'engines', 'packs', 'ai']) {
        if (drawer !== other && $('drawer-' + other)) $('drawer-' + other).hidden = true;
      }
      if (drawer === 'arrangement') $('drawer-arrangement').hidden = false;
    });
  }
  $('close-arrangement')?.addEventListener('click', () => { $('drawer-arrangement').hidden = true; });
  $('arrange-auto-param')?.addEventListener('change', (e) => {
    arrangement.setParam(e.target.value);
    if (selectedTrackId) {
      trackViews.set(selectedTrackId, e.target.value);
      renderTracks();
    }
  });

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
    if ($('lcd-key')) $('lcd-key').textContent = `${root} ${scale.slice(0, 3).toUpperCase()}`;
    arrangement.fitWidth();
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
        ['techno_kick_4x4', 2], ['sub_rumble', 2], ['minimal_hats', 2],
        ['industrial_perc', 2], ['phrygian_stab', 4], ['acid_ostinato', 2],
        ['dark_drone', 4], ['noise_riser', 4], ['sub_impact', 2],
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

  $('btn-open-fx-inline')?.addEventListener('click', () => $('btn-fx').click());

  $('btn-new-proj')?.addEventListener('click', async () => {
    try {
      const name = `Session ${projects.length + 1}`;
      const c = await api('project_create', { name, bpm: 128 });
      await refreshProjects(c.project_id);
      await seedDefaultTrackIfEmpty();
    } catch (err) {
      showBanner(err.message, true);
    }
  });

  $('bpm-input')?.addEventListener('change', async () => {
    const bpm = Math.max(20, Math.min(320, Math.round(Number($('bpm-input').value) || 128)));
    engine.setBpm(bpm);
    $('bpm-input').value = String(bpm);
    await enqueueEdit(() =>
      applyProjectEdits('bpm', () => [
        { op: 'put', section: 'meta', id: currentProject.id, record: JSON.stringify({ name: currentProject.name, bpm }) },
      ]),
    );
  });

  // Transport Buttons
  $('btn-rtz')?.addEventListener('click', () => {
    arrangement.cursorTick = 0;
    arrangement.setSelection(null);
    updateOledCounter(0);
    if (engine.playing) {
      startTransport(0).catch((err) => showBanner(err.message, true));
    } else {
      arrangement.draw();
    }
  });

  $('btn-play')?.addEventListener('click', () => {
    if (engine.playing) stopTransport();
    else startTransport().catch((err) => showBanner(err.message || 'Playback failed', true));
  });

  $('btn-stop')?.addEventListener('click', () => stopTransport());

  $('btn-record')?.addEventListener('click', async () => {
    if (recording) {
      stopTransport();
      return;
    }
    if (!currentProject) return;
    if (armedTrackIds.size === 0) {
      const midiTr = tracks.find((t) => t.id === selectedTrackId && t.kind !== 'audio')
        || tracks.find((t) => t.kind !== 'audio');
      if (midiTr) {
        armedTrackIds.add(midiTr.id);
        selectedTrackId = midiTr.id;
        renderTracks();
      } else {
        showBanner('Click + Track to add a MIDI track, or arm a track (R) for live MIDI recording.', true);
        return;
      }
    }
    recordedNotesBuffer = [];
    recording = true;
    $('btn-record')?.classList.add('recording');
    if (!engine.metronome) {
      engine.metronome = true;
      $('btn-metro')?.classList.add('toggle-on');
      if ($('metro-label')) $('metro-label').textContent = 'Click ON';
    }
    showBanner('Recording MIDI live — play computer keys A–K or Piano Roll keys, press Space/Stop to commit!');
    startTransport().catch((err) => showBanner(err.message, true));
  });

  $('btn-loop')?.addEventListener('click', () => {
    engine.loop = !engine.loop;
    $('btn-loop')?.classList.toggle('loop-on', engine.loop);
  });

  $('btn-metro')?.addEventListener('click', () => {
    engine.metronome = !engine.metronome;
    $('btn-metro')?.classList.toggle('toggle-on', engine.metronome);
    if ($('metro-label')) $('metro-label').textContent = engine.metronome ? 'Click ON' : 'Click';
  });

  $('btn-demo')?.addEventListener('click', () =>
    seedCyberPulseShowcase().catch((err) => showBanner(err.message, true)));

  $('master-gain')?.addEventListener('input', (e) => {
    const pct = Number(e.target.value);
    const gain = pct / 100;
    engine.setMasterGain(gain);
    if ($('master-pct')) $('master-pct').textContent = `${pct}%`;
    if ($('master-db')) $('master-db').textContent = gainToDbText(gain);
  });

  $('btn-ghost-toggle')?.addEventListener('click', () => {
    pianoRoll.showGhostNotes = !pianoRoll.showGhostNotes;
    $('btn-ghost-toggle').classList.toggle('active', pianoRoll.showGhostNotes);
    pianoRoll.draw();
  });

  $('btn-zoom-in')?.addEventListener('click', () => arrangement.setZoom(arrangement.barWidth + 10));
  $('btn-zoom-out')?.addEventListener('click', () => arrangement.setZoom(arrangement.barWidth - 10));
  $('btn-zoom-fit')?.addEventListener('click', () => arrangement.fitWidth());

  $('btn-add-track')?.addEventListener('click', async () => {
    pushUndoSnapshot();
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
          record: JSON.stringify({ id: cid, track_id: tid, start_tick: 0, length_ticks: 3840, name: 'MIDI Pattern' }),
        },
      ]),
    );
    selectedTrackId = tid;
    renderTracks();
    syncArrangementView();
  });

  $('btn-clear-track')?.addEventListener('click', async () => {
    pushUndoSnapshot();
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

  $('btn-export')?.addEventListener('click', async () => {
    if (!currentProject) return;
    try {
      const chunks = [];
      let off = 0;
      let expectedRev = null;
      while (true) {
        const r = await api('midi_export', { project_id: currentProject.id, offset: off });
        if (expectedRev === null) expectedRev = r.revision;
        else if (r.revision !== expectedRev) throw new Error('Project changed during MIDI export; retry export.');
        chunks.push(Uint8Array.from(atob(r.base64), (c) => c.charCodeAt(0)));
        if (r.done) break;
        if (!(r.next_offset > off)) throw new Error('MIDI export stalled at repeated offset.');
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

  $('btn-render')?.addEventListener('click', async () => {
    try {
      const r = await api('midi_render', { project_id: currentProject.id, engine: 'auto' });
      labs.setLastWav(r.relative_path);
      const label = r.engine === 'builtin' ? 'built-in stereo synth' : 'FluidSynth';
      showBanner(`Rendered WAV via ${label}: ${r.relative_path} (${r.bytes} bytes).`);
    } catch (err) {
      showBanner(err.message, true);
    }
  });

  $('btn-packs')?.addEventListener('click', openPacksDrawer);
  $('close-packs')?.addEventListener('click', () => { $('drawer-packs').hidden = true; });
  $('btn-ai')?.addEventListener('click', () => { $('drawer-ai').hidden = false; });
  $('close-ai')?.addEventListener('click', () => { $('drawer-ai').hidden = true; });

  $('btn-flash-plan')?.addEventListener('click', async () => {
    if (!currentProject) return;
    const eng = $('ai-engine').value;
    const backend = eng === 'ace-flash-studio' ? 'pytorch' : 'gguf';
    const description = $('ai-prompt').value.trim() || 'Dark driving Berlin minimal techno groove with punchy drums';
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

  $('btn-copy-brief')?.addEventListener('click', () => {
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
    showBanner('AI Track Brief ready (and copied to clipboard if permitted).');
  });

  // Global Pro Tools Keyboard Shortcuts + Live MIDI Keyboard (A-K when armed/monitored)
  window.addEventListener('keydown', (e) => {
    const tag = document.activeElement?.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;

    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
      e.preventDefault();
      if (e.shiftKey) $('btn-redo')?.click();
      else $('btn-undo')?.click();
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'y') {
      e.preventDefault();
      $('btn-redo')?.click();
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'd') {
      e.preventDefault();
      duplicateSelectedClip();
      return;
    }
    if (e.code === 'Space') {
      if (tag === 'BUTTON') return;
      e.preventDefault();
      if (engine.playing) stopTransport();
      else startTransport().catch((err) => showBanner(err.message || 'Playback failed', true));
      return;
    }
    if (e.code === 'Home') {
      e.preventDefault();
      $('btn-rtz')?.click();
      return;
    }
    if (e.code === 'Delete' || e.code === 'Backspace') {
      if (selectedClipId) {
        e.preventDefault();
        deleteSelectedClip();
      }
      return;
    }

    // Live MIDI Keyboard play when Recording or Input Monitor active (A-K)
    if (!e.repeat && !e.ctrlKey && !e.metaKey && !e.altKey && Object.hasOwn(KEY_MIDI_MAP, e.code)) {
      if (recording || armedTrackIds.size > 0 || monitorTrackIds.size > 0) {
        e.preventDefault();
        triggerLiveMidiPitch(KEY_MIDI_MAP[e.code], 102);
        return;
      }
    }

    // Single-key Pro Tools Edit Tools (when not typing or playing live keyboard)
    const toolKeys = { Digit1: 'smart', Digit2: 'selector', Digit3: 'grabber', Digit4: 'trim', Digit5: 'split', Digit6: 'pencil' };
    if (Object.hasOwn(toolKeys, e.code)) {
      setToolUI(toolKeys[e.code]);
      return;
    }
    if (e.code === 'KeyG' && !e.ctrlKey && !e.metaKey) {
      setEditModeUI(arrangement.editMode === 'grid' ? 'slip' : 'grid');
      return;
    }
    if (e.code === 'KeyS' && !e.ctrlKey && !e.metaKey) {
      $('btn-split-now')?.click();
    }
  });

  window.addEventListener('resize', () => {
    arrangement.draw();
    if (dockOpen && dockTab === 'roll') {
      pianoRoll._syncSizes();
      pianoRoll.draw();
    } else if (dockOpen && dockTab === 'fx') {
      drawVisualEqCurve();
    }
  });

  wireVisualEqCanvas();
}

// ============================================================================
// 60fps Hardware Visualization, Vertical Meters, Live GR & Smooth Playhead
// ============================================================================
function startVisualLoop() {
  const frame = (nowMs) => {
    scopeViz.render(engine, nowMs);

    for (const [tid, els] of trackMeterEls) {
      const st = trackMeterStates.get(tid);
      if (!st) continue;
      const sample = engine.getTrackMeter(tid);
      st.update(sample.l, sample.r);
      if (els.vertCanvas) drawVerticalStereoLedMeter(els.vertCanvas, st, 18);
      if (dockOpen && dockTab === 'mix' && els.mixCanvas) {
        drawVerticalStereoLedMeter(els.mixCanvas, st, 20);
      }
    }

    const mSample = engine.getMasterMeter();
    masterMeterState.update(mSample.l, mSample.r);
    drawStereoLedMeter($('master-vu'), masterMeterState, 24);

    if (dockOpen && dockTab === 'fx' && selectedTrackId && $('fx-gr-readout')) {
      const gr = engine.getTrackReductionDb(selectedTrackId);
      $('fx-gr-readout').textContent = `GR: ${gr.toFixed(1)} dB`;
    }

    if (engine.playing) {
      const fracStep = engine.getFractionalStep();
      arrangement.setPlayhead(fracStep);
      updateOledCounter(fracStep * STEP_TICKS);
      if (dockOpen && dockTab === 'roll') pianoRoll.setPlayhead(fracStep);
    } else if (dockOpen && dockTab === 'roll' && pianoRoll.activePitches.size > 0) {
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

  pushUndoSnapshot();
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

  if (progression?.root && progression?.scale && $('lcd-key')) {
    $('lcd-key').textContent = `${progression.root} ${progression.scale.slice(0, 3).toUpperCase()}`;
  }
  showBanner(`Inserted ${inserted} chord notes (${progression.root} ${progression.scale}) into active track.`);
  return inserted;
}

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
