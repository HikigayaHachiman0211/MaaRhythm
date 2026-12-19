"""Runtime chart converter, local file importer, and online incremental syncer."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import re
import ssl
import tempfile
import time
import zipfile
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from math import ceil, isfinite
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from maarhythm.config.models import GameId
from maarhythm.rhythm.adapters import get_chart_adapter
from maarhythm.rhythm.adapters.base import BeatTempoMap
from maarhythm.rhythm.chart_cache import ChartRepository, parse_local_holodori_chart

SINGLES = {"NormalTapNote", "CriticalTapNote", "NormalTraceFlickNote", "CriticalTraceFlickNote"}
HEADS = {"NormalHeadTapNote", "CriticalHeadTapNote"}
TAILS = {"NormalTailTraceNote", "CriticalTailTraceNote", "NormalTailFlickNote", "CriticalTailFlickNote"}
TICKS = {"NormalTickNote", "CriticalTickNote", "TransientHiddenTickNote"}
SCORING = SINGLES | HEADS | TAILS | TICKS
METADATA = {
    "Initialization",
    "#TIMESCALE_GROUP",
    "#TIMESCALE_CHANGE",
    "#BPM_CHANGE",
    "SkillActivationLine",
    "MeasureLine",
    "SimLine",
    "Connector",
    "AnchorNote",
}
EASE = {1: lambda t: t, 2: lambda t: t * t, 3: lambda t: t * (2 - t)}

MAX_SONOLUS_DOWNLOAD_BYTES = 2 * 1024 * 1024
MAX_SONOLUS_EXPANDED_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_EXPANDED_BYTES = 256 * 1024 * 1024

SONOLUS_LIST_NAME_RE = re.compile(r"^(?:holodori-)?(m\d+)[_-](easy|normal|hard|expert)$", re.IGNORECASE)
CHART_FILE_STEM_RE = re.compile(r"^(?:chart_)?(?:holodori-)?([A-Za-z0-9]+)[_-](easy|normal|hard|expert|special|master)$", re.IGNORECASE)

DEFAULT_HOLODORI_SONOLUS_URL = "https://sonolus.holodori.best"
DEFAULT_BANDORI_BESTDORI_URL = "https://bestdori.com"
_USER_AGENT = "MaaRhythm/0.4.14"

_BANDORI_DIFF_MAP = {
    "0": "easy",
    "1": "normal",
    "2": "hard",
    "3": "expert",
    "4": "special",
}

_NON_CHART_JSON_NAMES = {
    "catalog.json",
    "charts.json",
    "interface.json",
    "manifest.json",
    "musicdifficultychart.json",
    "package.json",
    "config.json",
    "holodori_archive_meta.json",
    "holodori_verified_ap.json",
}


def _require(test: bool, message: str) -> None:
    if not test:
        raise ValueError(message)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def parse_sonolus_localize(value: Any) -> tuple[str, str, list[str]]:
    """Extract (ja_or_primary, en_or_fallback, aliases) from Sonolus ##LOCALIZE JSON or plain string."""
    if not isinstance(value, str):
        return "", "", []
    text = value.strip()
    if not text:
        return "", "", []
    if text.startswith("##LOCALIZE:"):
        raw_json = text[len("##LOCALIZE:") :].strip()
        try:
            mapping = json.loads(raw_json)
        except ValueError:
            return text, text, [text]
        if isinstance(mapping, dict):
            ja = str(mapping.get("ja") or mapping.get("zht") or mapping.get("zhs") or mapping.get("en") or "").strip()
            en = str(mapping.get("en") or mapping.get("ja") or ja).strip()
            aliases: list[str] = []
            for key in ("ja", "en", "zhs", "zht", "ko", "id"):
                val = str(mapping.get(key) or "").strip()
                if val and val not in aliases:
                    aliases.append(val)
            return ja or en, en or ja, aliases
    return text, text, [text]


def convert_sonolus_chart(
    raw: bytes,
    song_id: str,
    difficulty: str,
    expected_combo: int | None = None,
    reference_times: list[int] | None = None,
    *,
    allow_unverified_timeline: bool = False,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Convert gzipped (or raw JSON) Holodori Sonolus chart bytes to MaaRhythm JSON payload."""
    if raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as source:
            expanded = source.read(MAX_SONOLUS_EXPANDED_BYTES + 1)
    else:
        expanded = raw[: MAX_SONOLUS_EXPANDED_BYTES + 1]
    _require(len(expanded) <= MAX_SONOLUS_EXPANDED_BYTES, "Expanded chart exceeds size limit")
    data = json.loads(expanded)
    _require(isinstance(data, dict) and data.get("bgmOffset") == 0, "Unexpected chart audio offset")
    entities = []
    by_name: dict[str, tuple[str, dict[str, Any]]] = {}
    for index, raw_entity in enumerate(data["entities"]):
        kind = raw_entity["archetype"]
        values = {p["name"]: p.get("value", p.get("ref")) for p in raw_entity["data"]}
        name = raw_entity.get("name", f"unnamed-{index}")
        _require(kind in SCORING | METADATA, f"Unsupported archetype {kind}")
        _require(name not in by_name and len(values) == len(raw_entity["data"]), f"Duplicate data for {name}")
        if kind in SCORING | {"AnchorNote"}:
            _require(
                isfinite(values["#BEAT"])
                and values["#BEAT"] >= 0
                and values["#TIMESCALE_GROUP"] == "0"
                and values["direction"] == 0
                and values["connectorEase"] in EASE
                and 0 < values["size"]
                and float(values["size"] * 2).is_integer()
                and abs(values["lane"]) + values["size"] <= 6,
                f"Unsupported note geometry or mechanics for {name}",
            )
        entities.append((kind, name, values))
        by_name[name] = (kind, values)

    changes = sorted((v["#BEAT"], v["#BPM"]) for kind, _, v in entities if kind == "#BPM_CHANGE")
    _require(
        bool(changes)
        and changes[0][0] == 0
        and all(isfinite(beat) and isfinite(bpm) and beat >= 0 and bpm > 0 for beat, bpm in changes),
        "Invalid BPM data",
    )
    _require(len(changes) == len({beat for beat, _ in changes}), "Conflicting BPM values")
    tempo = BeatTempoMap(changes)

    def time_at(values: dict[str, Any]) -> float:
        return tempo.beat_to_ms(values["#BEAT"])

    def geometry_at(values: dict[str, Any]) -> dict[str, Any]:
        return {"lane": values["lane"] + 6 - values["size"], "width": int(values["size"] * 2)}

    paths: dict[str, list[dict[str, Any]]] = defaultdict(list)
    segments: dict[tuple[str, str], dict[str, Any]] = {}
    attached: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    notes: list[dict[str, Any]] = []
    judgments: list[tuple[float, str, str]] = []
    for kind, name, v in entities:
        if kind == "Connector":
            key = (v["head"], v["tail"])
            _require(key not in segments, f"Duplicate connector {key}")
            paths[v["activeHead"]].append(v)
            segments[key] = v
        if kind in SCORING:
            judgments.append((time_at(v), kind, name))
        if kind in SINGLES:
            _require(not v["isAttached"], f"Unsupported attached single note {name}")
            flick = "Flick" in kind
            notes.append(
                {
                    "id": name,
                    "type": "flick" if flick else "tap",
                    "timeMs": time_at(v),
                    **geometry_at(v),
                    **({"flickDirection": "up"} if flick else {}),
                }
            )
        if kind in TICKS and v["isAttached"]:
            attached[(v["attachHead"], v["attachTail"])].append((name, v))

    _require(set(attached) <= set(segments), "Tick attached to a missing connector")
    _require(set(paths) == {name for kind, name, _ in entities if kind in HEADS}, "Missing slide heads")
    anchors: set[str] = set()
    tails: set[str] = set()
    for head, connectors in paths.items():
        connectors.sort(key=lambda c: by_name[c["head"]][1]["#BEAT"])
        tail = connectors[-1]["tail"]
        _require(
            connectors[0]["head"] == head
            and by_name[tail][0] in TAILS
            and tail not in tails
            and all(c["activeTail"] == tail for c in connectors)
            and all(a["tail"] == b["head"] for a, b in zip(connectors, connectors[1:])),
            f"Disconnected or shared slide {head}",
        )
        tails.add(tail)
        first = by_name[head][1]
        path = [{"timeMs": time_at(first), **geometry_at(first)}]
        for connector in connectors:
            start_name, end_name = connector["head"], connector["tail"]
            start = by_name[start_name][1]
            end = by_name[end_name][1]
            start_ms, end_ms = time_at(start), time_at(end)
            _require(end_ms > start_ms, f"Unordered connector {start_name}/{end_name}")
            _require(
                {start["activeHead"], end["activeHead"]} == {head}
                and start["isAttached"] == end["isAttached"] == 0,
                f"Unsupported connector endpoints {start_name}/{end_name}",
            )
            anchors.update((start_name, end_name))
            start_beat, end_beat = start["#BEAT"], end["#BEAT"]
            tick_beats = {v["#BEAT"] for _, v in attached[(start_name, end_name)]}
            _require(all(start_beat <= beat <= end_beat for beat in tick_beats), f"Tick outside {start_name}/{end_name}")
            beats = tick_beats - {start_beat, end_beat}
            beats.update(beat for beat, _ in changes if start_beat < beat < end_beat)
            if start["lane"] != end["lane"] and start["connectorEase"] != 1:
                min_bpm = min(seg.bpm for seg in tempo.segments if seg.beat < end_beat)
                steps = ceil((end_beat - start_beat) * 60_000 / min_bpm / 12)
                _require(steps <= 100_000, f"Slide is too long to sample: {start_name}/{end_name}")
                beats.update(start_beat + (end_beat - start_beat) * step / steps for step in range(1, steps))
            for beat in sorted(beats):
                time_ms = tempo.beat_to_ms(beat)
                ratio = EASE[start["connectorEase"]]((beat - start_beat) / (end_beat - start_beat))
                center = start["lane"] + ratio * (end["lane"] - start["lane"])
                # A width-one sample preserves a fractional center in HolodoriAdapter.
                path.append({"timeMs": time_ms, "lane": center + 5.5, "width": 1})
            path.append({"timeMs": end_ms, **geometry_at(end)})

        flick = {"flickDirection": "up"} if "Flick" in by_name[tail][0] else {}
        centers = [p["lane"] + (p["width"] - 1) * 0.5 for p in path]
        if max(centers) == min(centers):
            notes.append({"id": head, "type": "hold", **path[0], "endMs": path[-1]["timeMs"], **flick})
        else:
            notes.append({"id": head, "type": "slide", "path": path, **flick})

    required_anchors = {
        name for kind, name, v in entities if kind in HEADS | TAILS | TICKS | {"AnchorNote"} and not v["isAttached"]
    }
    _require(anchors == required_anchors, f"Missing slide waypoints {required_anchors - anchors}")
    _require(
        all(v["activeHead"] == segments[key]["activeHead"] for key, points in attached.items() for _, v in points),
        "Attached tick belongs to another slide",
    )
    resolved_combo = expected_combo if expected_combo is not None else len(judgments)
    _require(resolved_combo > 0, "Chart has no scoring judgments")
    _require(len(judgments) == resolved_combo, f"Expected {resolved_combo} judgments, got {len(judgments)}")
    judgments.sort()
    judgment_times = [time_ms for time_ms, _, _ in judgments]
    timeline_verified = reference_times is not None and len(reference_times) == len(judgment_times) and all(
        abs(a - b) <= 1.0 for a, b in zip(judgment_times, reference_times)
    )
    if reference_times is not None and not timeline_verified and not allow_unverified_timeline:
        _require(False, "Reference scoring times differ")

    resolved_url = source_url or f"{DEFAULT_HOLODORI_SONOLUS_URL}/sonolus/levels/holodori-{song_id}-{difficulty}/data?0.6.0"
    payload = {
        "laneCount": 12,
        "expected_combo": resolved_combo,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "source_url": resolved_url,
        "timeline_verified": timeline_verified,
        "notes": sorted(notes, key=lambda note: note.get("timeMs", note.get("path", [{}])[0].get("timeMs"))),
    }
    chart = parse_local_holodori_chart(json.dumps(payload, allow_nan=False).encode(), song_id, difficulty)
    _require(len(chart.notes) == len(notes) and chart.expected_combo == resolved_combo, "Adapter dropped notes")
    return payload


@dataclass
class ChartSyncReport:
    game: str
    mode: str
    imported: int = 0
    updated: int = 0
    skipped_existing: int = 0
    failed: int = 0
    imported_labels: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    target_dir: str = ""
    catalog_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _build_http_ssl_context() -> ssl.SSLContext | None:
    """Use the bundled Mozilla CA file on Android where OpenSSL lacks system certs."""
    if not (os.environ.get("ANDROID_ARGUMENT") or os.path.isdir("/system/etc/security/cacerts")):
        return None
    ca_file = Path(__file__).with_name("cacert.pem")
    if ca_file.is_file():
        return ssl.create_default_context(cafile=str(ca_file))
    ctx = ssl.create_default_context()
    for cert_dir in ("/apex/com.android.conscrypt/cacerts", "/system/etc/security/cacerts"):
        if os.path.isdir(cert_dir):
            try:
                ctx.load_verify_locations(capath=cert_dir)
            except OSError:
                pass
    return ctx


def _http_get_bytes(url: str, *, timeout: float = 15.0, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    req = Request(url, headers={"User-Agent": _USER_AGENT})
    ssl_ctx = _build_http_ssl_context()
    with (urlopen(req, timeout=timeout, context=ssl_ctx) if ssl_ctx is not None else urlopen(req, timeout=timeout)) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Response from {url} exceeds {max_bytes} bytes")
    return data


def _writable_game_dir(repository: ChartRepository, game: GameId) -> Path:
    local_root = getattr(repository, "_local_root", None)
    if local_root is not None:
        return Path(local_root) / game.value
    return Path(repository.root_dir) / game.value


def _existing_chart_paths(repository: ChartRepository, game: GameId) -> dict[tuple[str, str], Path]:
    found: dict[tuple[str, str], Path] = {}
    for folder in reversed(repository.chart_directories(game)):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*_*.json")):
            sid, sep, diff = path.stem.rpartition("_")
            if sep and sid and diff:
                found[(sid.lower(), diff.lower())] = path
    return found


def _default_catalog_fieldnames() -> list[str]:
    return [
        "song_id",
        "title_ja",
        "title_en",
        "aliases",
        "artist",
        "generations",
        "audio_duration_s",
        "easy_level",
        "easy_combo",
        "easy_available",
        "normal_level",
        "normal_combo",
        "normal_available",
        "hard_level",
        "hard_combo",
        "hard_available",
        "expert_level",
        "expert_combo",
        "expert_available",
    ]


def upsert_catalog_entries(
    repository: ChartRepository,
    game: GameId,
    updates: dict[str, dict[str, Any]],
    *,
    target_dir: Path | None = None,
) -> Path:
    """Merge song metadata updates into catalog.csv (preserving existing rows across directories)."""
    dest_dir = target_dir if target_dir is not None else _writable_game_dir(repository, game)
    dest_dir.mkdir(parents=True, exist_ok=True)
    catalog_path = dest_dir / "catalog.csv"

    rows_by_id: dict[str, dict[str, str]] = {}
    fieldnames: list[str] = list(_default_catalog_fieldnames())
    for folder in reversed(repository.chart_directories(game)):
        path = folder / "catalog.csv"
        if not path.is_file():
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            for col in reader.fieldnames or ():
                if col and col not in fieldnames:
                    fieldnames.append(col)
            for row in reader:
                sid = str(row.get("song_id") or "").strip()
                if sid:
                    merged = {k: str(v or "") for k, v in row.items() if k}
                    if sid in rows_by_id:
                        rows_by_id[sid].update({k: v for k, v in merged.items() if v})
                    else:
                        rows_by_id[sid] = merged

    for sid, meta in updates.items():
        cur = rows_by_id.setdefault(sid, {"song_id": sid})
        cur["song_id"] = sid
        for key in ("title_ja", "title_en", "artist"):
            val = str(meta.get(key) or "").strip()
            if val and (not cur.get(key) or meta.get("overwrite_meta")):
                cur[key] = val
        new_aliases = meta.get("aliases") or ()
        if isinstance(new_aliases, str):
            new_aliases = [part.strip() for part in re.split(r"[|｜]", new_aliases) if part.strip()]
        existing_aliases = [part.strip() for part in re.split(r"[|｜]", cur.get("aliases", "")) if part.strip()]
        for alias in (cur.get("title_ja", ""), cur.get("title_en", ""), *new_aliases):
            if alias and alias not in existing_aliases:
                existing_aliases.append(alias)
        if existing_aliases:
            cur["aliases"] = "|".join(existing_aliases)

        for diff, dmeta in (meta.get("difficulties") or {}).items():
            for suffix in ("level", "combo", "available"):
                col = f"{diff}_{suffix}"
                if col not in fieldnames:
                    fieldnames.append(col)
            if dmeta.get("level"):
                cur[f"{diff}_level"] = str(dmeta["level"])
            if dmeta.get("combo"):
                cur[f"{diff}_combo"] = str(dmeta["combo"])
            cur[f"{diff}_available"] = "True"

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for sid in sorted(rows_by_id):
        writer.writerow(rows_by_id[sid])
    _atomic_write_bytes(catalog_path, buf.getvalue().encode("utf-8-sig"))
    return catalog_path


def refresh_desktop_interface_song_picker(charts_root: Path | None = None) -> int:
    """Update LiveSongChoice in runtime interface.json if running from an unpacked desktop bundle."""
    iface_path = Path.cwd() / "interface.json"
    if not iface_path.is_file():
        return 0
    try:
        interface = json.loads(iface_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    opt = interface.get("option", {}).get("LiveSongChoice")
    if not isinstance(opt, dict) or not isinstance(opt.get("cases"), list):
        return 0

    from maarhythm.rhythm.song_catalog import SongCatalog

    repo = ChartRepository(charts_root)
    cases = [c for c in opt["cases"] if isinstance(c, dict) and c.get("name") == "Auto"]
    if not cases:
        return 0
    for game in GameId:
        catalog = SongCatalog.load(repo, game)
        for choice in catalog.choices:
            cases.append(
                {
                    "name": f"{game.value}_{choice.song_id}_{choice.difficulty}",
                    "label": choice.label,
                    "pipeline_override": {
                        "AutoLiveSongSelection": {
                            "attach": {
                                "selected_game": game.value,
                                "selected_song_id": choice.song_id,
                                "selected_difficulty": choice.difficulty,
                            }
                        }
                    },
                }
            )
    if len(cases) == len(opt["cases"]):
        return 0
    opt["cases"] = cases
    _atomic_write_bytes(iface_path, (json.dumps(interface, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return len(cases) - 1


def _sync_holodori_online(
    repository: ChartRepository,
    *,
    base_url: str = DEFAULT_HOLODORI_SONOLUS_URL,
    overwrite: bool = False,
    full_scan: bool = False,
    max_pages: int = 100,
    workers: int = 3,
    timeout: float = 15.0,
    log_cb: Callable[[str, str], None] | None = None,
) -> ChartSyncReport:
    target_dir = _writable_game_dir(repository, GameId.HOLODORI)
    report = ChartSyncReport(
        game=GameId.HOLODORI.value,
        mode="full_online" if full_scan else "auto_online",
        target_dir=str(target_dir),
    )
    existing = _existing_chart_paths(repository, GameId.HOLODORI)
    clean_base = base_url.rstrip("/")

    discovered: list[dict[str, Any]] = []
    catalog_updates: dict[str, dict[str, Any]] = {}
    consecutive_cached_pages = 0
    page = 0
    total_pages = 1
    while page < min(max_pages, total_pages):
        list_url = f"{clean_base}/sonolus/levels/list?page={page}"
        raw_page = _http_get_bytes(list_url, timeout=timeout)
        payload = json.loads(raw_page.decode("utf-8"))
        total_pages = max(1, int(payload.get("pageCount") or 1))
        items = payload.get("items") or []
        if not items:
            break
        page_new_count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            m = SONOLUS_LIST_NAME_RE.fullmatch(str(item.get("name") or "").strip())
            if m is None:
                continue
            song_id, difficulty = m.group(1).lower(), m.group(2).lower()
            title_ja, title_en, aliases = parse_sonolus_localize(item.get("title"))
            artist_ja, artist_en, _ = parse_sonolus_localize(item.get("artists"))
            artist = artist_ja or artist_en
            rating = item.get("rating")
            level_str = str(int(rating)) if isinstance(rating, (int, float)) and rating > 0 else ""

            meta = catalog_updates.setdefault(
                song_id,
                {"title_ja": title_ja, "title_en": title_en, "aliases": aliases, "artist": artist, "difficulties": {}},
            )
            if level_str:
                meta["difficulties"].setdefault(difficulty, {})["level"] = level_str

            already_have = (song_id, difficulty) in existing
            if already_have and not overwrite:
                report.skipped_existing += 1
                continue

            page_new_count += 1
            data_ref = (item.get("data") or {}).get("url") or f"/sonolus/levels/holodori-{song_id}-{difficulty}/data?0.6.0"
            data_url = data_ref if str(data_ref).startswith(("http://", "https://")) else f"{clean_base}{data_ref}"
            discovered.append(
                {
                    "song_id": song_id,
                    "difficulty": difficulty,
                    "title": title_ja or title_en or song_id,
                    "level": level_str,
                    "data_url": data_url,
                    "existed": already_have,
                }
            )
        if not full_scan and page_new_count == 0:
            consecutive_cached_pages += 1
            if consecutive_cached_pages >= 2:
                break
        else:
            consecutive_cached_pages = 0
        page += 1

    if log_cb is not None:
        log_cb(
            "info",
            f"在线扫描 {clean_base} 完成（共扫描 {page} 页），发现 {len(discovered)} 个新增/待更新谱面（已拥有 {report.skipped_existing} 个）。",
        )

    def _fetch_and_convert(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        raw = _http_get_bytes(entry["data_url"], timeout=timeout, max_bytes=MAX_SONOLUS_DOWNLOAD_BYTES)
        converted = convert_sonolus_chart(
            raw,
            entry["song_id"],
            entry["difficulty"],
            expected_combo=None,
            source_url=entry["data_url"],
        )
        return entry, converted

    if discovered:
        target_dir.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
            futures = [pool.submit(_fetch_and_convert, item) for item in discovered]
            for fut in as_completed(futures):
                try:
                    entry, converted = fut.result()
                except (OSError, ValueError, TypeError, KeyError, EOFError, URLError, HTTPError) as exc:
                    report.failed += 1
                    report.errors.append(str(exc))
                    continue
                sid, diff = entry["song_id"], entry["difficulty"]
                out_file = target_dir / f"{sid}_{diff}.json"
                _atomic_write_bytes(
                    out_file, (json.dumps(converted, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
                )
                catalog_updates.setdefault(sid, {"difficulties": {}})["difficulties"].setdefault(diff, {}).update(
                    {"level": entry["level"], "combo": converted["expected_combo"], "available": True}
                )
                if entry["existed"]:
                    report.updated += 1
                else:
                    report.imported += 1
                report.imported_labels.append(f"{diff.upper()} {entry['level']} · {entry['title']} ({sid})")

    if catalog_updates and (discovered or not (target_dir / "catalog.csv").is_file()):
        cat_path = upsert_catalog_entries(repository, GameId.HOLODORI, catalog_updates, target_dir=target_dir)
        report.catalog_path = str(cat_path)
    refresh_desktop_interface_song_picker(None if getattr(repository, "_local_root", None) is not None else repository.root_dir)
    return report


def _sync_bandori_online(
    repository: ChartRepository,
    *,
    base_url: str = DEFAULT_BANDORI_BESTDORI_URL,
    overwrite: bool = False,
    full_scan: bool = False,
    max_songs: int = 30,
    timeout: float = 15.0,
    log_cb: Callable[[str, str], None] | None = None,
) -> ChartSyncReport:
    target_dir = _writable_game_dir(repository, GameId.BANDORI)
    report = ChartSyncReport(
        game=GameId.BANDORI.value,
        mode="full_online" if full_scan else "auto_online",
        target_dir=str(target_dir),
    )
    clean_base = base_url.rstrip("/")
    songs_raw = _http_get_bytes(f"{clean_base}/api/songs/all.5.json", timeout=timeout)
    songs_meta = json.loads(songs_raw.decode("utf-8"))
    if not isinstance(songs_meta, dict):
        raise ValueError("Bestdori songs index returned unexpected JSON")

    existing = _existing_chart_paths(repository, GameId.BANDORI)
    adapter = get_chart_adapter(GameId.BANDORI)
    sorted_ids = sorted(
        (sid for sid in songs_meta if sid.isdigit()),
        key=lambda s: int(s),
        reverse=True,
    )
    if not full_scan and max_songs > 0:
        sorted_ids = sorted_ids[:max_songs]

    catalog_updates: dict[str, dict[str, Any]] = {}
    for sid in sorted_ids:
        smeta = songs_meta[sid]
        titles = smeta.get("musicTitle") or []
        title_ja = str(titles[0] or titles[3] or f"Song {sid}").strip() if isinstance(titles, list) and titles else str(sid)
        title_en = str((titles[1] if len(titles) > 1 else "") or title_ja).strip() if isinstance(titles, list) else title_ja
        diff_dict = smeta.get("difficulty") or {}
        if not isinstance(diff_dict, dict):
            continue
        meta_entry = catalog_updates.setdefault(
            sid,
            {"title_ja": title_ja, "title_en": title_en, "aliases": [t for t in titles if isinstance(t, str) and t.strip()], "difficulties": {}},
        )
        for d_key, d_info in diff_dict.items():
            diff_name = _BANDORI_DIFF_MAP.get(str(d_key))
            if diff_name is None:
                continue
            level = str(d_info.get("playLevel", "")) if isinstance(d_info, dict) else ""
            if (sid, diff_name) in existing and not overwrite:
                report.skipped_existing += 1
                continue
            chart_url = f"{clean_base}/api/charts/{sid}/{diff_name}.json"
            try:
                raw_chart = _http_get_bytes(chart_url, timeout=timeout, max_bytes=4 * 1024 * 1024)
                parsed_json = json.loads(raw_chart.decode("utf-8"))
                norm = adapter.parse(parsed_json, song_id=sid, difficulty=diff_name)
                _require(bool(norm.notes), "Empty Bandori chart")
                out_file = target_dir / f"{sid}_{diff_name}.json"
                _atomic_write_bytes(out_file, raw_chart)
                meta_entry["difficulties"][diff_name] = {"level": level, "combo": len(norm.notes), "available": True}
                if (sid, diff_name) in existing:
                    report.updated += 1
                else:
                    report.imported += 1
                report.imported_labels.append(f"{diff_name.upper()} {level} · {title_ja} ({sid})")
            except (OSError, ValueError, TypeError, HTTPError, URLError) as exc:
                report.failed += 1
                report.errors.append(f"{sid}_{diff_name}: {exc}")

    if catalog_updates:
        cat_path = upsert_catalog_entries(repository, GameId.BANDORI, catalog_updates, target_dir=target_dir)
        report.catalog_path = str(cat_path)
    if log_cb is not None:
        log_cb("info", f"Bandori 在线同步完成：新增 {report.imported}，跳过已有 {report.skipped_existing}。")
    return report


def sync_charts_online(
    game: GameId,
    repository: ChartRepository | None = None,
    *,
    source_url: str = "",
    overwrite: bool = False,
    full_scan: bool = False,
    timeout: float = 15.0,
    log_cb: Callable[[str, str], None] | None = None,
) -> ChartSyncReport:
    """Incrementally sync and convert latest published charts for a supported game."""
    repo = repository if repository is not None else ChartRepository()
    if game == GameId.HOLODORI:
        return _sync_holodori_online(
            repo,
            base_url=source_url.strip() or DEFAULT_HOLODORI_SONOLUS_URL,
            overwrite=overwrite,
            full_scan=full_scan,
            timeout=timeout,
            log_cb=log_cb,
        )
    if game == GameId.BANDORI:
        return _sync_bandori_online(
            repo,
            base_url=source_url.strip() or DEFAULT_BANDORI_BESTDORI_URL,
            overwrite=overwrite,
            full_scan=full_scan,
            timeout=timeout,
            log_cb=log_cb,
        )
    raise ValueError(f"游戏 {game.value} 暂无在线自动谱面源，请使用「手动导入本地谱面」模式选择本地 JSON/压缩包。")


def ensure_chart_available_online(
    game: GameId,
    song_id: str,
    difficulty: str,
    repository: ChartRepository,
    *,
    source_url: str = "",
    timeout: float = 8.0,
) -> Path | None:
    """Best-effort single-chart fetch & conversion when an uncached new song is played."""
    diff = difficulty.strip().lower()
    target_dir = _writable_game_dir(repository, game)
    out_file = target_dir / f"{song_id}_{diff}.json"

    if game == GameId.HOLODORI and re.fullmatch(r"m\d+", song_id, re.IGNORECASE) and diff in {"easy", "normal", "hard", "expert"}:
        clean_base = (source_url.strip() or DEFAULT_HOLODORI_SONOLUS_URL).rstrip("/")
        data_url = f"{clean_base}/sonolus/levels/holodori-{song_id.lower()}-{diff}/data?0.6.0"
        raw = _http_get_bytes(data_url, timeout=timeout, max_bytes=MAX_SONOLUS_DOWNLOAD_BYTES)
        converted = convert_sonolus_chart(raw, song_id.lower(), diff, expected_combo=None, source_url=data_url)
        _atomic_write_bytes(out_file, (json.dumps(converted, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8"))

        meta_entry: dict[str, Any] = {"difficulties": {diff: {"combo": converted["expected_combo"], "available": True}}}
        try:
            detail_raw = _http_get_bytes(f"{clean_base}/sonolus/levels/holodori-{song_id.lower()}-{diff}", timeout=timeout)
            detail = json.loads(detail_raw.decode("utf-8"))
            item = detail.get("item", detail) if isinstance(detail, dict) else {}
            if isinstance(item, dict):
                t_ja, t_en, aliases = parse_sonolus_localize(item.get("title"))
                a_ja, a_en, _ = parse_sonolus_localize(item.get("artists"))
                rating = item.get("rating")
                if t_ja or t_en:
                    meta_entry.update({"title_ja": t_ja, "title_en": t_en, "aliases": aliases, "artist": a_ja or a_en})
                if isinstance(rating, (int, float)) and rating > 0:
                    meta_entry["difficulties"][diff]["level"] = str(int(rating))
        except Exception:
            pass
        upsert_catalog_entries(repository, game, {song_id.lower(): meta_entry}, target_dir=target_dir)
        return out_file

    if game == GameId.BANDORI and song_id.isdigit() and diff in _BANDORI_DIFF_MAP.values():
        clean_base = (source_url.strip() or DEFAULT_BANDORI_BESTDORI_URL).rstrip("/")
        raw = _http_get_bytes(f"{clean_base}/api/charts/{song_id}/{diff}.json", timeout=timeout)
        norm = get_chart_adapter(GameId.BANDORI).parse(json.loads(raw.decode("utf-8")), song_id=song_id, difficulty=diff)
        _require(bool(norm.notes), "Empty Bandori chart")
        _atomic_write_bytes(out_file, raw)
        return out_file

    return None


def _normalize_manual_json_chart(raw: bytes, game: GameId, song_id: str, difficulty: str) -> bytes:
    """Validate and enrich a raw JSON chart into canonical MaaRhythm storage format."""
    if raw.startswith(b"\x1f\x8b"):
        converted = convert_sonolus_chart(raw, song_id, difficulty, expected_combo=None)
        return (json.dumps(converted, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")

    payload = json.loads(raw.decode("utf-8-sig"))
    if isinstance(payload, dict) and isinstance(payload.get("entities"), list) and "bgmOffset" in payload:
        converted = convert_sonolus_chart(raw, song_id, difficulty, expected_combo=None)
        return (json.dumps(converted, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")

    if game == GameId.HOLODORI:
        _require(isinstance(payload, dict) and isinstance(payload.get("notes"), list), "Expected Holodori chart object with notes")
        enriched = dict(payload)
        enriched.setdefault("source_sha256", hashlib.sha256(raw).hexdigest())
        if enriched.get("expected_combo") is None:
            norm = get_chart_adapter(GameId.HOLODORI).parse(enriched, song_id=song_id, difficulty=difficulty)
            enriched["expected_combo"] = norm.expected_combo or len(norm.notes)
        raw_out = (json.dumps(enriched, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        parse_local_holodori_chart(raw_out, song_id, difficulty)
        return raw_out

    norm = get_chart_adapter(game).parse(payload, song_id=song_id, difficulty=difficulty)
    _require(bool(norm.notes), "Chart has no playable notes")
    return raw


def _import_single_raw_entry(
    raw: bytes,
    filename: str,
    game: GameId,
    target_dir: Path,
    existing: dict[tuple[str, str], Path],
    overwrite: bool,
    catalog_updates: dict[str, dict[str, Any]],
) -> tuple[str, str, str]:
    """Process one (.sonolus | .json | .sus) file buffer. Returns (status, song_id, difficulty)."""
    p = Path(filename)
    suffix = p.suffix.lower()
    if suffix == ".json" and p.name.lower() in _NON_CHART_JSON_NAMES:
        return "ignored", "", ""
    match = CHART_FILE_STEM_RE.fullmatch(p.stem)
    if match is None:
        raise ValueError(f"无法从文件名识别曲目 ID 与难度：{p.name}（应如 m0411-expert.sonolus 或 m0411_expert.json）")
    song_id, difficulty = match.group(1).lower(), match.group(2).lower()
    existed = (song_id, difficulty) in existing or (target_dir / f"{song_id}_{difficulty}.json").is_file()
    if existed and not overwrite:
        return "skipped", song_id, difficulty

    if suffix == ".sonolus":
        _require(game == GameId.HOLODORI, ".sonolus 仅支持 hololive Dreams 谱面转换")
        converted = convert_sonolus_chart(raw, song_id, difficulty, expected_combo=None)
        out_bytes = (json.dumps(converted, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        combo = converted["expected_combo"]
    elif suffix == ".json":
        out_bytes = _normalize_manual_json_chart(raw, game, song_id, difficulty)
        norm = get_chart_adapter(game).parse(json.loads(out_bytes.decode("utf-8")), song_id=song_id, difficulty=difficulty)
        combo = norm.expected_combo or len(norm.notes)
    elif suffix == ".sus":
        _require(game == GameId.HOLODORI, ".sus 仅支持 hololive Dreams 谱面转换")
        try:
            from tools.import_holodori_chart import _make_payload as convert_sus_payload  # type: ignore
        except Exception as exc:
            raise ValueError("当前环境未安装可选 SUS 依赖（rg_converters），请改用 .sonolus / .json / .zip 导入。") from exc
        converted = convert_sus_payload(raw, song_id, expected_combo=None)
        out_bytes = (json.dumps(converted, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        combo = converted["expected_combo"]
    else:
        return "ignored", "", ""

    out_file = target_dir / f"{song_id}_{difficulty}.json"
    _atomic_write_bytes(out_file, out_bytes)
    catalog_updates.setdefault(song_id, {"difficulties": {}})["difficulties"][difficulty] = {
        "combo": combo,
        "available": True,
    }
    return ("updated" if existed else "imported"), song_id, difficulty


def import_manual_charts(
    source_path: Path | str,
    game: GameId,
    repository: ChartRepository | None = None,
    *,
    overwrite: bool = False,
) -> ChartSyncReport:
    """Import and convert user-supplied (.sonolus / .json / .sus / .zip / folder) charts locally."""
    src = Path(str(source_path).strip().strip('"'))
    if not str(src) or not src.exists():
        raise FileNotFoundError(f"找不到指定的手动导入路径：{source_path}")

    repo = repository if repository is not None else ChartRepository()
    target_dir = _writable_game_dir(repo, game)
    existing = _existing_chart_paths(repo, game)
    report = ChartSyncReport(game=game.value, mode="manual_local", target_dir=str(target_dir))
    catalog_updates: dict[str, dict[str, Any]] = {}
    csv_extras: list[str] = []

    def _consume(raw: bytes, fname: str) -> None:
        low = Path(fname).name.lower()
        if low == "catalog.csv":
            csv_extras.append(raw.decode("utf-8-sig", errors="replace"))
            return
        try:
            status, sid, diff = _import_single_raw_entry(
                raw, fname, game, target_dir, existing, overwrite, catalog_updates
            )
            if status == "imported":
                report.imported += 1
                report.imported_labels.append(f"{diff.upper()} · {sid}")
            elif status == "updated":
                report.updated += 1
                report.imported_labels.append(f"{diff.upper()} · {sid}")
            elif status == "skipped":
                report.skipped_existing += 1
        except (OSError, ValueError, TypeError, KeyError, EOFError) as exc:
            report.failed += 1
            report.errors.append(f"{Path(fname).name}: {exc}")

    if src.is_dir():
        for fpath in sorted(src.rglob("*")):
            if not fpath.is_file():
                continue
            if fpath.suffix.lower() in (".sonolus", ".json", ".sus") or fpath.name.lower() == "catalog.csv":
                _consume(fpath.read_bytes(), fpath.name)
    elif src.suffix.lower() == ".zip":
        total_bytes = 0
        with zipfile.ZipFile(src, "r") as zf:
            for info in zf.infolist():
                if info.is_dir() or info.filename.startswith("__MACOSX/"):
                    continue
                if Path(info.filename).is_absolute() or ".." in Path(info.filename).parts:
                    raise ValueError(f"Unsafe ZIP entry: {info.filename}")
                raw = zf.read(info)
                total_bytes += len(raw)
                if total_bytes > MAX_ARCHIVE_EXPANDED_BYTES:
                    raise ValueError("Expanded archive exceeds 256 MiB limit")
                if Path(info.filename).suffix.lower() in (".sonolus", ".json", ".sus") or Path(info.filename).name.lower() == "catalog.csv":
                    _consume(raw, info.filename)
    else:
        _consume(src.read_bytes(), src.name)

    for csv_text in csv_extras:
        for row in csv.DictReader(io.StringIO(csv_text)):
            sid = str(row.get("song_id") or "").strip().lower()
            if not sid:
                continue
            entry = catalog_updates.setdefault(sid, {"difficulties": {}})
            for k in ("title_ja", "title_en", "artist", "aliases"):
                if row.get(k):
                    entry[k] = row[k]
            for d in ("easy", "normal", "hard", "expert"):
                if row.get(f"{d}_level"):
                    entry["difficulties"].setdefault(d, {})["level"] = row[f"{d}_level"]

    if catalog_updates:
        cat_path = upsert_catalog_entries(repo, game, catalog_updates, target_dir=target_dir)
        report.catalog_path = str(cat_path)
    refresh_desktop_interface_song_picker(None if getattr(repo, "_local_root", None) is not None else repo.root_dir)
    return report
