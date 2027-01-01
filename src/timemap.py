"""Musical clock at 480 PPQ. A point's curve describes the span to its right."""
from __future__ import annotations

from bisect import bisect_right
import math

PPQ = 480
_WHOLE = 4 * PPQ


def _bpm(value) -> float:
    if type(value) not in (int, float) or not 20 <= value <= 320:
        raise ValueError("bpm must be between 20 and 320")
    return float(value)


def _index(value) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Timeline ticks and bar indices must be nonnegative integers")
    return value


class TimeMap:
    """Indexed tempo and meter segments. Bar indices in maps are zero-based.

    A tick-based signature change starts a bar, shortening the preceding bar
    when necessary. Only the display coordinates in tick_to_bar_beat are 1-based.
    """

    @classmethod
    def from_project(cls, project: dict) -> TimeMap:
        meta = project.get("meta") or []
        records = [meta] if isinstance(meta, dict) else meta
        timeline = next((r for r in records if isinstance(r, dict) and r.get("id") == "timeline"), {})
        return cls(project.get("bpm", 120), timeline.get("tempo_map"), timeline.get("meter_map"))

    def __init__(self, bpm: float = 120.0, tempo_map: list[dict] | None = None,
                 meter_map: list[dict] | None = None):
        tempo = {0: (_bpm(bpm), "step")}
        for point in tempo_map or ():
            if not isinstance(point, dict):
                raise ValueError("Tempo events must be records")
            curve = point.get("curve", "step")
            if curve not in ("step", "linear"):
                raise ValueError("Tempo curve must be step or linear")
            tempo[_index(point.get("tick"))] = (_bpm(point.get("bpm")), curve)
        self._ticks = sorted(tempo)
        self._tempos = [tempo[t] for t in self._ticks]
        self._slopes = [0.0] * len(tempo)
        self._seconds = [0.0]
        for i, end in enumerate(self._ticks[1:]):
            start_bpm, curve = self._tempos[i]
            if curve == "linear":
                self._slopes[i] = (self._tempos[i + 1][0] - start_bpm) / (end - self._ticks[i])
            self._seconds.append(self._seconds[i] + self._elapsed(i, end - self._ticks[i]))
        self._constant = all(b == self._tempos[0][0] for b, _ in self._tempos)

        by_tick, by_bar = {}, {}
        for event in meter_map or ():
            if not isinstance(event, dict):
                raise ValueError("Meter events must be records")
            n, d = event.get("numerator"), event.get("denominator")
            if (type(n) is not int or not 1 <= n <= 255 or type(d) is not int
                    or d <= 0 or d & (d - 1) or _WHOLE % d):
                raise ValueError("Expected a MIDI time signature with integral PPQ beats")
            if "tick" in event:
                by_tick[_index(event["tick"])] = (n, d)
            else:
                by_bar[_index(event.get("bar"))] = (n, d)

        self._bars = [0]
        self._meter_ticks = [0]
        self._meters = [(4, 4)]
        self._lengths = [_WHOLE]
        # Merge the two sorted streams, recomputing future bar locations after each change.
        ticks, bars = sorted(by_tick, reverse=True), sorted(by_bar, reverse=True)
        while ticks or bars:
            start, bar, length = self._meter_ticks[-1], self._bars[-1], self._lengths[-1]
            bar_tick = start + (bars[-1] - bar) * length if bars else math.inf
            if ticks and ticks[-1] <= bar_tick:
                tick = ticks.pop()
                n, d = by_tick[tick]
            else:
                tick = bar_tick
                n, d = by_bar[bars.pop()]
            if tick == start:
                self._meters.pop()
                self._lengths.pop()
            else:
                self._meter_ticks.append(tick)
                self._bars.append(bar + (tick - start + length - 1) // length)
            self._meters.append((n, d))
            self._lengths.append(_WHOLE * n // d)

    def is_uniform_4_4(self) -> bool:
        return self._constant and all(m == (4, 4) and t % _WHOLE == 0
                                      for t, m in zip(self._meter_ticks, self._meters))

    def bpm_at_tick(self, tick: float) -> float:
        if tick < 0:
            return self._tempos[0][0]
        i = bisect_right(self._ticks, tick) - 1
        return self._tempos[i][0] + self._slopes[i] * (tick - self._ticks[i])

    def meter_at_tick(self, tick: float) -> tuple[int, int]:
        return self._meters[max(0, bisect_right(self._meter_ticks, tick) - 1)]

    def _elapsed(self, i: int, delta: float) -> float:
        bpm, slope = self._tempos[i][0], self._slopes[i]
        if not slope:
            return delta * 60.0 / (bpm * PPQ)
        return 60.0 * math.log1p(delta * slope / bpm) / (PPQ * slope)

    def tick_to_seconds(self, tick: float) -> float:
        if self._constant or tick <= 0:
            return tick * 60.0 / (self._tempos[0][0] * PPQ)
        i = bisect_right(self._ticks, tick) - 1
        return self._seconds[i] + self._elapsed(i, tick - self._ticks[i])

    def seconds_to_tick(self, seconds: float) -> float:
        if self._constant or seconds <= 0:
            return seconds * (self._tempos[0][0] * PPQ) / 60.0
        i = bisect_right(self._seconds, seconds) - 1
        bpm, slope = self._tempos[i][0], self._slopes[i]
        delta = (seconds - self._seconds[i]) * PPQ / 60.0
        if slope:
            delta = math.expm1(delta * slope) / slope
        return self._ticks[i] + bpm * delta

    def bar_ticks(self, bar_index: int) -> tuple[int, int]:
        i = bisect_right(self._bars, _index(bar_index)) - 1
        length = self._lengths[i]
        start = self._meter_ticks[i] + (bar_index - self._bars[i]) * length
        if i + 1 < len(self._bars):
            length = min(length, self._meter_ticks[i + 1] - start)
        return start, length

    def tick_to_bar_beat(self, tick: float) -> tuple[int, int, float]:
        i = max(0, bisect_right(self._meter_ticks, tick) - 1)
        bars, offset = divmod(tick - self._meter_ticks[i], self._lengths[i])
        beat, fraction = divmod(offset / (_WHOLE // self._meters[i][1]), 1)
        return self._bars[i] + int(bars) + 1, int(beat) + 1, fraction

    def tempo_events(self) -> list[dict]:
        return [dict(tick=t, bpm=b, curve=c) for t, (b, c) in zip(self._ticks, self._tempos)]

    def meter_events(self) -> list[dict]:
        return [dict(tick=t, numerator=n, denominator=d)
                for t, (n, d) in zip(self._meter_ticks, self._meters)]
