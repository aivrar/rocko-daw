import { EFFECTS } from './fx_rack.js';

export function wireLabs({ getProject, getTrack, api, reload }) {
  const $ = (id) => document.getElementById(id);
  let target;
  let chain = [];

  for (const id of ['sfx', 'fx']) {
    $('close-' + id).addEventListener('click', () => {
      $('drawer-' + id).hidden = true;
      $('btn-' + id).focus();
    });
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
  return updateRack;
}
