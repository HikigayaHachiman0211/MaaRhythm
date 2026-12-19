"""Chart adapter for hololive Dreams / HolodoriDB format (6 or 12 sub-lanes)."""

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


class HolodoriAdapter:
    """Parses HolodoriDB-style rhythm charts supporting multi-width notes and 6/12 lanes."""

    DEFAULT_LANE_COUNT = 6

    def parse(
        self,
        raw_data: dict[str, Any] | list[Any],
        song_id: str,
        difficulty: str,
    ) -> NormalizedChart:
        payload: dict[str, Any] = {"notes": raw_data} if isinstance(raw_data, list) else raw_data
        lane_count = int(payload.get("lane_count", payload.get("laneCount", self.DEFAULT_LANE_COUNT)))
        offset_ms = float(payload.get("offsetMs", payload.get("offset_ms", 0.0)))

        raw_bpm = payload.get("bpmEvents") or payload.get("bpm_events") or []
        if not raw_bpm and "bpm" in payload:
            raw_bpm = [{"beat": 0.0, "bpm": float(payload["bpm"])}]
        bpm_events = [(float(e["beat"]), float(e["bpm"])) for e in raw_bpm if "beat" in e and "bpm" in e]
        tempo = BeatTempoMap(bpm_events, base_offset_ms=offset_ms)

        notes: list[NormalizedNote] = []
        for idx, item in enumerate(payload.get("notes", [])):
            if not isinstance(item, dict):
                continue
            start_ms = self._resolve_time_ms(item, tempo, offset_ms, ms_keys=("timeMs", "ms", "time_ms"), beat_key="beat")
            raw_lane = float(item.get("lane", 0))
            width = max(1, int(item.get("width", 1)))
            lane = self._center_lane(raw_lane, width, lane_count)

            raw_type = str(item.get("type", "tap")).strip().lower()
            flick_dir = parse_flick_direction(
                item.get("flickDirection") or item.get("flick_direction") or item.get("flick")
            )

            if raw_type in {"tap", "single"}:
                note_type = NoteType.FLICK if flick_dir != FlickDirection.NONE else NoteType.TAP
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"hd_{idx}")),
                        note_type=note_type,
                        start_ms=start_ms,
                        end_ms=start_ms,
                        lane=lane,
                        end_lane=lane,
                        flick_dir=flick_dir,
                        width=float(width),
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
                        note_id=str(item.get("id", f"hd_{idx}")),
                        note_type=note_type,
                        start_ms=start_ms,
                        end_ms=start_ms,
                        lane=lane,
                        end_lane=lane,
                        flick_dir=resolved_dir,
                        width=float(width),
                    )
                )
            elif raw_type in {"hold", "long"}:
                if any(k in item for k in ("endMs", "end_ms", "endBeat")):
                    end_ms = self._resolve_time_ms(item, tempo, offset_ms, ms_keys=("endMs", "end_ms"), beat_key="endBeat")
                else:
                    end_ms = start_ms + max(0.0, float(item.get("durationMs", item.get("duration_ms", 0.0))))
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"hd_{idx}")),
                        note_type=NoteType.HOLD,
                        start_ms=start_ms,
                        end_ms=max(start_ms, end_ms),
                        lane=lane,
                        end_lane=lane,
                        flick_dir=flick_dir,
                        width=float(width),
                    )
                )
            elif raw_type in {"slide", "guide"}:
                raw_path = item.get("path") or item.get("connections") or item.get("waypoints") or []
                waypoints = self._parse_slide_waypoints(raw_path, lane, start_ms, width, lane_count, tempo, offset_ms, item)
                waypoints.sort(key=lambda w: w.time_ms)
                notes.append(
                    NormalizedNote(
                        note_id=str(item.get("id", f"hd_{idx}")),
                        note_type=NoteType.SLIDE,
                        start_ms=waypoints[0].time_ms,
                        end_ms=waypoints[-1].time_ms,
                        lane=waypoints[0].lane,
                        end_lane=waypoints[-1].lane,
                        flick_dir=flick_dir,
                        waypoints=waypoints,
                        width=float(waypoints[0].width),
                    )
                )

        return NormalizedChart(
            game=GameId.HOLODORI,
            song_id=song_id,
            difficulty=difficulty,
            lane_count=lane_count,
            notes=notes,
            expected_combo=self._metadata_value(payload, "expected_combo", "expectedCombo"),
            source_sha256=self._metadata_value(payload, "source_sha256", "sourceSha256"),
        )

    def _parse_slide_waypoints(
        self,
        raw_path: list[dict[str, Any]],
        default_lane: float,
        start_ms: float,
        default_width: int,
        lane_count: int,
        tempo: BeatTempoMap,
        offset_ms: float,
        item: dict[str, Any],
    ) -> list[SlidePoint]:
        if not raw_path:
            end_ms = self._resolve_time_ms(item, tempo, offset_ms, ms_keys=("endMs", "end_ms"), beat_key="endBeat")
            end_lane = self._center_lane(float(item.get("endLane", default_lane)), 1, lane_count)
            return [
                SlidePoint(time_ms=start_ms, lane=default_lane, width=float(default_width)),
                SlidePoint(time_ms=end_ms, lane=end_lane, width=float(default_width)),
            ]
        raw_widths = [max(1, int(p.get("width", 1))) for p in raw_path]
        times = [
            self._resolve_time_ms(p, tempo, offset_ms, ms_keys=("timeMs", "ms", "time_ms"), beat_key="beat")
            for p in raw_path
        ]
        centers = [
            self._center_lane(float(p.get("lane", default_lane)), raw_widths[idx], lane_count)
            for idx, p in enumerate(raw_path)
        ]
        eff_widths = [float(w) for w in raw_widths]
        # Curve importers emit placeholder width=1 samples to keep fractional centers; restore conservative
        # widths, interpolating widening ribbons along min(time_frac, center_frac) to keep fan envelopes intact.
        anchors = [idx for idx, w in enumerate(raw_widths) if w >= 2]
        for a, b in zip(anchors, anchors[1:]):
            if b - a > 1 and all(raw_widths[k] == 1 for k in range(a + 1, b)):
                wa = float(raw_widths[a])
                wb = float(raw_widths[b])
                if wb <= wa:
                    for k in range(a + 1, b):
                        eff_widths[k] = wb
                else:
                    dt_span = max(1e-6, times[b] - times[a])
                    for k in range(a + 1, b):
                        time_frac = max(0.0, min(1.0, (times[k] - times[a]) / dt_span))
                        eff_widths[k] = wa + (wb - wa) * time_frac
        return [
            SlidePoint(time_ms=times[idx], lane=centers[idx], width=eff_widths[idx])
            for idx in range(len(raw_path))
        ]

    @staticmethod
    def _metadata_value(payload: dict[str, Any], *keys: str) -> Any:
        """Read optional imported-chart metadata while preserving old JSON files."""
        for key in keys:
            if key in payload:
                return payload[key]
        return None

    @staticmethod
    def _resolve_time_ms(
        obj: dict[str, Any],
        tempo: BeatTempoMap,
        offset_ms: float,
        ms_keys: tuple[str, ...],
        beat_key: str,
    ) -> float:
        for k in ms_keys:
            if k in obj:
                return max(0.0, float(obj[k]) + offset_ms)
        if beat_key in obj:
            return tempo.beat_to_ms(float(obj[beat_key]))
        return 0.0

    @staticmethod
    def _center_lane(lane: float, width: int, lane_count: int) -> float:
        center = lane + 0.5 * (max(1, width) - 1)
        return max(0.0, min(float(lane_count - 1), center))
