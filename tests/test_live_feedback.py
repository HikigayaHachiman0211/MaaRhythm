"""Tests for live in-song FAST/SLOW pill detection and closed-loop timing adaptation."""

from __future__ import annotations

import numpy as np
import pytest

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import GameId
from maarhythm.rhythm.ir import FlickDirection, NormalizedChart, NormalizedNote, NoteType
from maarhythm.rhythm.keyboard_scheduler import KeyActionKind, KeyEvent, RecordingKeyboardBackend
from maarhythm.rhythm.live_feedback import (
    AdaptiveTimingController,
    TimingFeedbackConfig,
    detect_fast_slow_badge,
)
from maarhythm.rhythm.player import KeyboardAutoPlayer, RhythmAutoPlayer
from maarhythm.rhythm.touch_scheduler import RecordingTouchBackend


def _make_pill_frame(
    width: int,
    height: int,
    *,
    kind: str | None,
    with_active_highway: bool = True,
    wide_flank_cyan: bool = False,
) -> np.ndarray:
    """Construct a synthetic BGR gameplay frame matching HOLODORI HUD/pill layout."""
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = (24, 16, 18)

    if with_active_highway:
        # Pause circle bright white core top-right (0.03..0.11h, 0.935..0.99w)
        py0, py1 = int(round(0.03 * height)), int(round(0.11 * height))
        px0, px1 = int(round(0.935 * width)), int(round(0.99 * width))
        frame[py0:py1, px0:px1] = (245, 245, 245)

        # SCORE cyan badge top-left (0.04..0.13h, 0.09..0.36w)
        sy0, sy1 = int(round(0.04 * height)), int(round(0.13 * height))
        sx0, sx1 = int(round(0.09 * width)), int(round(0.36 * width))
        frame[sy0:sy1, sx0:sx1] = (230, 175, 45)

        # Bright judgment bar across highway width at y_judg = 0.803h
        jy0, jy1 = int(round((0.803 - 0.030) * height)), int(round((0.803 + 0.030) * height))
        hw = min(0.49 * width, 0.755 * height)
        jx0, jx1 = int(round(0.5 * width - 0.80 * hw)), int(round(0.5 * width + 0.80 * hw))
        frame[jy0:jy1, jx0:jx1] = (235, 220, 40)

    cx = 0.50 * width
    y0, y1 = int(round(0.605 * height)), int(round(0.700 * height))
    x0, x1 = int(round(cx - 0.105 * height)), int(round(cx + 0.105 * height))

    if kind == "slow":
        # Orange outline pill (BGR: B<=60, G~130, R~245) with white core text.
        frame[y0:y1, x0:x1] = (45, 130, 245)
    elif kind == "fast":
        # Cyan outline pill (BGR: B~245, G~195, R~55) with white core text.
        frame[y0:y1, x0:x1] = (245, 195, 55)

    if kind in ("slow", "fast"):
        cy0, cy1 = int(round(0.625 * height)), int(round(0.680 * height))
        cx0, cx1 = int(round(cx - 0.055 * height)), int(round(cx + 0.055 * height))
        frame[cy0:cy1, cx0:cx1] = (242, 242, 242)

    if wide_flank_cyan:
        fy0, fy1 = int(round(0.610 * height)), int(round(0.700 * height))
        fx0, fx1 = int(round(cx - 0.230 * height)), int(round(cx + 0.230 * height))
        frame[fy0:fy1, fx0:fx1] = (240, 190, 60)

    return frame


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (400, 180),   # 20:9 mobile 180p
        (320, 180),   # 16:9 180p
        (240, 180),   # 4:3 tablet 180p
        (1600, 720),  # 20:9 full 720p
    ],
)
def test_detect_fast_slow_badge_aspect_and_resolution_invariant(width: int, height: int) -> None:
    slow_frame = _make_pill_frame(width, height, kind="slow")
    fast_frame = _make_pill_frame(width, height, kind="fast")
    clean_frame = _make_pill_frame(width, height, kind=None)
    blue_lane_frame = _make_pill_frame(width, height, kind="fast", wide_flank_cyan=True)
    menu_frame = _make_pill_frame(width, height, kind="fast", with_active_highway=False)

    assert detect_fast_slow_badge(slow_frame, GameId.HOLODORI, require_active_highway=True) == "slow"
    assert detect_fast_slow_badge(fast_frame, GameId.HOLODORI, require_active_highway=True) == "fast"
    assert detect_fast_slow_badge(clean_frame, GameId.HOLODORI, require_active_highway=True) is None
    assert detect_fast_slow_badge(blue_lane_frame, GameId.HOLODORI, require_active_highway=True) is None
    assert detect_fast_slow_badge(menu_frame, GameId.HOLODORI, require_active_highway=True) is None


def test_detect_fast_slow_badge_ignores_perfect_text_and_hit_sparks() -> None:
    """Bright PERFECT text above y=0.65 combined with cyan hit sparks must not trigger FAST."""
    width, height = 400, 180
    frame = _make_pill_frame(width, height, kind=None, with_active_highway=True)
    cx = int(round(0.50 * width))
    # Bright white PERFECT letters in y=0.605..0.648 (above the pill row 0.652..0.708).
    frame[int(round(0.605 * height)) : int(round(0.648 * height)), cx - 26 : cx + 26] = (245, 245, 245)
    # Intense cyan hit-fx glow across the pill band without a solid white pill core.
    frame[int(round(0.655 * height)) : int(round(0.705 * height)), cx - 18 : cx + 18] = (245, 195, 55)
    assert detect_fast_slow_badge(frame, GameId.HOLODORI, require_active_highway=True) is None


def test_detect_fast_slow_badge_rejects_center_white_trimmed_cyan_note_but_keeps_real_pill() -> None:
    """A center-lane cyan note with a top white highlight stripe must not false-trigger FAST."""
    width, height = 400, 180
    cx = int(round(0.50 * width))
    note_frame = _make_pill_frame(width, height, kind=None, with_active_highway=True)
    # Emulate default-03 cyan note highlight: solid horizontal white top edge + cyan note fill below.
    note_frame[int(round(0.660 * height)) : int(round(0.674 * height)), cx - 12 : cx + 12] = (245, 245, 245)
    note_frame[int(round(0.674 * height)) : int(round(0.705 * height)), cx - 15 : cx + 15] = (245, 195, 55)
    assert detect_fast_slow_badge(note_frame, GameId.HOLODORI, require_active_highway=True) is None

    # A real FAST capsule contains cyan glyph strokes inside the white pill rows (no external box needed).
    real_pill = _make_pill_frame(width, height, kind=None, with_active_highway=True)
    real_pill[int(round(0.660 * height)) : int(round(0.700 * height)), cx - 11 : cx + 11] = (242, 242, 242)
    real_pill[int(round(0.662 * height)) : int(round(0.668 * height)), cx - 10 : cx + 10] = (245, 195, 55)
    real_pill[int(round(0.692 * height)) : int(round(0.699 * height)), cx - 10 : cx + 10] = (245, 195, 55)
    for dx in (-5, -1, 3, 6):
        real_pill[int(round(0.670 * height)) : int(round(0.690 * height)), cx + dx : cx + dx + 2] = (245, 195, 55)
    assert detect_fast_slow_badge(real_pill, GameId.HOLODORI, require_active_highway=True) == "fast"



def test_adaptive_timing_controller_hysteresis_cooldown_damping_and_clamp() -> None:
    ctrl = AdaptiveTimingController(
        game=GameId.HOLODORI,
        initial_offset_ms=-60.0,
        config=TimingFeedbackConfig(
            step_ms=4.5,
            min_step_ms=2.0,
            reversal_damping=0.6,
            max_shift_ms=10.0,
            confirm_count=2,
            window_ms=1200.0,
            cooldown_ms=700.0,
            slow_capture_dt_ms=280.0,
        ),
    )

    # Single isolated blip does not shift under high FPS capture.
    assert ctrl.record_detection("slow", 100.0) is None
    assert ctrl.get_offset_ms() == pytest.approx(0.0)

    # Opposing fast frame cancels previous slow vote inside window, no step yet.
    assert ctrl.record_detection("fast", 220.0) is None
    assert ctrl.get_offset_ms() == pytest.approx(0.0)

    # Second fast detection confirms FAST -> positive offset (+4.5ms).
    adj1 = ctrl.record_detection("fast", 340.0)
    assert adj1 is not None
    assert adj1.direction == "fast"
    assert adj1.delta_ms == pytest.approx(4.5)
    assert ctrl.get_offset_ms() == pytest.approx(4.5)
    assert ctrl.get_effective_offset_ms() == pytest.approx(-55.5)

    # Detections inside cooldown window are ignored.
    assert ctrl.record_detection("fast", 500.0) is None
    assert ctrl.record_detection("fast", 900.0) is None
    assert ctrl.get_offset_ms() == pytest.approx(4.5)

    # Reversal to SLOW after cooldown applies 0.6x damped negative step (-2.7ms).
    assert ctrl.record_detection("slow", 1100.0) is None
    adj2 = ctrl.record_detection("slow", 1220.0)
    assert adj2 is not None
    assert adj2.direction == "slow"
    assert adj2.delta_ms == pytest.approx(-2.7)
    assert ctrl.get_offset_ms() == pytest.approx(1.8)

    # Slow capture fallback (dt >= 280ms) confirms on single pill frame, clamping at -10ms.
    ts = 2000.0
    for _ in range(6):
        ts += 1000.0
        ctrl.record_detection("slow", ts)
    assert ctrl.get_offset_ms() == pytest.approx(-10.0)
    summary = ctrl.stats()
    assert summary["effective_offset_ms"] == pytest.approx(-70.0)
    assert summary["adjustment_count"] >= 4


def test_players_apply_dynamic_offset_fn_monotonically() -> None:
    now_ms = 0.0
    dyn_offset = 0.0
    touch_dispatch_times: list[tuple[str, float]] = []

    def fake_clock() -> float:
        return now_ms

    def fake_sleep(seconds: float) -> None:
        nonlocal now_ms
        if seconds > 0.0:
            now_ms += seconds * 1000.0

    chart = NormalizedChart(
        song_id="test_dyn",
        game=GameId.HOLODORI,
        difficulty="expert",
        lane_count=6,
        notes=[
            NormalizedNote(note_id="n1", note_type=NoteType.TAP, lane=1.0, start_ms=100.0),
            NormalizedNote(note_id="n2", note_type=NoteType.TAP, lane=2.0, start_ms=300.0),
            NormalizedNote(note_id="n3", note_type=NoteType.TAP, lane=3.0, start_ms=305.0, flick_dir=FlickDirection.NONE),
        ],
    )
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    backend = RecordingTouchBackend()

    def on_timing(t) -> None:
        nonlocal dyn_offset
        touch_dispatch_times.append((t.note_id, t.target_ms))
        if t.note_id == "n1" and t.kind == "up":
            dyn_offset = -20.0

    player = RhythmAutoPlayer(backend=backend, clock_ms=fake_clock, sleep_fn=fake_sleep)
    res = player.play_chart(
        chart=chart,
        geometry=geom,
        song_start_ms=0.0,
        timing_callback=on_timing,
        dynamic_offset_fn=lambda: dyn_offset,
    )
    assert res.completed is True

    down_targets = [e[1] for i, e in enumerate(touch_dispatch_times) if i in (0, 2, 4)]
    assert down_targets[0] == pytest.approx(100.0)
    assert down_targets[1] == pytest.approx(280.0)
    assert down_targets[2] >= down_targets[1]

    # Also test KeyboardAutoPlayer passes dynamic_offset_fn through.
    now_ms = 0.0
    kb_backend = RecordingKeyboardBackend()
    kb_dyn = -15.0
    kb_targets: list[float] = []
    kb_player = KeyboardAutoPlayer(backend=kb_backend, clock_ms=fake_clock, sleep_fn=fake_sleep)
    kb_res = kb_player.play_events(
        events=[
            KeyEvent(time_ms=100.0, kind=KeyActionKind.DOWN, keycode=65, lane_index=0, note_id="k1"),
            KeyEvent(time_ms=120.0, kind=KeyActionKind.UP, keycode=65, lane_index=0, note_id="k1"),
        ],
        song_start_ms=0.0,
        timing_callback=lambda t: kb_targets.append(t.target_ms),
        dynamic_offset_fn=lambda: kb_dyn,
    )
    assert kb_res.completed is True
    assert kb_targets[0] == pytest.approx(85.0)
