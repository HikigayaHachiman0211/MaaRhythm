"""Convert locally downloaded Holodori Sonolus charts, checking master combo counts."""

from collections import defaultdict
import argparse
import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
import re
import struct
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from maarhythm.rhythm.chart_syncer import (  # noqa: E402
    MAX_SONOLUS_EXPANDED_BYTES as MAX_EXPANDED_BYTES,
    convert_sonolus_chart,
)

CHART_NAME = re.compile(r"(m\d+)[_-](easy|normal|hard|expert)\.sonolus", re.IGNORECASE)
DIFFICULTIES = {"easy": 1, "normal": 2, "hard": 3, "expert": 4}


def require(test, message):
    if not test:
        raise ValueError(message)


def convert(raw: bytes, song_id: str, difficulty: str, expected_combo: int,
            reference_times: list[int] | None = None, *, allow_unverified_timeline: bool = False) -> dict:
    return convert_sonolus_chart(
        raw,
        song_id,
        difficulty,
        expected_combo=expected_combo,
        reference_times=reference_times,
        allow_unverified_timeline=allow_unverified_timeline,
    )


def load_master(metadata_dir: Path) -> dict[tuple[str, str], int]:
    rows = json.loads((metadata_dir / "MusicDifficultyChart.json").read_text(encoding="utf-8"))
    combos = {}
    for row in rows:
        difficulty = next((name for name, number in DIFFICULTIES.items() if number == row["difficulty_type"]), None)
        if difficulty is None:
            continue
        key = (row["music_id"].lower(), difficulty)
        combo = row["data"]["fullComboNoteCount"]
        require(key not in combos and isinstance(combo, int) and not isinstance(combo, bool) and combo > 0,
                f"Invalid master combo for {key}")
        combos[key] = combo
    return combos


@lru_cache(maxsize=2)
def _reference_data(reference_dir: Path) -> tuple[dict, bytes]:
    index = json.loads((reference_dir / "charts.json").read_text(encoding="utf-8"))["index"]
    return index, (reference_dir / "charts.bin").read_bytes()


def reference_timeline(reference_dir: Path | None, key: tuple[str, str]) -> list[int] | None:
    if reference_dir is None:
        return None
    index, blob = _reference_data(reference_dir)
    entry = index.get(f"{key[0]}:{DIFFICULTIES[key[1]]}")
    if entry is None:
        return None
    offset, count = entry[:2]
    require(type(offset) is int and type(count) is int and offset >= 0 and count > 0 and offset + count * 4 <= len(blob),
            f"Invalid reference timeline for {key}")
    result = []
    now_ms = 0
    for delta, _ in struct.iter_unpack("<HH", blob[offset:offset + count * 4]):
        now_ms += delta
        result.append(now_ms)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Directory containing m0001-expert.sonolus files")
    parser.add_argument("--metadata-dir", type=Path, required=True, help="Directory containing MusicDifficultyChart.json")
    parser.add_argument("--reference-dir", type=Path, help="Directory containing independent charts.json and charts.bin")
    parser.add_argument(
        "--allow-unverified-timeline",
        action="store_true",
        help="Keep charts whose judgment total matches master metadata even if the independent timeline differs.",
    )
    parser.add_argument("--charts-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    master = load_master(args.metadata_dir)
    files = sorted(args.source.glob("*.sonolus"))
    if not files:
        print("No Sonolus charts found", file=sys.stderr)
        return 1
    output_dir = args.charts_dir / "holodori"
    imported = cached = failed = 0
    for source in files:
        match = CHART_NAME.fullmatch(source.name)
        if not match:
            print(f"{source.name}: unsupported filename", file=sys.stderr)
            failed += 1
            continue
        key = tuple(part.lower() for part in match.groups())
        try:
            require(key in master, f"No master combo for {key}")
            payload = convert(
                source.read_bytes(), *key, master[key], reference_timeline(args.reference_dir, key),
                allow_unverified_timeline=args.allow_unverified_timeline,
            )
            output_dir.mkdir(parents=True, exist_ok=True)
            target = output_dir / f"{key[0]}_{key[1]}.json"
            if target.exists():
                if json.loads(target.read_text(encoding="utf-8")) != payload:
                    raise ValueError(f"Refusing to overwrite different chart {target}")
                cached += 1
                print(f"{target} already verified")
                continue
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output_dir, delete=False) as temp:
                    temporary = Path(temp.name)
                    json.dump(payload, temp, ensure_ascii=False, indent=2, allow_nan=False)
                    temp.write("\n")
                os.link(temporary, target)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            imported += 1
            print(f"{target} timeline={'verified' if payload['timeline_verified'] else 'unverified'}")
        except (OSError, ValueError, KeyError, TypeError, EOFError) as exc:
            failed += 1
            print(f"{source.name}: {exc}", file=sys.stderr)
    print(f"{imported} imported, {cached} already verified, {failed} failed")
    return int(failed != 0)


if __name__ == "__main__":
    raise SystemExit(main())
