"""Shared adapter protocol, tempo map utilities, and registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from maarhythm.config.models import GameId
from maarhythm.rhythm.ir import FlickDirection, NormalizedChart


class ChartAdapter(Protocol):
    """Protocol implemented by per-game chart parsers."""

    def parse(self, raw_data: dict[str, Any] | list[Any], song_id: str, difficulty: str) -> NormalizedChart:
        """Parse raw chart JSON payload into a NormalizedChart."""
        ...


@dataclass(frozen=True)
class BpmSegment:
    """Single BPM change point in beat space."""

    beat: float
    bpm: float
    start_ms: float


class BeatTempoMap:
    """Piecewise-linear beat-to-millisecond converter supporting mid-song BPM changes."""

    def __init__(self, bpm_events: list[tuple[float, float]], base_offset_ms: float = 0.0) -> None:
        cleaned = sorted(
            ((float(b), float(bpm)) for b, bpm in bpm_events if float(bpm) > 0.0),
            key=lambda x: x[0],
        )
        if not cleaned:
            cleaned = [(0.0, 120.0)]
        elif cleaned[0][0] > 0.0:
            cleaned.insert(0, (0.0, cleaned[0][1]))

        self.segments: list[BpmSegment] = []
        acc_ms = float(base_offset_ms)
        prev_beat, prev_bpm = cleaned[0]
        self.segments.append(BpmSegment(beat=prev_beat, bpm=prev_bpm, start_ms=acc_ms))

        for beat, bpm in cleaned[1:]:
            delta_beats = max(0.0, beat - prev_beat)
            acc_ms += delta_beats * (60_000.0 / prev_bpm)
            self.segments.append(BpmSegment(beat=beat, bpm=bpm, start_ms=acc_ms))
            prev_beat, prev_bpm = beat, bpm

    def beat_to_ms(self, beat: float) -> float:
        """Convert beat timestamp to milliseconds."""
        target = float(beat)
        chosen = self.segments[0]
        for seg in self.segments:
            if seg.beat <= target:
                chosen = seg
            else:
                break
        return max(0.0, chosen.start_ms + (target - chosen.beat) * (60_000.0 / chosen.bpm))


def parse_flick_direction(value: str | bool | None) -> FlickDirection:
    """Normalize diverse flick/direction values into FlickDirection."""
    if value is True:
        return FlickDirection.UP
    if not value:
        return FlickDirection.NONE
    norm = str(value).strip().lower()
    mapping = {
        "none": FlickDirection.NONE,
        "up": FlickDirection.UP,
        "left": FlickDirection.LEFT,
        "right": FlickDirection.RIGHT,
        "down": FlickDirection.DOWN,
        "l": FlickDirection.LEFT,
        "r": FlickDirection.RIGHT,
    }
    return mapping.get(norm, FlickDirection.UP)


def get_chart_adapter(game: GameId | str) -> ChartAdapter:
    """Return the chart adapter instance for a supported game."""
    from maarhythm.rhythm.adapters.bestdori import BestdoriAdapter
    from maarhythm.rhythm.adapters.holodori import HolodoriAdapter
    from maarhythm.rhythm.adapters.ournotes import OurNotesAdapter

    gid = game if isinstance(game, GameId) else GameId(game)
    registry: dict[GameId, ChartAdapter] = {
        GameId.BANDORI: BestdoriAdapter(),
        GameId.OURNOTES: OurNotesAdapter(),
        GameId.HOLODORI: HolodoriAdapter(),
    }
    return registry[gid]
