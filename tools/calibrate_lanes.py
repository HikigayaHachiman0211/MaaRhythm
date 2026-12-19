"""Visual lane overlay generator and calibration profile writer."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT_DIR = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT_DIR / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from maarhythm.config.game_profiles import (  # noqa: E402
    get_game_profile,
    load_calibration_profile,
    save_calibration_profile,
)
from maarhythm.config.models import GameId, LaneGeometry  # noqa: E402


def render_lane_overlay(image_bgr: np.ndarray, geometry: LaneGeometry) -> np.ndarray:
    """Draw lane dividers, hit targets, spawn line, and judgment line on a 1280x720 frame."""
    canvas = cv2.resize(image_bgr, (geometry.screen_width, geometry.screen_height))
    spawn_y = int(round(geometry.spawn_y))
    judge_y = int(round(geometry.judgment_y))
    left_x = int(round(geometry.lane_left_x))
    right_x = int(round(geometry.lane_right_x))

    # Horizontal spawn and judgment reference lines.
    cv2.line(canvas, (left_x, spawn_y), (right_x, spawn_y), (255, 200, 0), 2)
    cv2.line(canvas, (left_x, judge_y), (right_x, judge_y), (0, 255, 120), 2)

    # Vertical lane boundaries.
    lane_w = geometry.lane_width()
    for i in range(geometry.lane_count + 1):
        bx = int(round(geometry.lane_left_x + i * lane_w))
        cv2.line(canvas, (bx, spawn_y), (bx, judge_y), (200, 200, 200), 1)

    # Lane hit center points and indices.
    for lane in range(geometry.lane_count):
        cx, cy = geometry.judgment_point(float(lane))
        cv2.circle(canvas, (cx, cy), 8, (0, 80, 255), -1)
        cv2.putText(
            canvas,
            str(lane),
            (cx - 8, cy - 14),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            2,
        )
    return canvas


def main() -> int:
    parser = argparse.ArgumentParser(description="Overlay calibrated lane geometry onto screenshot.")
    parser.add_argument("--game", required=True, choices=[g.value for g in GameId])
    parser.add_argument("--input", required=True, type=Path, help="Input live screenshot PNG")
    parser.add_argument("--output", required=True, type=Path, help="Output overlay PNG")
    parser.add_argument("--save-profile", help="Optional profile_id to persist")
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=ROOT_DIR / "config" / "local_profiles",
    )
    parser.add_argument("--offset-ms", type=float, default=None)
    args = parser.parse_args()

    game = GameId(args.game)
    img = cv2.imread(str(args.input), cv2.IMREAD_COLOR)
    if img is None:
        print(f"Unable to read image: {args.input}", file=sys.stderr)
        return 1

    geometry = get_game_profile(game).default_lane_geometry
    overlay = render_lane_overlay(img, geometry)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(args.output), overlay)

    if args.save_profile:
        prof_path = args.profile_dir / f"{args.save_profile}.json"
        profile = load_calibration_profile(prof_path, game=game, profile_id=args.save_profile)
        profile.lane_geometry = geometry
        if args.offset_ms is not None:
            profile.offset_ms = args.offset_ms
        save_calibration_profile(profile, prof_path)
        print(f"Saved calibration profile to {prof_path}")

    print(f"Saved lane overlay to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
