"""Download chart data listed in a local Holodori master snapshot, with a resumable cache."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from tools.import_holodori_sonolus import MAX_EXPANDED_BYTES, load_master

MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024
BASE_URL = "https://sonolus.holodori.best/sonolus/levels/holodori-{song}-{difficulty}/data?0.6.0"


def validate_download(raw: bytes) -> None:
    if not raw or len(raw) > MAX_DOWNLOAD_BYTES:
        raise ValueError("download is empty or too large")
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        data = stream.read(MAX_EXPANDED_BYTES + 1)
    if len(data) > MAX_EXPANDED_BYTES:
        raise ValueError("expanded chart is too large")
    chart = json.loads(data)
    if not isinstance(chart, dict) or not isinstance(chart.get("entities"), list) or not chart["entities"]:
        raise ValueError("download does not contain chart entities")


def download_one(song: str, difficulty: str, output: Path, *, timeout: float, retries: int) -> tuple[str, str]:
    if not re.fullmatch(r"m[0-9]+", song) or difficulty not in {"easy", "normal", "hard", "expert"}:
        raise ValueError("invalid song or difficulty")
    name = f"{song}-{difficulty}.sonolus"
    target = output / name
    if target.exists():
        try:
            validate_download(target.read_bytes())
            return name, "cached"
        except (OSError, ValueError, EOFError) as exc:
            return name, f"invalid existing file: {exc}"

    request = Request(BASE_URL.format(song=song, difficulty=difficulty), headers={"User-Agent": "MaaRhythm/0.1"})
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                raw = response.read(MAX_DOWNLOAD_BYTES + 1)
            validate_download(raw)
            output.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=output, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(raw)
                os.link(temporary, target)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            return name, "downloaded"
        except HTTPError as exc:
            if exc.code in {403, 404}:
                return name, f"HTTP {exc.code}"
            error = f"HTTP {exc.code}"
        except (OSError, ValueError, EOFError, URLError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(min(2 ** attempt, 4))
    return name, error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2, choices=range(1, 5))
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--retries", type=int, default=1, choices=range(0, 4))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("timeout must be positive")
    charts = sorted(load_master(args.metadata_dir))
    outcomes = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(download_one, *key, args.output, timeout=args.timeout, retries=args.retries)
                   for key in charts]
        for future in as_completed(futures):
            name, status = future.result()
            outcomes[name] = status
            print(f"[{len(outcomes)}/{len(charts)}] {name}: {status}", flush=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(dict(sorted(outcomes.items())), indent=2) + "\n", encoding="utf-8")
    failures = {name: status for name, status in outcomes.items() if status not in {"downloaded", "cached"}}
    print(f"{len(outcomes) - len(failures)} available, {len(failures)} failed", flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
