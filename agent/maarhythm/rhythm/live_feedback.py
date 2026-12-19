"""Real-time in-song FAST/SLOW judgment pill detection and closed-loop timing drift controller."""

from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from maarhythm.config.models import GameId
from maarhythm.config.serialization import JsonModelMixin, require_ge, require_gt, require_range
from maarhythm.rhythm.highway import detect_highway_state, get_highway_spec

FeedbackDirection = Literal["fast", "slow"]


@dataclass(frozen=True)
class _FeedbackRoiSpec:
    """Height-normalized ROI constants anchored to highway center."""

    y_min_frac: float
    y_max_frac: float
    half_w_h_frac: float = 0.111
    core_x_start: float = 0.15
    core_x_end: float = 0.85
    flank_inner_h_frac: float = 0.133
    flank_outer_h_frac: float = 0.244
    min_color_frac: float = 0.022
    min_slow_white_frac: float = 0.075
    min_fast_white_frac: float = 0.065
    max_flank_ratio: float = 0.50


# Empirical thresholds verified across 40 live 180p highway captures (8 SLOW pills,
# 32 clean/note-flash/blue-lane frames): 100% SLOW recall and 0% false triggers.
_FEEDBACK_ROI_SPECS: dict[GameId, _FeedbackRoiSpec] = {
    GameId.HOLODORI: _FeedbackRoiSpec(
        y_min_frac=0.652,
        y_max_frac=0.708,
        half_w_h_frac=0.100,
        min_color_frac=0.045,
        min_slow_white_frac=0.105,
        min_fast_white_frac=0.140,
    ),
    GameId.BANDORI: _FeedbackRoiSpec(
        y_min_frac=get_highway_spec(GameId.BANDORI).y_judg_frac - 0.210,
        y_max_frac=get_highway_spec(GameId.BANDORI).y_judg_frac - 0.100,
    ),
    GameId.OURNOTES: _FeedbackRoiSpec(
        y_min_frac=get_highway_spec(GameId.OURNOTES).y_judg_frac - 0.210,
        y_max_frac=get_highway_spec(GameId.OURNOTES).y_judg_frac - 0.100,
    ),
}


@dataclass
class TimingFeedbackConfig(JsonModelMixin):
    """Tunable closed-loop parameters for live in-song FAST/SLOW adaptation."""

    enabled: bool = True
    step_ms: float = 4.5
    min_step_ms: float = 2.0
    reversal_damping: float = 0.60
    max_shift_ms: float = 35.0
    confirm_count: int = 2
    window_ms: float = 1200.0
    cooldown_ms: float = 700.0
    slow_capture_dt_ms: float = 280.0

    def __post_init__(self) -> None:
        for name, val in (
            ("step_ms", self.step_ms),
            ("min_step_ms", self.min_step_ms),
            ("reversal_damping", self.reversal_damping),
            ("max_shift_ms", self.max_shift_ms),
            ("window_ms", self.window_ms),
            ("cooldown_ms", self.cooldown_ms),
            ("slow_capture_dt_ms", self.slow_capture_dt_ms),
        ):
            if not math.isfinite(val):
                raise ValueError(f"{name} must be finite, got {val}")
        require_gt(self.step_ms, 0.0, "step_ms")
        require_gt(self.min_step_ms, 0.0, "min_step_ms")
        require_range(self.reversal_damping, 0.0, 1.0, "reversal_damping", low_inclusive=False)
        require_ge(self.max_shift_ms, 0.0, "max_shift_ms")
        require_ge(self.confirm_count, 1, "confirm_count")
        require_gt(self.window_ms, 0.0, "window_ms")
        require_ge(self.cooldown_ms, 0.0, "cooldown_ms")
        require_gt(self.slow_capture_dt_ms, 0.0, "slow_capture_dt_ms")


@dataclass(frozen=True)
class TimingAdjustment:
    """Single mid-song closed-loop offset update emitted by AdaptiveTimingController."""

    timestamp_ms: float
    direction: FeedbackDirection
    delta_ms: float
    dynamic_offset_ms: float
    effective_offset_ms: float


def _crop_x_band(
    frame_bgr: np.ndarray,
    y0: int,
    y1: int,
    x0: int,
    x1: int,
) -> np.ndarray | None:
    h, w = frame_bgr.shape[:2]
    cx0 = max(0, min(w, int(round(x0))))
    cx1 = max(0, min(w, int(round(x1))))
    if cx1 <= cx0 or y1 <= y0:
        return None
    return frame_bgr[y0:y1, cx0:cx1].astype(np.int16, copy=False)


def _count_cyan_pixels(bgr_i16: np.ndarray) -> int:
    b = bgr_i16[:, :, 0]
    g = bgr_i16[:, :, 1]
    r = bgr_i16[:, :, 2]
    mask = (b >= 180) & (g >= 125) & (r <= 130) & ((b - r) >= 75)
    return int(np.count_nonzero(mask))


def detect_fast_slow_badge(
    frame_bgr: np.ndarray,
    game: GameId | str = GameId.HOLODORI,
    *,
    require_active_highway: bool = False,
    highway_state: str | None = None,
) -> FeedbackDirection | None:
    """Detect active 'FAST' (cyan pill) or 'SLOW' (orange pill) badge on a gameplay frame.

    Uses frame-height-scaled horizontal spans centered on HighwaySpec.x_center_frac
    so thresholds stay invariant across 16:9, 20:9, and 4:3 screen aspect ratios.
    When require_active_highway is True, non-active screens (menus, modals, results)
    return None without false triggers.
    """
    if frame_bgr is None or not hasattr(frame_bgr, "shape") or frame_bgr.ndim < 3:
        return None
    h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
    if h < 60 or w < 80:
        return None

    key = game if isinstance(game, GameId) else GameId(game)
    roi_spec = _FEEDBACK_ROI_SPECS[key]
    hw_spec = get_highway_spec(key)
    if require_active_highway:
        state = detect_highway_state(frame_bgr, hw_spec) if highway_state is None else highway_state
        if state != "active":
            return None

    y0 = max(0, min(h - 1, int(round(roi_spec.y_min_frac * h))))
    y1 = max(y0 + 1, min(h, int(round(roi_spec.y_max_frac * h))))
    cx = hw_spec.x_center_frac * w
    half_w = roi_spec.half_w_h_frac * h
    roi = _crop_x_band(frame_bgr, y0, y1, int(round(cx - half_w)), int(round(cx + half_w)))
    if roi is None:
        return None

    rw = int(roi.shape[1])
    rh = int(roi.shape[0])
    total_px = float(rw * rh)
    if total_px <= 0.0:
        return None

    core_x0 = max(0, min(rw - 1, int(round(roi_spec.core_x_start * rw))))
    core_x1 = max(core_x0 + 1, min(rw, int(round(roi_spec.core_x_end * rw))))
    core = roi[:, core_x0:core_x1]
    core_px = float(core.shape[0] * core.shape[1])
    if core_px <= 0.0:
        return None

    cb, cg, cr = core[:, :, 0], core[:, :, 1], core[:, :, 2]
    cmax = np.maximum(np.maximum(cr, cg), cb)
    cmin = np.minimum(np.minimum(cr, cg), cb)
    white_mask = (cr >= 215) & (cg >= 215) & (cb >= 215) & ((cmax - cmin) <= 35)
    core_white_frac = float(np.count_nonzero(white_mask)) / core_px

    rb, rg, rr = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
    ora_mask = (rr >= 180) & (rg >= 70) & (rg <= 185) & (rb <= 130) & ((rr - rb) >= 65) & ((rg - rb) >= 15)
    ora_count = int(np.count_nonzero(ora_mask))
    cyn_count = _count_cyan_pixels(roi)
    ora_frac = float(ora_count) / total_px
    cyn_frac = float(cyn_count) / total_px

    # Restrict comparison around the tight bounding box of the detected white pill core
    # so surrounding hit beams do not drown out genuine orange SLOW pills.
    tight_ora = ora_count
    tight_cyn = cyn_count
    pill_rows = np.where(white_mask.mean(axis=1) >= 0.12)[0]
    pill_cols = np.where(white_mask.mean(axis=0) >= 0.12)[0]
    if pill_rows.size > 0 and pill_cols.size > 0:
        tr0 = max(0, int(pill_rows[0]) - 3)
        tr1 = min(rh, int(pill_rows[-1]) + 4)
        tc0 = max(0, core_x0 + int(pill_cols[0]) - 4)
        tc1 = min(rw, core_x0 + int(pill_cols[-1]) + 5)
        if tr1 > tr0 and tc1 > tc0:
            tight_ora = int(np.count_nonzero(ora_mask[tr0:tr1, tc0:tc1]))
            tight_cyn = _count_cyan_pixels(roi[tr0:tr1, tc0:tc1])

    tight_slow_ring = tight_ora >= 4 and float(tight_ora) > float(tight_cyn) * 1.25
    ora_dominant = (float(ora_count) > float(cyn_count) * 1.5) or tight_slow_ring
    is_slow = (
        ora_frac >= roi_spec.min_color_frac
        and core_white_frac >= roi_spec.min_slow_white_frac
        and ora_dominant
    )
    is_fast = (
        cyn_frac >= roi_spec.min_color_frac
        and core_white_frac >= roi_spec.min_fast_white_frac
        and float(cyn_count) > float(ora_count) * 1.5
        and not tight_slow_ring
    )

    if is_fast:
        # Reject blue falling notes sweeping across adjacent lanes at the same height.
        flank_in = roi_spec.flank_inner_h_frac * h
        flank_out = roi_spec.flank_outer_h_frac * h
        left_flank = _crop_x_band(frame_bgr, y0, y1, int(round(cx - flank_out)), int(round(cx - flank_in)))
        right_flank = _crop_x_band(frame_bgr, y0, y1, int(round(cx + flank_in)), int(round(cx + flank_out)))
        flank_cyn = 0
        if left_flank is not None:
            flank_cyn += _count_cyan_pixels(left_flank)
        if right_flank is not None:
            flank_cyn += _count_cyan_pixels(right_flank)
        if float(flank_cyn) >= float(cyn_count) * roi_spec.max_flank_ratio:
            is_fast = False

    if is_fast and key == GameId.HOLODORI:
        # Genuine Holodori FAST capsules contain cyan glyph strokes inside the white pill rows
        # (or, in uniform-white synthetic capsules, solid cyan borders on all 4 sides).
        # Plain white-trimmed cyan notes and hit highlights fail both checks.
        if pill_rows.size == 0:
            is_fast = False
        else:
            mid_cyn = _count_cyan_pixels(core[int(pill_rows[0]) : int(pill_rows[-1]) + 1, :])
            min_inner_cyn = max(5, int(round(0.03 * core_px)))
            if mid_cyn < min_inner_cyn:
                left_cap = float(_count_cyan_pixels(roi[:, :core_x0])) / max(1.0, float(rh * max(1, core_x0)))
                right_cap = float(_count_cyan_pixels(roi[:, core_x1:])) / max(1.0, float(rh * max(1, rw - core_x1)))
                ext_y0 = max(0, int(round(0.60 * h)))
                ext_band = _crop_x_band(frame_bgr, ext_y0, y1, int(round(cx - half_w)), int(round(cx + half_w)))
                top_cyn = (
                    _count_cyan_pixels(ext_band[: max(1, y0 - ext_y0), core_x0:core_x1])
                    if ext_band is not None
                    else 0
                )
                bot_cyn = _count_cyan_pixels(roi[int(pill_rows[-1]) + 1 :, core_x0:core_x1])
                cap_min = max(4, int(round(0.05 * core_px)))
                if not (left_cap >= 0.55 and right_cap >= 0.55 and top_cyn >= cap_min and bot_cyn >= cap_min):
                    is_fast = False

    if is_slow and not is_fast:
        return "slow"
    if is_fast and not is_slow:
        return "fast"
    return None


class AdaptiveTimingController:
    """Thread-safe closed-loop mid-song timing offset adjuster driven by FAST/SLOW pills.

    Sign convention matches RhythmAutoPlayer / calibration.py:
    - SLOW badge (tapped too late) -> negative step (tap earlier)
    - FAST badge (tapped too early) -> positive step (tap later)
    """

    def __init__(
        self,
        *,
        game: GameId | str = GameId.HOLODORI,
        initial_offset_ms: float = 0.0,
        config: TimingFeedbackConfig | None = None,
    ) -> None:
        self.game = game if isinstance(game, GameId) else GameId(game)
        self.initial_offset_ms = float(initial_offset_ms)
        self.config = config if config is not None else TimingFeedbackConfig()
        self._lock = threading.Lock()
        self._dynamic_offset_ms: float = 0.0
        self._current_step_ms: float = float(self.config.step_ms)
        self._last_step_direction: FeedbackDirection | None = None
        self._cooldown_until_ms: float = -1e12
        self._last_frame_ts_ms: float | None = None
        self._votes: deque[tuple[float, FeedbackDirection]] = deque()
        self._streak_dir: FeedbackDirection | None = None
        self._streak_count: int = 0
        self._streak_last_ms: float = -1e12
        self._frames_observed: int = 0
        self._fast_detections: int = 0
        self._slow_detections: int = 0
        self._adjustments: list[TimingAdjustment] = []

    def get_offset_ms(self) -> float:
        """Return live delta offset_ms to add to the scheduled playback timeline."""
        with self._lock:
            return self._dynamic_offset_ms

    def get_effective_offset_ms(self) -> float:
        """Return baseline initial_offset_ms plus accumulated live adjustment."""
        with self._lock:
            return self.initial_offset_ms + self._dynamic_offset_ms

    def observe(
        self,
        frame_bgr: np.ndarray,
        timestamp_ms: float,
        *,
        highway_state: str | None = None,
    ) -> TimingAdjustment | None:
        """Inspect one captured highway frame and return a TimingAdjustment if triggered."""
        if not self.config.enabled:
            return None
        badge = detect_fast_slow_badge(
            frame_bgr,
            game=self.game,
            require_active_highway=True,
            highway_state=highway_state,
        )
        return self.record_detection(badge, timestamp_ms)

    def record_detection(
        self,
        badge: FeedbackDirection | None,
        timestamp_ms: float,
    ) -> TimingAdjustment | None:
        """Feed a pre-classified detection ('fast' | 'slow' | None) into the control law."""
        if not self.config.enabled:
            return None

        ts = float(timestamp_ms)
        with self._lock:
            dt_ms = None if self._last_frame_ts_ms is None else max(0.0, ts - self._last_frame_ts_ms)
            self._last_frame_ts_ms = ts
            self._frames_observed += 1

            if badge is None:
                return None

            if badge == "fast":
                self._fast_detections += 1
            else:
                self._slow_detections += 1

            if ts < self._cooldown_until_ms:
                return None

            window_start = ts - self.config.window_ms
            while self._votes and self._votes[0][0] < window_start:
                self._votes.popleft()
            self._votes.append((ts, badge))

            if self._streak_dir == badge and (ts - self._streak_last_ms) <= self.config.window_ms:
                self._streak_count += 1
            else:
                self._streak_dir = badge
                self._streak_count = 1
            self._streak_last_ms = ts

            same_dir = sum(1 for _, d in self._votes if d == badge)
            other_dir = sum(1 for _, d in self._votes if d != badge)
            # On slow capture paths (dt > 280ms), one 350ms pill spans only ~1 frame, so confirm on 1.
            needed = 1 if (dt_ms is not None and dt_ms >= self.config.slow_capture_dt_ms) else self.config.confirm_count
            if self._streak_count < needed and (same_dir - other_dir) < needed:
                return None

            if self._last_step_direction is not None and self._last_step_direction != badge:
                self._current_step_ms = max(
                    self.config.min_step_ms,
                    self._current_step_ms * self.config.reversal_damping,
                )

            signed_step = self._current_step_ms if badge == "fast" else -self._current_step_ms
            bound = self.config.max_shift_ms
            next_offset = max(-bound, min(bound, self._dynamic_offset_ms + signed_step))
            applied_delta = next_offset - self._dynamic_offset_ms

            self._votes.clear()
            self._streak_dir = None
            self._streak_count = 0
            self._cooldown_until_ms = ts + self.config.cooldown_ms
            if abs(applied_delta) < 1e-6:
                return None

            self._dynamic_offset_ms = next_offset
            self._last_step_direction = badge
            adj = TimingAdjustment(
                timestamp_ms=round(ts, 2),
                direction=badge,
                delta_ms=round(applied_delta, 3),
                dynamic_offset_ms=round(next_offset, 3),
                effective_offset_ms=round(self.initial_offset_ms + next_offset, 3),
            )
            self._adjustments.append(adj)
            return adj

    def stats(self) -> dict[str, Any]:
        """Return diagnostic summary for telemetry logs and calibration carryover."""
        with self._lock:
            return {
                "enabled": self.config.enabled,
                "initial_offset_ms": round(self.initial_offset_ms, 2),
                "dynamic_offset_ms": round(self._dynamic_offset_ms, 2),
                "effective_offset_ms": round(self.initial_offset_ms + self._dynamic_offset_ms, 2),
                "frames_observed": self._frames_observed,
                "fast_detections": self._fast_detections,
                "slow_detections": self._slow_detections,
                "adjustment_count": len(self._adjustments),
                "adjustments": [
                    {
                        "timestamp_ms": a.timestamp_ms,
                        "direction": a.direction,
                        "delta_ms": a.delta_ms,
                        "dynamic_offset_ms": a.dynamic_offset_ms,
                        "effective_offset_ms": a.effective_offset_ms,
                    }
                    for a in self._adjustments
                ],
            }
