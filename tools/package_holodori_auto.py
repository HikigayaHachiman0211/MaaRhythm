"""Verify and stage the official Holodori-Auto Windows release."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile


RELEASE_VERSION = "v1.3.1"
RELEASE_SHA256 = "b90200593f5bf6c56e2b5265c723b4f1caeb19ea149e1b9c6864621f91fd692b"
SOURCE_COMMIT = "9e64aced17ba4983cc07bae5f1328f20a1cf16dc"
SOURCE_SHA256 = "6778787991a7c724826a0b20504bedd58e08adf6c63cf36dabe92dc4b548e0e1"
SOURCE_TREE_SHA256 = "7127772597380a4d52638058b01be07edea66ed46b16cd57d939a913c286b8d2"


def find_7zip(explicit: Path | None = None) -> Path:
    candidates = [explicit] if explicit else []
    if os.environ.get("ProgramFiles"):
        candidates.append(Path(os.environ["ProgramFiles"]) / "7-Zip" / "7z.exe")
    candidates.append(Path("C:/Program Files/7-Zip/7z.exe"))
    executable = shutil.which("7z")
    if executable:
        candidates.append(Path(executable))
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("7-Zip was not found; install it or pass --seven-zip.")


def archive_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def source_archive_tree_sha256(path: Path) -> str:
    """Compute a deterministic SHA-256 over all files inside a GitHub source ZIP.

    GitHub codeload ZIP metadata/compression can change over time for the same
    commit; hashing sorted relative POSIX paths, sizes, and file digests keeps
    verification invariant to recompression while detecting any content change.
    """
    entries: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    roots: set[str] = set()
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            raw_name = info.filename.replace("\\", "/")
            if raw_name.startswith("/") or (len(raw_name) >= 2 and raw_name[1] == ":"):
                raise ValueError("Unsafe path in Holodori-Auto source archive")
            parts = raw_name.split("/")
            if any(part in ("", ".", "..") for part in parts):
                raise ValueError("Unsafe path in Holodori-Auto source archive")
            if len(parts) < 2 or not parts[0].startswith("Holodori-Auto-"):
                raise ValueError("Matching Holodori-Auto source archive has an unexpected layout")
            roots.add(parts[0])
            rel_posix = "/".join(parts[1:])
            if rel_posix in seen:
                raise ValueError(f"Duplicate entry in Holodori-Auto source archive: {rel_posix}")
            seen.add(rel_posix)
            raw = archive.read(info)
            entries.append((rel_posix, len(raw), hashlib.sha256(raw).hexdigest()))
    if len(roots) != 1 or not entries:
        raise ValueError("Matching Holodori-Auto source archive has an unexpected layout")
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for rel_posix, size, file_sha in entries:
        digest.update(f"{rel_posix}\0{size}\0{file_sha}\n".encode("utf-8"))
    return digest.hexdigest()


def stage_release(
    archive: Path,
    destination: Path,
    seven_zip: Path | None = None,
    source_archive: Path | None = None,
) -> Path:
    """Stage only the pinned upstream archive, keeping it in its own directory."""
    archive = archive.resolve()
    if archive_sha256(archive) != RELEASE_SHA256:
        raise ValueError(f"Unexpected Holodori-Auto {RELEASE_VERSION} archive SHA-256")
    if source_archive is None:
        raise ValueError(f"Provide the matching v1.3.1 source archive for commit {SOURCE_COMMIT}")
    source_archive = source_archive.resolve()
    try:
        source_tree_digest = source_archive_tree_sha256(source_archive)
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid Holodori-Auto v1.3.1 source archive ZIP") from exc
    if source_tree_digest != SOURCE_TREE_SHA256:
        raise ValueError("Unexpected Holodori-Auto v1.3.1 source archive content SHA-256")
    source_file_digest = archive_sha256(source_archive)
    destination = destination.resolve()
    marker = destination / ".maarhythm-upstream.json"
    managed_existing = False
    if marker.is_file():
        previous = json.loads(marker.read_text(encoding="utf-8"))
        if (
            previous.get("binary_sha256") == RELEASE_SHA256
            and (destination / "Holodori-Auto.exe").is_file()
        ):
            managed_existing = True
            bundled_source = destination / "source-code-v1.3.1.zip"
            if bundled_source.is_file():
                try:
                    if source_archive_tree_sha256(bundled_source) == SOURCE_TREE_SHA256:
                        return destination
                except (OSError, ValueError, zipfile.BadZipFile):
                    pass
    if destination.exists() and not managed_existing:
        raise FileExistsError(f"Refusing to replace existing directory: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    seven_zip = find_7zip(seven_zip)
    temporary_root = Path(tempfile.mkdtemp(prefix="maarhythm-holodori-", dir=destination.parent))
    try:
        subprocess.run(
            [str(seven_zip), "x", str(archive), f"-o{temporary_root}", "-y"],
            check=True,
            capture_output=True,
            text=True,
        )
        extracted = temporary_root / "Holodori-Auto"
        required = ("Holodori-Auto.exe",)
        missing = [name for name in required if not (extracted / name).is_file()]
        if missing:
            raise ValueError("Official archive is missing required files: " + ", ".join(missing))
        source_root = temporary_root / "source"
        source_root.mkdir()
        subprocess.run(
            [str(seven_zip), "x", str(source_archive), f"-o{source_root}", "-y"],
            check=True,
            capture_output=True,
            text=True,
        )
        source_candidates = list(source_root.glob("Holodori-Auto-*/"))
        if len(source_candidates) != 1:
            raise ValueError("Matching Holodori-Auto source archive has an unexpected layout")
        source_tree = source_candidates[0]
        source_required = (
            "LICENSES.md", "THIRD_PARTY_NOTICES.md", "README.md",
            "components/jump_rope/LICENSE", "components/jump_rope/NOTICE.md",
        )
        missing = [name for name in source_required if not (source_tree / name).is_file()]
        if missing:
            raise ValueError("Matching source archive is missing required files: " + ", ".join(missing))
        shutil.copy2(source_archive, extracted / "source-code-v1.3.1.zip")
        for name in source_required:
            license_file = extracted / "licenses" / name.replace("/", "__")
            license_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_tree / name, license_file)
        if managed_existing:
            shutil.copy2(source_archive, destination / "source-code-v1.3.1.zip")
            shutil.copytree(extracted / "licenses", destination / "licenses", dirs_exist_ok=True)
        else:
            (extracted / ".maarhythm-upstream.json").write_text(
                json.dumps({
                    "version": RELEASE_VERSION, "binary_sha256": RELEASE_SHA256,
                    "source_commit": SOURCE_COMMIT,
                    "source_tree_sha256": SOURCE_TREE_SHA256,
                    "source_archive_sha256": source_file_digest,
                }, indent=2) + "\n",
                encoding="utf-8",
            )
            shutil.copytree(extracted, destination, copy_function=shutil.copy2)
        current = {
            "version": RELEASE_VERSION, "binary_sha256": RELEASE_SHA256,
            "source_commit": SOURCE_COMMIT,
            "source_tree_sha256": SOURCE_TREE_SHA256,
            "source_archive_sha256": source_file_digest,
        }
        (destination / ".maarhythm-upstream.json").write_text(
            json.dumps(current, indent=2) + "\n", encoding="utf-8"
        )
        return destination
    finally:
        if temporary_root.exists():
            shutil.rmtree(temporary_root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--seven-zip", type=Path)
    parser.add_argument("--source-archive", type=Path, required=True)
    args = parser.parse_args()
    result = stage_release(args.archive, args.destination, args.seven_zip, args.source_archive)
    print(f"Holodori-Auto {RELEASE_VERSION} staged at {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
