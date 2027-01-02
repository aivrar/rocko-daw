import { connect } from './bridge.js';
import { DawAudioEngine } from './audio_engine.js';
import {
  ArrangementTimeline,
  TICKS_PER_BAR,
  AUTOMATION_META,
  formatBarBeatTick,
  formatTimecode,
  formatRulerTime,
  formatDurationCompact,
} from './arrangement.js';
import { FX_LABELS, EFFECTS, defaultParamsFor } from './fx_rack.js';
import { wireLabs, createPacksManager } from './labs.js';
import { ProPianoRoll, STEP_TICKS } from './piano_roll.js';
import {
  canvasSize,
  canvasSizeRevision,
  studioRule,
  drawEqSpectrumOverlay,
  MasterScopeVisualizer,
  LedMeterState,
  drawStereoLedMeter,
  drawVerticalStereoLedMeter,
} from './scope.js';
import { SHOWCASE_NAME, SHOWCASE_BPM, TRACK_PALETTE, buildShowcaseBatches } from './showcase.js';

const APP_ID = 'rocko-daw';
const VOICES = ['drums', 'bass', 'synth', 'arp', 'pad', 'piano'];
const MAX_UNDO = 100;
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
let packsManager = null;
let audioRecording = null;
let meterEditTick = 0;
let spotClip = null;
let instrumentTarget = null;
let midiAccess = null;
let midiInput = null;
let hardwareExpression = [];
let selectedTrackId = null;
let selectedClipId = null;
let transportTotalSteps = 64;
let rollTotalSteps = 64;
let transportGen = 0;
let pendingStartStep = null;
let monitorQuality = engine.getMonitorQuality?.() || 'preview';
let audioGeneration = 0;
let backgroundLoad = 0;
const paintedBuffers = new WeakSet();
let pendingScrubTick = null;
let metersChanged = true;
let liveUntil = 0;
let activeRenderJobId = null;
let renderCancelRequested = false;
let lastMix = null;
let downloading = false;
let markerDraft = null;
let selectedEq = null;
let midiStepBuckets = new Map();
let editChain = Promise.resolve();
let takePreview = null;
let planVersion = 0;
const clipAnalyses = new Map();

// Pro Tools Edit & Studio Dock State
const armedTrackIds = new Set();
const monitorTrackIds = new Set();
const trackViews = new Map(); // trackId -> 'waveform' | paramName
let recording = false;
let recordedNotesBuffer = [];
const heldNotes = new Map();
const heldPads = new Map();
let recordingFlush = null;
let dockOpen = false;
let dockTab = 'mix';
const dockTabs = ['mix', 'roll', 'fx', 'ai', 'pads'];
let loopRegion = null; // { startTick, endTick }
let currentSelection = null; // { startTick, endTick, trackIds }
let undoStack = [];
let redoStack = [];
let eqPreview = null;
let eqResponseCache = null;
const eqBins = new Uint8Array(512);
const eqFreqs = Float32Array.from({ length: 257 }, (_, i) => 20 * 1000 ** (i / 256));
let eqDragBand = null; // 'low' | 'mid' | 'high' | null

const trackMeterStates = new Map(); // trackId -> LedMeterState
const trackMeterEls = new Map(); // trackId -> { vertCanvas, mixCanvas }
const masterMeterState = new LedMeterState();

const $ = (id) => document.getElementById(id);
const scopeViz = new MasterScopeVisualizer($('master-scope'), $('scope-mode-tag'), {
  lufs: $('broadcast-lufs'), truePeak: $('broadcast-tp'), correlation: $('broadcast-correlation'),
  correlationText: $('correlation-value'), masterStrip: $('master-strip-meter'),
});

function isCurrent(pid) {
  const selection = $('project-select')?.value;
  return Boolean(pid && currentProject?.id === pid && (!selection || selection === pid));
}

async function reloadProject(pid) {
  if (!isCurrent(pid)) return false;
  await loadProject(pid);
  return isCurrent(pid);
}

function enqueueEdit(fn, targetPid = currentProject?.id) {
  const run = () => isCurrent(targetPid) ? fn(targetPid) : false;
  editChain = editChain.then(run, run);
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

function cloneSnapshot(includeProject = false) {
  // Project records are JSON. Detach nested pads, EQ bands, CC events and curves too.
  const snapshot = { tracks: tracks.map(tr => ({ ...tr, fx_chain: tr.fx_chain || [] })),
    clips, notes, markers, automation };
  if (includeProject) {
    const { name, bpm, tempo_map = [], meter_map = [], time_signature = null } = currentProject;
    // project_edit accepts these meta fields. Revisions and run provenance belong to the host.
    snapshot.meta = [{ id: 'timeline', name, bpm, tempo_map, meter_map, time_signature }];
    snapshot.audio_refs = audioRefs;
  }
  return JSON.parse(JSON.stringify(snapshot));
}

function clearHistory() {
  undoStack = [];
  redoStack = [];
  syncUndoButtons();
}

function captureUndo(includeProject = false) {
  const pid = currentProject.id;
  const history = undoStack;
  const snapshot = cloneSnapshot(includeProject);
  return () => {
    if (isCurrent(pid) && history === undoStack) pushUndoSnapshot(snapshot);
  };
}

function pushUndoSnapshot(snapshot) {
  undoStack.push(snapshot);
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
  const sectionsPutOrder = ['meta', 'audio_refs', 'tracks', 'clips', 'notes', 'markers', 'automation'];
  const sectionsDelOrder = ['notes', 'clips', 'markers', 'automation', 'tracks', 'audio_refs'];

  // Restore parents and reassign surviving notes before deleting their old
  // clips. The backend validates references at every batch boundary.
  for (const sec of sectionsPutOrder) {
    const curMap = new Map((curSnap[sec] || []).map((r) => [r.id, JSON.stringify(r)]));
    for (const r of (targetSnap[sec] || [])) {
      const encoded = JSON.stringify(r);
      if (curMap.get(r.id) !== encoded) {
        edits.push({ op: 'put', section: sec, id: r.id, record: encoded });
      }
    }
  }
  for (const sec of sectionsDelOrder) {
    const targetIds = new Set((targetSnap[sec] || []).map((r) => r.id));
    for (const r of (curSnap[sec] || [])) {
      if (!targetIds.has(r.id)) {
        edits.push({ op: 'delete', section: sec, id: r.id });
      }
    }
  }
  return edits;
}

async function applyBatches(label, edits, pid) {
  const history = undoStack;
  for (let i = 0; i < edits.length; i += 200) {
    const batch = edits.slice(i, i + 200);
    if (!await applyProjectEdits(label, () => history === undoStack ? batch : null, pid, { retryOnConflict: false })) return false;
    if (history !== undoStack) return false;
  }
  return isCurrent(pid);
}

function applySnapshot(label) {
  return enqueueEdit(async pid => {
    const from = label === 'undo' ? undoStack : redoStack;
    const to = label === 'undo' ? redoStack : undoStack;
    const target = from.at(-1);
    if (!target) return;
    const before = cloneSnapshot(Boolean(target.meta));
    if (!await applyBatches(label, buildDiffEdits(before, target), pid)) return;
    if (!isCurrent(pid) || from.at(-1) !== target) return;
    from.pop();
    to.push(before);
    syncUndoButtons();
    showBanner(label === 'undo' ? 'Undid last edit.' : 'Redid edit.');
  });
}

function queueProjectEdits(prefix, buildEdits) {
  return enqueueEdit(async pid => {
    const commit = captureUndo();
    const ok = await applyProjectEdits(prefix, buildEdits, pid);
    if (ok) commit();
    return ok;
  });
}

async function applyProjectEdits(prefix, buildEdits, expectedProjectId, { retryOnConflict = true } = {}) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    if (!isCurrent(expectedProjectId)) return false;
    try {
      const edits = buildEdits();
      if (!edits?.length) return true;
      await api('project_edit', {
        project_id: expectedProjectId,
        expected_revision: currentProject.revision,
        request_id: reqId(prefix),
        edits,
      });
      if (!isCurrent(expectedProjectId)) return false;
      return await reloadProject(expectedProjectId);
    } catch (err) {
      if (!isCurrent(expectedProjectId)) return false;
      if (!attempt && err.code === 'daw.revision_conflict') {
        try {
          if (!await reloadProject(expectedProjectId)) return false;
        } catch (reloadError) {
          if (isCurrent(expectedProjectId)) showBanner(reloadError.message, true);
          return false;
        }
        if (!retryOnConflict) {
          showBanner('Cannot replay history across a concurrent edit. Reloaded latest project state.', true);
          return false;
        }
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
  return engine.timeMap.tickToSeconds(Math.max(0, Number(tick) || 0));
}

function updateOledCounter(tick) {
  const t = Math.max(0, Math.round(Number(tick) || 0));
  const main = $('lcd-pos');
  const sub = $('lcd-sub');
  const position = formatBarBeatTick(t, engine.timeMap);
  const { numerator, denominator } = engine.timeMap.meterAtTick(t);
  const meter = $('timeline-meter');
  const signature = `${numerator}/${denominator}`;
  if (meter && meter.textContent !== signature) meter.textContent = signature;
  const time = formatTimecode(ticksToSeconds(t), true);
  if (main && main.textContent !== position) main.textContent = position;
  if (sub && sub.textContent !== time) sub.textContent = time;
}

function updateSelectionOled(sel) {
  currentSelection = sel;
  const s = sel ? sel.startTick : arrangement.cursorTick;
  const e = sel ? sel.endTick : arrangement.cursorTick;
  const len = Math.max(0, e - s);
  if ($('lcd-sel-start')) $('lcd-sel-start').textContent = formatBarBeatTick(s, engine.timeMap);
  if ($('lcd-sel-end')) $('lcd-sel-end').textContent = formatBarBeatTick(e, engine.timeMap);
  if ($('lcd-sel-len')) {
    const { ticksPerBar, ticksPerBeat } = engine.timeMap.meterAtTick(s);
    const bars = Math.floor(len / ticksPerBar);
    const rem = len % ticksPerBar;
    const beats = Math.floor(rem / ticksPerBeat);
    const sub = rem % ticksPerBeat;
    $('lcd-sel-len').textContent = `${String(bars).padStart(2, '0')}| ${beats}| ${String(sub).padStart(3, '0')}`;
  }
}

async function api(tool, args = {}, options = {}) {
  // Studio writes share the edit queue. Read the revision after any preceding
  // write has finished reloading. Critic evaluation remains read-only.
  if (tool === 'auto_produce' || (tool === 'master_action' && args.action === 'auto_master')
    || (tool === 'audio_elastic' && args.action === 'audio_to_midi')) {
    return enqueueEdit(async pid => {
      const commit = captureUndo(tool === 'auto_produce');
      try {
        const result = await invokeTool(tool, {
          ...args, expected_revision: currentProject.revision, request_id: reqId(args.action || tool),
        }, options);
        if (!isCurrent(pid)) return;
        commit();
        if (tool === 'audio_elastic') {
          selectedTrackId = result.track_id;
          selectedClipId = result.clip_id;
        }
        await reloadProject(pid);
        return result;
      } catch (err) {
        if (err.code === 'daw.revision_conflict') await reloadProject(pid);
        throw err;
      }
    }, args.project_id);
  }
  // The rack drawer submits the full chain, including an empty one on reset.
  if (tool === 'fx_chain_set' && args.track_id) {
    return enqueueEdit(async () => {
      const commit = captureUndo();
      const saved = await invokeTool(tool, args, options);
      commit();
      return saved;
    }, args.project_id);
  }
  const res = await invokeTool(tool, args, options);
  // Only successful external replacements invalidate snapshots. Analysis, audition,
  // plan previews and meters leave both histories intact.
  if (currentProject?.id === args.project_id && (
    (tool === 'audio_import_chunk' && args.done) ||
    (tool === 'sample_prep' && (res?.clip_id || args.place_on_track_id)) ||
    (tool === 'producer_session' && ['commit', 'generate_takes', 'promote_take'].includes(args.action)) ||
    (tool === 'fx_chain_set' && !args.track_id) ||
    ['stem_split', 'ace_flash_render', 'overtone_enhance', 'arrangement_apply'].includes(tool)
  )) clearHistory();
  return res;
}

async function invokeTool(tool, args, options = {}) {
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
  const listed = [];
  let offset = 0;
  do {
    const page = await api('project_list', { offset });
    listed.push(...(page.projects || []));
    offset = page.next_offset;
  } while (offset !== undefined);
  projects = listed;

  if (projects.length === 0) {
    const created = await api('project_create', { name: SHOWCASE_NAME, bpm: SHOWCASE_BPM });
    await refreshProjects(created.project_id);
    await seedCyberPulseShowcase(created.project_id);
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

function barsCovering(ticks, clock = engine.timeMap) {
  return Math.max(4, clock.barAtTick(Math.max(0, ticks - 1)) + 1);
}

function computeTotalSteps(clipList, noteList, forArrangement = false, clock = engine.timeMap) {
  let maxTick = 0;
  const clipMap = new Map();
  for (const c of clipList) {
    if (!c || c.muted || (!forArrangement && c.audio_ref_id)) continue;
    clipMap.set(c.id, c);
    const end = (forArrangement ? c.start_tick || 0 : 0) + (c.length_ticks || 0);
    if (end > maxTick) maxTick = end;
  }
  for (const n of noteList) {
    const clip = clipMap.get(n.clip_id);
    if (!clip) continue;
    if (clip.length_ticks > 0) continue;
    const end = (forArrangement ? clip.start_tick || 0 : 0) + (n.start_tick || 0) - (clip.offset_ticks || 0) + (n.length_ticks || STEP_TICKS);
    if (end > maxTick) maxTick = end;
  }
  if (forArrangement) {
    for (const tr of tracks.filter(isFrozenTrack)) {
      const ref = audioRefs.find(r => r.id === tr.frozen_audio_ref_id);
      maxTick = Math.max(maxTick, ref?.length_ticks || 0);
    }
  }
  const rawBars = barsCovering(maxTick, clock);
  const bars = forArrangement ? Math.min(20000, rawBars) : rawBars;
  return clock.barToTick(bars) / STEP_TICKS;
}

function rebuildMidiStepIndex() {
  midiStepBuckets = new Map();
  const trackMap = new Map(tracks.map((t) => [t.id, t]));
  const clipMap = new Map(clips.map((c) => [c.id, c]));
  const maxStep = Math.max(1, transportTotalSteps);
  const implicitPeriods = new Map();
  for (const n of notes) {
    const clip = clipMap.get(n.clip_id);
    if (!clip?.loop_enabled || clip.loop_length_ticks) continue;
    const end = (Number(n.start_tick) || 0) + (Number(n.length_ticks) || STEP_TICKS);
    // Match midi_io.inferred_loop_ticks: round up to whole bars in the clip's starting meter.
    const barTicks = engine.timeMap.meterAtTick(Number(clip.start_tick) || 0).ticksPerBar || TICKS_PER_BAR;
    const bars = Math.max(1, Math.ceil(end / barTicks));
    implicitPeriods.set(clip.id, Math.max(implicitPeriods.get(clip.id) || 0, bars * barTicks));
  }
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
    if (!clip || clip.muted || n.muted === true) continue;
    const tr = trackMap.get(clip.track_id);
    if (!tr || isFrozenTrack(tr)) continue; // mute and solo are applied by the live strip
    const cStart = Number(clip.start_tick) || 0;
    const cLen = Number(clip.length_ticks) || 0;
    const cEnd = cLen > 0 ? cStart + cLen : Infinity;
    let first = cStart + (Number(n.start_tick) || 0) - (clip.offset_ticks || 0);
    const nLen = Math.max(1, Number(n.length_ticks) || STEP_TICKS);
    const audioRefId = padRef(tr.id, n.pitch, tr);
    const baseEv = {
      // Probability is keyed to the source note, before trims and loop repeats.
      id: n.id,
      start_tick: n.start_tick,
      trackId: tr.id,
      voice: tr.voice || 'synth',
      samplerPad: tr.kind === 'sampler' || n.id?.startsWith('n-pad-') || (tr.voice === 'drums' && Boolean(audioRefId)),
      audioRefId,
      pitch: n.pitch,
      velocity: n.velocity || 90,
      probability: n.probability ?? 1,
      gain: tr.gain ?? 0.8,
    };
    const period = clip.loop_enabled && cLen > 0 ? Number(clip.loop_length_ticks) || implicitPeriods.get(clip.id) : 0;
    // Skip whole repeats before the trim, keeping any sustain that crosses it.
    if (period) first += Math.max(0, Math.floor((cStart - first - nLen) / period) + 1) * period;
    for (let tick = first; tick < cEnd && tick < maxStep * STEP_TICKS; tick += period) {
      const startTick = Math.max(cStart, tick);
      const lengthTicks = Math.min(cEnd, tick + nLen) - startTick;
      if (lengthTicks > 0) {
        pushStep(Math.floor(startTick / STEP_TICKS), { ...baseEv, startTick, lengthTicks });
      }
      if (!period) break;
    }
  }
}

// ============================================================================
// Bottom Collapsible Studio Dock Controller (Mix | Piano Roll | Visual EQ | AI)
// ============================================================================
function setDock(open, tab = null) {
  if (tab) dockTab = tab;
  dockOpen = Boolean(open);
  if (!dockOpen || dockTab !== 'fx') engine.releaseTrackFft();
  else if (!engine.ctx && (window.AudioContext || window.webkitAudioContext)) engine.ensureCtx();
  if (dockOpen && dockTab === 'pads') {
    if (!engine.ctx && (window.AudioContext || window.webkitAudioContext)) engine.ensureCtx();
    if (engine.ctx && selectedTrackId) engine.trackOutput(engine.ctx, selectedTrackId);
    renderPads();
  }
  const dockEl = $('studio-dock');
  if (!dockEl) return;
  dockEl.classList.toggle('collapsed', !dockOpen);
  const toggleBtn = $('btn-dock-toggle');
  if (toggleBtn) toggleBtn.textContent = dockOpen ? 'Collapse ▾' : 'Expand ▴';

  for (const t of dockTabs) {
    const btn = $('dock-tab-' + t);
    const panel = $('dock-panel-' + t);
    const isActive = dockOpen && dockTab === t;
    btn?.classList.toggle('active', isActive);
    btn?.setAttribute('aria-selected', String(isActive));
    if (panel) panel.hidden = !isActive;
  }

  requestAnimationFrame(() => {
    if (dockOpen && dockTab === 'roll') {
      renderRoll();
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
    const rule = studioRule('#roll-color-swatch');
    if (rule) rule.backgroundColor = rule.color = col;
  }
  if ($('active-track-label')) {
    $('active-track-label').textContent = activeTrack ? activeTrack.name : 'Edit Window';
    $('active-track-label').title = $('active-track-label').textContent;
  }
  const readout = $('clip-inspector-readout');
  const ref = audioRefs.find(r => r.id === clip?.audio_ref_id);
  const analysis = ref?.analysis ?? clipAnalyses.get(clip?.audio_ref_id);
  readout?.classList.toggle('analyzed', Boolean(analysis));
  if ($('prod-analysis')) {
    $('prod-analysis').textContent = analysis ? analysisText(analysis)
      : clip?.audio_ref_id ? clip.name || clip.audio_ref_id : 'Select an audio clip';
  }
  const loopBtn = $('btn-clip-loop');
  const revBtn = $('btn-clip-rev');
  const muteBtn = $('btn-clip-mute');
  if (muteBtn) { muteBtn.disabled = !clip; muteBtn.classList.toggle('active', Boolean(clip?.muted)); }
  if (clip) {
    const isAudio = Boolean(clip.audio_ref_id);
    const bars = ((clip.length_ticks || 0) / engine.timeMap.meterAtTick(clip.start_tick || 0).ticksPerBar).toFixed(2);
    const gDb = Number(clip.gain_db) || 0;
    if (readout) {
      const details = `${clip.name || clip.id} · ${isAudio ? 'Audio' : 'MIDI'} · ${bars}b · ${gDb >= 0 ? '+' : ''}${gDb.toFixed(1)} dB${clip.loop_enabled ? ' · LOOP' : ''}${clip.reverse ? ' · REV' : ''}`;
      readout.textContent = analysis ? analysisText(analysis) : details;
      readout.title = analysis ? `${readout.textContent} · ${details}` : details;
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
      readout.title = '';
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

function syncZoomReadout() {
  const el = $('zoom-span-readout');
  if (!el || typeof arrangement?.getVisibleDurationSec !== 'function') return;
  const visSec = arrangement.getVisibleDurationSec();
  const totalSec = ticksToSeconds(transportTotalSteps * STEP_TICKS);
  const shown = Math.min(totalSec, visSec);
  const fmt = typeof formatDurationCompact === 'function' ? formatDurationCompact : (s) => `${Math.round(s)}s`;
  el.textContent = shown >= totalSec * 0.96 ? `View: All (${fmt(totalSec)})` : `View: ${fmt(shown)}`;
}

function syncMarkerJumpSelect() {
  const sel = $('marker-jump-select');
  if (!sel) return;
  const secMarkers = (markers || []).filter((m) => m && m.kind !== 'chord').sort((a, b) => a.tick - b.tick);
  const prev = sel.value;
  sel.replaceChildren();
  const head = document.createElement('option');
  head.value = '';
  head.textContent = secMarkers.length ? `Jump to Section (${secMarkers.length})…` : 'Jump to Section…';
  sel.appendChild(head);
  const fmt = typeof formatRulerTime === 'function' ? formatRulerTime : (s) => `${Math.round(s)}s`;
  for (const m of secMarkers) {
    const opt = document.createElement('option');
    opt.value = String(m.tick);
    opt.textContent = `${fmt(ticksToSeconds(m.tick))} · ${m.name}`;
    sel.appendChild(opt);
  }
  if (prev && secMarkers.some((m) => String(m.tick) === prev)) sel.value = prev;
}

function syncArrangementView() {
  arrangement.setState({
    tracks: tracks.filter(track => track.id !== 't-master'),
    clips,
    notes,
    audioRefs,
    automation,
    markers,
    trackViews,
    selectedTrackId,
    selectedClipId,
    timeMap: engine.timeMap,
    totalBars: barsCovering(transportTotalSteps * STEP_TICKS),
    loopRegion,
  });
  updateClipInspectorBar();
  syncMarkerJumpSelect();
  syncZoomReadout();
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

function isFrozenTrack(track) {
  return Boolean(track?.frozen && track.frozen_audio_ref_id);
}

function playbackAudio() {
  const frozen = new Set(tracks.filter(isFrozenTrack).map(t => t.id));
  const activeClips = clips.filter(c => !c.muted && c.audio_ref_id && !frozen.has(c.track_id));
  const priority = new Set();
  for (const tr of tracks) {
    if (frozen.has(tr.id)) priority.add(tr.frozen_audio_ref_id);
    else if ((tr.kind === 'sampler' || tr.voice === 'drums') && !tr.mute) {
      for (const pad of tr.drum_pads || tr.pads || []) {
        for (const layer of [pad, ...(pad.velocity_layers || pad.layers || [])]) {
          if (layer.audio_ref_id) priority.add(layer.audio_ref_id);
          for (const sample of layer.round_robin || layer.samples || []) {
            const id = typeof sample === 'string' ? sample : sample.audio_ref_id;
            if (id) priority.add(id);
          }
        }
      }
    }
  }
  for (const kit of padAssignments.values()) for (const id of kit.values()) priority.add(id);
  return { activeClips, priority, allNeeded: new Set([...priority, ...activeClips.map(c => c.audio_ref_id)]) };
}

function hasAudioBuffer(ref) {
  const entry = engine.audioBuffers.get(ref.id);
  return Boolean(entry && (entry.sha256 || '') === (ref.sha256 || ''));
}

function preloadMissingAudio(projectId, startStep = 0) {
  const generation = ++backgroundLoad;
  if (!audioRefs.some(ref => !hasAudioBuffer(ref))) return;
  preloadProjectAudioBuffers(projectId, null, { silent: true, startStep, generation })
    .then(result => {
      if (!result.cancelled && result.failed.length) showBanner(result.failed[0], true);
    }).catch(err => {
      if (isCurrent(projectId) && generation === backgroundLoad) showBanner(err.message, true);
    });
}

async function preloadProjectAudioBuffers(
  projectId,
  myGen,
  { onProgress = null, silent = false, refIds = null, startStep = 0, generation = null } = {},
) {
  if (!projectId || !audioRefs.length) return { ok: true, cancelled: false, failed: [] };
  const audioVersion = audioGeneration;
  const { activeClips, allNeeded } = playbackAudio();
  const requested = refIds ? new Set(refIds) : allNeeded;
  const refsToLoad = audioRefs.filter(ref => requested.has(ref.id) && !hasAudioBuffer(ref));
  if (!refsToLoad.length) return { ok: true, cancelled: false, failed: [] };
  const targetSet = new Set(refsToLoad.map(ref => ref.id));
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
  refsToLoad.sort((a, b) => (earliestDist.get(a.id) ?? 1e13) - (earliestDist.get(b.id) ?? 1e13));

  const failed = [];
  let loadedCount = 0;
  const totalCount = refsToLoad.length;
  let nextIdx = 0;

  const isCancelled = () => (
    (myGen !== null && myGen !== transportGen) || currentProject?.id !== projectId ||
    audioVersion !== audioGeneration || (generation !== null && generation !== backgroundLoad)
  );

  const worker = async () => {
    while (true) {
      if (isCancelled()) return;
      const idx = nextIdx;
      nextIdx += 1;
      if (idx >= refsToLoad.length) return;
      const ref = refsToLoad[idx];
      if (hasAudioBuffer(ref)) continue;
      try {
        const preview = monitorQuality === 'preview' && !ref.dsp_applied?.includes('freeze') && !ref.dsp_applied?.includes('bounce');
        await engine.loadAudioBuffer(
          ref,
          (audioRefId, offset, usePreview = preview) => {
            if (audioVersion !== audioGeneration || currentProject?.id !== projectId) throw new Error('Audio load cancelled.');
            return api('audio_read', {
              project_id: projectId, audio_ref_id: audioRefId, offset, limit: 25500,
              preview: preview && usePreview !== false,
            });
          },
          allNeeded,
        );
        // Concurrent preloads may share the same in-flight decode. Paint it once.
        const entry = engine.audioBuffers.get(ref.id);
        if (audioVersion === audioGeneration && isCurrent(projectId) && entry && !paintedBuffers.has(entry)) {
          paintedBuffers.add(entry);
          if (arrangement.invalidateStatic) arrangement.invalidateStatic();
          else arrangement.draw();
        }
      } catch (err) {
        failed.push(`${ref.name || ref.id}: ${err.message || 'load failed'}`);
      }
      loadedCount += 1;
      if (!isCancelled()) onProgress?.(loadedCount, totalCount);
      if (silent && !isCancelled() && nextIdx < refsToLoad.length) {
        await new Promise((r) => setTimeout(r, 60));
      }
    }
  };

  const concurrency = silent ? 1 : Math.min(4, refsToLoad.length);
  const workers = Array.from({ length: concurrency }, () => worker());
  await Promise.all(workers);
  return { ok: failed.length === 0, cancelled: isCancelled(), failed };
}

let lastLoad = 0;
let latestLoad;
function loadProject(pid) {
  latestLoad = readProjectSnapshot(pid, ++lastLoad);
  return latestLoad;
}

async function readProjectSnapshot(pid, load) {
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
  // A host state notification may have started a newer refresh of this same
  // project. Wait for it before a queued write reads the revision.
  if (load !== lastLoad) return latestLoad;
  if (!snapshot) {
    throw new Error('Concurrent project edits prevented a consistent snapshot; retry load.');
  }

  const { metaR, trR, clR, noR, arR, auR, mkR } = snapshot;
  const switchedProject = currentProject?.id !== pid;
  if (switchedProject || currentProject.revision !== metaR.revision) invalidatePlan();
  if (switchedProject) {
    clipAnalyses.clear();
    labs.clearLastWav();
    $('dock-take-cards').replaceChildren();
    $('dock-take-cards').hidden = false;
    $('dock-ai-out').textContent = '';
    closeMarker(false);
    arrangement.resetViewState();
    pendingScrubTick = null;
    eqDragBand = null;
    selectedEq = null;
    lastMix = null;
    $('btn-download-mix').disabled = true;
    selectedTrackId = null;
    selectedClipId = null;
    loopRegion = null;
    currentSelection = null;
    clearHistory();
    armedTrackIds.clear();
    monitorTrackIds.clear();
    trackViews.clear();
    padAssignments.clear();
    padLoads.clear();
    heldPads.clear();
    pianoRoll.selectedNoteIds?.clear();
    pendingDelete = null;
    eqPreview = null;
    stopTransport();
    engine.setLoopRegion(0, 0);
    engine.setTrackRacks([]);
    engine.resetBroadcastMeter();
    engine.releaseHardwareMidi();
    audioGeneration++;
    engine.clearAudioBuffers();
  }

  const metadata = (metaR.records || []).map(record => JSON.parse(record));
  const meta = metadata.find(record => record.id === 'producer') || metadata[0] || {};
  const timeline = metadata.find(record => record.id === 'timeline') || meta.timeline || meta;
  const keyMatch = String(metaR.name || '').match(/\b([A-G][#b]?)\s+(Harmonic[_ ]Minor|Pentatonic[_ ](?:Minor|Major)|Minor|Major|Phrygian|Dorian|Mixolydian|Lydian|Min|Maj)\b/i);
  const namedScale = keyMatch?.[2].toLowerCase().replace(' ', '_');
  const projectRoot = meta.musical_brief?.root ?? meta.root ?? keyMatch?.[1] ?? (metaR.name === SHOWCASE_NAME ? 'D' : 'C');
  const projectScale = meta.musical_brief?.scale ?? meta.scale
    ?? (namedScale === 'min' ? 'minor' : namedScale === 'maj' ? 'major' : namedScale)
    ?? (metaR.name === SHOWCASE_NAME ? 'minor' : 'major');
  const keyChanged = switchedProject || currentProject.projectRoot !== projectRoot || currentProject.projectScale !== projectScale;
  currentProject = { id: pid, name: metaR.name, bpm: metaR.bpm, revision: metaR.revision, projectRoot, projectScale,
    tempo_map: timeline.tempo_map || [], meter_map: timeline.meter_map || [], time_signature: timeline.time_signature };
  for (const collection of [armedTrackIds, monitorTrackIds, trackViews, trackMeterStates, padAssignments]) {
    for (const id of collection.keys()) if (!trR.some(tr => tr.id === id)) collection.delete(id);
  }
  tracks = trR.sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
  clips = clR;
  notes = noR;
  audioRefs = arR;
  automation = auR;
  markers = mkR;
  const timeMap = engine.projectTimeMap(currentProject);
  transportTotalSteps = computeTotalSteps(clips, notes, true, timeMap);
  rollTotalSteps = computeTotalSteps(clips, notes, false, timeMap);
  rebuildMidiStepIndex();

  engine.totalSteps = transportTotalSteps;
  engine.updateLiveArrangement({ tracks, clips, automation, timeMap });

  if ($('bpm-input')) $('bpm-input').value = String(timeMap.bpmAtTick(0));
  if ($('rev-pill')) $('rev-pill').textContent = `rev ${currentProject.revision}`;
  if (keyChanged) syncScaleControls(projectRoot, projectScale);
  else pianoRoll.setScale($('roll-root').value, $('roll-scale').value);

  if (!selectedTrackId || !tracks.some((t) => t.id === selectedTrackId)) {
    selectedTrackId = tracks.find(track => track.id !== 't-master')?.id || null;
  }
  if (selectedClipId && !clips.some((c) => c.id === selectedClipId)) {
    selectedClipId = null;
  }

  renderTracks();
  syncArrangementView();
  updateOledCounter(arrangement.visualTick);
  renderSampleBankList();
  if (dockOpen && dockTab === 'roll') renderRoll();

  if (switchedProject) {
    showBanner(recordedNotesBuffer.some(ev => ev.pid === pid)
      ? 'Unsaved MIDI take. Press Record to retry saving.' : '', true);
    updateOledCounter(0);
    updateSelectionOled(null);
    requestAnimationFrame(() => {
      const bars = barsCovering(transportTotalSteps * STEP_TICKS);
      if (bars > 256 && typeof arrangement.zoomToSpanSeconds === 'function') {
        arrangement.zoomToSpanSeconds(300, 0);
      } else {
        arrangement.fitWidth();
      }
      syncZoomReadout();
    });
  }

  preloadMissingAudio(pid);
}

async function seedDefaultTrackIfEmpty(pid) {
  if (!isCurrent(pid) || tracks.length > 0) return;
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
      record: JSON.stringify({ id: 'c-synth', track_id: 't-synth', start_tick: 0, length_ticks: engine.timeMap.barToTick(2), name: 'Main Pattern' }),
    },
  ];
  await applyProjectEdits('init', () => edits, pid);
}

function activePattern(trackId) {
  const patterns = clips.filter(c => c.track_id === trackId && !c.audio_ref_id);
  return patterns.find(c => c.id === selectedClipId) || patterns[0];
}

function ensureClipForTrack(trackId, clipId) {
  let clip = clipId ? clips.find(c => c.id === clipId && c.track_id === trackId && !c.audio_ref_id)
    : clips.find(c => c.track_id === trackId && !c.audio_ref_id);
  if (clipId && !clip) throw new Error('The target MIDI clip was removed.');
  if (clip) return { clip, extraEdit: null };
  const cid = reqId('c');
  clip = { id: cid, track_id: trackId, start_tick: 0, length_ticks: Math.max(engine.timeMap.barToTick(2), rollTotalSteps * STEP_TICKS), name: 'MIDI Pattern' };
  return { clip, extraEdit: { op: 'put', section: 'clips', id: cid, record: JSON.stringify(clip) } };
}

// ============================================================================
// Pro Tools Track Headers (92px exact height, 1:1 locked to Timeline Canvas!)
// ============================================================================
const LEGACY_FX_TYPES = new Set(['eq3', 'compressor', 'lowpass', 'highpass', 'saturator', 'delay', 'reverb', 'chorus', 'bitcrusher', 'limiter']);

function editRack(trackId, edit) {
  return enqueueEdit(async pid => {
    const track = tracks.find(t => t.id === trackId);
    if (!track) return;
    const chain = JSON.parse(JSON.stringify(track.fx_chain || []));
    try {
      if (edit(chain) === false) return;
      if (chain.length > 12) throw new Error('Track already has twelve inserts.');
      // Older inserts can also carry extensions outside the structured schema
      // (for example bitcrusher.downsample).
      const simple = chain.every(fx => {
        if (!LEGACY_FX_TYPES.has(fx.type)) return false;
        const fields = defaultParamsFor(fx.type);
        return Object.keys(fx.params || {}).every(key => Object.hasOwn(fields, key));
      });
      const commit = captureUndo();
      await invokeTool('fx_chain_set', {
        project_id: pid, track_id: trackId, expected_revision: currentProject.revision,
        ...(simple ? { chain } : { chain_json: JSON.stringify(chain) }),
      });
      if (!isCurrent(pid)) return;
      commit();
      await reloadProject(pid);
    } catch (err) {
      if (isCurrent(pid)) showBanner(err.message, true);
    }
  });
}

function toggleInsertBypass(track, slotIndex) {
  return editRack(track.id, chain => {
    if (!chain[slotIndex]) return false;
    chain[slotIndex].enabled = chain[slotIndex].enabled === false;
  });
}

function buildInsertsColumn(tr, extraClass = '') {
  const col = document.createElement('div');
  col.className = extraClass || 'pt-inserts-col';
  const chain = Array.isArray(tr.fx_chain) ? tr.fx_chain : [];
  for (let slot = 0; slot < Math.min(12, chain.length + 1); slot += 1) {
    const fx = chain[slot] || null;
    const btn = document.createElement('button');
    btn.type = 'button';
    const isBypassed = fx && fx.enabled === false;
    btn.className = 'pt-ins-slot' + (fx ? (isBypassed ? ' bypassed' : ' loaded') : '');
    btn.textContent = fx ? (FX_LABELS[fx.type] || fx.type) : '+ FX';
    btn.title = fx
      ? `${FX_LABELS[fx.type] || fx.type} (Click: Visual FX/EQ · Right-click: Bypass)`
      : `Empty Insert Slot ${String.fromCharCode(65 + slot)} (Click to add effect)`;
    btn.setAttribute('aria-label', tr.name + ' · Insert ' + String.fromCharCode(65 + slot) + ' · ' + btn.title);
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      selectedTrackId = tr.id;
      if (fx?.type === 'eq3' && !isBypassed) selectedEq = { trackId: tr.id, slot };
      renderTracks();
      syncArrangementView();
      if (fx) {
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

// All studio actions share the project write queue. Resolve revisions only at dispatch.
function studioAction(tool, action, params) {
  return enqueueEdit(async pid => {
    const exporting = action === 'export_stems';
    const commit = exporting ? null : captureUndo();
    try {
      const result = await api(tool, {
        project_id: pid, expected_revision: currentProject.revision,
        request_id: reqId(action), action, ...params,
      }, { timeoutMs: 360000 });
      if (!isCurrent(pid)) return;
      if (exporting) {
        const paths = Array.isArray(result?.stems) && result.stems.map(s => s.relative_path || s.path || s).join(' · ');
        $('arr-render-result').textContent = paths || result?.relative_path || result?.output_dir || 'Stem export complete.';
        return;
      }
      if (action === 'create_bus' && params.kind === 'sampler' && result?.track_id) selectedTrackId = result.track_id;
      commit();
      await reloadProject(pid);
    } catch (err) {
      if (!isCurrent(pid)) return;
      showBanner(err.message, true);
      if (exporting) $('arr-render-result').textContent = err.message;
      if (err.code === 'daw.revision_conflict') await reloadProject(pid).catch(e => showBanner(e.message, true));
      else if (action === 'set_routing') renderMixConsole();
    }
  });
}

function trackAction(action, params) {
  return studioAction('track_action', action, params);
}

let pendingDelete = null;
function syncTrackTools() {
  const track = tracks.find(t => t.id === selectedTrackId);
  if (pendingDelete !== track?.id) pendingDelete = null;
  $('track-tools').hidden = Boolean(pendingDelete);
  $('track-delete-pill').hidden = !pendingDelete;
  $('track-actions').disabled = !track;
  const index = tracks.indexOf(track);
  $('track-up').disabled = index <= 0;
  $('track-down').disabled = index < 0 || index === tracks.length - 1;
  $('track-bounce').disabled = !track;
  const frozen = track?.frozen || track?.is_frozen || track?.frozen_audio_ref_id;
  $('track-freeze').disabled = !track;
  $('track-freeze').value = frozen ? 'unfreeze' : 'freeze';
  $('track-freeze').textContent = frozen ? 'Unfreeze' : 'Freeze';
  if (pendingDelete) {
    $('track-delete-name').textContent = 'Delete ' + track.name + '?';
    $('track-delete-name').title = track.name;
  }
}

function renameTrack(el, tr) {
  if (!el || !tr) return;
  const input = document.createElement('input');
  input.className = 'pt-view-select track-rename';
  input.setAttribute('aria-label', 'Rename ' + tr.name);
  input.value = tr.name;
  input.addEventListener('click', e => e.stopPropagation());
  let done = false;
  const finish = save => {
    if (done) return;
    done = true;
    input.replaceWith(el);
    const name = input.value.trim();
    if (save && name && name !== tr.name) trackAction('rename', { track_id: tr.id, name });
  };
  input.addEventListener('blur', () => finish(true));
  input.addEventListener('keydown', e => {
    e.stopPropagation();
    if (e.key === 'Enter' || e.key === 'Escape') {
      e.preventDefault();
      finish(e.key === 'Enter');
      el.focus();
    }
  });
  el.replaceWith(input);
  input.focus();
  input.select();
}

function wireTrackName(el, tr) {
  el.title = tr.name + ' · Double-click or press F2 to rename';
  el.tabIndex = 0;
  // Keep the clicked DOM node alive through the second click.
  el.addEventListener('click', e => {
    e.stopPropagation();
    if (selectedTrackId === tr.id) return;
    selectedTrackId = tr.id;
    selectedClipId = null;
    for (const item of document.querySelectorAll('.pt-track-hdr, .pt-mix-strip')) {
      item.classList.toggle('selected', item.dataset.trackId === tr.id);
    }
    syncTrackTools();
    syncArrangementView();
    updateRack();
    if (dockOpen && dockTab === 'roll') renderRoll();
    if (dockOpen && dockTab === 'fx') renderVisualFxDock();
    if (dockOpen && dockTab === 'pads') renderPads();
  });
  el.addEventListener('dblclick', () => renameTrack(el, tr));
  el.addEventListener('keydown', e => {
    if (e.key === 'F2' || e.key === 'Enter') renameTrack(el, tr);
  });
}

function wireTrackTools() {
  for (const kind of ['bus', 'aux']) {
    $('btn-add-' + kind).addEventListener('click', () => {
      const number = tracks.filter(t => t.kind === kind).length + 1;
      return trackAction('create_bus', { kind, name: (kind === 'aux' ? 'Aux ' : 'Bus ') + number });
    });
  }
  $('btn-add-sampler').addEventListener('click', () => trackAction('create_bus', { kind: 'sampler' }));
  for (const [id, delta] of [['track-up', -1], ['track-down', 1]]) {
    $(id).addEventListener('click', () => {
      const index = tracks.findIndex(t => t.id === selectedTrackId);
      const order = index + delta;
      if (index >= 0 && tracks[order]) return trackAction('reorder', { track_id: selectedTrackId, order });
    });
  }
  $('track-bounce').addEventListener('click', () => {
    if (selectedTrackId) return trackAction('bounce_in_place', { track_id: selectedTrackId });
  });
  $('track-freeze').addEventListener('click', () => {
    if (selectedTrackId) return trackAction($('track-freeze').value, { track_id: selectedTrackId });
  });
  $('track-actions').addEventListener('change', e => {
    const action = e.target.value;
    e.target.value = '';
    const tr = tracks.find(t => t.id === selectedTrackId);
    if (!action || !tr) return;
    if (action === 'rename') return renameTrack(document.querySelector('.pt-track-hdr.selected .track-name'), tr);
    if (action === 'delete') {
      pendingDelete = tr.id;
      syncTrackTools();
      $('track-delete-cancel').focus();
      return;
    }
    return trackAction(action, { track_id: tr.id });
  });
  $('track-delete-cancel').addEventListener('click', () => {
    pendingDelete = null;
    syncTrackTools();
    $('track-actions').focus();
  });
  $('track-delete-confirm').addEventListener('click', () => {
    const id = pendingDelete;
    pendingDelete = null;
    syncTrackTools();
    if (id && selectedTrackId === id) return trackAction('delete', { track_id: id });
  });
}

function renderTracks() {
  syncTrackTools();
  if (dockOpen && dockTab === 'pads') renderPads();
  if (selectedClipId && !clips.some(c => c.id === selectedClipId)) {
    selectedClipId = null;
    updateClipInspectorBar();
  }
  updateRack();
  const list = $('tracks-list');
  if (!list) return;
  const savedScroll = list.scrollTop;
  list.replaceChildren();
  trackMeterEls.clear();
  metersChanged = true;

  tracks.filter(track => track.id !== 't-master').forEach((tr, index) => {
    const color = tr.color || TRACK_PALETTE[index % TRACK_PALETTE.length];
    const row = document.createElement('div');
    row.dataset.trackId = tr.id;
    row.className = 'pt-track-hdr' + (tr.id === selectedTrackId ? ' selected' : '') + (tr.mute ? ' muted' : '');
    const rule = studioRule(`#tracks-list > :nth-child(${index + 1}), #mix-console-strips > :nth-child(${index + 1})`);
    rule?.setProperty('--tr-color', color);
    row.addEventListener('click', () => {
      selectedTrackId = tr.id;
      renderTracks();
      syncArrangementView();
      if (dockOpen && dockTab === 'roll') {
        renderRoll();
        pianoRoll.scrollToCenterNotes();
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
    const displayName = String(tr.name || '').replace(/^\d{2}\s*[·:-]\s*/, '');
    nameEl.textContent = displayName || tr.name;
    nameEl.title = `${tr.name} · Double-click to rename`;
    wireTrackName(nameEl, tr);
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
    viewSel.title = 'Automation lanes · Alt-click a point to cycle linear, exponential and step';
    viewSel.setAttribute('aria-label', `${tr.name} lane display`);
    const viewOpts = [
      ['waveform', canRecordMidi(tr) ? 'MIDI clips' : 'Waveform'],
      ...Object.entries(AUTOMATION_META).map(([k, m]) => [k, m.short]),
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
      arrangement.invalidateStatic();
    });
    viewRow.appendChild(viewSel);
    const addLaneToggle = (label, expanded, handler) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'mini-btn';
      button.textContent = label;
      button.setAttribute('aria-expanded', String(Boolean(expanded)));
      button.addEventListener('click', event => {
        event.stopPropagation();
        handler();
        renderTracks();
      });
      viewRow.append(button);
    };
    if (clips.some(clip => clip.track_id === tr.id && clip.take_group_id)) {
      addLaneToggle('Takes ▾', arrangement.expandedTakes?.has(tr.id), () => arrangement.toggleTakeLanes(tr.id));
    }
    addLaneToggle('Auto ▾', arrangement.expandedAutomation?.has(tr.id), () => arrangement.toggleAutomationLanes(tr.id));
    core.append(titleRow, rism, viewRow);

    // Col 3: Live Vertical Stereo Meter
    const meterCol = document.createElement('div');
    meterCol.className = 'pt-tr-meter-col';
    const vertCanvas = document.createElement('canvas');
    vertCanvas.className = 'pt-vert-vu';
    meterCol.appendChild(vertCanvas);
    if (!trackMeterStates.has(tr.id)) trackMeterStates.set(tr.id, new LedMeterState());
    trackMeterEls.set(tr.id, { vertCanvas, mixCanvas: null });

    // Track inserts A–F
    const insertsCol = buildInsertsColumn(tr);

    // Col 5: I/O Badge + Mini Vol & Pan Sliders
    const ioCol = document.createElement('div');
    ioCol.className = 'pt-io-col';

    if (['audio', 'bus', 'aux', 'sampler'].includes(tr.kind)) {
      const ioBadge = document.createElement('div');
      ioBadge.className = 'pt-io-badge';
      const output = tracks.findIndex(t => t.id === tr.output_bus_id);
      ioBadge.textContent = output >= 0 ? '→ ' + String(output + 1).padStart(2, '0') : tr.kind === 'audio' ? 'Master' : tr.kind;
      ioBadge.title = 'Output · ' + (tracks[output]?.name || 'Master');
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

    if (canRecordMidi(tr)) {
      const instrument = document.createElement('button');
      instrument.type = 'button';
      instrument.className = 'mini-btn instrument-picker';
      instrument.textContent = tr.instrument?.patch_id || tr.instrument?.engine || 'Instrument';
      instrument.title = 'Choose instrument and patch';
      instrument.addEventListener('click', event => {
        event.stopPropagation();
        openInstrumentPicker(tr);
      });
      ioCol.append(instrument);
    }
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
function buildRoutingControls(tr) {
  const box = document.createElement('div');
  box.className = 'mix-routing';
  box.addEventListener('click', e => e.stopPropagation());
  const others = tracks.filter(t => t.id !== tr.id);
  const buses = others.filter(t => ['bus', 'aux'].includes(t.kind));
  const persist = patch => trackAction('set_routing', { track_id: tr.id, ...patch });
  function selector(label, none, choices, value) {
    const select = document.createElement('select');
    select.className = 'pt-view-select';
    select.setAttribute('aria-label', tr.name + ' ' + label);
    select.add(new Option(none, ''));
    for (const t of choices) select.add(new Option(t.name, t.id));
    select.value = value || '';
    select.title = label + ' · ' + (select.selectedOptions?.[0]?.textContent || none);
    return select;
  }
  for (const [label, key, none, choices] of [
    ['Bus Output', 'output_bus_id', 'Master', buses],
    ['Sidechain Key', 'sidechain_source_track_id', 'None', others],
  ]) {
    const field = document.createElement('label');
    const select = selector(label, none, choices, tr[key]);
    select.addEventListener('change', () => persist({ [key]: select.value || '' }));
    field.append(key === 'output_bus_id' ? 'Output' : 'Sidechain', select);
    box.append(field);
  }
  const sends = Array.isArray(tr.sends) ? tr.sends : [];
  const headers = [...box.children];
  const rows = [];
  const add = document.createElement('button');
  add.type = 'button';
  add.className = 'mini-btn';
  add.textContent = '+ Add Send';

  function refreshRows() {
    add.disabled = rows.length >= 8 || !buses.length;
    box.replaceChildren(...headers, ...rows.map(row => row.element), add);
  }

  function addSendRow(send = null) {
    if (rows.length >= 8) return;
    const element = document.createElement('div');
    element.className = 'mix-send';
    const target = selector('Send destination', 'Send', buses, send?.bus_id);
    const tap = selector('Send tap', 'Post', [{ id: 'pre', name: 'Pre' }], send?.pre_fader ? 'pre' : '');
    const amount = document.createElement('input');
    amount.type = 'number';
    amount.className = 'pt-view-select';
    amount.min = 0;
    amount.max = 150;
    amount.title = 'Send level % (set to 0 to remove)';
    amount.setAttribute('aria-label', tr.name + ' send ' + (rows.length + 1) + ' level %');
    amount.value = Math.round((send?.level || 0) * 100);
    amount.disabled = tap.disabled = !target.value;
    const row = { element, send };
    rows.push(row);

    function saveSend() {
      if (!amount.reportValidity()) return;
      const level = Number(amount.value) / 100;
      row.send = target.value && level > 0 ? { bus_id: target.value, level, pre_fader: tap.value === 'pre' } : null;
      return persist({ sends: rows.map(row => row.send).filter(Boolean) });
    }
    target.addEventListener('change', () => {
      amount.disabled = tap.disabled = !target.value;
      if (row.send || Number(amount.value)) return saveSend();
    });
    tap.addEventListener('change', () => { if (row.send || Number(amount.value)) return saveSend(); });
    amount.addEventListener('change', saveSend);
    element.append(target, tap, amount);
  }
  for (const send of sends) addSendRow(send);
  if (!rows.length) addSendRow();
  add.addEventListener('click', () => {
    addSendRow();
    refreshRows();
  });
  refreshRows();
  const rule = studioRule('.mix-routing');
  if (rule) {
    rule.maxHeight = '160px';
    rule.overflowY = 'auto';
    rule.flexShrink = '0';
  }
  return box;
}

function renderMixConsole() {
  const board = $('mix-console-strips');
  if (!board) return;
  metersChanged = true;
  const scrollLeft = board.scrollLeft;
  board.replaceChildren();

  tracks.filter(track => track.id !== 't-master').forEach((tr, idx) => {
    const strip = document.createElement('div');
    strip.dataset.trackId = tr.id;
    strip.className = 'pt-mix-strip' + (tr.id === selectedTrackId ? ' selected' : '');
    strip.addEventListener('click', () => {
      selectedTrackId = tr.id;
      renderTracks();
      syncArrangementView();
    });

    const nameEl = document.createElement('div');
    nameEl.className = 'pt-mix-name';
    const cleanMixName = String(tr.name || '').replace(/^\d{2}\s*[·:-]\s*/, '');
    nameEl.textContent = `${String(idx + 1).padStart(2, '0')} · ${cleanMixName || tr.name}`;
    nameEl.title = `${tr.name} · Double-click to rename`;

    wireTrackName(nameEl, tr);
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
    strip.append(nameEl, inserts, buildRoutingControls(tr), mid);
    board.appendChild(strip);
  });
  board.scrollLeft = scrollLeft;
}

// ============================================================================
// Dock Panel 3: Interactive Visual Pro-EQ 3 Frequency Curve + Track Inserts
// ============================================================================
function activeEqSlot(track) {
  const chain = track?.fx_chain || [];
  const enabled = fx => fx?.type === 'eq3' && fx.enabled !== false;
  if (selectedEq && selectedEq.trackId === track?.id && enabled(chain[selectedEq.slot])) return selectedEq.slot;
  return chain.findIndex(enabled);
}

function getActiveEqParams(track) {
  const eq = track?.fx_chain?.[activeEqSlot(track)];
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

function drawVisualEqCurve() {
  if (!dockOpen || dockTab !== 'fx' || $('dock-panel-fx')?.hidden || document.hidden) return;
  const canvas = $('visual-eq-canvas');
  const size = canvas && canvasSize(canvas);
  if (!size) return;
  const { w, h, dpr } = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const activeTrack = tracks.find((t) => t.id === selectedTrackId);
  const slot = activeEqSlot(activeTrack);
  const preview = eqPreview && eqPreview.trackId === selectedTrackId && eqPreview.pid === currentProject?.id ? eqPreview : null;
  const p = preview?.params || getActiveEqParams(activeTrack);
  const band = preview?.band || 'mid';
  const readout = 'Freq ' + p[band + '_freq'] + ' Hz · Gain ' + p[band + '_gain'].toFixed(1) +
    ' dB · Q ' + (band === 'mid' ? p.mid_q.toFixed(1) : '—') + (preview ? '' : ' · Scroll M for Q');
  if ($('eq-readout').textContent !== readout) $('eq-readout').textContent = readout;

  ctx.fillStyle = '#060910';
  ctx.fillRect(0, 0, w, h);

  if (engine.getTrackFftSpectrum(selectedTrackId, eqBins, $('eq-spectrum-tap').value, slot)) {
    drawEqSpectrumOverlay(ctx, eqBins, engine.ctx.sampleRate, w, h, freqToEqX);
  }
  const key = JSON.stringify([selectedTrackId, slot, p, Boolean(preview), engine.ctx?.sampleRate]);
  if (key !== eqResponseCache?.key) {
    const exact = engine.getEqFrequencyResponse(selectedTrackId, eqFreqs, slot, preview?.params);
    eqResponseCache = { key, db: exact || eqFreqs.map(f => evalEqDbAtFreq(f, p)) };
  }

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
  const steps = eqFreqs.length - 1;
  for (let i = 0; i <= steps; i += 1) {
    const f = eqFreqs[i];
    const x = freqToEqX(f, w);
    const y = dbToEqY(eqResponseCache.db[i], h);
    ctx.lineTo(x, y);
  }
  ctx.lineTo(freqToEqX(20000, w), zeroY);
  ctx.closePath();
  ctx.fillStyle = 'rgba(34, 211, 238, 0.16)';
  ctx.fill();

  ctx.beginPath();
  for (let i = 0; i <= steps; i += 1) {
    const f = eqFreqs[i];
    const x = freqToEqX(f, w);
    const y = dbToEqY(eqResponseCache.db[i], h);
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
  let dragTarget = null;
  let wheelTimer = null;

  canvas.addEventListener('pointerdown', (e) => {
    const activeTrack = tracks.find((t) => t.id === selectedTrackId);
    if (!activeTrack || e.button !== 0) return;
    if (wheelTimer) finishEqDrag();
    const rect = canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    liveParams = eqPreview?.trackId === activeTrack.id ? { ...eqPreview.params } : getActiveEqParams(activeTrack);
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
    dragTarget = { pid: currentProject.id, trackId: activeTrack.id, slot: activeEqSlot(activeTrack) };
    canvas.setPointerCapture?.(e.pointerId);
    eqPreview = { ...dragTarget, params: liveParams, band: best };
    drawVisualEqCurve();
  });

  canvas.addEventListener('pointermove', (e) => {
    if (!eqDragBand || !liveParams || wheelTimer) return;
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
    drawVisualEqCurve();
  });

  const finishEqDrag = async () => {
    clearTimeout(wheelTimer);
    wheelTimer = null;
    if (!eqDragBand || !liveParams || !currentProject) return;
    const preview = eqPreview;
    const savedParams = { ...liveParams };
    eqDragBand = null;
    liveParams = null;
    const { pid, trackId, slot } = dragTarget;
    dragTarget = null;
    if (!isCurrent(pid)) {
      if (eqPreview === preview) eqPreview = null;
      return;
    }
    await editRack(trackId, chain => {
      if (slot < 0) {
        // A wheel burst may have added the EQ while this edit waited in the queue.
        const added = chain.find(fx => fx.type === 'eq3' && fx.enabled !== false);
        if (added) added.params = { ...added.params, ...savedParams };
        else chain.push({ type: 'eq3', params: savedParams, enabled: true });
      } else {
        if (chain[slot]?.type !== 'eq3' || chain[slot].enabled === false) {
          throw new Error('The EQ slot changed. Retry the edit.');
        }
        chain[slot].params = { ...chain[slot].params, ...savedParams };
      }
    });
    if (eqPreview === preview) eqPreview = null;
  };
  canvas.addEventListener('wheel', e => {
    const track = tracks.find(t => t.id === selectedTrackId);
    if (!track || (eqDragBand && !wheelTimer)) return;
    const rect = canvas.getBoundingClientRect();
    const params = eqPreview?.trackId === track.id ? eqPreview.params : getActiveEqParams(track);
    const dx = e.clientX - rect.left - freqToEqX(params.mid_freq, rect.width);
    const dy = e.clientY - rect.top - dbToEqY(params.mid_gain, rect.height);
    if (Math.hypot(dx, dy) > 15) return;
    e.preventDefault();
    if (wheelTimer && dragTarget?.trackId !== track.id) finishEqDrag();
    liveParams = { ...params, mid_q: Math.min(8, Math.max(0.3, Math.round(params.mid_q * 10 - Math.sign(e.deltaY)) / 10)) };
    eqDragBand = 'mid';
    dragTarget = { pid: currentProject.id, trackId: track.id, slot: activeEqSlot(track) };
    eqPreview = { ...dragTarget, params: liveParams, band: 'mid' };
    clearTimeout(wheelTimer);
    wheelTimer = setTimeout(finishEqDrag, 180);
    drawVisualEqCurve();
  }, { passive: false });
  canvas.addEventListener('pointerup', finishEqDrag);
  canvas.addEventListener('pointercancel', () => {
    clearTimeout(wheelTimer);
    wheelTimer = eqPreview = eqDragBand = liveParams = dragTarget = null;
    drawVisualEqCurve();
  });
}

// ============================================================================
// Clip Mutations: Move, Trim, Fade, Gain, Split, Duplicate, Delete, Audio Import
// ============================================================================
async function updateTrack(trackId, updated) {
  return queueProjectEdits('tr', () => {
    const latest = tracks.find(t => t.id === trackId);
    if (!latest) return [];
    return [{ op: 'put', section: 'tracks', id: trackId, record: JSON.stringify({ ...latest, ...updated }) }];
  });
}

async function mutateClip(clip, patch) {
  if (!currentProject || !clip) return;
  return queueProjectEdits('clmut', () => {
    const latest = clips.find(c => c.id === clip.id);
    if (!latest) return [];
    return [{ op: 'put', section: 'clips', id: latest.id, record: JSON.stringify({ ...latest, ...patch }) }];
  });
}

// Older hosts have only project_edit. Preserve every note, in dependency order.
function legacyClipEdits(action, { track_id, clip_id, split_tick }, newId) {
  const put = (section, record) => ({ op: 'put', section, id: record.id, record: JSON.stringify(record) });
  const remove = (section, id) => ({ op: 'delete', section, id });
  if (action === 'clear_track_notes') {
    const ids = new Set(clips.filter(c => c.track_id === track_id).map(c => c.id));
    return notes.filter(n => ids.has(n.clip_id)).map(n => remove('notes', n.id));
  }
  const clip = clips.find(c => c.id === clip_id);
  if (!clip) throw new Error('Clip no longer exists.');
  const children = notes.filter(n => n.clip_id === clip_id);
  if (action === 'delete') {
    return [...children.map(n => remove('notes', n.id)), remove('clips', clip_id)];
  }
  const end = (clip.start_tick || 0) + clip.length_ticks;
  const copy = { ...clip, id: newId, start_tick: end };
  const edits = [];
  if (action === 'split') {
    const left = split_tick - (clip.start_tick || 0);
    if (left <= 0 || split_tick >= end) throw new Error('Split point outside clip.');
    edits.push(put('clips', { ...clip, length_ticks: left, fade_out_ticks: 0 }));
    const offset = (clip.offset_ticks || 0) + left;
    Object.assign(copy, {
      start_tick: split_tick, length_ticks: end - split_tick, fade_in_ticks: 0,
      offset_ticks: clip.loop_enabled && clip.loop_length_ticks ? offset % clip.loop_length_ticks : offset,
    });
  }
  edits.push(put('clips', copy));
  for (const n of children) {
    if (action === 'split' && !clip.loop_enabled) {
      const tick = (n.start_tick || 0) - copy.offset_ticks;
      if (tick >= 0) edits.push(put('notes', { ...n, clip_id: newId }));
      else if (tick + n.length_ticks > 0) {
        edits.push(put('notes', { ...n, length_ticks: -tick }));
        edits.push(put('notes', { ...n, id: reqId('n'), clip_id: newId,
          start_tick: copy.offset_ticks, length_ticks: tick + n.length_ticks }));
      }
    } else {
      edits.push(put('notes', { ...n, id: reqId('n'), clip_id: newId }));
    }
  }
  return edits;
}

function runClipAction(action, target) {
  return enqueueEdit(async pid => {
    const commit = captureUndo();
    let result;
    try {
      try {
        result = await api('clip_action', {
          project_id: pid, expected_revision: currentProject.revision,
          request_id: reqId(action), action, ...target,
        });
      } catch (err) {
        if (!isCurrent(pid)) return;
        const unavailable = /(?:^|\.)(?:unknown_tool|tool_not_found|unsupported_tool)$/.test(err.code)
          || /unknown tool|tool (?:not found|unavailable)|unsupported tool/i.test(err.message);
        if (!unavailable) throw err;
        const newId = reqId('c');
        const edits = legacyClipEdits(action, target, newId);
        if (!await applyBatches(action, edits, pid)) return;
        result = { clip_id: newId };
      }
      if (!isCurrent(pid)) return;
      commit();
      if (selectedClipId === target.clip_id && action !== 'clear_track_notes') {
        selectedClipId = action === 'delete' ? null : result.clip_id || target.clip_id;
      }
      await reloadProject(pid);
    } catch (err) {
      if (isCurrent(pid)) showBanner(err.message, true);
    }
  });
}

function splitClipAtTick(clip, splitTick) {
  const cut = Math.round(splitTick);
  const start = clip?.start_tick || 0;
  if (!clip || cut <= start || cut >= start + clip.length_ticks) {
    showBanner('Place the playhead inside the clip to split it.');
    return;
  }
  return runClipAction('split', { clip_id: clip.id, split_tick: cut });
}

function duplicateSelectedClip() {
  if (!selectedClipId) return showBanner('Select a clip to duplicate.');
  return runClipAction('duplicate', { clip_id: selectedClipId });
}

function deleteSelectedClip() {
  if (arrangement.selectedClipIds?.size > 1 || arrangement.editMode === 'shuffle') return arrangement.editSelectedClips('delete');
  if (!selectedClipId) return showBanner('Select a clip to delete.');
  return runClipAction('delete', { clip_id: selectedClipId });
}

function addMarkerFlag(tick, kind = 'section') {
  if (!currentProject) return;
  const count = markers.filter(m => m.kind === kind).length + 1;
  const trigger = kind === 'chord' ? $('btn-add-chord-flag') : $('btn-add-marker-flag');
  markerDraft = { pid: currentProject.id, tick, trigger };
  $('marker-kind-select').value = kind;
  const input = $('marker-name-input');
  input.value = kind === 'chord' ? 'Fm9' : `Section ${count}`;
  $('marker-popover').hidden = false;
  input.focus();
  input.select();
}

function closeMarker(restore = true) {
  $('marker-popover').hidden = true;
  if (restore) markerDraft?.trigger?.focus();
  markerDraft = null;
}

function confirmMarker(event) {
  event.preventDefault();
  if (!markerDraft || !isCurrent(markerDraft.pid)) return;
  const entered = $('marker-name-input').value.trim();
  if (!entered) return $('marker-name-input').focus();
  const { tick } = markerDraft;
  const kind = $('marker-kind-select').value;
  const count = markers.filter(m => m.kind === kind).length + 1;
  closeMarker();
  const mid = reqId('m');
  const palette = ['#f59e0b', '#22d3ee', '#a855f7', '#10b981', '#f43f5e', '#38bdf8'];
  const rec = {
    id: mid,
    tick: Math.max(0, Math.round(tick)),
    name: entered.trim().slice(0, 64),
    kind: kind === 'chord' ? 'chord' : 'section',
    color: kind === 'chord' ? '#a3e635' : palette[(count - 1) % palette.length],
  };
  return queueProjectEdits('mark', () => [{ op: 'put', section: 'markers', id: mid, record: JSON.stringify(rec) }]);
}

// ============================================================================
// Local Audio File Import (WAV / MP3 / OGG / FLAC -> PCM24 Stereo -> Backend)
// ============================================================================
function encodeStereoWavPcm24(audioBuffer) {
  const sr = audioBuffer.sampleRate;
  const n = audioBuffer.length;
  const ch0 = audioBuffer.getChannelData(0);
  const ch1 = audioBuffer.numberOfChannels > 1 ? audioBuffer.getChannelData(1) : ch0;
  const sampleWidth = 3;
  const blockAlign = 2 * sampleWidth;
  const dataBytes = n * blockAlign;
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
  view.setUint32(28, sr * blockAlign, true);
  view.setUint16(32, blockAlign, true);
  view.setUint16(34, sampleWidth * 8, true);
  writeStr(36, 'data');
  view.setUint32(40, dataBytes, true);
  let pos = 44;
  const writeSample = value => {
    const sample = Math.max(-8388608, Math.min(8388607, Math.round(value * 8388608)));
    view.setUint8(pos++, sample & 0xff);
    view.setUint8(pos++, (sample >> 8) & 0xff);
    view.setUint8(pos++, (sample >> 16) & 0xff);
  };
  for (let i = 0; i < n; i += 1) {
    writeSample(ch0[i]);
    writeSample(ch1[i]);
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
  const targetPid = currentProject.id;
  const targetTrackId = selectedTrackId;
  const startTick = Math.max(0, Math.round(arrangement.cursorTick || 0));
  showBanner(`Decoding "${file.name}"…`);
  try {
    const ctx = engine.ensureCtx();
    const rawBuf = await file.arrayBuffer();
    if (!isCurrent(targetPid)) return;
    const decoded = await ctx.decodeAudioData(rawBuf.slice(0));
    if (!isCurrent(targetPid)) return;
    const wavBytes = encodeStereoWavPcm24(decoded);
    await uploadCapturedWav(wavBytes, file.name, targetPid, targetTrackId, startTick);
  } catch (err) {
    showBanner(`Audio import failed: ${err.message}`, true);
  }
}

async function uploadCapturedWav(wavBytes, name, targetPid, targetTrackId, startTick) {
  if (!isCurrent(targetPid)) return;
  const uploadId = `up-${Date.now().toString(36)}`;
  const CHUNK = 21000; // safe base64 chunk size (< 30 KB JSON)
  let off = 0;
  let rev = currentProject.revision;
  let res = null;
  while (off < wavBytes.length) {
    const end = Math.min(wavBytes.length, off + CHUNK);
    const done = end >= wavBytes.length;
    const pct = Math.round((end / wavBytes.length) * 100);
    showBanner(`Uploading "${name}" (${pct}%)…`);
    const payload = {
      project_id: targetPid,
      expected_revision: rev,
      request_id: reqId('aup'),
      upload_id: uploadId,
      name: name.replace(/\.[^.]+$/, '').slice(0, 64),
      offset: off,
      base64: bytesToBase64(wavBytes.subarray(off, end)),
      done,
      start_tick: startTick,
    };
    if (targetTrackId) payload.track_id = targetTrackId;
    res = await api('audio_import_chunk', payload);
    if (!isCurrent(targetPid)) return;
    if (res.next_offset !== end) throw new Error('Unexpected audio upload offset.');
    off = res.next_offset;
    if (Number.isFinite(res.revision)) rev = res.revision;
  }
  if (!await reloadProject(targetPid)) return;
  showBanner(`Imported "${name}" (${res?.duration_s || '?'}s) onto timeline!`);
}

async function beginAudioRecording(track) {
  const pid = currentProject.id;
  if (!navigator.mediaDevices?.getUserMedia) return showBanner('Microphone access is unavailable in this host.', true);
  const punch = $('rec-punch').checked && loopRegion;
  const startTick = punch ? punch.startTick : Math.round(arrangement.cursorTick || 0);
  const capture = { pid, trackId: track.id, startTick, stream: null, timer: null,
    maxSeconds: punch ? engine.timeMap.duration(punch.startTick, punch.endTick - punch.startTick) : Infinity };
  audioRecording = capture;
  recording = true;
  $('btn-record').classList.add('recording');
  try {
    const deviceId = $('audio-input-device')?.value;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: { ideal: 2 },
      echoCancellation: false, autoGainControl: false, noiseSuppression: false, ...(deviceId && { deviceId: { exact: deviceId } }) } });
    if (audioRecording !== capture || !isCurrent(pid)) { stream.getTracks().forEach(t => t.stop()); return; }
    capture.stream = stream;
    const device = $('audio-input-device');
    if (device && navigator.mediaDevices.enumerateDevices) {
      const inputDevices = await navigator.mediaDevices.enumerateDevices().catch(() => []);
      if (audioRecording !== capture) return;
      device.replaceChildren(new Option('Default audio input', ''));
      for (const input of inputDevices.filter(item => item.kind === 'audioinput')) device.append(new Option(input.label || 'Audio input', input.deviceId));
      device.value = deviceId || '';
    }
    const ctx = engine.ensureCtx();
    await engine._studioWorklet;
    if (audioRecording !== capture) return;
    await preloadProjectAudioBuffers(pid, null, { silent: true, startStep: startTick / STEP_TICKS });
    if (audioRecording !== capture) return;
    const count = Number($('rec-count-in').value) || 0;
    if (count) {
      const { numerator, denominator } = engine.timeMap.meterAtTick(startTick);
      const beat = 60 / engine.timeMap.bpmAtTick(startTick) * 4 / denominator;
      showBanner('Count-in…');
      for (let i = 0; i < count * numerator; i++) engine._click(i % numerator === 0, ctx.currentTime + i * beat);
      await new Promise(resolve => { capture.timer = setTimeout(resolve, count * numerator * beat * 1000); capture.cancelWait = resolve; });
      if (audioRecording !== capture) return;
    }
    await engine.startAudioCapture(stream);
    if (audioRecording !== capture) { await engine.stopAudioCapture(); return; }
    capture.started = true;
    showBanner('Recording audio…');
    await startTransport(startTick / STEP_TICKS);
    if (punch && audioRecording === capture) {
      capture.timer = setTimeout(() => stopTransport(), capture.maxSeconds * 1000);
    }
  } catch (error) {
    if (audioRecording === capture) {
      audioRecording = null;
      recording = false;
      capture.stream?.getTracks().forEach(t => t.stop());
      if (capture.started) await engine.stopAudioCapture();
      $('btn-record').classList.remove('recording');
      showBanner('Audio recording unavailable: ' + error.message, true);
    }
  }
}

async function finishAudioRecording() {
  const capture = audioRecording;
  if (!capture) return;
  audioRecording = null;
  clearTimeout(capture.timer);
  capture.cancelWait?.();
  recording = false;
  $('btn-record')?.classList.remove('recording');
  if (!capture.started) {
    capture.stream?.getTracks().forEach(t => t.stop());
    return;
  }
  try {
    const bytes = await engine.stopAudioCapture(capture.maxSeconds);
    if (bytes && isCurrent(capture.pid)) {
      await enqueueEdit(() => uploadCapturedWav(bytes, 'Recorded Audio.wav', capture.pid, capture.trackId, capture.startTick), capture.pid);
    }
  } catch (error) { showBanner(error.message, true); }
}

// ============================================================================
// Live MIDI Keyboard / Piano Recording (R-armed + ● Rec)
// ============================================================================
function releaseKey(code) {
  heldPads.get(code)?.();
  heldPads.delete(code);
  const ev = heldNotes.get(code);
  if (!ev) return;
  heldNotes.delete(code);
  const end = ticksToSeconds(ev.tick) + (engine.ctx.currentTime - ev.started);
  ev.lengthTicks = Math.max(1, Math.round(engine.timeMap.secondsToTick(end) - ev.tick));
}

function finishRecording() {
  if (audioRecording) return finishAudioRecording();
  if (!recording) return;
  recording = false;
  $('btn-record')?.classList.remove('recording');
  for (const code of heldNotes.keys()) releaseKey(code);
  return flushRecordedMidiNotes();
}

async function flushRecordedMidiNotes() {
  const pid = currentProject?.id;
  const captured = recordedNotesBuffer.filter(ev => ev.pid === pid);
  const expression = hardwareExpression.filter(ev => ev.pid === pid);
  if ((!captured.length && !expression.length) || !pid) return;
  if (recordingFlush) return recordingFlush;
  recordingFlush = enqueueEdit(async () => {
    const commit = captureUndo();
    const groups = new Map();
    for (const ev of captured) {
      if (!groups.has(ev.clipId)) groups.set(ev.clipId, []);
      groups.get(ev.clipId).push(ev);
    }
    for (const ev of expression) {
      if (!groups.has(ev.clipId)) groups.set(ev.clipId, []);
      groups.get(ev.clipId).push(ev);
    }
    const edits = [];
    for (const [clipId, list] of groups) {
      const { trackId, newClip } = list[0];
      const saved = clips.find(c => c.id === clipId && c.track_id === trackId);
      const clip = saved || newClip;
      if (!clip || !tracks.some(t => t.id === trackId)) throw new Error('Recording target no longer exists.');
      let length = clip.length_ticks || 0;
      const ccEvents = [...(clip.cc_events || [])];
      const bends = [...(clip.pitch_bend || [])];
      for (const ev of list.filter(ev => ev.type === 'cc' || ev.type === 'bend')) {
        const rel = Math.max(0, ev.tick - (clip.start_tick || 0));
        const tick = rel + (clip.offset_ticks || 0);
        length = Math.max(length, rel + 1);
        if (ev.type === 'cc') ccEvents.push({ tick, cc: ev.cc, value: ev.value });
        else bends.push({ tick, value: ev.value });
      }
      const noteEdits = list.filter(ev => !ev.type).map(ev => {
        const rel = Math.max(0, ev.tick - (clip.start_tick || 0));
        let start = rel + (clip.offset_ticks || 0);
        if (clip.loop_enabled && clip.loop_length_ticks) start %= clip.loop_length_ticks;
        length = Math.max(length, rel + ev.lengthTicks);
        const record = { id: ev.id, clip_id: clipId, pitch: ev.pitch,
          start_tick: start, length_ticks: ev.lengthTicks, velocity: ev.velocity };
        return { op: 'put', section: 'notes', id: ev.id, record: JSON.stringify(record) };
      });
      const expressionPatch = {};
      if (ccEvents.length !== (clip.cc_events || []).length) expressionPatch.cc_events = ccEvents.sort((a, b) => a.tick - b.tick);
      if (bends.length !== (clip.pitch_bend || []).length) expressionPatch.pitch_bend = bends.sort((a, b) => a.tick - b.tick);
      if (!saved || length > clip.length_ticks || Object.keys(expressionPatch).length) {
        edits.push({ op: 'put', section: 'clips', id: clipId, record: JSON.stringify({ ...clip, length_ticks: length, ...expressionPatch }) });
      }
      for (const edit of noteEdits) edits.push(edit);
    }
    if (!await applyBatches('rec', edits, pid)) return false;
    commit();
    return true;
  }, pid);
  try {
    if (!await recordingFlush) throw new Error('The take was not fully saved.');
    const persisted = new Set(captured);
    recordedNotesBuffer = recordedNotesBuffer.filter(ev => !persisted.has(ev));
    const expressions = new Set(expression);
    hardwareExpression = hardwareExpression.filter(ev => !expressions.has(ev));
    if (isCurrent(pid)) showBanner(`Recorded ${captured.length} MIDI notes.`);
  } catch (err) {
    if (isCurrent(pid)) showBanner(`${err.message} MIDI kept in memory. Press Record to retry.`, true);
  } finally {
    recordingFlush = null;
  }
}

const PAD_KEYS = ['Digit1', 'Digit2', 'Digit3', 'Digit4', 'KeyQ', 'KeyW', 'KeyE', 'KeyR',
  'KeyA', 'KeyS', 'KeyD', 'KeyF', 'KeyZ', 'KeyX', 'KeyC', 'KeyV'];
const PAD_NAMES = ['Kick', 'Sub kick', 'Snare', 'Rim', 'Clap', 'Low tom', 'Closed hat', 'Mid tom',
  'Pedal hat', 'High tom', 'Open hat', 'Stick', 'High kick', 'Crash', 'Snare 2', 'Ride'];
const padLoads = new Map();
const padAssignments = new Map(); // Session kit per track, keyed by MIDI pitch.
let activePad = 0;

function canRecordMidi(track) {
  return track?.kind === 'midi' || track?.kind === 'sampler';
}

function padRef(trackId, pitch, track = tracks.find(t => t.id === trackId)) {
  if (track?.kind === 'sampler' || track?.voice === 'drums') {
    const pad = (track.drum_pads || track.pads)?.find(p => p.note === pitch);
    return pad?.audio_ref_id || null;
  }
  return padAssignments.get(trackId)?.get(pitch) || null;
}

function playLivePad(trackId, pitch, ref, velocity, code) {
  if (!code || !engine.trackMeta.get(trackId)?.pads) return engine.triggerSamplerPad(trackId, pitch, ref, velocity);
  heldPads.get(code)?.();
  heldPads.delete(code);
  const release = engine.triggerSamplerPad(trackId, pitch, ref, velocity, null, null, Infinity);
  if (release) heldPads.set(code, release);
}

function selectPad(index) {
  activePad = index;
  $('pad-select').value = String(index);
  $('pad-sample').value = padRef(selectedTrackId, 36 + index) || '';
  for (const pad of $('pad-grid').children) pad.setAttribute('aria-pressed', String(Number(pad.dataset.index) === index));
}

function renderPads() {
  const track = tracks.find(t => t.id === selectedTrackId);
  const sample = $('pad-sample');
  sample.replaceChildren(new Option('Built-in percussion', ''));
  for (const ref of audioRefs) sample.add(new Option(ref.name || ref.id, ref.id));
  sample.disabled = !track;
  $('pad-track').textContent = track?.name || 'Select a MIDI track';
  $('pad-track').title = $('pad-track').textContent;
  $('pad-status').textContent = recording ? 'Recording MIDI on this track'
    : track?.kind === 'sampler' ? 'Samples saved with the track. Press Record to capture MIDI.'
      : track?.voice === 'drums' ? 'Samples saved for live playback. Use a sampler track for pad sample exports.'
        : 'MIDI pad sample assignments are session-only. Use a sampler track to save them.';
  for (const pad of $('pad-grid').children) {
    const index = Number(pad.dataset.index);
    const ref = audioRefs.find(r => r.id === padRef(selectedTrackId, 36 + index));
    const label = ref ? ref.name || ref.id : track?.drum_pads?.find(p => p.note === 36 + index)?.name || PAD_NAMES[index];
    pad.disabled = !track;
    pad.lastChild.textContent = label;
    pad.title = label + ' · MIDI ' + (36 + index);
  }
  selectPad(activePad);
}

function hitPad(index, code = null, pressure = 0) {
  const tr = tracks.find(t => t.id === selectedTrackId);
  if (!tr) return;
  const pitch = 36 + index;
  const velocity = pressure > 0 ? Math.max(1, Math.round(127 * pressure)) : Number($('pad-velocity').value) || 104;
  liveUntil = Date.now() + 1000;
  playLivePad(tr.id, pitch, padRef(tr.id, pitch), velocity, code);
  if (canRecordMidi(tr)) recordMidiHit(tr, pitch, velocity, code, true);
  selectPad(index);
  const pad = $('pad-grid').children[index];
  pad.dataset.level = velocity > 105 ? 'hard' : velocity > 64 ? 'medium' : 'soft';
  pad.classList.add('hit');
  clearTimeout(pad.flashTimer);
  pad.flashTimer = setTimeout(() => pad.classList.remove('hit'), 130);
  $('pad-status').textContent = pad.title + ' · Velocity ' + velocity;
}

function wirePads() {
  // Build once so playing a pad never replaces the focused button.
  PAD_KEYS.forEach((code, index) => {
    const key = code.at(-1);
    const pad = document.createElement('button');
    pad.type = 'button';
    pad.className = 'drum-pad';
    pad.dataset.index = index;
    const shortcut = document.createElement('kbd');
    shortcut.textContent = key;
    const name = document.createElement('span');
    name.textContent = PAD_NAMES[index];
    pad.append(shortcut, name);
    pad.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      pad.setPointerCapture?.(e.pointerId);
      hitPad(index, 'pointer:' + e.pointerId, e.pointerType === 'pen' ? e.pressure : 0);
    });
    pad.addEventListener('lostpointercapture', e => releaseKey('pointer:' + e.pointerId));
    pad.addEventListener('click', e => { if (!e.detail) hitPad(index); });
    $('pad-grid').append(pad);
    const option = document.createElement('option');
    option.value = index;
    option.textContent = key + ' · ' + PAD_NAMES[index];
    $('pad-select').append(option);
  });
  $('pad-select').addEventListener('change', e => selectPad(Number(e.target.value)));
  $('pad-sample').addEventListener('change', async e => {
    const pid = currentProject?.id;
    const id = selectedTrackId;
    const pitch = 36 + activePad;
    const ref = e.target.value;
    if (!id || !pid) return;
    if (!padAssignments.has(id)) padAssignments.set(id, new Map());
    const kit = padAssignments.get(id);
    const loadKey = id + ':' + pitch;
    const token = Symbol();
    padLoads.set(loadKey, token);
    if (ref) {
      $('pad-status').textContent = 'Loading sample…';
      const result = await preloadProjectAudioBuffers(pid, null, { refIds: [ref], silent: true });
      if (!isCurrent(pid) || result.cancelled || kit !== padAssignments.get(id) || padLoads.get(loadKey) !== token) return;
      if (result.failed.length || !engine.audioBuffers.has(ref)) {
        padLoads.delete(loadKey);
        showBanner(result.failed[0] || 'Sample unavailable. Choose another sample.', true);
        renderPads();
        return;
      }
    }
    const track = tracks.find(t => t.id === id);
    if (track?.kind === 'sampler' || track?.voice === 'drums') {
      const saved = await queueProjectEdits('pad', () => {
        const track = tracks.find(t => t.id === id);
        if (track?.kind !== 'sampler' && track?.voice !== 'drums') return [];
        const drum_pads = (track.drum_pads || []).map(p => ({ ...p }));
        let pad = drum_pads.find(p => p.note === pitch);
        if (!pad) {
          pad = { note: pitch, name: PAD_NAMES[pitch - 36] };
          drum_pads.push(pad);
        }
        if (ref) pad.audio_ref_id = ref;
        else delete pad.audio_ref_id;
        return [{ op: 'put', section: 'tracks', id, record: JSON.stringify({ ...track, drum_pads }) }];
      });
      if (padLoads.get(loadKey) !== token) return;
      padLoads.delete(loadKey);
      if (isCurrent(pid)) {
        renderPads();
        if (!saved) $('pad-status').textContent = 'Pad assignment was not saved. Retry the sample change.';
      }
      return;
    }
    padLoads.delete(loadKey);
    if (ref) kit.set(pitch, ref);
    else kit.delete(pitch);
    rebuildMidiStepIndex();
    renderPads();
    if (isCurrent(pid)) $('pad-status').textContent = 'Sample assigned for this session only. Use a sampler track to save it.';
  });
}

function triggerLiveMidiPitch(pitch, velocity = 104, code = null) {
  const armedId = armedTrackIds.size > 0
    ? [...armedTrackIds][0]
    : (monitorTrackIds.size > 0 ? [...monitorTrackIds][0] : selectedTrackId);
  const tr = tracks.find((t) => t.id === armedId);
  if (!tr) return;
  liveUntil = Date.now() + 1000;
  const ref = padRef(tr.id, pitch, tr);
  if (tr.kind === 'sampler' || (tr.voice === 'drums' && (ref || engine.trackMeta.get(tr.id)?.pads?.has(pitch)))) {
    playLivePad(tr.id, pitch, ref, velocity, code);
  } else engine.playNote(tr.voice || 'synth', pitch, 0.34, velocity, tr.gain ?? 0.8, tr.id);
  if ($('lcd-sr')) $('lcd-sr').textContent = engine.getSampleRateKhz();
  if (dockOpen && dockTab === 'roll') pianoRoll.flashPitches([{ pitch }]);
  recordMidiHit(tr, pitch, velocity, code);
}

function recordMidiHit(tr, pitch, velocity, code, pad = false) {
  if (recording && engine.playing && (pad || armedTrackIds.has(tr.id))) {
    const rawTick = Math.max(0, engine.getFractionalStep() * STEP_TICKS);
    const pid = currentProject.id;
    const tick = Math.round(rawTick);
    const clip = activePattern(tr.id);
    const newClip = !clip && (recordedNotesBuffer.find(ev => ev.pid === pid && ev.trackId === tr.id)?.newClip
      || hardwareExpression.find(ev => ev.pid === pid && ev.trackId === tr.id)?.newClip
      || ensureClipForTrack(tr.id).clip);
    const ev = {
      id: reqId(pad ? 'n-pad' : 'n-rec'), pid, trackId: tr.id, clipId: clip?.id || newClip.id, newClip,
      pitch, tick, velocity, lengthTicks: arrangement.gridTicksAt?.(tick) || STEP_TICKS,
      started: engine.ctx.currentTime,
    };
    recordedNotesBuffer.push(ev);
    if (code) heldNotes.set(code, ev);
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
  onSeekStep: step => commitSeek(Math.round(step * STEP_TICKS)),
  onToggleNote: (pitch, step, existing) => toggleCell(pitch, step, existing),
  onMoveNotes: moves => editSelectedNotes(moves),
  onDeleteNotes: ids => editSelectedNotes(ids.map(id => ({ id })), true),
  onResizeNote: (note, newLengthTicks) => resizeNote(note, newLengthTicks),
  onChangeVelocity: (note, newVelocity) => changeNoteVelocity(note, newVelocity),
  onChangeExpression: (clip, patch) => mutateClip(clip, patch),
  onChangeProbability: (note, probability) => editSelectedNotes([{ id: note.id, probability }]),
  onChangeNoteExpressions: changes => editSelectedNotes(changes),
});

function editSelectedNotes(changes, remove = false) {
  const clipId = pianoRoll.activeClipId;
  return enqueueEdit(async pid => {
    const latest = new Map(notes.filter(n => n.clip_id === clipId).map(n => [n.id, n]));
    const edits = changes.filter(c => latest.has(c.id)).map(change => remove
      ? { op: 'delete', section: 'notes', id: change.id }
      : { op: 'put', section: 'notes', id: change.id,
          record: JSON.stringify({ ...latest.get(change.id), ...change }) });
    if (!edits.length) return;
    const commit = captureUndo();
    if (await applyBatches(remove ? 'delete-notes' : 'move-notes', edits, pid)) commit();
  });
}

function transformClip(action, options) {
  const clip = activePattern(selectedTrackId);
  if (!clip) return showBanner('Select a MIDI pattern to edit.', true);
  return studioAction('midi_transform', action, { clip_id: clip.id, ...options });
}

function syncScaleControls(root, scale) {
  const rootName = String(root || 'C').trim();
  const normalizedRoot = rootName.charAt(0).toUpperCase() + rootName.slice(1).toLowerCase();
  const canonicalRoot = ({ 'D#': 'Eb', 'G#': 'Ab', 'A#': 'Bb', Db: 'C#', Gb: 'F#' })[normalizedRoot] || normalizedRoot;
  const commonScales = ['major', 'minor', 'dorian', 'phrygian', 'lydian', 'mixolydian'];
  const hasMode = (select, mode) => Array.from(select.options || []).some(opt => opt.value === mode);
  const key = ['C', 'C#', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B'].includes(canonicalRoot) ? canonicalRoot : 'C';
  const mode = scale && (!$('roll-scale').options || hasMode($('roll-scale'), scale)) ? scale : 'major';
  for (const prefix of ['roll', 'prod', 'arr']) {
    $(prefix + '-root').value = key;
    const select = $(prefix + '-scale');
    if (prefix === 'roll' || commonScales.includes(mode) || hasMode(select, mode)) select.value = mode;
  }
  pianoRoll.setScale(key, mode);
  $('lcd-key').textContent = `${key} ${mode.slice(0, 3).toUpperCase()}`;
  invalidatePlan();
}

function renderRoll() {
  pianoRoll.setData({
    tracks,
    clips,
    notes,
    selectedTrackId,
    activeClipId: activePattern(selectedTrackId)?.id ?? null,
    totalSteps: rollTotalSteps,
    timeMap: engine.timeMap,
    audioRefs,
    padAssignments,
    chords: markers.filter(marker => marker.kind === 'chord'),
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
    liveUntil = Date.now() + 1000;
    const ref = padRef(trackId, pitch, activeTrack);
    if (activeTrack?.kind === 'sampler' || (activeTrack?.voice === 'drums' && (ref || engine.trackMeta.get(trackId)?.pads?.has(pitch)))) {
      engine.triggerSamplerPad(trackId, pitch, ref, 100);
    } else {
      engine.playNote(activeTrack?.voice || 'synth', pitch, 0.24, 100, activeTrack?.gain ?? 0.8, trackId);
    }
    if ($('lcd-sr')) $('lcd-sr').textContent = engine.getSampleRateKhz();
  }
  const targetClipId = activePattern(trackId)?.id;
  const gridTicks = pianoRoll.gridTicks || STEP_TICKS;
  return queueProjectEdits('cell', () => {
    if (existing) {
      if (existing.clip_id !== targetClipId) return [];
      return [{ op: 'delete', section: 'notes', id: existing.id }];
    }
    const { clip, extraEdit } = ensureClipForTrack(trackId, targetClipId);
    const edits = [];
    const length = gridTicks === STEP_TICKS ? STEP_TICKS * defaultNoteLengthSteps(activeTrack?.voice) : gridTicks;
    const tick = Math.round(step * STEP_TICKS);
    let start = tick + (clip.offset_ticks || 0);
    if (clip.loop_enabled && clip.loop_length_ticks) start %= clip.loop_length_ticks;
    if (extraEdit || tick + length > clip.length_ticks) {
      edits.push({ op: 'put', section: 'clips', id: clip.id,
        record: JSON.stringify({ ...clip, length_ticks: Math.max(clip.length_ticks, tick + length) }) });
    }
    const nid = reqId('n');
    edits.push({ op: 'put', section: 'notes', id: nid, record: JSON.stringify({
      id: nid, clip_id: clip.id, pitch, start_tick: start, length_ticks: length, velocity: 100,
    }) });
    return edits;
  });
}

async function resizeNote(note, newLengthTicks) {
  if (!currentProject || !note) return;
  return queueProjectEdits('nlen', () => {
    const latest = notes.find((n) => n.id === note.id);
    if (!latest) return [];
    return [{ op: 'put', section: 'notes', id: latest.id, record: JSON.stringify({ ...latest, length_ticks: Math.max(1, Math.round(newLengthTicks)) }) }];
  });
}

async function changeNoteVelocity(note, newVelocity) {
  if (!currentProject || !note) return;
  return queueProjectEdits('nvel', () => {
    const latest = notes.find((n) => n.id === note.id);
    if (!latest) return [];
    return [{ op: 'put', section: 'notes', id: latest.id, record: JSON.stringify({ ...latest, velocity: Math.max(1, Math.min(127, Math.round(newVelocity))) }) }];
  });
}

function scheduleForStep(step) {
  return midiStepBuckets.get(step) || [];
}

function syncMonitorQuality() {
  const button = $('btn-monitor-quality');
  if (!button) return;
  const source = monitorQuality === 'source';
  button.textContent = source ? 'Source WAV' : 'Preview';
  button.setAttribute('aria-pressed', String(source));
  button.title = source ? 'Monitoring source WAVs. Switch to fast previews.' : 'Monitoring fast previews. Switch to lossless source WAVs.';
}

function toggleMonitorQuality() {
  const mode = monitorQuality === 'preview' ? 'source' : 'preview';
  const resumeStep = engine.playing ? engine.getFractionalStep() : pendingStartStep;
  stopTakePreview();
  audioGeneration++;
  engine.setMonitorQuality?.(mode);
  monitorQuality = engine.getMonitorQuality?.() || mode;
  engine.clearAudioBuffers();
  arrangement.invalidateStatic?.();
  syncMonitorQuality();
  if (!currentProject) return;
  if (resumeStep !== null) {
    // A quality change requires a cold start with the new representation.
    return startTransport(resumeStep, { restart: true }).catch(err => showBanner(err.message, true));
  }
  preloadMissingAudio(currentProject.id);
}

const getAudioClips = () => ({ clips, tracks });

function commitSeek(tick) {
  pendingScrubTick = null;
  if (arrangement.cursorTick !== tick) arrangement.cursorTick = tick;
  if (currentSelection) arrangement.setSelection(null);
  updateOledCounter(tick);
  const step = tick / STEP_TICKS;
  if (engine.playing || pendingStartStep !== null) {
    return startTransport(step).catch(err => showBanner(err.message, true));
  }
  if (dockOpen && dockTab === 'roll') pianoRoll.setPlayhead(step);
}

function seekPlaying(startStep) {
  const exactMidi = true;
  const warm = typeof engine.seekWarm === 'function' &&
    engine.seekWarm(startStep, scheduleForStep, getAudioClips, { exactMidi }) !== false;
  if (!warm) {
    engine.start(scheduleForStep, startStep, getAudioClips, { exactMidi });
  }
  $('btn-play')?.classList.add('playing');
  preloadMissingAudio(currentProject.id, startStep);
}

async function startTransport(startStep = null, { restart = false } = {}) {
  if (!currentProject) return;
  const resolvedStartStep = startStep !== null
    ? Math.max(0, Number(startStep) || 0)
    : (currentSelection && currentSelection.endTick > currentSelection.startTick
      ? currentSelection.startTick / STEP_TICKS
      : (arrangement.cursorTick || 0) / STEP_TICKS);

  if (engine.playing && startStep !== null && !restart) return seekPlaying(resolvedStartStep);
  engine.ensureCtx();
  const myGen = ++transportGen;
  pendingStartStep = resolvedStartStep;
  try {
    await startColdTransport(currentProject.id, myGen, resolvedStartStep);
  } finally {
    if (myGen === transportGen) pendingStartStep = null;
  }
}

async function startColdTransport(targetPid, myGen, resolvedStartStep) {
  backgroundLoad++;
  engine.stop();

  const { activeClips, priority, allNeeded } = playbackAudio();
  if (allNeeded.size) {
    const startTick = resolvedStartStep * STEP_TICKS;
    const immediateHorizon = startTick + 20 * engine.timeMap.meterAtTick(startTick).ticksPerBar;
    const immediateRefs = new Set(
      activeClips
        .filter((c) => {
          const cs = Number(c.start_tick) || 0;
          const ce = cs + (Number(c.length_ticks) || 0);
          return ce > startTick && cs < immediateHorizon;
        })
        .map((c) => c.audio_ref_id),
    );
    for (const id of priority) immediateRefs.add(id);
    const missingCount = audioRefs.filter(r => immediateRefs.has(r.id) && !hasAudioBuffer(r)).length;
    if (missingCount > 0) {
      showBanner(`Loading ${missingCount} audio stem${missingCount === 1 ? '' : 's'}…`);
      const pre = await preloadProjectAudioBuffers(targetPid, myGen, {
        refIds: immediateRefs,
        startStep: resolvedStartStep,
        onProgress: (done, total) => showBanner(`Loading audio stems (${done}/${total})…`),
      });
      if (pre.cancelled || myGen !== transportGen || !isCurrent(targetPid)) return;
      if (pre.failed.length) showBanner(`Some audio samples failed to load: ${pre.failed.slice(0, 2).join('; ')}`, true);
      else showBanner('');
    }
    preloadMissingAudio(targetPid, resolvedStartStep);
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
    if (dockOpen && dockTab === 'roll') {
      const activeEvents = events.filter((ev) => ev.trackId === selectedTrackId);
      if (activeEvents.length) pianoRoll.flashPitches(activeEvents);
    }
  };

  engine.onEnded = finishRecording;
  engine.start(scheduleForStep, resolvedStartStep, getAudioClips, { exactMidi: true });
  $('btn-play')?.classList.add('playing');
  if ($('lcd-sr')) $('lcd-sr').textContent = engine.getSampleRateKhz();
}

function stopTransport() {
  stopTakePreview();
  transportGen += 1;
  pendingStartStep = null;
  engine.stop();
  $('btn-play')?.classList.remove('playing');
  finishRecording();
  arrangement.setPlayhead(-1);
  if (dockOpen && dockTab === 'roll') pianoRoll.setPlayhead(-1);
}

async function createShowcase() {
  const previousId = currentProject?.id;
  const created = await api('project_create', { name: SHOWCASE_NAME, bpm: SHOWCASE_BPM });
  if (previousId && !isCurrent(previousId)) return;
  await refreshProjects(created.project_id);
  await seedCyberPulseShowcase(created.project_id);
}

async function seedCyberPulseShowcase(targetPid) {
  if (!isCurrent(targetPid) || tracks.length || clips.length || notes.length) return;
  const { batches, data } = buildShowcaseBatches(targetPid);
  const ok = await enqueueEdit(async () => {
    for (const batch of batches) {
      if (!await applyProjectEdits('showcase', () => batch, targetPid)) return false;
    }
    return true;
  }, targetPid);
  if (!ok || !isCurrent(targetPid)) return;
  selectedTrackId = data.defaultTrackId;
  renderTracks();
  syncArrangementView();
  showBanner(`Loaded 5-track "${data.name}" (${data.tracks.length} tracks · ${data.notes.length} notes · 4 bars in D minor). Hit Play!`);
}

async function openPacksDrawer() {
  $('drawer-packs').hidden = false;
  packsManager ??= createPacksManager({
    api, container: $('packs-list'), status: $('packs-status'),
    filters: Object.fromEntries(['all', 'installed', 'commercial', 'research'].map(filter => [filter, $('packs-' + filter)])),
  });
  await packsManager.refresh();
}

async function openInstrumentPicker(track) {
  if (!currentProject) return;
  instrumentTarget = { pid: currentProject.id, trackId: track.id };
  const engineSelect = $('instrument-engine');
  const patchSelect = $('instrument-patch');
  const status = $('instrument-status');
  $('instrument-dialog').showModal?.();
  $('instrument-apply').disabled = true;
  status.textContent = 'Loading library...';
  let catalog;
  try {
    catalog = await api('instrument_action', { action: 'catalog' });
  } catch (error) {
    status.textContent = error.message;
    return;
  }
  if (instrumentTarget?.trackId !== track.id || !isCurrent(instrumentTarget.pid)) return;
  const patches = [...(catalog.patches || [])];
  let offset = catalog.next_offset;
  while (offset != null && isCurrent(instrumentTarget.pid)) {
    try {
      const page = await api('instrument_action', { action: 'catalog', offset });
      patches.push(...(page.patches || []));
      if (page.next_offset === offset) break;
      offset = page.next_offset;
    } catch { break; }
  }
  engineSelect.value = track.instrument?.engine || (track.kind === 'sampler' ? 'sampler' : 'native_va');
  const renderPatches = () => {
    patchSelect.replaceChildren();
    const engine = engineSelect.value;
    const list = engine === 'native_va' ? (catalog.native_va_presets || []).map(id => ({ patch_id: id, name: id.replaceAll('_', ' ') }))
      : patches.filter(patch => patch.engine === engine);
    if (engine !== 'native_va') patchSelect.append(new Option('Default patch', ''));
    for (const patch of list) patchSelect.append(new Option(patch.name, patch.patch_id));
    if (engine === track.instrument?.engine && track.instrument.patch_id) patchSelect.value = track.instrument.patch_id;
    const ready = catalog.engines?.find(item => item.engine === engine);
    status.textContent = ready?.available === false ? 'Install the required pack in Packs & Libraries.' : '';
    $('instrument-apply').disabled = ready?.available === false;
  };
  engineSelect.onchange = renderPatches;
  renderPatches();
}

function assignInstrument(trackId, engineName, preset) {
  if (!currentProject) return;
  return studioAction('instrument_action', 'assign', { track_id: trackId, engine: engineName, ...(preset && { patch_id: preset }) });
}

function editClipGroup(action, selected, value) {
  const ids = new Set(selected.map(clip => clip.id));
  return queueProjectEdits('clip-group', () => {
    const group = clips.filter(clip => ids.has(clip.id));
    const delta = action === 'move' ? Math.max(-Math.min(...group.map(c => c.start_tick || 0)), typeof value === 'number' ? value : value.delta) : 0;
    const edits = [];
    for (const clip of group) {
      if (action === 'delete') {
        for (const note of notes.filter(n => n.clip_id === clip.id)) edits.push({ op: 'delete', section: 'notes', id: note.id });
        edits.push({ op: 'delete', section: 'clips', id: clip.id });
        continue;
      }
      const patch = action === 'move' ? { start_tick: (clip.start_tick || 0) + delta,
        ...(value?.originTrackId === clip.track_id && { track_id: value.trackId }) }
        : action === 'gain' ? { gain_db: Math.max(-36, Math.min(12, (clip.gain_db || 0) + value)) }
        : { muted: Boolean(value) };
      edits.push({ op: 'put', section: 'clips', id: clip.id, record: JSON.stringify({ ...clip, ...patch }) });
    }
    if (action === 'delete' && arrangement.editMode === 'shuffle') {
      for (const clip of clips.filter(c => !ids.has(c.id))) {
        const shift = group.filter(c => c.track_id === clip.track_id && (c.start_tick || 0) + c.length_ticks <= (clip.start_tick || 0))
          .reduce((sum, c) => sum + c.length_ticks, 0);
        if (shift) edits.push({ op: 'put', section: 'clips', id: clip.id, record: JSON.stringify({ ...clip, start_tick: Math.max(0, (clip.start_tick || 0) - shift) }) });
      }
    }
    if (action === 'move' && value?.shuffle && group.length === 1) {
      const moved = group[0];
      const target = (moved.start_tick || 0) + delta;
      const from = moved.start_tick || 0;
      for (const clip of clips.filter(c => c.id !== moved.id && c.track_id === value.trackId)) {
        const start = clip.start_tick || 0;
        const shift = value.trackId === moved.track_id && target > from && start >= from + moved.length_ticks && start < target ? -moved.length_ticks
          : target < from && start >= target && start < from ? moved.length_ticks : 0;
        if (shift) edits.push({ op: 'put', section: 'clips', id: clip.id, record: JSON.stringify({ ...clip, start_tick: Math.max(0, start + shift) }) });
      }
    }
    return edits;
  });
}

function promoteTakeRange(take, start, end) {
  return queueProjectEdits('take-comp', () => {
    const source = clips.find(clip => clip.id === take.id);
    if (!source?.audio_ref_id) return [];
    const edits = [];
    const put = record => edits.push({ op: 'put', section: 'clips', id: record.id, record: JSON.stringify(record) });
    const fade = Math.min(60, Math.floor((end - start) / 4));
    for (const clip of clips.filter(c => c.track_id === source.track_id && c.take_group_id === source.take_group_id && !c.muted)) {
      const cs = clip.start_tick || 0;
      const ce = cs + clip.length_ticks;
      if (cs >= end || ce <= start) continue;
      put({ ...clip, muted: true });
      if (cs < start) put({ ...clip, id: reqId('comp-left'), length_ticks: Math.min(ce, start + fade) - cs, fade_out_ticks: fade, take_group_id: source.take_group_id });
      if (ce > end) {
        const rs = Math.max(cs, end - fade);
        put({ ...clip, id: reqId('comp-right'), start_tick: rs, length_ticks: ce - rs, offset_ticks: (clip.offset_ticks || 0) + rs - cs, fade_in_ticks: fade });
      }
    }
    put({ ...source, id: reqId('comp'), name: source.name || 'Comp', muted: false, start_tick: start, length_ticks: end - start,
      offset_ticks: (source.offset_ticks || 0) + start - (source.start_tick || 0), fade_in_ticks: fade, fade_out_ticks: fade });
    return edits;
  });
}

// ============================================================================
// Pro Tools Arrangement Timeline Instance
// ============================================================================
const arrangement = new ArrangementTimeline($('arrange-canvas'), $('arrange-scroll'), {
  minimapCanvas: $('arrange-minimap'),
  onScrubTick: tick => { pendingScrubTick = tick; },
  onViewChange: () => syncZoomReadout(),
  onSeekTick: commitSeek,
  onSeekBar: bar => commitSeek(engine.timeMap.barToTick(bar)),
  onSelectTrack: (trackId) => {
    selectedTrackId = trackId;
    renderTracks();
    syncArrangementView();
    if (dockOpen && dockTab === 'roll') {
      renderRoll();
      pianoRoll.scrollToCenterNotes();
    }
  },
  onSelectClip: (clip) => {
    selectedClipId = clip?.id || null;
    updateClipInspectorBar();
    if (dockOpen && dockTab === 'roll') renderRoll();
  },
  onOpenMidiClip: (clip) => {
    selectedTrackId = clip.track_id;
    selectedClipId = clip.id;
    renderTracks();
    syncArrangementView();
    setDock(true, 'roll');
  },
  onMutateClip: (clip, patch) => mutateClip(clip, patch),
  onGroupEdit: editClipGroup,
  onSpotClip: clip => {
    spotClip = clip;
    $('spot-tick').value = String(clip.start_tick || 0);
    $('spot-dialog').showModal?.();
  },
  onCompTakeRange: promoteTakeRange,
  onStretchClip: (clip, patch) => mutateClip(clip, { ...patch, offset_ticks: clip.offset_ticks || 0,
    warp: { ...clip.warp, enabled: true, time_ratio: (clip.warp?.time_ratio || 1) * patch.length_ticks / clip.length_ticks } }),
  onLaneLayout: rows => rows.forEach((row, index) => {
    const rule = studioRule('#tracks-list > :nth-child(' + (index + 1) + ')');
    if (rule) {
      rule.height = (row.bottom - row.top) + 'px';
      rule.gridTemplateRows = arrangement.laneHeight + 'px';
    }
  }),
  onEditTempoMeter: tick => {
    meterEditTick = tick;
    const meter = engine.timeMap.meterAtTick(tick);
    $('tempo-edit-bpm').value = String(Math.round(engine.timeMap.bpmAtTick(tick)));
    $('meter-numerator').value = String(meter?.numerator || 4);
    $('meter-denominator').value = String(meter?.denominator || 4);
    $('tempo-meter-dialog').showModal?.();
  },
  onSplitClip: (clip, splitTick) => splitClipAtTick(clip, splitTick),
  onSelectionChange: (sel) => updateSelectionOled(sel),
  onLoopChange: (region) => {
    loopRegion = region;
    if (region && region.endTick > region.startTick) {
      engine.setLoopRegion(region.startTick / STEP_TICKS, region.endTick / STEP_TICKS);
      engine.loop = true;
      $('btn-loop')?.classList.add('loop-on');
      showBanner(`Loop region set: ${formatBarBeatTick(region.startTick, engine.timeMap)} → ${formatBarBeatTick(region.endTick, engine.timeMap)}`);
    } else {
      engine.setLoopRegion(0, 0);
    }
    engine.resyncPlayingClips();
  },
  onAddMarker: ({ tick, kind }) => addMarkerFlag(tick, kind),
  onScrollVertical: (top) => {
    const list = $('tracks-list');
    if (list) list.scrollTop = top;
  },
  getPeaks: (audioRefId, bins) => engine.getWaveformPeaks(audioRefId, bins),
  onEditAutomation: async ({ trackId, param, tick, value, remove, curve }) => {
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
        const shape = curve || pts.find(p => p.tick === tick)?.curve || 'linear';
        pts = pts.filter((p) => p.tick !== tick);
        pts.push({ tick, value, curve: shape });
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
        const commit = captureUndo();
        await api('automation_set', payload);
        commit();
        await reloadProject(targetPid);
      } catch (err) {
        showBanner(err.message, true);
      }
    });
  },
});

function setEditModeUI(mode) {
  arrangement.setEditMode(mode);
  for (const name of ['grid', 'slip', 'shuffle', 'spot']) $('btn-mode-' + name)?.classList.toggle('active', mode === name);
}

function setToolUI(tool) {
  arrangement.setTool(tool);
  document.querySelectorAll('.pt-tool-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tool === tool);
  });
}

function downloadBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}

const MAX_BROWSER_MIX_BYTES = 96 * 1024 * 1024;

function showMixOnDisk(mix) {
  const path = mix.resolved_path || mix.path;
  const bytes = mix.file_size_bytes;
  const size = bytes >= 1024 ** 3 ? (bytes / 1024 ** 3).toFixed(2) + ' GiB' : (bytes / 1024 ** 2).toFixed(2) + ' MiB';
  const location = mix.resolved_path ? 'on disk at' : 'in the app folder at';
  const message = `Mix saved ${location} ${path} (${size}, ${bytes} bytes). Render a shorter range for a browser download up to 96 MiB.`;
  $('arr-render-result').textContent = message;
  showBanner(message);
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.className = 'mini-btn';
  copy.textContent = 'Copy path';
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(path);
      copy.textContent = 'Copied';
    } catch {
      const input = document.createElement('input');
      input.className = 'field mix-path';
      input.readOnly = true;
      input.value = path;
      input.setAttribute('aria-label', 'Rendered file path. Copy the selected text.');
      copy.replaceWith(input);
      input.focus();
      input.select();
    }
  });
  $('banner').append(copy);
}

async function downloadMix() {
  const mix = lastMix;
  if (!mix || downloading || !isCurrent(mix.pid)) return;
  if (mix.file_size_bytes > MAX_BROWSER_MIX_BYTES) return showMixOnDisk(mix);
  downloading = true;
  $('btn-download-mix').disabled = true;
  $('btn-render').disabled = true;
  $('btn-arr-render').disabled = true;
  try {
    const chunks = [];
    let offset = 0;
    let total = mix.file_size_bytes;
    let lastPercent = -1;
    do {
      const page = await api('audio_read', {
        project_id: mix.pid, relative_path: mix.path, offset, limit: 25500, preview: false,
      });
      if (mix !== lastMix || !isCurrent(mix.pid)) return;
      if (page.total_bytes > MAX_BROWSER_MIX_BYTES) {
        mix.file_size_bytes = page.total_bytes;
        mix.resolved_path = page.resolved_path || mix.resolved_path;
        return showMixOnDisk(mix);
      }
      total ??= page.total_bytes;
      if (!Number.isSafeInteger(total) || total <= 0 || total !== page.total_bytes) {
        throw new Error('The mix size changed. Render again before downloading.');
      }
      const raw = atob(page.base64);
      const bytes = new Uint8Array(raw.length);
      for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
      if (!bytes.length || page.next_offset !== offset + bytes.length
          || page.next_offset > total || page.done !== (page.next_offset === total)) {
        throw new Error('Incomplete mix download. Retry Download Mix.');
      }
      chunks.push(bytes);
      offset = page.next_offset;
      const percent = Math.floor(100 * offset / total);
      if (percent !== lastPercent) showBanner(`Downloading mix · ${percent}%`);
      lastPercent = percent;
    } while (offset < total);
    const name = mix.path.split('/').pop();
    const type = /\.flac$/i.test(name) ? 'audio/flac' : 'audio/wav';
    downloadBlob(new Blob(chunks, { type }), name);
    showBanner(`Download requested for ${name}.`);
  } catch (err) {
    if (mix === lastMix) showBanner(err.message, true);
  } finally {
    downloading = false;
    $('btn-download-mix').disabled = !lastMix;
    $('btn-render').disabled = false;
    $('btn-arr-render').disabled = false;
  }
}

// The host can refresh the project during a render. Capture scalars, never a
// reference to the live selection, and resolve queued write revisions at dispatch.
function producerContext() {
  return Object.freeze({ projectId: currentProject.id, revision: currentProject.revision });
}

function producerWrite(projectId, action, params) {
  return enqueueEdit(async () => {
    const context = producerContext();
    try {
      const result = await api('producer_session', {
        project_id: context.projectId, expected_revision: context.revision,
        request_id: reqId(action), action, ...params,
      }, { timeoutMs: 600000 });
      if (!isCurrent(projectId)) return;
      if (action === 'generate_takes') {
        selectedTrackId = result.track_id;
        selectedClipId = result.active_clip_id;
      }
      if (await reloadProject(projectId)) return result;
    } catch (err) {
      if (err.code === 'daw.revision_conflict') await reloadProject(projectId);
      throw err;
    }
  }, projectId);
}

function invalidatePlan() {
  planVersion++;
  $('prod-plan-preview').hidden = true;
  $('prod-out').textContent = '';
}

function planList(items) {
  if (!Array.isArray(items)) return String(items ?? '—');
  return items.map(item => typeof item === 'object' && item
    ? item.name || item.label || item.chord || item.title || item.id || item.role
    : item).filter(Boolean).join(' · ') || '—';
}

function renderPlan(plan) {
  const preview = $('prod-plan-preview');
  preview.replaceChildren();
  for (const [label, items] of [
    ['Buses', plan.buses], ['Aux returns', plan.aux_returns], ['Tracks', plan.tracks],
    ['Markers', plan.markers], ['Chords', plan.chords], ['Preserved tracks', plan.preserved_tracks],
  ]) {
    const heading = document.createElement('b');
    const value = document.createElement('span');
    heading.textContent = label;
    value.textContent = planList(items);
    preview.append(heading, value);
  }
  preview.hidden = false;
  preview.scrollIntoView?.({ block: 'nearest' });
}

async function buildSession(commit) {
  if (!isCurrent(currentProject?.id) || !$('prod-bars').reportValidity()) return;
  const { projectId, revision } = producerContext();
  const prompt = $('prod-brief').value.trim();
  const params = {
    style: $('prod-style').value, bars: Number($('prod-bars').value) || 32,
    root: $('prod-root').value, scale: $('prod-scale').value, bpm: currentProject.bpm,
    ...(prompt && { prompt }),
  };
  const out = $('prod-out');
  const version = ++planVersion;
  $('btn-prod-plan').disabled = $('btn-prod-commit').disabled = true;
  out.textContent = commit ? 'Building session…' : 'Planning session…';
  try {
    if (commit) {
      const result = await producerWrite(projectId, 'commit', params);
      if (!result || !isCurrent(projectId)) return;
      invalidatePlan();
      out.textContent = result.summary || 'Studio session built.';
    } else {
      const plan = await api('producer_session', { action: 'plan', project_id: projectId, ...params }, { timeoutMs: 600000 });
      if (!isCurrent(projectId)) return;
      if (version !== planVersion || revision !== currentProject.revision) {
        out.textContent = 'Settings or project changed. Preview again.';
        return;
      }
      renderPlan(plan);
      out.textContent = plan.summary || '';
    }
  } catch (err) {
    if (isCurrent(projectId)) out.textContent = err.message;
  } finally {
    $('btn-prod-plan').disabled = $('btn-prod-commit').disabled = false;
  }
}

function keyText(data) {
  const mode = String(data.key_mode || '').toLowerCase();
  return [data.key_root, mode === 'minor' || mode === 'major' ? mode.slice(0, 3) : mode]
    .filter(Boolean).join(' ');
}

function analysisText(data) {
  return [
    data.bpm_estimate > 0 && `${Math.round(data.bpm_estimate)} BPM`,
    data.key_root && keyText(data), data.predicted_role,
    Number.isFinite(data.integrated_lufs) && `${data.integrated_lufs.toFixed(1)} LUFS`,
  ].filter(Boolean).join(' · ') || 'No analysis available';
}

async function analyzeClip() {
  if (!isCurrent(currentProject?.id)) return;
  const { projectId } = producerContext();
  const clip = clips.find(c => c.id === selectedClipId && c.audio_ref_id);
  if (!clip) return showBanner('Select an audio clip to analyze.', true);
  const { id, audio_ref_id } = clip;
  const stillSelected = () => isCurrent(projectId)
    && selectedClipId === id && clips.some(c => c.id === id && c.audio_ref_id === audio_ref_id);
  $('btn-analyze-clip').disabled = $('btn-dock-analyze').disabled = true;
  $('prod-analysis').textContent = 'Analyzing…';
  try {
    const data = await enqueueEdit(async () => {
      if (!stillSelected()) return;
      try {
        const result = await api('media_analyze', {
          project_id: projectId, audio_ref_id, save_to_ref: true,
          expected_revision: currentProject.revision, request_id: reqId('ana'),
        }, { timeoutMs: 600000 });
        if (await reloadProject(projectId)) return result;
      } catch (err) {
        if (err.code === 'daw.revision_conflict') await reloadProject(projectId);
        throw err;
      }
    }, projectId);
    if (!data || !stillSelected()) return;
    clipAnalyses.set(audio_ref_id, data);
    updateClipInspectorBar();
    if (data.key_root && data.key_confidence >= 0.7) {
      $('lcd-key').textContent = [data.key_root, data.key_mode?.slice(0, 3).toUpperCase()].filter(Boolean).join(' ');
    }
  } catch (err) {
    if (stillSelected()) {
      updateClipInspectorBar();
      showBanner(err.message, true);
    }
  } finally {
    $('btn-analyze-clip').disabled = $('btn-dock-analyze').disabled = false;
  }
}

function stopTakePreview() {
  const previous = takePreview;
  takePreview = null; // Also cancels a pending decode.
  if (!previous) return;
  previous.button.setAttribute('aria-pressed', 'false');
  previous.button.textContent = 'Audition';
  if (previous.source) {
    previous.source.onended = null;
    previous.source.stop();
    previous.source.disconnect();
  }
}

async function auditionTake(projectId, candidate, button) {
  if (!isCurrent(projectId)) return;
  const same = takePreview?.button === button;
  stopTakePreview();
  if (same) return;
  const preview = { button };
  takePreview = preview;
  button.textContent = 'Loading…';
  button.setAttribute('aria-pressed', 'true');
  try {
    const ctx = engine.ensureCtx();
    const ref = audioRefs.find(r => r.id === candidate.audio_ref_id) || { id: candidate.audio_ref_id };
    const buffer = await engine.loadAudioBuffer(
      ref,
      (audio_ref_id, offset) => api('audio_read', {
        project_id: projectId, audio_ref_id, offset, limit: 25500, preview: monitorQuality === 'preview',
      }),
      playbackAudio().allNeeded,
    );
    if (preview !== takePreview || !isCurrent(projectId)) return;
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(engine.masterGain || ctx.destination);
    source.onended = () => {
      source.disconnect();
      if (takePreview === preview) {
        preview.source = null;
        stopTakePreview();
      }
    };
    source.start();
    preview.source = source;
    button.textContent = 'Stop';
  } catch (err) {
    if (preview !== takePreview) return;
    stopTakePreview();
    if (isCurrent(projectId)) showBanner(err.message, true);
  }
}

function renderTakes(projectId, result, activeRef = null) {
  const cards = $('dock-take-cards');
  stopTakePreview();
  cards.replaceChildren();
  cards.hidden = false;
  const candidates = [...result.candidates].sort((a, b) => a.rank - b.rank);
  const selected = activeRef || clips.find(c => c.id === result.active_clip_id)?.audio_ref_id
    || candidates[0]?.audio_ref_id;
  const out = $('dock-ai-out');
  for (const take of candidates) {
    const card = document.createElement('div');
    card.className = 'take-card';
    const active = take.audio_ref_id === selected;
    card.classList.toggle('active', active);
    const rank = document.createElement('strong');
    rank.className = 'take-rank';
    rank.textContent = `#${take.rank}`;
    const score = document.createElement('span');
    score.textContent = `${take.score ?? '—'}/100`;
    score.title = take.scoring_mode || 'Musical score';
    const details = document.createElement('span');
    details.className = 'mono';
    details.textContent = analysisText(take);
    const audition = document.createElement('button');
    const use = document.createElement('button');
    audition.type = use.type = 'button';
    audition.className = use.className = 'mini-btn';
    audition.textContent = 'Audition';
    audition.setAttribute('aria-pressed', 'false');
    audition.addEventListener('click', () => auditionTake(projectId, take, audition));
    use.textContent = 'Use Take';
    use.setAttribute('aria-pressed', String(active));
    use.addEventListener('click', async () => {
      if (!isCurrent(projectId)) return;
      stopTakePreview();
      use.disabled = true;
      try {
        const promoted = await producerWrite(projectId, 'promote_take', {
          active_clip_id: result.active_clip_id, audio_ref_id: take.audio_ref_id,
        });
        if (!promoted || !isCurrent(projectId)) return;
        renderTakes(projectId, result, take.audio_ref_id);
      } catch (err) {
        if (isCurrent(projectId)) showBanner(err.message, true);
      } finally {
        use.disabled = false;
      }
    });
    card.append(rank, score, audition, use, details);
    cards.append(card);
    if (active) {
      labs.setLastWav(take.relative_path);
      const engineLabel = { synth_kit: 'Synth Kit', ace_step: 'ACE-Step' }[result.engine_used];
      out.textContent = `Using #${take.rank} · ${engineLabel || result.engine_used || 'Auto'} · ${candidates.length} takes`;
    }
  }
  if (!activeRef) cards.firstElementChild?.scrollIntoView({ block: 'nearest' });
}

async function splitAudio(projectId, clipId, audioRefId, startTick, quality) {
  const result = await api('stem_split', {
    project_id: projectId, mute_source_clip_id: clipId, audio_ref_id: audioRefId,
    start_tick: startTick, place_on_tracks: true, quality_mode: quality,
  }, { timeoutMs: 600000 });
  if (!await reloadProject(projectId)) return;
  const name = {
    instant_dsp: 'Instant DSP', studio_htdemucs: 'Studio HTDemucs', premium_roformer: 'Premium BS-RoFormer',
  }[result.separator_used] || result.separator_used;
  const separator = name ? ' · ' + name : '';
  const message = `Split into ${result.stems.length} stems${separator}`;
  showBanner(message);
  return message;
}

function wireEvents() {
  // The separate engine catalogue constructs a styled preset selector. Keep
  // the mounted control on the same external stylesheet as the other fields.
  const engines = $('engines-list');
  if (engines && typeof MutationObserver === 'function') {
    new MutationObserver(() => {
      for (const preset of engines.querySelectorAll('select[aria-label="SoundFont preset"][style]')) {
        preset.removeAttribute('style');
      }
    }).observe(engines, { childList: true });
  }
  wireTrackTools();
  wirePads();
  $('roll-grid').addEventListener('change', e => pianoRoll.setGridDivision(Number(e.target.value)));
  for (const prefix of ['roll', 'prod', 'arr']) {
    for (const field of ['root', 'scale']) {
      $(prefix + '-' + field).addEventListener('change', () => {
        const scale = field === 'root' ? $('roll-scale').value || $(prefix + '-scale').value : $(prefix + '-scale').value;
        syncScaleControls($(prefix + '-root').value, scale);
      });
    }
  }
  $('btn-quantize').addEventListener('click', () => transformClip('quantize', {
    grid_ticks: Number($('roll-grid').value) || STEP_TICKS, strength: 1,
    swing: Math.min(75, Math.max(0, Number($('roll-swing').value) || 0)) / 100,
  }));
  $('btn-vel-shape').addEventListener('click', () => transformClip('velocity_curve', { curve: 0.8 }));
  $('btn-humanize').addEventListener('click', () => transformClip('humanize', { timing_ticks: 8, velocity_range: 6 }));
  $('btn-scale-snap').addEventListener('click', () => transformClip('scale_snap', {
    root: $('roll-root').value, scale: $('roll-scale').value,
  }));
  $('btn-oct-down').addEventListener('click', () => transformClip('transpose', { semitones: -12 }));
  $('btn-oct-up').addEventListener('click', () => transformClip('transpose', { semitones: 12 }));
  $('project-select').addEventListener('change', async event => {
    const targetPid = event.target.value;
    stopTakePreview();
    try {
      await loadProject(targetPid);
    } catch (err) {
      if ($('project-select').value !== targetPid) return;
      $('project-select').value = currentProject?.id || '';
      showBanner(err.message, true);
    }
  });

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
  $('marker-popover').addEventListener('submit', confirmMarker);
  $('marker-cancel').addEventListener('click', () => closeMarker());
  $('marker-popover').addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMarker();
    } else if (event.key === 'Enter' && event.target.tagName !== 'BUTTON' && !event.isComposing) {
      event.preventDefault();
      $('marker-popover').requestSubmit();
    }
  });
  $('btn-add-marker-flag')?.addEventListener('click', () => addMarkerFlag(arrangement.cursorTick || 0, 'section'));
  $('btn-add-chord-flag')?.addEventListener('click', () => addMarkerFlag(arrangement.cursorTick || 0, 'chord'));

  // Edit History & Clip Action Toolbar
  $('btn-undo')?.addEventListener('click', () => applySnapshot('undo'));
  $('btn-redo')?.addEventListener('click', () => applySnapshot('redo'));
  $('btn-split-now')?.addEventListener('click', () => {
    const clip = clips.find((c) => c.id === selectedClipId)
      || clips.find((c) => c.track_id === selectedTrackId && arrangement.cursorTick > (c.start_tick || 0) && arrangement.cursorTick < (c.start_tick || 0) + (c.length_ticks || 0));
    if (!clip) {
      showBanner('Select a clip and position the playhead inside it to split.');
      return;
    }
    splitClipAtTick(clip, arrangement.cursorTick);
  });
  $('btn-dup-clip')?.addEventListener('click', () => duplicateSelectedClip());
  $('btn-del-clip')?.addEventListener('click', () => deleteSelectedClip());

  $('btn-clip-loop')?.addEventListener('click', () => {
    const clip = clips.find((c) => c.id === selectedClipId);
    if (!clip) return;
    const patch = { loop_enabled: !clip.loop_enabled };
    if (patch.loop_enabled && !clip.loop_length_ticks) {
      const ref = audioRefs.find(r => r.id === clip.audio_ref_id);
      patch.loop_length_ticks = Math.round(ref?.bars * engine.timeMap.meterAtTick(clip.start_tick || 0).ticksPerBar) || clip.length_ticks;
    }
    mutateClip(clip, patch);
  });
  $('btn-clip-rev')?.addEventListener('click', () => {
    const clip = clips.find((c) => c.id === selectedClipId);
    if (clip && clip.audio_ref_id) mutateClip(clip, { reverse: !clip.reverse });
  });

  $('btn-analyze-clip').addEventListener('click', analyzeClip);
  $('btn-dock-analyze').addEventListener('click', analyzeClip);
  $('btn-stem-split-sel').addEventListener('click', async () => {
    if (!isCurrent(currentProject?.id)) return;
    const clip = clips.find(c => c.id === selectedClipId && c.audio_ref_id);
    if (!clip) return showBanner('Select an audio clip first to split stems.', true);
    const projectId = currentProject.id;
    $('btn-stem-split-sel').disabled = true;
    showBanner(`Splitting "${clip.name || clip.audio_ref_id}" into stems…`);
    try {
      await splitAudio(projectId, clip.id, clip.audio_ref_id, clip.start_tick || 0, $('stem-quality-mode').value || 'auto');
    } catch (err) {
      if (isCurrent(projectId)) showBanner(`Stem split failed: ${err.message}`, true);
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
  for (const t of dockTabs) {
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
    await editRack(activeTrack.id, chain => {
      chain.push({ type, params: defaultParamsFor(type), enabled: true });
    });
  });

  // Dock Panel 4: session builder and ranked takes.
  for (const id of ['prod-style', 'prod-bars', 'prod-root', 'prod-scale', 'prod-brief']) {
    $(id).addEventListener('input', invalidatePlan);
  }
  $('btn-prod-plan').addEventListener('click', () => buildSession(false));
  $('btn-prod-commit').addEventListener('click', () => buildSession(true));
  $('dock-ai-takes').addEventListener('change', () => {
    const ranked = Number($('dock-ai-takes').value) > 1;
    $('dock-ai-engine').disabled = !ranked;
    if (!ranked) $('dock-ai-engine').value = 'auto';
    $('dock-ai-single').hidden = ranked;
    $('dock-ai-ranked').hidden = !ranked;
    $('btn-dock-ai-gen').textContent = ranked ? 'Generate & Rank' : 'Generate & Place';
  });
  $('btn-dock-ai-gen').addEventListener('click', async () => {
    if (!isCurrent(currentProject?.id) || !$('dock-ai-dur').reportValidity()) return;
    const out = $('dock-ai-out');
    const prompt = $('dock-ai-prompt').value.trim().slice(0, 1000);
    if (!prompt) {
      out.textContent = 'Enter a musical prompt first.';
      return;
    }
    const numTakes = Number($('dock-ai-takes').value) || 1;
    const seconds = Number($('dock-ai-dur').value) || 30;
    const duration = numTakes >= 2 ? Math.max(8, Math.min(120, Math.round(seconds))) : seconds;
    const bpm = currentProject.bpm || 128;
    const autoSplit = $('dock-ai-autosplit').checked;
    const quality = $('stem-quality-mode').value || 'auto';
    const projectId = currentProject.id;
    const params = {
      prompt, duration_seconds: duration, bpm,
      start_tick: Math.max(0, Math.round(arrangement.cursorTick || 0)),
    };
    $('btn-dock-ai-gen').disabled = true;
    stopTakePreview();
    const cards = $('dock-take-cards');
    cards.hidden = true;
    out.textContent = numTakes > 1 ? `Generating and ranking ${numTakes} takes…` : `Rendering ${duration}s with ACE-Step…`;
    try {
      if (numTakes > 1) {
        const result = await producerWrite(projectId, 'generate_takes', {
          ...params, bars: Math.max(2, Math.min(16, Math.round(duration / ((4 * 60) / bpm)))),
          num_takes: numTakes, engine: $('dock-ai-engine').value || 'auto',
          root: $('prod-root').value, scale: $('prod-scale').value,
        });
        if (result && isCurrent(projectId)) renderTakes(projectId, result);
        return;
      }
      const r = await api('ace_flash_render', {
        ...params, project_id: projectId, lyrics: '[Instrumental]',
      }, { timeoutMs: 600000 });
      if (!isCurrent(projectId)) return;
      cards.replaceChildren();
      labs.setLastWav(r.relative_path);
      if (autoSplit && r.audio_ref_id && r.clip_id) {
        out.textContent = 'Rendered clip. Splitting stems…';
        try {
          const message = await splitAudio(projectId, r.clip_id, r.audio_ref_id, r.start_tick ?? params.start_tick, quality);
          if (message) out.textContent = message;
        } catch (err) {
          // Rendering already committed the master, even if separation failed.
          if (await reloadProject(projectId)) out.textContent = `Clip placed. Auto-Split failed: ${err.message}`;
        }
      } else if (await reloadProject(projectId)) {
        out.textContent = `Placed ${r.duration_s || duration}s clip on track ${r.track_id}.`;
      }
    } catch (err) {
      if (isCurrent(projectId)) out.textContent = err.message;
    } finally {
      cards.hidden = false;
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
      if (!await reloadProject(dropPayload.project_id)) return;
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
      if (!await reloadProject(payload.project_id)) return;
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
          if (!await reloadProject(targetPid)) return;
          return;
        } catch (err) {
          if (attempt === 0 && (err.code === 'daw.revision_conflict' || /revision/i.test(err.message || ''))) {
            if (!await reloadProject(targetPid)) return;
            continue;
          }
          throw err;
        }
      }
    });
    if (!res || currentProject?.id !== targetPid) return;
    syncScaleControls(root, scale);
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
      if (!await reloadProject(targetPid)) return;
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

  const bitDepth = () => {
    $('arr-depth-24').disabled = false;
    const depth = $('arr-render-depth');
    const flac = $('arr-render-fmt').value === 'flac';
    $('arr-depth-32').disabled = flac;
    if (flac && depth.value === '32') depth.value = '24';
    return [24, 32].includes(Number(depth.value)) ? Number(depth.value) : 16;
  };
  $('arr-render-fmt').addEventListener('change', bitDepth);
  bitDepth();
  $('btn-export-stems').addEventListener('click', async () => {
    if (!currentProject) return;
    $('btn-export-stems').disabled = true;
    $('arr-render-result').textContent = 'Exporting stems…';
    try {
      await trackAction('export_stems', {
        bit_depth: bitDepth(), sample_rate: Number($('arr-render-sr')?.value) || 44100,
      });
    } finally {
      $('btn-export-stems').disabled = false;
    }
  });
  $('btn-render').addEventListener('click', () => exportMix(false));
  $('btn-download-mix').addEventListener('click', downloadMix);
  $('arrangement-render-form')?.addEventListener('submit', e => {
    e.preventDefault();
    exportMix(true);
  });

  async function exportMix(useRange) {
    if (!currentProject || $('btn-render').disabled || downloading) return;
    const targetPid = currentProject.id;
    const out = $('arr-render-result');
    const report = (message, danger = false) => {
      if (!isCurrent(targetPid)) return;
      out.textContent = message;
      showBanner(message, danger);
    };
    const basePayload = {
      project_id: targetPid,
      format: $('arr-render-fmt').value,
      bit_depth: bitDepth(),
      sample_rate: Number($('arr-render-sr').value) || 44100,
      master_gain: engine.masterVolume,
      tail_seconds: 1.5,
      max_wall_seconds: 8,
    };
    for (const [id, key] of [['arr-render-lufs', 'target_lufs'], ['arr-render-peak', 'true_peak_ceiling_dbtp']]) {
      const input = $(id);
      if (!input.reportValidity()) return;
      if (input.value !== '') basePayload[key] = Number(input.value);
    }
    if (useRange && $('arr-render-start').value !== '') basePayload.start_seconds = Number($('arr-render-start').value);
    if (useRange && $('arr-render-end').value !== '') basePayload.end_seconds = Number($('arr-render-end').value);

    renderCancelRequested = false;
    activeRenderJobId = null;
    $('btn-render').disabled = true;
    $('btn-download-mix').disabled = true;
    lastMix = null;
    $('btn-arr-render').disabled = true;
    if ($('btn-arr-render-cancel')) $('btn-arr-render-cancel').hidden = false;
    report('Rendering mix…');
    try {
      let r = await api('arrangement_render', basePayload, { timeoutMs: 360000 });
      activeRenderJobId = r.job_id || null;
      while (!r.done && !r.cancelled && activeRenderJobId) {
        if (renderCancelRequested || !isCurrent(targetPid)) {
          await api('arrangement_render', { project_id: targetPid, job_id: activeRenderJobId, cancel: true });
          report('Render cancelled.');
          return;
        }
        report(`Rendering ${r.progress_pct}% · ${Math.round(r.rendered_seconds)}s / ${Math.round(r.total_seconds)}s (${r.backend_accel || 'stream'})…`);
        r = await api(
          'arrangement_render',
          { project_id: targetPid, job_id: activeRenderJobId, max_wall_seconds: 8 },
          { timeoutMs: 360000 },
        );
      }
      if (!isCurrent(targetPid)) return;
      if (r.cancelled) return report('Render cancelled.');
      if (!r.done || !r.relative_path) throw new Error('Render did not return an audio file.');
      lastMix = {
        pid: targetPid, path: r.relative_path, file_size_bytes: r.file_size_bytes,
        resolved_path: r.resolved_path || r.output_path,
      };
      labs.setLastWav(r.relative_path);
      if (lastMix.file_size_bytes > MAX_BROWSER_MIX_BYTES) return showMixOnDisk(lastMix);
      report(`Mix ready · ${r.relative_path} · ${r.duration_s}s · Peak ${r.peak_dbfs} dBFS. Choose Download Mix to save a copy.`);
    } catch (err) {
      report(err.message, true);
    } finally {
      activeRenderJobId = null;
      renderCancelRequested = false;
      $('btn-render').disabled = false;
      $('btn-download-mix').disabled = !lastMix;
      $('btn-arr-render').disabled = false;
      if ($('btn-arr-render-cancel')) $('btn-arr-render-cancel').hidden = true;
    }
  }

  $('btn-open-fx-inline')?.addEventListener('click', () => $('btn-fx').click());

  $('btn-new-proj')?.addEventListener('click', async () => {
    try {
      const name = `Session ${projects.length + 1}`;
      const previousId = currentProject?.id;
      const c = await api('project_create', { name, bpm: 128 });
      if (previousId && !isCurrent(previousId)) return;
      await refreshProjects(c.project_id);
      await seedDefaultTrackIfEmpty(c.project_id);
    } catch (err) {
      showBanner(err.message, true);
    }
  });

  $('bpm-input')?.addEventListener('change', async () => {
    const bpm = Math.max(20, Math.min(320, Math.round(Number($('bpm-input').value) || 128)));
    const openingTempo = () => currentProject?.tempo_map?.map(point => point.tick === 0 ? { ...point, bpm } : point);
    engine.setBpm(bpm, openingTempo());
    $('bpm-input').value = String(bpm);
    await enqueueEdit(pid => applyProjectEdits('bpm', () => {
      const record = { name: currentProject.name, bpm };
      if (currentProject.tempo_map?.some(point => point.tick === 0)) {
        record.tempo_map = openingTempo();
        record.meter_map = currentProject.meter_map;
      }
      return [{ op: 'put', section: 'meta', id: record.tempo_map ? 'timeline' : pid, record: JSON.stringify(record) }];
    }, pid));
  });

  // Transport Buttons
  syncMonitorQuality();
  $('btn-monitor-quality')?.addEventListener('click', toggleMonitorQuality);
  $('btn-rtz')?.addEventListener('click', () => {
    arrangement.scrollToTick(0);
    return commitSeek(0);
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
    if (recordingFlush) return;
    const armedAudio = tracks.find(track => track.id === selectedTrackId && track.kind === 'audio' && armedTrackIds.has(track.id)) || tracks.find(track => track.kind === 'audio' && armedTrackIds.has(track.id));
    if (armedAudio) return beginAudioRecording(armedAudio);
    if (recordedNotesBuffer.some(ev => ev.pid === currentProject.id) || hardwareExpression.some(ev => ev.pid === currentProject.id)) {
      await flushRecordedMidiNotes();
      return;
    }
    if (dockOpen && dockTab === 'pads') {
      if (!tracks.some(t => t.id === selectedTrackId && canRecordMidi(t))) {
        showBanner('Select a MIDI or sampler track before recording pads.', true);
        return;
      }
      armedTrackIds.add(selectedTrackId);
      renderTracks();
    }
    if (armedTrackIds.size === 0) {
      const midiTr = tracks.find((t) => t.id === selectedTrackId && canRecordMidi(t))
        || tracks.find(canRecordMidi);
      if (midiTr) {
        armedTrackIds.add(midiTr.id);
        selectedTrackId = midiTr.id;
        renderTracks();
      } else {
        showBanner('Click + Track to add a MIDI track, or arm a track (R) for live MIDI recording.', true);
        return;
      }
    }
    const targetPid = currentProject.id;
    recording = true;
    if (dockOpen && dockTab === 'pads') renderPads();
    $('btn-record')?.classList.add('recording');
    if (!engine.metronome) {
      engine.metronome = true;
      $('btn-metro')?.classList.add('toggle-on');
      if ($('metro-label')) $('metro-label').textContent = 'Click ON';
    }
    showBanner('Recording MIDI live — play computer keys A–K or Piano Roll keys, press Space/Stop to commit!');
    return startTransport().catch(err => {
      if (!isCurrent(targetPid)) return;
      finishRecording();
      showBanner(err.message, true);
    });
  });

  $('btn-loop')?.addEventListener('click', () => {
    engine.loop = !engine.loop;
    engine.resyncPlayingClips();
    $('btn-loop')?.classList.toggle('loop-on', engine.loop);
  });

  $('btn-metro')?.addEventListener('click', () => {
    engine.metronome = !engine.metronome;
    $('btn-metro')?.classList.toggle('toggle-on', engine.metronome);
    if ($('metro-label')) $('metro-label').textContent = engine.metronome ? 'Click ON' : 'Click';
  });

  $('btn-demo')?.addEventListener('click', () =>
    createShowcase().catch((err) => showBanner(err.message, true)));

  $('master-gain')?.addEventListener('input', (e) => {
    if ($('master-strip-gain')) $('master-strip-gain').value = e.target.value;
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

  $('btn-zoom-in')?.addEventListener('click', () => arrangement.setZoom(arrangement.barWidth * 1.45));
  $('btn-zoom-out')?.addEventListener('click', () => arrangement.setZoom(arrangement.barWidth / 1.45));
  $('btn-zoom-fit')?.addEventListener('click', () => arrangement.fitWidth());
  $('btn-zoom-30m')?.addEventListener('click', () => arrangement.zoomToSpanSeconds(1800));
  $('btn-zoom-5m')?.addEventListener('click', () => arrangement.zoomToSpanSeconds(300));
  $('btn-zoom-1m')?.addEventListener('click', () => arrangement.zoomToSpanSeconds(60));
  $('marker-jump-select')?.addEventListener('change', (e) => {
    const raw = e.target.value;
    if (raw === '') return;
    const tick = Number(raw);
    if (!Number.isFinite(tick) || tick < 0) return;
    arrangement.scrollToTick(tick, 0.15);
    return commitSeek(tick);
  });

  $('btn-add-track')?.addEventListener('click', async () => {
    const targetPid = currentProject?.id;
    const n = tracks.length + 1;
    const tid = `t-${Date.now().toString(36)}`;
    const cid = `c-${tid}`;
    const ok = await queueProjectEdits('addtr', () => [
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
        record: JSON.stringify({ id: cid, track_id: tid, start_tick: 0, length_ticks: engine.timeMap.barToTick(2), name: 'MIDI Pattern' }),
      },
    ]);
    if (!ok || !isCurrent(targetPid)) return;
    selectedTrackId = tid;
    renderTracks();
    syncArrangementView();
  });

  $('btn-clear-track')?.addEventListener('click', async () => {
    const targetTrackId = selectedTrackId;
    if (targetTrackId) await runClipAction('clear_track_notes', { track_id: targetTrackId });
  });

  $('btn-export')?.addEventListener('click', async () => {
    if (!currentProject) return;
    const targetPid = currentProject.id;
    const fileName = currentProject.name.replace(/[^a-z0-9_-]+/gi, '_') + '.mid';
    try {
      const chunks = [];
      let off = 0;
      let expectedRev = null;
      while (true) {
        const r = await api('midi_export', { project_id: targetPid, offset: off });
        if (!isCurrent(targetPid)) return;
        if (expectedRev === null) expectedRev = r.revision;
        else if (r.revision !== expectedRev) throw new Error('Project changed during MIDI export; retry export.');
        chunks.push(Uint8Array.from(atob(r.base64), (c) => c.charCodeAt(0)));
        if (r.done) break;
        if (!(r.next_offset > off)) throw new Error('MIDI export stalled at repeated offset.');
        off = r.next_offset;
      }
      const blob = new Blob(chunks, { type: 'audio/midi' });
      downloadBlob(blob, fileName);
      showBanner(`Exported Standard MIDI File (${blob.size} bytes).`);
    } catch (err) {
      showBanner(err.message, true);
    }
  });

  $('btn-render-midi')?.addEventListener('click', async () => {
    const targetPid = currentProject?.id;
    if (!targetPid) return;
    try {
      const r = await api('midi_render', { project_id: targetPid, engine: 'auto' });
      if (!isCurrent(targetPid)) return;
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
  window.addEventListener('keyup', e => releaseKey(e.code));
  window.addEventListener('blur', () => {
    engine.releaseHardwareMidi();
    for (const code of heldPads.keys()) releaseKey(code);
    for (const code of heldNotes.keys()) releaseKey(code);
  });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && $('shortcut-sheet')?.open) { $('shortcut-sheet').close(); return; }
    if (e.key === 'Escape' && pendingDelete) {
      $('track-delete-cancel').click();
      return;
    }
    if (e.key === 'Escape' && markerDraft) {
      e.preventDefault();
      closeMarker();
      return;
    }
    const focused = document.activeElement || e.target;
    const tag = focused?.tagName;
    if (e.code === 'Space' && (['BUTTON', 'SUMMARY', 'A', 'INPUT', 'SELECT', 'TEXTAREA'].includes(tag)
        || focused?.getAttribute?.('role') === 'button'
        || focused?.closest?.('button, summary, a, [role="button"]'))) return;
    if (focused?.isContentEditable || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (tag === 'INPUT' && !(focused.id === 'pad-velocity' && PAD_KEYS.includes(e.code))) return;
    if (e.repeat) {
      if (e.code === 'Space' || ((e.ctrlKey || e.metaKey) && e.code === 'KeyD')) e.preventDefault();
      return;
    }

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
      if (focused?.classList?.contains?.('drum-pad')) return;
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
      if (dockOpen && dockTab === 'roll') {
        e.preventDefault();
        pianoRoll.deleteSelectedNotes();
        return;
      }
      if (selectedClipId) {
        e.preventDefault();
        deleteSelectedClip();
      }
      return;
    }

    if (dockOpen && dockTab === 'pads' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const pad = PAD_KEYS.indexOf(e.code);
      if (pad >= 0) {
        e.preventDefault();
        hitPad(pad, e.code);
        return;
      }
    }

    // Live MIDI Keyboard play when Recording or Input Monitor active (A-K)
    if (!e.ctrlKey && !e.metaKey && !e.altKey && Object.hasOwn(KEY_MIDI_MAP, e.code)) {
      if (recording || armedTrackIds.size > 0 || monitorTrackIds.size > 0) {
        e.preventDefault();
        triggerLiveMidiPitch(KEY_MIDI_MAP[e.code], 102, e.code);
        return;
      }
    }

    // Single-key Pro Tools Edit Tools (when not typing or playing live keyboard)
    const toolKeys = { Digit1: 'smart', Digit2: 'selector', Digit3: 'grabber', Digit4: 'trim', Digit5: 'split', Digit6: 'pencil' };
    if (Object.hasOwn(toolKeys, e.code)) {
      setToolUI(toolKeys[e.code]);
      return;
    }
    if (e.key === '?') { $('shortcut-sheet').showModal?.(); return; }
    if (e.key === '<' || e.key === '>') { arrangement.nudge(e.key === '<' ? -1 : 1); return; }
    if (e.code === 'KeyF' && !e.ctrlKey && !e.metaKey) { $('btn-follow-playhead').click(); return; }
    if (e.code === 'KeyG' && !e.ctrlKey && !e.metaKey) {
      setEditModeUI(arrangement.editMode === 'grid' ? 'slip' : 'grid');
      return;
    }
    if (e.code === 'KeyS' && !e.ctrlKey && !e.metaKey) {
      $('btn-split-now')?.click();
    }
  });

  window.addEventListener('resize', () => {
    arrangement.resize();
    metersChanged = true;
    if (dockOpen && dockTab === 'roll') {
      pianoRoll._syncSizes();
      pianoRoll.draw();
    } else if (dockOpen && dockTab === 'fx') {
      drawVisualEqCurve();
    }
  });

  wireVisualEqCanvas();
  wireWave2Controls();
}

function wireHardwareMidi() {
  const status = $('midi-status');
  const selector = $('midi-device');
  const connect = $('midi-connect');
  if (!connect || !selector) return;
  if (!globalThis.navigator?.requestMIDIAccess) {
    connect.disabled = true;
    if (status) status.textContent = 'Web MIDI unavailable';
    return;
  }
  function selectDevice() {
    if (midiInput) midiInput.onmidimessage = null;
    engine.releaseHardwareMidi();
    midiInput = midiAccess?.inputs.get(selector.value);
    if (!midiInput) return;
    midiInput.onmidimessage = message => {
      const tr = tracks.find(t => armedTrackIds.has(t.id) && canRecordMidi(t))
        || tracks.find(t => t.id === selectedTrackId && canRecordMidi(t));
      if (!tr) return;
      try {
        const event = engine.handleHardwareMidi(message.data, tr);
        if (!event) return;
        liveUntil = Date.now() + 1000;
        const key = 'hardware:' + event.key;
        if (event.type === 'on') recordMidiHit(tr, event.pitch, event.velocity, key);
        else if (event.type === 'off') releaseKey(key);
        else if (recording && engine.playing && armedTrackIds.has(tr.id) && currentProject) {
          const clip = activePattern(tr.id);
          const newClip = !clip && (recordedNotesBuffer.find(ev => ev.pid === currentProject.id && ev.trackId === tr.id)?.newClip
            || hardwareExpression.find(ev => ev.pid === currentProject.id && ev.trackId === tr.id)?.newClip || ensureClipForTrack(tr.id).clip);
          hardwareExpression.push({ ...event, pid: currentProject.id, trackId: tr.id, clipId: clip?.id || newClip.id, newClip,
            tick: Math.max(0, Math.round(engine.getFractionalStep() * STEP_TICKS)) });
        }
      } catch (error) { status.textContent = error.message; }
    };
  }
  function refreshInputs() {
    const previous = selector.value;
    selector.replaceChildren();
    for (const input of midiAccess.inputs.values()) selector.append(new Option(input.name || input.id, input.id));
    if (midiAccess.inputs.has(previous)) selector.value = previous;
    selector.disabled = midiAccess.inputs.size === 0;
    status.textContent = selector.disabled ? 'No MIDI inputs connected' : '';
    selectDevice();
  }
  connect.addEventListener('click', async () => {
    try {
      midiAccess = await navigator.requestMIDIAccess({ sysex: false });
      midiAccess.onstatechange = refreshInputs;
      refreshInputs();
    } catch (error) {
      selector.disabled = true;
      status.textContent = 'MIDI access unavailable: ' + error.message;
    }
  });
  selector.addEventListener('change', selectDevice);
}

function wireWave2Controls() {
  scopeViz.setMode?.('scope');
  $('scope-mode')?.addEventListener('change', event => { scopeViz.setMode?.(event.target.value); metersChanged = true; });
  for (const key of ['mono', 'side', 'dim']) {
    $('control-' + key)?.addEventListener('click', () => {
      engine.ensureCtx();
      const state = engine.setControlRoom({ [key]: !engine.controlRoom[key] });
      for (const name of ['mono', 'side', 'dim']) {
        $('control-' + name).setAttribute('aria-pressed', String(state[name]));
        $('control-' + name).classList.toggle('active', state[name]);
      }
    });
  }
  $('reference-file')?.addEventListener('change', async event => {
    const file = event.target.files?.[0];
    if (!file) return;
    try {
      await engine.loadReference(file);
      $('reference-ab').disabled = false;
      showBanner('Reference loaded and loudness matched.');
    } catch (error) { showBanner(error.message, true); }
  });
  $('reference-ab')?.addEventListener('click', () => {
    const source = engine.controlRoom.source === 'A' ? 'B' : 'A';
    engine.setControlRoom({ source });
    $('reference-ab').textContent = source === 'A' ? 'A · Session' : 'B · Reference';
    liveUntil = source === 'B' ? Infinity : Date.now() + 500;
  });
  for (const mode of ['shuffle', 'spot']) $('btn-mode-' + mode)?.addEventListener('click', () => setEditModeUI(mode));
  $('btn-follow-playhead')?.addEventListener('click', () => {
    arrangement.setFollowPlayhead(!arrangement.followPlayhead);
    $('btn-follow-playhead').setAttribute('aria-pressed', String(arrangement.followPlayhead));
    $('btn-follow-playhead').classList.toggle('active', arrangement.followPlayhead);
  });
  $('btn-warp-view')?.addEventListener('click', () => {
    arrangement.setWarpView(!arrangement.warpView);
    $('btn-warp-view').setAttribute('aria-pressed', String(arrangement.warpView));
    $('btn-warp-view').classList.toggle('active', arrangement.warpView);
  });
  $('lane-height')?.addEventListener('input', event => arrangement.setLaneHeight(event.target.value));
  $('btn-nudge-left')?.addEventListener('click', () => arrangement.nudge(-1));
  $('btn-nudge-right')?.addEventListener('click', () => arrangement.nudge(1));
  $('roll-fold-scale')?.addEventListener('change', event => pianoRoll.setFoldToScale(event.target.checked));
  $('roll-lock-scale')?.addEventListener('change', event => pianoRoll.setScaleLock(event.target.checked));
  $('roll-expression')?.addEventListener('change', event => pianoRoll.setExpressionMode(event.target.value));
  $('roll-expression-tool')?.addEventListener('change', event => pianoRoll.setExpressionTool(event.target.value));
  $('btn-clip-mute')?.addEventListener('click', () => {
    const clip = clips.find(c => c.id === selectedClipId);
    if (clip) arrangement.editSelectedClips('mute', !clip.muted);
  });
  $('instrument-cancel')?.addEventListener('click', () => {
    instrumentTarget = null;
    $('instrument-dialog').close?.();
  });
  $('instrument-form')?.addEventListener('submit', event => {
    event.preventDefault();
    if (!instrumentTarget || !isCurrent(instrumentTarget.pid)) return;
    assignInstrument(instrumentTarget.trackId, $('instrument-engine').value, $('instrument-patch').value);
    instrumentTarget = null;
    $('instrument-dialog').close?.();
  });
  $('spot-cancel')?.addEventListener('click', () => $('spot-dialog').close?.());
  $('spot-form')?.addEventListener('submit', event => {
    event.preventDefault();
    if (spotClip) mutateClip(spotClip, { start_tick: Math.max(0, Math.round(Number($('spot-tick').value))) });
    spotClip = null;
    $('spot-dialog').close?.();
  });
  $('shortcut-open')?.addEventListener('click', () => $('shortcut-sheet').showModal?.());
  $('shortcut-close')?.addEventListener('click', () => $('shortcut-sheet').close?.());
  $('tempo-meter-cancel')?.addEventListener('click', () => $('tempo-meter-dialog').close?.());
  $('tempo-meter-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    $('tempo-meter-dialog').close?.();
    if (!currentProject) return;
    const bpm = Math.round(Number($('tempo-edit-bpm').value));
    const tick = meterEditTick;
    const meter = { tick, numerator: Number($('meter-numerator').value), denominator: Number($('meter-denominator').value) };
    const merge = (map, point) => [...map.filter(item => item.tick !== tick),
      { ...map.find(item => item.tick === tick), ...point }].sort((a, b) => a.tick - b.tick);
    const saved = await enqueueEdit(pid => applyProjectEdits('tempo-meter', () => [{
      op: 'put', section: 'meta', id: 'timeline',
      record: JSON.stringify({
        name: currentProject.name, bpm: tick === 0 ? bpm : currentProject.bpm,
        tempo_map: merge(currentProject.tempo_map || [], { tick, bpm }),
        meter_map: merge(currentProject.meter_map || [], meter),
      }),
    }], pid));
    if (saved) {
      const actual = engine.timeMap.meterAtTick(tick);
      if (actual.numerator !== meter.numerator || actual.denominator !== meter.denominator || engine.timeMap.bpmAtTick(tick) !== bpm) {
        showBanner('The project host did not return the edited tempo or meter. Playback follows the reloaded project.', true);
      }
    }
  });
  $('master-strip-gain')?.addEventListener('input', event => {
    const gain = Number(event.target.value) / 100;
    engine.setMasterGain(gain);
    $('master-gain').value = event.target.value;
    $('master-pct').textContent = event.target.value + '%';
    $('master-db').textContent = gainToDbText(gain);
  });
  $('master-rack')?.addEventListener('click', async () => {
    if (!currentProject) return;
    if (!tracks.some(track => track.id === 't-master')) {
      await queueProjectEdits('master-channel', () => [{ op: 'put', section: 'tracks', id: 't-master',
        record: JSON.stringify({ id: 't-master', name: 'Master', kind: 'bus', gain: 1, pan: 0, fx_chain: [] }) }]);
    }
    if (tracks.some(track => track.id === 't-master')) {
      selectedTrackId = 't-master';
      $('btn-fx').click();
    }
  });
  // Populate the quick-insert menu from the same rack definitions.
  if ($('quick-add-fx-type') && typeof EFFECTS !== 'undefined') {
    const select = $('quick-add-fx-type');
    select.replaceChildren();
    for (const type of Object.keys(EFFECTS)) select.append(new Option(FX_LABELS[type] || type, type));
  }
  wireHardwareMidi();
}

// ============================================================================
// 60fps Hardware Visualization, Vertical Meters, Live GR & Smooth Playhead
// ============================================================================
function startVisualLoop() {
  let lastMeterFrame = -Infinity;
  let revision = -1;
  let settling = false;
  const frame = (nowMs) => {
    requestAnimationFrame(frame);
    if (document.hidden) return;
    const playing = engine.playing;
    if (playing) arrangement.setPlayhead(engine.getFractionalStep());
    arrangement.flushFrame(nowMs);
    if ((playing && !arrangement.isScrubbing) || pendingScrubTick !== null) {
      updateOledCounter(pendingScrubTick ?? arrangement.visualTick);
      pendingScrubTick = null;
    }

    if (playing) {
      if (dockOpen && dockTab === 'roll') pianoRoll.setPlayhead(arrangement.visualTick / STEP_TICKS, true);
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

    const active = playing || takePreview || audioRecording || liveUntil > Date.now();
    const refresh = metersChanged || revision !== canvasSizeRevision();
    if (!refresh && ((!active && !settling) || nowMs - lastMeterFrame < 32)) return;
    lastMeterFrame = nowMs;
    revision = canvasSizeRevision();
    metersChanged = false;
    settling = false;
    scopeViz.render(engine, nowMs);
    for (const [tid, els] of trackMeterEls) {
      const st = trackMeterStates.get(tid);
      if (!st || (!refresh && !active && st.settled)) continue;
      const sample = engine.getTrackMeter(tid);
      st.update(sample.l, sample.r);
      settling ||= !st.settled;
      if (els.vertCanvas) drawVerticalStereoLedMeter(els.vertCanvas, st, 18);
      if (dockOpen && dockTab === 'mix' && els.mixCanvas) drawVerticalStereoLedMeter(els.mixCanvas, st, 20);
    }
    if (refresh || active || !masterMeterState.settled) {
      const sample = engine.getMasterMeter();
      masterMeterState.update(sample.l, sample.r);
      settling ||= !masterMeterState.settled;
      drawStereoLedMeter($('master-vu'), masterMeterState, 24);
    }
    if (dockOpen && dockTab === 'fx' && selectedTrackId && !$('dock-panel-fx').hidden) {
      drawVisualEqCurve();
      const gr = `GR: ${engine.getTrackReductionDb(selectedTrackId).toFixed(1)} dB`;
      if ($('fx-gr-readout').textContent !== gr) $('fx-gr-readout').textContent = gr;
    }
  };
  requestAnimationFrame(frame);
}

async function insertChordEventsIntoActiveTrack(progression) {
  if (!currentProject) throw new Error('Select a project first.');
  if (!selectedTrackId) throw new Error('Select a MIDI track first.');
  const events = Array.isArray(progression?.events) ? progression.events : [];
  if (!events.length) throw new Error('No chord note events to insert.');
  const trackId = selectedTrackId;
  const targetPid = currentProject.id;
  const targetClipId = activePattern(trackId)?.id;
  const tag = Date.now().toString(36).slice(-5);
  let inserted = 0;

  await enqueueEdit(async () => {
    const commit = captureUndo();
    const ok = await applyProjectEdits('chords', () => {
      const { clip, extraEdit } = ensureClipForTrack(trackId, targetClipId);
      const edits = [];
      const maxEndTick = events.reduce((m, ev) => Math.max(m, (ev.start_tick || 0) + (ev.length_ticks || STEP_TICKS)), clip.length_ticks || engine.timeMap.barToTick(2));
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
            start_tick: (ev.start_tick || 0) + (clip.offset_ticks || 0),
            length_ticks: ev.length_ticks,
            velocity: ev.velocity || 92,
          }),
        });
      });
      return edits;
    }, targetPid);
    if (ok) commit();
    if (!ok) throw new Error('Failed to write chord events to track.');
  }, targetPid);
  if (!isCurrent(targetPid)) return 0;

  if (progression?.root && progression?.scale) syncScaleControls(progression.root, progression.scale);
  showBanner(`Inserted ${inserted} chord notes (${progression.root} ${progression.scale}) into active track.`);
  return inserted;
}

const labs = wireLabs({
  getProject: () => isCurrent(currentProject?.id) ? currentProject : null,
  getTrack: () => tracks.find((track) => track.id === selectedTrackId),
  getClip: () => clips.find(clip => clip.id === selectedClipId),
  api,
  reload: reloadProject,
  getCursorTick: () => arrangement.cursorTick,
  insertChordEvents: insertChordEventsIntoActiveTrack,
  auditionNotes: (midiNotes) => {
    liveUntil = Date.now() + 1000;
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
