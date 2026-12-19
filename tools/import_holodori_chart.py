"""Import local Holodori SUS charts into MaaRhythm's millisecond JSON format."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rg_converters.core.score import Score
    from rg_converters.core.single import Single
    from rg_converters.core.slide import Slide, SlideEndPoint, SlideRelayPoint, SlideStartPoint

    NotePoint = Single | SlideStartPoint | SlideRelayPoint | SlideEndPoint


LANE_COUNT = 12
OFFICIAL_CHART_STEM = re.compile(r"(?:chart_)?(m[0-9]+)_(easy|normal|hard|expert)", re.IGNORECASE)
BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
GRID_TOKEN = re.compile(r"0x[0-9a-zA-Z]{2}|(?!0x)[0-9a-zA-Z]{2}")
NOTE_CHANNEL = re.compile(r"(?:[15][2-9a-d]|[2-4][2-9a-d][0-9a-zA-Z]|6[2-9a-d][0-9a-zA-Z][0-9a-fA-F]{4})")
NOTE_KINDS = {"1": "12346789", "2": "12345", "3": "12345", "4": "12345", "5": "12346789", "6": "12347"}
METADATA_NODE_TYPES = {
    "bpm", "timeScaleGroup", "guide", "holodoriSkill", "holodoriChargeStart",
    "holodoriChargeEnd", "holodoriFeverStart", "holodoriFeverEnd",
}


def _validate_source(source: str) -> tuple[int, int]:
    """Check tokens the upstream parser may drop or replace with defaults."""
    bpm_ids: set[str] = set()
    bpm_references: set[str] = set()
    long_starts = long_ends = 0
    for line_number, line in enumerate(source.splitlines(), 1):
        if line.startswith("#MEASUREBS"):
            raise ValueError(f"Unsupported measure offset on line {line_number}")
        if not re.match(r"^#(?:\d{3}|BPM[0-9a-zA-Z]{2}:)", line):
            continue
        header, separator, body = line[1:].partition(":")
        body = body.strip()
        if not separator or not body:
            raise ValueError(f"Missing chart data on line {line_number}")
        if header.startswith("BPM") or header[3:] == "02":
            value = float(body)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"Expected a positive finite timing value on line {line_number}")
            if header.startswith("BPM"):
                bpm_id = header[3:]
                if bpm_id in bpm_ids:
                    raise ValueError(f"Duplicate BPM definition on line {line_number}")
                bpm_ids.add(bpm_id)
            continue

        channel = header[3:]
        is_metadata = channel in {"08", "0A", "0B", "0C", "0D"}
        if not is_metadata and not NOTE_CHANNEL.fullmatch(channel):
            raise ValueError(f"Unsupported chart channel #{header} on line {line_number}")
        position = 0
        while position < len(body):
            match = GRID_TOKEN.match(body, position)
            if match is None:
                raise ValueError(f"Malformed chart grid on line {line_number}")
            cell = match[0]
            position = match.end()
            if cell == "00" or cell.startswith("0x"):
                continue
            if is_metadata:
                if channel == "08":
                    bpm_references.add(cell)
                continue

            family = channel[0]
            lane = BASE62.index(channel[1]) - 2
            width = BASE62.index(cell[1])
            if cell[0] not in NOTE_KINDS[family] or not 1 <= width <= LANE_COUNT - lane:
                raise ValueError(f"Invalid note token {cell} on line {line_number}")
            if family in "234":
                if cell[0] == "4":
                    raise ValueError(f"Unsupported Bézier slide control on line {line_number}")
                long_starts += cell[0] == "1"
                long_ends += cell[0] == "2"

    undefined = bpm_references - bpm_ids
    if undefined:
        raise ValueError(f"Chart references an undefined BPM ID ({', '.join(sorted(undefined))})")
    if not bpm_references:
        raise ValueError("Chart must declare its starting BPM in a #mmm08 grid")
    return long_starts, long_ends


def _lane_geometry(point: NotePoint) -> tuple[float, int]:
    width = float(point.size) * 2
    left_lane = float(point.lane) + 6.0 - float(point.size)
    if not width.is_integer() or not (1 <= width <= LANE_COUNT and 0 <= left_lane <= LANE_COUNT - width):
        raise ValueError("Note width or lane lies outside the 12-sub-lane chart")
    return left_lane, int(width)


def _time_ms(score: Score, beat: float) -> float:
    if not math.isfinite(beat) or beat < 0:
        raise ValueError("Chart contains an invalid beat")
    # The converter normalizes WAVEOFFSET to the offset of chart time from audio time.
    time_ms = 1000.0 * (score.time_at_beat(beat) + float(score.metadata.waveoffset))
    if not math.isfinite(time_ms) or time_ms < 0:
        raise ValueError("Note time lies before audio time zero or is non-finite")
    return time_ms


def _flick_direction(value: str | None) -> dict[str, str]:
    if value is None:
        return {}
    if value not in {"up", "down", "left", "right"}:
        raise ValueError(f"Unsupported flick direction {value!r}")
    return {"flickDirection": value}


def _slide_row(score: Score, slide: Slide, bpm_beats: list[float]) -> dict:
    points = slide.connections
    if slide.fake or len(points) < 2 or points[0].type != "start" or points[-1].type != "end":
        raise ValueError("Unsupported slide or missing start/end")
    if points[0].judgeType != "normal" or points[-1].judgeType != "trace":
        raise ValueError("Unsupported slide start or end judgment")
    if any(p.type != "tick" or p.fake for p in points[1:-1]):
        raise ValueError("Unsupported off-path or fake slide relay")
    if any(p.ease != "linear" for p in points[:-1]):
        raise ValueError("Unsupported slide easing")
    if any(right.beat <= left.beat for left, right in zip(points, points[1:])):
        raise ValueError("Slide waypoints must have strictly increasing beats")

    path = []
    for index, point in enumerate(points):
        left_lane, width = _lane_geometry(point)
        path.append({"timeMs": _time_ms(score, point.beat), "lane": left_lane, "width": width})
        if index + 1 == len(points):
            break
        next_point = points[index + 1]
        if point.lane != next_point.lane:
            # The player interpolates by milliseconds, so split a beat-linear path at BPM changes.
            for beat in bpm_beats:
                if point.beat < beat < next_point.beat:
                    fraction = (beat - point.beat) / (next_point.beat - point.beat)
                    center = point.lane + fraction * (next_point.lane - point.lane)
                    path.append({"timeMs": _time_ms(score, beat), "lane": center + 5.5, "width": 1})

    flick = _flick_direction(points[-1].direction)
    if all(point.lane == points[0].lane and point.size == points[0].size for point in points):
        return {"type": "hold", **path[0], "endMs": path[-1]["timeMs"], **flick}
    return {"type": "slide", "path": path, **flick}


def _make_payload(raw: bytes, song_id: str, expected_combo: int | None) -> dict:
    try:
        from rg_converters.format import holodori_sus
    except ImportError as exc:
        raise ValueError("Install the optional parser with python -m pip install -r requirements-chart-import.txt") from exc

    source = "\n".join(line.strip() for line in raw.decode("utf-8-sig").splitlines())
    raw_starts, raw_ends = _validate_source(source)
    score = holodori_sus.loads(source)
    if score.metadata.title and score.metadata.title != song_id:
        raise ValueError(f"Source song ID {score.metadata.title!r} differs from {song_id!r}")
    if score.format_metadata.get("bezier_count", 0):
        raise ValueError("Unsupported Bézier slide control")
    bpm_beats = sorted(float(note.beat) for note in score.notes if note.type == "bpm")
    if not bpm_beats or bpm_beats[0] != 0 or len(bpm_beats) != len(set(bpm_beats)):
        raise ValueError("BPM events must start at beat zero and have distinct beats")

    rows = []
    slide_count = 0
    for note in score.notes:
        if note.type in METADATA_NODE_TYPES:
            continue
        if note.type == "slide":
            rows.append(_slide_row(score, note, bpm_beats))
            slide_count += 1
            continue
        if note.type != "single" or note.fake or (note.trace and not note.direction):
            raise ValueError(f"Unsupported note type or judgment ({note.type})")
        left_lane, width = _lane_geometry(note)
        rows.append({
            "type": "flick" if note.direction else "tap",
            "timeMs": _time_ms(score, note.beat),
            "lane": left_lane,
            "width": width,
            **_flick_direction(note.direction),
        })

    if raw_starts != slide_count or raw_ends != slide_count:
        raise ValueError("Raw long-note starts and ends did not resolve to complete slides")
    parsed_combo = score.combo_count
    if expected_combo is not None and parsed_combo != expected_combo:
        raise ValueError(f"Combo mismatch (expected {expected_combo}, parsed {parsed_combo})")
    if parsed_combo <= 0:
        raise ValueError("Chart has no scoring notes")
    return {
        "laneCount": LANE_COUNT,
        "expected_combo": parsed_combo,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "notes": rows,
    }


def _import_chart(source: Path, output: Path, song_id: str, expected_combo: int | None) -> None:
    if source.resolve() == output.resolve():
        raise ValueError("Source and output must be different files")
    payload = _make_payload(source.read_bytes(), song_id, expected_combo)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as temp:
            temporary_path = Path(temp.name)
            json.dump(payload, temp, indent=2, allow_nan=False)
            temp.write("\n")
        temporary_path.replace(output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _import_directory(source: Path, output_dir: Path) -> int:
    candidates: dict[tuple[str, str], list[Path]] = defaultdict(list)
    failed = 0
    for path in sorted(source.rglob("*")):
        if path.suffix.lower() != ".sus" or not path.is_file():
            continue
        match = OFFICIAL_CHART_STEM.fullmatch(path.stem)
        if match is None:
            print(
                f"{path}: expected chart_m0303_expert.sus or m0303_expert.sus "
                "(easy, normal, hard, expert)",
                file=sys.stderr,
            )
            failed += 1
            continue
        song_id, difficulty = match.groups()
        candidates[song_id.lower(), difficulty.lower()].append(path)

    imported = 0
    for (song_id, difficulty), paths in candidates.items():
        output = output_dir / f"{song_id}_{difficulty}.json"
        if len(paths) > 1:
            print(f"Duplicate sources for {output.name}: {', '.join(str(path) for path in paths)}", file=sys.stderr)
            failed += len(paths)
            continue
        path = paths[0]
        try:
            _import_chart(path, output, song_id, expected_combo=None)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            failed += 1
            continue
        print(output)
        imported += 1

    if not candidates and not failed:
        print(f"{source}: no SUS files found", file=sys.stderr)
        return 1
    print(f"{imported} imported, {failed} failed (combo totals calculated from SUS)")
    return int(failed != 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="One SUS file, or a directory of chart_m0303_expert.sus files")
    parser.add_argument("--song-id", help="Song ID for a single-file import")
    parser.add_argument("--difficulty", help="Difficulty for a single-file import")
    parser.add_argument("--expected-combo", type=int, help="Maximum combo verified independently for a single file")
    parser.add_argument("--charts-dir", required=True, type=Path)
    args = parser.parse_args(argv)

    output_dir = args.charts_dir / "holodori"
    single_file_options = (args.song_id, args.difficulty, args.expected_combo)
    if args.source.is_dir():
        if any(option is not None for option in single_file_options):
            parser.error("--song-id, --difficulty and --expected-combo apply only to single-file imports")
        return _import_directory(args.source, output_dir)
    if any(option is None for option in single_file_options):
        parser.error("a single-file import requires --song-id, --difficulty and --expected-combo")

    try:
        difficulty = args.difficulty.strip().lower()
        for label, value in (("song ID", args.song_id), ("difficulty", difficulty)):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value):
                raise ValueError(f"Invalid {label} {value!r}")
        if args.expected_combo <= 0:
            raise ValueError("Expected combo must be positive")
        output = output_dir / f"{args.song_id}_{difficulty}.json"
        _import_chart(args.source, output, args.song_id, args.expected_combo)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Chart import failed: {exc}", file=sys.stderr)
        return 1

    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
