"""Tests for tools/prepare_phone.py one-click Android phone readiness helpers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tools.build_windows_exe import _write_one_click_launcher
from tools.prepare_phone import (
    bind_mfa_instance_configs,
    check_ocr_models,
    detect_installed_games,
    parse_touch_check_result,
)


def test_detect_installed_games_recognizes_holodori_and_other_games() -> None:
    pm_out = (
        "package:com.tencent.mm\n"
        "package:game.qualiarts.hololive.dreams.com\n"
        "package:com.bilibili.bangdream\n"
        "package:game.qualiarts.hololive.dreams.com\n"
    )
    detected = detect_installed_games(pm_out)
    assert detected == [
        ("game.qualiarts.hololive.dreams.com", "holodori", "holodori_jp"),
        ("com.bilibili.bangdream", "bandori", "bandori_cn"),
    ]


def test_parse_touch_check_result_detects_oem_permission_blocks() -> None:
    ok, msg = parse_touch_check_result(0, "", "", brand="realme")
    assert ok is True
    assert msg == ""

    blocked_realme, hint_realme = parse_touch_check_result(
        255,
        "",
        "java.lang.SecurityException: Injecting input events requires INJECT_EVENTS",
        brand="realme",
    )
    assert blocked_realme is False
    assert "禁止权限监控" in hint_realme

    blocked_xiaomi, hint_xiaomi = parse_touch_check_result(
        1,
        "",
        "Permission denied",
        brand="Redmi",
    )
    assert blocked_xiaomi is False
    assert "安全设置" in hint_xiaomi


def test_check_ocr_models_detects_present_and_missing(tmp_path: Path) -> None:
    res_root = tmp_path / "resource"
    ok_empty, missing_empty = check_ocr_models(res_root)
    assert ok_empty is False
    assert len(missing_empty) == 3

    ocr_dir = res_root / "base" / "model" / "ocr"
    ocr_dir.mkdir(parents=True)
    for fname in ("det.onnx", "rec.onnx", "keys.txt"):
        (ocr_dir / fname).write_bytes(b"mock-onnx-data")

    ok_ready, missing_ready = check_ocr_models(res_root)
    assert ok_ready is True
    assert missing_ready == []


def test_bind_mfa_instance_configs_creates_and_updates_configs(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "interface.json").write_text(
        json.dumps(
            {
                "preset": [
                    {"name": "FullDailyAndStory", "label": "每日一条龙 + 过剧情"},
                    {"name": "StoryOnly", "label": "仅自动过剧情"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1. Fresh bundle seeds preset instances and config.json.
    seeded = bind_mfa_instance_configs(
        bundle_dir=bundle,
        adb_path=r"E:\MaaRhythm\platform-tools\adb.exe",
        serial="25bf97f",
        resource_name="holodori_jp",
    )
    assert len(seeded) == 2
    first_data = json.loads(seeded[0].read_text(encoding="utf-8"))
    assert first_data["Resource"] == "holodori_jp"
    assert first_data["CurrentControllerName"] == "AndroidAdb"
    assert first_data["AdbDevice"]["AdbSerial"] == "25bf97f"
    assert first_data["AdbDevice"]["AgentPath"] == "./libs/MaaAgentBinary"
    assert first_data["AdbDevice"]["AdbPath"] == "E:/MaaRhythm/platform-tools/adb.exe"

    global_cfg = json.loads((bundle / "config" / "config.json").read_text(encoding="utf-8"))
    assert "InstanceList" in global_cfg
    assert global_cfg["LastActiveInstanceName"] == "每日一条龙 + 过剧情"

    # 2. Existing instance files preserve TaskItems while updating phone serial/resource.
    first_data["TaskItems"] = [{"name": "AutoStory"}]
    seeded[0].write_text(json.dumps(first_data, ensure_ascii=False), encoding="utf-8")
    updated = bind_mfa_instance_configs(
        bundle_dir=bundle,
        adb_path=r"E:\MaaRhythm\platform-tools\adb.exe",
        serial="NEW999",
        resource_name="bandori_cn",
    )
    assert len(updated) == 2
    reloaded = json.loads(seeded[0].read_text(encoding="utf-8"))
    assert reloaded["TaskItems"] == [{"name": "AutoStory"}]
    assert reloaded["AdbDevice"]["AdbSerial"] == "NEW999"
    assert reloaded["Resource"] == "bandori_cn"


def test_one_click_launcher_writes_clean_bat_and_valid_ps1(tmp_path: Path) -> None:
    bat_path = _write_one_click_launcher(tmp_path)
    ps1_path = tmp_path / "prepare_phone.ps1"
    assert bat_path.is_file()
    assert ps1_path.is_file()

    bat_bytes = bat_path.read_bytes()
    assert bat_bytes.startswith(b"@echo off")
    assert b"prepare_phone.ps1" in bat_bytes

    ps1_bytes = ps1_path.read_bytes()
    assert ps1_bytes.startswith(b"\xef\xbb\xbf")
    ps1_text = ps1_path.read_text(encoding="utf-8-sig")
    assert "./libs/MaaAgentBinary" in ps1_text
    assert "CONNECTION_GUIDE.md" in ps1_text

    if sys.platform == "win32":
        check = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"$err = $null; [System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}', [ref]$null, [ref]$err) | Out-Null; if ($err.Count -gt 0) {{ $err; exit 1 }}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert check.returncode == 0, f"PowerShell syntax check failed: {check.stdout}\n{check.stderr}"

