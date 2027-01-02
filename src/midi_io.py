"""Pure-Python Standard MIDI File (SMF Type 1, 480 PPQ) encoder and decoder."""
from __future__ import annotations

from collections import defaultdict, deque
import re
import struct
from typing import Any

from timemap import PPQ, TimeMap

# Whole-word phrases mapped to (family, zero-based GM program, names a specific
# instrument). The first match wins, so compound names precede their parts.
_GM_VOICES = tuple((re.compile(rf"\b{phrase}s?\b"), family, program, specific)
                   for phrase, family, program, specific in (
    ("electric piano", "keys", 4, True),
    ("e piano", "keys", 4, True),
    ("epiano", "keys", 4, True),
    ("rhodes", "keys", 4, True),
    ("organ", "keys", 16, True),
    ("marimba", "mallet", 12, True),
    ("vibraphone", "mallet", 11, True),
    ("bell", "mallet", 14, True),
    ("pizzicato", "pluck", 45, True),
    ("pizz", "pluck", 45, True),
    ("pluck", "pluck", 45, True),
    ("bass guitar", "bass", 33, True),
    ("guitar", "guitar", 29, True),
    ("cello", "strings", 42, True),
    ("synth string", "strings", 50, True),
    ("string", "strings", 48, True),
    ("ensemble", "strings", 48, True),
    ("brass", "brass", 62, True),
    ("choir", "choir", 52, True),
    ("piano", "keys", 0, True),
    ("grand", "keys", 0, True),
    ("keys", "keys", 0, False),
    ("sub", "bass", 39, False),
    ("subbass", "bass", 39, False),
    ("bass", "bass", 38, False),
    ("bassline", "bass", 38, False),
    ("drone", "pad", 95, False),
    ("atmos", "pad", 95, False),
    ("atmosphere", "pad", 95, False),
    ("pad", "pad", 89, False),
    ("acid", "lead", 81, False),
    ("saw", "lead", 81, False),
    ("lead", "lead", 81, False),
    ("arp", "arp", 80, False),
    ("square", "arp", 80, False),
))
_DEFAULT_PROGRAM = 81  # The built-in "synth" voice is a saw lead.
# Voices this broad may be narrowed within their family by the track name.
_BROAD_PROGRAMS = frozenset({0, 38, 48, 89})


def _gm_match(text: Any, family: str | None = None):
    words = " ".join(re.findall(r"[a-z]+", str(text or "").lower()))
    return next((row for row in _GM_VOICES
                 if (family is None or row[1] == family) and row[0].search(words)), None)


def _midi_byte(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 127 else None


def gm_program(track: dict[str, Any]) -> int:
    """Return the zero-based General MIDI program for a melodic track.

    An explicit integer `program` wins, then the voice, then the track name. The
    editor offers only broad voices, so a "pad" named "Cello" plays a cello and a
    "bass" named "Sub" a sub bass, while a "piano" named "Strings" stays a piano.
    """
    explicit = _midi_byte(track.get("program"))
    if explicit is not None:
        return explicit
    voice, name = _gm_match(track.get("voice")), _gm_match(track.get("name"))
    if voice is None:
        return name[2] if name else _DEFAULT_PROGRAM
    if name and name[3] and not voice[3]:
        return name[2]
    if voice[2] in _BROAD_PROGRAMS:
        voice = _gm_match(track.get("name"), voice[1]) or voice
    return voice[2]


def program_events(track: dict[str, Any], chan: int) -> tuple[bytes, ...]:
    """Bank Select (when specified) followed by Program Change for one channel.

    Channel 10 already selects a drum kit, so it only changes on explicit request.
    """
    program = _midi_byte(track.get("program"))
    if chan == 9 and program is None:
        return ()
    banks = ((cc, _midi_byte(track.get(key))) for cc, key in ((0, "bank_msb"), (32, "bank_lsb")))
    return (*(bytes([0xB0 | chan, cc, value]) for cc, value in banks if value is not None),
            bytes([0xC0 | chan, gm_program(track)]))


def _vlq_encode(value: int) -> bytes:
    value = min(max(0, int(value)), 0x0FFFFFFF)
    chunks = [value & 0x7F]
    value >>= 7
    while value:
        chunks.append((value & 0x7F) | 0x80)
        value >>= 7
    chunks.reverse()
    return bytes(chunks)


def _vlq_decode(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    for _ in range(4):
        if pos >= len(data):
            raise ValueError("Truncated MIDI variable-length quantity")
        b = data[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            return val, pos
    raise ValueError("MIDI variable-length quantity overflow")


def _event_sort_key(item: tuple[int, bytes]) -> tuple[int, float]:
    """Order simultaneous events: note-off, meta, controllers, program, note-on."""
    tick, payload = item
    status = payload[0] if payload else 0
    kind = status & 0xF0
    if kind == 0x80 or (kind == 0x90 and len(payload) >= 3 and payload[2] == 0):
        priority = 0
    elif status == 0xFF:
        priority = 1
    elif kind == 0xB0:
        priority = 1.5  # Bank Select must precede the Program Change it qualifies.
    elif kind == 0xC0:
        priority = 2
    else:
        priority = 3
    return (int(tick), priority)


def _make_track(events: list[tuple[int, bytes]]) -> bytes:
    events.sort(key=_event_sort_key)
    out = bytearray()
    last_tick = 0
    for tick, payload in events:
        delta = max(0, int(tick) - last_tick)
        last_tick = max(last_tick, int(tick))
        out.extend(_vlq_encode(delta))
        out.extend(payload)
    out.extend(b"\x00\xff\x2f\x00")
    return b"MTrk" + struct.pack(">I", len(out)) + bytes(out)


def inferred_loop_ticks(start: int, last: int, clock: TimeMap | None) -> int:
    """Round the source length up to whole bars in the clip's starting meter."""
    numerator, denominator = clock.meter_at_tick(start) if clock else (4, 4)
    bar = PPQ * 4 * numerator // denominator
    return max(bar, ((last + bar - 1) // bar) * bar)


def _loop_period(clip: dict, notes: list[dict], clock: TimeMap | None = None) -> int:
    if not clip.get("loop_enabled") or int(clip.get("length_ticks") or 0) <= 0:
        return 0
    period = int(clip.get("loop_length_ticks") or 0)
    if period > 0:
        return period
    last = max((int(n.get("start_tick", 0)) + max(1, int(n.get("length_ticks", PPQ)))
                for n in notes), default=0)
    return inferred_loop_ticks(int(clip.get("start_tick") or 0), last, clock)


def note_triggers(note: dict) -> bool:
    """Stable FNV-1a draw shared by MIDI export, instrument prints and the mixer."""
    prob = note.get("probability", 1.0)
    if prob is None or prob >= 1.0:
        return True
    if prob <= 0.0:
        return False
    key = f"{note.get('id') or ''}:{int(note.get('pitch', 60))}:{int(note.get('start_tick', 0))}"
    h = 2166136261
    for b in key.encode("utf-8"):
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return (h / 4294967296.0) < float(prob)


def clip_note_events(clip: dict, notes: list[dict], *, end_tick: int | None = None, clock: TimeMap | None = None):
    """Yield (note, timeline start, duration) for gates intersecting the clip window."""
    for stream in clip_note_streams(clip, notes, end_tick=end_tick, clock=clock):
        yield from stream


def clip_note_streams(clip: dict, notes: list[dict], *, end_tick: int | None = None, clock: TimeMap | None = None):
    """One ordered stream per source note, for lazy chronological loop expansion."""
    start = max(0, int(clip.get("start_tick") or 0))
    offset = max(0, int(clip.get("offset_ticks") or 0))
    length = int(clip.get("length_ticks") or 0)
    if length > 0:
        end_tick = start + length if end_tick is None else min(end_tick, start + length)
    if end_tick is not None and end_tick <= start:
        return
    period = _loop_period(clip, notes, clock)

    def repeats(note):
        onset = start - offset + max(0, int(note.get("start_tick", 0)))
        duration = max(1, int(note.get("length_ticks", 480)))
        if period:
            # Skip inaudible repeats in O(1), retaining gates crossing the left trim.
            onset += max(0, (start - onset - duration) // period + 1) * period
        while end_tick is None or onset < end_tick:
            lo, hi = max(start, onset), onset + duration
            if end_tick is not None:
                hi = min(hi, end_tick)
            if hi > lo:
                yield note, lo, hi - lo
            if not period:
                break
            onset += period

    for note in notes:
        # Draw once per source note, keeping the authored loop period even when a hit skips.
        if note_triggers(note):
            yield repeats(note)


def _expression_events(clip, notes, chan, clock=None):
    start = max(0, int(clip.get("start_tick") or 0))
    offset = max(0, int(clip.get("offset_ticks") or 0))
    length = int(clip.get("length_ticks") or 0)
    period = _loop_period(clip, notes, clock)
    for key in ("cc_events", "pitch_bend", "aftertouch"):
        for event in clip.get(key) or ():
            value = int(event["value"])
            if key == "pitch_bend":
                bend = max(0, min(16383, value + 8192))
                payload = bytes([0xE0 | chan, bend & 127, bend >> 7])
            elif not 0 <= value <= 127:
                raise ValueError("MIDI controller values must be 0..127")
            elif key == "cc_events" or "pitch" in event:
                number = event["cc" if key == "cc_events" else "pitch"]
                if _midi_byte(number) is None:
                    raise ValueError("Invalid MIDI controller or pitch")
                payload = bytes([(0xB0 if key == "cc_events" else 0xA0) | chan, number, value])
            else:
                payload = bytes([0xD0 | chan, value])
            source_tick = max(0, int(event["tick"]))
            tick = source_tick - offset
            if period and tick < 0:
                tick %= period
            # Keep an explicitly authored final controller release, but don't
            # start a new cycle's automation at the right edge of the clip.
            include_end = not period or source_tick == period
            while tick >= 0 and (length <= 0 or tick < length or (tick == length and include_end)):
                yield start + tick, payload
                if not period:
                    break
                tick += period


# Sequencer-specific meta data preserves the exact floating BPM and original
# ramp nodes. Conventional players follow the accompanying FF 51 events.
_TEMPO_TAG = b"\x7dRockoT1"


def _conductor(tm: TimeMap) -> bytes:
    events = []
    points = tm.tempo_events()
    for i, point in enumerate(points):
        tick, bpm = point["tick"], point["bpm"]
        linear = point["curve"] == "linear"
        end = points[i + 1]["tick"] if linear and i + 1 < len(points) else tick
        us = round(60_000_000 / bpm)
        events.append((tick, b"\xff\x51\x03" + us.to_bytes(3, "big")))
        if linear or 60_000_000 / us != bpm:
            tag = _TEMPO_TAG + struct.pack(">d?Q", bpm, linear, end)
            events.append((tick, b"\xff\x7f" + _vlq_encode(len(tag)) + tag))
        # Approximate the log integral at short intervals for standard SMF players.
        # Correct cumulative rounding at each step, including the initial point.
        stride = max(PPQ // 32, (end - tick + 4095) // 4096)
        elapsed = us * min(stride, end - tick)
        for t in range(tick + stride, end, stride):
            stop = min(t + stride, end)
            target = (tm.tick_to_seconds(stop) - tm.tick_to_seconds(tick)) * PPQ * 1e6
            step = max(1, min(0xFFFFFF, round((target - elapsed) / (stop - t))))
            events.append((t, b"\xff\x51\x03" + step.to_bytes(3, "big")))
            elapsed += step * (stop - t)
    for event in tm.meter_events():
        denom = event["denominator"].bit_length() - 1
        events.append((event["tick"], bytes([0xFF, 0x58, 4, event["numerator"], denom, 24, 8])))
    return _make_track(events)


def build(project: dict[str, Any]) -> bytes:
    """Serialize a rocko-daw project dict into Standard MIDI File bytes."""
    tm = TimeMap.from_project(project)
    tracks_in = sorted(
        [t for t in project.get("tracks", []) if t.get("kind", "midi") in ("midi", "sampler")],
        key=lambda t: (int(t.get("order", 0)), str(t.get("id", ""))),
    )
    clips_by_track = defaultdict(list)
    for clip in project.get("clips", []):
        if isinstance(clip, dict) and "id" in clip and not (clip.get("mute") or clip.get("muted")):
            clips_by_track[clip.get("track_id")].append(clip)
    notes_by_clip = defaultdict(list)
    for n in project.get("notes", []):
        if not (n.get("mute") or n.get("muted")):
            notes_by_clip[n.get("clip_id")].append(n)

    smf_tracks = [_conductor(tm)]

    melodic_chans = [c for c in range(16) if c != 9]
    reserved_chans: set[int] = set()
    for tr in tracks_in:
        explicit_ch = tr.get("channel")
        if isinstance(explicit_ch, int) and not isinstance(explicit_ch, bool) and 0 <= explicit_ch <= 15:
            reserved_chans.add(explicit_ch)
    auto_melodic_chans = [c for c in melodic_chans if c not in reserved_chans] or melodic_chans
    melodic_idx = 0
    channels: list[int] = []
    for tr in tracks_in:
        explicit_ch = tr.get("channel")
        voice = str(tr.get("voice") or "").strip().lower()
        name_lc = str(tr.get("name") or "").strip().lower()
        is_drum = (
            voice in {"drums", "drum", "percussion", "kit"}
            or any(tok in name_lc for tok in ("drum", "kick", "snare", "clap", "hat", "hihat", "perc", "cymbal", "tom"))
        )
        if isinstance(explicit_ch, int) and not isinstance(explicit_ch, bool) and 0 <= explicit_ch <= 15:
            chan = explicit_ch
        elif is_drum:
            chan = 9  # Standard General MIDI Channel 10 (0-indexed 9) for percussion.
        else:
            chan = auto_melodic_chans[melodic_idx % len(auto_melodic_chans)]
            melodic_idx += 1
        channels.append(chan)

    patches = [program_events(tr, chan) for tr, chan in zip(tracks_in, channels)]
    # If channel 10 is shared and any drum track explicitly overrides its kit,
    # ensure sibling drum tracks explicitly reselect kit 0 so kit overrides never leak.
    drum_has_override = any(chan == 9 and bool(patch) for chan, patch in zip(channels, patches))
    if drum_has_override:
        patches = [
            (bytes([0xC9, 0]),) if (chan == 9 and not patch) else patch
            for chan, patch in zip(channels, patches)
        ]
    by_channel: dict[int, set[tuple[bytes, ...]]] = {}
    for chan, patch in zip(channels, patches):
        by_channel.setdefault(chan, set()).add(patch)

    for idx, (tr, chan, patch) in enumerate(zip(tracks_in, channels, patches)):
        # Tracks forced onto one channel (explicitly, or past 15 melodic tracks) reselect
        # their own instrument before every onset. Sounding notes keep their old one.
        shared = bool(patch) and len(by_channel[chan]) > 1
        evs: list[tuple[int, bytes]] = []
        name_bytes = str(tr.get("name") or f"Track {idx + 1}").encode("utf-8")[:64]
        evs.append((0, b"\xff\x03" + _vlq_encode(len(name_bytes)) + name_bytes))
        evs.extend((0, event) for event in patch)
        patched_ticks = {0}
        max_export_notes = 20_000
        emitted_notes = 0
        for clip in clips_by_track[tr["id"]]:
            c_notes = notes_by_clip[clip["id"]]
            for event in _expression_events(clip, c_notes, chan, tm):
                if len(evs) >= 200_000:
                    raise ValueError("MIDI controller loop expansion exceeds export limit")
                evs.append(event)
            for n, start, length in clip_note_events(clip, c_notes, clock=tm):
                if emitted_notes >= max_export_notes:
                    raise ValueError(f"MIDI loop expansion exceeds {max_export_notes} note export limit")
                pitch = max(0, min(127, int(n.get("pitch", 60))))
                vel = max(1, min(127, int(n.get("velocity", 90))))
                if shared and start not in patched_ticks:
                    patched_ticks.add(start)
                    evs.extend((start, event) for event in patch)
                evs.append((start, bytes([0x90 | chan, pitch, vel])))
                evs.append((start + length, bytes([0x80 | chan, pitch, 0])))
                emitted_notes += 1
        smf_tracks.append(_make_track(evs))

    header = b"MThd" + struct.pack(">IHHH", 6, 1, len(smf_tracks), PPQ)
    return header + b"".join(smf_tracks)


class ParsedMidi(list):
    """Legacy note sequence with named access to the conductor and channel clips.

    SMF has no clip boundaries, so each track/channel becomes one clip at tick 0.
    Both result["notes"] and iteration expose the original flat note format.
    """

    def __init__(self):
        super().__init__()
        self.tempo_map = []
        self.meter_map = []
        self.clips = []
        self.cc_events = []
        self.pitch_bend = []
        self.aftertouch = []

    @property
    def notes(self):
        return list(self)

    def __getitem__(self, key):
        if isinstance(key, str):
            if key == "notes" or key in vars(self):
                return getattr(self, key)
            raise KeyError(key)
        return super().__getitem__(key)

    def __contains__(self, item):
        if isinstance(item, str):
            return item == "notes" or item in vars(self)
        return super().__contains__(item)

    def get(self, key, default=None):
        return self[key] if key == "notes" or key in vars(self) else default


def parse(data: bytes) -> ParsedMidi:
    """Read SMF notes and timed events, scaling all positions to 480 PPQ."""
    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("Not a valid Standard MIDI File (missing MThd)")
    hlen, _fmt, ntracks, division = struct.unpack(">IHHH", data[4:14])
    if division & 0x8000 or division == 0:
        raise ValueError("SMPTE MIDI time division is unsupported")
    scale = PPQ / float(division)
    pos = 8 + hlen
    result = ParsedMidi()

    for track_idx in range(ntracks):
        if pos + 8 > len(data) or data[pos : pos + 4] != b"MTrk":
            break
        tlen = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
        pos += 8
        end = min(len(data), pos + tlen)
        tick = 0
        running_status = 0
        active = defaultdict(deque)
        channels = {}
        ramp_end = 0
        while pos < end:
            delta, pos = _vlq_decode(data, pos)
            tick += delta
            scaled = round(tick * scale)
            if pos >= end:
                break
            status = data[pos]
            if status & 0x80:
                pos += 1
                if status < 0xF0:
                    running_status = status
            else:
                status = running_status
            if status == 0xFF:
                if pos >= end:
                    break
                meta_type = data[pos]
                pos += 1
                mlen, pos = _vlq_decode(data, pos)
                if pos + mlen > end:
                    raise ValueError("Truncated MIDI meta event")
                payload = data[pos:pos + mlen]
                pos += mlen
                if meta_type == 0x51 and mlen == 3 and tick >= ramp_end:
                    us = int.from_bytes(payload, "big")
                    if us:
                        result.tempo_map.append(dict(tick=scaled, bpm=60_000_000 / us, curve="step"))
                elif (meta_type == 0x7F and payload.startswith(_TEMPO_TAG)
                      and mlen == len(_TEMPO_TAG) + 17 and result.tempo_map
                      and result.tempo_map[-1]["tick"] == scaled):
                    bpm, linear, stop = struct.unpack(">d?Q", payload[len(_TEMPO_TAG):])
                    if 20 <= bpm <= 320:
                        result.tempo_map[-1].update(bpm=bpm, curve="linear" if linear else "step")
                        ramp_end = stop if linear else tick
                elif meta_type == 0x58 and mlen == 4:
                    result.meter_map.append(dict(tick=scaled, numerator=payload[0], denominator=1 << payload[1]))
            elif status in (0xF0, 0xF7):
                slen, pos = _vlq_decode(data, pos)
                pos += slen
            else:
                kind = status & 0xF0
                chan = status & 0x0F
                if chan not in channels:
                    channels[chan] = dict(track_index=track_idx, channel=chan, start_tick=0,
                                          notes=[], cc_events=[], pitch_bend=[], aftertouch=[])
                clip = channels[chan]
                if kind in (0xC0, 0xD0):
                    if pos >= end:
                        break
                    if kind == 0xD0:
                        clip["aftertouch"].append(dict(tick=scaled, value=data[pos]))
                    else:
                        clip["program"] = data[pos]
                    pos += 1
                elif kind in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
                    if pos + 2 > end:
                        break
                    d1, d2 = data[pos], data[pos + 1]
                    pos += 2
                    if kind == 0xB0:
                        clip["cc_events"].append(dict(tick=scaled, cc=d1, value=d2))
                        if d1 in (0, 32):
                            clip["bank_msb" if d1 == 0 else "bank_lsb"] = d2
                    elif kind == 0xE0:
                        clip["pitch_bend"].append(dict(tick=scaled, value=(d2 << 7) + d1 - 8192))
                    elif kind == 0xA0:
                        clip["aftertouch"].append(dict(tick=scaled, pitch=d1, value=d2))
                    elif kind == 0x90 and d2 > 0:
                        active[chan, d1].append((tick, d2))
                    elif kind == 0x80 or (kind == 0x90 and d2 == 0):
                        if active[chan, d1]:
                            s_tick, vel = active[chan, d1].popleft()
                            clip["notes"].append(
                                {
                                    "pitch": int(d1),
                                    "start_tick": int(round(s_tick * scale)),
                                    "length_ticks": max(1, int(round((tick - s_tick) * scale))),
                                    "velocity": int(vel),
                                }
                            )
                else:
                    break
        pos = end
        for clip in channels.values():
            clip["notes"].sort(key=lambda n: (n["start_tick"], n["pitch"]))
            result.extend(clip["notes"])
            result.clips.append(clip)
            for key in ("cc_events", "pitch_bend", "aftertouch"):
                result[key].extend(clip[key])
    result.sort(key=lambda n: (n["start_tick"], n["pitch"]))
    for key in ("tempo_map", "meter_map", "cc_events", "pitch_bend", "aftertouch"):
        result[key].sort(key=lambda event: event["tick"])
    return result
