"""Unified rhythm chart Intermediate Representation (IR)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re

from maarhythm.config.models import GameId
from maarhythm.config.serialization import JsonModelMixin, require_ge, require_range


class NoteType(str, Enum):
    """Normalized note mechanics across supported rhythm games."""

    TAP = "tap"
    HOLD = "hold"
    SLIDE = "slide"
    FLICK = "flick"
    DIRECTIONAL_FLICK = "directional_flick"


class FlickDirection(str, Enum):
    """Directional flick vector."""

    NONE = "none"
    UP = "up"
    LEFT = "left"
    RIGHT = "right"
    DOWN = "down"


@dataclass
class SlidePoint(JsonModelMixin):
    """Time/lane waypoint for slide paths."""

    time_ms: float
    lane: float
    width: float = 1.0

    def __post_init__(self) -> None:
        require_ge(self.time_ms, 0.0, "time_ms")
        require_ge(self.lane, 0.0, "lane")
        require_ge(self.width, 1.0, "width")


@dataclass
class NormalizedNote(JsonModelMixin):
    """Game-agnostic representation of one rhythmic note."""

    note_id: str
    note_type: NoteType
    start_ms: float
    lane: float
    end_ms: float | None = None
    end_lane: float | None = None
    flick_dir: FlickDirection = FlickDirection.NONE
    waypoints: list[SlidePoint] = field(default_factory=list)
    width: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.note_type, NoteType):
            self.note_type = NoteType(self.note_type)
        if not isinstance(self.flick_dir, FlickDirection):
            self.flick_dir = FlickDirection(self.flick_dir)
        require_ge(self.start_ms, 0.0, "start_ms")
        require_ge(self.lane, 0.0, "lane")
        require_ge(self.width, 1.0, "width")

        if self.end_ms is None:
            self.end_ms = self.start_ms
        else:
            require_ge(self.end_ms, 0.0, "end_ms")
            if self.end_ms < self.start_ms:
                self.end_ms = self.start_ms

        if self.end_lane is None:
            self.end_lane = self.lane
        else:
            require_ge(self.end_lane, 0.0, "end_lane")

        self.waypoints = [
            wp if isinstance(wp, SlidePoint) else SlidePoint(**wp)  # type: ignore[arg-type]
            for wp in self.waypoints
        ]


@dataclass
class NormalizedChart(JsonModelMixin):
    """Sorted normalized chart ready for touch compilation."""

    game: GameId
    song_id: str
    difficulty: str
    lane_count: int
    notes: list[NormalizedNote] = field(default_factory=list)
    expected_combo: int | None = None
    source_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.game, GameId):
            self.game = GameId(self.game)
        require_range(self.lane_count, 1, 16, "lane_count")
        if self.expected_combo is not None:
            if isinstance(self.expected_combo, bool) or not isinstance(self.expected_combo, int):
                raise ValueError("expected_combo must be a positive integer or null")
            if self.expected_combo <= 0:
                raise ValueError("expected_combo must be a positive integer or null")
        if self.source_sha256 is not None:
            if not isinstance(self.source_sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", self.source_sha256):
                raise ValueError("source_sha256 must be a 64-character hexadecimal digest or null")
        self.notes.sort(key=lambda n: (n.start_ms, n.lane, n.note_id))

    def first_note(self) -> NormalizedNote | None:
        """Return earliest note in the chart, or None when empty."""
        return self.notes[0] if self.notes else None
