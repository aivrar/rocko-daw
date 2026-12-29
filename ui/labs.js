import { EFFECTS } from './fx_rack.js';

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

export function wireLabs({ getProject, getTrack, api, reload }) {
  const $ = (id) => document.getElementById(id);
  let target;
  let chain = [];
  let selectedSoundfontPreset = 'generaluser_gs';

  function setLastWav(relPath) {
    const input = $('ot-input-wav');
    if (input && relPath) input.value = relPath;
  }

  for (const id of ['sfx', 'fx', 'engines']) {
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
      setLastWav(receipt.relative_path);
      out.textContent = [project.name, receipt.relative_path, `SHA-256 ${receipt.sha256}`,
        `${receipt.sample_rate.toLocaleString()} Hz · PCM mono · ${receipt.bytes.toLocaleString()} bytes`].join('\n');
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
    option.textContent = type;
    fxType.append(option);
  }

  function renderRack() {
    const list = $('fx-chain');
    list.replaceChildren();
    $('add-fx').disabled = !target || chain.length >= 6;
    $('save-fx').disabled = !target;
    for (const [index, effect] of chain.entries()) {
      const block = document.createElement('fieldset');
      block.className = 'rack-entry';
      const title = document.createElement('legend');
      title.textContent = effect.type;
      const fields = document.createElement('div');
      fields.className = 'lab-fields';
      for (const [key, [fallback, min, max, step, label]] of Object.entries(EFFECTS[effect.type])) {
        const field = document.createElement('label');
        const input = document.createElement('input');
        input.className = 'field';
        input.type = 'number';
        input.min = min;
        input.max = max;
        input.step = key === 'bits' ? step : 'any';
        input.required = true;
        input.value = effect.params[key] ?? fallback;
        input.addEventListener('input', () => { effect.params[key] = input.valueAsNumber; });
        field.append(label, input);
        fields.append(field);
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
      block.append(title, fields, buttons);
      list.append(block);
    }
  }

  function updateRack(force = false) {
    if ($('drawer-fx').hidden) return;
    const project = getProject();
    const track = getTrack();
    if (!force && target?.project_id === project?.id && target?.track_id === track?.id) return;
    target = project && track ? {
      project_id: project.id, track_id: track.id, expected_revision: project.revision,
    } : null;
    const saved = Array.isArray(track?.fx_chain) ? track.fx_chain : [];
    chain = saved.filter(({ type }) => Object.hasOwn(EFFECTS, type))
      .map(({ type, params }) => ({ type, params: { ...params } }));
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
    if (chain.length >= 6 || !fxForm.reportValidity()) return;
    const type = fxType.value;
    const params = Object.fromEntries(Object.entries(EFFECTS[type]).map(([key, [value]]) => [key, value]));
    chain.push({ type, params });
    renderRack();
  });
  fxForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!target) return;
    const submitted = target;
    $('save-fx').disabled = true;
    fxStatus.textContent = 'Saving rack…';
    try {
      const result = await api('fx_chain_set', { ...submitted, chain });
      if (getProject()?.id === submitted.project_id) await reload(submitted.project_id);
      if (target === submitted) {
        updateRack(true);
        fxStatus.textContent = `Rack saved at revision ${result.revision}.`;
      }
    } catch (error) {
      if (target === submitted) {
        fxStatus.textContent = error.code === 'daw.revision_conflict'
          ? 'The project changed. Reopen the rack to load the saved effects before editing again.'
          : error.message;
        if (error.code === 'daw.revision_conflict') await reload(submitted.project_id).catch(() => {});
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
        presetSel.className = 'field';
        presetSel.style.minHeight = '24px';
        presetSel.style.padding = '2px 6px';
        presetSel.style.fontSize = '11px';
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
    if (!inputPath) {
      out.textContent = 'Provide a project WAV path (e.g. from Render WAV or Game SFX).';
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
      await reload(project.id);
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

  return { updateRack, refreshEngines, setLastWav };
}
