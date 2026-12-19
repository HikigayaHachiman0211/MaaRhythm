"""Bestdori chart adapter for BanG Dream! Girls Band Party! (7 lanes)."""

from __future__ import annotations

from typing import Any

from maarhythm.config.models import GameId
from maarhythm.rhythm.adapters.base import BeatTempoMap, parse_flick_direction
from maarhythm.rhythm.ir import (
    FlickDirection,
    NormalizedChart,
    NormalizedNote,
    NoteType,
    SlidePoint,
)


class BestdoriAdapter:
    """Parses Bestdori JSON event arrays (BPM, Single, Long, Slide, Directional)."""

    LANE_COUNT = 7

    def parse(
        self,
        raw_data: dict[str, Any] | list[Any],
        song_id: str,
        difficulty: str,
    ) -> NormalizedChart:
        events = raw_data.get("notes", raw_data.get("events", [])) if isinstance(raw_data, dict) else raw_data
        offset_ms = float(raw_data.get("offset_ms", 0.0)) if isinstance(raw_data, dict) else 0.0

        bpm_events = [
            (float(item["beat"]), float(item["bpm"]))
            for item in events
            if isinstance(item, dict) and item.get("type") == "BPM" and "beat" in item and "bpm" in item
        ]
        tempo = BeatTempoMap(bpm_events, base_offset_ms=offset_ms)

        notes: list[NormalizedNote] = []
        for idx, item in enumerate(events):
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "Single":
                ms = tempo.beat_to_ms(float(item["beat"]))
                lane = self._clamp_lane(float(item["lane"]))
                flick_dir = FlickDirection.UP if item.get("flick") else FlickDirection.NONE
                note_type = NoteType.FLICK if flick_dir != FlickDirection.NONE else NoteType.TAP
                notes.append(
                    NormalizedNote(
                        note_id=f"bd_{idx}",
                        note_type=note_type,
                        start_ms=ms,
                        end_ms=ms,
                        lane=lane,
                        end_lane=lane,
                        flick_dir=flick_dir,
                    )
                )
            elif kind == "Directional":
                ms = tempo.beat_to_ms(float(item["beat"]))
                raw_lane = float(item["lane"])
                width = max(1, int(item.get("width", 1)))
                flick_dir = parse_flick_direction(item.get("direction", "up"))
                if flick_dir == FlickDirection.LEFT:
                    center = raw_lane - 0.5 * (width - 1)
                elif flick_dir == FlickDirection.RIGHT:
                    center = raw_lane + 0.5 * (width - 1)
                else:
                    center = raw_lane
                lane = self._clamp_lane(center)
                notes.append(
                    NormalizedNote(
                        note_id=f"bd_{idx}",
                        note_type=NoteType.DIRECTIONAL_FLICK,
                        start_ms=ms,
                        end_ms=ms,
                        lane=lane,
                        end_lane=lane,
                        flick_dir=flick_dir,
                    )
                )
            elif kind in {"Long", "Slide"}:
                conns = [c for c in item.get("connections", []) if "beat" in c and "lane" in c]
                if not conns:
                    continue
                conns.sort(key=lambda c: float(c["beat"]))
                waypoints = [
                    SlidePoint(
                        time_ms=tempo.beat_to_ms(float(c["beat"])),
                        lane=self._clamp_lane(float(c["lane"])),
                    )
                    for c in conns
                ]
                end_flick = FlickDirection.UP if conns[-1].get("flick") else FlickDirection.NONE
                if len(waypoints) == 1:
                    wp = waypoints[0]
                    notes.append(
                        NormalizedNote(
                            note_id=f"bd_{idx}",
                            note_type=NoteType.FLICK if end_flick != FlickDirection.NONE else NoteType.TAP,
                            start_ms=wp.time_ms,
                            end_ms=wp.time_ms,
                            lane=wp.lane,
                            end_lane=wp.lane,
                            flick_dir=end_flick,
                        )
                    )
                    continue

                is_constant_lane = all(abs(wp.lane - waypoints[0].lane) < 1e-6 for wp in waypoints)
                note_type = NoteType.HOLD if (kind == "Long" and is_constant_lane) or is_constant_lane else NoteType.SLIDE
                notes.append(
                    NormalizedNote(
                        note_id=f"bd_{idx}",
                        note_type=note_type,
                        start_ms=waypoints[0].time_ms,
                        end_ms=waypoints[-1].time_ms,
                        lane=waypoints[0].lane,
                        end_lane=waypoints[-1].lane,
                        flick_dir=end_flick,
                        waypoints=waypoints if note_type == NoteType.SLIDE else [],
                    )
                )

        return NormalizedChart(
            game=GameId.BANDORI,
            song_id=song_id,
            difficulty=difficulty,
            lane_count=self.LANE_COUNT,
            notes=notes,
        )

    @classmethod
    def _clamp_lane(cls, lane: float) -> float:
        return max(0.0, min(float(cls.LANE_COUNT - 1), lane))
