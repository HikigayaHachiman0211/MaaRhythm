"""Synchronize lightweight derived Holodori assets from E:\\holodori-archive."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_ARCHIVE_ROOT = Path(r"E:\holodori-archive")
DEFAULT_OUTPUT_DIR = ROOT_DIR / "assets" / "resource" / "games" / "holodori" / "common" / "data"

_SONG_ID_RE = re.compile(r"^m\d+$")
_JACKET_ID_RE = re.compile(r"(m\d+)$")
_MPEG1_L3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG1_SAMPLE_RATES = (44100, 48000, 32000, 0)


def parse_mp3_duration_s(path: Path) -> float | None:
    """Compute MPEG-1 Layer III duration in seconds using pure-Python frame scanning."""
    if not path.is_file():
        return None
    data = path.read_bytes()
    n = len(data)
    pos = 0
    if n >= 10 and data[:3] == b"ID3":
        tag_size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        pos = min(n, 10 + tag_size)

    total_samples = 0
    sample_rate: int | None = None
    while pos + 4 <= n:
        if data[pos] == 0xFF and (data[pos + 1] & 0xE0) == 0xE0:
            ver = (data[pos + 1] >> 3) & 3
            layer = (data[pos + 1] >> 1) & 3
            bi = (data[pos + 2] >> 4) & 0xF
            si = (data[pos + 2] >> 2) & 3
            pad = (data[pos + 2] >> 1) & 1
            if ver == 3 and layer == 1 and 0 < bi < 15 and si < 3:
                bitrate = _MPEG1_L3_BITRATES[bi] * 1000
                sr = _MPEG1_SAMPLE_RATES[si]
                frame_len = (144 * bitrate) // sr + pad
                if frame_len >= 24 and pos + frame_len <= n:
                    total_samples += 1152
                    sample_rate = sr
                    pos += frame_len
                    continue
        pos += 1

    if sample_rate and total_samples > 0:
        return round(total_samples / float(sample_rate), 2)
    return None


def _resolve_song_id(item: dict[str, Any]) -> str:
    sub = str(item.get("sub") or "").strip()
    if _SONG_ID_RE.fullmatch(sub):
        return sub
    match = _JACKET_ID_RE.search(str(item.get("id") or "").strip())
    return match.group(1) if match else ""


def _title_variants(*raw_titles: str) -> list[str]:
    seen: list[str] = []
    for raw in raw_titles:
        text = raw.strip()
        if not text:
            continue
        candidates = [text]
        ascii_quotes = text.replace("\u2019", "'").replace("\u2018", "'")
        if ascii_quotes != text:
            candidates.append(ascii_quotes)
        for cand in candidates:
            if cand not in seen:
                seen.append(cand)
    return seen


def _load_gzip_json(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def build_archive_metadata(archive_root: Path) -> dict[str, Any]:
    """Build bilingual song metadata, artist/generation attributes, and audio durations."""
    data_dir = archive_root / "data"
    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    char_by_id: dict[str, dict[str, Any]] = {
        str(entry["id"]): entry
        for entry in manifest.get("characters", [])
        if isinstance(entry, dict) and entry.get("id")
    }
    jackets = _load_gzip_json(data_dir / "jacket.json.gz").get("items", [])

    songs: dict[str, dict[str, Any]] = {}
    for item in sorted(jackets, key=_resolve_song_id):
        song_id = _resolve_song_id(item)
        if not _SONG_ID_RE.fullmatch(song_id):
            continue
        title_en = str(item.get("title") or "").strip()
        localized = item.get("t") if isinstance(item.get("t"), dict) else {}
        title_ja = str(localized.get("ja") or "").strip() or title_en

        # Keep artist/character names strictly outside OCR song aliases to avoid multi-song collisions.
        aliases = _title_variants(title_ja, title_en)
        char_ids = [str(cid) for cid in (item.get("chars") or []) if str(cid).strip()]
        display_names: list[str] = []
        artist_forms: list[str] = []
        for cid in char_ids:
            info = char_by_id.get(cid)
            if info:
                primary_name = str(info.get("name") or info.get("name_en") or info.get("name_ja") or "").strip()
                if primary_name and primary_name not in display_names:
                    display_names.append(primary_name)
                for field in ("name", "name_en", "name_ja"):
                    val = str(info.get(field) or "").strip()
                    if val and val not in artist_forms:
                        artist_forms.append(val)
        if not display_names:
            fallback_name = str(item.get("charName") or "").strip()
            if fallback_name:
                display_names.append(fallback_name)
                artist_forms.append(fallback_name)

        artist_display = " / ".join(display_names[:2])
        if len(display_names) > 2:
            artist_display += f" +{len(display_names) - 2}"

        generations = [str(g).strip() for g in (item.get("gen") or []) if str(g).strip()]
        audio_path = archive_root / "out" / "audio" / "music" / f"music_short_{song_id}.mp3"
        audio_duration_s = parse_mp3_duration_s(audio_path)

        songs[song_id] = {
            "song_id": song_id,
            "title_ja": title_ja,
            "title_en": title_en or title_ja,
            "aliases": aliases,
            "artist": artist_display,
            "artists": artist_forms,
            "generations": generations,
            "audio_duration_s": audio_duration_s,
            "jacket_sha256": str(item.get("sha256") or ""),
        }

    return {
        "schema_version": 1,
        "archive_revision": manifest.get("revision"),
        "game_version": (manifest.get("game") or {}).get("version"),
        "song_count": len(songs),
        "songs": songs,
    }


def build_jacket_index(
    archive_root: Path,
    output_path: Path,
    *,
    grid_size: int = 16,
) -> dict[str, Any]:
    """Generate compressed 16x16 RGB jacket descriptors (.npz) for pure-NumPy visual recognition."""
    jackets = _load_gzip_json(archive_root / "data" / "jacket.json.gz").get("items", [])
    items_by_song: dict[str, dict[str, Any]] = {}
    for item in jackets:
        song_id = _resolve_song_id(item)
        if _SONG_ID_RE.fullmatch(song_id):
            items_by_song[song_id] = item

    song_ids: list[str] = []
    descriptors: list[np.ndarray] = []
    shas: list[str] = []

    for song_id in sorted(items_by_song):
        item = items_by_song[song_id]
        files = item.get("files") or []
        if not files:
            continue
        img_path = archive_root / "out" / Path(str(files[0]))
        if not img_path.is_file():
            continue
        with Image.open(img_path) as im:
            resized = im.convert("RGB").resize((grid_size, grid_size), Image.Resampling.BILINEAR)
            arr = np.asarray(resized, dtype=np.uint8)
        song_ids.append(song_id)
        descriptors.append(arr)
        shas.append(str(item.get("sha256") or ""))

    if not descriptors:
        raise ValueError(f"No valid jacket images found under {archive_root / 'out' / 'images' / 'jacket'}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        output_path,
        song_ids=np.array(song_ids),
        descriptors=np.stack(descriptors, axis=0),
        sha256=np.array(shas),
        grid_size=np.array([grid_size], dtype=np.int32),
    )
    return {
        "output": str(output_path),
        "count": len(song_ids),
        "grid_size": grid_size,
        "bytes": output_path.stat().st_size,
    }


def _summarize_rgba_palette(img_path: Path, *, alpha_min: int = 120) -> dict[str, Any] | None:
    if not img_path.is_file():
        return None
    with Image.open(img_path) as im:
        arr = np.asarray(im.convert("RGBA"))
    mask = arr[:, :, 3] >= alpha_min
    rgb = arr[:, :, :3][mask]
    if rgb.size == 0:
        return None
    r = rgb[:, 0].astype(np.int16)
    g = rgb[:, 1].astype(np.int16)
    b = rgb[:, 2].astype(np.int16)
    sat = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
    hi_sat = sat >= 45
    white_core = (r >= 200) & (g >= 200) & (b >= 200) & (sat <= 45)
    return {
        "pixel_count": int(rgb.shape[0]),
        "med_rgb": [int(v) for v in np.median(rgb, axis=0)],
        "hi_sat_frac": round(float(hi_sat.mean()), 4),
        "med_sat_rgb": [int(v) for v in np.median(rgb[hi_sat], axis=0)] if hi_sat.any() else None,
        "white_core_frac": round(float(white_core.mean()), 4),
    }


def build_skin_profiles(archive_root: Path, output_path: Path) -> dict[str, Any]:
    """Summarize official live note and lane skin color profiles for offline detector regression."""
    skin_dir = archive_root / "out" / "images" / "live_skin"
    note_skins: dict[str, dict[str, Any]] = {}
    for skin_id in ("default-01", "default-02", "default-03"):
        kinds: dict[str, Any] = {}
        for kind in ("normal", "flick", "critical", "long", "long-bg", "long-relay", "long-relay-critical"):
            summary = _summarize_rgba_palette(skin_dir / f"img_live_skin_note_detail_{skin_id}-{kind}.png", alpha_min=180)
            if summary is not None:
                kinds[kind] = summary
        if kinds:
            note_skins[skin_id] = kinds

    lane_bars_by_md5: dict[str, dict[str, Any]] = {}
    for path in sorted(skin_dir.glob("img_live_skin_lane_bar_*.png")):
        digest = hashlib.md5(path.read_bytes()).hexdigest()[:12]
        skin_key = path.stem.removeprefix("img_live_skin_lane_bar_")
        if digest not in lane_bars_by_md5:
            palette = _summarize_rgba_palette(path, alpha_min=80)
            lane_bars_by_md5[digest] = {
                "md5": digest,
                "med_rgb": palette["med_rgb"] if palette else None,
                "skins": [skin_key],
            }
        else:
            lane_bars_by_md5[digest]["skins"].append(skin_key)

    payload = {
        "schema_version": 1,
        "note_skins": note_skins,
        "lane_bar_classes": list(lane_bars_by_md5.values()),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _chart_max_end_ms(payload: dict[str, Any]) -> float:
    notes = payload.get("notes") or []
    max_ms = 0.0
    for note in notes:
        t0 = float(note.get("timeMs", 0.0) or 0.0)
        t1 = float(note.get("endTimeMs", t0) or t0)
        max_ms = max(max_ms, t0, t1)
        for wp in note.get("waypoints") or ():
            max_ms = max(max_ms, float(wp.get("timeMs", 0.0) or 0.0))
    return max_ms


def audit_charts_against_audio(charts_source: Path, archive_meta: dict[str, Any]) -> dict[str, Any]:
    """Check chart end timestamps against official short MP3 durations to catch truncated/mis-timed charts."""
    songs = archive_meta.get("songs", {})
    checked = 0
    timeline_unverified_checked = 0
    anomalies: list[dict[str, Any]] = []

    def _inspect(name: str, payload: dict[str, Any]) -> None:
        nonlocal checked, timeline_unverified_checked
        song_id, _, _ = Path(name).stem.rpartition("_")
        song = songs.get(song_id)
        if not song or not song.get("audio_duration_s"):
            return
        audio_ms = float(song["audio_duration_s"]) * 1000.0
        max_ms = _chart_max_end_ms(payload)
        checked += 1
        verified = bool(payload.get("timeline_verified", False))
        if not verified:
            timeline_unverified_checked += 1
        if max_ms > audio_ms + 4000.0 or max_ms < audio_ms * 0.50:
            anomalies.append(
                {
                    "chart": name,
                    "timeline_verified": verified,
                    "chart_end_s": round(max_ms / 1000.0, 2),
                    "audio_duration_s": song["audio_duration_s"],
                }
            )

    if charts_source.is_file() and charts_source.suffix.lower() == ".zip":
        with zipfile.ZipFile(charts_source) as archive:
            for name in sorted(archive.namelist()):
                if name.endswith(".json"):
                    _inspect(name, json.loads(archive.read(name).decode("utf-8")))
    elif charts_source.is_dir():
        target = charts_source / "holodori" if (charts_source / "holodori").is_dir() else charts_source
        for path in sorted(target.glob("*_*.json")):
            if path.stem.casefold().startswith("demo_song"):
                continue
            _inspect(path.name, json.loads(path.read_text(encoding="utf-8")))
    else:
        raise FileNotFoundError(f"Missing charts source for audio audit: {charts_source}")

    return {
        "checked": checked,
        "timeline_unverified_checked": timeline_unverified_checked,
        "anomalies": anomalies,
    }


def enrich_catalog_rows(
    rows: list[dict[str, Any]],
    archive_meta: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Enrich catalog.csv rows with bilingual titles, aliases, artist, generation, and audio duration."""
    songs = archive_meta.get("songs", {})
    extra_cols = ("title_en", "aliases", "artist", "generations", "audio_duration_s")
    if not rows:
        return [], ["song_id", "title_ja", *extra_cols]

    base_fields = list(rows[0].keys())
    ordered_fields: list[str] = []
    for col in base_fields:
        ordered_fields.append(col)
        if col == "title_ja":
            for extra in extra_cols:
                if extra not in base_fields and extra not in ordered_fields:
                    ordered_fields.append(extra)
    for extra in extra_cols:
        if extra not in ordered_fields:
            ordered_fields.append(extra)

    enriched: list[dict[str, Any]] = []
    for row in rows:
        updated = dict(row)
        song = songs.get(str(row.get("song_id") or "").strip())
        if song:
            title_ja = str(row.get("title_ja") or "").strip() or str(song.get("title_ja") or "").strip()
            title_en = str(song.get("title_en") or "").strip()
            aliases = _title_variants(title_ja, title_en, *(song.get("aliases") or []))
            updated["title_ja"] = title_ja
            updated["title_en"] = title_en
            updated["aliases"] = "|".join(aliases)
            updated["artist"] = str(song.get("artist") or "").strip()
            updated["generations"] = "|".join(song.get("generations") or [])
            dur = song.get("audio_duration_s")
            updated["audio_duration_s"] = f"{dur:.2f}" if isinstance(dur, (int, float)) else ""
        else:
            for extra in extra_cols:
                updated.setdefault(extra, "")
        enriched.append(updated)
    return enriched, ordered_fields


def enrich_chart_library_zip(zip_path: Path, archive_meta: dict[str, Any]) -> dict[str, Any]:
    """Update catalog.csv inside an existing chart ZIP while preserving all chart JSONs byte-for-byte."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"Missing chart ZIP: {zip_path}")

    tmp_zip = zip_path.with_suffix(".zip.tmp")
    songs_count = 0
    with zipfile.ZipFile(zip_path, "r") as src:
        catalog_entry = next((n for n in src.namelist() if n == "catalog.csv"), None)
        if catalog_entry is None:
            raise ValueError(f"{zip_path} does not contain catalog.csv")
        existing_rows = list(csv.DictReader(io.StringIO(src.read(catalog_entry).decode("utf-8-sig"))))
        enriched_rows, fieldnames = enrich_catalog_rows(existing_rows, archive_meta)
        songs_count = len(enriched_rows)

        csv_buf = io.StringIO(newline="")
        writer = csv.DictWriter(csv_buf, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(enriched_rows)
        new_catalog_bytes = csv_buf.getvalue().encode("utf-8-sig")

        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as dst:
            for info in src.infolist():
                if info.filename == "catalog.csv":
                    dst.writestr("catalog.csv", new_catalog_bytes)
                else:
                    dst.writestr(info, src.read(info.filename))

    tmp_zip.replace(zip_path)
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path = zip_path.with_suffix(zip_path.suffix + ".sha256")
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")

    report_path = zip_path.with_suffix(zip_path.suffix + ".report.json")
    if report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["sha256"] = digest
        report["archive_revision"] = archive_meta.get("archive_revision")
        report["archive_enriched_songs"] = songs_count
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {"zip_path": str(zip_path), "songs": songs_count, "sha256": digest}


def sync_all(
    archive_root: Path = DEFAULT_ARCHIVE_ROOT,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    *,
    enrich_chart_zip: Path | None = None,
    audit_charts: Path | None = None,
) -> dict[str, Any]:
    """Extract metadata, jacket descriptors, and skin profiles from E:\\holodori-archive."""
    if not (archive_root / "data" / "manifest.json").is_file():
        raise FileNotFoundError(f"Invalid holodori-archive root (missing data/manifest.json): {archive_root}")

    output_dir.mkdir(parents=True, exist_ok=True)
    archive_meta = build_archive_metadata(archive_root)
    meta_path = output_dir / "holodori_archive_meta.json"
    meta_path.write_text(json.dumps(archive_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    jacket_stats = build_jacket_index(archive_root, output_dir / "holodori_jackets.npz")
    skin_profiles = build_skin_profiles(archive_root, output_dir / "holodori_skin_profiles.json")

    total_bytes = sum(
        p.stat().st_size
        for p in (
            meta_path,
            output_dir / "holodori_jackets.npz",
            output_dir / "holodori_skin_profiles.json",
        )
        if p.is_file()
    )
    summary: dict[str, Any] = {
        "output_dir": str(output_dir),
        "songs": archive_meta["song_count"],
        "jackets": jacket_stats["count"],
        "note_skins": len(skin_profiles["note_skins"]),
        "total_derived_bytes": total_bytes,
    }
    if audit_charts is not None:
        summary["audio_audit"] = audit_charts_against_audio(audit_charts, archive_meta)
    if enrich_chart_zip is not None:
        summary["enriched_zip"] = enrich_chart_library_zip(enrich_chart_zip, archive_meta)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE_ROOT)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--enrich-chart-zip", type=Path, default=None)
    parser.add_argument("--audit-charts", type=Path, default=None)
    args = parser.parse_args()

    result = sync_all(
        archive_root=args.archive_root,
        output_dir=args.output_dir,
        enrich_chart_zip=args.enrich_chart_zip,
        audit_charts=args.audit_charts,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    anomalies = (result.get("audio_audit") or {}).get("anomalies") or []
    return 1 if anomalies else 0


if __name__ == "__main__":
    raise SystemExit(main())
