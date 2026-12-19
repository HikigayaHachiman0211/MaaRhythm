from __future__ import annotations

from pathlib import Path

from maarhythm.maa_plugins import REGISTERED_ACTIONS
from maarhythm.maa_plugins import auxiliary_plugins
from tools.package_holodori_auto import RELEASE_SHA256, stage_release


def test_holodori_auto_launches_bundled_app_or_opens_official_release(tmp_path, monkeypatch) -> None:
    executable = tmp_path / "Holodori-Auto" / "Holodori-Auto.exe"
    executable.parent.mkdir()
    executable.write_bytes(b"Windows app")
    launches = []
    monkeypatch.setattr(auxiliary_plugins.subprocess, "Popen", lambda *a, **k: launches.append((a, k)))
    monkeypatch.setattr(auxiliary_plugins.webbrowser, "open", lambda url: launches.append(url))

    assert auxiliary_plugins.launch_holodori_auto(tmp_path, platform="nt") == "launched"
    assert launches[0][0][0] == [str(executable)]
    assert launches[0][1]["cwd"] == str(executable.parent)
    assert auxiliary_plugins.launch_holodori_auto(tmp_path / "empty", platform="nt") == "download_page_opened"
    assert launches[1] == auxiliary_plugins.HOLODORI_AUTO_RELEASES
    assert auxiliary_plugins.launch_holodori_auto(tmp_path, platform="android") == "unsupported_platform"
    assert len(launches) == 2
    assert "maarhythm_launch_holodori_auto" in REGISTERED_ACTIONS


def test_upstream_stager_rejects_unverified_archive_without_creating_destination(tmp_path) -> None:
    archive = tmp_path / "wrong.7z"
    archive.write_bytes(b"not the pinned release")
    destination = tmp_path / "bundle" / "Holodori-Auto"
    try:
        stage_release(archive, destination)
    except ValueError as error:
        assert "SHA-256" in str(error)
    else:
        raise AssertionError("unexpected archive was accepted")
    assert not destination.exists()


def test_upstream_release_digest_is_pinned() -> None:
    assert RELEASE_SHA256 == "b90200593f5bf6c56e2b5265c723b4f1caeb19ea149e1b9c6864621f91fd692b"


def test_interface_gates_desktop_minigame_launcher_to_win32() -> None:
    import json

    interface = json.loads(Path("assets/interface.json").read_text(encoding="utf-8"))
    task = next(item for item in interface["task"] if item["name"] == "HolodoriMiniGames")
    assert task["controller"] == ["HolodoriWin32"]
    assert task["resource"] == ["holodori_cn", "holodori_jp"]
