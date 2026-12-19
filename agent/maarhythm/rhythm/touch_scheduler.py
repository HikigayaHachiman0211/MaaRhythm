"""Multi-touch finger slot allocator, touch compiler, and MaaController backend."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
import os
from pathlib import Path
import random
import socket
import struct
import time
from dataclasses import dataclass, replace
from math import hypot, isfinite
from typing import Any, Callable, Protocol

from maarhythm.config.models import HumanizationConfig, LaneGeometry, TouchActionKind
from maarhythm.config.serialization import JsonModelMixin
from maarhythm.rhythm.controller_job import wait_for_controller_job
from maarhythm.rhythm.ir import FlickDirection, NormalizedChart, NormalizedNote, NoteType, SlidePoint


class TooManySimultaneousContactsError(RuntimeError):
    """Raised when more concurrent touches than max_contacts are active."""


@dataclass
class TouchEvent(JsonModelMixin):
    """Single low-level multi-touch controller instruction."""

    time_ms: float
    kind: TouchActionKind
    contact: int
    x: int
    y: int
    pressure: int = 1
    note_id: str = ""


@dataclass(frozen=True)
class FlickProfile(JsonModelMixin):
    """Game-specific sweep timing; positive lead advances the event."""

    lead_ms: float = 0.0
    duration_ms: float = 40.0
    distance_px: int = 110
    steps: int = 3
    release_ms: float = 4.0
    terminal_window_ms: float = 0.0
    terminal_lead_ms: float = 0.0
    terminal_duration_ms: float = 64.0
    terminal_steps: int = 3
    terminal_release_ms: float = 4.0

    def __post_init__(self) -> None:
        timings = (
            self.lead_ms, self.duration_ms, self.release_ms, self.terminal_window_ms,
            self.terminal_lead_ms, self.terminal_duration_ms, self.terminal_release_ms,
        )
        if any(not isfinite(value) for value in timings):
            raise ValueError("Flick timing must be finite")
        if not 15.0 <= self.duration_ms <= 200.0 or not 15.0 <= self.terminal_duration_ms <= 200.0:
            raise ValueError("Flick durations must be between 15 and 200 ms")
        if not 20 <= self.distance_px <= 360:
            raise ValueError("Flick distance must be between 20 and 360 px")
        if min(self.release_ms, self.terminal_window_ms, self.terminal_release_ms) < 0:
            raise ValueError("Flick window and release delays must be nonnegative")
        if any(type(steps) is not int or not 1 <= steps <= 60 for steps in (self.steps, self.terminal_steps)):
            raise ValueError("Flick steps must be integers between 1 and 60")


class TouchBackend(Protocol):
    """Abstract touch output interface for real MaaFramework controllers and test doubles."""

    def touch_down(self, contact: int, x: int, y: int, pressure: int = 1) -> None: ...

    def touch_move(self, contact: int, x: int, y: int, pressure: int = 1) -> None: ...

    def touch_up(self, contact: int) -> None: ...

    def release_all(self) -> None: ...


class RecordingTouchBackend:
    """In-memory touch backend recording every operation for unit tests."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int, int | None, int | None]] = []
        self.active_contacts: set[int] = set()

    def touch_down(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
        self.active_contacts.add(contact)
        self.events.append(("down", contact, x, y))

    def touch_move(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
        self.events.append(("move", contact, x, y))

    def touch_up(self, contact: int) -> None:
        self.active_contacts.discard(contact)
        self.events.append(("up", contact, None, None))

    def release_all(self) -> None:
        for contact in sorted(list(self.active_contacts)):
            self.touch_up(contact)


class MaaControllerTouchBackend:
    """Wraps MaaFramework Controller.post_touch_down/move/up with active contact tracking."""

    def __init__(
        self,
        controller: Any,
        wait_ack: bool = True,
        default_pressure: int = 128,
        max_in_flight: int = 24,
    ) -> None:
        self._controller = controller
        self._wait_ack = wait_ack
        self._default_pressure = int(default_pressure)
        self._max_in_flight = max(1, int(max_in_flight))
        self._active_contacts: dict[int, object] = {}
        self._last_ack: Callable[[], None] | None = None
        self._pending_jobs: deque[tuple[Any, Callable[[], None]]] = deque()

    def _effective_pressure(self, pressure: int) -> int:
        return self._default_pressure if pressure <= 1 else int(pressure)

    def _drain_pending(self, *, wait_all: bool = False) -> None:
        while self._pending_jobs:
            if not wait_all and len(self._pending_jobs) < self._max_in_flight:
                break
            _, acknowledge = self._pending_jobs.popleft()
            acknowledge()

    def _finish_job(self, acknowledge: Callable[[], None]) -> None:
        if self._wait_ack:
            acknowledge()
        else:
            self._last_ack = acknowledge

    def _submit_job(self, kind: TouchActionKind, contact: int, x: int = 0, y: int = 0, pressure: int = 1) -> tuple[Any, Callable[[], None]]:
        if kind == TouchActionKind.DOWN:
            self._active_contacts[contact] = object()
            job = self._controller.post_touch_down(x, y, contact=contact, pressure=self._effective_pressure(pressure))
        elif kind == TouchActionKind.MOVE:
            job = self._controller.post_touch_move(x, y, contact=contact, pressure=self._effective_pressure(pressure))
        else:
            job = self._controller.post_touch_up(contact=contact)
        press = self._active_contacts.get(contact)

        def acknowledge() -> None:
            wait_for_controller_job(job, f"touch {kind.value} on contact {contact}")
            if kind == TouchActionKind.UP and self._active_contacts.get(contact) is press:
                self._active_contacts.pop(contact, None)

        return job, acknowledge

    def _post_event(
        self, kind: TouchActionKind, contact: int, x: int = 0, y: int = 0, pressure: int = 1
    ) -> Callable[[], None]:
        _, acknowledge = self._submit_job(kind, contact, x, y, pressure)
        return acknowledge

    def post_event(self, event: TouchEvent) -> Callable[[], None] | None:
        """Queue one event; return its ack when synchronous, or pipeline internally when unwaited."""
        if self._wait_ack:
            return self._post_event(event.kind, event.contact, event.x, event.y, event.pressure)
        self._drain_pending(wait_all=False)
        job, acknowledge = self._submit_job(event.kind, event.contact, event.x, event.y, event.pressure)
        self._pending_jobs.append((job, acknowledge))
        return None

    def touch_down(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
        self._finish_job(self._post_event(TouchActionKind.DOWN, contact, x, y, pressure))

    def touch_move(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
        self._finish_job(self._post_event(TouchActionKind.MOVE, contact, x, y, pressure))

    def touch_up(self, contact: int) -> None:
        self._finish_job(self._post_event(TouchActionKind.UP, contact))

    def sync(self) -> None:
        """Wait for queued controller touch jobs when running pipelined/unwaited."""
        self._drain_pending(wait_all=True)
        acknowledge = self._last_ack
        self._last_ack = None
        if acknowledge is not None:
            acknowledge()

    def release_all(self) -> None:
        """Drain pending touches and force-release every still-pressed contact."""
        try:
            self._drain_pending(wait_all=True)
        except Exception:
            self._pending_jobs.clear()
        for contact in sorted(self._active_contacts):
            try:
                self._post_event(TouchActionKind.UP, contact)()
            except Exception:
                pass
        self._last_ack = None


class DirectSocketTouchBackend:
    """Low-latency localhost TCP_NODELAY touch backend wired straight to MfaAccessibilityService."""

    _KIND_CODES = {
        TouchActionKind.DOWN: 6,
        TouchActionKind.MOVE: 7,
        TouchActionKind.UP: 8,
    }
    _STRUCT = struct.Struct("!4i")
    _TIMED_STRUCT = struct.Struct("!5i")
    lead_ms: float = 80.0

    def __init__(
        self,
        port: int,
        token: str,
        fallback: Any,
        timeout_s: float = 1.5,
        *,
        src_width: int = 0,
        src_height: int = 0,
        dst_width: int = 0,
        dst_height: int = 0,
    ) -> None:
        self._fallback = fallback
        self._sock: socket.socket | None = None
        self._active_contacts: set[int] = set()
        self._src_width = int(src_width)
        self._src_height = int(src_height)
        self._dst_width = int(dst_width)
        self._dst_height = int(dst_height)
        self._anchor_target_ms: float | None = None
        self._last_rel_ms: int = 0
        self._last_due_perf_ms: float = 0.0
        sock = socket.create_connection(("127.0.0.1", int(port)), timeout=timeout_s)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.sendall(token.encode("ascii") + b"\n")
            ack = sock.recv(1)
            if ack != b"\x01":
                raise RuntimeError("Direct accessibility touch handshake rejected")
        except Exception:
            sock.close()
            raise
        self._sock = sock

    def _scale_xy(self, x: int, y: int) -> tuple[int, int]:
        if (
            self._src_width > 0
            and self._src_height > 0
            and self._dst_width > 0
            and self._dst_height > 0
            and (self._src_width != self._dst_width or self._src_height != self._dst_height)
        ):
            sx = int(round(float(x) * self._dst_width / self._src_width))
            sy = int(round(float(y) * self._dst_height / self._src_height))
            sx = max(0, min(self._dst_width - 1, sx))
            sy = max(0, min(self._dst_height - 1, sy))
            return sx, sy
        return int(x), int(y)

    @classmethod
    def try_connect(
        cls,
        fallback: Any,
        config_dir: Path | None = None,
        *,
        width: int = 0,
        height: int = 0,
    ) -> "DirectSocketTouchBackend | None":
        """Connect to the local MfaAccessibilityService IPC bridge if present and alive."""
        candidates: list[Path] = []
        if config_dir is not None:
            candidates.append(config_dir.parent / "mfa_touch_ipc.txt")
        env_cfg = os.environ.get("MAARHYTHM_CONFIG_DIR", "").strip()
        if env_cfg:
            candidates.append(Path(env_cfg).parent / "mfa_touch_ipc.txt")
        candidates.append(Path("/data/data/io.github.maarhythm.app/files/mfa_touch_ipc.txt"))
        seen: set[str] = set()
        for ipc_path in candidates:
            key = str(ipc_path)
            if key in seen or not ipc_path.is_file():
                continue
            seen.add(key)
            try:
                lines = ipc_path.read_text(encoding="ascii").strip().splitlines()
                if len(lines) >= 2:
                    dst_w = int(lines[2].strip()) if len(lines) >= 4 else 0
                    dst_h = int(lines[3].strip()) if len(lines) >= 4 else 0
                    return cls(
                        int(lines[0].strip()),
                        lines[1].strip(),
                        fallback,
                        src_width=width,
                        src_height=height,
                        dst_width=dst_w,
                        dst_height=dst_h,
                    )
            except Exception:
                continue
        return None

    def _close_sock(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _send(self, kind_code: int, contact: int, x: int = 0, y: int = 0) -> bool:
        sock = self._sock
        if sock is None:
            return False
        try:
            sock.sendall(self._STRUCT.pack(kind_code, int(contact), int(x), int(y)))
            return True
        except OSError:
            self._close_sock()
            return False

    def post_event(self, event: TouchEvent) -> None:
        """Send one touch event immediately without blocking on MaaAgent ZMQ roundtrips."""
        if event.kind == TouchActionKind.DOWN:
            self._active_contacts.add(event.contact)
        elif event.kind == TouchActionKind.UP:
            self._active_contacts.discard(event.contact)
        code = self._KIND_CODES[event.kind]
        sx, sy = self._scale_xy(event.x, event.y)
        if self._send(code, event.contact, sx, sy):
            return None
        return self._fallback.post_event(event)

    def post_timed_event(self, event: TouchEvent, target_ms: float, now_ms: float) -> None:
        """Send a future-due touch event early so MfaTouchStream absorbs Python sleep jitter."""
        sock = self._sock
        if sock is None:
            rem_ms = target_ms - now_ms
            if rem_ms > 0.5:
                time.sleep(min(0.25, rem_ms / 1000.0))
            return self.post_event(event)
        if self._anchor_target_ms is None:
            lead_now = max(0, min(200, int(round(target_ms - now_ms))))
            if not self._send(15, lead_now, 0, 0):
                rem_ms = target_ms - now_ms
                if rem_ms > 0.5:
                    time.sleep(min(0.25, rem_ms / 1000.0))
                return self.post_event(event)
            self._anchor_target_ms = float(target_ms)
            self._last_rel_ms = 0
        rel_ms = max(self._last_rel_ms, int(round(target_ms - self._anchor_target_ms)))
        self._last_rel_ms = rel_ms
        rem_ms = max(0.0, target_ms - now_ms)
        if rem_ms > 0.0:
            self._last_due_perf_ms = max(self._last_due_perf_ms, time.perf_counter() * 1000.0 + rem_ms)
        if event.kind == TouchActionKind.DOWN:
            self._active_contacts.add(event.contact)
        elif event.kind == TouchActionKind.UP:
            self._active_contacts.discard(event.contact)
        code = self._KIND_CODES[event.kind] + 10
        sx, sy = self._scale_xy(event.x, event.y)
        try:
            sock.sendall(self._TIMED_STRUCT.pack(code, int(event.contact), sx, sy, rel_ms))
            return None
        except OSError:
            self._close_sock()
            rem = target_ms - now_ms
            if rem > 0.5:
                time.sleep(min(0.25, rem / 1000.0))
            return self._fallback.post_event(event)

    def touch_down(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
        self._active_contacts.add(contact)
        sx, sy = self._scale_xy(x, y)
        if not self._send(6, contact, sx, sy):
            self._fallback.touch_down(contact, x, y, pressure)

    def touch_move(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
        sx, sy = self._scale_xy(x, y)
        if not self._send(7, contact, sx, sy):
            self._fallback.touch_move(contact, x, y, pressure)

    def touch_up(self, contact: int) -> None:
        self._active_contacts.discard(contact)
        if not self._send(8, contact):
            self._fallback.touch_up(contact)

    def sync(self) -> None:
        """Wait for any lead-dispatched tail events, then verify all events reached service."""
        if self._last_due_perf_ms > 0.0:
            tail_ms = self._last_due_perf_ms - time.perf_counter() * 1000.0
            if tail_ms > -65.0:
                time.sleep(min(0.30, (tail_ms + 65.0) / 1000.0))
        self._anchor_target_ms = None
        self._last_rel_ms = 0
        self._last_due_perf_ms = 0.0
        sock = self._sock
        if sock is not None:
            try:
                sock.sendall(self._STRUCT.pack(9, 0, 0, 0))
                sock.recv(1)
            except OSError:
                self._close_sock()
        sync_fn = getattr(self._fallback, "sync", None)
        if callable(sync_fn):
            sync_fn()

    def release_all(self) -> None:
        """Force-release every active contact and close cleanly."""
        if self._send(10, 0, 0, 0) and self._sock is not None:
            try:
                self._sock.recv(1)
            except OSError:
                pass
        self._active_contacts.clear()
        self._close_sock()
        self._fallback.release_all()


class FingerSlotAllocator:
    """Assigns non-overlapping finger contact IDs [0..max_contacts-1]."""

    def __init__(
        self,
        max_contacts: int = 10,
        cooldown_ms: float = 2.0,
        reentry_cooldown_ms: float = 0.0,
    ) -> None:
        self.max_contacts = max_contacts
        self.cooldown_ms = cooldown_ms
        self.reentry_cooldown_ms = reentry_cooldown_ms
        self._free_at_ms: list[float] = [float("-inf")] * max_contacts

    def allocate(self, start_ms: float, end_ms: float) -> int:
        """Reserve an idle contact slot, preferring slots rested >= reentry_cooldown_ms."""
        for idx in range(self.max_contacts):
            if self._free_at_ms[idx] + self.reentry_cooldown_ms <= start_ms:
                self._free_at_ms[idx] = max(start_ms, end_ms) + self.cooldown_ms
                return idx
        idle = [idx for idx in range(self.max_contacts) if self._free_at_ms[idx] <= start_ms]
        if idle:
            best = min(idle, key=lambda idx: (self._free_at_ms[idx], idx))
            self._free_at_ms[best] = max(start_ms, end_ms) + self.cooldown_ms
            return best
        raise TooManySimultaneousContactsError(
            f"Exceeded max_contacts={self.max_contacts} at start_ms={start_ms:.1f}"
        )


_FLICK_VECTORS: dict[FlickDirection, tuple[float, float]] = {
    FlickDirection.NONE: (0.0, 0.0),
    FlickDirection.UP: (0.0, -1.0),
    FlickDirection.DOWN: (0.0, 1.0),
    FlickDirection.LEFT: (-1.0, 0.0),
    FlickDirection.RIGHT: (1.0, 0.0),
}

def _clamp_point(x: float, y: float, geometry: LaneGeometry) -> tuple[int, int]:
    return (
        max(0, min(geometry.screen_width - 1, int(round(x)))),
        max(0, min(geometry.screen_height - 1, int(round(y)))),
    )


def map_chart_lane_to_x(lane: float, chart_lane_count: int, geometry: LaneGeometry) -> int:
    """Project the center of a chart lane into the calibrated touch highway."""
    if chart_lane_count == geometry.lane_count:
        return geometry.lane_center_x(lane)
    fraction = (lane + 0.5) / chart_lane_count
    return geometry.lane_center_x(fraction * geometry.lane_count - 0.5)


def _append_flick_moves(
    out: list[TouchEvent],
    contact: int,
    note_id: str,
    base_x: float,
    base_y: float,
    start_ms: float,
    flick_dir: FlickDirection,
    geometry: LaneGeometry,
    steps: int = 3,
    duration_ms: float | None = None,
) -> float:
    vx, vy = _FLICK_VECTORS[flick_dir]
    dur = float(geometry.flick_duration_ms if duration_ms is None else duration_ms)
    for step_idx in range(1, steps + 1):
        frac = step_idx / float(steps)
        px, py = _clamp_point(
            base_x + vx * geometry.flick_distance_px * frac,
            base_y + vy * geometry.flick_distance_px * frac,
            geometry,
        )
        out.append(
            TouchEvent(
                time_ms=start_ms + dur * frac,
                kind=TouchActionKind.MOVE,
                contact=contact,
                x=px,
                y=py,
                note_id=note_id,
            )
        )
    return start_ms + dur


def _separate_overlapping_tight_flicks(
    notes: list[NormalizedNote], lane_count: int = 12
) -> dict[str, float]:
    """Push <45ms overlapping flick contacts apart within their own safe interior widths."""
    flicks = [
        n
        for n in sorted(notes, key=lambda n: (n.start_ms, n.lane, n.note_id))
        if n.note_type in {NoteType.FLICK, NoteType.DIRECTIONAL_FLICK}
    ]
    edge_min = 0.85 if lane_count >= 10 else 0.35
    edge_max = float(lane_count - 1) - edge_min
    bounds: dict[str, tuple[float, float]] = {}
    for n in flicks:
        half_span = max(0.0, 0.5 * (float(n.width) - 1.0))
        lo = n.lane - half_span
        hi = n.lane + half_span
        if n.lane >= edge_min:
            lo = max(lo, min(n.lane, edge_min))
        if n.lane <= edge_max:
            hi = min(hi, max(n.lane, edge_max))
        bounds[n.note_id] = (lo, max(lo, hi))

    adj: dict[int, set[int]] = {i: set() for i in range(len(flicks))}
    for i, prev in enumerate(flicks):
        for j in range(i + 1, len(flicks)):
            nxt = flicks[j]
            dt = nxt.start_ms - prev.start_ms
            if dt >= 45.0:
                break
            if dt <= 0.1 or (prev.width <= 1.0 and nxt.width <= 1.0):
                continue
            b_lo, b_hi = bounds[nxt.note_id]
            if (b_lo - 0.5) <= prev.lane <= (b_hi + 0.5) and abs(prev.lane - nxt.lane) <= 2.5:
                adj[i].add(j)
                adj[j].add(i)

    seen: set[int] = set()
    overrides: dict[str, float] = {}
    for start_idx in range(len(flicks)):
        if not adj[start_idx] or start_idx in seen:
            continue
        stack = [start_idx]
        seen.add(start_idx)
        comp: list[int] = []
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in adj[cur]:
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        comp.sort(key=lambda idx: (flicks[idx].start_ms, flicks[idx].lane, flicks[idx].note_id))
        # Pull in adjacent <45ms tight flicks that would crowd within 1.5 lanes of an outer endpoint.
        comp_set = set(comp)
        expanded = True
        while expanded:
            expanded = False
            lo_edge = bounds[flicks[comp[0]].note_id][0]
            hi_edge = bounds[flicks[comp[-1]].note_id][1]
            span_lo = min(bounds[flicks[idx].note_id][0] for idx in comp)
            span_hi = max(bounds[flicks[idx].note_id][1] for idx in comp)
            t_min = flicks[comp[0]].start_ms
            t_max = flicks[comp[-1]].start_ms
            for k, cand in enumerate(flicks):
                if k in comp_set:
                    continue
                if cand.start_ms < t_min - 45.0 or cand.start_ms > t_max + 45.0:
                    continue
                if not any(abs(cand.start_ms - flicks[c].start_ms) < 45.0 for c in comp):
                    continue
                c_lo, c_hi = bounds[cand.note_id]
                if (span_lo - 1.5) <= cand.lane <= (span_hi + 1.5) and (
                    abs(cand.lane - flicks[comp[0]].lane) <= 2.5
                    or abs(cand.lane - flicks[comp[-1]].lane) <= 2.5
                    or min(c_hi, hi_edge) >= max(c_lo, lo_edge) - 0.5
                ):
                    comp_set.add(k)
                    seen.add(k)
                    comp.append(k)
                    comp.sort(key=lambda idx: (flicks[idx].start_ms, flicks[idx].lane, flicks[idx].note_id))
                    expanded = True
                    break

        items = [flicks[idx] for idx in comp]
        if len(items) == 2:
            a, b = items
            alo, ahi = bounds[a.note_id]
            blo, bhi = bounds[b.note_id]
            ma = 0.5 if (ahi - alo) >= 2.5 else 0.0
            mb = 0.5 if (bhi - blo) >= 2.5 else 0.0
            if a.lane >= b.lane:
                new_a, new_b = ahi - ma, blo + mb
            else:
                new_a, new_b = alo + ma, bhi - mb
            overrides[a.note_id] = new_a
            overrides[b.note_id] = new_b
            continue

        start_lo, start_hi = bounds[items[0].note_id]
        end_lo, end_hi = bounds[items[-1].note_id]
        ascending = items[-1].lane >= items[0].lane
        if ascending:
            p0 = start_lo + (0.5 if (start_hi - start_lo) >= 1.8 else 0.0)
            p1 = end_hi - (0.5 if (end_hi - end_lo) >= 1.8 else 0.0)
        else:
            p0 = start_hi - (0.5 if (start_hi - start_lo) >= 1.8 else 0.0)
            p1 = end_lo + (0.5 if (end_hi - end_lo) >= 1.8 else 0.0)
        span_count = max(1, len(items) - 1)
        for k, it in enumerate(items):
            lo, hi = bounds[it.note_id]
            target = p0 + (k / span_count) * (p1 - p0)
            overrides[it.note_id] = max(lo, min(hi, target))
    return overrides


@dataclass
class _ContinuousTrack:
    """Mutable lane-band envelope used to fold or hand off overlapping holds/slides."""

    note: NormalizedNote
    bands: list[tuple[float, float, float]]  # sorted (time_ms, lo_lane, hi_lane)

    @property
    def start_ms(self) -> float:
        return self.bands[0][0]

    @property
    def end_ms(self) -> float:
        return self.bands[-1][0]


def _lane_band(lane: float, width: float = 1.0) -> tuple[float, float]:
    half = max(0.35, 0.5 * max(1.0, float(width)))
    return (lane - half, lane + half)


def _intersect_band(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float] | None:
    lo = max(a[0], b[0])
    hi = min(a[1], b[1])
    return (lo, hi) if lo <= hi + 1e-9 else None


def _build_track(note: NormalizedNote) -> _ContinuousTrack:
    if note.note_type == NoteType.SLIDE and note.waypoints:
        pts = sorted(note.waypoints, key=lambda w: w.time_ms)
        bands: list[tuple[float, float, float]] = []
        for wp in pts:
            lo, hi = _lane_band(wp.lane, wp.width)
            if bands and abs(wp.time_ms - bands[-1][0]) <= 1e-6:
                bands[-1] = (bands[-1][0], min(bands[-1][1], lo), max(bands[-1][2], hi))
            else:
                bands.append((wp.time_ms, lo, hi))
        if len(bands) == 1:
            bands.append((max(bands[0][0], note.end_ms), bands[0][1], bands[0][2]))
        return _ContinuousTrack(note=note, bands=bands)
    lo, hi = _lane_band(note.lane, note.width)
    end_t = max(note.start_ms, note.end_ms or note.start_ms)
    return _ContinuousTrack(note=note, bands=[(note.start_ms, lo, hi), (end_t, lo, hi)])


def _sample_band(bands: list[tuple[float, float, float]], t_ms: float) -> tuple[float, float]:
    if t_ms <= bands[0][0]:
        return bands[0][1], bands[0][2]
    if t_ms >= bands[-1][0]:
        return bands[-1][1], bands[-1][2]
    times = [b[0] for b in bands]
    idx = bisect_right(times, t_ms)
    t0, lo0, hi0 = bands[idx - 1]
    t1, lo1, hi1 = bands[idx]
    span = t1 - t0
    if span <= 1e-6:
        return lo1, hi1
    frac = (t_ms - t0) / span
    return (lo0 + (lo1 - lo0) * frac, hi0 + (hi1 - hi0) * frac)


def _sample_times_in_range(
    bands_a: list[tuple[float, float, float]],
    bands_b: list[tuple[float, float, float]],
    t0: float,
    t1: float,
) -> list[float]:
    raw = [t0, t1]
    for b in bands_a:
        if t0 <= b[0] <= t1:
            raw.append(b[0])
    for b in bands_b:
        if t0 <= b[0] <= t1:
            raw.append(b[0])
    raw.sort()
    dedup: list[float] = []
    for t in raw:
        if not dedup or t - dedup[-1] > 1e-4:
            dedup.append(t)
    return dedup


def _intersect_track_range(
    host_bands: list[tuple[float, float, float]],
    guest_bands: list[tuple[float, float, float]],
    t0: float,
    t1: float,
    *,
    min_overlap: float = 0.0,
) -> list[tuple[float, float, float]] | None:
    sample_ts = _sample_times_in_range(host_bands, guest_bands, t0, t1)
    merged_mid: list[tuple[float, float, float]] = []
    for t in sample_ts:
        inter = _intersect_band(_sample_band(host_bands, t), _sample_band(guest_bands, t))
        if inter is None or (inter[1] - inter[0]) < min_overlap - 1e-9:
            return None
        merged_mid.append((t, inter[0], inter[1]))
    prefix = [b for b in host_bands if b[0] < t0 - 1e-4]
    suffix = [b for b in host_bands if b[0] > t1 + 1e-4]
    return prefix + merged_mid + suffix


def _emit_point_note(
    note_id: str,
    t_ms: float,
    band: tuple[float, float],
    note_type: NoteType,
    flick_dir: FlickDirection,
) -> NormalizedNote:
    center = max(0.0, 0.5 * (band[0] + band[1]))
    width = max(1.0, band[1] - band[0] + 0.2)
    return NormalizedNote(
        note_id=note_id,
        note_type=note_type,
        start_ms=t_ms,
        end_ms=t_ms,
        lane=center,
        end_lane=center,
        flick_dir=flick_dir,
        width=width,
    )


def _slice_track(track: _ContinuousTrack, t_start: float, t_end: float, *, flick_dir: FlickDirection, note_id: str) -> _ContinuousTrack:
    start_b = _sample_band(track.bands, t_start)
    end_b = _sample_band(track.bands, t_end)
    mid = [b for b in track.bands if t_start + 1e-4 < b[0] < t_end - 1e-4]
    new_bands = [(t_start, start_b[0], start_b[1]), *mid, (t_end, end_b[0], end_b[1])]
    note = replace(
        track.note,
        note_id=note_id,
        start_ms=t_start,
        end_ms=t_end,
        flick_dir=flick_dir,
    )
    return _ContinuousTrack(note=note, bands=new_bands)


def _materialize_track(track: _ContinuousTrack) -> NormalizedNote:
    centers = [max(0.0, 0.5 * (lo + hi)) for _, lo, hi in track.bands]
    widths = [max(1.0, hi - lo + 0.2) for _, lo, hi in track.bands]
    stationary = max(centers) - min(centers) <= 0.05
    if track.note.note_type == NoteType.HOLD and stationary:
        return replace(
            track.note,
            start_ms=track.start_ms,
            end_ms=track.end_ms,
            lane=centers[0],
            end_lane=centers[0],
            width=widths[0],
        )
    waypoints = [
        SlidePoint(time_ms=b[0], lane=c, width=w)
        for b, c, w in zip(track.bands, centers, widths)
    ]
    return replace(
        track.note,
        note_type=NoteType.SLIDE,
        start_ms=waypoints[0].time_ms,
        end_ms=waypoints[-1].time_ms,
        lane=waypoints[0].lane,
        end_lane=waypoints[-1].lane,
        waypoints=waypoints,
        width=widths[0],
    )


def _first_long_multi_window(
    tracks: list[_ContinuousTrack],
    min_concurrent: int = 3,
    min_duration_ms: float = 45.0,
    after_ms: float = -1.0,
) -> tuple[float, list[int]] | None:
    events: list[tuple[float, int, int]] = []
    for idx, tr in enumerate(tracks):
        if tr.end_ms - tr.start_ms <= 1e-3:
            continue
        events.append((tr.start_ms, 1, idx))
        events.append((tr.end_ms, -1, idx))
    # Process UP (-1) before DOWN (+1) at identical timestamps.
    events.sort(key=lambda item: (item[0], item[1], item[2]))
    active: set[int] = set()
    win_start: float | None = None
    win_active: list[int] = []
    for t, kind, idx in events:
        if kind > 0:
            active.add(idx)
            if len(active) >= min_concurrent and win_start is None and t > after_ms:
                win_start = t
                win_active = sorted(active)
        else:
            if win_start is not None and len(active) >= min_concurrent and t - win_start >= min_duration_ms:
                return win_start, win_active
            active.discard(idx)
            if len(active) < min_concurrent:
                win_start = None
    return None


def _longest_overlap_end(
    donor: _ContinuousTrack,
    recv: _ContinuousTrack,
    t_h: float,
    min_span_ms: float = 40.0,
) -> float | None:
    limit_t = min(donor.end_ms, recv.end_ms)
    if limit_t - t_h < min_span_ms:
        return None
    sample_ts = _sample_times_in_range(donor.bands, recv.bands, t_h, limit_t)
    last_good: float | None = None
    for t in sample_ts:
        db = _sample_band(donor.bands, t)
        rb = _sample_band(recv.bands, t)
        inter = _intersect_band(db, rb)
        if inter is None:
            break
        if donor.note.flick_dir != FlickDirection.NONE and donor.end_ms - t <= 35.0:
            inter_center = 0.5 * (inter[0] + inter[1])
            recv_center = 0.5 * (rb[0] + rb[1])
            if abs(inter_center - recv_center) > 0.35:
                break
        last_good = t
    if last_good is None or last_good - t_h < min_span_ms:
        return None
    return last_good


def _first_crowded_two_track_window(
    tracks: list[_ContinuousTrack],
    blockers: list[NormalizedNote],
    *,
    min_duration_ms: float = 45.0,
    after_ms: float = -1.0,
) -> tuple[float, list[int]] | None:
    """Return earliest blocker timestamp inside a 2-continuous-track overlap."""
    if not blockers:
        return None
    blocker_ts = sorted(n.start_ms for n in blockers if n.start_ms > after_ms)
    if not blocker_ts:
        return None
    events: list[tuple[float, int, int]] = []
    for idx, tr in enumerate(tracks):
        if tr.end_ms - tr.start_ms <= 1e-3:
            continue
        events.append((tr.start_ms, 1, idx))
        events.append((tr.end_ms, -1, idx))
    events.sort(key=lambda item: (item[0], item[1], item[2]))
    active: set[int] = set()
    win_start: float | None = None
    win_active: list[int] = []
    for t, kind, idx in events:
        if kind > 0:
            active.add(idx)
            if len(active) == 2 and win_start is None:
                win_start = t
                win_active = sorted(active)
            elif len(active) > 2:
                win_start = None
        else:
            if win_start is not None and len(active) == 2 and t - win_start >= min_duration_ms:
                has_end_flick = any(tracks[a].note.flick_dir != FlickDirection.NONE for a in win_active)
                limit_hi = t + 30.0 if has_end_flick else t + 2.5
                bi = bisect_right(blocker_ts, win_start - 2.51)
                if bi < len(blocker_ts) and blocker_ts[bi] <= limit_hi:
                    return blocker_ts[bi], win_active
            active.discard(idx)
            win_start = t if len(active) == 2 else None
            if len(active) == 2:
                win_active = sorted(active)
    return None


def _try_fold_crowded_window(
    tracks: list[_ContinuousTrack],
    extra: list[NormalizedNote],
    t_c: float,
    active_idxs: list[int],
    *,
    min_post_cover_ms: float = 0.0,
) -> bool:
    """Merge the highest-scoring overlapping donor span inside active_idxs into a receiver."""
    best: tuple[tuple[int, int, int, int, int, float], int, int, float, float, bool] | None = None
    for d_idx in active_idxs:
        donor = tracks[d_idx]
        if donor.end_ms < t_c - 2.5:
            continue
        for r_idx in active_idxs:
            if r_idx == d_idx:
                continue
            recv = tracks[r_idx]
            candidates_t: list[tuple[bool, int, float]] = []
            if donor.end_ms <= t_c + 20.0:
                if recv.end_ms >= donor.end_ms - 2.5 and (
                    donor.note.flick_dir == FlickDirection.NONE or abs(recv.end_ms - donor.end_ms) <= 2.5
                ):
                    t_tail = donor.end_ms - 50.0
                    if t_tail >= max(donor.start_ms + 15.0, recv.start_ms):
                        candidates_t.append((False, 1, t_tail))
            else:
                if donor.start_ms >= recv.start_ms - 2.5 and donor.start_ms >= t_c - 18.0 and donor.start_ms <= t_c + 2.5:
                    t_same = max(donor.start_ms, recv.start_ms)
                    if recv.end_ms >= t_same + 40.0 and donor.end_ms >= t_same + 40.0:
                        candidates_t.append((True, 1, t_same))
                if donor.start_ms < t_c - 15.0 and recv.start_ms <= t_c - 8.0 and recv.end_ms >= donor.start_ms + 15.0:
                    span_req = 10.0 if donor.note.flick_dir != FlickDirection.NONE else 40.0
                    t_mid = min(t_c - 10.0, donor.end_ms - span_req)
                    if t_mid >= max(donor.start_ms + 15.0, recv.start_ms):
                        candidates_t.append((False, 1, t_mid))
                t_after = max(donor.start_ms + 18.0, recv.start_ms, t_c + 18.0)
                if t_after <= t_c + 25.0 and donor.end_ms >= t_after + 40.0 and recv.end_ms >= t_after + 40.0:
                    candidates_t.append((False, 0, t_after))
            for drop_prefix, tier, t_h in candidates_t:
                min_span = 10.0 if (not drop_prefix and donor.note.flick_dir != FlickDirection.NONE) else 40.0
                t_cov = _longest_overlap_end(donor, recv, t_h, min_span_ms=min_span)
                if t_cov is None or (drop_prefix and t_cov < t_c + 20.0):
                    continue
                if t_cov - t_h < 40.0 and donor.end_ms - t_cov > 35.0:
                    continue
                if min_post_cover_ms > 0.0 and t_cov < t_c + min_post_cover_ms and t_cov < donor.end_ms - 2.5:
                    continue
                full_cov = t_cov >= donor.end_ms - 2.5
                score = (
                    tier,
                    1 if donor.note.flick_dir == FlickDirection.NONE else 0,
                    1 if full_cov else 0,
                    1 if recv.end_ms >= donor.end_ms - 2.5 else 0,
                    1 if recv.start_ms <= donor.start_ms + 2.5 else 0,
                    t_cov - t_h,
                )
                if best is None or score > best[0]:
                    best = (score, d_idx, r_idx, t_h, t_cov, drop_prefix)

    if best is None:
        return False

    _, d_idx, r_idx, t_h, t_cov, drop_prefix = best
    donor = tracks[d_idx]
    recv = tracks[r_idx]
    merged_recv = _intersect_track_range(recv.bands, donor.bands, t_h, t_cov)
    if merged_recv is None:
        return False
    recv.bands = merged_recv
    if drop_prefix or t_h <= donor.start_ms + 2.5:
        if (
            donor.start_ms > recv.start_ms + 2.5
            and not donor.note.note_id.endswith("__tail")
        ):
            extra.append(
                _emit_point_note(
                    f"{donor.note.note_id}__headtap",
                    donor.start_ms,
                    _sample_band(donor.bands, donor.start_ms),
                    NoteType.TAP,
                    FlickDirection.NONE,
                )
            )
        tracks.pop(d_idx)
    else:
        tracks[d_idx] = _slice_track(donor, donor.start_ms, t_h, flick_dir=FlickDirection.NONE, note_id=donor.note.note_id)

    rem_ms = donor.end_ms - t_cov
    if rem_ms <= 2.5:
        if donor.note.flick_dir != FlickDirection.NONE:
            if abs(recv.end_ms - donor.end_ms) <= 2.5 and recv.note.flick_dir in (FlickDirection.NONE, donor.note.flick_dir):
                recv.note = replace(recv.note, flick_dir=donor.note.flick_dir)
            else:
                extra.append(
                    _emit_point_note(
                        f"{donor.note.note_id}__endflick",
                        donor.end_ms,
                        _sample_band(donor.bands, donor.end_ms),
                        NoteType.FLICK,
                        donor.note.flick_dir,
                    )
                )
    elif rem_ms <= 35.0 and donor.note.flick_dir != FlickDirection.NONE:
        extra.append(
            _emit_point_note(
                f"{donor.note.note_id}__endflick",
                donor.end_ms,
                _sample_band(donor.bands, donor.end_ms),
                NoteType.FLICK,
                donor.note.flick_dir,
            )
        )
    elif rem_ms > 20.0:
        tail_start = t_cov if drop_prefix else max(t_h + 15.0, t_cov)
        tracks.append(
            _slice_track(
                donor,
                tail_start,
                donor.end_ms,
                flick_dir=donor.note.flick_dir,
                note_id=f"{donor.note.note_id}__tail",
            )
        )
    return True


def _fold_overlapping_notes(notes: list[NormalizedNote]) -> list[NormalizedNote]:
    """Fold co-located continuous notes and hand off converging 3+ slide stacks."""
    passthru = [n for n in notes if n.note_type not in (NoteType.HOLD, NoteType.SLIDE)]
    continuous = sorted(
        (n for n in notes if n.note_type in (NoteType.HOLD, NoteType.SLIDE)),
        key=lambda n: (n.start_ms, -(n.end_ms or n.start_ms), 0 if n.note_type == NoteType.SLIDE else 1, n.note_id),
    )
    if len(continuous) <= 1:
        return list(notes)

    hosts: list[_ContinuousTrack] = []
    extra: list[NormalizedNote] = []

    # Pass A: merge identical-onset covered holds/slides onto a shared host envelope.
    for guest in continuous:
        g_track = _build_track(guest)
        absorbed = False
        for host in hosts:
            if abs(host.start_ms - g_track.start_ms) > 2.5 or host.end_ms < g_track.end_ms - 2.5:
                continue
            has_third_overlap = any(
                n is not host.note
                and n is not guest
                and ((n.end_ms or n.start_ms) + (35.0 if n.flick_dir != FlickDirection.NONE else 0.0)) > g_track.start_ms + 2.5
                and n.start_ms < g_track.start_ms + 45.0
                for n in notes
            )
            min_overlap = 0.0 if has_third_overlap else 0.25
            merged = _intersect_track_range(
                host.bands, g_track.bands, g_track.start_ms, g_track.end_ms, min_overlap=min_overlap
            )
            if merged is None:
                continue
            host.bands = merged
            if guest.flick_dir != FlickDirection.NONE:
                if abs(host.end_ms - g_track.end_ms) <= 2.5 and host.note.flick_dir in (FlickDirection.NONE, guest.flick_dir):
                    host.note = replace(host.note, flick_dir=guest.flick_dir)
                else:
                    extra.append(
                        _emit_point_note(
                            f"{guest.note_id}__endflick",
                            g_track.end_ms,
                            _sample_band(g_track.bands, g_track.end_ms),
                            NoteType.FLICK,
                            guest.flick_dir,
                        )
                    )
            absorbed = True
            break
        if not absorbed:
            hosts.append(g_track)

    # Pass B: convert later-onset covered HOLD bodies into TAP heads when crowded.
    kept_after_b: list[_ContinuousTrack] = []
    for tr in hosts:
        if tr.note.note_type == NoteType.HOLD:
            concurrent = [
                h for h in kept_after_b
                if h.end_ms > tr.start_ms + 2.5 and h.start_ms < tr.end_ms - 2.5
            ]
            has_other_overlap = len(concurrent) >= 2 or (
                len(concurrent) == 1
                and any(
                    (n.end_ms or n.start_ms) > tr.start_ms + 2.5 and n.start_ms < tr.end_ms - 2.5
                    for n in passthru
                )
            )
            if has_other_overlap:
                converted = False
                for h in concurrent:
                    if h.start_ms >= tr.start_ms - 2.5 or h.end_ms < tr.end_ms - 2.5:
                        continue
                    merged = _intersect_track_range(h.bands, tr.bands, tr.start_ms, tr.end_ms)
                    if merged is None:
                        continue
                    h.bands = merged
                    extra.append(
                        _emit_point_note(
                            f"{tr.note.note_id}__headtap",
                            tr.start_ms,
                            _sample_band(h.bands, tr.start_ms),
                            NoteType.TAP,
                            FlickDirection.NONE,
                        )
                    )
                    if tr.note.flick_dir != FlickDirection.NONE:
                        if abs(h.end_ms - tr.end_ms) <= 2.5 and h.note.flick_dir in (FlickDirection.NONE, tr.note.flick_dir):
                            h.note = replace(h.note, flick_dir=tr.note.flick_dir)
                        else:
                            extra.append(
                                _emit_point_note(
                                    f"{tr.note.note_id}__endflick",
                                    tr.end_ms,
                                    _sample_band(tr.bands, tr.end_ms),
                                    NoteType.FLICK,
                                    tr.note.flick_dir,
                                )
                            )
                    converted = True
                    break
                if converted:
                    continue
        kept_after_b.append(tr)

    # Pass C: hand off converging slides when 3+ continuous contacts persist >= 45 ms,
    # or when 2 continuous tracks overlap >= 45 ms concurrently with a passthru note.
    tracks = kept_after_b
    after_ms = -1.0
    max_iters = max(8, len(tracks) * 4)
    for _ in range(max_iters):
        window = _first_long_multi_window(tracks, min_concurrent=3, min_duration_ms=45.0, after_ms=after_ms)
        if window is None:
            break
        t_c, active_idxs = window
        if not _try_fold_crowded_window(tracks, extra, t_c, active_idxs):
            after_ms = t_c

    after_ms = -1.0
    blockers = passthru + extra
    for _ in range(max_iters):
        window = _first_crowded_two_track_window(tracks, blockers, min_duration_ms=45.0, after_ms=after_ms)
        if window is None:
            break
        t_c, active_idxs = window
        if not _try_fold_crowded_window(tracks, extra, t_c, active_idxs, min_post_cover_ms=10.0):
            after_ms = t_c
        else:
            blockers = passthru + extra

    return passthru + extra + [_materialize_track(tr) for tr in tracks]


def _tight_flick_burst_durations(
    notes: list[NormalizedNote], flick_lifetime_ms: float
) -> dict[str, float]:
    """Compress flick lifetime inside dense >=3 distinct-onset staggered flick bursts."""
    flicks = sorted(
        (n for n in notes if n.note_type in {NoteType.FLICK, NoteType.DIRECTIONAL_FLICK}),
        key=lambda n: (n.start_ms, n.lane, n.note_id),
    )
    if len(flicks) < 2:
        return {}
    onset_groups: list[list[NormalizedNote]] = []
    for n in flicks:
        if onset_groups and abs(n.start_ms - onset_groups[-1][0].start_ms) <= 2.0:
            onset_groups[-1].append(n)
        else:
            onset_groups.append([n])
    if len(onset_groups) < 2:
        return {}
    caps: dict[str, float] = {}
    for i in range(len(onset_groups) - 2):
        span2 = onset_groups[i + 2][0].start_ms - onset_groups[i][0].start_ms
        if span2 < flick_lifetime_ms:
            safe_dur = max(34.0, span2 - 12.0)
            for k in (i, i + 1, i + 2):
                for n in onset_groups[k]:
                    nid = n.note_id
                    caps[nid] = safe_dur if nid not in caps else min(caps[nid], safe_dur)

    # Compress staggered flick pairs overlapping an active hold/slide so 3-finger crossfades stay brief.
    continuous = [
        n for n in notes
        if n.note_type in {NoteType.HOLD, NoteType.SLIDE} and (n.end_ms or n.start_ms) > n.start_ms + 2.5
    ]
    if continuous:
        for i in range(len(onset_groups) - 1):
            t0 = onset_groups[i][0].start_ms
            t1 = onset_groups[i + 1][0].start_ms
            span1 = t1 - t0
            if span1 < flick_lifetime_ms - 18.0 and any(
                c.start_ms < t1 - 2.0 and c.end_ms > t0 + 18.0 for c in continuous
            ):
                safe_dur = max(36.0, min(40.0, span1 + 13.0))
                for k in (i, i + 1):
                    for n in onset_groups[k]:
                        nid = n.note_id
                        caps[nid] = safe_dur if nid not in caps else min(caps[nid], safe_dur)
    return caps


def _spread_colliding_contacts(events: list[TouchEvent], geometry: LaneGeometry) -> None:
    """Keep concurrent active contacts separated when slides/holds/taps converge on one point."""
    min_sep = 48.0
    margin = 6.0
    min_x = int(round(max(0.0, geometry.lane_left_x + margin)))
    max_x = int(round(min(float(geometry.screen_width - 1), geometry.lane_right_x - margin)))
    offsets = (0, -52, 52, -104, 104, -156, 156)

    # Track last adjusted x and dx shift per active contact.
    active_x: dict[int, int] = {}
    contact_dx: dict[int, int] = {}

    for idx, ev in enumerate(events):
        if ev.kind == TouchActionKind.UP:
            dx = contact_dx.pop(ev.contact, 0)
            active_x.pop(ev.contact, None)
            if dx:
                nx = max(0, min(geometry.screen_width - 1, ev.x + dx))
                events[idx] = replace(ev, x=nx)
            continue

        base_x = ev.x
        if ev.kind == TouchActionKind.DOWN:
            contact_dx[ev.contact] = 0
        # Preserve an active flick's start dx once it has left the judgment line.
        is_flick_tail = ev.kind == TouchActionKind.MOVE and abs(ev.y - geometry.judgment_y) > 15.0
        if is_flick_tail:
            dx = contact_dx.get(ev.contact, 0)
            nx = max(0, min(geometry.screen_width - 1, base_x + dx))
            active_x[ev.contact] = nx
            if nx != base_x:
                events[idx] = replace(ev, x=nx)
            continue

        cur_dx = contact_dx.get(ev.contact, 0)
        ordered_offsets = (0, cur_dx) + tuple(cand for cand in offsets if cand not in (0, cur_dx))
        chosen_x = max(min_x, min(max_x, base_x + cur_dx))
        for cand_dx in ordered_offsets:
            cand_x = max(min_x, min(max_x, base_x + cand_dx))
            if all(abs(cand_x - ox) >= min_sep for other_c, ox in active_x.items() if other_c != ev.contact):
                chosen_x = cand_x
                contact_dx[ev.contact] = chosen_x - base_x
                break
        active_x[ev.contact] = chosen_x
        if chosen_x != base_x:
            events[idx] = replace(ev, x=chosen_x)


def compile_touch_events(
    chart: NormalizedChart,
    geometry: LaneGeometry,
    offset_ms: float = 0.0,
    humanization: HumanizationConfig | None = None,
    slide_step_ms: float = 16.0,
    max_contacts: int = 10,
    *,
    flick_steps: int = 3,
    flick_release_ms: float = 4.0,
    flick_profile: FlickProfile | None = None,
    min_slide_move_interval_ms: float = 10.0,
    tap_duration_ms: float = 28.0,
    hold_release_clear_ms: float = 0.0,
    enforce_two_finger_budget: bool = True,
) -> list[TouchEvent]:
    """Compile a NormalizedChart into strictly ordered, matched DOWN/MOVE/UP events."""
    if flick_steps < 1 or not isfinite(flick_release_ms) or flick_release_ms < 0:
        raise ValueError("Flick steps must be positive and flick release delay must be finite and nonnegative")
    if not isfinite(tap_duration_ms) or tap_duration_ms <= 0:
        raise ValueError("tap_duration_ms must be finite and positive")
    if not isfinite(hold_release_clear_ms) or hold_release_clear_ms < 0:
        raise ValueError("hold_release_clear_ms must be finite and nonnegative")
    flick_profile = flick_profile or FlickProfile(
        duration_ms=float(geometry.flick_duration_ms), distance_px=geometry.flick_distance_px,
        steps=flick_steps, release_ms=flick_release_ms,
    )
    geometry = replace(geometry, flick_distance_px=flick_profile.distance_px,
                       flick_duration_ms=int(round(flick_profile.duration_ms)))
    flick_steps, flick_release_ms = flick_profile.steps, flick_profile.release_ms
    flick_lifetime_ms = float(geometry.flick_duration_ms) + flick_release_ms
    rng = random.Random(humanization.seed) if (humanization and humanization.enabled) else None
    allocator = FingerSlotAllocator(max_contacts=max_contacts, reentry_cooldown_ms=35.0)
    events: list[TouchEvent] = []

    terminal_cutoff = max((note.start_ms for note in chart.notes), default=0.0) - flick_profile.terminal_window_ms

    def flick_lead(note) -> float:
        if note.note_type not in {NoteType.FLICK, NoteType.DIRECTIONAL_FLICK}:
            return 0.0
        if flick_profile.terminal_window_ms > 0 and note.start_ms >= terminal_cutoff:
            return flick_profile.terminal_lead_ms
        return flick_profile.lead_ms

    # Fold co-located holds/slides before separating tight flicks or allocating finger slots.
    planned_notes = _fold_overlapping_notes(chart.notes)
    base_onsets = (
        sorted(max(0.0, n.start_ms + offset_ms - flick_lead(n)) for n in planned_notes)
        if hold_release_clear_ms > 0.0
        else []
    )

    def _clear_tail_before_onset(span_start: float, tail_end: float) -> float:
        if hold_release_clear_ms <= 0.0 or tail_end - span_start < 50.0 or not base_onsets:
            return tail_end
        idx = bisect_left(base_onsets, max(span_start + 30.0, tail_end - 12.0))
        if idx >= len(base_onsets):
            return tail_end
        next_down = base_onsets[idx]
        if next_down > tail_end + 24.0:
            return tail_end
        target_end = next_down - hold_release_clear_ms
        min_end = max(span_start + 30.0, tail_end - max(28.0, hold_release_clear_ms + 4.0))
        return min(tail_end, max(min_end, target_end))

    flick_lane_overrides = _separate_overlapping_tight_flicks(planned_notes, chart.lane_count)
    burst_flick_durations = _tight_flick_burst_durations(planned_notes, flick_lifetime_ms)
    for note in sorted(planned_notes, key=lambda note: note.start_ms - flick_lead(note)):
        dt = 0.0
        dx = 0.0
        dy = 0.0
        if rng is not None and humanization is not None:
            if humanization.timing_jitter_ms > 0:
                dt = rng.uniform(-humanization.timing_jitter_ms, humanization.timing_jitter_ms)
            if humanization.position_jitter_px > 0:
                dx = float(rng.randint(-humanization.position_jitter_px, humanization.position_jitter_px))
                dy = float(rng.randint(-humanization.position_jitter_px, humanization.position_jitter_px))

        start_t = max(0.0, note.start_ms + offset_ms + dt - flick_lead(note))
        end_t = max(start_t, note.end_ms + offset_ms + dt - flick_lead(note))

        effective_lane = (
            flick_lane_overrides.get(note.note_id, note.lane)
            if note.note_type in {NoteType.FLICK, NoteType.DIRECTIONAL_FLICK}
            else note.lane
        )
        sx, sy = _clamp_point(
            map_chart_lane_to_x(effective_lane, chart.lane_count, geometry) + dx,
            geometry.judgment_y + dy,
            geometry,
        )

        # Compute actual release timestamp BEFORE slot allocation so intervals match exactly.
        if note.note_type == NoteType.TAP:
            release_t = start_t + tap_duration_ms
            contact = allocator.allocate(start_t, release_t)
            events.append(TouchEvent(time_ms=start_t, kind=TouchActionKind.DOWN, contact=contact, x=sx, y=sy, note_id=note.note_id))
            events.append(TouchEvent(time_ms=release_t, kind=TouchActionKind.UP, contact=contact, x=sx, y=sy, note_id=note.note_id))

        elif note.note_type in {NoteType.FLICK, NoteType.DIRECTIONAL_FLICK}:
            fdir = note.flick_dir if note.flick_dir != FlickDirection.NONE else FlickDirection.UP
            terminal = flick_profile.terminal_window_ms > 0 and note.start_ms >= terminal_cutoff
            duration = flick_profile.terminal_duration_ms if terminal else flick_profile.duration_ms
            steps = flick_profile.terminal_steps if terminal else flick_steps
            release = flick_profile.terminal_release_ms if terminal else flick_release_ms
            if note.note_id in burst_flick_durations and duration > burst_flick_durations[note.note_id]:
                duration = burst_flick_durations[note.note_id]
                steps = min(steps, 3)
                release = min(release, 4.0)
            if hold_release_clear_ms > 0.0:
                idx = bisect_right(base_onsets, start_t + 32.0)
                if idx < len(base_onsets):
                    next_down = base_onsets[idx]
                    note_onset = note.start_ms + offset_ms + dt
                    if (next_down - note_onset) >= 36.0 and next_down < start_t + duration + release + 10.0:
                        total_cap = max(40.0, next_down - start_t - 10.0)
                        if duration + release > total_cap:
                            release = min(release, 4.0)
                            duration = max(36.0, total_cap - release)
                            steps = min(steps, 3)
            release_t = start_t + duration + release
            contact = allocator.allocate(start_t, release_t)
            events.append(TouchEvent(time_ms=start_t, kind=TouchActionKind.DOWN, contact=contact, x=sx, y=sy, note_id=note.note_id))
            _append_flick_moves(events, contact, note.note_id, float(sx), float(sy), start_t, fdir, geometry, steps, duration)
            vx, vy = _FLICK_VECTORS[fdir]
            fx, fy = _clamp_point(sx + vx * geometry.flick_distance_px, sy + vy * geometry.flick_distance_px, geometry)
            events.append(TouchEvent(time_ms=release_t, kind=TouchActionKind.UP, contact=contact, x=fx, y=fy, note_id=note.note_id))

        elif note.note_type == NoteType.HOLD:
            hold_end = max(start_t + min(28.0, tap_duration_ms), end_t)
            has_end_flick = note.flick_dir != FlickDirection.NONE
            if not has_end_flick:
                hold_end = _clear_tail_before_onset(start_t, hold_end)
            elif hold_release_clear_ms > 0.0:
                idx = bisect_right(base_onsets, hold_end + 1e-6)
                if idx < len(base_onsets):
                    next_down = base_onsets[idx]
                    if next_down <= hold_end + flick_lifetime_ms + 8.0 and (hold_end - start_t) >= 80.0:
                        flick_target_end = next_down - min(12.0, 0.5 * hold_release_clear_ms)
                        hold_end = max(start_t + 56.0, end_t - 24.0, flick_target_end - 38.0)
            release_t = hold_end + (flick_lifetime_ms if has_end_flick else 0.0)
            contact = allocator.allocate(start_t, release_t)
            events.append(TouchEvent(time_ms=start_t, kind=TouchActionKind.DOWN, contact=contact, x=sx, y=sy, note_id=note.note_id))
            ux, uy = sx, sy
            if has_end_flick:
                _append_flick_moves(events, contact, note.note_id, float(sx), float(sy), hold_end, note.flick_dir, geometry, flick_steps)
                vx, vy = _FLICK_VECTORS[note.flick_dir]
                ux, uy = _clamp_point(sx + vx * geometry.flick_distance_px, sy + vy * geometry.flick_distance_px, geometry)
            events.append(TouchEvent(time_ms=release_t, kind=TouchActionKind.UP, contact=contact, x=ux, y=uy, note_id=note.note_id))

        elif note.note_type == NoteType.SLIDE:
            wps = note.waypoints
            if not wps:
                hold_end = max(start_t + 28.0, end_t)
                contact = allocator.allocate(start_t, hold_end)
                events.append(TouchEvent(time_ms=start_t, kind=TouchActionKind.DOWN, contact=contact, x=sx, y=sy, note_id=note.note_id))
                events.append(TouchEvent(time_ms=hold_end, kind=TouchActionKind.UP, contact=contact, x=sx, y=sy, note_id=note.note_id))
                continue

            shifted_wps = [
                (max(0.0, wp.time_ms + offset_ms + dt), map_chart_lane_to_x(wp.lane, chart.lane_count, geometry) + dx)
                for wp in wps
            ]
            slide_start = shifted_wps[0][0]
            has_end_flick = note.flick_dir != FlickDirection.NONE
            if not has_end_flick and len(shifted_wps) >= 2:
                trimmed_end = _clear_tail_before_onset(slide_start, shifted_wps[-1][0])
                if trimmed_end < shifted_wps[-1][0]:
                    final_x = shifted_wps[-1][1]
                    kept_wps = [wp for wp in shifted_wps[:-1] if wp[0] < trimmed_end - 2.0]
                    if not kept_wps:
                        kept_wps = [shifted_wps[0]]
                    kept_wps.append((trimmed_end, final_x))
                    shifted_wps = kept_wps
            slide_end = max(slide_start + min(28.0, tap_duration_ms), shifted_wps[-1][0])
            release_t = slide_end + (flick_lifetime_ms if has_end_flick else 0.0)
            contact = allocator.allocate(slide_start, release_t)

            first_x, first_y = _clamp_point(shifted_wps[0][1], geometry.judgment_y + dy, geometry)
            events.append(TouchEvent(time_ms=slide_start, kind=TouchActionKind.DOWN, contact=contact, x=first_x, y=first_y, note_id=note.note_id))

            last_move_t = slide_start
            last_move_x = first_x
            num_segs = len(shifted_wps) - 1
            for idx in range(num_segs):
                t0, x0 = shifted_wps[idx]
                t1, x1 = shifted_wps[idx + 1]
                span = max(0.0, t1 - t0)
                if abs(x1 - x0) < 0.5:
                    # Emit periodic/endpoint moves for stationary segments without 60fps identical-pixel spam.
                    steps = max(1, int(round(span / 64.0)))
                else:
                    steps = max(1, int(round(span / max(4.0, slide_step_ms))))
                for s in range(1, steps + 1):
                    frac = s / float(steps)
                    mt = t0 + span * frac
                    mx, my = _clamp_point(x0 + (x1 - x0) * frac, geometry.judgment_y + dy, geometry)
                    is_body_end = (idx == num_segs - 1) and (s == steps)
                    if not is_body_end:
                        if mx == last_move_x and (mt - last_move_t) < 32.0:
                            continue
                        hard_min_interval_ms = min(20.0, min_slide_move_interval_ms)
                        if (mt - last_move_t) < min_slide_move_interval_ms and (
                            abs(mx - last_move_x) < 40 or (mt - last_move_t) < hard_min_interval_ms
                        ):
                            continue
                    events.append(TouchEvent(time_ms=mt, kind=TouchActionKind.MOVE, contact=contact, x=mx, y=my, note_id=note.note_id))
                    last_move_t = mt
                    last_move_x = mx

            last_x, last_y = _clamp_point(shifted_wps[-1][1], geometry.judgment_y + dy, geometry)
            if has_end_flick:
                _append_flick_moves(events, contact, note.note_id, float(last_x), float(last_y), slide_end, note.flick_dir, geometry, flick_steps)
                vx, vy = _FLICK_VECTORS[note.flick_dir]
                last_x, last_y = _clamp_point(last_x + vx * geometry.flick_distance_px, last_y + vy * geometry.flick_distance_px, geometry)
            events.append(TouchEvent(time_ms=release_t, kind=TouchActionKind.UP, contact=contact, x=last_x, y=last_y, note_id=note.note_id))

    # Keep same-time events ordered cleanly and avoid unnecessary 3+ finger overlaps on mobile OSes.
    events.sort(key=lambda e: (e.time_ms, e.contact))
    if enforce_two_finger_budget:
        _enforce_two_finger_budget(
            events,
            chart.notes,
            max_contacts=max_contacts,
            extra_notes=planned_notes,
            geometry=geometry,
            lane_count=chart.lane_count,
        )
    _spread_colliding_contacts(events, geometry)
    return events


def _enforce_two_finger_budget(
    events: list[TouchEvent],
    notes: list[NormalizedNote],
    *,
    max_contacts: int = 10,
    extra_notes: list[NormalizedNote] | None = None,
    geometry: LaneGeometry | None = None,
    lane_count: int = 12,
) -> None:
    """Shorten and micro-schedule transient overlaps/end-flicks to stay <=2 concurrent touches."""
    note_by_id = {n.note_id: n for n in notes}
    if extra_notes:
        for extra_n in extra_notes:
            note_by_id.setdefault(extra_n.note_id, extra_n)
    strokes_by_key: dict[tuple[int, str], list[TouchEvent]] = {}
    for ev in events:
        strokes_by_key.setdefault((ev.contact, ev.note_id), []).append(ev)
    if len(strokes_by_key) < 3:
        return

    @dataclass
    class _Stroke:
        key: tuple[int, str]
        down_t: float
        up_t: float
        orig_down_t: float
        kind: str  # "tap" | "flick" | "hold"
        evs: list[TouchEvent]
        min_up_t: float
        min_dur: float
        tail_margin: float
        has_end_flick: bool = False
        body_end_t: float = 0.0

    strokes: list[_Stroke] = []
    for key, evs in strokes_by_key.items():
        evs.sort(key=lambda e: (e.time_ms, 0 if e.kind == TouchActionKind.DOWN else (1 if e.kind == TouchActionKind.MOVE else 2)))
        if evs[0].kind != TouchActionKind.DOWN or evs[-1].kind != TouchActionKind.UP:
            continue
        nid = key[1]
        note = note_by_id.get(nid)
        down_t = evs[0].time_ms
        up_t = evs[-1].time_ms
        is_tap = (
            nid.endswith("__headtap")
            or (note is not None and note.note_type == NoteType.TAP)
            or (note is None and len(evs) == 2 and (up_t - down_t) <= 32.0)
        )
        is_flick = (
            nid.endswith("__endflick")
            or (note is not None and note.note_type in (NoteType.FLICK, NoteType.DIRECTIONAL_FLICK))
        )
        has_end_flick = False
        body_end_t = up_t
        if is_tap:
            kind = "tap"
            min_dur = 20.0
            min_up = min(up_t, down_t + min_dur)
            tail_margin = 999.0
        elif is_flick and len(evs) >= 3:
            kind = "flick"
            min_dur = 40.0
            min_up = min(up_t, down_t + min_dur)
            tail_margin = 999.0
        else:
            kind = "hold"
            is_terminal_segment = note is not None and (note.end_ms is None or up_t >= float(note.end_ms) - 1.0)
            has_end_flick = bool(
                is_terminal_segment
                and note is not None
                and note.flick_dir != FlickDirection.NONE
                and len(evs) >= 3
                and abs(evs[-1].y - evs[0].y) > 2
            )
            if has_end_flick:
                base_y = evs[0].y
                body_evs = [e for e in evs[:-1] if abs(e.y - base_y) <= 2]
                inferred_body_end = body_evs[-1].time_ms if body_evs else down_t
                if note is not None and note.end_ms is not None:
                    body_end_t = max(inferred_body_end, float(note.end_ms))
                else:
                    body_end_t = inferred_body_end
                min_dur = max(22.0, body_end_t - down_t + 24.0)
                min_up = min(up_t, max(down_t + 22.0, body_end_t + 24.0))
                tail_margin = max(0.0, up_t - min_up)
            else:
                min_dur = max(22.0, up_t - down_t - 10.0)
                min_up = max(down_t + 22.0, up_t - 10.0)
                tail_margin = 0.0 if (is_terminal_segment and note is not None and note.flick_dir != FlickDirection.NONE) else 10.0
        strokes.append(
            _Stroke(
                key=key,
                down_t=down_t,
                up_t=up_t,
                orig_down_t=down_t,
                kind=kind,
                evs=evs,
                min_up_t=min_up,
                min_dur=min_dur,
                tail_margin=tail_margin,
                has_end_flick=has_end_flick,
                body_end_t=body_end_t,
            )
        )

    priority = {"tap": 0, "flick": 1, "hold": 2}
    strokes.sort(key=lambda s: (s.down_t, priority[s.kind], s.up_t, s.key[0]))

    def _coalesce_dense_flick_cascades() -> None:
        """Merge dense flick cascades (or concurrent-note monotonic >=2 staircases) into sweeps."""
        if geometry is None or len(strokes) < 2:
            return
        flick_entries: list[tuple[_Stroke, NormalizedNote]] = []
        for st in strokes:
            nid = st.key[1]
            if st.kind == "flick" and not nid.endswith("__endflick") and nid in note_by_id:
                flick_entries.append((st, note_by_id[nid]))
        if len(flick_entries) < 2:
            return
        flick_entries.sort(key=lambda pair: (pair[1].start_ms, pair[1].lane))

        clusters: list[list[tuple[_Stroke, NormalizedNote]]] = []
        cur_cluster: list[tuple[_Stroke, NormalizedNote]] = []
        for item in flick_entries:
            if not cur_cluster or (item[1].start_ms - cur_cluster[-1][1].start_ms) <= 36.0:
                cur_cluster.append(item)
            else:
                clusters.append(cur_cluster)
                cur_cluster = [item]
        if cur_cluster:
            clusters.append(cur_cluster)

        non_flicks = [s for s in strokes if s.kind != "flick"]
        replaced_ids: set[int] = set()
        added_strokes: list[_Stroke] = []
        next_seed = max((s.key[0] for s in strokes), default=0) + 100

        def _build_sweep(
            pts: list[tuple[float, int, str, _Stroke]],
            min_down_t: float,
            next_onset_ms: float | None,
        ) -> tuple[_Stroke, float]:
            nonlocal next_seed
            if len(pts) == 1:
                orig = pts[0][3]
                return orig, orig.up_t
            t0, x0, nid0, _ = pts[0]
            down_t = max(min_down_t, t0 - 10.0)
            y_start = float(min(geometry.screen_height - 14, geometry.judgment_y + 20.0))
            y_rise = min(150.0, max(50.0, 16.0 * len(pts)))
            step_dy = y_rise / float(len(pts))
            cid = next_seed
            next_seed += 1
            evs: list[TouchEvent] = [
                TouchEvent(
                    time_ms=down_t,
                    kind=TouchActionKind.DOWN,
                    contact=cid,
                    x=x0,
                    y=int(round(y_start)),
                    note_id=nid0,
                )
            ]
            for idx, (ti, xi, _, _) in enumerate(pts):
                yi = y_start - step_dy * (idx + 1)
                mt = max(evs[-1].time_ms + 2.5, ti + 3.0)
                px, py = _clamp_point(float(xi), yi, geometry)
                evs.append(
                    TouchEvent(
                        time_ms=mt,
                        kind=TouchActionKind.MOVE,
                        contact=cid,
                        x=px,
                        y=py,
                        note_id=nid0,
                    )
                )
            t_last = pts[-1][0]
            max_up = (next_onset_ms - 4.0) if next_onset_ms is not None else (t_last + 28.0)
            up_t = max(evs[-1].time_ms + 4.0, min(max_up, t_last + 26.0))
            tail_t = evs[-1].time_ms + 0.65 * (up_t - evs[-1].time_ms)
            tx, ty = _clamp_point(float(evs[-1].x), float(evs[-1].y) - 45.0, geometry)
            evs.append(
                TouchEvent(
                    time_ms=tail_t,
                    kind=TouchActionKind.MOVE,
                    contact=cid,
                    x=tx,
                    y=ty,
                    note_id=nid0,
                )
            )
            evs.append(
                TouchEvent(
                    time_ms=up_t,
                    kind=TouchActionKind.UP,
                    contact=cid,
                    x=tx,
                    y=ty,
                    note_id=nid0,
                )
            )
            return (
                _Stroke(
                    key=(cid, nid0),
                    down_t=down_t,
                    up_t=up_t,
                    orig_down_t=down_t,
                    kind="hold",
                    evs=evs,
                    min_up_t=up_t,
                    min_dur=up_t - down_t,
                    tail_margin=0.0,
                ),
                up_t,
            )

        for cluster in clusters:
            if len(cluster) < 2:
                continue
            t_first = cluster[0][1].start_ms
            t_last = cluster[-1][1].start_ms
            if len(cluster) >= 8:
                overlapping_nf = [
                    s for s in non_flicks
                    if not (s.up_t <= t_first - 14.0 or s.down_t >= t_last + 28.0)
                ]
                if overlapping_nf:
                    continue
            else:
                overlapping_nf = [
                    s for s in non_flicks
                    if not ((s.body_end_t if s.has_end_flick else s.up_t) <= t_first + 2.0 or s.down_t >= t_last + 28.0)
                ]
                if any(abs(cluster[i][1].start_ms - cluster[i - 1][1].start_ms) <= 3.0 for i in range(1, len(cluster))):
                    continue
                lane_steps = [cluster[i][1].lane - cluster[i - 1][1].lane for i in range(1, len(cluster))]
                if not all(0.0 < abs(step) <= 3.5 for step in lane_steps):
                    continue
                if not (all(step > 0.0 for step in lane_steps) or all(step < 0.0 for step in lane_steps)):
                    continue
                if len(overlapping_nf) != 1:
                    continue
                if len(cluster) == 2:
                    if t_last - t_first > 30.0 or overlapping_nf[0].kind != "hold":
                        continue
                    hold_ev = min(overlapping_nf[0].evs, key=lambda e: abs(e.time_ms - t_first))
                    start_x = map_chart_lane_to_x(cluster[0][1].lane, lane_count, geometry)
                    if abs(start_x - hold_ev.x) < 55:
                        continue
                else:
                    nf_note = note_by_id.get(overlapping_nf[0].key[1])
                    if nf_note is not None:
                        lo_lane = min(n.lane for _, n in cluster)
                        hi_lane = max(n.lane for _, n in cluster)
                        if lo_lane - 0.5 <= nf_note.lane <= hi_lane + 0.5:
                            continue

            buckets: list[list[tuple[_Stroke, NormalizedNote]]] = []
            for item in cluster:
                if not buckets or abs(item[1].start_ms - buckets[-1][0][1].start_ms) > 3.0:
                    buckets.append([item])
                else:
                    buckets[-1].append(item)
            if any(len(b) > 2 for b in buckets):
                continue

            l_pts: list[tuple[float, int, str, _Stroke]] = []
            r_pts: list[tuple[float, int, str, _Stroke]] = []
            l_lane: float | None = None
            r_lane: float | None = None
            l_floor = 0.0
            r_floor = 0.0

            def _flush(
                pts: list[tuple[float, int, str, _Stroke]],
                floor_ms: float,
                next_t: float | None,
            ) -> float:
                if not pts:
                    return floor_ms
                built, up_t = _build_sweep(pts, floor_ms, next_t)
                added_strokes.append(built)
                pts.clear()
                return max(floor_ms, up_t + 3.0)

            for b in buckets:
                t_b = b[0][1].start_ms
                if len(b) == 2:
                    (st_l, n_l), (st_r, n_r) = sorted(b, key=lambda pair: pair[1].lane)
                    if l_pts and l_lane is not None and abs(n_l.lane - l_lane) > 3.5:
                        l_floor = _flush(l_pts, l_floor, t_b)
                        l_lane = None
                    if r_pts and r_lane is not None and abs(n_r.lane - r_lane) > 3.5:
                        r_floor = _flush(r_pts, r_floor, t_b)
                        r_lane = None
                    xl = map_chart_lane_to_x(n_l.lane, lane_count, geometry)
                    xr = map_chart_lane_to_x(n_r.lane, lane_count, geometry)
                    l_pts.append((t_b, xl, st_l.key[1], st_l))
                    r_pts.append((t_b, xr, st_r.key[1], st_r))
                    l_lane, r_lane = n_l.lane, n_r.lane
                    continue

                st_s, n_s = b[0]
                half_w = 0.5 * float(n_s.width)
                if (
                    l_pts
                    and r_pts
                    and l_lane is not None
                    and r_lane is not None
                    and n_s.width >= 7.0
                    and (n_s.lane - half_w) <= l_lane + 2.5
                    and r_lane - 2.5 <= (n_s.lane + half_w)
                ):
                    target_l = max(n_s.lane - half_w + 0.5, min(n_s.lane - 0.7, l_lane + 1.5))
                    target_r = min(n_s.lane + half_w - 0.5, max(n_s.lane + 0.7, r_lane - 1.5))
                    if target_r - target_l < 1.2:
                        target_l = max(n_s.lane - half_w + 0.5, n_s.lane - 0.7)
                        target_r = min(n_s.lane + half_w - 0.5, n_s.lane + 0.7)
                    l_pts.append((t_b, map_chart_lane_to_x(target_l, lane_count, geometry), st_s.key[1], st_s))
                    r_pts.append((t_b, map_chart_lane_to_x(target_r, lane_count, geometry), st_s.key[1], st_s))
                    l_lane, r_lane = target_l, target_r
                    continue

                if l_pts and r_pts and l_lane is not None and r_lane is not None:
                    if abs(n_s.lane - l_lane) <= abs(n_s.lane - r_lane):
                        r_floor = _flush(r_pts, r_floor, None)
                        r_lane = None
                    else:
                        l_floor = _flush(l_pts, l_floor, None)
                        l_lane = None

                if l_pts and l_lane is not None:
                    if abs(n_s.lane - l_lane) <= 3.5:
                        l_pts.append((t_b, map_chart_lane_to_x(n_s.lane, lane_count, geometry), st_s.key[1], st_s))
                        l_lane = n_s.lane
                    else:
                        l_floor = _flush(l_pts, l_floor, t_b)
                        l_lane = None
                        l_pts.append((t_b, map_chart_lane_to_x(n_s.lane, lane_count, geometry), st_s.key[1], st_s))
                        l_lane = n_s.lane
                elif r_pts and r_lane is not None:
                    if abs(n_s.lane - r_lane) <= 3.5:
                        r_pts.append((t_b, map_chart_lane_to_x(n_s.lane, lane_count, geometry), st_s.key[1], st_s))
                        r_lane = n_s.lane
                    else:
                        r_floor = _flush(r_pts, r_floor, t_b)
                        r_lane = None
                        r_pts.append((t_b, map_chart_lane_to_x(n_s.lane, lane_count, geometry), st_s.key[1], st_s))
                        r_lane = n_s.lane
                else:
                    l_pts.append((t_b, map_chart_lane_to_x(n_s.lane, lane_count, geometry), st_s.key[1], st_s))
                    l_lane = n_s.lane

            l_floor = _flush(l_pts, l_floor, None)
            r_floor = _flush(r_pts, r_floor, None)
            for st_c, _ in cluster:
                replaced_ids.add(id(st_c))

        if replaced_ids:
            strokes[:] = [s for s in strokes if id(s) not in replaced_ids] + added_strokes
            strokes.sort(key=lambda s: (s.down_t, priority[s.kind], s.up_t, s.key[0]))

    _coalesce_dense_flick_cascades()

    def _rebuild_flick_range(st: _Stroke, new_down: float, new_up: float) -> None:
        moves = [e for e in st.evs if e.kind == TouchActionKind.MOVE]
        if not moves:
            st.evs[0] = replace(st.evs[0], time_ms=new_down)
            st.evs[-1] = replace(st.evs[-1], time_ms=new_up)
            st.down_t = new_down
            st.up_t = new_up
            st.min_up_t = new_down + st.min_dur
            return
        orig_rel = max(0.0, st.up_t - moves[-1].time_ms)
        rel_ms = min(4.0, max(2.0, orig_rel))
        move_end = max(new_down + 18.0, new_up - rel_ms)
        steps = min(len(moves), 3)
        sx, sy = st.evs[0].x, st.evs[0].y
        lx, ly = moves[-1].x, moves[-1].y
        rebuilt = [replace(st.evs[0], time_ms=new_down)]
        span = max(1.0, move_end - new_down)
        for idx in range(1, steps + 1):
            frac = idx / float(steps)
            mx = int(round(sx + (lx - sx) * frac))
            my = int(round(sy + (ly - sy) * frac))
            rebuilt.append(
                TouchEvent(
                    time_ms=new_down + span * frac,
                    kind=TouchActionKind.MOVE,
                    contact=st.key[0],
                    x=mx,
                    y=my,
                    note_id=st.key[1],
                )
            )
        rebuilt.append(replace(st.evs[-1], time_ms=new_up, x=lx, y=ly))
        st.evs[:] = rebuilt
        st.down_t = new_down
        st.up_t = new_up
        st.min_up_t = min(new_up, new_down + st.min_dur)

    def _shrink_stroke(st: _Stroke, target_up: float) -> None:
        if target_up >= st.up_t - 1e-6:
            return
        down_t = st.down_t
        if st.kind == "tap":
            st.evs[-1] = replace(st.evs[-1], time_ms=target_up)
            st.up_t = target_up
            return
        if st.kind == "flick":
            _rebuild_flick_range(st, down_t, target_up)
            return
        if st.has_end_flick and len(st.evs) >= 3:
            # Compress only the end-flick segment after body_end_t, leaving the slide/hold body intact.
            base_y = st.evs[0].y
            body_evs = [e for e in st.evs[:-1] if abs(e.y - base_y) <= 2]
            flick_moves = [e for e in st.evs[:-1] if abs(e.y - base_y) > 2]
            if body_evs and flick_moves:
                anchor = body_evs[-1]
                start_f = max(anchor.time_ms, st.body_end_t)
                if st.kind == "hold" and (target_up - start_f) < 38.0 and (st.body_end_t - anchor.time_ms) >= 80.0:
                    start_f = min(st.body_end_t, max(anchor.time_ms + 56.0, st.body_end_t - 20.0, target_up - 38.0))
                move_end = max(start_f + 18.0, target_up - 3.0)
                steps = min(len(flick_moves), 3)
                sx, sy = anchor.x, anchor.y
                lx, ly = flick_moves[-1].x, flick_moves[-1].y
                rebuilt = list(body_evs)
                span = max(1.0, move_end - start_f)
                for idx in range(1, steps + 1):
                    frac = idx / float(steps)
                    rebuilt.append(
                        TouchEvent(
                            time_ms=start_f + span * frac,
                            kind=TouchActionKind.MOVE,
                            contact=st.key[0],
                            x=int(round(sx + (lx - sx) * frac)),
                            y=int(round(sy + (ly - sy) * frac)),
                            note_id=st.key[1],
                        )
                    )
                rebuilt.append(replace(st.evs[-1], time_ms=target_up, x=lx, y=ly))
                st.evs[:] = rebuilt
                st.up_t = target_up
                return
        # Hold/slide tail trim: drop moves strictly past target_up and preserve last coordinate at target_up.
        last_ev = st.evs[-1]
        kept = [e for e in st.evs[:-1] if e.time_ms <= target_up - 0.5]
        if len(st.evs) >= 3 and (not kept or kept[-1].kind != TouchActionKind.MOVE or kept[-1].time_ms < target_up - 1.0):
            ref = st.evs[-2]
            kept.append(replace(ref, time_ms=target_up))
        kept.append(replace(last_ev, time_ms=target_up))
        st.evs[:] = kept
        st.up_t = target_up

    def _shift_stroke(st: _Stroke, new_down: float, new_dur: float) -> None:
        orig_dur = st.up_t - st.down_t
        if st.kind == "tap" or new_dur >= orig_dur - 1e-3:
            dt = new_down - st.down_t
            st.evs[:] = [replace(e, time_ms=e.time_ms + dt) for e in st.evs]
            st.down_t = new_down
            st.up_t = new_down + orig_dur
            st.min_up_t = new_down + st.min_dur
            return
        new_up = new_down + new_dur
        _rebuild_flick_range(st, new_down, new_up)

    injected_windows: dict[int, list[tuple[float, float]]] = {}

    def _sample_stroke_x(st_evs: list[TouchEvent], t_ms: float) -> float:
        if t_ms <= st_evs[0].time_ms:
            return float(st_evs[0].x)
        base_y = st_evs[0].y
        body = [e for e in st_evs[:-1] if abs(e.y - base_y) <= 2] or st_evs
        if t_ms >= body[-1].time_ms:
            return float(body[-1].x)
        for idx in range(len(body) - 1):
            a, b = body[idx], body[idx + 1]
            if a.time_ms <= t_ms <= b.time_ms:
                span = b.time_ms - a.time_ms
                if span <= 1e-6:
                    return float(b.x)
                frac = (t_ms - a.time_ms) / span
                return float(a.x) + (float(b.x) - float(a.x)) * frac
        return float(body[-1].x)

    def _inject_flick_into_hold(holder: _Stroke, flick_st: _Stroke) -> bool:
        if geometry is None or holder.kind != "hold" or flick_st.kind != "flick":
            return False
        base_t = max(holder.down_t + 2.0, min(flick_st.orig_down_t - 16.0, flick_st.down_t))
        holder_limit = (holder.body_end_t - 2.0) if holder.has_end_flick else (holder.up_t - 2.0)
        if holder.down_t > base_t or holder_limit < base_t + 30.0:
            return False
        end_t = min(holder_limit, base_t + 64.0)
        wins = injected_windows.setdefault(id(holder), [])
        if any(not (w_hi < base_t - 4.0 or w_lo > end_t + 4.0) for w_lo, w_hi in wins):
            return False
        hx_peak = _sample_stroke_x(holder.evs, base_t + 0.4 * (end_t - base_t))
        fnote = note_by_id.get(flick_st.key[1])
        lane_w = geometry.lane_width() * (geometry.lane_count / float(max(1, lane_count)))
        if fnote is not None:
            f_half_px = max(0.35, 0.5 * float(fnote.width) - 0.05) * lane_w
        else:
            f_half_px = 0.5 * lane_w
        if abs(hx_peak - float(flick_st.evs[0].x)) > f_half_px + 2.0:
            return False
        dx_f = float(flick_st.evs[-1].x - flick_st.evs[0].x)
        dy_f = float(flick_st.evs[-1].y - flick_st.evs[0].y)
        mag = hypot(dx_f, dy_f)
        vx, vy = (dx_f / mag, dy_f / mag) if mag > 1e-3 else (0.0, -1.0)
        dist = min(175.0, float(geometry.flick_distance_px))
        base_y = float(holder.evs[0].y)
        flick_x = float(flick_st.evs[0].x)

        def _track_x(t_ms: float) -> float:
            raw_x = _sample_stroke_x(holder.evs, t_ms)
            return max(flick_x - f_half_px, min(flick_x + f_half_px, raw_x))

        def _clamped_pt(cx: float, cy: float) -> tuple[int, int]:
            return (
                int(round(max(0.0, min(float(geometry.screen_width - 1), cx)))),
                int(round(max(0.0, min(float(geometry.screen_height - 1), cy)))),
            )

        ret_x = _sample_stroke_x(holder.evs, end_t)
        span = end_t - base_t
        if span >= 54.0:
            t1 = base_t + span * 0.25
            t2 = base_t + span * 0.55
            t3 = base_t + span * 0.75
            start_x = int(round(_track_x(base_t)))
            mid_x, mid_y = _clamped_pt(_track_x(t1) + vx * dist * 0.55, base_y + vy * dist * 0.55)
            peak1_x, peak_y = _clamped_pt(_track_x(t2) + vx * dist, base_y + vy * dist)
            peak2_x, _ = _clamped_pt(_track_x(t3) + vx * dist, base_y + vy * dist)
            new_moves = [
                TouchEvent(
                    time_ms=base_t,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=start_x,
                    y=int(round(base_y)),
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=t1,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=mid_x,
                    y=mid_y,
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=t2,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=peak1_x,
                    y=peak_y,
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=t3,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=peak2_x,
                    y=peak_y,
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=end_t,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=int(round(ret_x)),
                    y=int(round(base_y)),
                    note_id=holder.key[1],
                ),
            ]
        else:
            t1 = base_t + span * 0.28
            t2 = base_t + span * 0.62
            start_x = int(round(_track_x(base_t)))
            mid_x, mid_y = _clamped_pt(_track_x(t1) + vx * dist * 0.55, base_y + vy * dist * 0.55)
            peak_x, peak_y = _clamped_pt(_track_x(t2) + vx * dist, base_y + vy * dist)
            new_moves = [
                TouchEvent(
                    time_ms=base_t,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=start_x,
                    y=int(round(base_y)),
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=t1,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=mid_x,
                    y=mid_y,
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=t2,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=peak_x,
                    y=peak_y,
                    note_id=holder.key[1],
                ),
                TouchEvent(
                    time_ms=end_t,
                    kind=TouchActionKind.MOVE,
                    contact=holder.key[0],
                    x=int(round(ret_x)),
                    y=int(round(base_y)),
                    note_id=holder.key[1],
                ),
            ]
        kept = [
            holder.evs[0],
            *(
                e for e in holder.evs[1:-1]
                if not (base_t - 0.5 <= e.time_ms <= end_t + 0.5)
            ),
            *new_moves,
            holder.evs[-1],
        ]
        kept.sort(
            key=lambda e: (
                e.time_ms,
                0 if e.kind == TouchActionKind.DOWN else (1 if e.kind == TouchActionKind.MOVE else 2),
            )
        )
        holder.evs[:] = kept
        wins.append((base_t, end_t))
        return True

    # Stage 1: shrink overlapping transient/endflick tails cleanly before any micro-shifting.
    for clear_ms in (5.0, 4.0):
        for i, st in enumerate(strokes):
            same_onset_count = sum(1 for s in strokes if abs(s.down_t - st.down_t) <= 2.0)
            while True:
                active = [
                    prev for prev in strokes[:i]
                    if prev.down_t < st.down_t - 2.0 and prev.up_t > st.down_t - clear_ms
                ]
                if len(active) + same_onset_count <= 2:
                    break
                limit_t = st.down_t - clear_ms
                candidates = [
                    p for p in active
                    if p.min_up_t <= limit_t + 1e-6
                    and (p.up_t - limit_t) <= p.tail_margin + 1e-6
                ]
                if not candidates:
                    break
                victim = min(candidates, key=lambda p: (priority[p.kind], p.up_t))
                _shrink_stroke(victim, min(victim.up_t, limit_t))

    # Stage 2: serialize remaining >=3 transient collisions within bounded [-16ms .. +28ms] slack.
    committed: list[_Stroke] = []
    for st in strokes:
        absorbed = False
        max_late_slack = 30.0 if st.kind == "hold" else 12.0
        gap_ms = 4.0
        used_tier = 0
        while True:
            active = [p for p in committed if p.up_t > st.down_t - gap_ms + 1e-6]
            if len(active) < 2:
                break
            limit_t = st.down_t - gap_ms
            candidates = [
                p for p in active
                if p.min_up_t <= limit_t + 1e-6 and (p.up_t - limit_t) <= p.tail_margin + 1e-6
            ]
            if candidates:
                victim = min(candidates, key=lambda p: (priority[p.kind], p.up_t))
                _shrink_stroke(victim, min(victim.up_t, limit_t))
                continue

            shrunk_any = False
            for p in active:
                if (
                    p.down_t < st.down_t - 2.0
                    and (
                        p.kind != "hold"
                        or (p.has_end_flick and p.min_up_t <= st.orig_down_t + max_late_slack - gap_ms + 1e-6)
                    )
                    and p.up_t > p.min_up_t + 1e-6
                ):
                    _shrink_stroke(p, p.min_up_t)
                    shrunk_any = True
            if shrunk_any:
                continue

            # If all blockers are continuous holds covering this flick horizontally and Tier 1-4 exhausted, inject swipe in-place.
            if used_tier >= 4 and all(p.kind == "hold" for p in active) and st.kind == "flick":
                if any(_inject_flick_into_hold(p, st) for p in active):
                    absorbed = True
                    break

            pulled = False
            for p in sorted(active, key=lambda x: (priority[x.kind], -x.down_t)):
                if p.kind == "hold":
                    continue
                min_early = max(0.0, p.orig_down_t - (32.0 if p.kind == "flick" and used_tier >= 2 else 16.0))
                desired = min(p.down_t, limit_t - p.min_dur)
                blocking_ups = [
                    q.up_t + gap_ms for q in committed
                    if q is not p and q.down_t < p.down_t and q.up_t > min_early - gap_ms and q.up_t < p.down_t
                ]
                earliest_clear = max(blocking_ups) if blocking_ups else min_early
                for target_early_down in (max(min_early, desired), max(min_early, earliest_clear), min_early):
                    if p.down_t <= target_early_down + 2.0:
                        continue
                    early_active = sum(
                        1 for q in committed
                        if q is not p and q.down_t < target_early_down + p.min_dur + gap_ms - 1e-6 and q.up_t > target_early_down - gap_ms + 1e-6
                    )
                    if early_active < 2:
                        _shift_stroke(p, target_early_down, p.min_dur)
                        pulled = True
                        break
                if pulled:
                    break
            if pulled:
                continue

            if st.kind == "hold":
                release_base = min(p.up_t for p in active)
                next_free = release_base + gap_ms
                if (
                    next_free > st.down_t + 1e-6
                    and (next_free - st.orig_down_t) <= max_late_slack
                    and (st.up_t - next_free) >= 40.0
                ):
                    nx = int(round(_sample_stroke_x(st.evs, next_free)))
                    head = replace(st.evs[0], time_ms=next_free, x=nx)
                    tail_evs = [e for e in st.evs[1:-1] if e.time_ms > next_free + 0.5]
                    st.evs[:] = [head, *tail_evs, st.evs[-1]]
                    st.down_t = next_free
                    st.min_up_t = max(st.min_up_t, min(st.up_t, next_free + 22.0))
                    continue
                # Try shrinking any blocking transient (e.g. flick 40->36ms) before giving up on hold trim.
                if used_tier < 2:
                    used_tier = 2
                    for p in active:
                        if p.kind == "flick" and p.min_dur > 36.0:
                            p.min_dur = 36.0
                            p.min_up_t = min(p.up_t, p.down_t + 36.0)
                            if p.up_t > p.min_up_t + 1e-6:
                                _shrink_stroke(p, p.min_up_t)
                    if any(p.up_t <= limit_t + 1e-6 for p in active) or any(
                        p.kind != "hold" and p.down_t > p.orig_down_t - 16.0 for p in active
                    ):
                        continue
                break

            release_base = min(p.up_t for p in active)
            next_free = release_base + gap_ms
            if next_free > st.down_t + 1e-6 and (next_free - st.orig_down_t) <= max_late_slack:
                _shift_stroke(st, next_free, max(st.min_dur, st.up_t - st.down_t))
                continue

            def _shrink_and_recompact(flick_min: float, end_flick_min: float | None, lookback_ms: float) -> bool:
                changed = False
                for q in committed:
                    if q.up_t >= st.orig_down_t - lookback_ms:
                        if q.kind == "flick" and q.min_dur > flick_min:
                            q.min_dur = flick_min
                            q.min_up_t = min(q.up_t, q.down_t + flick_min)
                            if q.up_t > q.min_up_t + 1e-6:
                                _shrink_stroke(q, q.min_up_t)
                            changed = True
                        elif (
                            end_flick_min is not None
                            and q.has_end_flick
                            and q.body_end_t + end_flick_min <= st.orig_down_t + max_late_slack - gap_ms + 1e-6
                            and q.min_up_t > q.body_end_t + end_flick_min + 1e-6
                        ):
                            q.min_up_t = min(q.up_t, max(q.down_t + end_flick_min, q.body_end_t + end_flick_min))
                            q.tail_margin = max(q.tail_margin, max(0.0, q.up_t - q.min_up_t))
                            if q.up_t > q.min_up_t + 1e-6:
                                _shrink_stroke(q, q.min_up_t)
                            changed = True
                        elif (
                            end_flick_min is not None
                            and q.kind == "hold"
                            and q.tail_margin > 0.0
                            and q.min_up_t <= st.orig_down_t + max_late_slack - gap_ms + 1e-6
                            and q.up_t > q.min_up_t + 1e-6
                        ):
                            _shrink_stroke(q, q.min_up_t)
                            changed = True
                for q in sorted(committed, key=lambda item: (item.down_t, item.up_t)):
                    if q.up_t < st.orig_down_t - lookback_ms or q.kind == "hold":
                        continue
                    min_early = max(0.0, q.orig_down_t - (32.0 if q.kind == "flick" and flick_min <= 34.5 else 16.0))
                    if q.down_t <= min_early + 1.0:
                        continue
                    q_dur = q.up_t - q.down_t
                    cands = [min_early] + [
                        r.up_t + gap_ms
                        for r in committed
                        if r is not q and min_early < r.up_t + gap_ms < q.down_t - 1.0
                    ]
                    for cand_t in sorted(set(cands)):
                        if cand_t >= q.down_t - 1.0:
                            break
                        check_ts = [cand_t, cand_t + q_dur] + [
                            r.down_t
                            for r in committed
                            if r is not q and cand_t < r.down_t < cand_t + q_dur + gap_ms - 1e-6
                        ]
                        if all(
                            sum(
                                1
                                for r in committed
                                if r is not q
                                and r.down_t < tc + gap_ms - 1e-6
                                and r.up_t > tc - gap_ms + 1e-6
                            ) < 2
                            for tc in check_ts
                        ):
                            _shift_stroke(q, cand_t, q_dur)
                            changed = True
                            break
                if st.kind == "flick" and st.min_dur > flick_min:
                    st.min_dur = flick_min
                    st.min_up_t = min(st.up_t, st.down_t + flick_min)
                    changed = True
                return changed

            # Tier 1 fallback: prefer >=38ms flick / +28ms slack before tightening taps or shrinking flicks further.
            if used_tier < 1:
                used_tier = 1
                max_late_slack = 28.0
                if _shrink_and_recompact(38.0, 26.0, 90.0) or next_free - st.orig_down_t <= max_late_slack:
                    continue

            # Tier 2 fallback: compact taps slightly to 16ms while keeping flicks >=36ms.
            if used_tier < 2:
                used_tier = 2
                max_late_slack = 32.0
                for q in committed:
                    if q.kind == "tap" and q.min_dur > 16.0:
                        q.min_dur = 16.0
                        q.min_up_t = min(q.up_t, q.down_t + 16.0)
                if st.kind == "tap" and st.min_dur > 16.0:
                    st.min_dur = 16.0
                    st.min_up_t = min(st.up_t, st.down_t + 16.0)
                if _shrink_and_recompact(36.0, 24.0, 90.0) or next_free - st.orig_down_t <= max_late_slack:
                    continue

            # Tier 3 fallback: permit tighter 2.0ms UP->DOWN clearance only when 4.0ms + Tier 2 still overflows slack.
            if used_tier < 3 and gap_ms > 2.0:
                used_tier = 3
                gap_ms = 2.0
                continue

            # Tier 4 fallback: keep flick >=34ms with +44ms slack before true 25ms double-chord cascade fallback.
            if used_tier < 4:
                used_tier = 4
                max_late_slack = 44.0
                if _shrink_and_recompact(34.0, 22.0, 90.0) or next_free - st.orig_down_t <= max_late_slack:
                    continue

            # Tier 5 last resort for extreme 25ms double-chord cascades: preserve <=2 active fingers via 28ms.
            if used_tier < 5:
                used_tier = 5
                max_late_slack = 44.0
                if _shrink_and_recompact(28.0, None, 90.0) or next_free - st.orig_down_t <= max_late_slack:
                    continue
            if st.kind == "flick" and any(_inject_flick_into_hold(p, st) for p in active):
                absorbed = True
                break
            break
        if not absorbed:
            committed.append(st)

    # Re-assign clean non-colliding contact indices for strokes whose timestamps moved.
    allocator = FingerSlotAllocator(max_contacts=max_contacts, reentry_cooldown_ms=35.0)
    committed.sort(key=lambda s: (s.down_t, priority[s.kind], s.up_t))
    for st in committed:
        new_contact = allocator.allocate(st.down_t, st.up_t)
        if new_contact != st.key[0]:
            st.evs[:] = [replace(ev, contact=new_contact) for ev in st.evs]
            st.key = (new_contact, st.key[1])

    events[:] = [ev for st in committed for ev in st.evs]
    events.sort(
        key=lambda e: (
            e.time_ms,
            e.contact,
            0 if e.kind == TouchActionKind.DOWN else (1 if e.kind == TouchActionKind.MOVE else 2),
        )
    )
