"""Pure-Python Standard MIDI File (SMF Type 1, 480 PPQ) encoder and decoder."""
from __future__ import annotations

import struct
from typing import Any

PPQ = 480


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


def _event_sort_key(item: tuple[int, bytes]) -> tuple[int, int]:
    tick, payload = item
    if not payload:
        return (int(tick), 2)
    status = payload[0]
    if (status & 0xF0) == 0x80 or ((status & 0xF0) == 0x90 and len(payload) >= 3 and payload[2] == 0):
        priority = 0
    elif status == 0xFF:
        priority = 1
    else:
        priority = 2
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
    melodic_idx = 0
    for idx, tr in enumerate(tracks_in):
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
            chan = melodic_chans[melodic_idx % len(melodic_chans)]
            melodic_idx += 1
        evs: list[tuple[int, bytes]] = []
        name_bytes = str(tr.get("name") or f"Track {idx + 1}").encode("utf-8")[:64]
        evs.append((0, b"\xff\x03" + _vlq_encode(len(name_bytes)) + name_bytes))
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
