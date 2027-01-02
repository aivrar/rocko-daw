"""Track 2B. All network and third-party renderers are replaced by local fixtures."""
from __future__ import annotations

import hashlib
import io
import json
import math
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tarfile
import wave
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import backends  # noqa: E402
import db  # noqa: E402
import elastic  # noqa: E402
import instrument_packs as ip  # noqa: E402
import instruments as host  # noqa: E402
import midi_io  # noqa: E402
import midi_tools  # noqa: E402
import packs  # noqa: E402
import sample_prep as sp  # noqa: E402


SR = 16000


@pytest.fixture(autouse=True)
def model_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AR_MODEL_ROOT", str(tmp_path / "models"))
    return tmp_path / "models/daw"


@pytest.fixture
def project_db(tmp_path):
    (tmp_path / "data").mkdir(exist_ok=True)
    con = db.connect(str(tmp_path / "data/project.db"))
    try:
        con.execute("INSERT INTO daw_projects VALUES ('p','Track 2B',120,1,0,0)")
        yield con
    finally:
        con.close()


def _put(con, section, row):
    con.execute("INSERT INTO daw_records VALUES ('p',?,?,?)", (section, row["id"], json.dumps(row)))


def _records(con, section):
    return [json.loads(row[0]) for row in con.execute("SELECT record_json FROM daw_records WHERE section=?", (section,))]


def _tone(freq, seconds=.36):
    return [.45*math.sin(math.tau*freq*i/SR) for i in range(round(seconds*SR))]


def _rms(data):
    return math.sqrt(sum(x*x for x in data)/len(data))


def _amplitude(data, hz):
    a = b = 0.
    k = 2*math.cos(math.tau*hz/SR)
    for x in data:
        a, b = k*a - b + x, a
    return 2*math.sqrt(max(0, a*a + b*b - k*a*b))/len(data)


def _bundle(root, pack_id, entries, *, remote=False):
    folder = root / "_sources"
    folder.mkdir(parents=True, exist_ok=True)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name, payload in entries:
            z.writestr(name, payload)
    blob = data.getvalue()
    meta = dict(sha256=hashlib.sha256(blob).hexdigest())
    if remote:
        meta["url"] = "https://example.org/release.zip"
    else:
        (folder / f"{pack_id}.zip").write_bytes(blob)
    (folder / f"{pack_id}.json").write_text(json.dumps(meta))
    return blob


def test_catalog_storage_and_approval(tmp_path, model_root, monkeypatch):
    assert ip.pack_storage_root(tmp_path) == model_root
    menu = ip.list_packs(tmp_path)
    assert len(menu) == 12 and not model_root.exists()
    assert [(p["pack_id"], p["size_mb"], p["vram_gb"]) for p in menu] == [
        ("sfz-essentials", 1500, 0), ("sfz-orchestral", 2400, 0), ("sfz-band-pro", 3500, 0),
        ("synth-surge-xt", 320, 0), ("vst3-studio-pack", 480, 0), ("ir-convolution-pack", 160, 0),
        ("ai-basic-pitch", 60, 0), ("ai-demucs-6s", 1500, 4), ("ai-ace-base", 5200, 8),
        ("ai-yue-vocals", 9500, 16), ("ai-critic-aesthetics", 3000, 4), ("ai-critic-omni", 19000, 20)]
    for p in menu:
        assert type(p["vram_gb"]) is float and type(p["commercial_safe"]) is bool
        assert all(p[k] for k in ("name", "summary", "urls", "provides", "license", "install_strategy", "verify_files"))
    assert len(ip.list_packs(tmp_path, category="instruments_sfz")) == 3
    assert set(ip.PACK_CATALOG) - {p["pack_id"] for p in ip.list_packs(tmp_path, commercial_only=True)} == {
        "sfz-band-pro", "ai-yue-vocals", "ai-critic-aesthetics"}
    assert ip.list_packs(tmp_path, installed_only=True) == []
    with pytest.raises(ip.PackError, match="accept_license"):
        ip.install_pack(tmp_path, "ai-ace-base", accept_license=False)
    with pytest.raises(ip.PackError, match="research"):
        ip.install_pack(tmp_path, "sfz-band-pro", accept_license=True, allow_non_commercial=False)
    assert not model_root.exists()
    monkeypatch.setenv("AR_MODEL_ROOT", "C:/forbidden")
    assert not backends.is_c_drive_path(ip.pack_storage_root(tmp_path))
    for path in ("C:/forbidden", "/mnt/c/forbidden"):
        with pytest.raises(ip.PackError, match="C:"):
            ip.checked_path(Path(path))
        with pytest.raises(ip.PackError, match="C:"):
            host.render_instrument_track(Path(path), {}, {}, [], [])
    with pytest.raises(ip.PackError):
        ip.remove_pack(tmp_path, "../data")


def test_atomic_install_removal_live_state_and_merged_menu(tmp_path, model_root, monkeypatch):
    pid = "ir-convolution-pack"
    blob = _bundle(model_root, pid, [("rooms/hall.wav", b"hall")], remote=True)
    monkeypatch.setattr(ip, "_open", lambda url, timeout: io.BytesIO(blob))
    args = dict(action="install_pack", pack_id=pid, accept_license=True)
    assert host.instrument_action(tmp_path, None, None, args)["installed"]
    target = model_root / pid
    saved = json.loads((target / ".installed.json").read_text())
    assert saved["files"]["rooms/hall.wav"]["sha256"] == hashlib.sha256(b"hall").hexdigest()
    assert [p["pack_id"] for p in ip.list_packs(tmp_path, installed_only=True)] == [pid]
    with sqlite3.connect(":memory:") as con:
        ctx = {"app_dir": tmp_path}
        result = packs.handle("pack_list", {}, ctx, con)
        assert len(result["packs"]) == 20
        assert next(p["enabled"] for p in result["packs"] if p["pack_id"] == pid)
        assert packs.handle("pack_update_plan", {"pack_id": pid}, ctx, con)["steps"]
    monkeypatch.setattr(ip, "_open", lambda url, timeout: io.BytesIO(blob + b"tampered"))
    with pytest.raises(ip.PackError, match="SHA-256"):
        ip.install_pack(tmp_path, pid, accept_license=True)
    assert (target / "rooms/hall.wav").read_bytes() == b"hall"
    assert not list(model_root.glob(".stage-*"))
    user_file = target / "my-own.wav"
    user_file.write_bytes(b"mine")
    with pytest.raises(ip.PackError, match="Unmanaged"):
        ip.remove_pack(tmp_path, pid)
    assert user_file.read_bytes() == b"mine"
    user_file.unlink()
    (target / "rooms/hall.wav").unlink()
    assert not ip.list_packs(tmp_path, installed_only=True)
    assert ip.remove_pack(tmp_path, pid)["removed"] and not target.exists()
    assert not ip.remove_pack(tmp_path, pid)["removed"]
    target.mkdir()
    with pytest.raises(ip.PackError, match="receipt"):
        ip.remove_pack(tmp_path, pid)
    assert target.exists()


@pytest.mark.parametrize("entry", ["../escape.wav", "C:/escape.wav", "dir/../../escape.wav", "link"])
def test_unsafe_archive(tmp_path, model_root, entry):
    if entry == "link":
        entry = zipfile.ZipInfo("link.wav")
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    _bundle(model_root, "ir-convolution-pack", [(entry, b"bad")])
    with pytest.raises(ip.PackError):
        ip.install_pack(tmp_path, "ir-convolution-pack", accept_license=True)
    assert not (model_root / "ir-convolution-pack").exists()
    assert not (model_root / "escape.wav").exists()


def _project(engine="native_va", patch="warm_polysynth", **clip_options):
    track = dict(id="t", kind="midi", instrument=dict(engine=engine, patch_id=patch, params={}))
    clip = dict(id="c", track_id="t", start_tick=0, length_ticks=1200, **clip_options)
    note = dict(id="n", clip_id="c", pitch=57, velocity=115, start_tick=0, length_ticks=480)
    return dict(id="p", bpm=120, tracks=[track], clips=[clip], notes=[note])


def _render(tmp_path, p, strict=True):
    return host.render_instrument_track(tmp_path, p, p["tracks"][0], p["clips"], p["notes"],
                                        sample_rate=SR, strict=strict)


@pytest.mark.parametrize("preset", ["berlin_acid", "warm_polysynth", "fm_epiano", "dark_cello_va"])
def test_polyphonic_native_harmonics_and_cache(tmp_path, preset, monkeypatch):
    monkeypatch.setattr(sp, "_np", None)
    p = _project(patch=preset)
    path = _render(tmp_path, p)
    assert path.parent == tmp_path / "data/cache/instruments"
    with wave.open(str(path)) as wf:
        assert wf.getparams()[:3] == (2, 3, SR)
    data, _, _ = sp.read_wav_stereo_float(path)
    window = data[SR//10:SR*4//10]
    assert _amplitude(window, 220) > .012
    assert max(_amplitude(window, 220*k) for k in range(2, 8)) > .005
    original = path.read_bytes()
    assert _render(tmp_path, p) == path
    path.write_bytes(original[:-1])
    assert _render(tmp_path, p).read_bytes() == original
    p["notes"].append(dict(p["notes"][0], id="n2", pitch=64))
    chord = _render(tmp_path, p)
    assert chord != path
    data, _, _ = sp.read_wav_stereo_float(chord)
    assert _amplitude(data[SR//10:SR*4//10], 330) > .009


def test_cc_bend_and_sustain(tmp_path):
    p = _project(patch="organ_drawbar")
    dry, _, _ = sp.read_wav_stereo_float(_render(tmp_path, p))
    p["clips"][0].update(cc_events=[dict(cc=64, tick=120, value=127), dict(cc=64, tick=960, value=0),
                                  dict(cc=11, tick=600, value=16)],
                         pitch_bend=[dict(tick=240, value=8191)])
    wet, _, _ = sp.read_wav_stereo_float(_render(tmp_path, p))
    assert len(wet)-len(dry) == SR//2
    assert _rms(wet[int(.8*SR):SR]) > .003
    assert _rms(wet[int(.8*SR):SR]) < _rms(wet[int(.4*SR):int(.6*SR)]) * .25
    a, b = wet[SR//20:SR//4], wet[SR*3//10:SR//2]
    assert _amplitude(a, 220) > 5*_amplitude(a, 247)
    assert _amplitude(b, 247) > 5*_amplitude(b, 220)


def test_pad_validation():
    old = dict(audio_ref_id="a", name="hat", gain=1, pan=0)
    assert midi_tools.validate_sampler_pad(old) == old
    assert midi_tools.normalize_sampler_pads({"46": old}) == [dict(note=46, **old)]
    layer = dict(min_vel=1, max_vel=64, audio_ref_id="a")
    for invalid in (dict(pan=1.01), dict(choke_group=17), dict(gain=-1), dict(release_s=-1),
                    dict(velocity_layers=[layer, layer]), dict(round_robin=["a", ""]), dict(chromatic=1),
                    dict(pitch_semitones=25), dict(filter_q=float("nan")), dict(start_s=.5, end_s=.4)):
        with pytest.raises(midi_tools.MidiToolsError):
            midi_tools.validate_sampler_pad({**old, **invalid})


def test_sampler_layers_round_robin_choke_and_chromatic(tmp_path):
    p = _project("sampler", "")
    p["audio_refs"] = []
    for key, freq, length in [("a", 200, .18), ("b", 600, .18), ("open", 800, .8), ("closed", 1200, .04)]:
        rel = f"data/{key}.wav"
        data = _tone(freq, length)
        sp.write_wav_stereo_pcm16(tmp_path / rel, data, data, SR)
        p["audio_refs"].append(dict(id=key, relative_path=rel))
    p["tracks"][0].update(kind="sampler", drum_pads=[
        dict(note=36, velocity_layers=[dict(min_vel=1, max_vel=70, audio_ref_id="a"),
                                       dict(min_vel=71, max_vel=127, audio_ref_id="b")]),
        dict(note=37, round_robin=["b", "a"]),
        dict(note=46, audio_ref_id="open", choke_group=1),
        dict(note=42, audio_ref_id="closed", choke_group=1),
        dict(note=60, audio_ref_id="a", chromatic=True, pan=-1)])
    p["clips"][0]["length_ticks"] = 1920
    p["notes"] = [dict(clip_id="c", pitch=key, velocity=vel, start_tick=i*240, length_ticks=120)
                  for i, (key, vel) in enumerate([(36, 50), (36, 110), (37, 110), (37, 110),
                                                   (46, 110), (42, 110), (72, 110)])]
    left, right, _ = sp.read_wav_stereo_float(_render(tmp_path, p))
    for i, hz in enumerate((200, 600, 600, 200, 800, 1200, 400)):
        pos = i*SR//4
        block = left[pos:pos+round(SR*.04)]
        assert _amplitude(block, hz) > .08
        assert _amplitude(block, hz+100) < .005
    assert not any(left[int(1.31*SR):int(1.49*SR)])
    assert not any(right[int(1.5*SR):])


@pytest.mark.parametrize("engine,pid,worker,patch,option", [
    ("sfz", "sfz-essentials", "sfizz_render", "Piano.sfz", "--sfz"),
    ("surge_xt", "synth-surge-xt", "surge-xt-cli", "Bass.fxp", "--patch"),
    ("vst3", "vst3-studio-pack", "pedalboard_worker.py", "Keys.vst3", "--plugin"),
])
def test_worker_dispatch(tmp_path, model_root, monkeypatch, engine, pid, worker, patch, option):
    p = _project(engine, patch, cc_events=[dict(tick=60, cc=11, value=96)],
                 pitch_bend=[dict(tick=120, value=-8192)])
    monkeypatch.setattr(host.shutil, "which", lambda _: None)
    assert _render(tmp_path, p, False) is None
    with pytest.raises(host.InstrumentError, match="unavailable"):
        _render(tmp_path, p)
    folder = model_root / pid
    folder.mkdir(parents=True)
    (folder / patch).write_bytes(b"patch")
    (folder / worker).write_bytes(b"mock")
    if engine == "sfz":
        p["tracks"][0]["instrument"]["params"]["keyswitches"] = [{"tick": 0, "pitch": 24}]
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert str(folder / worker) in cmd
        assert cmd[cmd.index(option)+1] == str(folder / patch)
        assert Path(kwargs["env"]["TMP"]).is_relative_to(tmp_path)
        midi = midi_io.parse(Path(cmd[cmd.index("--midi")+1]).read_bytes())
        assert [n["pitch"] for n in midi] == ([24, 57] if engine == "sfz" else [57])
        assert midi.cc_events[0]["value"] == 96 and midi.pitch_bend[0]["value"] == -8192
        data = _tone(220)
        sp.write_wav_stereo_pcm16(Path(cmd[cmd.index("--wav")+1]), data, data, SR)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(host.subprocess, "run", run)
    path = _render(tmp_path, p)
    assert _render(tmp_path, p) == path and len(calls) == 1
    assert backends.inspect_wav_file(path)["sample_width"] == 3
    menu = host.instrument_action(tmp_path, None, None, {"action": "catalog"})
    assert any(item["patch_id"] == f"{pid}/{patch}" for item in menu["patches"])
    assert len(menu["native_va_presets"]) == 18 and len(menu["engines"]) == 6


def test_atomic_edits_replay_and_print(tmp_path, project_db):
    p = _project()
    for section in ("tracks", "clips", "notes"):
        _put(project_db, section, p[section][0])

    def act(**kwargs):
        return host.instrument_action(tmp_path, project_db, {"id": "p"}, dict(track_id="t", **kwargs))

    edit = dict(action="assign", engine="native_va", patch_id="fm_bell", request_id="one", expected_revision=1)
    result = act(**edit)
    assert result["revision"] == 2 and result == act(**edit)
    with pytest.raises(backends.BackendError) as err:
        act(**dict(edit, patch_id="analog_sub"))
    assert err.value.code == "daw.request_conflict"
    with pytest.raises(backends.BackendError) as err:
        act(**dict(edit, request_id="two"))
    assert err.value.code == "daw.revision_conflict"
    first = act(action="render_track", sample_rate=SR)
    second = act(action="render_track", sample_rate=SR)
    assert not first["cached"] and second["cached"] and first["sha256"] == second["sha256"]
    assert first["engine_used"] == "native_va" and first["duration_s"] > .5
    pad = dict(action="set_pad", note=42, audio_ref_id="hat", expected_revision=2, request_id="pad")
    with pytest.raises(host.InstrumentError, match="Missing sample"):
        act(**pad)
    _put(project_db, "audio_refs", {"id": "hat"})
    assert act(**pad)["revision"] == 3
    track = _records(project_db, "tracks")[0]
    assert track["drum_pads"][0]["audio_ref_id"] == "hat" and track["instrument"]["engine"] == "sampler"


@pytest.mark.parametrize("gap", [0, .08])
def test_yin_melody_to_project(tmp_path, project_db, monkeypatch, gap):
    monkeypatch.setattr(sp, "_np", None)
    monkeypatch.setattr(elastic, "_np", None)
    data = []
    for hz in (220, 330, 440):
        data.extend(_tone(hz))
        data.extend([0.]*round(gap*SR))
    sp.write_wav_stereo_pcm24(tmp_path / "data/melody.wav", data, data, SR)
    args = dict(action="audio_to_midi", relative_path="data/melody.wav", expected_revision=1, request_id="melody",
                include_pitch_bend=True, start_tick=480)
    if gap:
        _put(project_db, "tracks", dict(id="existing", kind="midi"))
        args["target_track_id"] = "existing"
    project = dict(id="p", bpm=120)
    result = elastic.elastic_action(tmp_path, project_db, project, args)
    assert result == elastic.elastic_action(tmp_path, project_db, project, args)
    assert result["note_count"] == 3 and result["revision"] == 2 and result["engine"] == "yin"
    assert len(_records(project_db, "tracks")) == 1
    clip, = _records(project_db, "clips")
    assert clip["start_tick"] == 480 and clip["pitch_bend"][-1]["value"] == 0
    notes = sorted(_records(project_db, "notes"), key=lambda n: n["start_tick"])
    assert [n["pitch"] for n in notes] == [57, 64, 69]
    assert all(n["clip_id"] == clip["id"] and 300 < n["length_ticks"] < 380 for n in notes)


def test_installed_basic_pitch_worker(tmp_path, project_db, model_root):
    script = b'import sys,json\nwith open(sys.argv[-1], "w") as f: json.dump([[0,.2,60,99,[]],[0,.3,67,88,[]]], f)\n'
    _bundle(model_root, "ai-basic-pitch", [("nmp.onnx", b"fixture"), ("worker.py", script)])
    ip.install_pack(tmp_path, "ai-basic-pitch", accept_license=True)
    data = _tone(330)
    sp.write_wav_stereo_pcm16(tmp_path / "data/audio.wav", data, data, SR)
    args = dict(action="audio_to_midi", relative_path="data/audio.wav", expected_revision=1, request_id="chord")
    result = elastic.elastic_action(tmp_path, project_db, dict(id="p", bpm=120), args)
    assert result["engine"] == "basic_pitch" and result["pitches"] == [60, 67]


def test_model_revision_and_hashed_weights(tmp_path, model_root, monkeypatch):
    sha = "a"*40
    values = {"model.safetensors": b"weights", "config.json": b"{}"}
    manifest = {"sha": sha, "siblings": [
        {"rfilename": name, "lfs": {"sha256": hashlib.sha256(payload).hexdigest()}}
        for name, payload in values.items()] + [{"rfilename": "skip.py"}]}

    def read(url, timeout):
        if "api/models/" in url:
            return io.BytesIO(json.dumps(manifest).encode())
        assert f"resolve/{sha}/" in url
        return io.BytesIO(values[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(ip, "_open", read)
    pid = "ai-ace-base"
    assert ip.install_pack(tmp_path, pid, accept_license=True)["files"] == 2
    path = model_root / pid / "acestep-v15-base/model.safetensors"
    assert path.read_bytes() == b"weights"
    values["model.safetensors"] = b"different"
    with pytest.raises(ip.PackError, match="SHA-256"):
        ip.install_pack(tmp_path, pid, accept_license=True)
    assert path.read_bytes() == b"weights"
    assert ip.remove_pack(tmp_path, pid)["removed"]


def test_published_bundle_lookup_and_junction_guard(tmp_path, model_root, monkeypatch):
    pid = "ir-convolution-pack"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("plate.wav", b"impulse")
    digest = hashlib.sha256(buf.getvalue()).hexdigest()
    index = [{"assets": [dict(name=pid+".zip", digest="sha256:"+digest,
                              browser_download_url="https://example.org/plate.zip")]}]
    monkeypatch.setattr(ip, "_metadata", lambda url, timeout: index)
    monkeypatch.setattr(ip, "_open", lambda url, timeout: io.BytesIO(buf.getvalue()))
    assert ip.install_pack(tmp_path, pid, accept_license=True)["installed"]
    original = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda self: self == model_root or original(self))
    with pytest.raises(ip.PackError, match="links"):
        ip.remove_pack(tmp_path, pid)
    assert (model_root / pid / "plate.wav").is_file()


def test_essentials_installs_renderer_and_sample_libraries(tmp_path, model_root, monkeypatch):
    renderer = io.BytesIO()
    if sys.platform == "win32":
        executable = "sfizz_render.exe"
        with zipfile.ZipFile(renderer, "w") as z:
            z.writestr("sfizz/bin/" + executable, b"test")
    else:
        executable = "sfizz_render"
        with tarfile.open(fileobj=renderer, mode="w:gz") as tar:
            entry = tarfile.TarInfo("sfizz/bin/" + executable)
            entry.size = 4
            tar.addfile(entry, io.BytesIO(b"test"))
    pin = dict(url="https://example.org/sfizz", sha256=hashlib.sha256(renderer.getvalue()).hexdigest())
    monkeypatch.setattr(ip, "_release", lambda *_: pin)
    pid = "sfz-essentials"
    assets = {pin["url"]: renderer.getvalue()}
    for url, name in zip(ip.PACK_CATALOG[pid]["urls"][1:], ("Salamander", "drums", "rhodes"), strict=True):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr(name + ".sfz", b"patch")
            z.writestr(name + ".wav", b"sample")
            z.writestr(name + ".exe", b"ignored")
        assets[url] = archive.getvalue()
    monkeypatch.setattr(ip, "_open", lambda url, timeout: io.BytesIO(assets[url]))
    assert ip.install_pack(tmp_path, pid, accept_license=True)["files"] == 7
    assert host._worker(model_root, "sfz") == [str(model_root / pid / "bin" / executable)]
    catalog = host.instrument_action(tmp_path, None, None, dict(action="catalog", installed_only=True))
    assert len(catalog["patches"]) == 3 and len(catalog["packs"]) == 1
    assert not (model_root / pid / "drums.exe").exists()


def test_fluidsynth_bank_program_and_controllers(tmp_path, monkeypatch):
    p = _project("fluidsynth", "", cc_events=[dict(tick=0, cc=64, value=127)],
                 pitch_bend=[dict(tick=120, value=6000)])
    p["tracks"][0]["instrument"]["params"] = dict(bank_msb=2, bank_lsb=10, program=23)
    sf = tmp_path / "data/soundfonts/gm.sf2"
    sf.parent.mkdir(parents=True)
    sf.write_bytes(b"bank")
    monkeypatch.setattr(host.midi_render, "_find_soundfont", lambda _: sf)

    def play(app_dir, project, track_id, *, sample_rate, bit_depth):
        assert track_id == "t" and sample_rate == SR and bit_depth == 24
        midi = midi_io.parse(midi_io.build(project))
        assert midi.clips[0]["bank_msb"] == 2 and midi.clips[0]["bank_lsb"] == 10
        assert midi.clips[0]["program"] == 23 and midi.pitch_bend[0]["value"] == 6000
        assert midi.cc_events[-1]["cc"] == 64
        data = _tone(440)
        target = app_dir / "data/fluid.wav"
        sp.write_wav_stereo_pcm16(target, data, data, sample_rate)
        return target

    monkeypatch.setattr(host.midi_render, "render_track_wav", play)
    path = _render(tmp_path, p)
    assert backends.inspect_wav_file(path)["sample_width"] == 3


def test_voice_modulation_brightness_and_loop(tmp_path):
    p = _project(patch="warm_polysynth")
    p["clips"][0].update(loop_enabled=True, loop_length_ticks=480, length_ticks=960)
    p["notes"][0]["length_ticks"] = 240
    p["tracks"][0]["instrument"]["params"] = dict(release_s=.01, cutoff_hz=460, filter_env=0)

    def samples(cc, value):
        p["clips"][0]["cc_events"] = [dict(cc=cc, tick=0, value=value)]
        return sp.read_wav_stereo_float(_render(tmp_path, p))[0]

    low = samples(74, 12)
    high = samples(74, 108)
    assert _amplitude(high[:SR//4], 660) > 5*_amplitude(low[:SR//4], 660)
    assert not any(high[SR*3//10:SR//2])
    assert high[:SR//4] == high[SR//2:3*SR//4]
    assert samples(1, 0) != samples(1, 127)


def test_basic_pitch_verified_wheel_venv_stages_under_model_root(tmp_path, model_root, monkeypatch):
    blob = b"test wheel"
    sha = hashlib.sha256(blob).hexdigest()
    monkeypatch.setattr(ip, "_WHEEL_SHA", sha)
    monkeypatch.setattr(ip, "_metadata", lambda *_: dict(urls=[dict(url="https://example.org/wheel",
                                                                   digests={"sha256": sha})]))
    monkeypatch.setattr(ip, "_open", lambda *_: io.BytesIO(blob))
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        work = Path(kwargs["cwd"])
        assert work.parent == model_root
        assert all(Path(kwargs["env"][k]) == work for k in ("TMP", "HOME", "HF_HOME", "TORCH_HOME"))
        if "venv" in cmd:
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").write_bytes(b"python")
            (venv / "nmp.onnx").write_bytes(b"model")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ip.subprocess, "run", run)
    assert ip.install_pack(tmp_path, "ai-basic-pitch", accept_license=True)["installed"]
    assert len(calls) == 4 and "onnxruntime" in calls[2]
    assert (model_root / "ai-basic-pitch/venv/nmp.onnx").is_file()


def test_transcribe_trimmed_clip_preserves_source(tmp_path, project_db):
    data = _tone(220, .5) + _tone(440, .5)
    sp.write_wav_stereo_pcm16(tmp_path / "data/take.wav", data, data, SR)
    source = dict(id="source", track_id="original", kind="audio", relative_path="data/take.wav",
                  offset_ticks=480, length_ticks=480, start_tick=960)
    _put(project_db, "clips", source)
    args = dict(action="audio_to_midi", request_id="trim", expected_revision=1, clip_id="source")
    result = elastic.elastic_action(tmp_path, project_db, dict(id="p", bpm=120), args)
    assert result["pitches"] == [69]
    clips = {row["id"]: row for row in _records(project_db, "clips")}
    assert clips["source"] == source and clips[result["clip_id"]]["start_tick"] == 960
