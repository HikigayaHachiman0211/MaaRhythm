"""Chart adapter for BanG Dream! Our Notes (7 lanes)."""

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


class OurNotesAdapter:
    """Parses BanG Dream! Our Notes chart JSON (ms or beat timestamps, directional flicks & slides)."""

    DEFAULT_LANE_COUNT = 7

    def parse(
        self,
        raw_data: dict[str, Any] | list[Any],
        song_id: str,
        difficulty: str,
    ) -> NormalizedChart:
        if isinstance(raw_data, list):
            payload: dict[str, Any] = {"notes": raw_data}
        else:
            payload = raw_data

        lane_count = int(payload.get("lane_count", self.DEFAULT_LANE_COUNT))
        offset_ms = float(payload.get("offset_ms", 0.0))

        raw_bpm = payload.get("bpm_changes") or payload.get("bpm_events") or []
        if not raw_bpm and "bpm" in payload:
            raw_bpm = [{"beat": 0.0, "bpm": float(payload["bpm"])}]
        bpm_events = [(float(e["beat"]), float(e["bpm"])) for e in raw_bpm if "beat" in e and "bpm" in e]
        tempo = BeatTempoMap(bpm_events, base_offset_ms=offset_ms)

        notes: list[NormalizedNote] = []
        for idx, item in enumerate(payload.get("notes", [])):
            if not isinstance(item, dict):
                continue
            start_ms = self._resolve_time_ms(item, tempo, offset_ms, key_ms="time_ms", key_beat="beat")
            raw_lane = float(item.get("lane", 0))
            width = max(1, int(item.get("width", 1)))
            lane = self._center_lane(raw_lane, width, lane_count)

            raw_type = str(item.get("type", "tap")).strip().lower()
            flick_dir = parse_flick_direction(item.get("direction") or item.get("flick"))

            if raw_type in {"tap", "single"}:
                note_type = NoteType.FLICK if flick_dir != FlickDirection.NONE else NoteType.TAP
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"on_{idx}")),
                        note_type=note_type,
                        start_ms=start_ms,
                        end_ms=start_ms,
                        lane=lane,
                        end_lane=lane,
                        flick_dir=flick_dir,
                    )
                )
            elif raw_type in {"flick", "directional", "directional_flick"}:
                resolved_dir = flick_dir if flick_dir != FlickDirection.NONE else FlickDirection.UP
                note_type = (
                    NoteType.DIRECTIONAL_FLICK
                    if resolved_dir in {FlickDirection.LEFT, FlickDirection.RIGHT, FlickDirection.DOWN}
                    else NoteType.FLICK
                )
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"on_{idx}")),
                        note_type=note_type,
                        start_ms=start_ms,
                        end_ms=start_ms,
                        lane=lane,
                        end_lane=lane,
                        flick_dir=resolved_dir,
                    )
                )
            elif raw_type in {"hold", "long"}:
                if "end_ms" in item or "end_beat" in item:
                    end_ms = self._resolve_time_ms(item, tempo, offset_ms, key_ms="end_ms", key_beat="end_beat")
                else:
                    end_ms = start_ms + max(0.0, float(item.get("duration_ms", 0.0)))
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"on_{idx}")),
                        note_type=NoteType.HOLD,
                        start_ms=start_ms,
                        end_ms=max(start_ms, end_ms),
                        lane=lane,
                        end_lane=lane,
                        flick_dir=flick_dir,
                    )
                )
            elif raw_type == "slide":
                raw_wps = item.get("waypoints") or item.get("connections") or []
                waypoints = [
                    SlidePoint(
                        time_ms=self._resolve_time_ms(wp, tempo, offset_ms, key_ms="time_ms", key_beat="beat"),
                        lane=self._center_lane(float(wp.get("lane", lane)), int(wp.get("width", 1)), lane_count),
                    )
                    for wp in raw_wps
                ]
                if not waypoints:
                    end_ms = self._resolve_time_ms(item, tempo, offset_ms, key_ms="end_ms", key_beat="end_beat")
                    end_lane = self._center_lane(float(item.get("end_lane", lane)), 1, lane_count)
                    waypoints = [SlidePoint(time_ms=start_ms, lane=lane), SlidePoint(time_ms=end_ms, lane=end_lane)]
                waypoints.sort(key=lambda w: w.time_ms)
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"on_{idx}")),
                        note_type=NoteType.SLIDE,
                        start_ms=waypoints[0].time_ms,
                        end_ms=waypoints[-1].time_ms,
                        lane=waypoints[0].lane,
                        end_lane=waypoints[-1].lane,
                        flick_dir=flick_dir,
                        waypoints=waypoints,
                    )
                )

        return NormalizedChart(
            game=GameId.OURNOTES,
            song_id=song_id,
            difficulty=difficulty,
            lane_count=lane_count,
            notes=notes,
        )

    @staticmethod
    def _resolve_time_ms(
        obj: dict[str, Any],
        tempo: BeatTempoMap,
        offset_ms: float,
        key_ms: str,
        key_beat: str,
    ) -> float:
        if key_ms in obj:
            return max(0.0, float(obj[key_ms]) + offset_ms)
        if "start_ms" in obj and key_ms == "time_ms":
            return max(0.0, float(obj["start_ms"]) + offset_ms)
        if key_beat in obj:
            return tempo.beat_to_ms(float(obj[key_beat]))
        return 0.0

    @staticmethod
    def _center_lane(lane: float, width: int, lane_count: int) -> float:
        center = lane + 0.5 * (max(1, width) - 1)
        return max(0.0, min(float(lane_count - 1), center))
