"""Check the installed payload, not just the resource ZIP, before shipping an APK."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import tarfile
import zipfile
from pathlib import Path


def verify_accessibility_entries(apk: zipfile.ZipFile, abi: str) -> None:
    """Check compiled services, service metadata and the JNI route in the delivered APK."""
    names = set(apk.namelist())
    if "res/xml/maarhythm_accessibility.xml" not in names:
        raise ValueError("APK lacks accessibility service metadata")
    dex = b"".join(apk.read(name) for name in sorted(names) if re.fullmatch(r"classes\d*\.dex", name))
    for marker in (
        b"Lcom/fox/MFAAvalonia/MfaAccessibilityService;",
        b"Lcom/fox/MFAAvalonia/MfaScreenCaptureService;",
        b"Lcom/fox/MFAAvalonia/MfaTouchStream;",
        b"Lcom/fox/MFAAvalonia/MfaCaptureGeometry;", b"Lcom/fox/MFAAvalonia/MfaGameHandoff;",
        b"prepareGame", b"targetReady", b"hasSession",
        b"dispatchGesture", b"continueStroke",
    ):
        if marker not in dex:
            raise ValueError(f"APK lacks compiled accessibility code: {marker!r}")
    manifest = apk.read("AndroidManifest.xml")
    for value in (
        "com.fox.MFAAvalonia.MfaAccessibilityService", "com.fox.MFAAvalonia.MfaScreenCaptureService",
        "android.permission.BIND_ACCESSIBILITY_SERVICE", "android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION",
    ):
        if value.encode() not in manifest and value.encode("utf-16-le") not in manifest:
            raise ValueError(f"APK manifest lacks accessibility declaration: {value}")
    native = apk.read(f"lib/{abi}/libmfabridge.so")
    for symbol in (b"Java_com_fox_MFAAvalonia_MfaNativeBridge_setAccessibilityInput",
                   b"Java_com_fox_MFAAvalonia_MfaNativeBridge_configureFrameStore"):
        if symbol not in native:
            raise ValueError(f"APK native bridge lacks accessibility entrypoint: {symbol!r}")


def verify_android_apk(path: Path, abi: str, *, require_accessibility: bool = False) -> dict[str, object]:
    with zipfile.ZipFile(path) as apk:
        names = set(apk.namelist())
        required = {
            "assets/private.tar",
            "assets/MfaPackage/package.zip",
            "assets/MfaPackage/package.sha256",
            "assets/MfaDependencies/shizuku.apk",
            *(f"lib/{abi}/{name}" for name in (
                "libMaaFramework.so", "libMaaAgentServer.so", "libmfabridge.so",
                "libmain.so", "libpybundle.so", "libpythonbin.so",
            )),
        }
        missing = required - names
        if missing:
            raise ValueError(f"APK is incomplete; missing: {', '.join(sorted(missing))}")
        if require_accessibility:
            verify_accessibility_entries(apk, abi)
        python_libraries = sorted(
            name for name in names
            if re.fullmatch(rf"lib/{re.escape(abi)}/libpython3\.\d+\.so", name)
        )
        if len(python_libraries) != 1:
            raise ValueError(f"Expected one CPython runtime for {abi}, got {python_libraries}")
        for name in python_libraries + [f"lib/{abi}/libmain.so", f"lib/{abi}/libmfabridge.so"]:
            with apk.open(name) as library:
                if library.read(4) != b"\x7fELF":
                    raise ValueError(f"Invalid native library: {name}")

        with tarfile.open(fileobj=io.BytesIO(apk.read("assets/private.tar")), mode="r:*") as private:
            if not {"mfa_android_agent.py", "mfa_android_agent.pyc"}.intersection(private.getnames()):
                raise ValueError("Python service archive is missing its Agent entrypoint")
        with tarfile.open(fileobj=io.BytesIO(apk.read(f"lib/{abi}/libpybundle.so")), mode="r:*") as bundle:
            members = set(bundle.getnames())
            has_numpy = any(
                name.startswith("_python_bundle/site-packages/numpy/_core/_multiarray_umath.")
                and name.endswith(".so") for name in members
            )
            if "_python_bundle/stdlib.zip" not in members or not has_numpy:
                raise ValueError("Python bundle is missing the standard library or compiled NumPy")

        payload = apk.read("assets/MfaPackage/package.zip")
        digest = hashlib.sha256(payload).hexdigest()
        recorded = apk.read("assets/MfaPackage/package.sha256").decode("utf-8-sig").split()[0]
        if digest != recorded.lower():
            raise ValueError("Embedded resource package SHA-256 mismatch")
        with zipfile.ZipFile(io.BytesIO(payload)) as resources:
            resources_required = {"interface.json", "agent/main.py", "python/maa/__init__.py"}
            missing = resources_required - set(resources.namelist())
            if missing:
                raise ValueError(f"Resource package is incomplete; missing: {', '.join(sorted(missing))}")
            charts = sorted(
                name for name in resources.namelist()
                if name.startswith("data/charts/holodori/") and name.endswith(".json")
                and not name.endswith("/demo_song_expert.json")
            )
            for name in charts:
                chart = json.loads(resources.read(name))
                if (
                    not chart.get("notes") or not chart.get("expected_combo")
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", chart.get("source_sha256", ""))
                ):
                    raise ValueError(f"Packaged chart lacks validated source metadata: {name}")

    return {
        "abi": abi,
        "python_runtime": python_libraries[0],
        "holodori_charts": charts,
        "resource_sha256": digest,
        "accessibility_verified": require_accessibility,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    parser.add_argument("--abi", choices=("arm64-v8a", "x86_64"), default="arm64-v8a")
    parser.add_argument("--require-accessibility", action="store_true")
    args = parser.parse_args()
    print(json.dumps(verify_android_apk(args.apk, args.abi, require_accessibility=args.require_accessibility), ensure_ascii=False, indent=2))
    print("APK content verification PASSED (device behavior still requires a real-device test).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
