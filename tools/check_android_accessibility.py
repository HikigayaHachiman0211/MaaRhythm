"""Run the Android-independent gesture scenarios on a local JDK, without a phone."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--android-jar", type=Path, help="Also compile all service Java against this SDK")
    parser.add_argument("--shell-source", type=Path, default=Path("dist/apk-build/mfa-source"))
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    java_home = os.environ.get("JAVA_HOME", "")
    suffix = ".exe" if os.name == "nt" else ""
    javac = str(Path(java_home) / "bin" / ("javac" + suffix)) if java_home else shutil.which("javac")
    java = str(Path(java_home) / "bin" / ("java" + suffix)) if java_home else shutil.which("java")
    if not javac or not java:
        parser.error("Set JAVA_HOME to a JDK (21 for the Android build)")
    sources = root / "android/accessibility/MFAAvalonia.Android/Java/com/fox/MFAAvalonia"
    with tempfile.TemporaryDirectory(prefix="maarhythm-accessibility-") as output:
        subprocess.run([javac, "-encoding", "UTF-8", "-d", output,
                        str(sources / "MfaTouchStream.java"),
                        str(root / "android/tests/MfaTouchStreamTest.java")], check=True)
        subprocess.run([java, "-cp", output, "com.fox.MFAAvalonia.MfaTouchStreamTest"], check=True)
        subprocess.run([javac, "-encoding", "UTF-8", "-d", output,
                        str(sources / "MfaCaptureGeometry.java"), str(sources / "MfaGameHandoff.java"),
                        str(root / "android/tests/MfaCaptureHandoffTest.java")], check=True)
        subprocess.run([java, "-cp", output, "com.fox.MFAAvalonia.MfaCaptureHandoffTest"], check=True)
        if args.android_jar:
            bridge = args.shell_source / "MFAAvalonia.Android/Java/com/fox/MFAAvalonia/MfaNativeBridge.java"
            subprocess.run([javac, "-encoding", "UTF-8", "-cp", str(args.android_jar), "-d", output,
                            *(str(path) for path in sorted(sources.glob("*.java"))), str(bridge)], check=True)
            print("Accessibility services: Android SDK Java compilation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
