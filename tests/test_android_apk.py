"""Offline tests for standalone Android APK packaging, metadata, and runtime isolation."""

from __future__ import annotations

import json
import hashlib
import io
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from tools.build_android_bundle import (
    ROOT_DIR,
    build_package_zip,
    stage_android_payload,
    validate_android_requirements,
    validate_launcher_icon,
    verify_android_runtime_isolation,
)


def test_requirements_android_pins_maafw_and_rejects_desktop_deps(tmp_path: Path) -> None:
    ver = validate_android_requirements(ROOT_DIR / "requirements-android.txt")
    assert ver == "5.16.1"

    bad_pydantic = tmp_path / "req_bad.txt"
    bad_pydantic.write_text("maafw==5.16.1\npydantic>=2.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Forbidden desktop-only dependency"):
        validate_android_requirements(bad_pydantic)

    bad_cv2 = tmp_path / "req_cv2.txt"
    bad_cv2.write_text("maafw==5.16.1\nopencv-python>=4.8\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Forbidden desktop-only dependency"):
        validate_android_requirements(bad_cv2)

    missing_pin = tmp_path / "req_nopin.txt"
    missing_pin.write_text("maafw>=5.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exact 'maafw==VERSION'"):
        validate_android_requirements(missing_pin)


def test_launcher_icon_is_valid_512_png() -> None:
    width, height = validate_launcher_icon(ROOT_DIR / "android" / "icon.png")
    assert (width, height) == (512, 512)


def test_stage_zip_and_isolated_android_runtime(tmp_path: Path) -> None:
    payload_dir = tmp_path / "payload"
    stage_android_payload(payload_dir)

    assert (payload_dir / "interface.json").is_file()
    assert (payload_dir / "agent" / "main.py").is_file()
    assert (payload_dir / "requirements-android.txt").is_file()
    assert (payload_dir / "data" / "charts" / "bandori" / "demo_song_expert.json").is_file()
    assert (payload_dir / "data" / "charts" / "ournotes" / "demo_song_expert.json").is_file()
    assert (payload_dir / "data" / "charts" / "holodori" / "demo_song_expert.json").is_file()

    # Must run end-to-end with pydantic, cv2, PIL, httpx, jsonschema blocked!
    verify_android_runtime_isolation(payload_dir)

    # Remove smoke test config before asserting clean archive contents.
    smoke_cfg = payload_dir / "config"
    if smoke_cfg.exists():
        import shutil

        shutil.rmtree(smoke_cfg)

    zip_path, digest = build_package_zip(payload_dir, tmp_path / "package.zip")
    assert zip_path.is_file()
    assert len(digest) == 64
    sha_file = tmp_path / "package.zip.sha256"
    assert digest in sha_file.read_text(encoding="utf-8")

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "interface.json" in names
        assert "agent/main.py" in names
        assert "data/charts/holodori/demo_song_expert.json" in names
        assert "resource/base/pipeline/common_entry.json" in names
        assert all("\\" not in n for n in names)


def test_android_workflow_invariants() -> None:
    wf = (ROOT_DIR / ".github" / "workflows" / "android.yml").read_text(encoding="utf-8")
    assert "MFA_REPOSITORY: MaaXYZ/MFAAvalonia" in wf
    assert "MFA_REF: 8646e0c34fa1fc52cd32505bc2020bae7da9d76a" in wf
    assert "APPLICATION_ID: io.github.maarhythm.app" in wf
    assert "LAUNCHER_ICON: android/icon.png" in wf
    assert "P4A_ENTRYPOINT: agent/main.py" in wf
    assert 'foregroundServiceType="dataSync"' in wf
    assert "shizuku.apk" in wf
    assert "ANDROID_KEYSTORE_BASE64" in wf
    assert 'apply "$PWD/resource-source/android/patches/mfa-android-chart-import.patch"' in wf
    restore = wf.split("name: Restore MFAAvalonia Android dependencies", 1)[1].split("name: Decode optional", 1)[0]
    assert '"-p:AndroidPythonRuntimeAar=${{ steps.python_runtime.outputs.aar }}"' in restore
    assert "python -m tools.verify_android_apk" in wf


def test_final_apk_verifier_checks_agent_runtime_and_resource_archive(tmp_path: Path) -> None:
    def tar_bytes(files: dict[str, bytes]) -> bytes:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, data in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        return output.getvalue()

    package_buffer = io.BytesIO()
    with zipfile.ZipFile(package_buffer, "w") as package:
        for name in ("interface.json", "agent/main.py", "python/maa/__init__.py"):
            package.writestr(name, b"{}")
    package = package_buffer.getvalue()
    entries = {
        "assets/MfaPackage/package.zip": package,
        "assets/MfaPackage/package.sha256": hashlib.sha256(package).hexdigest().upper().encode(),
        "assets/MfaDependencies/shizuku.apk": b"shizuku",
        "assets/private.tar": tar_bytes({"mfa_android_agent.pyc": b"agent"}),
        "lib/arm64-v8a/libpybundle.so": tar_bytes({
            "_python_bundle/stdlib.zip": b"stdlib",
            "_python_bundle/site-packages/numpy/_core/_multiarray_umath.so": b"numpy",
        }),
        **{f"lib/arm64-v8a/{name}": b"\x7fELF" for name in (
            "libMaaFramework.so", "libMaaAgentServer.so", "libmfabridge.so",
            "libmain.so", "libpythonbin.so", "libpython3.14.so",
        )},
    }

    def write_apk(path: Path, apk_entries: dict[str, bytes]) -> None:
        with zipfile.ZipFile(path, "w") as apk:
            for name, data in apk_entries.items():
                apk.writestr(name, data)

    valid = tmp_path / "valid.apk"
    write_apk(valid, entries)
    verified = subprocess.run(
        [sys.executable, "-m", "tools.verify_android_apk", str(valid), "--abi", "arm64-v8a"],
        cwd=ROOT_DIR, capture_output=True, text=True, timeout=30,
    )
    assert verified.returncode == 0, verified.stderr
    assert "APK content verification PASSED" in verified.stdout
    assert "libpython3.14.so" in verified.stdout

    incomplete = tmp_path / "incomplete.apk"
    write_apk(incomplete, {name: value for name, value in entries.items() if name != "lib/arm64-v8a/libpython3.14.so"})
    rejected = subprocess.run(
        [sys.executable, "-m", "tools.verify_android_apk", str(incomplete), "--abi", "arm64-v8a"],
        cwd=ROOT_DIR, capture_output=True, text=True, timeout=30,
    )
    assert rejected.returncode != 0
    assert "Expected one CPython runtime" in rejected.stderr


def test_stage_external_holodori_charts(tmp_path: Path) -> None:
    charts = tmp_path / "private-charts"
    holodori = charts / "holodori"
    holodori.mkdir(parents=True)
    payload_dir = tmp_path / "payload"
    chart = holodori / "m0303_expert.json"
    chart.write_text(
        json.dumps({
            "laneCount": 12,
            "notes": [{"type": "tap", "timeMs": 760, "lane": 2}],
            "expected_combo": 1,
            "source_sha256": "a" * 64,
        }),
        encoding="utf-8",
    )
    (holodori / "catalog.csv").write_text("song_id,title_ja\nm0303,Test\n", encoding="utf-8")
    (charts / "bandori").mkdir()
    (charts / "bandori" / "demo_song_expert.json").write_text("private input", encoding="utf-8")

    stage_android_payload(payload_dir, charts_dir=charts)
    zip_path, _ = build_package_zip(payload_dir, tmp_path / "package.zip")
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.read("data/charts/holodori/m0303_expert.json") == chart.read_bytes()
        assert archive.read("data/charts/holodori/catalog.csv").startswith(b"song_id,title_ja")
        for name in ("bandori", "ournotes", "holodori"):
            stock = ROOT_DIR / "assets" / "charts" / name / "demo_song_expert.json"
            assert archive.read(f"data/charts/{name}/demo_song_expert.json") == stock.read_bytes()


@pytest.mark.parametrize(("metadata", "message"), [
    ({}, "expected_combo"),
    ({"expected_combo": 0, "source_sha256": "a" * 64}, "expected_combo"),
    ({"expected_combo": 1}, "source_sha256"),
    ({"expected_combo": 1, "source_sha256": "missing"}, "source_sha256"),
    ({"expected_combo": 1, "source_sha256": "a" * 64, "notes": []}, "playable notes"),
])
def test_stage_external_charts_preserves_previous_output_when_invalid(tmp_path: Path, metadata, message) -> None:
    charts = tmp_path / "private-charts"
    holodori = charts / "holodori"
    holodori.mkdir(parents=True)
    (holodori / "m0303_expert.json").write_text(
        json.dumps({"laneCount": 12, "notes": [{"type": "tap", "timeMs": 760, "lane": 2}], **metadata}),
        encoding="utf-8",
    )
    payload_dir = tmp_path / "payload"
    payload_dir.mkdir()
    previous = payload_dir / "existing"
    previous.write_bytes(b"previous payload")

    with pytest.raises(ValueError, match=f"m0303_expert.json.*{message}"):
        stage_android_payload(payload_dir, charts_dir=charts)
    assert previous.read_bytes() == b"previous payload"
