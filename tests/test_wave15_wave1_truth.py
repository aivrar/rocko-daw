"""Track 1A regression tests with independent signal and SMF measurements."""
from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch
import wave

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import audio_meter as meter  # noqa: E402
import backends  # noqa: E402
import db  # noqa: E402
import elastic  # noqa: E402
import midi_io  # noqa: E402
import midi_render  # noqa: E402
import sample_prep as sp  # noqa: E402
from timemap import PPQ, TimeMap  # noqa: E402


def _tone(sr, frequency, duration=1.0, level=0.4):
    return [level * math.sin(math.tau * frequency * i / sr) for i in range(round(duration * sr))]


def _goertzel(data, sr, hz):
    coeff = 2 * math.cos(math.tau * hz / sr)
    prev = older = 0.0
    for x in data:
        prev, older = x + coeff * prev - older, prev
    return 2 * math.sqrt(max(0, prev*prev + older*older - coeff*prev*older)) / len(data)


@pytest.mark.parametrize("preset", ["deep_sub_pulse", "reese_bass", "trap_808_sub"])
@pytest.mark.parametrize("root", "C C# D D# E F F# G G# A A# B".split())
def test_bass_fundamental_in_every_key(preset, root):
    sr = 44100
    left, right, _ = sp._synth_techno_loop(preset, bpm=120, bars=1, root=root,
                                             scale="phrygian", seed=1, sr=sr)
    # Box-filter to 1.47 kHz, then search the full bass band independently of the key.
    step = 30
    mono = [(sum(left[i:i+step]) + sum(right[i:i+step])) / (2*step)
            for i in range(0, len(left), step)]
    windowed = [x * (0.5 - 0.5 * math.cos(math.tau * i / len(mono))) for i, x in enumerate(mono)]

    def amplitude(hz):
        return _goertzel(windowed, sr / step, hz)

    coarse = max((i / 4 for i in range(28*4, 96*4)), key=amplitude)
    measured = max((coarse + j / 100 for j in range(-15, 16)), key=amplitude)
    assert amplitude(measured) > 0.02
    pitch_class = "C C# D D# E F F# G G# A A# B".split().index(root)
    cents = (1200 * math.log2(measured / 440) + 6900 - 100*pitch_class + 600) % 1200 - 600
    assert abs(cents) <= 5, (root, preset, measured, cents)


@pytest.mark.parametrize("stdlib", [False, True])
def test_sinc_imaging_and_passband(monkeypatch, stdlib):
    if stdlib:
        monkeypatch.setattr(elastic, "_np", None)
    ratio = 44100 / 48000
    for hz in (10000, 15000):
        source = _tone(44100, hz, 0.2)
        output = elastic.resample_sinc(source, ratio, 44100)
        assert len(output) == 9600
        # Discard the boundary extension and retain a whole number of cycles.
        signal = output[480:-480]
        level = _goertzel(signal, 48000, hz)
        assert abs(20 * math.log10(level / 0.4)) < 0.5
        if hz == 10000:
            image = _goertzel(signal, 48000, 48000 - (44100 - hz))
            assert image / level < 10 ** (-75/20)
            # Also bound the combined residual across all image frequencies.
            reference = _tone(48000, hz, 0.18, level)
            residual = math.sqrt(sum((x-y)**2 for x, y in zip(signal, reference)) / len(signal))
            assert math.sqrt(2) * residual / level < 10 ** (-75/20)
            assert sp._resample_linear(source, ratio) == output


def _timeline():
    return dict(id="timeline",
                tempo_map=[dict(tick=0, bpm=100.0, curve="linear"),
                           dict(tick=3360, bpm=140.0, curve="step"),
                           dict(tick=4800, bpm=118.125, curve="step")],
                meter_map=[dict(bar=0, numerator=7, denominator=8),
                           dict(bar=2, numerator=3, denominator=4)])


def test_uniform_and_ramp_clock():
    assert PPQ == 480
    plain = TimeMap.from_project({"bpm": 127.375})
    assert plain.is_uniform_4_4()
    for tick in (-1, 0, 1, 512.5, 14000, 3500023.75):
        assert plain.tick_to_seconds(tick) == tick * 60.0 / (127.375 * 480.0)
    clock = TimeMap.from_project(dict(bpm=120, meta=[dict(id="other"), _timeline()]))
    assert not clock.is_uniform_4_4()
    assert clock.bpm_at_tick(1680) == 120
    assert clock.bar_ticks(1) == (1680, 1680)
    assert clock.bar_ticks(2) == (3360, 1440)
    assert clock.meter_at_tick(3360) == (3, 4)
    assert clock.tick_to_bar_beat(1680 + 240 * 6.5) == (2, 7, 0.5)
    assert clock.tick_to_seconds(3360) == pytest.approx(60 * 3360 * math.log(1.4) / (40 * 480))
    for tick in (-100, 0, 0.001, 203.2, 1680, 3359.99, 3360, 4800, 2345678):
        seconds = clock.tick_to_seconds(tick)
        assert abs(clock.seconds_to_tick(seconds) - tick) < 1e-6
        assert abs(clock.tick_to_seconds(clock.seconds_to_tick(seconds)) - seconds) < 1e-6


@pytest.mark.parametrize(("n", "d"), [(4, 4), (3, 4), (6, 8), (5, 4), (7, 8), (12, 8)])
def test_meter_changes_and_partial_bar(n, d):
    clock = TimeMap(meter_map=[dict(tick=720, numerator=n, denominator=d)])
    assert clock.bar_ticks(0) == (0, 720)
    assert clock.bar_ticks(1) == (720, 1920 * n // d)
    assert clock.tick_to_bar_beat(720 + 1920 * n // d) == (3, 1, 0.0)


def _midi_project():
    clip = dict(id="c", track_id="t", length_ticks=960, start_tick=0,
                cc_events=[dict(tick=i*120, cc=cc, value=v)
                           for i, (cc, v) in enumerate([(1, 51), (11, 123), (64, 127)])],
                pitch_bend=[dict(tick=i*80, value=v) for i, v in enumerate([-8192, 1234, 8191])],
                aftertouch=[dict(tick=5, value=7), dict(tick=35, value=115, pitch=60)])
    return dict(bpm=120, meta=[_timeline()], tracks=[dict(id="t", channel=4, program=7)],
                clips=[clip], notes=[dict(clip_id="c", pitch=60, start_tick=t, length_ticks=360,
                                         velocity=70+i) for i, t in enumerate((0, 0, 120))])


def test_smf_conductor_controllers_pressure_and_fifo():
    project = _midi_project()
    data = midi_io.build(project)
    assert b"\xff\x58\x04\x07\x03" in data
    assert b"\xff\x51\x03" + (600000).to_bytes(3, "big") in data
    result = midi_io.parse(data)
    assert result["tempo_map"] == _timeline()["tempo_map"]
    assert result["meter_map"] == TimeMap.from_project(project).meter_events()
    assert result.clips[0]["channel"] == 4
    for key in ("cc_events", "pitch_bend", "aftertouch"):
        assert result[key] == result["clips"][0][key] == project["clips"][0][key]
    assert result["notes"] == list(result)
    assert [(x["start_tick"], x["length_ticks"], x["velocity"]) for x in result] == [
        (0, 360, 70), (0, 360, 71), (120, 360, 72)]


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "data" / "source.wav"
    data = _tone(44100, 440)
    sp.write_wav_stereo_pcm16(path, data, data, 44100)
    return path


def _copy_cli(cmd, **kwargs):
    shutil.copyfile(cmd[-2], cmd[-1])
    return subprocess.CompletedProcess(cmd, 0, "", "")


def test_rubberband_flags_markers_cache_and_atomic_failure(tmp_path, source, monkeypatch):
    monkeypatch.setattr(elastic, "has_rubberband", lambda: "rubberband-r3")
    calls = []

    def run(cmd, **options):
        calls.append(cmd)
        assert Path(options["env"]["TMP"]).is_relative_to(tmp_path / "data/runtime")
        assert Path(cmd[cmd.index("--timemap")+1]).read_text().splitlines() == ["0 0", "44100 55125"]
        return _copy_cli(cmd, **options)

    monkeypatch.setattr(elastic.subprocess, "run", run)
    opts = dict(time_ratio=1.25, pitch_semitones=2, fine_cents=25, mode="r3_percussive",
                formant_preserve=True, markers=[dict(src_s=0, dst_s=0), dict(src_s=1, dst_s=1.25)])
    path, info = elastic.render_warped_wav(tmp_path, source, **opts)
    assert path.parent == tmp_path / "data/cache/warped"
    assert info["tempo_preserved"] and not info["cached"]
    assert calls[0][:9] == ["rubberband-r3", "--fine", "--crisp", "5", "-F", "-t", "1.25", "-p", "2.25"]
    with wave.open(str(path), "rb") as wav:
        assert wav.getsampwidth() == 3
    path2, info2 = elastic.render_warped_wav(tmp_path, source, **opts)
    assert path2 == path and info2["cached"] and len(calls) == 1
    monkeypatch.setattr(elastic.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "error"))
    with pytest.raises(elastic.ElasticError):
        elastic.render_warped_wav(tmp_path, source, pitch_semitones=-3)
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.skipif(not elastic.has_rubberband(), reason="Rubber Band CLI unavailable")
def test_real_rubberband_changes_pitch_at_constant_tempo(tmp_path, source):
    path, info = elastic.render_warped_wav(tmp_path, source, pitch_semitones=12)
    data, _, sr = sp.read_wav_stereo_float(path)
    assert info["tempo_preserved"] and abs(len(data) / sr - 1.0) < 0.02
    assert _goertzel(data, sr, 880) > 5 * _goertzel(data, sr, 440)


def test_varispeed_and_input_checks(tmp_path, source, monkeypatch):
    monkeypatch.setattr(elastic, "has_rubberband", lambda: None)
    path, info = elastic.render_warped_wav(tmp_path, source, pitch_semitones=12, target_sr=48000)
    assert info["engine"] == "sinc_fallback" and not info["tempo_preserved"]
    with wave.open(str(path), "rb") as wav:
        assert wav.getparams()[:4] == (2, 3, 48000, 24000)
    with pytest.raises(elastic.ElasticError, match="C:"):
        elastic.render_warped_wav(tmp_path, Path("C:/forbidden.wav"))
    with patch.object(sp, "_is_symlink_or_junction", side_effect=lambda p: p == source.parent):
        with pytest.raises(elastic.ElasticError, match="links"):
            elastic.render_warped_wav(tmp_path, source)


@pytest.fixture
def project_db(tmp_path):
    (tmp_path / "data").mkdir(exist_ok=True)
    con = db.connect(str(tmp_path / "data" / "project.db"))
    try:
        con.execute("INSERT INTO daw_projects VALUES ('p','Test',120,1,0,0)")
        yield con
    finally:
        con.close()


def test_prepare_preserve_tempo_and_pcm24(tmp_path, source, project_db, monkeypatch):
    project = dict(id="p", bpm=120)
    monkeypatch.setattr(elastic, "has_rubberband", lambda: "rubberband-r3")
    monkeypatch.setattr(elastic.subprocess, "run", _copy_cli)
    args = dict(relative_path="data/source.wav", preserve_tempo=True, pitch_semitones=2, bit_depth=24)
    result = sp.prepare_sample(project_db, project, args, tmp_path)
    assert "pitch_elastic:+2.00st" in result["dsp_applied"]
    assert "warning:varispeed_tempo_shifted" not in result["dsp_applied"]
    assert result["duration_s"] == 1 and result["sample_width"] == 3
    again = sp.prepare_sample(project_db, project, dict(audio_ref_id=result["audio_ref_id"]), tmp_path)
    assert again["sample_width"] == 3 and again["sha256"] == result["sha256"]
    monkeypatch.setattr(elastic, "has_rubberband", lambda: None)
    fallback = sp.prepare_sample(project_db, project, args, tmp_path)
    assert "warning:varispeed_tempo_shifted" in fallback["dsp_applied"]


def test_pcm24_preserves_low_bits_and_import(tmp_path):
    path = tmp_path / "lo.wav"
    data = [x / 8388608 for x in (-8388608, -11, -1, 0, 1, 11, 8388607)]
    with patch.object(sp, "_np", None):
        sp.write_wav_stereo_pcm24(path, data, data[::-1], 44100)
    imported = tmp_path / "import.wav"
    info, _ = sp.convert_import(path, imported, 2048)
    assert info["sample_width"] == 3
    assert sp.read_wav_stereo_float(imported) == (data, data[::-1], 44100)


def test_detect_slice_align_warp_and_idempotency(tmp_path, project_db, monkeypatch):
    monkeypatch.setattr(elastic, "has_rubberband", lambda: None)
    path = tmp_path / "data" / "hits.wav"
    hits = [0.0] * 16000
    for i in (1600, 1800, 5600, 9600):
        hits[i] = 0.9
    sp.write_wav_stereo_pcm16(path, hits, [-s for s in hits], 16000)
    for np in (elastic._np, None):
        with patch.object(elastic, "_np", np):
            assert elastic.detect_transients(path) == pytest.approx([0.1, 0.35, 0.6])

    def invoke(action, rev, **extra):
        args = dict(project_id="p", action=action, relative_path="data/hits.wav",
                    expected_revision=rev, request_id=action, **extra)
        return elastic.elastic_action(tmp_path, project_db, dict(id="p", bpm=120), args)

    assert invoke("detect_transients", 1)["transient_count"] == 3
    sliced = invoke("slice_to_sampler", 1)
    assert sliced["revision"] == 2 and sliced["slice_count"] == 3
    assert invoke("slice_to_sampler", 1) == sliced
    track = json.loads(project_db.execute("SELECT record_json FROM daw_records WHERE section='tracks'").fetchone()[0])
    assert [p["audio_ref_id"] for p in track["drum_pads"]] == sliced["audio_ref_ids"]
    with pytest.raises(elastic.ElasticError) as conflict:
        invoke("slice_to_sampler", 1, start_note=48)
    assert conflict.value.code == "daw.request_conflict"
    with pytest.raises(elastic.ElasticError) as stale:
        invoke("warp", 1)
    assert stale.value.code == "daw.revision_conflict"
    assert invoke("align_downbeat", 2)["duration_s"] == 0.9
    assert invoke("pitch_shift", 3, pitch_semitones=12)["duration_s"] == 0.5
    assert invoke("time_stretch", 4, time_ratio=1.5)["duration_s"] == 1.5
    markers = [dict(src_s=0, dst_s=0), dict(src_s=0.5, dst_s=0.25), dict(src_s=1, dst_s=1)]
    warped = invoke("warp", 5, markers=markers)
    assert warped["revision"] == 6
    assert elastic.detect_transients(tmp_path / warped["relative_path"]) == pytest.approx([0.05, 0.175, 0.4], abs=0.002)


def test_fluidsynth_loop_cache_and_verified_fallback(tmp_path, monkeypatch):
    project = _midi_project()
    project["tracks"][0].update(bank_msb=1, bank_lsb=2)
    project["clips"][0].update(loop_enabled=True, loop_length_ticks=480)
    monkeypatch.setattr(midi_render, "_find_fluidsynth", lambda: None)
    assert midi_render.render_track_wav(tmp_path, project, "t") is None
    monkeypatch.setattr(midi_render, "_find_fluidsynth", lambda: "fluidsynth")
    monkeypatch.setattr(midi_render, "_find_soundfont", lambda app: tmp_path / "gm.sf2")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        result = midi_io.parse(Path(cmd[-1]).read_bytes())
        assert len(result) == 6 and result.clips[0]["program"] == 7
        assert result.clips[0]["bank_lsb"] == 2 and "synth.midi-bank-select=mma" in cmd
        assert len(result.pitch_bend) == 6 and result.cc_events[-1]["tick"] == 720
        assert result.tempo_map == _timeline()["tempo_map"]
        if "-O" in cmd:
            assert cmd[cmd.index("-O")+1] == "s24"
            return subprocess.CompletedProcess(cmd, 1, "", "unsupported")
        sp.write_wav_stereo_pcm16(Path(cmd[cmd.index("-F")+1]), [0.1]*32, [0.2]*32, 48000)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(midi_render.subprocess, "run", run)
    path = midi_render.render_track_wav(tmp_path, project, "t")
    assert path.parent == tmp_path / "data/cache/instruments"
    assert midi_render.render_track_wav(tmp_path, project, "t") == path and len(calls) == 2
    project["clips"][0]["pitch_bend"][1]["value"] = -900
    assert midi_render.render_track_wav(tmp_path, project, "t") != path
    project["clips"][0]["muted"] = True
    assert midi_render.render_track_wav(tmp_path, project, "t") is None


def test_meter_large_file_and_loudness_windows(tmp_path, monkeypatch):
    path = tmp_path / "data" / "levels.wav"
    audio = _tone(8000, 1000, 5, 0.05) + _tone(8000, 1000, 5, 0.5)
    sp.write_wav_stereo_pcm24(path, audio, audio, 8000)
    assert meter.MAX_WAV_BYTES == 4 * 1024**3
    stat = Path.stat

    def big(p, **kwargs):
        actual = stat(p, **kwargs)
        if p == path:
            from types import SimpleNamespace
            return SimpleNamespace(st_size=150 * 1024**2, st_mode=actual.st_mode)
        return actual

    monkeypatch.setattr(Path, "stat", big)
    measured = meter.analyze_wav(tmp_path, {"wav_path": "data/levels.wav"})
    assert measured["bytes"] == 150 * 1024**2
    assert measured["momentary_max_lufs"] == pytest.approx(-6, abs=0.4)
    assert measured["short_term_max_lufs"] == pytest.approx(-6, abs=0.4)
    assert measured["loudness_range_lu"] == pytest.approx(20, abs=0.25)


@pytest.mark.parametrize(("tp", "verdict"), [(0.1, "clipping"), (-0.5, "hot_master"), (-1.2, "healthy_headroom")])
def test_true_peak_verdict(tp, verdict):
    assert meter._meter_verdict(0.7, -3, -8, 5, 3, 0, true_peak_dbtp=tp, integrated_lufs=-12)[0] == verdict


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg CLI unavailable")
@pytest.mark.parametrize("extension", ["flac", "mp3", "ogg"])
def test_streaming_compressed_meter(tmp_path, source, extension):
    encoded = source.with_suffix("." + extension)
    proc = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), str(encoded)],
                          capture_output=True, env=backends.runtime_tmp_env(tmp_path)[0])
    if proc.returncode:
        pytest.skip(f"FFmpeg encoder for {extension} unavailable")
    values = meter.analyze_wav(tmp_path, dict(wav_path=str(encoded)))
    assert values["bit_depth"] == 24 and values["sample_rate"] == 44100
    assert values["duration_s"] == pytest.approx(1.0, abs=0.025)
    assert values["peak_dbfs"] == pytest.approx(-8.0, abs=1)


def test_clip_pitch_preserves_window_and_formants(tmp_path, project_db, source, monkeypatch):
    clip = dict(id="c", track_id="t", relative_path="data/source.wav", kind="audio",
                start_tick=720, length_ticks=2400, offset_ticks=160, loop_enabled=True, loop_length_ticks=800)
    project_db.execute("INSERT INTO daw_records VALUES ('p','clips','c',?)", (json.dumps(clip),))
    args = dict(action="pitch_shift", request_id="clip", expected_revision=1,
                clip_id="c", pitch_semitones=2.0, mode="r3_formant")
    monkeypatch.setattr(elastic, "has_rubberband", lambda: "rubberband-r3")

    def run(cmd, **kwargs):
        assert "-F" in cmd and "--fine" in cmd
        with wave.open(cmd[-2]) as promoted:
            assert promoted.getsampwidth() == 3
        return _copy_cli(cmd)

    monkeypatch.setattr(elastic.subprocess, "run", run)
    result = elastic.elastic_action(tmp_path, project_db, dict(id="p", bpm=120), args)
    current = json.loads(project_db.execute("SELECT record_json FROM daw_records WHERE id='c'").fetchone()[0])
    assert current == {**clip, "audio_ref_id": result["audio_ref_id"], "relative_path": result["relative_path"]}
    assert Path(result["relative_path"]).parts[:2] == ("data", "outputs")


@pytest.mark.parametrize("interruption", ["concurrent_edit", "publish_error"])
def test_action_rechecks_revision_and_rolls_back_files(tmp_path, project_db, source, monkeypatch, interruption):
    import main

    args = dict(action="warp", mode="varispeed", relative_path="data/source.wav",
                expected_revision=1, request_id="publish")
    original = elastic.render_warped_wav

    def render(*a, **kw):
        value = original(*a, **kw)
        assert not project_db.in_transaction
        project_db.execute("UPDATE daw_projects SET revision=2 WHERE id='p'")
        return value

    def fail(*a):
        raise OSError("Simulated database failure after file publication")

    if interruption == "concurrent_edit":
        monkeypatch.setattr(elastic, "render_warped_wav", render)
    else:
        monkeypatch.setattr(main, "_remember", fail)
    with pytest.raises(elastic.ElasticError) as caught:
        elastic.elastic_action(tmp_path, project_db, dict(id="p", bpm=120), args)
    if interruption == "concurrent_edit":
        assert caught.value.code == "daw.revision_conflict"
        assert caught.value.extra["current_revision"] == 2
    else:
        assert project_db.execute("SELECT revision FROM daw_projects").fetchone()[0] == 1
    assert not list((tmp_path / "data/outputs").rglob("*.wav"))
    assert not project_db.execute("SELECT 1 FROM daw_records").fetchone()
    assert not project_db.execute("SELECT 1 FROM daw_requests").fetchone()


def test_instrument_cache_refuses_truncated_output(tmp_path, monkeypatch):
    project = _midi_project()
    monkeypatch.setattr(midi_render, "_find_fluidsynth", lambda: "fluidsynth")
    monkeypatch.setattr(midi_render, "_find_soundfont", lambda app: tmp_path / "gm.sf2")

    def run(cmd, **kwargs):
        target = Path(cmd[cmd.index("-F")+1])
        sp.write_wav_stereo_pcm24(target, [0.1]*64, [0.2]*64, 48000)
        target.write_bytes(target.read_bytes()[:-1])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(midi_render.subprocess, "run", run)
    with pytest.raises(midi_render.RenderError, match="truncated"):
        midi_render.render_track_wav(tmp_path, project, "t")
    assert not list((tmp_path / "data/cache/instruments").iterdir())


def test_declining_ramp_and_exact_step_boundaries():
    clock = TimeMap(120.25, [dict(tick=123, bpm=320, curve="linear"),
                             dict(tick=65700, bpm=20), dict(tick=82000, bpm=101.5)])
    assert clock.tick_to_seconds(123) == 123 * 60.0 / (120.25 * PPQ)
    assert clock.bpm_at_tick(65700) == 20.0
    for tick in range(0, 100000, 83):
        assert clock.seconds_to_tick(clock.tick_to_seconds(tick)) == pytest.approx(tick, abs=1e-7)
