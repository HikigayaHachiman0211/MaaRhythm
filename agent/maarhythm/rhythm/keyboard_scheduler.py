"""Keyboard scheduler and MaaController keyboard backend for PC rhythm auto-play."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from maarhythm.config.models import HumanizationConfig, KeyActionKind, KeyboardMapping
from maarhythm.config.serialization import JsonModelMixin
from maarhythm.rhythm.controller_job import wait_for_controller_job
from maarhythm.rhythm.ir import FlickDirection, NormalizedChart, NoteType


@dataclass
class KeyEvent(JsonModelMixin):
    """Single low-level keyboard DOWN/UP instruction."""

    time_ms: float
    kind: KeyActionKind
    keycode: int
    lane_index: int
    note_id: str = ""


class KeyboardBackend(Protocol):
    """Abstract keyboard output interface for MaaFramework controllers and test doubles."""

    def key_down(self, keycode: int) -> None: ...

    def key_up(self, keycode: int) -> None: ...

    def release_all(self) -> None: ...


class RecordingKeyboardBackend:
    """In-memory keyboard backend recording every operation for unit tests."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int]] = []
        self.active_keys: set[int] = set()

    def key_down(self, keycode: int) -> None:
        self.active_keys.add(keycode)
        self.events.append(("down", keycode))

    def key_up(self, keycode: int) -> None:
        self.active_keys.discard(keycode)
        self.events.append(("up", keycode))

    def release_all(self) -> None:
        for keycode in sorted(list(self.active_keys)):
            self.key_up(keycode)


class MaaControllerKeyboardBackend:
    """Wraps MaaFramework Controller.post_key_down/up with active key tracking."""

    def __init__(self, controller: Any) -> None:
        self._controller = controller
        self._pressed_keys: dict[int, object] = {}

    def _post_event(self, kind: KeyActionKind, keycode: int) -> Callable[[], None]:
        if kind == KeyActionKind.DOWN:
            self._pressed_keys[keycode] = object()
            job = self._controller.post_key_down(keycode)
        else:
            job = self._controller.post_key_up(keycode)
        press = self._pressed_keys.get(keycode)

        def acknowledge() -> None:
            wait_for_controller_job(job, f"send key {kind.value} for 0x{keycode:X}")
            if kind == KeyActionKind.UP and self._pressed_keys.get(keycode) is press:
                self._pressed_keys.pop(keycode, None)

        return acknowledge

    def post_event(self, event: KeyEvent) -> Callable[[], None]:
        """Queue one event and return its acknowledgment, for same-deadline playback."""
        return self._post_event(event.kind, event.keycode)

    def key_down(self, keycode: int) -> None:
        self._post_event(KeyActionKind.DOWN, keycode)()

    def key_up(self, keycode: int) -> None:
        self._post_event(KeyActionKind.UP, keycode)()

    def release_all(self) -> None:
        """Force-release every still-pressed virtual key (used in finally blocks)."""
        for keycode in sorted(self._pressed_keys):
            try:
                self.key_up(keycode)
            except Exception:
                pass


def map_lane_to_key_index(lane: float, chart_lane_count: int, key_count: int) -> int:
    """Map a normalized lane coordinate (e.g. 6-lane or 12-sub-lane) onto [0, key_count-1]."""
    if key_count <= 1:
        return 0
    safe_lanes = max(1, chart_lane_count)
    scaled = math.floor(((lane + 0.5) / float(safe_lanes)) * float(key_count))
    return max(0, min(key_count - 1, scaled))


@dataclass
class _KeyInterval:
    start_ms: float
    end_ms: float
    key_index: int
    is_tap: bool
    note_id: str
    flick_min_end_ms: float | None = None


def _pick_flick_neighbor_index(
    lane_index: int,
    key_count: int,
    flick_dir: FlickDirection,
) -> int | None:
    if key_count < 2:
        return None
    if flick_dir == FlickDirection.LEFT:
        return lane_index - 1 if lane_index > 0 else lane_index + 1
    return lane_index + 1 if lane_index + 1 < key_count else lane_index - 1


def _append_flick_intervals(
    intervals: list[_KeyInterval],
    start_ms: float,
    lane_index: int,
    flick_dir: FlickDirection,
    mapping: KeyboardMapping,
    note_id: str,
    include_primary: bool,
) -> None:
    key_count = len(mapping.lane_keys)
    neighbor = _pick_flick_neighbor_index(lane_index, key_count, flick_dir)
    neighbor_start = start_ms + mapping.flick_stagger_ms
    if include_primary:
        primary_end = neighbor_start + mapping.flick_neighbor_hold_ms
        intervals.append(
            _KeyInterval(
                start_ms=start_ms,
                end_ms=primary_end,
                key_index=lane_index,
                is_tap=False,
                note_id=note_id,
                flick_min_end_ms=neighbor_start + 4.0,
            )
        )
    if neighbor is not None:
        intervals.append(
            _KeyInterval(
                start_ms=neighbor_start,
                end_ms=neighbor_start + mapping.flick_neighbor_hold_ms,
                key_index=neighbor,
                is_tap=False,
                note_id=note_id,
                flick_min_end_ms=neighbor_start + 4.0,
            )
        )


def _expand_slide_intervals(
    waypoints: list[tuple[float, int]],
    mapping: KeyboardMapping,
    note_id: str,
) -> list[_KeyInterval]:
    """Convert lane waypoints into smooth overlapping key segments without dropping holds."""
    expanded: list[tuple[float, float, int]] = []
    for idx in range(len(waypoints) - 1):
        t0, k0 = waypoints[idx]
        t1, k1 = waypoints[idx + 1]
        span = max(0.0, t1 - t0)
        if k0 == k1 or span <= 0.0:
            expanded.append((t0, max(t0, t1), k0))
            continue

        step = 1 if k1 > k0 else -1
        lane_seq = list(range(k0, k1 + step, step))
        seg_count = len(lane_seq)
        for seg_idx, lane_k in enumerate(lane_seq):
            seg_start = t0 + (span * seg_idx) / float(seg_count)
            seg_end = t0 + (span * (seg_idx + 1)) / float(seg_count)
            expanded.append((seg_start, seg_end, lane_k))

    last_t, last_k = waypoints[-1]
    if not expanded:
        expanded.append((last_t, last_t + mapping.tap_hold_ms, last_k))
    else:
        tail_start, tail_end, tail_k = expanded[-1]
        if tail_k == last_k:
            expanded[-1] = (tail_start, max(tail_end, tail_start + mapping.tap_hold_ms * 0.5), tail_k)

    # Coalesce adjacent segments on the same lane key.
    merged: list[tuple[float, float, int]] = []
    for start_ms, end_ms, key_idx in expanded:
        if merged and merged[-1][2] == key_idx and start_ms <= merged[-1][1] + 1.0:
            prev_s, prev_e, _ = merged[-1]
            merged[-1] = (prev_s, max(prev_e, end_ms), key_idx)
        else:
            merged.append((start_ms, end_ms, key_idx))

    out: list[_KeyInterval] = []
    for idx, (start_ms, end_ms, key_idx) in enumerate(merged):
        is_last = idx == len(merged) - 1
        effective_end = end_ms + (0.0 if is_last else mapping.slide_overlap_ms)
        min_hold = mapping.tap_hold_ms if len(merged) == 1 else 16.0
        out.append(
            _KeyInterval(
                start_ms=start_ms,
                end_ms=max(start_ms + min_hold, effective_end),
                key_index=key_idx,
                is_tap=False,
                note_id=note_id,
            )
        )
    return out


def _clamp_pulse_gaps(intervals: list[_KeyInterval], require_distinct_flicks: bool) -> None:
    """Shorten tap and flick pulses without cutting into a hold or slide."""
    by_key: dict[int, list[_KeyInterval]] = {}
    for item in intervals:
        by_key.setdefault(item.key_index, []).append(item)

    for key_index, key_intervals in by_key.items():
        key_intervals.sort(key=lambda iv: (iv.start_ms, iv.flick_min_end_ms is not None, iv.end_ms))
        for curr, nxt in zip(key_intervals, key_intervals[1:]):
            if curr.flick_min_end_ms is not None and curr.flick_min_end_ms < nxt.start_ms:
                curr.end_ms = min(curr.end_ms, max(curr.flick_min_end_ms, nxt.start_ms - 4.0))
            elif curr.is_tap and nxt.start_ms >= curr.start_ms + 8.0 and curr.end_ms > nxt.start_ms - 4.0:
                curr.end_ms = max(curr.start_ms + 4.0, nxt.start_ms - 4.0)

        if not require_distinct_flicks:
            continue
        active = key_intervals[0]
        for curr in key_intervals[1:]:
            if curr.start_ms < active.end_ms:
                if curr.flick_min_end_ms is not None or active.flick_min_end_ms is not None:
                    flick, other = (curr, active) if curr.flick_min_end_ms is not None else (active, curr)
                    raise ValueError(
                        f"Flick {flick.note_id!r} overlaps {other.note_id!r} on key lane {key_index + 1} "
                        f"at {curr.start_ms:g} ms. Both need a distinct key press."
                    )
            if curr.end_ms >= active.end_ms:
                active = curr


def compile_key_events(
    chart: NormalizedChart,
    mapping: KeyboardMapping,
    offset_ms: float = 0.0,
    humanization: HumanizationConfig | None = None,
    *,
    require_distinct_flicks: bool = False,
) -> list[KeyEvent]:
    """Compile a NormalizedChart into strictly paired, ref-counted keyboard DOWN/UP events."""
    key_count = len(mapping.lane_keys)
    rng = random.Random(humanization.seed) if (humanization and humanization.enabled) else None
    intervals: list[_KeyInterval] = []

    for note in chart.notes:
        dt = 0.0
        if rng is not None and humanization is not None and humanization.timing_jitter_ms > 0:
            dt = rng.uniform(-humanization.timing_jitter_ms, humanization.timing_jitter_ms)

        start_t = max(0.0, note.start_ms + offset_ms + dt)
        end_t = max(start_t, note.end_ms + offset_ms + dt)
        lane_idx = map_lane_to_key_index(note.lane, chart.lane_count, key_count)

        if note.note_type == NoteType.TAP:
            intervals.append(
                _KeyInterval(
                    start_ms=start_t,
                    end_ms=start_t + mapping.tap_hold_ms,
                    key_index=lane_idx,
                    is_tap=True,
                    note_id=note.note_id,
                )
            )
        elif note.note_type in {NoteType.FLICK, NoteType.DIRECTIONAL_FLICK}:
            fdir = note.flick_dir if note.flick_dir != FlickDirection.NONE else FlickDirection.UP
            _append_flick_intervals(
                intervals=intervals,
                start_ms=start_t,
                lane_index=lane_idx,
                flick_dir=fdir,
                mapping=mapping,
                note_id=note.note_id,
                include_primary=True,
            )
        elif note.note_type == NoteType.HOLD:
            hold_end = max(start_t + mapping.tap_hold_ms, end_t)
            intervals.append(
                _KeyInterval(
                    start_ms=start_t,
                    end_ms=hold_end,
                    key_index=lane_idx,
                    is_tap=False,
                    note_id=note.note_id,
                )
            )
            if note.flick_dir != FlickDirection.NONE:
                _append_flick_intervals(
                    intervals=intervals,
                    start_ms=hold_end,
                    lane_index=lane_idx,
                    flick_dir=note.flick_dir,
                    mapping=mapping,
                    note_id=note.note_id,
                    include_primary=False,
                )
        elif note.note_type == NoteType.SLIDE:
            wps = note.waypoints
            if not wps:
                hold_end = max(start_t + mapping.tap_hold_ms, end_t)
                intervals.append(
                    _KeyInterval(
                        start_ms=start_t,
                        end_ms=hold_end,
                        key_index=lane_idx,
                        is_tap=False,
                        note_id=note.note_id,
                    )
                )
                continue

            shifted_wps = [
                (
                    max(0.0, wp.time_ms + offset_ms + dt),
                    map_lane_to_key_index(wp.lane, chart.lane_count, key_count),
                )
                for wp in wps
            ]
            intervals.extend(_expand_slide_intervals(shifted_wps, mapping, note.note_id))
            if note.flick_dir != FlickDirection.NONE:
                end_wp_t, end_wp_k = shifted_wps[-1]
                _append_flick_intervals(
                    intervals=intervals,
                    start_ms=max(end_wp_t, start_t),
                    lane_index=end_wp_k,
                    flick_dir=note.flick_dir,
                    mapping=mapping,
                    note_id=note.note_id,
                    include_primary=False,
                )

    _clamp_pulse_gaps(intervals, require_distinct_flicks)

    # Sweep-line per keycode so overlapping notes on the same key never double-press or drop early.
    raw_edges: list[tuple[float, int, int, int, str]] = []
    for iv in intervals:
        vk = mapping.lane_keys[iv.key_index]
        raw_edges.append((iv.start_ms, 1, vk, iv.key_index, iv.note_id))
        raw_edges.append((iv.end_ms, -1, vk, iv.key_index, iv.note_id))

    # Release (-1) strictly precedes Press (+1) when timestamps match.
    raw_edges.sort(key=lambda e: (e[0], 0 if e[1] < 0 else 1, e[2]))

    active_counts: dict[int, int] = {}
    events: list[KeyEvent] = []
    for t_ms, delta, vk, key_idx, note_id in raw_edges:
        prev = active_counts.get(vk, 0)
        nxt = max(0, prev + delta)
        active_counts[vk] = nxt
        if prev == 0 and nxt > 0:
            events.append(
                KeyEvent(
                    time_ms=t_ms,
                    kind=KeyActionKind.DOWN,
                    keycode=vk,
                    lane_index=key_idx,
                    note_id=note_id,
                )
            )
        elif prev > 0 and nxt == 0:
            events.append(
                KeyEvent(
                    time_ms=t_ms,
                    kind=KeyActionKind.UP,
                    keycode=vk,
                    lane_index=key_idx,
                    note_id=note_id,
                )
            )

    events.sort(key=lambda ev: (ev.time_ms, 0 if ev.kind == KeyActionKind.UP else 1, ev.keycode))
    return events
