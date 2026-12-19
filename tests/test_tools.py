"""Tests for capture_template, adb_helper parsers, and calibrate_lanes tools."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import cv2
import numpy as np

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import GameId, LocaleId
from tools.adb_helper import parse_adb_devices_output, parse_wm_outputs
from tools.calibrate_lanes import render_lane_overlay
from tools.capture_template import crop_and_save_template, list_missing_templates
from tools.validate_assets import ASSETS_DIR


def test_adb_output_parsers() -> None:
    devices = parse_adb_devices_output(
        "List of devices attached\n"
        "127.0.0.1:16384       device product:MuMu model:MuMu12\n"
        "emulator-5554          offline\n"
    )
    assert len(devices) == 2
    assert devices[0].serial == "127.0.0.1:16384"
    assert devices[0].state == "device"
    assert devices[1].state == "offline"

    ok_disp = parse_wm_outputs("Physical size: 1280x720\n", "Physical density: 240\n", "dev1")
    assert ok_disp.matches_baseline is True

    bad_disp = parse_wm_outputs("Physical size: 1920x1080\n", "Physical density: 320\n", "dev2")
    assert bad_disp.matches_baseline is False
    assert "1920x1080" in bad_disp.warning


def test_crop_and_save_template_updates_manifest(tmp_path: Path) -> None:
    temp_assets = tmp_path / "assets"
    shutil.copytree(ASSETS_DIR / "resource" / "games" / "holodori", temp_assets / "resource" / "games" / "holodori")

    before_missing = list_missing_templates(temp_assets)
    assert any(m["slot"] == "skip_btn" and m["locale"] == "zh_cn" for m in before_missing)

    img = np.full((720, 1280, 3), 64, dtype=np.uint8)
    cv2.rectangle(img, (1120, 18), (1260, 86), (0, 255, 0), -1)

    out_png = crop_and_save_template(
        image_bgr=img,
        roi=(1120, 18, 140, 68),
        game=GameId.HOLODORI,
        locale=LocaleId.ZH_CN,
        slot="skip_btn",
        assets_root=temp_assets,
    )
    assert out_png.exists()
    cropped = cv2.imread(str(out_png), cv2.IMREAD_COLOR)
    assert cropped is not None and cropped.shape == (68, 140, 3)

    manifest_path = out_png.parent / "TEMPLATE_MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    slot_entry = next(s for s in manifest["slots"] if s["slot"] == "skip_btn")
    assert slot_entry["status"] == "captured"
    assert slot_entry["actual_roi"] == [1120, 18, 140, 68]

    after_missing = list_missing_templates(temp_assets)
    assert not any(m["slot"] == "skip_btn" and m["locale"] == "zh_cn" for m in after_missing)


def test_render_lane_overlay_produces_1280x720_annotated_frame() -> None:
    geom = get_game_profile(GameId.OURNOTES).default_lane_geometry
    blank = np.zeros((720, 1280, 3), dtype=np.uint8)
    overlay = render_lane_overlay(blank, geom)
    assert overlay.shape == (720, 1280, 3)
    assert int(np.sum(overlay)) > 0
