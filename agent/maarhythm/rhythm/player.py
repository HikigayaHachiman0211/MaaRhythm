"""Precision real-time playback schedulers for TouchEvents and KeyEvents."""

from __future__ import annotations

import ctypes
import gc
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import groupby
from math import isfinite
from typing import TypeVar

from maarhythm.config.models import (
    HumanizationConfig,
    KeyActionKind,
    KeyboardMapping,
    LaneGeometry,
    TouchActionKind,
)
from maarhythm.config.serialization import JsonModelMixin
from maarhythm.rhythm.ir import NormalizedChart
from maarhythm.rhythm.keyboard_scheduler import (
    KeyEvent,
    KeyboardBackend,
    compile_key_events,
)
from maarhythm.rhythm.touch_scheduler import FlickProfile, TouchBackend, TouchEvent, compile_touch_events

_EventT = TypeVar("_EventT", TouchEvent, KeyEvent)


@dataclass
class PlaybackResult(JsonModelMixin):
    """Execution summary of a chart auto-play run."""

    dispatched_events: int
    completed: bool
    aborted: bool = False
    error: str = ""


@dataclass(frozen=True)
class PlaybackEventTiming:
    """Host scheduling times and observed job completion for one input event."""

    note_id: str
    kind: str
    target_ms: float
    posted_ms: float | None
    ack_ms: float | None
    error: str = ""


@contextmanager
def high_res_windows_timer() -> Iterator[None]:
    """Request high-resolution Windows scheduling and opt out of EcoQoS timer coalescing."""
    enabled = False
    nt_enabled = False
    prev_prio = 0
    prev_thread_prio = 0
    proc = thread = k32 = nt = None
    linux_libc = None
    prev_timer_slack = 0
    prev_affinity: set[int] | None = None
    if sys.platform.startswith("linux"):
        try:
            os.nice(-10)
        except OSError:
            pass
        if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
            try:
                allowed = set(os.sched_getaffinity(0))
                fast_cores = {c for c in allowed if c >= 4}
                if len(fast_cores) >= 2 and fast_cores != allowed:
                    os.sched_setaffinity(0, fast_cores)
                    prev_affinity = allowed
            except OSError:
                prev_affinity = None
        try:
            linux_libc = ctypes.CDLL(None)
            linux_libc.prctl.argtypes = [
                ctypes.c_int,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
            ]
            linux_libc.prctl.restype = ctypes.c_int
            slack = int(linux_libc.prctl(30, 0, 0, 0, 0))  # PR_GET_TIMERSLACK
            if slack > 1 and linux_libc.prctl(29, 1, 0, 0, 0) == 0:  # PR_SET_TIMERSLACK
                prev_timer_slack = slack
        except (OSError, AttributeError):
            prev_timer_slack = 0
    if sys.platform == "win32":
        from ctypes import wintypes

        try:
            enabled = ctypes.windll.winmm.timeBeginPeriod(1) == 0
        except OSError:
            enabled = False
        try:
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.GetCurrentThread.restype = wintypes.HANDLE
            k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
            k32.GetPriorityClass.restype = wintypes.DWORD
            k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.SetPriorityClass.restype = wintypes.BOOL
            k32.GetThreadPriority.argtypes = [wintypes.HANDLE]
            k32.GetThreadPriority.restype = ctypes.c_int
            k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
            k32.SetThreadPriority.restype = wintypes.BOOL
            k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            k32.SetProcessInformation.restype = wintypes.BOOL
            proc = k32.GetCurrentProcess()
            thread = k32.GetCurrentThread()
            prev_prio = int(k32.GetPriorityClass(proc))
            prev_thread_prio = int(k32.GetThreadPriority(thread))
            k32.SetPriorityClass(proc, 0x00000080)  # HIGH_PRIORITY_CLASS
            k32.SetThreadPriority(thread, 2)  # THREAD_PRIORITY_HIGHEST

            class _ProcessPowerThrottlingState(ctypes.Structure):
                _fields_ = [
                    ("Version", wintypes.ULONG),
                    ("ControlMask", wintypes.ULONG),
                    ("StateMask", wintypes.ULONG),
                ]

            ppt = _ProcessPowerThrottlingState(1, 0x1 | 0x4, 0)
            k32.SetProcessInformation(proc, 4, ctypes.byref(ppt), ctypes.sizeof(ppt))
        except OSError:
            prev_prio = 0
        try:
            nt = ctypes.windll.ntdll
            cur = ctypes.c_ulong()
            nt_enabled = nt.NtSetTimerResolution(5000, 1, ctypes.byref(cur)) == 0
        except (OSError, AttributeError):
            nt_enabled = False
    try:
        yield
    finally:
        if prev_affinity is not None and hasattr(os, "sched_setaffinity"):
            try:
                os.sched_setaffinity(0, prev_affinity)
            except OSError:
                pass
        if prev_timer_slack > 0 and linux_libc is not None:
            try:
                linux_libc.prctl(29, prev_timer_slack, 0, 0, 0)
            except OSError:
                pass
        if sys.platform == "win32" and k32 is not None and proc is not None:
            try:
                if prev_prio:
                    k32.SetPriorityClass(proc, prev_prio)
                if thread is not None and prev_thread_prio != 0x7FFFFFFF:
                    k32.SetThreadPriority(thread, prev_thread_prio)
            except OSError:
                pass
        if nt_enabled and nt is not None:
            try:
                cur = ctypes.c_ulong()
                nt.NtSetTimerResolution(5000, 0, ctypes.byref(cur))
            except OSError:
                pass
        if enabled:
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except OSError:
                pass


def _wait_until(
    target_ms: float,
    clock_ms: Callable[[], float],
    sleep_fn: Callable[[float], None],
    stop_event: threading.Event | None,
) -> None:
    real_sleep = sleep_fn is time.sleep
    is_posix_sleep = real_sleep and sys.platform != "win32"
    coarse_threshold = (22.0 if is_posix_sleep else 20.0) if real_sleep else 5.0
    coarse_cushion = (15.0 if is_posix_sleep else 18.0) if real_sleep else 2.0
    spin_window = (3.0 if is_posix_sleep else 4.0) if real_sleep else 2.0
    sleep_chunk_s = 0.012 if is_posix_sleep else 0.05
    checked_stop = False
    while True:
        remaining_ms = target_ms - clock_ms()
        if remaining_ms <= 0.0:
            return
        # Never fire blocking Tasker.stopping IPC checks inside the tight final spin window.
        if not checked_stop or remaining_ms > spin_window:
            checked_stop = True
            if stop_event is not None and stop_event.is_set():
                return
        if remaining_ms > coarse_threshold:
            delay_s = (remaining_ms - coarse_cushion) / 1000.0
            sleep_fn(min(sleep_chunk_s, delay_s) if (stop_event is not None or is_posix_sleep) else delay_s)
        elif remaining_ms > spin_window:
            sleep_fn(0.001)
        else:
            if clock_ms() >= target_ms:
                return
            if not real_sleep:
                sleep_fn(remaining_ms / 1000.0)
                return


def _execute_timed_events(
    events: Sequence[_EventT],
    dispatch_fn: Callable[[_EventT], Callable[[], None] | None],
    release_all_fn: Callable[[], None],
    clock_ms: Callable[[], float],
    sleep_fn: Callable[[float], None],
    song_start_ms: float | None,
    stop_event: threading.Event | None,
    timing_callback: Callable[[PlaybackEventTiming], None] | None,
    max_lateness_ms: float | None,
    dynamic_offset_fn: Callable[[], float] | None = None,
    sync_fn: Callable[[], None] | None = None,
    timed_dispatch_fn: Callable[[_EventT, float, float], Callable[[], None] | None] | None = None,
    lead_ms: float = 0.0,
) -> PlaybackResult:
    base_ms = clock_ms() if song_start_ms is None else song_start_ms
    dispatched = 0
    last_target_ms = float("-inf")
    lead = max(0.0, float(lead_ms)) if timed_dispatch_fn is not None else 0.0
    # Pause cyclic GC during real-time playback to avoid 40-115ms pauses on mobile runtimes.
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
        gc.disable()
    try:
        if max_lateness_ms is not None and (not isfinite(max_lateness_ms) or max_lateness_ms < 0.0):
            raise ValueError("max_lateness_ms must be finite and nonnegative")
        for time_ms, group in groupby(events, key=lambda event: event.time_ms):
            dyn_ms = float(dynamic_offset_fn()) if dynamic_offset_fn is not None else 0.0
            target_ms = max(last_target_ms, base_ms + time_ms + dyn_ms)
            last_target_ms = target_ms
            _wait_until(target_ms - lead, clock_ms, sleep_fn, stop_event)
            if stop_event is not None and stop_event.is_set():
                return PlaybackResult(
                    dispatched_events=dispatched,
                    completed=False,
                    aborted=True,
                    error="Stopped by stop_event",
                )

            pending: list[tuple[_EventT, float | None, Callable[[], None] | None]] = []
            first_error: Exception | None = None
            failed_post: PlaybackEventTiming | None = None
            for ev in group:
                now_post = (
                    clock_ms()
                    if (timed_dispatch_fn is not None or timing_callback is not None or max_lateness_ms is not None)
                    else None
                )
                posted_ms = now_post if (timing_callback is not None or max_lateness_ms is not None) else None
                try:
                    if max_lateness_ms is not None and posted_ms is not None:
                        late_ms = posted_ms - target_ms
                        if late_ms > max_lateness_ms:
                            posted_ms = None
                            raise RuntimeError(f"Event {ev.note_id!r} is {late_ms:.1f} ms late")
                    acknowledge = (
                        timed_dispatch_fn(ev, target_ms, float(now_post))
                        if timed_dispatch_fn is not None and now_post is not None
                        else dispatch_fn(ev)
                    )
                    dispatched += 1
                    pending.append((ev, posted_ms, acknowledge))
                except Exception as exc:
                    first_error = exc
                    failed_post = PlaybackEventTiming(ev.note_id, ev.kind.value, target_ms, posted_ms, None, str(exc))
                    break

            # Post the chord first and drain each acknowledgment before any cleanup.
            timings: list[PlaybackEventTiming] = []
            for ev, posted_ms, acknowledge in pending:
                error = ""
                if acknowledge is not None:
                    try:
                        acknowledge()
                    except Exception as exc:
                        first_error = first_error or exc
                        error = str(exc)
                if acknowledge is not None or timing_callback is not None:
                    ack_ms = clock_ms() if acknowledge is not None else None
                    timings.append(PlaybackEventTiming(ev.note_id, ev.kind.value, target_ms, posted_ms, ack_ms, error))

            if timing_callback is not None:
                for timing in timings:
                    timing_callback(timing)
                if failed_post is not None:
                    timing_callback(failed_post)
            if first_error is not None:
                raise first_error

        if sync_fn is not None:
            sync_fn()
        return PlaybackResult(dispatched_events=dispatched, completed=True)
    except Exception as exc:
        return PlaybackResult(
            dispatched_events=dispatched,
            completed=False,
            aborted=True,
            error=str(exc),
        )
    finally:
        try:
            release_all_fn()
        finally:
            if gc_was_enabled:
                gc.enable()


class RhythmAutoPlayer:
    """Dispatches compiled TouchEvents over a TouchBackend with spin-wait precision."""

    def __init__(
        self,
        backend: TouchBackend,
        clock_ms: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.backend = backend
        self.clock_ms = clock_ms or (lambda: time.perf_counter() * 1000.0)
        self.sleep_fn = sleep_fn or time.sleep

    def play_chart(
        self,
        chart: NormalizedChart,
        geometry: LaneGeometry,
        offset_ms: float = 0.0,
        humanization: HumanizationConfig | None = None,
        song_start_ms: float | None = None,
        stop_event: threading.Event | None = None,
        *,
        timing_callback: Callable[[PlaybackEventTiming], None] | None = None,
        max_lateness_ms: float | None = None,
        flick_profile: FlickProfile | None = None,
        dynamic_offset_fn: Callable[[], float] | None = None,
        precompiled_events: list[TouchEvent] | None = None,
        min_slide_move_interval_ms: float = 10.0,
        tap_duration_ms: float = 28.0,
        hold_release_clear_ms: float = 0.0,
        enforce_two_finger_budget: bool = True,
    ) -> PlaybackResult:
        """Compile and dispatch chart events, guaranteeing release_all() in finally."""
        events = (
            list(precompiled_events)
            if precompiled_events is not None
            else compile_touch_events(
                chart=chart,
                geometry=geometry,
                offset_ms=offset_ms,
                humanization=humanization,
                flick_profile=flick_profile,
                min_slide_move_interval_ms=min_slide_move_interval_ms,
                tap_duration_ms=tap_duration_ms,
                hold_release_clear_ms=hold_release_clear_ms,
                enforce_two_finger_budget=enforce_two_finger_budget,
            )
        )
        return self.play_events(
            events=events,
            song_start_ms=song_start_ms,
            stop_event=stop_event,
            timing_callback=timing_callback,
            max_lateness_ms=max_lateness_ms,
            dynamic_offset_fn=dynamic_offset_fn,
        )

    def play_events(
        self,
        events: list[TouchEvent],
        song_start_ms: float | None = None,
        stop_event: threading.Event | None = None,
        *,
        timing_callback: Callable[[PlaybackEventTiming], None] | None = None,
        max_lateness_ms: float | None = None,
        dynamic_offset_fn: Callable[[], float] | None = None,
    ) -> PlaybackResult:
        """Execute pre-compiled TouchEvents aligned to song_start_ms."""

        def _dispatch(ev: TouchEvent) -> None:
            if ev.kind == TouchActionKind.DOWN:
                self.backend.touch_down(ev.contact, ev.x, ev.y, ev.pressure)
            elif ev.kind == TouchActionKind.MOVE:
                self.backend.touch_move(ev.contact, ev.x, ev.y, ev.pressure)
            else:
                self.backend.touch_up(ev.contact)

        return _execute_timed_events(
            events=events,
            dispatch_fn=getattr(self.backend, "post_event", None) or _dispatch,
            release_all_fn=self.backend.release_all,
            clock_ms=self.clock_ms,
            sleep_fn=self.sleep_fn,
            song_start_ms=song_start_ms,
            stop_event=stop_event,
            timing_callback=timing_callback,
            max_lateness_ms=max_lateness_ms,
            dynamic_offset_fn=dynamic_offset_fn,
            sync_fn=getattr(self.backend, "sync", None),
            timed_dispatch_fn=getattr(self.backend, "post_timed_event", None),
            lead_ms=float(getattr(self.backend, "lead_ms", 0.0) or 0.0),
        )


class KeyboardAutoPlayer:
    """Dispatches compiled KeyEvents over a KeyboardBackend with spin-wait precision."""

    def __init__(
        self,
        backend: KeyboardBackend,
        clock_ms: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.backend = backend
        self.clock_ms = clock_ms or (lambda: time.perf_counter() * 1000.0)
        self.sleep_fn = sleep_fn or time.sleep

    def play_chart(
        self,
        chart: NormalizedChart,
        mapping: KeyboardMapping,
        offset_ms: float = 0.0,
        humanization: HumanizationConfig | None = None,
        song_start_ms: float | None = None,
        stop_event: threading.Event | None = None,
        *,
        timing_callback: Callable[[PlaybackEventTiming], None] | None = None,
        max_lateness_ms: float | None = None,
        require_distinct_flicks: bool = False,
        dynamic_offset_fn: Callable[[], float] | None = None,
    ) -> PlaybackResult:
        """Compile and dispatch chart KeyEvents, guaranteeing release_all() in finally."""
        events = compile_key_events(
            chart=chart,
            mapping=mapping,
            offset_ms=offset_ms,
            humanization=humanization,
            require_distinct_flicks=require_distinct_flicks,
        )
        return self.play_events(
            events=events,
            song_start_ms=song_start_ms,
            stop_event=stop_event,
            timing_callback=timing_callback,
            max_lateness_ms=max_lateness_ms,
            dynamic_offset_fn=dynamic_offset_fn,
        )

    def play_events(
        self,
        events: list[KeyEvent],
        song_start_ms: float | None = None,
        stop_event: threading.Event | None = None,
        *,
        timing_callback: Callable[[PlaybackEventTiming], None] | None = None,
        max_lateness_ms: float | None = None,
        dynamic_offset_fn: Callable[[], float] | None = None,
    ) -> PlaybackResult:
        """Execute pre-compiled KeyEvents aligned to song_start_ms."""

        def _dispatch(ev: KeyEvent) -> None:
            if ev.kind == KeyActionKind.DOWN:
                self.backend.key_down(ev.keycode)
            else:
                self.backend.key_up(ev.keycode)

        return _execute_timed_events(
            events=events,
            dispatch_fn=getattr(self.backend, "post_event", None) or _dispatch,
            release_all_fn=self.backend.release_all,
            clock_ms=self.clock_ms,
            sleep_fn=self.sleep_fn,
            song_start_ms=song_start_ms,
            stop_event=stop_event,
            timing_callback=timing_callback,
            max_lateness_ms=max_lateness_ms,
            dynamic_offset_fn=dynamic_offset_fn,
            sync_fn=getattr(self.backend, "sync", None),
            timed_dispatch_fn=getattr(self.backend, "post_timed_event", None),
            lead_ms=float(getattr(self.backend, "lead_ms", 0.0) or 0.0),
        )
