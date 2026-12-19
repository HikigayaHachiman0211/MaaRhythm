"""Build a validated, optional ZIP import pack for a Holodori chart snapshot."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

from tools.import_holodori_sonolus import DIFFICULTIES, load_master
from maarhythm.rhythm.chart_cache import parse_local_holodori_chart


def build_catalog(
    metadata_dir: Path,
    *,
    archive_meta_path: Path | None = None,
) -> list[dict[str, object]]:
    titles = {}
    for row in json.loads((metadata_dir / "LangMusic_Jpn.json").read_text(encoding="utf-8")):
        if row.get("id", "").startswith("la-music_title-"):
            titles[row["id"].removeprefix("la-music_title-")] = row["data"].get("text", "")
    difficulty_rows = json.loads((metadata_dir / "MusicDifficulty.json").read_text(encoding="utf-8"))
    chart_rows = json.loads((metadata_dir / "MusicDifficultyChart.json").read_text(encoding="utf-8"))
    combos = {(row["music_id"], row["difficulty_type"]): row["data"]["fullComboNoteCount"] for row in chart_rows}
    levels = {(row["music_id"], row["difficulty_type"]): row["data"]["difficultyLevel"] for row in difficulty_rows}

    catalog: dict[str, dict[str, object]] = {}
    reverse = {number: name for name, number in DIFFICULTIES.items()}
    for song_id, difficulty_type in sorted(levels):
        item = catalog.setdefault(song_id, {"song_id": song_id, "title_ja": titles.get(song_id, "")})
        difficulty = reverse[difficulty_type]
        item[f"{difficulty}_level"] = levels[song_id, difficulty_type]
        item[f"{difficulty}_combo"] = combos.get((song_id, difficulty_type))
    rows = list(catalog.values())
    if archive_meta_path is not None and archive_meta_path.is_file():
        from tools.sync_holodori_archive import enrich_catalog_rows

        archive_meta = json.loads(archive_meta_path.read_text(encoding="utf-8"))
        rows, _ = enrich_catalog_rows(rows, archive_meta)
    return rows


def build_pack(
    metadata_dir: Path,
    charts_dir: Path,
    output: Path,
    *,
    archive_meta_path: Path | None = None,
) -> dict[str, object]:
    master = load_master(metadata_dir)
    catalog = build_catalog(metadata_dir, archive_meta_path=archive_meta_path)
    verified: list[tuple[str, Path, dict]] = []
    failures: dict[str, str] = {}
    for (song_id, difficulty), expected_combo in sorted(master.items()):
        name = f"{song_id}_{difficulty}.json"
        path = charts_dir / "holodori" / name
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            parse_local_holodori_chart(path.read_bytes(), song_id, difficulty)
            if payload.get("expected_combo") != expected_combo:
                raise ValueError("judgment total differs from master metadata")
            if not re.fullmatch(r"[0-9a-f]{64}", str(payload.get("source_sha256", ""))):
                raise ValueError("source digest is missing")
            if not payload.get("notes"):
                raise ValueError("chart has no playable note starts")
            verified.append((name, path, payload))
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            failures[name] = str(exc)

    output.parent.mkdir(parents=True, exist_ok=True)
    unverified_timeline = sum(not payload.get("timeline_verified", False) for _, _, payload in verified)
    available_keys = {name.removesuffix(".json") for name, _, _ in verified}
    for item in catalog:
        song_id = str(item["song_id"])
        for difficulty in DIFFICULTIES:
            item[f"{difficulty}_available"] = f"{song_id}_{difficulty}" in available_keys
    csv_buffer = io.StringIO(newline="")
    fields = ["song_id", "title_ja"]
    if archive_meta_path is not None and archive_meta_path.is_file():
        fields.extend(["title_en", "aliases", "artist", "generations", "audio_duration_s"])
    fields.extend(f"{difficulty}_{suffix}" for difficulty in DIFFICULTIES for suffix in ("level", "combo", "available"))
    writer = csv.DictWriter(csv_buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(catalog)
    missing_buffer = io.StringIO(newline="")
    missing_writer = csv.DictWriter(missing_buffer, fieldnames=("chart", "reason"))
    missing_writer.writeheader()
    missing_writer.writerows({"chart": chart, "reason": reason} for chart, reason in sorted(failures.items()))

    readme = (
        "Holodori JPN chart snapshot\n"
        f"{len(verified)} of {len(master)} charts passed local source-digest, chart-structure and master judgment-count checks.\n"
        f"{unverified_timeline} packaged charts did not match an independent timeline reference.\n"
        "The catalog.csv file maps Japanese titles and difficulty levels to song IDs.\n"
        "Android: import this ZIP with the folder button beside Song ID. Desktop: extract the JSON files to charts/holodori/.\n"
        "This is an unofficial converter output; see source_url and source_sha256 in each chart for provenance.\n"
    )
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, path, _ in verified:
            archive.write(path, arcname=name)
        archive.writestr("catalog.csv", csv_buffer.getvalue().encode("utf-8-sig"))
        archive.writestr("unavailable-charts.csv", missing_buffer.getvalue().encode("utf-8-sig"))
        archive.writestr("README.txt", readme.encode("utf-8"))

    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix(output.suffix + ".sha256").write_text(f"{digest}  {output.name}\n", encoding="utf-8")
    report = {
        "metadata_dir": str(metadata_dir), "charts_dir": str(charts_dir), "output": str(output),
        "available": len(verified), "expected": len(master), "failed": failures,
        "timeline_verified": len(verified) - unverified_timeline,
        "timeline_unverified": unverified_timeline,
        "catalog_songs": len(catalog), "sha256": digest,
    }
    output.with_suffix(output.suffix + ".report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata-dir", type=Path, required=True)
    parser.add_argument("--charts-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive-meta", type=Path, default=None)
    args = parser.parse_args()
    report = build_pack(args.metadata_dir, args.charts_dir, args.output, archive_meta_path=args.archive_meta)
    print(f"{report['available']}/{report['expected']} charts packaged; SHA-256 {report['sha256']}")
    if report["failed"]:
        print(json.dumps(report["failed"], ensure_ascii=False, indent=2))
    return int(report["available"] == 0)


if __name__ == "__main__":
    raise SystemExit(main())
