from __future__ import annotations

import json
from zipfile import ZipFile

import pytest

from tools.build_windows_exe import ROOT_DIR, _install_holodori_chart_library, assemble_windows_bundle, build_zip_archive, configure_song_picker


def test_windows_bundle_installs_valid_charts_and_catalog_in_repository_layout(tmp_path) -> None:
    payload = {
        "laneCount": 12, "expected_combo": 1, "source_sha256": "a" * 64,
        "notes": [{"id": "note", "type": "tap", "timeMs": 100, "lane": 2}],
    }
    archive = tmp_path / "charts.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("m0001_expert.json", json.dumps(payload))
        zf.writestr("catalog.csv", "song_id,title_ja\nm0001,Test\n")
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    assert _install_holodori_chart_library(archive, bundle) == 1
    target = bundle / "data" / "charts" / "holodori"
    assert json.loads((target / "m0001_expert.json").read_text()) == payload
    assert (target / "catalog.csv").is_file()


def test_windows_bundle_rejects_traversal_or_invalid_charts_before_writing(tmp_path) -> None:
    archive = tmp_path / "charts.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("../escape.json", "{}")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ValueError, match="Unsafe"):
        _install_holodori_chart_library(archive, bundle)
    assert not (tmp_path / "escape.json").exists()
    assert not (bundle / "data").exists()


def test_windows_bundle_refuses_to_replace_an_existing_song_chart(tmp_path) -> None:
    payload = {
        "laneCount": 12, "expected_combo": 1, "source_sha256": "a" * 64,
        "notes": [{"id": "note", "type": "tap", "timeMs": 100, "lane": 2}],
    }
    archive = tmp_path / "charts.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("m0001_expert.json", json.dumps(payload))
    bundle = tmp_path / "bundle"
    target = bundle / "data" / "charts" / "holodori" / "m0001_expert.json"
    target.parent.mkdir(parents=True)
    target.write_text("preserve", encoding="utf-8")
    with pytest.raises(FileExistsError, match="m0001_expert.json"):
        _install_holodori_chart_library(archive, bundle)
    assert target.read_text(encoding="utf-8") == "preserve"


def test_picker_contains_only_installed_non_demo_charts_and_resets_selection(tmp_path):
    path = tmp_path / "data" / "charts" / "holodori"
    path.mkdir(parents=True)
    for song in ("m0303_expert", "demo_song_expert"):
        (path / f"{song}.json").write_text("{}", encoding="utf-8")
    (path / "catalog.csv").write_text("song_id,title_ja,expert_level\nm0303,六兆年と一夜物語,30\nmissing,Missing,20\n", encoding="utf-8")
    (tmp_path / "interface.json").write_bytes((ROOT_DIR / "assets/interface.json").read_bytes())
    assert configure_song_picker(tmp_path) == 1
    assert configure_song_picker(tmp_path) == 1  # Rebuilding cannot duplicate cases.
    cases = json.loads((tmp_path / "interface.json").read_text(encoding="utf-8"))["option"]["LiveSongChoice"]["cases"]
    assert cases[1]["label"] == "EXPERT 30 · 六兆年と一夜物語 · m0303"
    assert cases[1]["pipeline_override"]["AutoLiveSongSelection"]["attach"] == {
        "selected_game": "holodori", "selected_song_id": "m0303", "selected_difficulty": "expert"
    }
    assert all(value == "" for value in cases[0]["pipeline_override"]["AutoLiveSongSelection"]["attach"].values())
    iface = json.loads((tmp_path / "interface.json").read_text(encoding="utf-8"))
    v_cases = iface["option"]["VerifiedApSongChoice"]["cases"]
    assert len(v_cases) == 1
    assert v_cases[0]["pipeline_override"]["AutoLiveSongSelection"]["attach"] == {
        "selected_game": "holodori", "selected_song_id": "m0303", "selected_difficulty": "expert"
    }


def test_source_interface_exposes_dedicated_verified_ap_task_with_28_charts() -> None:
    iface = json.loads((ROOT_DIR / "assets" / "interface.json").read_text(encoding="utf-8"))
    assert iface["version"] == "0.4.16"
    task = next(t for t in iface["task"] if t["name"] == "AutoLiveVerified")
    assert task["entry"] == "AutoLiveEntry"
    assert task["resource"] == ["holodori_cn", "holodori_jp"]
    assert task["option"][0] == "VerifiedApSongChoice"
    v_opt = iface["option"]["VerifiedApSongChoice"]
    assert len(v_opt["cases"]) == 28
    assert v_opt["default_case"] == v_opt["cases"][0]["name"]
    assert v_opt["cases"][0]["pipeline_override"]["AutoLiveSongSelection"]["attach"]["selected_song_id"] == "m0303"
    full_tasks = {t["name"] for t in next(p for p in iface["preset"] if p["name"] == "FullDailyAndStory")["task"]}
    assert "AutoLiveVerified" in full_tasks
    vp_preset = next(p for p in iface["preset"] if p["name"] == "VerifiedPureAP")
    assert vp_preset["task"][0]["name"] == "AutoLiveVerified" and vp_preset["task"][0]["enabled"] is True
    chart_preset = next(p for p in iface["preset"] if p["name"] == "ChartAutoPlay")
    assert next(t for t in chart_preset["task"] if t["name"] == "AutoLive")["option"]["LivePlayMode"] == "StrictAP"
    assert "AutoLiveBatch" in {t["name"] for t in chart_preset["task"]}
    batch_preset = next(p for p in iface["preset"] if p["name"] == "BatchAutoAP")
    assert batch_preset["task"][0]["name"] == "AutoLiveBatch" and batch_preset["task"][0]["enabled"] is True
    sync_task = next(t for t in iface["task"] if t["name"] == "SyncCharts")
    assert sync_task["entry"] == "SyncChartsEntry"
    assert {"ChartSyncMode", "ChartSyncManualPath", "ChartSyncOverwrite"}.issubset(sync_task["option"])
    all_ex_preset = next(p for p in iface["preset"] if p["name"] == "AllExpertAutoAP")
    assert all_ex_preset["task"][0]["option"]["BatchSkipFailedAp"] == "Yes"
    assert all_ex_preset["task"][0]["option"]["BatchDifficulties"] == ["Expert"]
    cal_task = next(t for t in iface["task"] if t["name"] == "CalibrateDeviceOffset")
    assert cal_task["entry"] == "CalibrateDeviceEntry"
    assert iface["option"]["CalibrateSongChoice"]["default_case"] == "verified_holodori_m0303_expert"
    usb_opt = iface["option"]["LiveUsbMode"]
    assert usb_opt["default_case"] == "Standard"
    assert [c["name"] for c in usb_opt["cases"]] == ["Standard", "Lightweight", "UltraLightweight"]
    assert "兼容性不如默认模式" in usb_opt["description"]
    assert "LiveUsbMode" in next(t for t in iface["task"] if t["name"] == "AutoLive")["option"]
    assert "LiveUsbMode" in task["option"]
    batch_task = next(t for t in iface["task"] if t["name"] == "AutoLiveBatch")
    assert batch_task["entry"] == "AutoLiveBatchEntry"
    assert {"BatchDifficulties", "BatchLevelRange", "BatchMaxSongs", "BatchSongIds"}.issubset(batch_task["option"])


def test_windows_bundle_accepts_over_1000_valid_charts(tmp_path) -> None:
    payload = {
        "laneCount": 12, "expected_combo": 1, "source_sha256": "a" * 64,
        "notes": [{"id": "note", "type": "tap", "timeMs": 100, "lane": 2}],
    }
    raw = json.dumps(payload).encode("utf-8")
    archive = tmp_path / "charts_1005.zip"
    with ZipFile(archive, "w") as zf:
        for idx in range(1, 1006):
            zf.writestr(f"m{idx:04d}_expert.json", raw)
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    assert _install_holodori_chart_library(archive, bundle) == 1005
    assert (bundle / "data" / "charts" / "holodori" / "m1005_expert.json").is_file()


def test_build_refuses_nonempty_output_without_changing_user_files(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text("preserve")
    def forbid_process_calls(*args, **kwargs):
        raise AssertionError("Assembly must not stop other instances or the ADB server")
    monkeypatch.setattr("tools.build_windows_exe.subprocess.run", forbid_process_calls)
    with pytest.raises(FileExistsError, match="preserve"):
        assemble_windows_bundle(tmp_path, tmp_path / "gui", tmp_path / "agent")
    assert config.read_text() == "preserve"


def test_portable_archive_preserves_charts_and_excludes_user_config_and_logs(tmp_path):
    bundle = tmp_path / "bundle"
    for name in ("MaaRhythm.exe", "data/charts/holodori/m0303_expert.json", "config/instances/user.json", "logs/private.log", "debug/frame.png"):
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    archive, digest = build_zip_archive(bundle, tmp_path / "release.zip")
    with ZipFile(archive) as zf:
        assert set(zf.namelist()) == {"bundle/MaaRhythm.exe", "bundle/data/charts/holodori/m0303_expert.json"}
    assert len(digest) == 64
    assert (bundle / "config/instances/user.json").read_bytes() == b"fixture"
