from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from maarhythm.config.models import GameId
from maarhythm.rhythm.chart_sync import align_chart_opening
from maarhythm.rhythm.fast_capture import FramePacket
from maarhythm.rhythm.ir import NormalizedChart, NormalizedNote, NoteType
from maarhythm.rhythm.vision_player import DetectedNoteSegment, VisionNoteKind


class _RecordedCapture:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.now = 0.0

    def wait_for_frame(self, *, timeout_s, after_seq):
        item = next(self.frames, None)
        self.now = item[1].capture_ts_ms if item else self.now + timeout_s * 1000
        return item


def _replay(monkeypatch, *, second_lane=8.0, second_note_ms=620.0, offset_ms=0.0,
            scroll_rate=0.00525, first_state="active", opening_samples=None, settle=False):
    from maarhythm.rhythm import chart_sync

    chart = NormalizedChart(GameId.HOLODORI, "fixture", "expert", 12, [
        NormalizedNote("first", NoteType.TAP, 500, 2),
        NormalizedNote("second", NoteType.TAP, second_note_ms, second_lane),
    ])
    base = DetectedNoteSegment(20, 22, 50, 0, 0, 0, 0, 0.16, VisionNoteKind.TAP, 1)
    frames = []
    bars = {}
    samples = opening_samples or [(1330, 0), (1350, 8), (1370, 0), (1390, 4)]
    for seq, (host_ms, phase_error) in enumerate(samples, 1):
        image = np.zeros((220, 490, 3), dtype=np.uint8)
        bars[id(image)] = [
            replace(base, u_center=(lane + 0.5) / 12, s_val=(host_ms - hit - (phase_error if settle else 0)) * scroll_rate)
            for lane, hit in [(2, 1500), (8, 1620)]
        ]
        frames.append((seq, FramePacket(image, host_ms + (0 if settle else phase_error), 2772, 1240, host_ms + 400000)))
    first_frame = frames[0][1].bgr
    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, _: first_state if frame is first_frame else "active")
    monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (bars[id(frame)], []))
    capture = _RecordedCapture(frames)
    options = {"settle_opening": True} if settle else {}
    return align_chart_opening(capture, chart, timeout_ms=2500, input_offset_ms=offset_ms,
                               clock_ms=lambda: capture.now, **options)


def test_opening_recovers_host_timeline_and_keeps_device_offset_separate(monkeypatch):
    sync = _replay(monkeypatch, offset_ms=8)
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(1000, abs=0.1)
    assert (sync.controller_width, sync.controller_height) == (1610, 720)
    assert _replay(monkeypatch, offset_ms=-140) is None


def test_slow_holodori_opening_can_lock(monkeypatch):
    sync = _replay(monkeypatch, scroll_rate=0.0013)
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(1000, abs=0.1)


def test_start_dialog_cannot_abort_opening_sync(monkeypatch):
    assert _replay(monkeypatch, first_state="no_life") is not None


def test_settled_opening_waits_out_biased_initial_bars(monkeypatch):
    samples = [(t, 25 if t < 1160 else 0) for t in range(1100, 1350, 20)]
    sync = _replay(monkeypatch, scroll_rate=0.0013, opening_samples=samples, settle=True)
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(1000, abs=5)


@pytest.mark.parametrize("options", [{"second_lane": 3}, {"second_note_ms": 790}])
def test_wrong_opening_cannot_lock(monkeypatch, options):
    assert _replay(monkeypatch, **options) is None


def test_cancel_during_frame_wait_does_not_wait_for_full_sync_timeout():
    chart = NormalizedChart(GameId.HOLODORI, "fixture", "expert", 12, [
        NormalizedNote("first", NoteType.TAP, 500, 2),
        NormalizedNote("second", NoteType.TAP, 620, 8),
    ])
    capture = _RecordedCapture([])
    assert align_chart_opening(capture, chart, timeout_ms=45000, input_offset_ms=0,
                               clock_ms=lambda: capture.now, should_stop=lambda: capture.now >= 100) is None
    assert capture.now == pytest.approx(100)


def test_shifted_anchor_recovers_after_missed_first_note_without_trill_shift(monkeypatch):
    from maarhythm.rhythm import chart_sync

    chart = NormalizedChart(GameId.HOLODORI, "m0304_like", "expert", 12, [
        NormalizedNote("n0", NoteType.TAP, 1297.0, 1.0, width=3.0),
        NormalizedNote("n1", NoteType.TAP, 1621.0, 8.0, width=5.0),
        NormalizedNote("n2", NoteType.TAP, 2108.0, 4.0, width=3.0),
        NormalizedNote("n3", NoteType.TAP, 2270.0, 9.0, width=5.0),
    ])
    true_t0 = 8000.0
    rate = 0.00260
    base = DetectedNoteSegment(20, 22, 50, 0, 0, 0, 0, 0.25, VisionNoteKind.TAP, 1)
    frames = []
    bars = {}
    # Start capturing only after n0 passed (fms >= 9800 -> t_chart >= 1800ms), while n1, n2, n3 are visible.
    for seq, fms in enumerate(range(9800, 10220, 28), 1):
        img = np.zeros((220, 490, 3), dtype=np.uint8)
        vis = []
        for n in chart.notes:
            s = rate * (fms - (true_t0 + n.start_ms))
            if -1.60 <= s <= -0.08:
                vis.append(replace(base, u_center=(n.lane + 0.5) / 12.0, s_val=s))
        bars[id(img)] = vis
        frames.append((seq, FramePacket(img, float(fms), 1600, 720, float(fms) + 400000.0)))
    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, _: "active")
    monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (bars[id(frame)], []))
    cap = _RecordedCapture(frames)
    sync = align_chart_opening(
        cap, chart, timeout_ms=20000.0, input_offset_ms=-61.0, clock_ms=lambda: cap.now, settle_opening=True
    )
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(true_t0, abs=3.0)

    # Shifted anchor must NOT bypass insufficient headroom on a periodic trill!
    trill = NormalizedChart(GameId.HOLODORI, "trill", "expert", 12, [
        NormalizedNote("t0", NoteType.TAP, 500.0, 2.0),
        NormalizedNote("t1", NoteType.TAP, 620.0, 8.0),
        NormalizedNote("t2", NoteType.TAP, 740.0, 2.0),
        NormalizedNote("t3", NoteType.TAP, 860.0, 8.0),
    ])
    t_frames = []
    t_bars = {}
    for seq, fms in enumerate(range(1250, 1460, 28), 1):
        img = np.zeros((220, 490, 3), dtype=np.uint8)
        t_bars[id(img)] = [
            replace(base, u_center=(lane + 0.5) / 12.0, s_val=0.00525 * (fms - hit))
            for lane, hit in [(2.0, 1500.0), (8.0, 1620.0)]
        ]
        t_frames.append((seq, FramePacket(img, float(fms), 1600, 720, float(fms) + 400000.0)))
    monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (t_bars[id(frame)], []))
    t_cap = _RecordedCapture(t_frames)
    assert align_chart_opening(
        t_cap, trill, timeout_ms=2500.0, input_offset_ms=-140.0, clock_ms=lambda: t_cap.now, settle_opening=True
    ) is None


def test_align_chart_opening_aborts_early_on_modal_and_inactive_timeout(monkeypatch) -> None:
    import maarhythm.rhythm.chart_sync as chart_sync

    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, spec: "no_life")
    chart = NormalizedChart(GameId.HOLODORI, "modal", "expert", 6, [NormalizedNote("n0", NoteType.TAP, 500.0, 2.0)])
    frames = [
        (seq, FramePacket(np.zeros((220, 490, 3), dtype=np.uint8), float(seq * 50), 1600, 720, 0.0))
        for seq in range(1, 20)
    ]
    cap_modal = _RecordedCapture(frames)
    assert (
        align_chart_opening(
            cap_modal,
            chart,
            timeout_ms=5000.0,
            input_offset_ms=-61.0,
            clock_ms=lambda: cap_modal.now,
            abort_states=("no_life",),
        )
        is None
    )
    assert cap_modal.now < 300.0

    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, spec: "inactive")
    cap_idle = _RecordedCapture(frames)
    assert (
        align_chart_opening(
            cap_idle,
            chart,
            timeout_ms=5000.0,
            input_offset_ms=-61.0,
            clock_ms=lambda: cap_idle.now,
            inactive_timeout_ms=250.0,
        )
        is None
    )
    assert 250.0 <= cap_idle.now < 500.0


def test_shifted_anchor_rejected_when_require_opening_headroom_enabled(monkeypatch):
    from maarhythm.rhythm import chart_sync

    chart = NormalizedChart(GameId.HOLODORI, "m0349_like", "expert", 12, [
        NormalizedNote("n0", NoteType.TAP, 1200.0, 2.0, width=3.0),
        NormalizedNote("n1", NoteType.TAP, 1700.0, 8.0, width=3.0),
        NormalizedNote("n2", NoteType.TAP, 1950.0, 4.0, width=3.0),
        NormalizedNote("n3", NoteType.TAP, 2200.0, 9.0, width=3.0),
    ])
    true_t0 = 8000.0
    rate = 0.00260
    base = DetectedNoteSegment(20, 22, 50, 0, 0, 0, 0, 0.25, VisionNoteKind.TAP, 1)
    frames = []
    bars = {}
    # fms starts after n0 passed its judgment line (t_chart >= 1220ms -> event at 1139ms is >80ms late),
    # while n1..n3 remain cleanly on highway so non-strict mode recovers n1.
    for seq, fms in enumerate(range(9220, 9600, 28), 1):
        img = np.zeros((220, 490, 3), dtype=np.uint8)
        vis = []
        for n in chart.notes[1:]:
            s = rate * (fms - (true_t0 + n.start_ms))
            if -1.58 <= s <= -0.05:
                vis.append(replace(base, u_center=(n.lane + 0.5) / 12.0, s_val=s))
        bars[id(img)] = vis
        frames.append((seq, FramePacket(img, float(fms), 1600, 720, float(fms) + 400000.0)))
    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, _: "active")
    monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (bars[id(frame)], []))

    cap_allow = _RecordedCapture(frames)
    assert align_chart_opening(
        cap_allow,
        chart,
        timeout_ms=20000.0,
        input_offset_ms=-61.0,
        clock_ms=lambda: cap_allow.now,
        settle_opening=True,
        require_opening_headroom=False,
    ) is not None

    cap_strict = _RecordedCapture(frames)
    assert align_chart_opening(
        cap_strict,
        chart,
        timeout_ms=20000.0,
        input_offset_ms=-61.0,
        clock_ms=lambda: cap_strict.now,
        settle_opening=True,
        require_opening_headroom=True,
    ) is None


def test_single_note_sync_rejects_high_spread_long_span_fit(monkeypatch):
    from maarhythm.rhythm import chart_sync

    chart = NormalizedChart(GameId.HOLODORI, "m0115_like", "expert", 12, [
        NormalizedNote("n0", NoteType.SLIDE, 1260.0, 5.5, end_ms=1600.0, width=4.0),
        NormalizedNote("n1", NoteType.TAP, 4740.0, 1.5, width=2.0),
    ])
    true_t0 = 10000.0
    rate = 0.00262
    base = DetectedNoteSegment(20, 22, 50, 0, 0, 0, 0, 0.30, VisionNoteKind.TAP, 1)
    frames = []
    bars = {}
    # Early frames (first 3) carry alternating +16/-10/+16ms bias (26ms spread <= 28ms fallback)
    # so frames[-12:] with span>=160ms is rejected by spread>14ms (and frames[-8:] until seq 11
    # exceeds 12ms), until trailing frames[-8:] (seq 4..11) are clean (<4ms) and recover exact t0.
    for seq, fms in enumerate(range(10920, 11180, 22), 1):
        img = np.zeros((220, 490, 3), dtype=np.uint8)
        bias = 16.0 if seq in (1, 3) else (-10.0 if seq == 2 else 0.0)
        s = rate * (fms - bias - (true_t0 + 1260.0))
        bars[id(img)] = [replace(base, u_center=6.0 / 12.0, s_val=s)] if -1.55 <= s <= -0.05 else []
        frames.append((seq, FramePacket(img, float(fms), 1600, 720, float(fms) + 400000.0)))
    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, _: "active")
    monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (bars[id(frame)], []))
    cap = _RecordedCapture(frames)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=20000.0,
        input_offset_ms=-70.0,
        clock_ms=lambda: cap.now,
        settle_opening=True,
    )
    assert sync is not None
    assert sync.phase_spread_ms <= 14.0
    assert abs(sync.song_start_ms - true_t0) <= 6.0


def test_align_chart_opening_does_not_leak_cross_session_clock_drift(monkeypatch):
    from maarhythm.rhythm import chart_sync

    chart = NormalizedChart(GameId.HOLODORI, "clock_drift", "expert", 12, [
        NormalizedNote("first", NoteType.TAP, 500, 2),
        NormalizedNote("second", NoteType.TAP, 620, 8),
    ])
    rate = 0.00265
    base = DetectedNoteSegment(20, 22, 50, 0, 0, 0, 0, 0.16, VisionNoteKind.TAP, 1)

    class _KeyedCapture(_RecordedCapture):
        clock_cache_key = "dex:test-device"

    def _run_sync(true_t0: float, clock_skew_ms: float):
        frames = []
        bars = {}
        for seq, offset_ms in enumerate((130, 150, 170, 190), 1):
            host_ms = true_t0 + offset_ms
            img = np.zeros((220, 490, 3), dtype=np.uint8)
            bars[id(img)] = [
                replace(base, u_center=(lane + 0.5) / 12, s_val=(host_ms - (true_t0 + hit)) * rate)
                for lane, hit in [(2, 500), (8, 620)]
            ]
            # Simulate host clock gaining clock_skew_ms relative to device monotonic clock later in session.
            frames.append((seq, FramePacket(img, float(host_ms), 1600, 720, float(host_ms - clock_skew_ms))))
        monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, _: "active")
        monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (bars[id(frame)], []))
        cap = _KeyedCapture(frames)
        cap.now = true_t0
        return align_chart_opening(cap, chart, timeout_ms=5000, input_offset_ms=-35.0, clock_ms=lambda: cap.now)

    sync1 = _run_sync(1000.0, 0.0)
    assert sync1 is not None and sync1.song_start_ms == pytest.approx(1000.0, abs=0.5)

    # 20 minutes later, host QPC is +90ms ahead of device_ts; sync2 must stay anchored to host_ms.
    sync2 = _run_sync(1201000.0, 90.0)
    assert sync2 is not None and sync2.song_start_ms == pytest.approx(1201000.0, abs=0.5)


def test_controller_frame_capture_uses_caller_thread_under_android_agent(monkeypatch):
    import threading
    from types import SimpleNamespace
    from maarhythm.rhythm.fast_capture import ControllerFrameCapture

    monkeypatch.setenv("PYTHON_SERVICE_ARGUMENT", "{}")
    seen_threads: list[int] = []
    clock_now = [1000.0]
    frame = np.zeros((1080, 2400, 3), dtype=np.uint8)

    class _Ctrl:
        resolution = (2400, 1080)

        def post_screencap(self):
            seen_threads.append(threading.get_ident())
            return SimpleNamespace(wait=lambda: None, get=lambda: frame)

    cap = ControllerFrameCapture(_Ctrl(), clock_ms=lambda: clock_now[0])
    cap.start()
    assert cap._thread is None
    item = cap.wait_for_frame(timeout_s=0.5, after_seq=0)
    assert item is not None
    seq, pkt = item
    assert seq == 1
    assert pkt.raw_width == 2400 and pkt.raw_height == 1080
    assert pkt.bgr.shape == (270, 600, 3)
    assert seen_threads == [threading.get_ident()]

    # Identical frame within heartbeat window must not produce a second timestamped packet.
    clock_now[0] = 1040.0
    assert cap.wait_for_frame(timeout_s=0.0, after_seq=1) is None

    # After >=120ms static heartbeat window, publish one heartbeat frame for abort/stop checks.
    clock_now[0] = 1130.0
    hb = cap.wait_for_frame(timeout_s=0.0, after_seq=1)
    assert hb is not None and hb[0] == 2
    cap.close()


def test_controller_frame_capture_stamps_pre_wait_time_when_unthreaded(monkeypatch):
    from types import SimpleNamespace
    from maarhythm.rhythm.fast_capture import ControllerFrameCapture

    monkeypatch.setenv("PYTHON_SERVICE_ARGUMENT", "{}")
    clock_now = [1000.0]
    frame = np.zeros((360, 800, 3), dtype=np.uint8)

    class _Ctrl:
        resolution = (800, 360)

        def post_screencap(self):
            def _wait():
                clock_now[0] += 85.0

            return SimpleNamespace(wait=_wait, get=lambda: frame)

    cap = ControllerFrameCapture(_Ctrl(), clock_ms=lambda: clock_now[0])
    cap.start()
    item = cap.wait_for_frame(timeout_s=0.5, after_seq=0)
    assert item is not None
    assert item[1].capture_ts_ms == 1000.0
    cap.close()


def test_align_chart_opening_succeeds_at_low_fps_capture(monkeypatch):
    # 95ms intervals (~10.5 fps): only 6 frames fit in 600ms, so 900ms + 5-frame sparse mode is needed.
    samples = [(1050 + i * 95, 0) for i in range(6)]
    sync = _replay(monkeypatch, settle=True, opening_samples=samples)
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(1000.0, abs=0.5)


def test_single_note_sync_succeeds_at_low_fps_wide_gap(monkeypatch):
    from maarhythm.rhythm import chart_sync

    chart = NormalizedChart(GameId.HOLODORI, "easy_gap", "easy", 12, [
        NormalizedNote("first", NoteType.TAP, 1500.0, 0),
        NormalizedNote("second", NoteType.TAP, 3000.0, 0),
    ])
    base = DetectedNoteSegment(20, 22, 50, 0, 0, 0, 0, 0.16, VisionNoteKind.TAP, 1)
    scroll_rate = 0.0026
    true_t0 = 0.0
    frames = []
    bars = {}
    # Simulate 4 sparse frames (dt=76ms) tracking only note 0 upper highway while t_now lags by +76ms.
    for seq, frame_ms in enumerate([1080.0, 1156.0, 1232.0, 1308.0], 1):
        img = np.zeros((220, 490, 3), dtype=np.uint8)
        s_val = (frame_ms - (true_t0 + 1500.0)) * scroll_rate
        bars[id(img)] = [replace(base, u_center=(0 + 0.5) / 12, s_val=s_val)]
        frames.append((seq, FramePacket(img, frame_ms, 2400, 1080, frame_ms)))
    monkeypatch.setattr(chart_sync, "detect_highway_state", lambda frame, _: "active")
    monkeypatch.setattr(chart_sync.VisionNoteDetector, "detect", lambda self, frame: (bars[id(frame)], []))
    cap = _RecordedCapture(frames)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=2500.0,
        input_offset_ms=0.0,
        clock_ms=lambda: cap.now + 76.0,
        settle_opening=True,
    )
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(true_t0, abs=0.5)




