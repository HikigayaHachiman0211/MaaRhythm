"""Capture, crop, and register template PNG assets into TEMPLATE_MANIFEST.json."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

ROOT_DIR = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT_DIR / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from maarhythm.config.models import GameId, LocaleId  # noqa: E402
from tools.adb_helper import capture_screencap_png  # noqa: E402


def _normalize_to_1280x720(image_bgr: np.ndarray) -> np.ndarray:
    h, w = image_bgr.shape[:2]
    if (w, h) == (1280, 720):
        return image_bgr
    return cv2.resize(image_bgr, (1280, 720), interpolation=cv2.INTER_AREA)


def crop_and_save_template(
    image_bgr: np.ndarray,
    roi: tuple[int, int, int, int],
    game: GameId,
    locale: LocaleId,
    slot: str,
    assets_root: Path | None = None,
) -> Path:
    """Crop ROI from normalized 1280x720 image, save PNG, and update TEMPLATE_MANIFEST.json."""
    root = assets_root or (ROOT_DIR / "assets")
    norm_img = _normalize_to_1280x720(image_bgr)
    x, y, w, h = roi
    x0 = max(0, min(1279, x))
    y0 = max(0, min(719, y))
    x1 = max(x0 + 1, min(1280, x0 + w))
    y1 = max(y0 + 1, min(720, y0 + h))
    crop = norm_img[y0:y1, x0:x1]

    img_dir = root / "resource" / "games" / game.value / locale.value / "image"
    img_dir.mkdir(parents=True, exist_ok=True)
    out_png = img_dir / f"{slot}.png"
    cv2.imwrite(str(out_png), crop)

    manifest_path = img_dir / "TEMPLATE_MANIFEST.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {
            "game": game.value,
            "locale": locale.value,
            "baseline_resolution": "1280x720",
            "slots": [],
        }

    now_iso = datetime.now(timezone.utc).isoformat()
    updated = False
    for entry in manifest.get("slots", []):
        if entry.get("slot") == slot:
            entry["status"] = "captured"
            entry["actual_roi"] = [x0, y0, x1 - x0, y1 - y0]
            entry["captured_at"] = now_iso
            updated = True
            break
    if not updated:
        manifest.setdefault("slots", []).append(
            {
                "slot": slot,
                "expected_roi": [x0, y0, x1 - x0, y1 - y0],
                "actual_roi": [x0, y0, x1 - x0, y1 - y0],
                "description": "",
                "status": "captured",
                "captured_at": now_iso,
            }
        )

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_png


def list_missing_templates(assets_root: Path | None = None) -> list[dict[str, Any]]:
    """Return all template slots across games/locales still marked pending_capture."""
    root = assets_root or (ROOT_DIR / "assets")
    missing: list[dict[str, Any]] = []
    for manifest_path in sorted((root / "resource" / "games").rglob("image/TEMPLATE_MANIFEST.json")):
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for slot in data.get("slots", []):
            if slot.get("status") != "captured":
                missing.append(
                    {
                        "game": data.get("game"),
                        "locale": data.get("locale"),
                        "slot": slot.get("slot"),
                        "expected_roi": slot.get("expected_roi"),
                        "description": slot.get("description", ""),
                    }
                )
    return missing


def _parse_roi(raw: str) -> tuple[int, int, int, int]:
    parts = [int(p.strip()) for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("--roi must be formatted as x,y,w,h")
    return parts[0], parts[1], parts[2], parts[3]


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture and register MaaRhythm template PNGs.")
    parser.add_argument("--list-missing", action="store_true", help="List pending template slots.")
    parser.add_argument("--game", choices=[g.value for g in GameId])
    parser.add_argument("--locale", choices=[l.value for l in LocaleId])
    parser.add_argument("--slot", help="Template slot name (without .png)")
    parser.add_argument("--roi", help="Crop ROI x,y,w,h on 1280x720 canvas")
    parser.add_argument("--input", type=Path, help="Input screenshot PNG path")
    parser.add_argument("--serial", help="ADB device serial to capture screenshot from")
    args = parser.parse_args()

    if args.list_missing:
        missing = list_missing_templates()
        print(f"Pending templates: {len(missing)}")
        for item in missing:
            print(f"  - [{item['game']}/{item['locale']}] {item['slot']} roi={item['expected_roi']} :: {item['description']}")
        return 0

    if not (args.game and args.locale and args.slot and args.roi):
        parser.error("--game, --locale, --slot, and --roi are required unless --list-missing is used")

    if args.input:
        img = cv2.imread(str(args.input), cv2.IMREAD_COLOR)
    elif args.serial:
        tmp_png = ROOT_DIR / "debug" / f"capture_{args.game}_{args.slot}.png"
        capture_screencap_png(args.serial, tmp_png)
        img = cv2.imread(str(tmp_png), cv2.IMREAD_COLOR)
    else:
        parser.error("Provide either --input <png> or --serial <adb_serial>")
        return 2

    if img is None:
        print("Failed to decode input screenshot", file=sys.stderr)
        return 1

    out_png = crop_and_save_template(
        image_bgr=img,
        roi=_parse_roi(args.roi),
        game=GameId(args.game),
        locale=LocaleId(args.locale),
        slot=args.slot,
    )
    print(f"Saved template to {out_png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
