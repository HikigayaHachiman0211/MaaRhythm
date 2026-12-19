"""Apply the accessibility shell integration, then install its maintained source files."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shell_source", type=Path)
    parser.add_argument("--check", action="store_true", help="Verify an existing installation without writing")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    shell = args.shell_source.resolve()
    if not (shell / "MFAAvalonia.Android/MFAAvalonia.Android.csproj").is_file():
        parser.error("shell_source must be an MFAAvalonia checkout")
    patch = root / "android/patches/mfa-android-accessibility.patch"
    installed = subprocess.run(["git", "-C", str(shell), "apply", "--reverse", "--check", str(patch)],
                               capture_output=True).returncode == 0
    if not installed:
        if args.check:
            raise SystemExit("Accessibility integration patch is not installed")
        subprocess.run(["git", "-C", str(shell), "apply", "--check", str(patch)], check=True)
        subprocess.run(["git", "-C", str(shell), "apply", str(patch)], check=True)
    source = root / "android/accessibility"
    count = 0
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        target = shell / path.relative_to(source)
        if args.check:
            if not target.is_file() or target.read_bytes() != path.read_bytes():
                raise SystemExit(f"Installed accessibility source differs: {target}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        count += 1
    print(f"Accessibility integration {'verified' if args.check else 'installed'}: {count} source files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
