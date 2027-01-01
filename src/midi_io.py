"""Pure-Python Standard MIDI File (SMF Type 1, 480 PPQ) encoder and decoder."""
from __future__ import annotations

import re
import struct
from typing import Any

PPQ = 480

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


def clip_note_events(clip: dict, notes: list[dict], *, end_tick: int | None = None):
    """Yield (note, timeline start, duration) for gates intersecting the clip window."""
    start = max(0, int(clip.get("start_tick") or 0))
    offset = max(0, int(clip.get("offset_ticks") or 0))
    length = int(clip.get("length_ticks") or 0)
    if length > 0:
        end_tick = start + length if end_tick is None else min(end_tick, start + length)
    if end_tick is not None and end_tick <= start:
        return
    period = 0
    if clip.get("loop_enabled") and length > 0:
        period = int(clip.get("loop_length_ticks") or 0)
        if period <= 0:
            bar = PPQ * 4
            last = max((int(n.get("start_tick", 0)) + max(1, int(n.get("length_ticks", 480)))
                        for n in notes), default=bar)
            period = max(bar, ((last + bar - 1) // bar) * bar)
    for note in notes:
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


def build(project: dict[str, Any]) -> bytes:
    """Serialize a rocko-daw project dict into Standard MIDI File bytes."""
    bpm = max(20, min(320, int(project.get("bpm") or 120)))
    tempo_us = int(round(60_000_000 / bpm))
    tracks_in = sorted(
        [t for t in project.get("tracks", []) if t.get("kind", "midi") == "midi"],
        key=lambda t: (int(t.get("order", 0)), str(t.get("id", ""))),
    )
    clips_by_id = {c["id"]: c for c in project.get("clips", []) if isinstance(c, dict) and "id" in c}
    notes_by_track: dict[str, list[dict[str, Any]]] = {t["id"]: [] for t in tracks_in}
    for n in project.get("notes", []):
        clip = clips_by_id.get(n.get("clip_id"))
        if clip and not clip.get("muted") and clip.get("track_id") in notes_by_track:
            notes_by_track[clip["track_id"]].append((clip, n))

    smf_tracks: list[bytes] = []
    # Track 0: tempo map
    tempo_ev = b"\xff\x51\x03" + tempo_us.to_bytes(3, "big")
    smf_tracks.append(_make_track([(0, tempo_ev)]))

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
        # Group notes by clip so looped MIDI clips expand consistently with arrangement_render
        notes_by_clip: dict[str, list[dict[str, Any]]] = {}
        clip_objs: dict[str, dict[str, Any]] = {}
        for clip, n in notes_by_track.get(tr["id"], []):
            cid = str(clip["id"])
            clip_objs[cid] = clip
            notes_by_clip.setdefault(cid, []).append(n)
        max_export_notes = 20_000
        emitted_notes = 0
        for cid, c_notes in notes_by_clip.items():
            for n, start, length in clip_note_events(clip_objs[cid], c_notes):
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


def parse(data: bytes) -> list[dict[str, int]]:
    """Parse Standard MIDI File bytes into a flat list of note dicts scaled to 480 PPQ."""
    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("Not a valid Standard MIDI File (missing MThd)")
    hlen, _fmt, ntracks, division = struct.unpack(">IHHH", data[4:14])
    if division & 0x8000 or division == 0:
        raise ValueError("SMPTE MIDI time division is unsupported")
    scale = PPQ / float(division)
    pos = 8 + hlen
    notes: list[dict[str, int]] = []

    for _ in range(ntracks):
        if pos + 8 > len(data) or data[pos : pos + 4] != b"MTrk":
            break
        tlen = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
        pos += 8
        end = min(len(data), pos + tlen)
        tick = 0
        running_status = 0
        active: dict[tuple[int, int], tuple[int, int]] = {}
        while pos < end:
            delta, pos = _vlq_decode(data, pos)
            tick += delta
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
                _meta_type = data[pos]
                pos += 1
                mlen, pos = _vlq_decode(data, pos)
                pos += mlen
            elif status in (0xF0, 0xF7):
                slen, pos = _vlq_decode(data, pos)
                pos += slen
            else:
                kind = status & 0xF0
                chan = status & 0x0F
                if kind in (0xC0, 0xD0):
                    pos += 1
                elif kind in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
                    if pos + 2 > end:
                        break
                    d1, d2 = data[pos], data[pos + 1]
                    pos += 2
                    if kind == 0x90 and d2 > 0:
                        active[(chan, d1)] = (tick, d2)
                    elif kind == 0x80 or (kind == 0x90 and d2 == 0):
                        started = active.pop((chan, d1), None)
                        if started is not None:
                            s_tick, vel = started
                            notes.append(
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
    notes.sort(key=lambda n: (n["start_tick"], n["pitch"]))
    return notes
