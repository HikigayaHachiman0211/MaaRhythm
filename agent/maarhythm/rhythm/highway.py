"""Resolution-independent 3D rhythm highway projection and state classification (pure NumPy)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

import numpy as np

from maarhythm.config.models import GameId
from maarhythm.config.serialization import JsonModelMixin


@dataclass
class HighwaySpec(JsonModelMixin):
    """Aspect-ratio-invariant 3D highway geometry anchored to frame height & horizontal center."""

    game: GameId
    apex_y_frac: float = -0.020
    y_judg_frac: float = 0.803
    y_top_frac: float = 0.110
    y_bot_frac: float = 0.860
    hw_judg_h_frac: float = 0.755
    x_center_frac: float = 0.500
    log_offset_frac: float = 0.050
    default_scroll_k: float = 0.00525
    lane_count: int = 6

    def __post_init__(self) -> None:
        if not isinstance(self.game, GameId):
            self.game = GameId(self.game)


DEFAULT_HIGHWAY_SPECS: dict[GameId, HighwaySpec] = {
    GameId.HOLODORI: HighwaySpec(
        game=GameId.HOLODORI,
        apex_y_frac=-0.020,
        y_judg_frac=0.803,
        y_top_frac=0.110,
        y_bot_frac=0.860,
        hw_judg_h_frac=0.755,
        x_center_frac=0.500,
        log_offset_frac=0.050,
        default_scroll_k=0.00525,
        lane_count=6,
    ),
    GameId.BANDORI: HighwaySpec(
        game=GameId.BANDORI,
        apex_y_frac=-0.040,
        y_judg_frac=0.833,
        y_top_frac=0.140,
        y_bot_frac=0.890,
        hw_judg_h_frac=0.710,
        x_center_frac=0.500,
        log_offset_frac=0.060,
        default_scroll_k=0.00450,
        lane_count=7,
    ),
    GameId.OURNOTES: HighwaySpec(
        game=GameId.OURNOTES,
        apex_y_frac=-0.035,
        y_judg_frac=0.840,
        y_top_frac=0.130,
        y_bot_frac=0.895,
        hw_judg_h_frac=0.720,
        x_center_frac=0.500,
        log_offset_frac=0.060,
        default_scroll_k=0.00460,
        lane_count=7,
    ),
}


def get_highway_spec(game: GameId | str) -> HighwaySpec:
    """Return calibrated resolution-independent HighwaySpec for the given game."""
    key = game if isinstance(game, GameId) else GameId(game)
    return DEFAULT_HIGHWAY_SPECS[key]


def compute_scaled_controller_size(
    raw_width: int,
    raw_height: int,
    short_side_target: int = 720,
) -> tuple[int, int]:
    """Compute MaaFramework display_short_side=720 frame dimensions for a given device resolution."""
    if raw_width <= 0 or raw_height <= 0:
        return 1280, 720
    short_side = min(raw_width, raw_height)
    scale = float(short_side_target) / float(short_side)
    return (
        max(1, int(round(raw_width * scale))),
        max(1, int(round(raw_height * scale))),
    )


class HighwayTransform:
    """Precomputed pure-NumPy LUT mapping perspective highway trapezoid <-> normalized (u, s) coords."""

    def __init__(
        self,
        frame_width: int,
        frame_height: int,
        spec: HighwaySpec,
        rect_rows: int = 96,
        rect_cols: int = 120,
    ) -> None:
        self.frame_width = int(frame_width)
        self.frame_height = int(frame_height)
        self.spec = spec
        self.rect_rows = int(rect_rows)
        self.rect_cols = int(rect_cols)

        h = float(self.frame_height)
        w = float(self.frame_width)
        self.cx = spec.x_center_frac * w
        self.apex_y = spec.apex_y_frac * h
        self.y_judg = spec.y_judg_frac * h
        self.y_top = max(2.0, spec.y_top_frac * h)
        self.y_bot = min(h - 2.0, spec.y_bot_frac * h)
        self.c_offset = max(1.0, spec.log_offset_frac * h)
        self.hw_judg = min(0.49 * w, spec.hw_judg_h_frac * h)

        ys = np.linspace(self.y_top, self.y_bot, self.rect_rows, dtype=np.float64)
        self.row_ys = ys
        self.row_y_fracs = ys / h
        self.row_ss = np.log((ys + self.c_offset) / (self.y_judg + self.c_offset))

        denom = max(1.0, self.y_judg - self.apex_y)
        us = (np.arange(self.rect_cols, dtype=np.float64) + 0.5) / float(self.rect_cols)
        self.col_us = us

        half_ws = self.hw_judg * ((ys - self.apex_y) / denom)
        half_ws = np.clip(half_ws, 4.0, 0.495 * w)
        x_grid = self.cx + (us[None, :] * 2.0 - 1.0) * half_ws[:, None]
        y_grid = np.broadcast_to(ys[:, None], (self.rect_rows, self.rect_cols))

        self.map_x = np.clip(np.rint(x_grid), 0, self.frame_width - 1).astype(np.intp)
        self.map_y = np.clip(np.rint(y_grid), 0, self.frame_height - 1).astype(np.intp)

    def rectify(self, frame_bgr: np.ndarray) -> np.ndarray:
        """Warp perspective trapezoid into flat (rect_rows, rect_cols, 3) bird's-eye view."""
        return frame_bgr[self.map_y, self.map_x]

    def linearize_y(self, y_px: float) -> float:
        """Convert image Y coordinate into linear time-proportional coordinate s(y) (0 at judgment)."""
        val = max(1.0, float(y_px) + self.c_offset)
        ref = max(1.0, self.y_judg + self.c_offset)
        return math.log(val / ref)

    def half_width_at_y(self, y_px: float, width: float | None = None, height: float | None = None) -> float:
        """Compute playable highway half-width at a given Y row in arbitrary resolution."""
        w = float(self.frame_width if width is None else width)
        h = float(self.frame_height if height is None else height)
        apex_y = self.spec.apex_y_frac * h
        y_judg = self.spec.y_judg_frac * h
        hw_judg = min(0.49 * w, self.spec.hw_judg_h_frac * h)
        denom = max(1.0, y_judg - apex_y)
        return max(4.0, min(0.495 * w, hw_judg * ((y_px - apex_y) / denom)))

    def project_to_controller(
        self,
        u_norm: float,
        ctrl_width: int,
        ctrl_height: int,
        y_frac: float | None = None,
    ) -> tuple[int, int]:
        """Map normalized lane coordinate u in [0, 1] to exact pixel (x, y) in controller coordinates."""
        yf = self.spec.y_judg_frac if y_frac is None else float(y_frac)
        cy = yf * float(ctrl_height)
        hw = self.half_width_at_y(cy, width=float(ctrl_width), height=float(ctrl_height))
        cx = self.spec.x_center_frac * float(ctrl_width)
        u_clamped = max(0.02, min(0.98, float(u_norm)))
        px = cx + (u_clamped * 2.0 - 1.0) * hw
        return (
            max(0, min(int(ctrl_width) - 1, int(round(px)))),
            max(0, min(int(ctrl_height) - 1, int(round(cy)))),
        )

    def u_to_lane_index(self, u_norm: float, lane_count: int | None = None) -> int:
        """Quantize continuous u in [0, 1] into discrete 0-based lane index."""
        n = int(self.spec.lane_count if lane_count is None else lane_count)
        u_clamped = max(0.0, min(0.9999, float(u_norm)))
        return max(0, min(n - 1, int(u_clamped * n)))


def project_aspect_point(
    anchor: Literal["center", "left", "right"],
    offset_x_720: float,
    y_720: float,
    frame_width: int,
    frame_height: int,
) -> tuple[int, int]:
    """Project a 720p-reference UI coordinate onto any screen aspect ratio (16:9, 20:9, 21:9, 4:3).

    Wider screens preserve vertical UI scaling (h / 720) with explicit horizontal anchoring
    ('center', 'left', 'right'); narrower screens (< 16:9) scale uniformly by width (w / 1280)
    and center the 16:9 viewport vertically.
    """
    w = max(1, int(frame_width))
    h = max(1, int(frame_height))
    scale = min(h / 720.0, w / 1280.0)
    y_origin = 0.5 * (h - 720.0 * scale)
    if anchor == "center":
        x = 0.5 * w + float(offset_x_720) * scale
    elif anchor == "left":
        x = float(offset_x_720) * scale
    elif anchor == "right":
        x = w - float(offset_x_720) * scale
    else:
        raise ValueError(f"Unsupported anchor: {anchor!r}")
    y = y_origin + float(y_720) * scale
    return (
        max(0, min(w - 1, int(round(x)))),
        max(0, min(h - 1, int(round(y)))),
    )


def detect_highway_state(frame_bgr: np.ndarray, spec: HighwaySpec) -> str:
    """Classify frame into 'active', 'no_life', or 'inactive' (menus/loading/result)."""
    if frame_bgr is None or frame_bgr.ndim != 3 or frame_bgr.shape[2] < 3 or frame_bgr.size == 0:
        return "inactive"

    h, w = frame_bgr.shape[:2]
    b = frame_bgr[:, :, 0].astype(np.int16)
    g = frame_bgr[:, :, 1].astype(np.int16)
    r = frame_bgr[:, :, 2].astype(np.int16)
    lum = b + g + r
    sat = np.maximum(np.maximum(b, g), r) - np.minimum(np.minimum(b, g), r)

    # Top-right pause circle bright white core (present on live gameplay, dimmed under No Life modal).
    # Support both standard 16:9 (0.935..0.99) and wider 20:9 letterboxed HUD (0.895..0.945).
    py0, py1 = max(0, int(round(0.03 * h))), max(1, int(round(0.11 * h)))
    p_std = lum[py0:py1, int(round(0.935 * w)) : min(w, int(round(0.99 * w)))]
    p_wide = lum[py0:py1, int(round(0.895 * w)) : min(w, int(round(0.945 * w)))]
    pause_white_frac = max(
        float((p_std > 690).mean()) if p_std.size else 0.0,
        float((p_wide > 690).mean()) if p_wide.size else 0.0,
    )
    pause_live_frac = max(
        float((p_std > 615).mean()) if p_std.size else 0.0,
        float((p_wide > 615).mean()) if p_wide.size else 0.0,
    )

    lf_y0, lf_y1 = max(0, int(round(0.04 * h))), max(1, int(round(0.11 * h)))
    lf_x0, lf_x1 = int(round(0.75 * w)), int(round(0.92 * w))
    lf_b = b[lf_y0:lf_y1, lf_x0:lf_x1]
    lf_g = g[lf_y0:lf_y1, lf_x0:lf_x1]
    lf_r = r[lf_y0:lf_y1, lf_x0:lf_x1]
    life_green_frac = (
        float(((lf_g >= 135) & ((lf_g - lf_r) >= 22) & ((lf_g - lf_b) >= -25)).mean())
        if lf_g.size
        else 0.0
    )

    # 1. Detect No Life modal via neutral-white dialog buttons + center "No Life" text (dimmed pause icon, empty LIFE)
    # under the translucent navy overlay (distinguishes real modal from bright white MV/stage flashes).
    btn_x0, btn_y0 = project_aspect_point("center", -333.0, 475.0, w, h)
    btn_x1, btn_y1 = project_aspect_point("center", 333.0, 554.0, w, h)
    btn_nw = (lum[btn_y0:btn_y1, btn_x0:btn_x1] > 580) & (sat[btn_y0:btn_y1, btn_x0:btn_x1] <= 48)
    white_btn_frac = float(btn_nw.mean()) if btn_nw.size else 0.0

    ctr_x0, ctr_y0 = project_aspect_point("center", -205.0, 274.0, w, h)
    ctr_x1, ctr_y1 = project_aspect_point("center", 205.0, 403.0, w, h)
    ctr_nw = (lum[ctr_y0:ctr_y1, ctr_x0:ctr_x1] > 540) & (sat[ctr_y0:ctr_y1, ctr_x0:ctr_x1] <= 55)
    white_ctr_frac = float(ctr_nw.mean()) if ctr_nw.size else 0.0

    tb_x0, tb_y0 = project_aspect_point("center", -448.0, 72.0, w, h)
    tb_x1, tb_y1 = project_aspect_point("center", 448.0, 173.0, w, h)
    top_bright = lum[tb_y0:tb_y1, tb_x0:tb_x1] > 540
    top_bright_frac = float(top_bright.mean()) if top_bright.size else 0.0
    edge_b = b[int(round(0.25 * h)) : int(round(0.75 * h)), max(1, int(round(0.01 * w))) : max(3, int(round(0.08 * w)))]
    edge_r = r[int(round(0.25 * h)) : int(round(0.75 * h)), max(1, int(round(0.01 * w))) : max(3, int(round(0.08 * w)))]
    edge_blue_diff = float((edge_b - edge_r).mean()) if edge_b.size else 0.0

    if (
        pause_white_frac < 0.08
        and life_green_frac < 0.06
        and 0.10 < white_btn_frac <= 0.50
        and 0.07 < white_ctr_frac <= 0.38
        and top_bright_frac < 0.08
        and edge_blue_diff >= 24.0
    ):
        return "no_life"

    # 2. Detect glowing horizontal cyan judgment bar across highway width at y_judg.
    # Require both cyan color AND vertical contrast (top/bottom rims vs translucent interior),
    # which rejects solid title cards and full-screen transition wipes.
    jy0 = max(0, int(round((spec.y_judg_frac - 0.035) * h)))
    jy1 = min(h, int(round((spec.y_judg_frac + 0.035) * h)))
    hw = min(0.49 * w, spec.hw_judg_h_frac * h)
    jx0 = max(0, int(round(spec.x_center_frac * w - 0.80 * hw)))
    jx1 = min(w, int(round(spec.x_center_frac * w + 0.80 * hw)))
    if jy1 - jy0 < 4 or jx1 <= jx0:
        return "inactive"

    jb = b[jy0:jy1, jx0:jx1]
    jg = g[jy0:jy1, jx0:jx1]
    jr = r[jy0:jy1, jx0:jx1]
    # True judgment bar is teal/cyan (G > R and B > R), rejecting lavender/purple title banners (R >= G).
    cyan_bar = (jb >= 120) & (jg >= 100) & ((jb - jr) >= 20) & ((jg - jr) >= 10)
    cyan_frac = float(cyan_bar.mean())

    # Outer upper & lower-left stadium margins are dark on live highway (< 180), unlike full-width wipes/cards.
    sky_y0, sky_y1 = max(0, int(round(0.22 * h))), max(4, int(round(0.36 * h)))
    sky_x1 = max(6, int(round(0.10 * w)))
    sky_b = float(b[sky_y0:sky_y1, :sky_x1].mean())
    side_y0, side_y1 = max(0, int(round(0.65 * h))), max(4, int(round(0.76 * h)))
    side_b = float(b[side_y0:side_y1, max(2, int(round(0.02 * w))) : max(6, int(round(0.10 * w)))].mean())

    # Live HUD lock: bright Pause icon + SCORE badge + LIFE gauge support all lane & header skins.
    sc_y0, sc_y1 = max(0, int(round(0.04 * h))), max(1, int(round(0.13 * h)))
    sc_x0, sc_x1 = int(round(0.09 * w)), int(round(0.36 * w))
    sc_b = b[sc_y0:sc_y1, sc_x0:sc_x1]
    sc_g = g[sc_y0:sc_y1, sc_x0:sc_x1]
    sc_r = r[sc_y0:sc_y1, sc_x0:sc_x1]
    score_cyan_frac = float(((sc_b >= 150) & ((sc_b - sc_r) >= 35)).mean()) if sc_b.size else 0.0
    if sc_b.size:
        sc_max = np.maximum(np.maximum(sc_b, sc_g), sc_r)
        sc_min = np.minimum(np.minimum(sc_b, sc_g), sc_r)
        score_hud_frac = float(((sc_max >= 150) & ((sc_max - sc_min) >= 35)).mean())
    else:
        score_hud_frac = 0.0

    j_max = np.maximum(np.maximum(jb, jg), jr)
    j_sat = j_max - np.minimum(np.minimum(jb, jg), jr)
    bright_bar_frac = float((j_max >= 180).mean())

    if pause_white_frac >= 0.09 and sky_b < 145.0:
        if (cyan_frac >= 0.12 or bright_bar_frac >= 0.35) and score_cyan_frac >= 0.30:
            return "active"

    has_live_hud = (score_hud_frac >= 0.28) and (pause_live_frac >= 0.06 or life_green_frac >= 0.06)
    if has_live_hud:
        lum_row_prof = (jb.astype(np.float32) + jg.astype(np.float32) + jr.astype(np.float32)).mean(axis=1)
        max_lum_row = int(np.argmax(lum_row_prof))
        lum_vc = float(lum_row_prof[max_lum_row] - lum_row_prof.min())
        rim_max = j_max[max_lum_row]
        rim_sat = j_sat[max_lum_row]
        rim_any_cont = float(((rim_max >= 120) & ((rim_sat >= 20) | (rim_max >= 180))).mean())
        if rim_any_cont >= 0.65 and (
            (lum_vc >= 55.0 and sky_b < 175.0 and side_b < 185.0)
            or (lum_vc >= 40.0 and bright_bar_frac >= 0.45 and life_green_frac >= 0.06 and score_hud_frac >= 0.35)
        ):
            return "active"

    if cyan_frac < 0.30:
        return "inactive"

    # Judgment bar has sharp bright cyan horizontal rims enclosing a dimmer translucent strip;
    # solid banners or white title text lack continuous cyan chroma across the rim or bleed to margins.
    row_prof = (jb.astype(np.float32) + jg.astype(np.float32)).mean(axis=1)
    max_row = int(np.argmax(row_prof))
    vert_contrast = float(row_prof[max_row] - row_prof.min())
    rim_b = jb[max_row].astype(np.int16)
    rim_g = jg[max_row].astype(np.int16)
    rim_r = jr[max_row].astype(np.int16)
    rim_cyan_br = float((rim_b - rim_r).mean())
    rim_cyan_gr = float((rim_g - rim_r).mean())
    rim_cont_frac = float(((rim_b >= 140) & (rim_g >= 120) & ((rim_b - rim_r) >= 18)).mean())

    if (
        vert_contrast >= 45.0
        and rim_cyan_br >= 24.0
        and rim_cyan_gr >= 10.0
        and rim_cont_frac >= 0.65
        and sky_b < 165.0
        and side_b < 180.0
    ):
        return "active"
    return "inactive"
