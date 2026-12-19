"""Real-time vision rhythm note detector, motion tracker, and live multi-touch/key auto-player."""

from __future__ import annotations

import heapq
import math
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import numpy as np

from maarhythm.config.models import GameId, HumanizationConfig, InputMode, KeyboardMapping
from maarhythm.config.serialization import JsonModelMixin
from maarhythm.rhythm.fast_capture import FastFrameCapture, FramePacket
from maarhythm.rhythm.highway import (
    HighwaySpec,
    HighwayTransform,
    compute_scaled_controller_size,
    detect_highway_state,
    get_highway_spec,
)
from maarhythm.rhythm.keyboard_scheduler import KeyboardBackend
from maarhythm.rhythm.touch_scheduler import TouchBackend


class VisionNoteKind(str, Enum):
    """Visually classified rhythm note / ribbon kinds."""

    TAP = "tap"
    CRITICAL = "critical"
    FLICK = "flick"
    HOLD_HEAD = "hold_head"
    HOLD_TAIL = "hold_tail"
    HOLD_RIBBON = "hold_ribbon"


@dataclass
class DetectedNoteSegment:
    """Single contiguous note bar or ribbon slice in rectified highway coordinates."""

    row_top: int
    row_bot: int
    y_px: float
    s_val: float
    u_left: float
    u_right: float
    u_center: float
    u_width: float
    kind: VisionNoteKind
    score: float
    is_gold: bool = False


@dataclass
class VisionPlaybackConfig(JsonModelMixin):
    """Tunable parameters for real-time vision rhythm auto-play."""

    game: GameId = GameId.HOLODORI
    short_side_cap: int = 180
    max_fps: int = 60
    lead_offset_ms: float = 42.5
    hold_tail_lead_offset_ms: float = 26.0
    tap_hold_ms: float = 24.0
    flick_distance_px: int = 160
    flick_duration_ms: float = 64.0
    hold_release_grace_ms: float = 35.0
    touch_pressure: int = 128
    min_active_streak_frames: int = 5
    wait_start_timeout_s: float = 60.0
    end_inactive_grace_s: float = 2.6
    no_life_grace_s: float = 1.2
    max_song_duration_s: float = 420.0
    max_contacts: int = 10

    def __post_init__(self) -> None:
        if not isinstance(self.game, GameId):
            self.game = GameId(self.game)


@dataclass
class VisionPlaybackResult(JsonModelMixin):
    """Summary metrics from a live vision auto-play run."""

    completed: bool
    aborted: bool = False
    reason: str = ""
    frames_processed: int = 0
    avg_fps: float = 0.0
    taps_dispatched: int = 0
    flicks_dispatched: int = 0
    holds_started: int = 0
    estimated_scroll_k: float = 0.00525
    error: str = ""


class VisionNoteDetector:
    """Pure-NumPy detector extracting falling note bars and green hold ribbons."""

    def __init__(
        self,
        transform: HighwayTransform,
        min_note_u_width: float = 0.125,
        jbar_exclude_band: tuple[float, float] = (0.764, 0.838),
    ) -> None:
        self.tf = transform
        self.min_note_u_width = float(min_note_u_width)
        y_fracs = self.tf.row_y_fracs
        self._non_jbar_rows = (y_fracs < jbar_exclude_band[0]) | (y_fracs > jbar_exclude_band[1])
        self._ribbon_rows = (y_fracs >= 0.48) & (y_fracs <= 0.745)
        self._tap_detect_rows = (y_fracs >= 0.115) & (y_fracs <= 0.742) & self._non_jbar_rows
        self._col_min_px = max(5, int(round(self.min_note_u_width * self.tf.rect_cols)))

    def detect(
        self,
        frame_bgr: np.ndarray,
        scroll_k: float | None = None,
        lookahead_ms: float = 46.0,
    ) -> tuple[list[DetectedNoteSegment], list[DetectedNoteSegment]]:
        """Return (note_bars, ribbon_slices) sorted bottom-to-top."""
        rect = self.tf.rectify(frame_bgr)
        b = rect[:, :, 0].astype(np.int16)
        g = rect[:, :, 1].astype(np.int16)
        r = rect[:, :, 2].astype(np.int16)

        mx = np.maximum(np.maximum(b, g), r)
        mn = np.minimum(np.minimum(b, g), r)
        sat = mx - mn

        # Per-type binary masks tuned from real hololive Dreams 3D highway captures:
        # Include cyan-washed green cores while excluding yellow/gold ((g-r) <= 52 stays in gold_rib_mask).
        green_mask = (
            (g >= 125)
            & ((g - b) >= -12)
            & ((((g - r) >= 48) & (r <= 145)) | (((g - r) >= 58) & (r <= 168)))
        )
        full_green_mask = green_mask.copy()
        full_green_mask[:, :2] = False
        full_green_mask[:, -2:] = False
        gold_rib_mask = (
            (
                (r >= 124)
                & (g >= 138)
                & ((r - b) >= 2)
                & ((g - b) >= 24)
                & (b <= 195)
                & ((g - r) <= 52)
            )
            | (
                (r >= 165)
                & (g >= 188)
                & ((r - b) >= -12)
                & ((g - b) >= 22)
                & (b <= 214)
                & ((g - r) <= 58)
            )
        )
        full_gold_rib_mask = gold_rib_mask.copy()
        full_gold_rib_mask[:, :2] = False
        full_gold_rib_mask[:, -2:] = False
        green_head_mask = (g >= 205) & (r <= 172) & ((g - r) >= 22) & ((g - b) >= 10) & (b >= 80)
        cyan_mask = (b >= 198) & (g >= 165) & ((b - r) >= 28) & ((g - r) >= 8)
        pink_mask = (
            ((r >= 205) & (g >= 95) & ((r - g) >= 34) & (b >= 110) & (sat >= 42))
            | ((b >= 165) & (r >= 175) & (g >= 95) & (g <= 200) & ((r - g) >= 28) & ((b - g) >= 24) & (sat >= 42))
        )
        gold_mask = (
            (
                (r >= 210)
                & (g >= 186)
                & ((r - b) >= 50)
                & ((g - b) >= 44)
                & ((g - r) <= 12)
            )
            | (
                (r >= 176)
                & (g >= 202)
                & (b <= 188)
                & ((r - b) >= 20)
                & ((g - b) >= 52)
                & ((g - r) <= 68)
            )
        ) & (~green_head_mask)
        gold_chev_mask = (
            (r >= 208)
            & (g >= 195)
            & ((r - b) >= 40)
            & ((g - b) >= 36)
            & ((g - r) <= 14)
            & (~green_head_mask)
        )
        # Preserve silver notes washed by cyan hit-beams (b-r 33..72 with high R>=138,G>=180,B>=190) without picking up pure cyan beams (R<=70).
        washed_silver = (r >= 138) & (g >= 180) & (b >= 190) & (sat <= 72)
        silver_only_mask = (
            (((b >= 182) & (g >= 178) & (r >= 178) & (sat <= 40) & (~cyan_mask)) | washed_silver)
            & (~green_head_mask)
            & (~pink_mask)
            & (~gold_mask)
        )
        # Support default-03 white-core notes framed by colored borders & centered cyan chevrons.
        frame_lum = b + g + r
        white_body_mask = (frame_lum >= 540) & (sat <= 88) & (mn >= 135)

        # Restrict head/tap note bars away from judgment rim rows & border triangles.
        row_ok = self._tap_detect_rows[:, None]
        for m in (cyan_mask, green_head_mask, pink_mask, gold_mask, gold_chev_mask, silver_only_mask, white_body_mask):
            m &= row_ok
            m[:, :2] = False
            m[:, -2:] = False

        # Classify per-color runs separately so white simultaneous-chord lines never merge two notes!
        bars = self._extract_note_bars(
            cyan_mask=cyan_mask,
            green_head_mask=green_head_mask,
            pink_mask=pink_mask,
            gold_mask=gold_mask,
            silver_mask=silver_only_mask,
            green_ribbon_mask=full_green_mask,
            gold_ribbon_mask=full_gold_rib_mask,
            gold_chev_mask=gold_chev_mask,
            white_body_mask=white_body_mask,
            frame_lum=frame_lum,
        )

        # Extract green & gold hold/slide ribbon slices separately so gold notes/glow never hijack green holds.
        green_ribbons = self._extract_ribbon_slices(
            full_green_mask & self._ribbon_rows[:, None], scroll_k=scroll_k, lookahead_ms=lookahead_ms, is_gold=False
        )
        gold_ribbons = self._extract_ribbon_slices(
            full_gold_rib_mask & self._ribbon_rows[:, None], scroll_k=scroll_k, lookahead_ms=lookahead_ms, is_gold=True
        )
        ribbons = green_ribbons + gold_ribbons
        ribbons.sort(key=lambda s: s.y_px, reverse=True)
        return bars, ribbons

    def _find_horizontal_runs(
        self,
        row_mask: np.ndarray,
        max_gap: int = 2,
        min_fill: float = 0.60,
        min_width_cols: int | None = None,
    ) -> list[tuple[int, int, float]]:
        """Close tiny 1-2px gaps (note chevrons) and return (c_start, c_end_excl, raw_fill)."""
        w = row_mask.shape[0]
        if int(row_mask.sum()) < (min_width_cols or self._col_min_px):
            return []

        closed = row_mask.copy()
        if max_gap >= 1 and w >= 5:
            # Close interior 1-col or 2-col holes inside a solid note bar without merging distinct lanes.
            for k in range(1, max_gap + 1):
                if w > k + 1:
                    bridge = row_mask[:-k - 1] & row_mask[k + 1 :]
                    for step in range(1, k + 1):
                        closed[step : w - (k + 1 - step)] |= bridge

        min_w = self._col_min_px if min_width_cols is None else min_width_cols
        runs: list[tuple[int, int, float]] = []
        c = 0
        while c < w:
            if not closed[c]:
                c += 1
                continue
            c_end = c + 1
            while c_end < w and closed[c_end]:
                c_end += 1
            span = c_end - c
            if span >= min_w:
                raw_fill = float(row_mask[c:c_end].sum()) / float(span)
                if raw_fill >= min_fill:
                    runs.append((c, c_end, raw_fill))
            c = c_end
        return runs

    def _extract_note_bars(
        self,
        *,
        cyan_mask: np.ndarray,
        green_head_mask: np.ndarray,
        pink_mask: np.ndarray,
        gold_mask: np.ndarray,
        silver_mask: np.ndarray,
        green_ribbon_mask: np.ndarray | None = None,
        gold_ribbon_mask: np.ndarray | None = None,
        gold_chev_mask: np.ndarray | None = None,
        white_body_mask: np.ndarray | None = None,
        frame_lum: np.ndarray | None = None,
    ) -> list[DetectedNoteSegment]:
        # Run horizontal bar extraction strictly per note color family so simultaneous chord connectors
        # cannot bridge two distant blue/pink/green notes into a single bogus center bar.
        color_layers: tuple[tuple[VisionNoteKind, np.ndarray, float, int], ...] = (
            (VisionNoteKind.FLICK, pink_mask, 1.15, 1),
            (VisionNoteKind.HOLD_HEAD, green_head_mask, 1.10, 1),
            (VisionNoteKind.CRITICAL, gold_mask, 1.05, 1),
            (VisionNoteKind.TAP, cyan_mask, 1.00, 1),
            (VisionNoteKind.TAP, silver_mask, 0.92, 2),
        )
        cols_f = float(self.tf.rect_cols)
        segments: list[DetectedNoteSegment] = []

        for kind, layer_mask, weight, min_rows_override in color_layers:
            active_rows = np.where(layer_mask.sum(axis=1) >= self._col_min_px)[0]
            if active_rows.size == 0:
                continue

            clusters: list[dict[str, Any]] = []
            run_max_gap = 1 if layer_mask is pink_mask else 2
            for r in active_rows:
                r_int = int(r)
                raw_runs = self._find_horizontal_runs(
                    layer_mask[r_int], max_gap=run_max_gap, min_fill=0.62
                )
                # Fuse two horizontal fragments on the same row separated by a narrow sparkle hole
                # ONLY when both fall inside one already-established parent bar cluster.
                if len(raw_runs) >= 2:
                    fused_runs: list[tuple[int, int, float]] = [raw_runs[0]]
                    for nxt in raw_runs[1:]:
                        prv = fused_runs[-1]
                        if (nxt[0] - prv[1]) <= 6 and any(
                            r_int - cl["row_bot"] <= 2
                            and (kind != VisionNoteKind.HOLD_HEAD or (r_int - cl["row_top"]) <= 7)
                            and prv[0] >= cl["c0"] - 4
                            and nxt[1] <= cl["c1"] + 4
                            for cl in clusters
                        ):
                            fused_runs[-1] = (prv[0], nxt[1], 0.5 * (prv[2] + nxt[2]))
                        else:
                            fused_runs.append(nxt)
                    raw_runs = fused_runs
                for c0, c1, fill in raw_runs:
                    uc_new = 0.5 * (c0 + c1) / cols_f
                    uw_new = (c1 - c0) / cols_f
                    score = fill * weight
                    matched = None
                    for cl in reversed(clusters):
                        if r_int - cl["row_bot"] > 2:
                            continue
                        if kind == VisionNoteKind.HOLD_HEAD and (r_int - cl["row_top"]) > 7:
                            continue
                        if uw_new > max(0.36, 1.75 * cl["u_width"] + 0.08):
                            continue
                        overlap = min(cl["c1"], c1) - max(cl["c0"], c0)
                        if overlap >= 0.45 * min(cl["c1"] - cl["c0"], c1 - c0) and abs(uc_new - cl["u_center"]) <= 0.12:
                            matched = cl
                            break
                    if matched is None:
                        clusters.append(
                            {
                                "row_top": r_int,
                                "row_bot": r_int,
                                "c0_bot": c0,
                                "c1_bot": c1,
                                "c0": c0,
                                "c1": c1,
                                "u_center": uc_new,
                                "u_width": uw_new,
                                "widths": [uw_new],
                                "score_sum": score,
                                "rows": 1,
                            }
                        )
                    else:
                        matched["row_bot"] = r_int
                        matched["c0_bot"] = c0
                        matched["c1_bot"] = c1
                        matched["c0"] = int(round(0.4 * matched["c0"] + 0.6 * c0))
                        matched["c1"] = int(round(0.4 * matched["c1"] + 0.6 * c1))
                        matched["u_center"] = 0.5 * (matched["c0_bot"] + matched["c1_bot"]) / cols_f
                        matched["widths"].append(uw_new)
                        ws_sorted = sorted(matched["widths"])
                        matched["u_width"] = ws_sorted[len(ws_sorted) // 2]
                        matched["score_sum"] += score
                        matched["rows"] += 1

            for cl in clusters:
                rb = int(cl["row_bot"])
                rt = int(cl["row_top"])
                bar_h = rb - rt + 1
                max_bar_h = 15 if float(cl["u_width"]) >= 0.45 else 12
                if bar_h > max_bar_h:
                    # Reject vertical hit-flash beams & lane illumination pillars
                    continue
                if kind == VisionNoteKind.TAP and layer_mask is silver_mask and rb >= 42 and bar_h < 3:
                    # Reject razor-thin horizontal chord connector lines between simultaneous notes
                    continue
                req_rows = max(min_rows_override, 2 if rb > 18 else 1)
                if cl["rows"] < req_rows:
                    continue
                c0_b, c1_b = int(cl["c0_bot"]), int(cl["c1_bot"])
                seg_kind = kind
                if kind == VisionNoteKind.HOLD_HEAD and green_ribbon_mask is not None and rt >= 8:
                    pad_c0 = max(0, c0_b - 5)
                    pad_c1 = min(self.tf.rect_cols, c1_b + 5)
                    r_ab0, r_ab1 = max(0, rt - 9), max(0, rt - 1)
                    r_bl0, r_bl1 = min(self.tf.rect_rows, rb + 2), min(self.tf.rect_rows, rb + 11)
                    above_frac = (
                        float(green_ribbon_mask[r_ab0:r_ab1, pad_c0:pad_c1].mean())
                        if r_ab1 > r_ab0 and pad_c1 > pad_c0
                        else 0.0
                    )
                    below_frac = (
                        float(green_ribbon_mask[r_bl0:r_bl1, pad_c0:pad_c1].mean())
                        if r_bl1 > r_bl0 and pad_c1 > pad_c0
                        else 0.0
                    )
                    diag_above = above_frac
                    if r_ab1 > r_ab0 and pad_c1 > pad_c0:
                        shift_px = max(8, min(16, (c1_b - c0_b) // 2 + 4))
                        for shift in (-shift_px, shift_px):
                            sc0 = max(0, pad_c0 + shift)
                            sc1 = min(self.tf.rect_cols, pad_c1 + shift)
                            if sc1 > sc0:
                                diag_above = max(diag_above, float(green_ribbon_mask[r_ab0:r_ab1, sc0:sc1].mean()))
                    if below_frac >= 0.28 and diag_above <= 0.14:
                        seg_kind = VisionNoteKind.HOLD_TAIL
                    elif below_frac >= 0.24 and diag_above >= 0.18:
                        continue
                elif kind == VisionNoteKind.CRITICAL and gold_ribbon_mask is not None and rt >= 8:
                    # Check first for a raised '^' gold chevron above CRITICAL bar (tolerance for 3D edge parallax).
                    center_c = (c0_b + c1_b) // 2
                    bar_span = max(1, c1_b - c0_b)
                    pad_ch = max(17, min(26, int(round(0.55 * bar_span))))
                    ch_r0, ch_r1 = max(0, rt - 15), max(0, rt - 2)
                    ch_c0 = max(0, center_c - pad_ch)
                    ch_c1 = min(self.tf.rect_cols, center_c + pad_ch + 1)
                    is_gold_chev = False
                    if ch_r1 > ch_r0 and ch_c1 > ch_c0:
                        chev_src = gold_chev_mask if gold_chev_mask is not None else gold_mask
                        chev_sub = chev_src[ch_r0:ch_r1, ch_c0:ch_c1]
                        row_counts = chev_sub.sum(axis=1)
                        chev_rows = int((row_counts >= 4).sum())
                        chev_px = int(chev_sub.sum())
                        max_row_w = int(row_counts.max()) if row_counts.size else 0
                        gap_sub = gold_mask[max(0, rt - 2) : rt, ch_c0:ch_c1]
                        has_gap = int(gap_sub.sum()) <= 6 if gap_sub.size else False
                        edge_hit = int(chev_sub[:, 0].sum()) + int(chev_sub[:, -1].sum())
                        _, chev_xs = np.where(chev_sub)
                        centered = (
                            chev_xs.size > 0
                            and abs((ch_c0 + float(chev_xs.mean())) - center_c)
                            <= max(6.0, 0.28 * bar_span)
                        )
                        if (
                            chev_rows >= 2
                            and chev_px >= 14
                            and has_gap
                            and edge_hit == 0
                            and centered
                            and max_row_w <= min(26, int(round(bar_span * 0.72)))
                        ):
                            is_gold_chev = True
                    if is_gold_chev:
                        seg_kind = VisionNoteKind.FLICK
                    else:
                        pad_c0 = max(0, c0_b - 5)
                        pad_c1 = min(self.tf.rect_cols, c1_b + 5)
                        band_w = max(1, pad_c1 - pad_c0)
                        ab_r0, ab_r1 = max(0, rt - 10), max(0, rt - 1)
                        ab_sub = gold_ribbon_mask[ab_r0:ab_r1, pad_c0:pad_c1]
                        bl_sub = gold_ribbon_mask[min(self.tf.rect_rows, rb + 2) : min(self.tf.rect_rows, rb + 11), pad_c0:pad_c1]
                        min_cov_cols = max(2, int(0.25 * band_w))
                        above_frac = float(ab_sub.mean()) if ab_sub.size else 0.0
                        above_rows = int((ab_sub.sum(axis=1) >= min_cov_cols).sum()) if ab_sub.size else 0
                        diag_above = above_frac
                        diag_above_rows = above_rows
                        if ab_r1 > ab_r0:
                            max_sh = max(8, int(round(0.14 * self.tf.rect_cols)))
                            for sh_px in range(-max_sh, max_sh + 1, 4):
                                if sh_px == 0:
                                    continue
                                sc0 = max(0, pad_c0 + sh_px)
                                sc1 = min(self.tf.rect_cols, pad_c1 + sh_px)
                                if (sc1 - sc0) < max(4, band_w // 2):
                                    continue
                                sh_sub = gold_ribbon_mask[ab_r0:ab_r1, sc0:sc1]
                                sh_frac = float(sh_sub.mean())
                                if sh_frac > diag_above:
                                    diag_above = sh_frac
                                    diag_above_rows = int((sh_sub.sum(axis=1) >= max(2, int(0.25 * (sc1 - sc0)))).sum())
                        below_frac = float(bl_sub.mean()) if bl_sub.size else 0.0
                        below_rows = int((bl_sub.sum(axis=1) >= min_cov_cols).sum()) if bl_sub.size else 0
                        if below_frac >= 0.34 and below_rows >= 4 and diag_above <= 0.16:
                            seg_kind = VisionNoteKind.HOLD_TAIL
                        elif below_frac >= 0.25 and below_rows >= 4 and diag_above >= 0.25 and diag_above_rows >= 4:
                            continue
                        elif diag_above >= 0.36 and diag_above_rows >= 4 and below_frac <= 0.16:
                            seg_kind = VisionNoteKind.HOLD_HEAD
                y_mid = 0.5 * (float(self.tf.row_ys[rt]) + float(self.tf.row_ys[rb]))
                s_mid = self.tf.linearize_y(y_mid)
                u_left = c0_b / cols_f
                u_right = c1_b / cols_f
                cand = DetectedNoteSegment(
                    row_top=rt,
                    row_bot=rb,
                    y_px=y_mid,
                    s_val=s_mid,
                    u_left=u_left,
                    u_right=u_right,
                    u_center=0.5 * (u_left + u_right),
                    u_width=max(0.01, u_right - u_left),
                    kind=seg_kind,
                    score=float(cl["score_sum"] / max(1, cl["rows"])),
                    is_gold=(kind == VisionNoteKind.CRITICAL),
                )
                # Suppress silver rim echo & chord connector bridges between two other note bars
                if kind == VisionNoteKind.TAP and layer_mask is silver_mask:
                    if any(
                        abs(prev.row_bot - cand.row_bot) <= 4
                        and abs(prev.u_center - cand.u_center) <= 0.10
                        for prev in segments
                    ):
                        continue
                    same_row_neighbors = [
                        prev for prev in segments if abs(prev.row_bot - cand.row_bot) <= 4
                    ]
                    if bar_h <= 2 and (
                        any(p.u_center < cand.u_center for p in same_row_neighbors)
                        and any(p.u_center > cand.u_center for p in same_row_neighbors)
                    ):
                        continue
                # Suppress cyan rim echoes coinciding with already-extracted non-TAP notes
                if kind == VisionNoteKind.TAP and layer_mask is cyan_mask:
                    if any(
                        prev.kind != VisionNoteKind.TAP
                        and abs(prev.row_bot - cand.row_bot) <= 5
                        and abs(prev.u_center - cand.u_center) <= 0.11
                        for prev in segments
                    ):
                        continue
                # Suppress rainbow PERFECT/GREAT/GOOD center text falsely tripping pink FLICK mask
                if seg_kind == VisionNoteKind.FLICK:
                    y_frac = cand.y_px / float(self.tf.frame_height)
                    if 0.41 <= cand.u_center <= 0.59 and cand.u_width <= 0.19 and 0.58 <= y_frac <= 0.72:
                        continue
                # Suppress narrower CRITICAL sub-shards carved out of an overlapping wide HOLD/FLICK bar
                if cand.kind == VisionNoteKind.CRITICAL and any(
                    prev.kind in (VisionNoteKind.HOLD_HEAD, VisionNoteKind.HOLD_TAIL, VisionNoteKind.FLICK)
                    and cand.u_width < 0.78 * prev.u_width
                    and (min(cand.row_bot, prev.row_bot) - max(cand.row_top, prev.row_top)) >= -1
                    and (min(cand.u_right, prev.u_right) - max(cand.u_left, prev.u_left)) >= 0.45 * cand.u_width
                    for prev in segments
                ):
                    continue
                if cand.kind in (VisionNoteKind.HOLD_HEAD, VisionNoteKind.HOLD_TAIL, VisionNoteKind.FLICK):
                    segments = [
                        prev
                        for prev in segments
                        if not (
                            prev.kind == VisionNoteKind.CRITICAL
                            and prev.u_width < 0.78 * cand.u_width
                            and (min(cand.row_bot, prev.row_bot) - max(cand.row_top, prev.row_top)) >= -1
                            and (min(cand.u_right, prev.u_right) - max(cand.u_left, prev.u_left)) >= 0.45 * prev.u_width
                        )
                    ]
                segments.append(cand)

        if white_body_mask is not None:
            segments.extend(
                self._extract_white_core_bars(
                    white_body_mask=white_body_mask,
                    existing=segments,
                    pink_mask=pink_mask,
                    gold_mask=gold_mask,
                    green_head_mask=green_head_mask,
                    green_ribbon_mask=green_ribbon_mask,
                    frame_lum=frame_lum,
                )
            )

        # Promote & suppress raised '^' chevron sub-clusters above wide Gold Critical bars
        crit_bars = [s for s in segments if s.kind == VisionNoteKind.CRITICAL]
        if len(crit_bars) >= 2:
            suppressed_crit: set[int] = set()
            for idx, upper in enumerate(segments):
                if upper.kind != VisionNoteKind.CRITICAL:
                    continue
                for lower in crit_bars:
                    if lower is upper:
                        continue
                    if (
                        2 <= (lower.row_top - upper.row_bot) <= 15
                        and upper.u_width <= min(0.26, lower.u_width * 0.72)
                        and abs(upper.u_center - lower.u_center) <= 0.12
                    ):
                        lower.kind = VisionNoteKind.FLICK
                        suppressed_crit.add(idx)
                        break
            if suppressed_crit:
                segments = [s for idx, s in enumerate(segments) if idx not in suppressed_crit]

        # Suppress raised '^' chevron sub-clusters above a wider FLICK bar on the same lane
        flick_bars = [s for s in segments if s.kind == VisionNoteKind.FLICK]
        if len(flick_bars) >= 2:
            suppressed: set[int] = set()
            for idx, upper in enumerate(segments):
                if upper.kind != VisionNoteKind.FLICK:
                    continue
                upper_h = upper.row_bot - upper.row_top + 1
                for lower in flick_bars:
                    if lower is upper:
                        continue
                    if (
                        upper_h <= 5
                        and 2 <= (lower.row_top - upper.row_bot) <= 13
                        and upper.u_width <= min(0.24, lower.u_width * 0.72)
                        and abs(upper.u_center - lower.u_center) <= 0.10
                    ):
                        suppressed.add(idx)
                        break
            if suppressed:
                segments = [s for idx, s in enumerate(segments) if idx not in suppressed]

        segments.sort(key=lambda s: s.y_px, reverse=True)
        return segments

    def _extract_white_core_bars(
        self,
        *,
        white_body_mask: np.ndarray,
        existing: list[DetectedNoteSegment],
        pink_mask: np.ndarray,
        gold_mask: np.ndarray,
        green_head_mask: np.ndarray,
        green_ribbon_mask: np.ndarray | None,
        frame_lum: np.ndarray | None,
    ) -> list[DetectedNoteSegment]:
        """Extract white-core colored-rim notes (default-03 skin) while rejecting beams/chord lines."""
        active_rows = np.where(white_body_mask.sum(axis=1) >= self._col_min_px)[0]
        if active_rows.size == 0:
            return []

        cols_f = float(self.tf.rect_cols)
        clusters: list[dict[str, Any]] = []
        for r in active_rows:
            r_int = int(r)
            for c0, c1, fill in self._find_horizontal_runs(
                white_body_mask[r_int], max_gap=4, min_fill=0.58
            ):
                uc_new = 0.5 * (c0 + c1) / cols_f
                uw_new = (c1 - c0) / cols_f
                matched = None
                for cl in reversed(clusters):
                    if r_int - cl["row_bot"] > 2:
                        continue
                    if uw_new > max(0.36, 1.75 * cl["u_width"] + 0.08):
                        continue
                    overlap = min(cl["c1"], c1) - max(cl["c0"], c0)
                    if overlap >= 0.45 * min(cl["c1"] - cl["c0"], c1 - c0) and abs(uc_new - cl["u_center"]) <= 0.12:
                        matched = cl
                        break
                if matched is None:
                    clusters.append(
                        {
                            "row_top": r_int,
                            "row_bot": r_int,
                            "c0": c0,
                            "c1": c1,
                            "c0_bot": c0,
                            "c1_bot": c1,
                            "u_center": uc_new,
                            "u_width": uw_new,
                            "widths": [uw_new],
                            "score_sum": fill * 0.96,
                            "rows": 1,
                        }
                    )
                else:
                    matched["row_bot"] = r_int
                    matched["c0_bot"] = c0
                    matched["c1_bot"] = c1
                    matched["c0"] = int(round(0.4 * matched["c0"] + 0.6 * c0))
                    matched["c1"] = int(round(0.4 * matched["c1"] + 0.6 * c1))
                    matched["u_center"] = 0.5 * (matched["c0_bot"] + matched["c1_bot"]) / cols_f
                    matched["widths"].append(uw_new)
                    ws_sorted = sorted(matched["widths"])
                    matched["u_width"] = ws_sorted[len(ws_sorted) // 2]
                    matched["score_sum"] += fill * 0.96
                    matched["rows"] += 1

        max_bar_h = max(6, int(round(0.085 * self.tf.rect_rows)))
        extracted: list[DetectedNoteSegment] = []
        for cl in clusters:
            rt = int(cl["row_top"])
            rb = int(cl["row_bot"])
            bar_h = rb - rt + 1
            if bar_h < 2 or bar_h > max_bar_h or cl["rows"] < 2:
                continue
            c0_b, c1_b = int(cl["c0_bot"]), int(cl["c1_bot"])
            if c1_b <= c0_b:
                continue
            u_left = c0_b / cols_f
            u_right = c1_b / cols_f
            u_center = 0.5 * (u_left + u_right)
            u_width = max(0.01, u_right - u_left)
            row_mid = 0.5 * (rt + rb)

            duplicate = False
            for prev in existing:
                prev_mid = 0.5 * (prev.row_top + prev.row_bot)
                if abs(row_mid - prev_mid) > 4.0:
                    continue
                ov = min(u_right, prev.u_right) - max(u_left, prev.u_left)
                if ov >= 0.40 * min(u_width, prev.u_width) or abs(u_center - prev.u_center) <= 0.10:
                    duplicate = True
                    break
            if duplicate:
                continue

            if frame_lum is not None:
                lum_in = float(frame_lum[rt : rb + 1, c0_b:c1_b].mean())
                bg_vals: list[float] = []
                if rt >= 3:
                    bg_vals.append(float(frame_lum[max(0, rt - 4) : max(1, rt - 1), c0_b:c1_b].mean()))
                if rb + 3 < self.tf.rect_rows:
                    bg_vals.append(float(frame_lum[rb + 2 : min(self.tf.rect_rows, rb + 5), c0_b:c1_b].mean()))
                if bg_vals and (lum_in - min(bg_vals)) < 85.0:
                    continue

            ring_r0 = max(0, rt - 2)
            ring_r1 = min(self.tf.rect_rows, rb + 3)
            ring_c0 = max(0, c0_b - 3)
            ring_c1 = min(self.tf.rect_cols, c1_b + 3)
            ring_area = max(1, (ring_r1 - ring_r0) * (ring_c1 - ring_c0) - (rb - rt + 1) * (c1_b - c0_b))
            counts = {
                VisionNoteKind.FLICK: int(pink_mask[ring_r0:ring_r1, ring_c0:ring_c1].sum()),
                VisionNoteKind.CRITICAL: int(gold_mask[ring_r0:ring_r1, ring_c0:ring_c1].sum()),
                VisionNoteKind.HOLD_HEAD: int(green_head_mask[ring_r0:ring_r1, ring_c0:ring_c1].sum()),
            }
            ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)
            seg_kind = VisionNoteKind.TAP
            if ranked[0][1] >= max(2, int(round(0.05 * ring_area))) and ranked[0][1] >= 1.35 * ranked[1][1]:
                seg_kind = ranked[0][0]

            if seg_kind == VisionNoteKind.HOLD_HEAD and green_ribbon_mask is not None and rt >= 8:
                r_ab0, r_ab1 = max(0, rt - 9), max(0, rt - 1)
                r_bl0, r_bl1 = min(self.tf.rect_rows, rb + 2), min(self.tf.rect_rows, rb + 11)
                above_frac = float(green_ribbon_mask[r_ab0:r_ab1, c0_b:c1_b].mean()) if r_ab1 > r_ab0 else 0.0
                below_frac = float(green_ribbon_mask[r_bl0:r_bl1, c0_b:c1_b].mean()) if r_bl1 > r_bl0 else 0.0
                if below_frac >= 0.28 and above_frac <= 0.14:
                    seg_kind = VisionNoteKind.HOLD_TAIL

            y_mid = 0.5 * (float(self.tf.row_ys[rt]) + float(self.tf.row_ys[rb]))
            extracted.append(
                DetectedNoteSegment(
                    row_top=rt,
                    row_bot=rb,
                    y_px=y_mid,
                    s_val=self.tf.linearize_y(y_mid),
                    u_left=u_left,
                    u_right=u_right,
                    u_center=u_center,
                    u_width=u_width,
                    kind=seg_kind,
                    score=float(cl["score_sum"] / max(1, cl["rows"])),
                    is_gold=(seg_kind == VisionNoteKind.CRITICAL),
                )
            )
        return extracted

    def _extract_ribbon_slices(
        self,
        rib_mask: np.ndarray,
        scroll_k: float | None = None,
        lookahead_ms: float = 46.0,
        is_gold: bool = False,
    ) -> list[DetectedNoteSegment]:
        """Extract green/gold hold/slide ribbon segments in a narrow speed-invariant lookahead band."""
        cols_f = float(self.tf.rect_cols)
        if scroll_k is not None and scroll_k > 0.0005:
            s_look = -float(scroll_k) * max(25.0, min(90.0, float(lookahead_ms)))
            y_look = (self.tf.spec.y_judg_frac + self.tf.spec.log_offset_frac) * math.exp(
                s_look
            ) - self.tf.spec.log_offset_frac
            y_look = max(0.54, min(0.695, y_look))
            primary_rows = np.where(
                (self.tf.row_y_fracs >= y_look - 0.055) & (self.tf.row_y_fracs <= y_look + 0.055)
            )[0]
        else:
            primary_rows = np.where((self.tf.row_y_fracs >= 0.54) & (self.tf.row_y_fracs <= 0.68))[0]
        if primary_rows.size < 4:
            primary_rows = np.where(self._ribbon_rows)[0]
        if primary_rows.size == 0:
            return []

        lower_fallback_rows = np.where(
            (self.tf.row_y_fracs >= 0.655) & (self.tf.row_y_fracs <= 0.745)
        )[0]
        min_rib_cols = max(12, int(round(0.11 * self.tf.rect_cols)))

        def _scan_band(band_rows: np.ndarray) -> list[DetectedNoteSegment]:
            if band_rows.size == 0:
                return []
            slice_mask = rib_mask[band_rows, :]
            col_votes = slice_mask.sum(axis=0)
            min_votes = max(2, int(round(band_rows.size * 0.25)))
            cols_active = col_votes >= min_votes
            runs = self._find_horizontal_runs(cols_active, max_gap=2, min_fill=0.52, min_width_cols=min_rib_cols)
            if not runs:
                return []
            band_slices: list[DetectedNoteSegment] = []
            min_sub_rows = max(3, int(round(band_rows.size * 0.30)))
            for c0, c1, fill in runs:
                sub = slice_mask[:, c0:c1]
                active_sub_rows = np.where(sub.sum(axis=1) >= max(2, (c1 - c0) // 4))[0]
                if active_sub_rows.size < min_sub_rows:
                    continue
                bot_r = int(band_rows[int(active_sub_rows[-1])])
                top_r = int(band_rows[int(active_sub_rows[0])])
                if (bot_r - top_r + 1) < 4:
                    continue
                weights = sub.sum(axis=0).astype(np.float64)
                if weights.sum() > 0:
                    uc = (c0 + float((np.arange(c1 - c0) * weights).sum() / weights.sum()) + 0.5) / cols_f
                else:
                    uc = 0.5 * (c0 + c1) / cols_f
                band_slices.append(
                    DetectedNoteSegment(
                        row_top=top_r,
                        row_bot=bot_r,
                        y_px=float(self.tf.row_ys[bot_r]),
                        s_val=float(self.tf.row_ss[bot_r]),
                        u_left=c0 / cols_f,
                        u_right=c1 / cols_f,
                        u_center=uc,
                        u_width=(c1 - c0) / cols_f,
                        kind=VisionNoteKind.HOLD_RIBBON,
                        score=fill,
                        is_gold=is_gold,
                    )
                )
            return band_slices

        slices = _scan_band(primary_rows)
        if not slices and lower_fallback_rows.size >= 4:
            slices = _scan_band(lower_fallback_rows)
        slices.sort(key=lambda s: s.y_px, reverse=True)
        return slices


def _fit_scroll_k(
    obs: list[tuple[float, float, float]],
    *,
    min_dt_ms: float = 95.0,
    min_r2: float = 0.980,
) -> tuple[float, float, float] | None:
    """Fit ds/dt_dev over recent track observations; returns (slope_k, dt_dev_ms, r2) or None."""
    if len(obs) < 5:
        return None
    dt_dev = obs[-1][1] - obs[0][1]
    if dt_dev < min_dt_ms:
        return None
    ts_arr = np.array([o[1] for o in obs], dtype=np.float64)
    ss_arr = np.array([o[2] for o in obs], dtype=np.float64)
    slope_k, intercept_k = np.polyfit(ts_arr, ss_arr, 1)
    if not (0.00055 <= slope_k <= 0.0095):
        return None
    preds_k = slope_k * ts_arr + intercept_k
    ss_res = float(np.sum((ss_arr - preds_k) ** 2))
    ss_tot = float(np.sum((ss_arr - np.mean(ss_arr)) ** 2))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 0.0
    if r2 < min_r2:
        return None
    return float(slope_k), float(dt_dev), float(r2)


@dataclass
class _TrackedNote:
    track_id: int
    kind: VisionNoteKind
    u_center: float
    u_width: float
    last_ts_ms: float
    last_dev_ts_ms: float
    last_y_px: float
    last_s: float
    first_s: float = 0.0
    first_dev_ts_ms: float = 0.0
    obs: deque[tuple[float, float, float]] = field(default_factory=lambda: deque(maxlen=16))  # (render_ms, dev_ms, s)
    committed_hit_ms: float | None = None
    fired: bool = False
    was_critical: bool = False
    is_gold: bool = False


@dataclass
class _ActiveHold:
    hold_id: int
    contact: int
    u_curr: float
    x_ctrl: int
    y_ctrl: int
    key_index: int | None
    started_ms: float
    last_seen_ms: float
    had_ribbon: bool = False
    u_span_left: float = 0.0
    u_span_right: float = 1.0
    is_gold: bool = False


@dataclass
class _DispatchAction:
    trigger_ts_ms: float
    seq: int
    kind: str  # "down" | "move" | "up" | "flick_swipe" | "key_down" | "key_up"
    contact: int = 0
    x: int = 0
    y: int = 0
    dx: int = 0
    dy: int = 0
    keycode: int = 0
    note_track_id: int = -1


class _DispatchThread:
    """Sub-millisecond precision heap scheduler for non-blocking touch/key execution."""

    def __init__(
        self,
        touch_backend: TouchBackend | None,
        keyboard_backend: KeyboardBackend | None,
        clock_ms: Callable[[], float],
        sleep_fn: Callable[[float], None],
        touch_pressure: int = 128,
    ) -> None:
        self._touch = touch_backend
        self._kb = keyboard_backend
        self._clock_ms = clock_ms
        self._sleep_fn = sleep_fn
        self._touch_pressure = int(touch_pressure)
        self._io_lock = threading.Lock()
        self._lock = threading.Condition()
        self._heap: list[tuple[float, int, _DispatchAction]] = []
        self._seq = 0
        self._stopped = False
        self._free_at_ms: list[float] = [float("-inf")] * 10
        self._down_contacts: set[int] = set()
        self._active_key_refs: dict[int, int] = {}
        self._thread = threading.Thread(target=self._run_loop, name="mrf-dispatch", daemon=True)
        self._thread.start()

    def allocate_contact(self, start_ms: float, end_ms: float, cooldown_ms: float = 12.0) -> int | None:
        with self._lock:
            for idx in range(len(self._free_at_ms)):
                if self._free_at_ms[idx] <= start_ms:
                    self._free_at_ms[idx] = max(start_ms, end_ms) + cooldown_ms
                    return idx
            # Fallback: reuse earliest expiring contact above current time
            best = min(range(len(self._free_at_ms)), key=lambda i: self._free_at_ms[i])
            self._free_at_ms[best] = max(start_ms, end_ms) + cooldown_ms
            return best

    def schedule(self, action: _DispatchAction) -> None:
        with self._lock:
            self._seq += 1
            action.seq = self._seq
            heapq.heappush(self._heap, (action.trigger_ts_ms, action.seq, action))
            self._lock.notify_all()

    def release_contact_at(self, contact: int, free_at_ms: float) -> None:
        with self._lock:
            self._free_at_ms[contact] = free_at_ms

    def immediate_touch_down(self, contact: int, x: int, y: int) -> None:
        with self._lock:
            self._free_at_ms[contact] = float("inf")
        if self._touch is not None:
            with self._io_lock:
                self._touch.touch_down(contact, x, y, pressure=self._touch_pressure)

    def immediate_touch_move(self, contact: int, x: int, y: int) -> None:
        if self._touch is not None:
            with self._io_lock:
                self._touch.touch_move(contact, x, y, pressure=self._touch_pressure)

    def immediate_touch_up(self, contact: int, cooldown_ms: float = 12.0) -> None:
        if self._touch is not None:
            with self._io_lock:
                self._touch.touch_up(contact)
        with self._lock:
            self._free_at_ms[contact] = self._clock_ms() + cooldown_ms

    def immediate_key_down(self, keycode: int) -> None:
        with self._lock:
            count = self._active_key_refs.get(keycode, 0)
            self._active_key_refs[keycode] = count + 1
            should_send = count == 0
        if should_send and self._kb is not None:
            with self._io_lock:
                self._kb.key_down(keycode)

    def immediate_key_up(self, keycode: int) -> None:
        with self._lock:
            count = self._active_key_refs.get(keycode, 0)
            if count <= 1:
                self._active_key_refs.pop(keycode, None)
                should_send = count == 1
            else:
                self._active_key_refs[keycode] = count - 1
                should_send = False
        if should_send and self._kb is not None:
            with self._io_lock:
                self._kb.key_up(keycode)

    def _exec_action(self, act: _DispatchAction) -> None:
        if act.kind == "down" and self._touch is not None:
            with self._io_lock:
                if act.contact in self._down_contacts:
                    self._touch.touch_up(act.contact)
                self._touch.touch_down(act.contact, act.x, act.y, pressure=self._touch_pressure)
                self._down_contacts.add(act.contact)
        elif act.kind == "move" and self._touch is not None:
            with self._io_lock:
                if act.contact in self._down_contacts:
                    self._touch.touch_move(act.contact, act.x, act.y, pressure=self._touch_pressure)
        elif act.kind == "up" and self._touch is not None:
            with self._io_lock:
                if act.contact in self._down_contacts:
                    self._touch.touch_up(act.contact)
                    self._down_contacts.discard(act.contact)
        elif act.kind == "key_down":
            self.immediate_key_down(act.keycode)
        elif act.kind == "key_up":
            self.immediate_key_up(act.keycode)

    def _run_loop(self) -> None:
        while True:
            act: _DispatchAction | None = None
            with self._lock:
                while not self._stopped and not self._heap:
                    self._lock.wait(timeout=0.05)
                if self._stopped:
                    return
                trig_ms, _, peek_act = self._heap[0]
                now_ms = self._clock_ms()
                rem_ms = trig_ms - now_ms
                if rem_ms <= 0.6:
                    _, _, act = heapq.heappop(self._heap)
                else:
                    self._lock.wait(timeout=max(0.0005, (rem_ms - 1.2) / 1000.0))
            if act is not None:
                try:
                    self._exec_action(act)
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._stopped = True
            self._heap.clear()
            self._lock.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)


class VisionAutoPlayer:
    """Real-time vision auto-play engine for arbitrary songs on Android (touch) & Win32 (keyboard)."""

    def __init__(
        self,
        capture: FastFrameCapture,
        touch_backend: TouchBackend | None = None,
        keyboard_backend: KeyboardBackend | None = None,
        keyboard_mapping: KeyboardMapping | None = None,
        config: VisionPlaybackConfig | None = None,
        highway_spec: HighwaySpec | None = None,
        humanization: HumanizationConfig | None = None,
        ctrl_size: tuple[int, int] = (1280, 720),
        clock_ms: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.capture = capture
        self.touch_backend = touch_backend
        self.keyboard_backend = keyboard_backend
        self.keyboard_mapping = keyboard_mapping or KeyboardMapping()
        self.config = config or VisionPlaybackConfig()
        self.spec = highway_spec or get_highway_spec(self.config.game)
        self.humanization = humanization or HumanizationConfig(enabled=False)
        self.ctrl_size = ctrl_size
        self.clock_ms = clock_ms or (lambda: time.perf_counter() * 1000.0)
        self.sleep_fn = sleep_fn or time.sleep
        self._rng = random.Random(self.humanization.seed) if self.humanization.enabled else None

    def _effective_ctrl_size(self, packet: FramePacket) -> tuple[int, int]:
        if packet.raw_width > 0 and packet.raw_height > 0:
            if self.touch_backend is None and self.keyboard_backend is not None:
                return compute_scaled_controller_size(packet.raw_width, packet.raw_height, 720)
            cw, ch = compute_scaled_controller_size(packet.raw_width, packet.raw_height, 720)
            if self.ctrl_size == (1280, 720) or min(self.ctrl_size) == 720:
                return cw, ch
        return self.ctrl_size

    def run(
        self,
        stop_event: threading.Event | None = None,
        stopping_fn: Callable[[], bool] | None = None,
        progress_cb: Callable[[VisionPlaybackResult], None] | None = None,
    ) -> VisionPlaybackResult:
        """Run end-to-end visual detection, tracking, and live touch/keyboard hitting."""
        dispatcher = _DispatchThread(
            touch_backend=self.touch_backend,
            keyboard_backend=self.keyboard_backend,
            clock_ms=self.clock_ms,
            sleep_fn=self.sleep_fn,
            touch_pressure=self.config.touch_pressure,
        )

        transforms: dict[tuple[int, int], tuple[HighwayTransform, VisionNoteDetector]] = {}
        tracks: list[_TrackedNote] = []
        active_holds: list[_ActiveHold] = []
        recent_fired: deque[tuple[float, float, VisionNoteKind, float]] = deque(maxlen=64)  # (u_center, hit_ms, kind, u_width)
        offset_hist: deque[tuple[float, float]] = deque(maxlen=900)
        clock_buckets: deque[tuple[float, float]] = deque(maxlen=24)
        clock_bucket_min: tuple[float, float] | None = None
        clock_bucket_count = 0
        clock_drift_slope = 0.0
        recent_hold_ends: deque[tuple[float, float]] = deque(maxlen=16)  # (u_curr, end_ts_ms)
        recent_track_k: dict[int, tuple[float, float]] = {}  # track_id -> (t_dev_ms, slope_k)
        scroll_k_locked = False
        scroll_k = self.spec.default_scroll_k

        next_track_id = 1
        next_hold_id = 1
        seq = 0
        frames_processed = 0
        taps_dispatched = 0
        flicks_dispatched = 0
        holds_started = 0

        phase = "waiting"  # waiting -> playing -> done
        start_wall_ms = self.clock_ms()
        play_start_ms: float | None = None
        last_active_ms: float | None = None
        no_life_since_ms: float | None = None
        last_frame_ts_ms: float = start_wall_ms
        waiting_active_streak = 0
        playing_seen_notes = False
        min_play_before_end_ms = 12000.0
        min_active_streak_frames = max(1, int(self.config.min_active_streak_frames))

        def _should_stop() -> bool:
            if stop_event is not None and stop_event.is_set():
                return True
            if stopping_fn is not None and stopping_fn():
                return True
            return False

        try:
            self.capture.start()

            while True:
                if _should_stop():
                    return VisionPlaybackResult(
                        completed=False,
                        aborted=True,
                        reason="stopped",
                        frames_processed=frames_processed,
                        taps_dispatched=taps_dispatched,
                        flicks_dispatched=flicks_dispatched,
                        holds_started=holds_started,
                        estimated_scroll_k=scroll_k,
                    )

                now_ms = self.clock_ms()
                if (now_ms - start_wall_ms) > self.config.max_song_duration_s * 1000.0:
                    return VisionPlaybackResult(
                        completed=True,
                        reason="max_duration_reached",
                        frames_processed=frames_processed,
                        taps_dispatched=taps_dispatched,
                        flicks_dispatched=flicks_dispatched,
                        holds_started=holds_started,
                        estimated_scroll_k=scroll_k,
                    )

                item = self.capture.wait_for_frame(timeout_s=0.10, after_seq=seq)
                if item is None:
                    now_ms = self.clock_ms()
                    if phase == "waiting" and (now_ms - start_wall_ms) > self.config.wait_start_timeout_s * 1000.0:
                        return VisionPlaybackResult(
                            completed=False,
                            reason="wait_start_timeout",
                            frames_processed=frames_processed,
                            error="Timed out waiting for live highway frames.",
                        )
                    continue

                seq, packet = item
                frames_processed += 1
                frame_bgr = packet.bgr
                t_frame = packet.capture_ts_ms
                use_dev_clock = packet.device_ts_ms > 0.0
                t_dev = packet.device_ts_ms if use_dev_clock else t_frame
                if use_dev_clock:
                    raw_off = t_frame - packet.device_ts_ms
                    offset_hist.append((t_dev, raw_off))
                    if clock_bucket_min is None or raw_off < clock_bucket_min[1]:
                        clock_bucket_min = (t_dev, raw_off)
                    clock_bucket_count += 1
                    if clock_bucket_count >= 90:
                        if clock_bucket_min is not None:
                            clock_buckets.append(clock_bucket_min)
                        clock_bucket_min = None
                        clock_bucket_count = 0
                        if len(clock_buckets) >= 3:
                            slopes: list[float] = []
                            b_list = list(clock_buckets)
                            for bi_idx in range(len(b_list)):
                                t_bi, o_bi = b_list[bi_idx]
                                for bj_idx in range(bi_idx + 1, len(b_list)):
                                    t_bj, o_bj = b_list[bj_idx]
                                    dt_b = t_bj - t_bi
                                    if dt_b >= 5000.0:
                                        slopes.append((o_bj - o_bi) / dt_b)
                            if slopes:
                                med_slope = float(np.median(np.array(slopes, dtype=np.float64)))
                                clock_drift_slope = max(-0.0005, min(0.0005, med_slope))
                    min_clock_offset_ms = min(
                        off_i + clock_drift_slope * (t_dev - t_dev_i) for t_dev_i, off_i in offset_hist
                    )
                    t_render_ms = packet.device_ts_ms + min_clock_offset_ms
                else:
                    min_clock_offset_ms = 0.0
                    t_render_ms = t_frame
                last_frame_ts_ms = t_frame
                fh, fw = frame_bgr.shape[:2]
                if (fw, fh) not in transforms:
                    tf = HighwayTransform(fw, fh, self.spec)
                    transforms[(fw, fh)] = (tf, VisionNoteDetector(tf))
                tf, detector = transforms[(fw, fh)]
                ctrl_w, ctrl_h = self._effective_ctrl_size(packet)

                hw_state = detect_highway_state(frame_bgr, self.spec)

                if phase == "waiting":
                    if hw_state == "active":
                        waiting_active_streak += 1
                        if waiting_active_streak >= min_active_streak_frames:
                            phase = "playing"
                            play_start_ms = t_frame
                            last_active_ms = t_frame
                            no_life_since_ms = None
                    else:
                        waiting_active_streak = 0
                        if (t_frame - start_wall_ms) > self.config.wait_start_timeout_s * 1000.0:
                            return VisionPlaybackResult(
                                completed=False,
                                reason="wait_start_timeout",
                                frames_processed=frames_processed,
                                error="Highway did not become active before wait_start_timeout_s.",
                            )
                        continue

                # Phase == "playing"
                if hw_state == "no_life":
                    if no_life_since_ms is None:
                        no_life_since_ms = t_frame
                    elif (t_frame - no_life_since_ms) >= self.config.no_life_grace_s * 1000.0:
                        return VisionPlaybackResult(
                            completed=False,
                            reason="no_life",
                            frames_processed=frames_processed,
                            avg_fps=self.capture.stats().get("fps", 0.0),
                            taps_dispatched=taps_dispatched,
                            flicks_dispatched=flicks_dispatched,
                            holds_started=holds_started,
                            estimated_scroll_k=scroll_k,
                            error="Game displayed No Life screen during song.",
                        )
                    continue

                no_life_since_ms = None
                if hw_state == "active":
                    last_active_ms = t_frame
                    if (taps_dispatched + flicks_dispatched + holds_started) >= 8:
                        playing_seen_notes = True
                elif last_active_ms is not None:
                    elapsed_play_ms = (t_frame - play_start_ms) if play_start_ms else 0.0
                    # Do not exit during a 3-5s pre-song loading/wipe curtain if song play has not truly started.
                    grace_ms = (
                        self.config.end_inactive_grace_s * 1000.0
                        if (playing_seen_notes and elapsed_play_ms >= min_play_before_end_ms)
                        else max(self.config.end_inactive_grace_s * 1000.0, 10000.0)
                    )
                    if (t_frame - last_active_ms) >= grace_ms:
                        elapsed_play_s = elapsed_play_ms / 1000.0
                        avg_fps = frames_processed / max(0.001, (t_frame - start_wall_ms) / 1000.0)
                        return VisionPlaybackResult(
                            completed=True,
                            reason=f"song_finished ({elapsed_play_s:.1f}s)",
                            frames_processed=frames_processed,
                            avg_fps=avg_fps,
                            taps_dispatched=taps_dispatched,
                            flicks_dispatched=flicks_dispatched,
                            holds_started=holds_started,
                            estimated_scroll_k=scroll_k,
                        )

                if hw_state != "active":
                    continue

                # Run pure-NumPy note + ribbon detection (< 2ms).
                bars, ribbons = detector.detect(
                    frame_bgr,
                    scroll_k=scroll_k,
                    lookahead_ms=self.config.lead_offset_ms + 18.0,
                )

                # Prune stale/expired tracks.
                tracks = [
                    tr
                    for tr in tracks
                    if (t_render_ms - tr.last_ts_ms) <= 260.0
                    and (not tr.fired or (tr.committed_hit_ms is not None and t_render_ms - tr.committed_hit_ms < 90.0))
                ]

                # Match detected bars to existing tracks via sorted global best-pair assignment.
                used_tracks: set[int] = set()
                matched_bars: set[int] = set()
                in_center_flags: list[bool] = [
                    (
                        seg.kind == VisionNoteKind.FLICK
                        and seg.s_val > -0.42
                        and 0.38 <= seg.u_center <= 0.62
                        and seg.u_width <= 0.20
                    )
                    for seg in bars
                ]
                cand_pairs: list[tuple[float, int, int]] = []
                for b_idx, seg in enumerate(bars):
                    in_center_text_band = in_center_flags[b_idx]
                    for t_idx, tr in enumerate(tracks):
                        if in_center_text_band and tr.kind != VisionNoteKind.FLICK:
                            continue
                        if (
                            (tr.kind == VisionNoteKind.FLICK) != (seg.kind == VisionNoteKind.FLICK)
                            and not (
                                (tr.kind == VisionNoteKind.FLICK and seg.kind == VisionNoteKind.CRITICAL)
                                or (seg.kind == VisionNoteKind.FLICK and tr.kind == VisionNoteKind.CRITICAL)
                            )
                        ):
                            # Never let FLICK tracks swallow TAP/HOLD_HEAD bars across frozen/teleport jumps
                            continue
                        du = abs(seg.u_center - tr.u_center)
                        if du > min(0.13, max(0.085, 0.42 * max(seg.u_width, tr.u_width))):
                            continue
                        dt_dev = t_dev - tr.last_dev_ts_ms
                        if dt_dev <= 0 or seg.y_px < tr.last_y_px - 4.0:
                            continue
                        pred_s = tr.last_s + scroll_k * dt_dev
                        ds_err = abs(seg.s_val - pred_s)
                        max_ds_err = (
                            min(0.28, 0.11 + 0.003 * dt_dev)
                            if not scroll_k_locked
                            else max(0.22, min(0.32, 0.14 + 0.003 * dt_dev))
                        )
                        if ds_err > max_ds_err:
                            continue
                        kind_pen = 0.0 if seg.kind == tr.kind else 0.12
                        cand_pairs.append((du * 2.5 + ds_err + kind_pen, b_idx, t_idx))

                cand_pairs.sort(key=lambda item: item[0])
                for _, b_idx, t_idx in cand_pairs:
                    if b_idx in matched_bars or t_idx in used_tracks:
                        continue
                    used_tracks.add(t_idx)
                    matched_bars.add(b_idx)
                    seg = bars[b_idx]
                    in_center_text_band = in_center_flags[b_idx]
                    tr = tracks[t_idx]
                    tr.last_ts_ms = t_render_ms
                    tr.last_dev_ts_ms = t_dev
                    tr.last_y_px = seg.y_px
                    tr.last_s = seg.s_val
                    if seg.u_width >= 0.72 * tr.u_width:
                        tr.u_center = seg.u_center
                        if seg.row_bot < 80 or len(tr.obs) < 4:
                            tr.obs.append((t_render_ms, t_dev, seg.s_val))
                    else:
                        # Keep lane centered & skip regression sample when judgment text clips one side
                        tr.u_center = 0.75 * tr.u_center + 0.25 * seg.u_center
                    tr.u_width = max(tr.u_width, seg.u_width)
                    # Estimate scroll rate k = ds/dt over recent tail obs; adapt fast across BPM/SV changes.
                    if tr.u_width >= 0.14:
                        fit = _fit_scroll_k(list(tr.obs)[-8:], min_dt_ms=95.0, min_r2=0.980)
                        if fit is not None:
                            slope_k, dt_fit, r2 = fit
                            recent_track_k[tr.track_id] = (t_dev, slope_k)
                            ordered_k = sorted(
                                recent_track_k.items(), key=lambda item: item[1][0], reverse=True
                            )
                            kept_k = [
                                item
                                for idx, item in enumerate(ordered_k)
                                if (idx < 4 or (t_dev - item[1][0]) <= 1500.0)
                            ][:8]
                            if scroll_k_locked and len(kept_k) >= 2:
                                td0, sk0 = kept_k[0][1]
                                td1, sk1 = kept_k[1][1]
                                if (
                                    abs(sk0 - scroll_k) > 0.22 * scroll_k
                                    and abs(sk1 - scroll_k) > 0.22 * scroll_k
                                    and (sk0 - scroll_k) * (sk1 - scroll_k) > 0.0
                                    and abs(sk0 - sk1) <= 0.12 * max(sk0, sk1)
                                ):
                                    cut_td = min(td0, td1) - 10.0
                                    kept_k = [item for item in kept_k if item[1][0] >= cut_td]
                            recent_track_k = dict(kept_k)
                            if not scroll_k_locked and (
                                len(recent_track_k) >= 2 or (dt_fit >= 135.0 and r2 >= 0.990)
                            ):
                                scroll_k_locked = True
                            if scroll_k_locked:
                                scroll_k = float(
                                    np.median(
                                        np.array(
                                            [v[1] for v in recent_track_k.values()], dtype=np.float64
                                        )
                                    )
                                )
                    if seg.kind == VisionNoteKind.CRITICAL:
                        tr.was_critical = True
                    if seg.is_gold:
                        tr.is_gold = True
                    # Upgrade kind carefully: never overwrite FLICK with HOLD_HEAD or HOLD_TAIL
                    if tr.kind == VisionNoteKind.FLICK:
                        pass
                    elif seg.kind == VisionNoteKind.HOLD_TAIL:
                        if tr.kind in (VisionNoteKind.HOLD_HEAD, VisionNoteKind.HOLD_TAIL):
                            tr.kind = VisionNoteKind.HOLD_TAIL
                        elif tr.kind == VisionNoteKind.CRITICAL and any(
                            abs(ah.u_curr - seg.u_center) <= 0.30 for ah in active_holds
                        ):
                            tr.kind = VisionNoteKind.HOLD_TAIL
                    elif seg.kind == VisionNoteKind.CRITICAL and tr.kind == VisionNoteKind.HOLD_TAIL and tr.was_critical:
                        if not any(abs(ah.u_curr - seg.u_center) <= 0.30 for ah in active_holds):
                            tr.kind = VisionNoteKind.CRITICAL
                    elif seg.kind == VisionNoteKind.HOLD_HEAD and tr.kind in (
                        VisionNoteKind.TAP,
                        VisionNoteKind.CRITICAL,
                    ):
                        tr.kind = VisionNoteKind.HOLD_HEAD
                    elif (
                        seg.kind == VisionNoteKind.FLICK
                        and not in_center_text_band
                        and tr.kind in (VisionNoteKind.TAP, VisionNoteKind.CRITICAL)
                    ):
                        tr.kind = VisionNoteKind.FLICK

                for b_idx, seg in enumerate(bars):
                    if b_idx in matched_bars:
                        continue
                    if (
                        seg.kind in (VisionNoteKind.CRITICAL, VisionNoteKind.TAP, VisionNoteKind.FLICK)
                        and any(
                            (
                                abs(seg.u_center - tr.u_center) <= 0.13
                                if seg.kind == VisionNoteKind.FLICK
                                else (
                                    tr.u_width >= 0.25
                                    and seg.u_width < 0.70 * tr.u_width
                                    and (tr.u_center - 0.5 * tr.u_width - 0.02)
                                    <= seg.u_center
                                    <= (tr.u_center + 0.5 * tr.u_width + 0.02)
                                )
                            )
                            and (seg.kind != VisionNoteKind.FLICK or tr.kind == VisionNoteKind.FLICK)
                            and abs(
                                seg.s_val - (tr.last_s + scroll_k * max(0.0, t_dev - tr.last_dev_ts_ms))
                            )
                            <= 0.16
                            for tr in tracks
                        )
                    ):
                        continue
                    new_tr = _TrackedNote(
                        track_id=next_track_id,
                        kind=seg.kind,
                        u_center=seg.u_center,
                        u_width=seg.u_width,
                        is_gold=seg.is_gold,
                        last_ts_ms=t_render_ms,
                        last_dev_ts_ms=t_dev,
                        last_y_px=seg.y_px,
                        last_s=seg.s_val,
                        first_s=seg.s_val,
                        first_dev_ts_ms=t_dev,
                        was_critical=(seg.kind == VisionNoteKind.CRITICAL),
                    )
                    new_tr.obs.append((t_render_ms, t_dev, seg.s_val))
                    tracks.append(new_tr)
                    next_track_id += 1

                # Commit taps/flicks/hold-heads whose median-estimated hit is within tight 52ms horizon.
                now_commit_ms = self.clock_ms()
                _commit_priority = {
                    VisionNoteKind.FLICK: 0,
                    VisionNoteKind.HOLD_TAIL: 1,
                    VisionNoteKind.HOLD_HEAD: 2,
                    VisionNoteKind.CRITICAL: 3,
                    VisionNoteKind.TAP: 4,
                }
                for tr in sorted(tracks, key=lambda item: _commit_priority.get(item.kind, 5)):
                    if tr.fired:
                        continue
                    # Reject stationary center judgment text / ribbon glow sparkles: requires real falling velocity.
                    if len(tr.obs) < 2:
                        continue
                    if tr.u_width < 0.13:
                        continue
                    if (tr.last_s - tr.first_s) < 0.045 or (tr.obs[-1][2] - tr.obs[0][2]) < 0.030:
                        continue
                    if (
                        len(tr.obs) >= 3
                        and (tr.obs[-2][1] - tr.obs[0][1]) >= 60.0
                        and (tr.obs[-2][2] - tr.obs[0][2]) <= 0.012
                    ):
                        # Reject frozen pause/transition frames whose final occlusion tick jumps once
                        continue
                    dt_life = tr.last_dev_ts_ms - tr.first_dev_ts_ms
                    ds_life = tr.last_s - tr.first_s
                    if dt_life >= 70.0:
                        min_rate = max(0.00050, 0.40 * scroll_k) if scroll_k_locked else 0.00050
                        if ds_life < min_rate * dt_life:
                            if ds_life < 0.00035 * dt_life and tr.first_s > -0.55:
                                tr.fired = True
                            continue
                    if tr.kind in (VisionNoteKind.HOLD_HEAD, VisionNoteKind.HOLD_TAIL):
                        if tr.first_s > -0.45:
                            continue
                    elif tr.first_s > -0.42 and not (
                        tr.first_s <= -0.34
                        and tr.u_width >= 0.16
                        and (tr.last_s - tr.first_s) >= 0.16
                        and len(tr.obs) >= 3
                        and not (
                            tr.kind == VisionNoteKind.FLICK
                            and 0.38 <= tr.u_center <= 0.62
                            and tr.u_width <= 0.22
                        )
                    ):
                        continue

                    # Ignore bottom slider-puck glow & narrow specular glints spawned inside an active hold
                    covered_by_hold = any(
                        abs(tr.u_center - ah.u_curr) <= 0.14
                        and tr.kind not in (VisionNoteKind.FLICK, VisionNoteKind.HOLD_TAIL)
                        for ah in active_holds
                    )
                    if covered_by_hold and tr.kind == VisionNoteKind.HOLD_HEAD and (
                        tr.first_s > -0.45 or tr.u_width < 0.12
                    ):
                        tr.fired = True
                        continue

                    est_obs = list(tr.obs)[-8:] if len(tr.obs) >= 8 else list(tr.obs)
                    note_k = scroll_k
                    if len(est_obs) >= 6:
                        tail_fit = _fit_scroll_k(est_obs, min_dt_ms=115.0, min_r2=0.992)
                        if tail_fit is not None and abs(tail_fit[0] - scroll_k) > 0.18 * scroll_k:
                            note_k = tail_fit[0]
                    inv_k = 1.0 / max(0.0004, note_k)
                    hit_ests = [
                        ((ot_dev + min_clock_offset_ms) if use_dev_clock and ot_dev > 0.0 else ot_host)
                        + (-os_val) * inv_k
                        for ot_host, ot_dev, os_val in est_obs
                    ]
                    lead_ms = (
                        min(self.config.lead_offset_ms, self.config.hold_tail_lead_offset_ms)
                        if tr.kind == VisionNoteKind.HOLD_TAIL
                        else self.config.lead_offset_ms
                    )
                    pred_hit_ms = float(np.median(np.array(hit_ests, dtype=np.float64))) - lead_ms

                    has_lane_hold = any(abs(ah.u_curr - tr.u_center) <= 0.22 for ah in active_holds)
                    if (
                        len(tr.obs) >= 5
                        and tr.kind in (VisionNoteKind.TAP, VisionNoteKind.CRITICAL, VisionNoteKind.FLICK)
                        and not has_lane_hold
                    ):
                        commit_horizon_ms = 82.0
                    else:
                        commit_horizon_ms = 52.0
                    if pred_hit_ms - now_commit_ms > commit_horizon_ms:
                        continue
                    if pred_hit_ms < now_commit_ms - 85.0:
                        tr.fired = True
                        continue

                    fire_ms = max(now_commit_ms, pred_hit_ms)
                    # Check dedup against recently scheduled note hits in same lane band.
                    if tr.kind == VisionNoteKind.FLICK:
                        dup_radius = 0.13
                    elif tr.kind in (VisionNoteKind.HOLD_HEAD, VisionNoteKind.HOLD_TAIL):
                        dup_radius = 0.12
                    else:
                        dup_radius = 0.055
                    is_dup = any(
                        (
                            (
                                abs(rt - fire_ms) <= 28.0
                                and rw >= 0.25
                                and tr.u_width < 0.70 * rw
                                and abs(ru - tr.u_center) <= 0.5 * rw + 0.02
                                and tr.kind not in (VisionNoteKind.HOLD_TAIL, VisionNoteKind.FLICK)
                            )
                            or (
                                abs(rt - fire_ms) <= 48.0
                                and abs(ru - tr.u_center) <= dup_radius
                                and (
                                    (
                                        tr.kind == VisionNoteKind.HOLD_TAIL
                                        and rk in (VisionNoteKind.HOLD_TAIL, VisionNoteKind.FLICK)
                                    )
                                    or (tr.kind == VisionNoteKind.FLICK and rk == VisionNoteKind.FLICK)
                                    or (
                                        tr.kind not in (VisionNoteKind.HOLD_TAIL, VisionNoteKind.FLICK)
                                        and rk not in (VisionNoteKind.HOLD_TAIL, VisionNoteKind.FLICK)
                                    )
                                )
                            )
                        )
                        for ru, rt, rk, rw in recent_fired
                    )
                    if is_dup:
                        tr.fired = True
                        continue

                    # Apply optional humanization jitter.
                    jit_dt = 0.0
                    jit_dx = 0
                    jit_dy = 0
                    if self._rng is not None:
                        if self.humanization.timing_jitter_ms > 0:
                            jit_dt = self._rng.uniform(
                                -self.humanization.timing_jitter_ms,
                                self.humanization.timing_jitter_ms,
                            )
                        if self.humanization.position_jitter_px > 0:
                            jit_dx = self._rng.randint(
                                -self.humanization.position_jitter_px,
                                self.humanization.position_jitter_px,
                            )
                            jit_dy = self._rng.randint(
                                -self.humanization.position_jitter_px,
                                self.humanization.position_jitter_px,
                            )
                    exec_ms = max(now_commit_ms, fire_ms + jit_dt)
                    tr.fired = True
                    tr.committed_hit_ms = exec_ms
                    recent_fired.append((tr.u_center, exec_ms, tr.kind, tr.u_width))

                    # End-of-hold release: release matching active hold cleanly on tail bar (never press down!)
                    if tr.kind == VisionNoteKind.HOLD_TAIL:
                        held_idx = -1
                        best_cost = 0.28
                        for h_idx, ah in enumerate(active_holds):
                            du_h = abs(tr.u_center - ah.u_curr)
                            half_tw = 0.5 * tr.u_width
                            edge_gap = max(0.0, (tr.u_center - half_tw) - ah.u_curr, ah.u_curr - (tr.u_center + half_tw))
                            if du_h <= 0.25 or edge_gap <= 0.06:
                                cost = min(du_h, edge_gap + 0.08) + (0.20 if ah.is_gold != tr.is_gold else 0.0)
                                if cost <= best_cost:
                                    best_cost = cost
                                    held_idx = h_idx
                        if held_idx >= 0:
                            ah = active_holds.pop(held_idx)
                            rel_up_ms = max(now_commit_ms, exec_ms, ah.started_ms + 12.0)
                            recent_hold_ends.append((ah.u_curr, rel_up_ms))
                            if self.touch_backend is not None:
                                dispatcher.schedule(
                                    _DispatchAction(trigger_ts_ms=rel_up_ms, seq=0, kind="up", contact=ah.contact)
                                )
                                dispatcher.release_contact_at(ah.contact, rel_up_ms + 12.0)
                            elif self.keyboard_backend is not None and ah.key_index is not None:
                                dispatcher.schedule(
                                    _DispatchAction(
                                        trigger_ts_ms=rel_up_ms,
                                        seq=0,
                                        kind="key_up",
                                        keycode=self.keyboard_mapping.lane_keys[ah.key_index],
                                    )
                                )
                            continue
                        if not tr.was_critical or any(
                            abs(tr.u_center - hu) <= 0.25 and abs(exec_ms - ht) <= 180.0
                            for hu, ht in recent_hold_ends
                        ):
                            continue

                    # End-of-hold flick: if a FLICK approaches an active hold finger's lane, sweep 6 steps and release!
                    if tr.kind == VisionNoteKind.FLICK and self.touch_backend is not None:
                        held_match_idx = -1
                        best_hdu = 0.14
                        for h_idx, ah in enumerate(active_holds):
                            if ah.started_ms >= exec_ms - 50.0:
                                continue
                            du_h = abs(tr.u_center - ah.u_curr)
                            if du_h < best_hdu:
                                best_hdu = du_h
                                held_match_idx = h_idx
                        if held_match_idx >= 0:
                            ah = active_holds.pop(held_match_idx)
                            dur = self.config.flick_duration_ms
                            flick_start_ms = max(now_commit_ms, ah.started_ms + 12.0, exec_ms - 16.0)
                            recent_hold_ends.append((ah.u_curr, flick_start_ms + dur + 6.0))
                            fx = ah.x_ctrl
                            fy = ah.y_ctrl
                            for step in range(1, 7):
                                frac = step / 6.0
                                my = max(0, int(round(fy - self.config.flick_distance_px * frac)))
                                dispatcher.schedule(
                                    _DispatchAction(
                                        trigger_ts_ms=flick_start_ms + dur * frac,
                                        seq=0,
                                        kind="move",
                                        contact=ah.contact,
                                        x=fx,
                                        y=my,
                                    )
                                )
                            dispatcher.schedule(
                                _DispatchAction(
                                    trigger_ts_ms=flick_start_ms + dur + 6.0,
                                    seq=0,
                                    kind="up",
                                    contact=ah.contact,
                                )
                            )
                            dispatcher.release_contact_at(ah.contact, flick_start_ms + dur + 18.0)
                            flicks_dispatched += 1
                            continue

                    # Start ActiveHold for green HOLD_HEAD (release any preceding active hold on the same lane cleanly)
                    if tr.kind == VisionNoteKind.HOLD_HEAD:
                        if any(
                            abs(ah.u_curr - tr.u_center) <= 0.16 and abs(exec_ms - ah.started_ms) < 80.0
                            for ah in active_holds
                        ):
                            continue
                        px, py = tf.project_to_controller(tr.u_center, ctrl_w, ctrl_h)
                        px = max(0, min(ctrl_w - 1, px + jit_dx))
                        py = max(0, min(ctrl_h - 1, py + jit_dy))
                        has_nearby_ribbon = any(
                            (tr.is_gold or not rb.is_gold) and abs(rb.u_center - tr.u_center) <= 0.14
                            for rb in ribbons
                        )
                        if self.touch_backend is not None:
                            # Allocate the new contact BEFORE freeing overlapping prev_ah so it gets a distinct slot
                            contact = dispatcher.allocate_contact(exec_ms, float("inf"))
                            new_down_ms = exec_ms
                            for h_idx in range(len(active_holds) - 1, -1, -1):
                                prev_ah = active_holds[h_idx]
                                if abs(prev_ah.u_curr - tr.u_center) <= 0.16:
                                    active_holds.pop(h_idx)
                                    rel_up_ms = max(now_commit_ms, prev_ah.started_ms + 10.0, exec_ms - 8.0)
                                    recent_hold_ends.append((prev_ah.u_curr, rel_up_ms))
                                    new_down_ms = max(new_down_ms, rel_up_ms + 4.0)
                                    dispatcher.schedule(
                                        _DispatchAction(trigger_ts_ms=rel_up_ms, seq=0, kind="up", contact=prev_ah.contact)
                                    )
                                    dispatcher.release_contact_at(prev_ah.contact, rel_up_ms + 12.0)
                            if contact is not None:
                                hold_anchor_ms = max(t_render_ms, new_down_ms)
                                dispatcher.schedule(
                                    _DispatchAction(
                                        trigger_ts_ms=new_down_ms,
                                        seq=0,
                                        kind="down",
                                        contact=contact,
                                        x=px,
                                        y=py,
                                        note_track_id=tr.track_id,
                                    )
                                )
                                active_holds.append(
                                    _ActiveHold(
                                        hold_id=next_hold_id,
                                        contact=contact,
                                        u_curr=tr.u_center,
                                        x_ctrl=px,
                                        y_ctrl=py,
                                        key_index=None,
                                        started_ms=new_down_ms,
                                        last_seen_ms=hold_anchor_ms,
                                        had_ribbon=has_nearby_ribbon,
                                        u_span_left=max(0.0, tr.u_center - 0.5 * tr.u_width),
                                        u_span_right=min(1.0, tr.u_center + 0.5 * tr.u_width),
                                        is_gold=tr.is_gold,
                                    )
                                )
                                next_hold_id += 1
                                holds_started += 1
                        elif self.keyboard_backend is not None:
                            k_idx = tf.u_to_lane_index(tr.u_center, len(self.keyboard_mapping.lane_keys))
                            new_down_ms = exec_ms
                            for h_idx in range(len(active_holds) - 1, -1, -1):
                                prev_ah = active_holds[h_idx]
                                if prev_ah.key_index == k_idx or abs(prev_ah.u_curr - tr.u_center) <= 0.16:
                                    active_holds.pop(h_idx)
                                    if prev_ah.key_index is not None:
                                        rel_up_ms = max(now_commit_ms, prev_ah.started_ms + 10.0, exec_ms - 8.0)
                                        recent_hold_ends.append((prev_ah.u_curr, rel_up_ms))
                                        new_down_ms = max(new_down_ms, rel_up_ms + 4.0)
                                        dispatcher.schedule(
                                            _DispatchAction(
                                                trigger_ts_ms=rel_up_ms,
                                                seq=0,
                                                kind="key_up",
                                                keycode=self.keyboard_mapping.lane_keys[prev_ah.key_index],
                                            )
                                        )
                            hold_anchor_ms = max(t_render_ms, new_down_ms)
                            keycode = self.keyboard_mapping.lane_keys[k_idx]
                            dispatcher.schedule(
                                _DispatchAction(trigger_ts_ms=new_down_ms, seq=0, kind="key_down", keycode=keycode)
                            )
                            active_holds.append(
                                _ActiveHold(
                                    hold_id=next_hold_id,
                                    contact=0,
                                    u_curr=tr.u_center,
                                    x_ctrl=px,
                                    y_ctrl=py,
                                    key_index=k_idx,
                                    started_ms=new_down_ms,
                                    last_seen_ms=hold_anchor_ms,
                                    had_ribbon=has_nearby_ribbon,
                                    u_span_left=max(0.0, tr.u_center - 0.5 * tr.u_width),
                                    u_span_right=min(1.0, tr.u_center + 0.5 * tr.u_width),
                                    is_gold=tr.is_gold,
                                )
                            )
                            next_hold_id += 1
                            holds_started += 1
                        continue

                    if self.touch_backend is not None:
                        px, py = tf.project_to_controller(tr.u_center, ctrl_w, ctrl_h)
                        px = max(0, min(ctrl_w - 1, px + jit_dx))
                        py = max(0, min(ctrl_h - 1, py + jit_dy))
                        if tr.kind == VisionNoteKind.FLICK:
                            dur = self.config.flick_duration_ms
                            start_ms = max(now_commit_ms, exec_ms - 22.0)
                            contact = dispatcher.allocate_contact(start_ms, start_ms + dur + 18.0)
                            if contact is not None:
                                dispatcher.schedule(
                                    _DispatchAction(trigger_ts_ms=start_ms, seq=0, kind="down", contact=contact, x=px, y=py)
                                )
                                for step in range(1, 7):
                                    frac = step / 6.0
                                    my = max(0, int(round(py - self.config.flick_distance_px * frac)))
                                    dispatcher.schedule(
                                        _DispatchAction(
                                            trigger_ts_ms=start_ms + dur * frac,
                                            seq=0,
                                            kind="move",
                                            contact=contact,
                                            x=px,
                                            y=my,
                                        )
                                    )
                                dispatcher.schedule(
                                    _DispatchAction(trigger_ts_ms=start_ms + dur + 6.0, seq=0, kind="up", contact=contact)
                                )
                                flicks_dispatched += 1
                        else:
                            hold_dur = self.config.tap_hold_ms
                            contact = dispatcher.allocate_contact(exec_ms, exec_ms + hold_dur)
                            if contact is not None:
                                dispatcher.schedule(
                                    _DispatchAction(trigger_ts_ms=exec_ms, seq=0, kind="down", contact=contact, x=px, y=py)
                                )
                                dispatcher.schedule(
                                    _DispatchAction(trigger_ts_ms=exec_ms + hold_dur, seq=0, kind="up", contact=contact)
                                )
                                taps_dispatched += 1
                    elif self.keyboard_backend is not None:
                        k_idx = tf.u_to_lane_index(tr.u_center, len(self.keyboard_mapping.lane_keys))
                        keycode = self.keyboard_mapping.lane_keys[k_idx]
                        hold_dur = self.keyboard_mapping.tap_hold_ms
                        dispatcher.schedule(
                            _DispatchAction(trigger_ts_ms=exec_ms, seq=0, kind="key_down", keycode=keycode)
                        )
                        dispatcher.schedule(
                            _DispatchAction(trigger_ts_ms=exec_ms + hold_dur, seq=0, kind="key_up", keycode=keycode)
                        )
                        if tr.kind == VisionNoteKind.FLICK:
                            flicks_dispatched += 1
                        else:
                            taps_dispatched += 1

                def _steer_hold(ah: _ActiveHold, target_u: float) -> None:
                    ah.last_seen_ms = max(ah.last_seen_ms, t_render_ms)
                    ah.u_curr = target_u
                    if t_render_ms < ah.started_ms:
                        return
                    ah.had_ribbon = True
                    if self.touch_backend is not None:
                        nx, ny = tf.project_to_controller(target_u, ctrl_w, ctrl_h)
                        if abs(nx - ah.x_ctrl) >= 3:
                            ah.x_ctrl = nx
                            ah.y_ctrl = ny
                            dispatcher.schedule(
                                _DispatchAction(
                                    trigger_ts_ms=max(self.clock_ms(), ah.started_ms + 1.0),
                                    seq=0,
                                    kind="move",
                                    contact=ah.contact,
                                    x=nx,
                                    y=ny,
                                )
                            )
                    elif self.keyboard_backend is not None and ah.key_index is not None:
                        new_k = tf.u_to_lane_index(target_u, len(self.keyboard_mapping.lane_keys))
                        if new_k != ah.key_index:
                            old_vk = self.keyboard_mapping.lane_keys[ah.key_index]
                            new_vk = self.keyboard_mapping.lane_keys[new_k]
                            dispatcher.immediate_key_down(new_vk)
                            dispatcher.schedule(
                                _DispatchAction(
                                    trigger_ts_ms=self.clock_ms() + self.keyboard_mapping.slide_overlap_ms,
                                    seq=0,
                                    kind="key_up",
                                    keycode=old_vk,
                                )
                            )
                            ah.key_index = new_k

                # Detect wide ribbons currently bridging >= 2 active holds so 1-to-1 matching
                # cannot pull one hold into the empty gap between parallel ribbons.
                merged_ribbon_holds: dict[int, list[int]] = {}
                for r_idx, rb in enumerate(ribbons):
                    if rb.u_width >= 0.42:
                        covered = [
                            h_idx
                            for h_idx, ah in enumerate(active_holds)
                            if t_render_ms >= ah.started_ms - 15.0
                            and (ah.is_gold or not rb.is_gold)
                            and (rb.u_left - 0.08) <= ah.u_curr <= (rb.u_right + 0.08)
                        ]
                        if len(covered) >= 2:
                            merged_ribbon_holds[r_idx] = covered

                # Update continuous Hold / Slide ribbons via sorted best-pair assignment.
                matched_holds: set[int] = set()
                matched_ribbons: set[int] = set()
                rib_pairs: list[tuple[float, int, int]] = []
                for h_idx, ah in enumerate(active_holds):
                    if t_render_ms < ah.started_ms - 15.0:
                        continue
                    allow_funnel = (
                        not ah.had_ribbon
                        and (ah.u_span_right - ah.u_span_left) >= 0.38
                        and (t_render_ms - ah.started_ms) <= 220.0
                    )
                    compat_ribs = [
                        (ri, rb)
                        for ri, rb in enumerate(ribbons)
                        if ri not in merged_ribbon_holds and (ah.is_gold or not rb.is_gold)
                    ]
                    single_zigzag_ok = (
                        ah.had_ribbon
                        and (t_render_ms - ah.started_ms) >= 50.0
                        and len(active_holds) == 1
                        and len(compat_ribs) == 1
                        and (t_render_ms - ah.last_seen_ms) <= 95.0
                    )
                    has_cross_partner = ah.had_ribbon and any(
                        other is not ah
                        and other.is_gold != ah.is_gold
                        and abs(other.u_curr - ah.u_curr) <= 0.36
                        for other in active_holds
                    )
                    for r_idx, rb in compat_ribs:
                        du_center = abs(rb.u_center - ah.u_curr)
                        du_edge = max(0.0, rb.u_left - ah.u_curr, ah.u_curr - rb.u_right)
                        in_funnel = allow_funnel and (
                            (ah.u_span_left - 0.04) <= rb.u_center <= (ah.u_span_right + 0.04)
                        )
                        in_curve = rb.u_width >= 0.24 and du_edge <= 0.14
                        in_zigzag = single_zigzag_ok and du_center <= 0.56
                        in_cross = has_cross_partner and (ah.is_gold == rb.is_gold) and du_center <= 0.45
                        color_pen = 0.0 if (ah.is_gold == rb.is_gold) else 0.14
                        # Follow single-hold fast S-curve, zig-zag corners, helix crossovers, or funnel heads cleanly.
                        if du_center < 0.22 or in_curve or in_funnel or in_zigzag or in_cross:
                            base_cost = du_center if du_center < 0.22 else (0.22 + min(du_edge, du_center))
                            rib_pairs.append((base_cost + color_pen, h_idx, r_idx))
                rib_pairs.sort(key=lambda item: item[0])
                for _, h_idx, r_idx in rib_pairs:
                    if h_idx in matched_holds or r_idx in matched_ribbons:
                        continue
                    matched_holds.add(h_idx)
                    matched_ribbons.add(r_idx)
                    _steer_hold(active_holds[h_idx], ribbons[r_idx].u_center)

                # Steer parallel holds bridged by a wide merged ribbon without collapsing to center.
                for r_idx, covered in merged_ribbon_holds.items():
                    rb = ribbons[r_idx]
                    unmatched = [h_idx for h_idx in covered if h_idx not in matched_holds]
                    if len(unmatched) == 2:
                        left_idx, right_idx = sorted(
                            unmatched, key=lambda idx: active_holds[idx].u_curr
                        )
                        target_l = rb.u_left + 0.20 * rb.u_width
                        target_r = rb.u_right - 0.20 * rb.u_width
                        for idx, target_u in ((left_idx, target_l), (right_idx, target_r)):
                            ah = active_holds[idx]
                            matched_holds.add(idx)
                            step = max(-0.06, min(0.06, target_u - ah.u_curr))
                            _steer_hold(ah, ah.u_curr + step)
                    else:
                        for idx in unmatched:
                            ah = active_holds[idx]
                            matched_holds.add(idx)
                            ah.last_seen_ms = max(ah.last_seen_ms, t_render_ms)
                            if t_render_ms >= ah.started_ms:
                                ah.had_ribbon = True

                for h_idx, ah in enumerate(active_holds):
                    if h_idx in matched_holds or t_render_ms < ah.started_ms - 15.0:
                        continue
                    crossing_gold_hold = (not ah.is_gold) and any(
                        other is not ah
                        and other.is_gold
                        and abs(other.u_curr - ah.u_curr) <= 0.28
                        for other in active_holds
                    )
                    for rb in ribbons:
                        wide_cover = (
                            (ah.is_gold or not rb.is_gold)
                            and rb.u_width >= 0.42
                            and (rb.u_left - 0.06) <= ah.u_curr <= (rb.u_right + 0.06)
                        )
                        helix_cross_cover = (
                            crossing_gold_hold
                            and rb.is_gold
                            and (rb.u_left - 0.08) <= ah.u_curr <= (rb.u_right + 0.08)
                        )
                        if wide_cover or helix_cross_cover:
                            ah.last_seen_ms = max(ah.last_seen_ms, t_render_ms)
                            if t_render_ms >= ah.started_ms:
                                ah.had_ribbon = True
                            break

                # Release holds that no longer have ribbon support after short grace period.
                still_holds: list[_ActiveHold] = []
                for ah in active_holds:
                    grace = max(self.config.hold_release_grace_ms, 55.0) if ah.had_ribbon else 130.0
                    if (t_render_ms - ah.last_seen_ms) > grace and t_render_ms >= ah.started_ms:
                        if self.touch_backend is not None:
                            rel_up_ms = max(self.clock_ms(), ah.started_ms + 12.0)
                            recent_hold_ends.append((ah.u_curr, rel_up_ms))
                            dispatcher.schedule(
                                _DispatchAction(trigger_ts_ms=rel_up_ms, seq=0, kind="up", contact=ah.contact)
                            )
                            dispatcher.release_contact_at(ah.contact, rel_up_ms + 12.0)
                        elif self.keyboard_backend is not None and ah.key_index is not None:
                            recent_hold_ends.append((ah.u_curr, self.clock_ms()))
                            dispatcher.immediate_key_up(self.keyboard_mapping.lane_keys[ah.key_index])
                    else:
                        still_holds.append(ah)
                active_holds = still_holds

                if progress_cb is not None and frames_processed % 30 == 0:
                    progress_cb(
                        VisionPlaybackResult(
                            completed=False,
                            reason="running",
                            frames_processed=frames_processed,
                            avg_fps=self.capture.stats().get("fps", 0.0),
                            taps_dispatched=taps_dispatched,
                            flicks_dispatched=flicks_dispatched,
                            holds_started=holds_started,
                            estimated_scroll_k=scroll_k,
                        )
                    )

        except Exception as exc:
            return VisionPlaybackResult(
                completed=False,
                aborted=True,
                reason="exception",
                frames_processed=frames_processed,
                taps_dispatched=taps_dispatched,
                flicks_dispatched=flicks_dispatched,
                holds_started=holds_started,
                estimated_scroll_k=scroll_k,
                error=str(exc),
            )
        finally:
            dispatcher.close()
            if self.touch_backend is not None:
                try:
                    self.touch_backend.release_all()
                except Exception:
                    pass
            if self.keyboard_backend is not None:
                try:
                    self.keyboard_backend.release_all()
                except Exception:
                    pass
            try:
                self.capture.close()
            except Exception:
                pass
