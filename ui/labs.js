import { EFFECTS, FX_LABELS, EQ_BAND_PARAMS, defaultParamsFor, fxChainPayload } from './fx_rack.js';

// Object key order can change across project reads. Insert and band order matter.
function rackFingerprint(chain) {
  return JSON.stringify(chain || [], (_, value) => value && typeof value === 'object' && !Array.isArray(value)
    ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value);
}

const SOUNDFONT_OPTIONS = [
  ['generaluser_gs', 'GeneralUser GS (32 MB · Permissive)'],
  ['timgm6mb', 'TimGM6mb (6 MB · Fast)'],
  ['musescore_general', 'MuseScore General (215 MB · MIT)'],
];

function badgeInfo(b) {
  if (b.ready) {
    if (b.source === 'core_pack') return { cls: 'ready', text: 'READY · CORE PACK' };
    if (b.source === 'local_service') return { cls: 'ready', text: 'READY · LIVE' };
    if (b.source === 'system_path') return { cls: 'ready', text: 'READY · SYSTEM' };
    return { cls: 'ready', text: 'READY · LOCAL' };
  }
  if (b.installed) {
    if (b.backend === 'fluidsynth') return { cls: 'partial', text: 'SF2 READY · NO CLI' };
    if (b.backend === 'ace_step') return { cls: 'partial', text: 'BRIDGE · OFFLINE' };
    return { cls: 'partial', text: 'INSTALLED · CHECK' };
  }
  return { cls: 'absent', text: 'NOT INSTALLED' };
}

export function wireLabs({ getProject, getTrack, getClip, api, reload, insertChordEvents, auditionNotes, getCursorTick }) {
  const $ = (id) => document.getElementById(id);
  let target;
  let baseline;
  let chain = [];
  let selectedSoundfontPreset = 'generaluser_gs';
  let lastProgression = null;
  let lastWav = null;

  function setLastWav(relPath) {
    if (!/\.wav$/i.test(relPath || '')) return;
    lastWav = relPath;
    for (const input of [$('ot-input-wav'), $('meter-wav-path')]) {
      if (input) input.value = relPath;
    }
  }

  // A promoted take belongs to its project. Keep manually edited paths intact.
  function clearLastWav() {
    for (const input of [$('ot-input-wav'), $('meter-wav-path')]) {
      if (input?.value === lastWav) input.value = '';
    }
    lastWav = null;
    $('studio-action-result').textContent = '';
    $('studio-audio-path').value = '';
  }

  for (const id of ['sfx', 'fx', 'engines', 'studio-tools']) {
    const closeBtn = $('close-' + id);
    if (closeBtn) {
      closeBtn.addEventListener('click', () => {
        $('drawer-' + id).hidden = true;
        $('btn-' + id)?.focus();
      });
    }
  }

  $('btn-sfx').addEventListener('click', () => {
    $('drawer-sfx').hidden = false;
    $('sfx-preset').focus();
  });

  $('sfx-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const out = $('sfx-result');
    const project = getProject();
    if (!project) {
      out.textContent = 'Select a project first.';
      return;
    }
    const payload = { project_id: project.id, preset: $('sfx-preset').value, seed: $('sfx-seed').valueAsNumber };
    const waveform = $('sfx-waveform').value;
    if (waveform) payload.waveform = waveform;
    for (const [field, key] of [['frequency', 'frequency_hz'], ['slide', 'pitch_slide']]) {
      const input = $('sfx-' + field);
      if (input.value) payload[key] = input.valueAsNumber;
    }
    payload.envelope = {};
    for (const key of ['attack', 'sustain', 'decay']) {
      const input = $('sfx-' + key);
      if (input.value) payload.envelope[key] = input.valueAsNumber;
    }
    $('generate-sfx').disabled = true;
    out.textContent = 'Generating WAV…';
    try {
      const receipt = await api('sfx_generate', payload);
      if (getProject()?.id !== project.id) return;
      setLastWav(receipt.relative_path);
      const format = receipt.channels === 2 ? 'PCM stereo 24-bit' : 'PCM mono';
      out.textContent = [project.name, receipt.relative_path, `SHA-256 ${receipt.sha256}`,
        `${receipt.sample_rate.toLocaleString()} Hz · ${format} · ${receipt.bytes.toLocaleString()} bytes`].join('\n');
    } catch (error) {
      out.textContent = error.message;
    } finally {
      $('generate-sfx').disabled = false;
    }
  });

  const fxForm = $('fx-form');
  const fxStatus = $('fx-status');
  const fxType = $('fx-type');
  for (const type of Object.keys(EFFECTS)) {
    const option = document.createElement('option');
    option.value = type;
    option.textContent = FX_LABELS[type] ? `${FX_LABELS[type]} (${type})` : type;
    fxType.append(option);
  }

  function renderRack() {
    const list = $('fx-chain');
    list.replaceChildren();
    $('add-fx').disabled = !target || chain.length >= 12;
    $('save-fx').disabled = !target;
    for (const [index, effect] of chain.entries()) {
      const block = document.createElement('fieldset');
      block.className = 'rack-entry' + (effect.enabled === false ? ' fx-bypassed' : '');
      const title = document.createElement('legend');
      title.textContent = `${String.fromCharCode(65 + index)} · ${FX_LABELS[effect.type] || effect.type}`;
      const bypassRow = document.createElement('label');
      bypassRow.className = 'inline-check';
      const bypassCb = document.createElement('input');
      bypassCb.type = 'checkbox';
      bypassCb.checked = effect.enabled !== false;
      bypassCb.addEventListener('change', () => {
        effect.enabled = bypassCb.checked;
        block.classList.toggle('fx-bypassed', !effect.enabled);
      });
      const bypassLbl = document.createElement('span');
      bypassLbl.textContent = 'Insert Active (uncheck to Bypass)';
      bypassRow.append(bypassCb, bypassLbl);
      const fields = document.createElement('div');
      fields.className = 'lab-fields';
      const specs = EFFECTS[effect.type] || {};
      const appendParameter = (owner, key, spec, parent = fields) => {
        const value = owner[key] ?? spec?.[0];
        const field = document.createElement('label');
        const label = spec?.[4] || String(key).replaceAll('_', ' ');
        if (Array.isArray(value) || (value && typeof value === 'object')) {
          const group = document.createElement('fieldset');
          const heading = document.createElement('legend');
          heading.textContent = label;
          group.append(heading);
          for (const subkey of Object.keys(value)) appendParameter(value, subkey, null, group);
          parent.append(group);
          return;
        }
        const input = document.createElement(spec?.[5] ? 'select' : 'input');
        input.className = 'field';
        if (spec?.[5]) {
          for (const choice of spec[5]) {
            const option = document.createElement('option');
            option.value = String(choice);
            option.textContent = choice === '' ? 'Free / off' : String(choice);
            input.append(option);
          }
          input.value = String(value);
          input.addEventListener('change', () => {
            owner[key] = spec[5].find(choice => String(choice) === input.value);
            if (key === 'type' && effect.type === 'eq_pro') {
              if (!['peak', 'lowshelf', 'highshelf'].includes(owner[key])) { delete owner.dyn_thresh; delete owner.dyn_ratio; }
              renderRack();
            }
          });
        } else if (typeof value === 'boolean') {
          input.type = 'checkbox';
          input.checked = value;
          input.addEventListener('change', () => { owner[key] = input.checked; });
        } else if (typeof value === 'number') {
          input.type = 'number';
          if (spec) {
            input.min = spec[1];
            input.max = spec[2];
            input.step = ['bits', 'stages'].includes(key) ? 1 : 'any';
          } else input.step = 'any';
          input.required = true;
          input.value = value;
          input.addEventListener('input', () => { owner[key] = input.valueAsNumber; });
        } else {
          input.type = 'text';
          input.value = value ?? '';
          input.addEventListener('input', () => { owner[key] = input.value; });
        }
        field.append(label, input);
        parent.append(field);
      };
      const existing = Object.keys(effect.params);
      const keys = new Set(existing.some(key => !Object.hasOwn(specs, key)) ? existing : [...Object.keys(specs), ...existing]);
      if (effect.type === 'vst3_plugin' && !keys.size) keys.add('plugin_path');
      for (const key of keys) {
        if (effect.type !== 'eq_pro' || key !== 'bands') {
          appendParameter(effect.params, key, specs[key]);
          continue;
        }
        const bands = effect.params.bands || [];
        for (const [bandIndex, band] of bands.entries()) {
          const group = document.createElement('fieldset');
          const header = document.createElement('legend');
          header.textContent = 'Band ' + (bandIndex + 1);
          group.append(header);
          for (const field of ['type', 'freq', 'gain', 'q', 'mode']) appendParameter(band, field, EQ_BAND_PARAMS[field], group);
          const dynamic = ['peak', 'lowshelf', 'highshelf'].includes(band.type);
          if (dynamic) {
            const toggle = document.createElement('button');
            toggle.type = 'button';
            toggle.textContent = Object.hasOwn(band, 'dyn_thresh') ? 'Disable dynamic EQ' : 'Enable dynamic EQ';
            toggle.addEventListener('click', () => {
              if (Object.hasOwn(band, 'dyn_thresh')) { delete band.dyn_thresh; delete band.dyn_ratio; }
              else { band.dyn_thresh = -24; band.dyn_ratio = 2; }
              renderRack();
            });
            group.append(toggle);
            if (Object.hasOwn(band, 'dyn_thresh')) {
              appendParameter(band, 'dyn_thresh', EQ_BAND_PARAMS.dyn_thresh, group);
              appendParameter(band, 'dyn_ratio', EQ_BAND_PARAMS.dyn_ratio, group);
            }
          }
          const remove = document.createElement('button');
          remove.type = 'button';
          remove.className = 'mini-btn';
          remove.textContent = 'Remove band';
          remove.addEventListener('click', () => { bands.splice(bandIndex, 1); renderRack(); });
          group.append(remove);
          fields.append(group);
        }
        const addBand = document.createElement('button');
        addBand.type = 'button';
        addBand.className = 'mini-btn';
        addBand.textContent = 'Add EQ band';
        addBand.disabled = bands.length >= 8;
        addBand.addEventListener('click', () => {
          if (bands.length >= 8) return;
          effect.params.bands = bands;
          bands.push({ type: 'peak', freq: 1000, gain: 0, q: 0.707, mode: 'stereo' });
          renderRack();
        });
        fields.append(addBand);
      }
      const buttons = document.createElement('div');
      buttons.className = 'row';
      for (const [label, move] of [['Move Up', -1], ['Move Down', 1], ['Remove', 0]]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'mini-btn';
        button.textContent = label;
        const next = index + move;
        button.disabled = next < 0 || next >= chain.length;
        button.addEventListener('click', () => {
          const [entry] = chain.splice(index, 1);
          if (move) chain.splice(next, 0, entry);
          renderRack();
        });
        buttons.append(button);
      }
      block.append(title, bypassRow, fields, buttons);
      list.append(block);
    }
  }

  function updateRack(force = false) {
    if ($('drawer-fx').hidden) return;
    const project = getProject();
    const track = getTrack();
    if (!force && target?.project_id === project?.id && target?.track_id === track?.id) return;
    target = project && track ? {
      project_id: project.id, track_id: track.id,
    } : null;
    const saved = Array.isArray(track?.fx_chain) ? track.fx_chain : [];
    baseline = rackFingerprint(saved);
    chain = JSON.parse(JSON.stringify(saved));
    for (const fx of chain) fx.params ??= {};
    $('fx-track').textContent = track?.name || 'Select a track first.';
    fxStatus.textContent = '';
    renderRack();
  }

  $('btn-fx').addEventListener('click', () => {
    $('drawer-fx').hidden = false;
    updateRack(true);
    fxType.focus();
  });
  $('add-fx').addEventListener('click', () => {
    if (chain.length >= 12 || !fxForm.reportValidity()) return;
    const type = fxType.value;
    const params = defaultParamsFor(type);
    chain.push({ type, params, enabled: true });
    renderRack();
  });
  fxForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!target) return;
    const submitted = target;
    const edited = fxChainPayload(JSON.parse(JSON.stringify(chain)));
    const rackChanged = () => {
      const track = getTrack();
      if (track?.id === submitted.track_id && rackFingerprint(track.fx_chain) === baseline) return false;
      updateRack(true);
      fxStatus.textContent = 'This rack changed concurrently. Refreshed the rack and kept the other edit. Review it before saving again.';
      return true;
    };
    $('save-fx').disabled = true;
    fxStatus.textContent = 'Saving rack…';
    try {
      for (let attempt = 0; attempt < 2; attempt++) {
        const project = getProject();
        if (project?.id !== submitted.project_id || target !== submitted) return;
        // A background reload can also advance the revision while the drawer is open.
        if (rackChanged()) return;
        let result;
        try {
          result = await api('fx_chain_set', {
            ...submitted, expected_revision: project.revision, ...edited,
          });
        } catch (error) {
          if (error.code !== 'daw.revision_conflict') throw error;
          if (getProject()?.id !== submitted.project_id) return;
          if (await reload(submitted.project_id) === false) return;
          if (getProject()?.id !== submitted.project_id || target !== submitted) return;
          if (attempt && !rackChanged()) throw error;
          continue;
        }
        if (getProject()?.id !== submitted.project_id) return;
        await reload(submitted.project_id);
        if (getProject()?.id !== submitted.project_id || target !== submitted) return;
        updateRack(true);
        fxStatus.textContent = `Rack saved at revision ${result.revision}.`;
        break;
      }
    } catch (error) {
      if (target === submitted) {
        fxStatus.textContent = error.code === 'daw.revision_conflict'
          ? 'The project changed again. Your edits are still here. Retry Save Rack.'
          : error.message;
      }
    } finally {
      $('save-fx').disabled = !target;
    }
  });

  // --- Audio Engines & Mastering (1-Click Install) ---
  function updateEnginesLed(items) {
    const led = $('engines-led');
    if (!led) return;
    const readyCount = items.filter((b) => b.ready).length;
    const installedCount = items.filter((b) => b.installed).length;
    led.classList.remove('ready', 'partial');
    if (readyCount > 0) led.classList.add('ready');
    else if (installedCount > 0) led.classList.add('partial');
  }

  function renderEngineCards(items) {
    const list = $('engines-list');
    if (!list) return;
    list.replaceChildren();
    const statusOut = $('engines-status');

    for (const b of items) {
      const card = document.createElement('div');
      card.className = 'engine-card';

      const hdr = document.createElement('div');
      hdr.className = 'engine-card-hdr';
      const title = document.createElement('strong');
      title.textContent = b.name;

      const badges = document.createElement('div');
      badges.className = 'engine-badges';
      const bi = badgeInfo(b);
      const stateBadge = document.createElement('span');
      stateBadge.className = `engine-badge ${bi.cls}`;
      stateBadge.textContent = bi.text;
      const licBadge = document.createElement('span');
      licBadge.className = 'pill';
      licBadge.textContent = b.license;
      badges.append(stateBadge, licBadge);
      hdr.append(title, badges);

      const meta = document.createElement('div');
      meta.className = 'engine-meta';
      meta.textContent = b.details;

      const actions = document.createElement('div');
      actions.className = 'row';

      if (b.backend === 'fluidsynth') {
        const presetSel = document.createElement('select');
        presetSel.className = 'field labs-sf-select';
        presetSel.setAttribute('aria-label', 'SoundFont preset');
        for (const [val, lbl] of SOUNDFONT_OPTIONS) {
          const opt = document.createElement('option');
          opt.value = val;
          opt.textContent = lbl;
          if (val === selectedSoundfontPreset) opt.selected = true;
          presetSel.append(opt);
        }
        presetSel.addEventListener('change', () => {
          selectedSoundfontPreset = presetSel.value;
        });
        actions.append(presetSel);
      }

      const btnInstall = document.createElement('button');
      btnInstall.type = 'button';
      btnInstall.className = 'mini-btn active';
      btnInstall.textContent = b.managed ? 'Reinstall / Verify' : 'Install';
      btnInstall.addEventListener('click', async () => {
        const accepted = Boolean($('engines-accept-license')?.checked);
        if (!accepted) {
          statusOut.textContent = `Check the license confirmation box before installing ${b.name}.`;
          $('engines-accept-license')?.focus();
          return;
        }
        btnInstall.disabled = true;
        statusOut.textContent = `Installing ${b.name} into data/runtime/…`;
        try {
          const args = { backend: b.backend, accept_license: true };
          if (b.backend === 'fluidsynth') args.soundfont_preset = selectedSoundfontPreset;
          if (b.managed) args.force = true;
          const res = await api('backend_install', args, { timeoutMs: 600000 });
          statusOut.textContent = `${b.name}: ${res.details || 'Installed.'}`;
          await refreshEngines();
        } catch (err) {
          statusOut.textContent = `${b.name} install failed: ${err.message}`;
        } finally {
          btnInstall.disabled = false;
        }
      });

      const btnRemove = document.createElement('button');
      btnRemove.type = 'button';
      btnRemove.className = 'mini-btn';
      btnRemove.textContent = 'Remove';
      btnRemove.disabled = !b.managed;
      btnRemove.title = b.managed
        ? `Remove app-managed ${b.backend} under data/runtime/`
        : 'Only app-managed data/runtime/ installs can be removed here';
      btnRemove.addEventListener('click', async () => {
        btnRemove.disabled = true;
        statusOut.textContent = `Removing managed ${b.name}…`;
        try {
          const res = await api('backend_remove', { backend: b.backend });
          statusOut.textContent = res.details || `Removed ${b.name}.`;
          await refreshEngines();
        } catch (err) {
          statusOut.textContent = `${b.name} remove failed: ${err.message}`;
        } finally {
          btnRemove.disabled = false;
        }
      });

      actions.append(btnInstall, btnRemove);
      card.append(hdr, meta, actions);
      list.append(card);
    }
  }

  async function refreshEngines() {
    try {
      const res = await api('backend_status', {});
      const items = Array.isArray(res.backends) ? res.backends : [];
      updateEnginesLed(items);
      renderEngineCards(items);
      const proj = getProject();
      if (proj && $('ace-render-bpm')) {
        $('ace-render-bpm').value = String(proj.bpm || 128);
      }
      return items;
    } catch (err) {
      if ($('engines-status')) $('engines-status').textContent = `Status check failed: ${err.message}`;
      return [];
    }
  }

  $('btn-engines')?.addEventListener('click', () => {
    $('drawer-engines').hidden = false;
    refreshEngines();
  });

  $('btn-engines-refresh')?.addEventListener('click', () => refreshEngines());

  $('overtone-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const out = $('ot-result');
    const project = getProject();
    if (!project) {
      out.textContent = 'Select a project first.';
      return;
    }
    const inputPath = $('ot-input-wav').value.trim();
    if (!/\.wav$/i.test(inputPath)) {
      out.textContent = 'Provide a WAV file from Export Mix or Game SFX.';
      return;
    }
    const payload = {
      project_id: project.id,
      input_wav_path: inputPath,
      model: $('ot-model').value,
      steps: $('ot-steps').valueAsNumber || 2,
      fp16: Boolean($('ot-fp16').checked),
    };
    const outName = $('ot-output-name').value.trim();
    if (outName) payload.output_name = outName;

    $('btn-ot-enhance').disabled = true;
    out.textContent = 'Enhancing WAV to 48 kHz with Overtone…';
    try {
      const res = await api('overtone_enhance', payload, { timeoutMs: 600000 });
      out.textContent = [
        `Enhanced WAV saved: ${res.relative_path}`,
        `Format: ${res.sample_rate.toLocaleString()} Hz · ${res.channels}ch · ${res.duration_s}s · ${res.bytes.toLocaleString()} bytes`,
        `Audio Ref: ${res.audio_ref_id} (rev ${res.revision}) · SHA-256 ${res.sha256}`,
      ].join('\n');
      if (getProject()?.id === project.id) await reload(project.id);
    } catch (err) {
      out.textContent = err.message;
    } finally {
      $('btn-ot-enhance').disabled = false;
    }
  });

  $('ace-render-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const out = $('ace-render-result');
    const project = getProject();
    if (!project) {
      out.textContent = 'Select a project first.';
      return;
    }
    const prompt = $('ace-render-prompt').value.trim();
    if (!prompt) {
      out.textContent = 'Enter a musical prompt first.';
      return;
    }
    const payload = {
      project_id: project.id,
      start_tick: Math.max(0, Math.round(getCursorTick?.() || 0)),
      prompt,
      duration_seconds: $('ace-render-duration').valueAsNumber || 30,
      bpm: $('ace-render-bpm').valueAsNumber || project.bpm || 128,
    };
    const lyrics = $('ace-render-lyrics').value.trim();
    if (lyrics) payload.lyrics = lyrics;
    const seedInput = $('ace-render-seed').value.trim();
    if (seedInput !== '') payload.seed = Number(seedInput);

    $('btn-ace-render').disabled = true;
    out.textContent = 'Submitting live render to local ACE-Step 1.5 service…';
    try {
      const res = await api('ace_flash_render', payload, { timeoutMs: 600000 });
      if (getProject()?.id !== project.id) return;
      setLastWav(res.relative_path);
      out.textContent = [
        `Imported ACE-Step clip: ${res.relative_path}`,
        `Track: ${res.track_id} · Clip: ${res.clip_id} · Ref: ${res.audio_ref_id} (rev ${res.revision})`,
        `Format: ${res.sample_rate.toLocaleString()} Hz · ${res.channels}ch · ${res.duration_s}s · ${res.bpm} BPM`,
        `Source: ${res.source} (${res.endpoint}) · SHA-256 ${res.sha256}`,
      ].join('\n');
      await reload(project.id);
    } catch (err) {
      out.textContent = err.code ? `[${err.code}] ${err.message}` : err.message;
    } finally {
      $('btn-ace-render').disabled = false;
    }
  });

  // --- Chord Generator & PCM Audio Loudness Meter ---
  function drawMeterBar(peakDbfs, rmsDbfs, clipping) {
    const canvas = $('meter-peak-bar');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = '#060910';
    ctx.fillRect(0, 0, w, h);

    const clampNorm = (db) => Math.max(0, Math.min(1, (Number(db) + 60) / 60));
    const peakFrac = Number.isFinite(peakDbfs) ? clampNorm(peakDbfs) : 0;
    const rmsFrac = Number.isFinite(rmsDbfs) ? clampNorm(rmsDbfs) : 0;

    // Background scale ticks (-48, -24, -12, -6, -1 dBFS)
    ctx.fillStyle = 'rgba(148, 163, 184, 0.22)';
    for (const mark of [-48, -24, -12, -6, -1]) {
      const x = Math.round(clampNorm(mark) * w);
      ctx.fillRect(x, 0, 1, h);
    }

    // RMS bar (bottom half)
    const rmsW = Math.round(rmsFrac * w);
    ctx.fillStyle = '#0ea5e9';
    ctx.fillRect(0, Math.floor(h * 0.54), rmsW, Math.floor(h * 0.36));

    // Peak bar (top half, color-coded by headroom)
    const peakW = Math.round(peakFrac * w);
    ctx.fillStyle = clipping ? '#ef4444' : peakDbfs > -1.0 ? '#f59e0b' : '#22c55e';
    ctx.fillRect(0, Math.floor(h * 0.12), peakW, Math.floor(h * 0.34));
  }

  function renderChordCards(prog) {
    const box = $('chord-cards');
    if (!box) return;
    box.replaceChildren();
    for (const ch of prog.chords || []) {
      const card = document.createElement('div');
      card.className = 'chord-card';
      const top = document.createElement('div');
      top.className = 'chord-card-top';
      const lbl = document.createElement('span');
      lbl.className = 'chord-label';
      lbl.textContent = ch.label;
      const rom = document.createElement('span');
      rom.className = 'chord-roman';
      rom.textContent = ch.roman;
      top.append(lbl, rom);

      const notesEl = document.createElement('div');
      notesEl.className = 'chord-notes';
      notesEl.textContent = (ch.note_names || []).join(' ');

      const beatEl = document.createElement('div');
      beatEl.className = 'chord-beat';
      beatEl.textContent = `B${ch.start_beat} · ${ch.duration_beats}b · MIDI ${(ch.midi_notes || []).join(',')}`;

      card.append(top, notesEl, beatEl);
      box.append(card);
    }
  }

  drawMeterBar(-60, -60, false);
  $('btn-studio-tools')?.addEventListener('click', () => {
    $('drawer-studio-tools').hidden = false;
    $('studio-production-mode')?.focus();
  });

  const studioButtons = ['btn-auto-produce', 'btn-auto-master', 'btn-ai-critic', 'btn-audio-to-midi'].map($);
  const studioResult = $('studio-action-result');
  for (const button of studioButtons) {
    button.addEventListener('click', async () => {
      const project = getProject();
      if (!project) {
        studioResult.textContent = 'Select a project first.';
        return;
      }
      const tool = button.dataset.tool;
      const params = { project_id: project.id };
      if (tool === 'auto_produce') {
        params.skip_compose = $('studio-production-mode').value !== 'compose';
        if (!params.skip_compose) {
          if (!$('prod-bars').checkValidity()) {
            studioResult.textContent = 'Choose 16 to 128 bars in AI Producer.';
            return;
          }
          Object.assign(params, {
            genre: $('prod-style').value, bars: Number($('prod-bars').value), bpm: project.bpm,
            root: $('prod-root').value, scale: $('prod-scale').value, prompt: $('prod-brief').value.trim(),
          });
        }
      } else if (tool === 'master_action') {
        params.action = 'auto_master';
        params.profile = $('studio-master-profile').value;
      } else {
        const path = $('studio-audio-path').value.trim();
        const clip = getClip?.();
        if (!path && !clip?.audio_ref_id) {
          studioResult.textContent = 'Select an audio clip or enter a project audio path.';
          $('studio-audio-path').focus();
          return;
        }
        if (tool === 'ai_critic') {
          params.action = 'evaluate';
          if (path) params.wav_path = path;
          else params.audio_ref_id = clip.audio_ref_id;
        } else if (tool === 'audio_elastic') {
          params.action = 'audio_to_midi';
          if (path) params.relative_path = path;
          else params.clip_id = clip.id;
        }
      }

      for (const control of studioButtons) control.disabled = true;
      studioResult.textContent = `${button.textContent}…`;
      try {
        const result = await api(tool, params, { timeoutMs: 600000 });
        if (getProject()?.id !== project.id || !result) return;
        if (tool === 'auto_produce') {
          setLastWav(result.final_render_path);
          studioResult.textContent = `Score ${result.draft1_score} → ${result.final_score} · ${result.final_verdict}\n${result.final_render_path}`;
        } else if (tool === 'ai_critic') {
          const fixes = (result.faults || []).slice(0, 3).map(f => f.suggested_fix || f.detail || f.code);
          studioResult.textContent = [`${result.score}/100 · ${result.verdict}`, ...fixes].join('\n');
        } else if (tool === 'master_action') {
          studioResult.textContent = `Master profile applied · ${result.profile} · ${result.ceiling_dbtp} dBTP`;
        } else {
          studioResult.textContent = `Transcribed ${result.note_count} notes to a new MIDI track.`;
        }
        if (tool === 'auto_produce' || tool === 'ai_critic') {
          const lines = [studioResult.textContent];
          if (typeof result.full_song_evaluated === 'boolean') {
            lines.push(result.full_song_evaluated ? 'Full song evaluated' : 'Partial evaluation · Full song not evaluated');
          }
          if (Number.isFinite(result.evaluated_duration_s)) lines.push(`Evaluated duration · ${result.evaluated_duration_s} s`);
          for (const warning of [result.warnings].flat()) {
            const message = typeof warning === 'string' ? warning : warning?.message || warning?.detail || warning?.code;
            if (message) lines.push(`Warning · ${message}`);
          }
          studioResult.textContent = lines.join('\n');
        }
      } catch (err) {
        if (getProject()?.id === project.id) studioResult.textContent = err.message;
      } finally {
        for (const control of studioButtons) control.disabled = false;
      }
    });
  }

  $('chord-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const out = $('chord-status');
    const pill = $('chord-summary-pill');
    const dropBtn = $('btn-chord-drop');
    const customRaw = ($('chord-numerals')?.value || '').trim();
    const payload = {
      root: $('chord-root').value,
      scale: $('chord-scale').value,
      voicing: $('chord-voicing').value,
      octave: $('chord-octave').valueAsNumber || 4,
      beats_per_chord: $('chord-beats').valueAsNumber || 4,
    };
    if (customRaw) {
      payload.numerals = customRaw.split(/[,\s-]+/).map((s) => s.trim()).filter(Boolean);
      payload.preset = 'custom';
    } else {
      payload.preset = $('chord-preset').value;
    }

    $('btn-chord-gen').disabled = true;
    dropBtn.disabled = true;
    out.textContent = 'Generating progression…';
    try {
      const prog = await api('chord_progression_generate', payload);
      lastProgression = prog;
      renderChordCards(prog);
      if (pill) {
        pill.textContent = `${prog.root} ${prog.scale} · ${prog.chords.length} chords · ${prog.total_beats}b`;
      }
      if (dropBtn) dropBtn.disabled = !(Array.isArray(prog.events) && prog.events.length > 0);
      out.textContent = `Generated ${prog.chords.map((c) => c.label).join(' → ')} (${prog.events.length} MIDI note events).`;
      if (typeof auditionNotes === 'function' && prog.chords?.[0]?.midi_notes?.length) {
        auditionNotes(prog.chords[0].midi_notes);
      }
    } catch (err) {
      lastProgression = null;
      if (dropBtn) dropBtn.disabled = true;
      out.textContent = err.message;
    } finally {
      $('btn-chord-gen').disabled = false;
    }
  });

  $('btn-chord-drop')?.addEventListener('click', async () => {
    const out = $('chord-status');
    if (!lastProgression || !Array.isArray(lastProgression.events) || !lastProgression.events.length) {
      out.textContent = 'Generate a chord progression first.';
      return;
    }
    if (typeof insertChordEvents !== 'function') {
      out.textContent = 'Piano roll insertion is unavailable.';
      return;
    }
    $('btn-chord-drop').disabled = true;
    $('btn-chord-gen').disabled = true;
    out.textContent = 'Writing chord notes to active track…';
    try {
      const count = await insertChordEvents(lastProgression);
      out.textContent = `Inserted ${count} note events (${lastProgression.chords.map((c) => c.label).join(' → ')}) into active track.`;
    } catch (err) {
      out.textContent = err.message;
    } finally {
      $('btn-chord-drop').disabled = false;
      $('btn-chord-gen').disabled = false;
    }
  });

  $('meter-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const out = $('meter-detail');
    const wavPath = ($('meter-wav-path')?.value || '').trim();
    if (!/\.(?:wav|flac|mp3|ogg)$/i.test(wavPath)) {
      out.textContent = 'Enter a project WAV, FLAC, MP3 or OGG path.';
      return;
    }
    $('btn-meter-analyze').disabled = true;
    out.textContent = 'Analyzing audio…';
    try {
      const res = await api('audio_meter', { wav_path: wavPath });
      for (const [id, value, unit, digits] of [
        ['meter-lufs', res.integrated_lufs, ' LUFS', 1],
        ['meter-true-peak', res.true_peak_dbtp, ' dBTP', 1],
        ['meter-correlation', res.stereo_correlation, '', 2],
      ]) {
        const cell = $(id);
        if (cell) cell.textContent = Number.isFinite(value) ? value.toFixed(digits) + unit : '—';
      }
      const peakEl = $('meter-peak');
      const rmsEl = $('meter-rms');
      const crestEl = $('meter-crest');
      const headEl = $('meter-headroom');
      const clipsEl = $('meter-clips');
      const fmtEl = $('meter-format');
      const verdictPill = $('meter-verdict-pill');

      if (peakEl) {
        peakEl.textContent = `${res.peak_dbfs.toFixed(2)} dBFS`;
        peakEl.className = `meter-cell-val ${res.verdict === 'clipping' ? 'danger' : res.verdict === 'hot_master' ? 'warn' : 'ok'}`;
      }
      if (rmsEl) rmsEl.textContent = `${res.rms_dbfs.toFixed(2)} dBFS`;
      if (crestEl) crestEl.textContent = `${res.crest_factor_db.toFixed(2)} dB`;
      if (headEl) headEl.textContent = `${res.headroom_db.toFixed(2)} dB`;
      if (clipsEl) {
        clipsEl.textContent = String(res.clipping_sample_count);
        clipsEl.className = `meter-cell-val ${res.clipping_sample_count > 0 ? 'danger' : 'ok'}`;
      }
      if (fmtEl) {
        fmtEl.textContent = `${(res.sample_rate / 1000).toFixed(1)}k · ${res.channels}ch · ${res.duration_s}s`;
      }
      if (verdictPill) {
        const clsMap = {
          healthy_headroom: 'ready',
          hot_master: 'partial',
          clipping: 'danger',
          quiet: 'quiet',
          silent: 'quiet',
        };
        verdictPill.className = `engine-badge ${clsMap[res.verdict] || ''}`;
        verdictPill.textContent = String(res.verdict || '').replace(/_/g, ' ').toUpperCase();
      }
      drawMeterBar(res.peak_dbfs, res.rms_dbfs, res.clipping_sample_count > 0 || res.verdict === 'clipping');
      out.textContent = `${res.path}\n${res.verdict_detail}`;
    } catch (err) {
      out.textContent = err.message;
    } finally {
      $('btn-meter-analyze').disabled = false;
    }
  });

  return { updateRack, refreshEngines, setLastWav, clearLastWav };
}

const PACK_CATEGORIES = {
  instruments_sfz: 'SFZ Instruments', synths_vst3: 'Synths & VST3',
  studio_fx: 'Studio FX / IRs', elastic_midi: 'Elastic & MIDI',
  ai_music: 'AI Music & Stems', ai_stems: 'AI Music & Stems',
  ai_critic: 'AI Ears & Critics',
};

const installedPack = pack => pack.installed ?? ['installed', 'update_available', 'disabled'].includes(pack.status);
export function filterPacks(packs, filter = 'all') {
  return packs.filter(pack => {
    if (filter === 'installed') return installedPack(pack);
    if (filter === 'commercial') return pack.commercial_safe === true;
    if (filter === 'research') return pack.commercial_safe === false;
    return true;
  });
}

export function createPacksManager({ api, container, status, filters }) {
  let packs = [];
  let legacy = false;
  let filter = 'all';
  let pending = false;
  const make = (tag, content, className) => {
    const element = document.createElement(tag);
    if (content) element.textContent = content;
    if (className) element.className = className;
    return element;
  };
  async function refresh() {
    try {
      let catalog;
      try {
        catalog = await api('instrument_action', { action: 'catalog' });
        if (!Array.isArray(catalog.packs)) throw new Error('No pack catalog');
        legacy = false;
      } catch {
        catalog = await api('pack_list', {});
        legacy = true;
      }
      packs = catalog.packs || [];
      if (status) status.textContent = legacy ? 'Legacy registry. Install companion apps from the host Apps panel.' : '';
      render();
    } catch (error) {
      if (status) status.textContent = error.message;
    }
  }
  async function dispatch(pack, action) {
    if (pending) return;
    pending = true;
    if (status) status.textContent = action === 'install' ? 'Installing pack...' : 'Removing pack...';
    try {
      if (legacy) await api('pack_set', { pack_id: pack.pack_id, status: action === 'install' ? 'installed' : 'disabled', enabled: action === 'install' });
      else await api('instrument_action', { action: action + '_pack', pack_id: pack.pack_id, ...(action === 'install' && { accept_license: true }) }, { timeoutMs: 360000 });
      await refresh();
    } catch (error) {
      if (status) status.textContent = error.message;
    } finally {
      pending = false;
    }
  }
  function render() {
    container.replaceChildren();
    const grouped = new Map();
    for (const pack of filterPacks(packs, filter)) {
      const category = PACK_CATEGORIES[pack.category] || pack.category || 'Companion apps';
      if (!grouped.has(category)) {
        const section = make('section', '', 'pack-category');
        section.append(make('h3', category));
        grouped.set(category, section);
        container.append(section);
      }
      const card = make('article', '', 'pack-item');
      card.append(make('strong', pack.name));
      const installed = installedPack(pack);
      const size = Number.isFinite(pack.size_mb) ? (pack.size_mb >= 1000 ? (pack.size_mb / 1000) + ' GB' : pack.size_mb + ' MB') : 'Size unavailable';
      card.append(make('div', [size, Number.isFinite(pack.vram_gb) ? pack.vram_gb + ' GB VRAM' : 'VRAM unavailable', installed ? 'Installed' : 'Not installed'].join(' \u00b7 '), 'engine-meta'));
      card.append(make('span', pack.license, 'pill'));
      card.append(make('p', pack.summary || ''));
      const action = make('button', installed ? (legacy ? 'Disable' : 'Remove') : (legacy ? 'Mark installed' : 'Install'), 'mini-btn');
      action.type = 'button';
      const consent = make('div', '', 'pack-license notice');
      consent.hidden = true;
      consent.append(make('p', 'Review and accept the ' + pack.license + ' license before installing this pack.'));
      const accept = make('button', 'Accept license & install', 'mini-btn');
      const cancel = make('button', 'Cancel', 'mini-btn');
      accept.type = cancel.type = 'button';
      consent.append(accept, cancel);
      action.addEventListener('click', () => {
        if (installed) return dispatch(pack, 'remove');
        consent.hidden = false;
        action.disabled = true;
      });
      accept.addEventListener('click', () => dispatch(pack, 'install'));
      cancel.addEventListener('click', () => { consent.hidden = true; action.disabled = false; });
      card.append(action, consent);
      grouped.get(category).append(card);
    }
  }
  function setFilter(value) {
    filter = value;
    render();
  }
  for (const [value, button] of Object.entries(filters || {})) {
    button?.addEventListener('click', () => {
      for (const [key, item] of Object.entries(filters)) item?.classList.toggle('active', key === value);
      setFilter(value);
    });
  }
  return { refresh, setFilter, dispatch };
}
