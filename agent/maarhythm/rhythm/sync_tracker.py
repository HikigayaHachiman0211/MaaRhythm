"""Visual first-note fall tracker with perspective inverse linearization (OpenCV + pure-NumPy fallback)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

try:
    import cv2
except ImportError:  # Android p4a runtime ships numpy without opencv-python
    cv2 = None  # type: ignore[assignment]

from maarhythm.config.models import LaneGeometry
from maarhythm.config.serialization import JsonModelMixin


@dataclass
class NoteObservation(JsonModelMixin):
    """Single detected Y-position sample of the falling first note."""

    frame_ts_ms: float
    y_px: float
    area: float = 0.0


class FirstNoteSyncTracker:
    """Tracks the first falling note in a lane corridor and estimates judgment hit timestamp."""

    def __init__(
        self,
        geometry: LaneGeometry,
        target_lane: float,
        corridor_half_width_px: int = 38,
        min_contour_area: float = 20.0,
        force_numpy: bool = False,
    ) -> None:
        self.geometry = geometry
        self.target_lane = target_lane
        self.corridor_half_width_px = corridor_half_width_px
        self.min_contour_area = min_contour_area
        self.force_numpy = force_numpy

    def detect_note_y(
        self,
        frame_bgr: np.ndarray,
        baseline_bgr: np.ndarray | None = None,
    ) -> tuple[float, float] | None:
        """Detect the leading falling note's (y_px, area) inside the target lane corridor."""
        if frame_bgr is None or frame_bgr.size == 0:
            return None

        h, w = frame_bgr.shape[:2]
        cx = self.geometry.lane_center_x(self.target_lane)
        x0 = max(0, cx - self.corridor_half_width_px)
        x1 = min(w, cx + self.corridor_half_width_px)
        y0 = max(0, int(round(self.geometry.spawn_y)))
        y1 = min(h, int(round(self.geometry.judgment_y)) + 12)
        if x1 <= x0 or y1 <= y0:
            return None

        crop = frame_bgr[y0:y1, x0:x1]
        base_crop = (
            baseline_bgr[y0:y1, x0:x1]
            if baseline_bgr is not None and baseline_bgr.shape[:2] == frame_bgr.shape[:2]
            else None
        )

        if cv2 is not None and not self.force_numpy:
            return self._detect_note_y_cv2(crop, base_crop, y0)
        return self._detect_note_y_numpy(crop, base_crop, y0)

    def _detect_note_y_cv2(
        self,
        crop: np.ndarray,
        base_crop: np.ndarray | None,
        y0: int,
    ) -> tuple[float, float] | None:
        if base_crop is not None:
            diff = cv2.absdiff(crop, base_crop)
            gray = cv2.cvtColor(diff, cv2.COLOR_BGR2GRAY)
            _, mask = cv2.threshold(gray, 28, 255, cv2.THRESH_BINARY)
        else:
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            sat_mask = hsv[:, :, 1] >= 80
            val_mask = hsv[:, :, 2] >= 180
            mask = np.where(sat_mask | val_mask, np.uint8(255), np.uint8(0))

        kernel = np.ones((3, 3), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best_area = 0.0
        best_cy: float | None = None
        for cnt in contours:
            area = float(cv2.contourArea(cnt))
            if area < self.min_contour_area:
                continue
            moments = cv2.moments(cnt)
            if moments["m00"] <= 0:
                continue
            cy = float(moments["m01"] / moments["m00"]) + float(y0)
            if area > best_area:
                best_area = area
                best_cy = cy

        if best_cy is None:
            return None
        return best_cy, best_area

    def _detect_note_y_numpy(
        self,
        crop: np.ndarray,
        base_crop: np.ndarray | None,
        y0: int,
    ) -> tuple[float, float] | None:
        if base_crop is not None:
            diff = np.abs(crop.astype(np.int16) - base_crop.astype(np.int16)).mean(axis=2)
            mask = diff >= 28.0
        else:
            cmax = crop.max(axis=2)
            cmin = crop.min(axis=2)
            mask = (cmax >= 180) | ((cmax.astype(np.int16) - cmin.astype(np.int16)) >= 60)

        if mask.shape[0] >= 3 and mask.shape[1] >= 3:
            core = mask[1:-1, 1:-1].copy()
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    core &= mask[
                        1 + dy : mask.shape[0] - 1 + dy,
                        1 + dx : mask.shape[1] - 1 + dx,
                    ]
            eroded = np.zeros_like(mask, dtype=bool)
            eroded[1:-1, 1:-1] = core

            dilated = np.zeros_like(eroded, dtype=bool)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    dilated[1:-1, 1:-1] |= eroded[
                        1 + dy : mask.shape[0] - 1 + dy,
                        1 + dx : mask.shape[1] - 1 + dx,
                    ]
            mask = dilated

        row_has_fg = mask.any(axis=1)
        best_area = 0.0
        best_cy: float | None = None
        h_crop = mask.shape[0]
        r = 0
        while r < h_crop:
            if not row_has_fg[r]:
                r += 1
                continue
            r_end = r + 1
            while r_end < h_crop and row_has_fg[r_end]:
                r_end += 1
            band_ys, _ = np.nonzero(mask[r:r_end, :])
            area = float(len(band_ys))
            if area >= self.min_contour_area and area > best_area:
                best_area = area
                best_cy = float(band_ys.mean() + r + y0)
            r = r_end

        if best_cy is None:
            return None
        return best_cy, best_area

    def estimate_hit_time_ms(self, observations: list[NoteObservation]) -> float | None:
        """Fit perspective-linearized trajectory u(t) = a*t + b and solve u(t_hit) = 1.0."""
        if len(observations) < 3:
            return None

        ordered = sorted(observations, key=lambda o: o.frame_ts_ms)
        ts = np.array([o.frame_ts_ms for o in ordered], dtype=np.float64)
        ys = np.array([o.y_px for o in ordered], dtype=np.float64)

        if np.any(np.diff(ts) <= 0.0):
            return None
        if np.any(np.diff(ys) < -2.0) or (ys[-1] - ys[0]) < 8.0:
            return None

        span = float(self.geometry.judgment_y - self.geometry.spawn_y)
        if span <= 1.0:
            return None

        norm_y = np.clip((ys - float(self.geometry.spawn_y)) / span, 1e-4, 1.2)
        inv_exp = 1.0 / float(self.geometry.perspective_exponent)
        us = np.power(norm_y, inv_exp)

        slope, intercept = np.polyfit(ts, us, 1)
        if slope <= 1e-6:
            return None

        preds = slope * ts + intercept
        ss_res = float(np.sum((us - preds) ** 2))
        ss_tot = float(np.sum((us - np.mean(us)) ** 2))
        r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 0.0
        if r2 < 0.85:
            return None

        return float((1.0 - intercept) / slope)

    @staticmethod
    def compute_song_start_ms(
        hit_time_ms: float,
        first_note_ms: float,
        device_offset_ms: float = 0.0,
    ) -> float:
        """Derive song timeline t=0 timestamp from predicted first-note arrival."""
        return float(hit_time_ms - first_note_ms - device_offset_ms)
