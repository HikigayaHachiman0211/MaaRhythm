"""Compile tools/android_cap/MaaRhythmCap.java into assets/libs/maarhythm_cap.dex."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
JAVA_SRC = ROOT_DIR / "tools" / "android_cap" / "MaaRhythmCap.java"
DEFAULT_OUT_DEX = ROOT_DIR / "assets" / "libs" / "maarhythm_cap.dex"


def _find_android_sdk() -> Path:
    candidates = [
        Path(os.environ.get("ANDROID_HOME", "")) if os.environ.get("ANDROID_HOME") else None,
        Path(os.environ.get("ANDROID_SDK_ROOT", "")) if os.environ.get("ANDROID_SDK_ROOT") else None,
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" if os.environ.get("LOCALAPPDATA") else None,
    ]
    for sdk in candidates:
        if sdk and (sdk / "platforms").is_dir() and (sdk / "build-tools").is_dir():
            return sdk
    raise FileNotFoundError("Android SDK not found (checked ANDROID_HOME / LOCALAPPDATA/Android/Sdk)")


def _find_android_jar(sdk: Path) -> Path:
    platforms = sorted((sdk / "platforms").glob("android-*"), reverse=True)
    for plat in platforms:
        jar = plat / "android.jar"
        if jar.is_file():
            return jar
    raise FileNotFoundError(f"No android.jar found under {sdk / 'platforms'}")


def _find_modern_java_home() -> Path | None:
    """Locate JDK 17+ for running Android build-tools d8 without altering persistent JAVA_HOME."""
    candidates: list[Path] = []
    for base in (
        Path(r"C:\Program Files\Java"),
        Path(r"C:\Program Files\Eclipse Adoptium"),
        Path(r"C:\Program Files\Microsoft"),
    ):
        if base.is_dir():
            candidates.extend(sorted(base.iterdir(), reverse=True))
    for cand in candidates:
        name = cand.name.lower()
        if any(ver in name for ver in ("25", "24", "23", "22", "21", "17", "11")) and (cand / "bin" / "java.exe").is_file():
            return cand
    return None


def _find_d8(sdk: Path) -> Path:
    bts = sorted((sdk / "build-tools").iterdir(), reverse=True)
    for bt in bts:
        for name in ("d8.bat", "d8"):
            tool = bt / name
            if tool.is_file():
                return tool
    raise FileNotFoundError(f"No d8 tool found under {sdk / 'build-tools'}")


def build_dex(out_dex: Path = DEFAULT_OUT_DEX) -> Path:
    """Compile MaaRhythmCap.java to Dalvik bytecode dex."""
    if not JAVA_SRC.is_file():
        raise FileNotFoundError(f"Missing Java source: {JAVA_SRC}")

    sdk = _find_android_sdk()
    android_jar = _find_android_jar(sdk)
    d8 = _find_d8(sdk)
    sub_env = dict(os.environ)
    modern_jdk = _find_modern_java_home()
    javac_bin = "javac"
    if modern_jdk is not None:
        sub_env["JAVA_HOME"] = str(modern_jdk)
        sub_env["PATH"] = f"{modern_jdk / 'bin'}{os.pathsep}{sub_env.get('PATH', '')}"
        if (modern_jdk / "bin" / "javac.exe").is_file():
            javac_bin = str(modern_jdk / "bin" / "javac.exe")

    with tempfile.TemporaryDirectory(prefix="mrf_cap_build_") as tmp:
        tmp_path = Path(tmp)
        classes_dir = tmp_path / "classes"
        dex_out_dir = tmp_path / "dex"
        classes_dir.mkdir(parents=True, exist_ok=True)
        dex_out_dir.mkdir(parents=True, exist_ok=True)

        javac_cmd = [
            javac_bin,
            "--release",
            "8",
            "-encoding",
            "UTF-8",
            "-cp",
            str(android_jar),
            "-d",
            str(classes_dir),
            str(JAVA_SRC),
        ]
        try:
            subprocess.run(javac_cmd, env=sub_env, check=True)
        except subprocess.CalledProcessError:
            subprocess.run(
                [
                    javac_bin,
                    "-source",
                    "1.8",
                    "-target",
                    "1.8",
                    "-Xlint:-options",
                    "-encoding",
                    "UTF-8",
                    "-cp",
                    str(android_jar),
                    "-d",
                    str(classes_dir),
                    str(JAVA_SRC),
                ],
                env=sub_env,
                check=True,
            )

        class_files = sorted(str(p) for p in classes_dir.rglob("*.class"))
        if not class_files:
            raise RuntimeError("javac produced no .class files")

        d8_cmd = [
            str(d8),
            "--min-api",
            "26",
            "--lib",
            str(android_jar),
            "--output",
            str(dex_out_dir),
            *class_files,
        ]
        subprocess.run(d8_cmd, env=sub_env, check=True)

        built = dex_out_dir / "classes.dex"
        if not built.is_file():
            raise RuntimeError(f"d8 did not produce {built}")
        out_dex.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built, out_dex)
    return out_dex


def main() -> int:
    dex = build_dex()
    print(f"Built {dex} ({dex.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
