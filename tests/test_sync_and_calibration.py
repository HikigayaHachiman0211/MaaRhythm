"""Tests for visual first-note perspective tracking and FAST/SLOW EMA calibration."""

import cv2
import numpy as np
import pytest

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import GameId
from maarhythm.rhythm.calibration import (
    FastSlowStats,
    compute_adaptive_offset_update,
    compute_offset_adjustment,
    parse_fast_slow_from_ocr,
)
from maarhythm.rhythm.chart_sync import _bar_explained_by_opening
from maarhythm.rhythm.ir import NormalizedNote, NoteType, SlidePoint
from maarhythm.rhythm.sync_tracker import FirstNoteSyncTracker, NoteObservation
from maarhythm.rhythm.vision_player import DetectedNoteSegment, VisionNoteKind


@pytest.mark.parametrize("force_numpy", [False, True])
def test_first_note_sync_tracker_recovers_hit_time_within_5ms(force_numpy: bool) -> None:
    geom = get_game_profile(GameId.BANDORI).default_lane_geometry
    target_lane = 3.0
    tracker = FirstNoteSyncTracker(geometry=geom, target_lane=target_lane, force_numpy=force_numpy)

    t_spawn = 100.0
    t_hit_true = 900.0
    baseline = np.zeros((720, 1280, 3), dtype=np.uint8)
    cx = geom.lane_center_x(target_lane)

    observations: list[NoteObservation] = []
    for ts in [240.0, 360.0, 480.0, 620.0, 740.0]:
        u = (ts - t_spawn) / (t_hit_true - t_spawn)
        y_true = geom.spawn_y + (geom.judgment_y - geom.spawn_y) * (u ** geom.perspective_exponent)
        frame = baseline.copy()
        cv2.circle(frame, (cx, int(round(y_true))), 14, (0, 220, 255), -1)

        detected = tracker.detect_note_y(frame, baseline_bgr=baseline if not force_numpy else None)
        assert detected is not None
        y_det, area = detected
        observations.append(NoteObservation(frame_ts_ms=ts, y_px=y_det, area=area))

    est_hit = tracker.estimate_hit_time_ms(observations)
    assert est_hit is not None
    assert abs(est_hit - t_hit_true) < 5.0

    song_t0 = tracker.compute_song_start_ms(hit_time_ms=est_hit, first_note_ms=1000.0, device_offset_ms=15.0)
    assert abs(song_t0 - (t_hit_true - 1015.0)) < 5.0


def test_sync_tracker_rejects_noisy_or_insufficient_observations() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    tracker = FirstNoteSyncTracker(geometry=geom, target_lane=2.0)

    assert tracker.estimate_hit_time_ms([NoteObservation(frame_ts_ms=100.0, y_px=150.0)]) is None
    assert (
        tracker.estimate_hit_time_ms(
            [
                NoteObservation(frame_ts_ms=100.0, y_px=300.0),
                NoteObservation(frame_ts_ms=200.0, y_px=200.0),
                NoteObservation(frame_ts_ms=300.0, y_px=250.0),
            ]
        )
        is None
    )


def test_fast_slow_ocr_parsing_and_ema_adjustment() -> None:
    stats_en = parse_fast_slow_from_ocr(["PERFECT 412", "FAST 16", "SLOW 4"])
    assert stats_en is not None
    assert stats_en.fast == 16 and stats_en.slow == 4

    stats_jp = parse_fast_slow_from_ocr(["早:2", "遅:18"])
    assert stats_jp is not None
    assert stats_jp.fast == 2 and stats_jp.slow == 18

    # Too few samples -> deadzone prevents jittery drift.
    unchanged, delta_small = compute_offset_adjustment(FastSlowStats(fast=2, slow=1), current_offset_ms=10.0)
    assert unchanged == pytest.approx(10.0)
    assert delta_small == pytest.approx(0.0)

    # More FAST -> positive delta (delay taps).
    up_offset, up_delta = compute_offset_adjustment(stats_en, current_offset_ms=0.0)
    assert up_delta > 0.0
    assert up_offset > 0.0

    # More SLOW -> negative delta (advance taps).
    down_offset, down_delta = compute_offset_adjustment(stats_jp, current_offset_ms=0.0)
    assert down_delta < 0.0
    assert down_offset < 0.0

    # Respects clamp bounds.
    clamped, _ = compute_offset_adjustment(FastSlowStats(fast=100, slow=0), current_offset_ms=249.0, max_offset_ms=250.0)
    assert clamped == pytest.approx(250.0)


def test_adaptive_offset_update_converges_from_cold_start_to_single_sample_tail() -> None:
    # Cold start far outside PERFECT window uses coarse 28ms shift.
    off1, d1 = compute_adaptive_offset_update(
        FastSlowStats(fast=0, slow=900, perfect=100, great=600, good=300, miss=0),
        current_offset_ms=0.0,
    )
    assert d1 == pytest.approx(-28.0)
    assert off1 == pytest.approx(-28.0)

    # Zero Greats across >= 200 Perfects holds steady when <= 4 structural Bad/Miss SLOW outliers occur.
    off_hold, d_hold = compute_adaptive_offset_update(
        FastSlowStats(fast=0, slow=2, perfect=1516, great=0, good=0, miss=2),
        current_offset_ms=-103.0,
    )
    assert d_hold == pytest.approx(0.0)
    assert off_hold == pytest.approx(-103.0)

    # Single skewed hit near AP still nudges gently without over-shooting.
    off2, d2 = compute_adaptive_offset_update(
        FastSlowStats(fast=0, slow=1, perfect=2021, great=1, good=0, miss=0),
        current_offset_ms=-45.0,
    )
    assert -5.0 < d2 < -2.0
    assert off2 == pytest.approx(-45.0 + d2)

    # Sign reversal after overshoot damps step by 0.5x.
    _, d_no_rev = compute_adaptive_offset_update(FastSlowStats(fast=5, slow=0, perfect=995, great=5), -60.0)
    _, d_rev = compute_adaptive_offset_update(
        FastSlowStats(fast=5, slow=0, perfect=995, great=5), -60.0, prev_delta_ms=-12.0
    )
    assert d_rev == pytest.approx(0.5 * d_no_rev)


def test_slide_lane_check_blocks_false_opening_sync_on_wrong_lane() -> None:
    slide = NormalizedNote(
        "s0",
        NoteType.SLIDE,
        900.0,
        9.5,
        1200.0,
        1.5,
        width=4.0,
        waypoints=[SlidePoint(900.0, 9.5, 4.0), SlidePoint(1200.0, 1.5, 4.0)],
    )
    rate = 0.00262
    t0 = 1000.0
    # Wait: bar at chart time 900.0ms on lane 2.5 MUST NOT match slide 9.5->1.5 at 900ms.
    frame_ms = t0 + 900.0 - 0.60 / rate
    wrong_lane_bar = DetectedNoteSegment(
        row_top=10, row_bot=20, y_px=300.0, s_val=-0.60,
        u_left=0.20, u_right=0.30, u_center=(2.5 + 0.5) / 12.0, u_width=0.10,
        kind=VisionNoteKind.TAP, score=1.0,
    )
    right_lane_bar = DetectedNoteSegment(
        row_top=10, row_bot=20, y_px=300.0, s_val=-0.60,
        u_left=0.70, u_right=0.95, u_center=(9.5 + 0.5) / 12.0, u_width=0.25,
        kind=VisionNoteKind.TAP, score=1.0,
    )
    assert not _bar_explained_by_opening(wrong_lane_bar, frame_ms, t0, rate, [slide], 12)
    assert _bar_explained_by_opening(right_lane_bar, frame_ms, t0, rate, [slide], 12)


def test_adaptive_offset_ignores_aggressive_jump_on_isolated_stall_goods() -> None:
    """Isolated 3-4 SLOW outliers inside 1300+ Perfects must not jump -22ms."""
    off, delta = compute_adaptive_offset_update(
        FastSlowStats(fast=0, slow=4, perfect=1393, great=1, good=3, miss=3),
        current_offset_ms=-110.9,
    )
    assert abs(delta) < 6.0
    assert -117.0 < off < -111.0


def test_song_catalog_normalizes_shinjitai_and_simplified_kanji() -> None:
    """Simplified Chinese OCR readings match Japanese Shinjitai catalog titles cleanly."""
    from maarhythm.rhythm.song_catalog import ChartChoice, SongCatalog

    cat = SongCatalog([ChartChoice(song_id="m0302", difficulty="expert", title="幽霊船戦", level="29", aliases=("幽霊船戦",))], game=GameId.HOLODORI)
    assert cat._match_texts(["幽灵船战"]) == {"m0302"}
    assert cat._match_texts(["幽霊船戦"]) == {"m0302"}

