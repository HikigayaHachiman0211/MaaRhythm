"""Reject APKs that contain resource charts but miss the actual accessibility runtime."""
import io
import zipfile

import pytest

from tools.verify_android_apk import verify_accessibility_entries


def apk_entries():
    return {
        "res/xml/maarhythm_accessibility.xml": b"metadata",
        "classes.dex": b" ".join((
            b"Lcom/fox/MFAAvalonia/MfaAccessibilityService;",
            b"Lcom/fox/MFAAvalonia/MfaScreenCaptureService;",
            b"Lcom/fox/MFAAvalonia/MfaTouchStream;", b"dispatchGesture", b"continueStroke",
            b"Lcom/fox/MFAAvalonia/MfaCaptureGeometry;", b"Lcom/fox/MFAAvalonia/MfaGameHandoff;",
            b"prepareGame", b"targetReady", b"hasSession",
        )),
        "AndroidManifest.xml": " ".join((
            "com.fox.MFAAvalonia.MfaAccessibilityService", "com.fox.MFAAvalonia.MfaScreenCaptureService",
            "android.permission.BIND_ACCESSIBILITY_SERVICE", "android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION",
        )).encode("utf-16-le"),
        "lib/arm64-v8a/libmfabridge.so": b" ".join((
            b"Java_com_fox_MFAAvalonia_MfaNativeBridge_setAccessibilityInput",
            b"Java_com_fox_MFAAvalonia_MfaNativeBridge_configureFrameStore",
        )),
    }


def verify(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    with zipfile.ZipFile(buffer) as archive:
        verify_accessibility_entries(archive, "arm64-v8a")


def test_compiled_runtime_and_utf16_manifest_are_detected():
    verify(apk_entries())


@pytest.mark.parametrize("entry", [
    "classes.dex", "AndroidManifest.xml", "lib/arm64-v8a/libmfabridge.so",
])
def test_partial_runtime_is_rejected(entry):
    entries = apk_entries()
    entries[entry] = b"unrelated build output"
    with pytest.raises(ValueError):
        verify(entries)


def test_metadata_is_required_even_when_code_exists():
    entries = apk_entries()
    entries.pop("res/xml/maarhythm_accessibility.xml")
    with pytest.raises(ValueError, match="metadata"):
        verify(entries)


@pytest.mark.parametrize("marker", [b"MfaCaptureGeometry;", b"MfaGameHandoff;"])
def test_apk_requires_compiled_capture_handoff_runtime(marker):
    entries = apk_entries()
    entries["classes.dex"] = entries["classes.dex"].replace(marker, b"OldRuntime;")
    with pytest.raises(ValueError, match="compiled accessibility code"):
        verify(entries)


def test_agent_main_hydrates_android_service_argument_env(monkeypatch, tmp_path):
    import json
    import os
    import main as agent_main

    payload = {
        "config_dir": str(tmp_path / "cfg"),
        "pause_flag_path": str(tmp_path / "cfg" / "pause_1.flag"),
        "runtime_override_path": str(tmp_path / "cfg" / "runtime_overrides_1.json"),
        "android_run_mode": "accessibility",
    }
    keys = (
        "MAARHYTHM_CONFIG_DIR",
        "MAARHYTHM_PAUSE_FLAG",
        "MAARHYTHM_RUNTIME_OVERRIDE",
        "MAARHYTHM_ANDROID_RUN_MODE",
    )
    previous = {k: os.environ.get(k) for k in keys}
    monkeypatch.setenv("PYTHON_SERVICE_ARGUMENT", json.dumps(payload))
    for key in keys:
        os.environ.pop(key, None)

    try:
        agent_main._hydrate_android_service_env()

        assert os.environ["MAARHYTHM_CONFIG_DIR"] == payload["config_dir"]
        assert os.environ["MAARHYTHM_PAUSE_FLAG"] == payload["pause_flag_path"]
        assert os.environ["MAARHYTHM_RUNTIME_OVERRIDE"] == payload["runtime_override_path"]
        assert os.environ["MAARHYTHM_ANDROID_RUN_MODE"] == "accessibility"
    finally:
        for key, old_val in previous.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val


def test_holodori_ja_jp_package_prefers_jp():
    from maarhythm.config.game_profiles import get_game_profile
    from maarhythm.config.models import GameId, LocaleId

    profile = get_game_profile(GameId.HOLODORI)
    assert profile.package_names[LocaleId.JA_JP] == "game.qualiarts.hololive.dreams.jp"
