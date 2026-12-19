"""Local JSON chart repository and caching helper (Android + Desktop aware)."""

from __future__ import annotations

import json
import os
from math import isfinite
from pathlib import Path

from maarhythm.config.models import GameId
from maarhythm.rhythm.adapters import get_chart_adapter
from maarhythm.rhythm.ir import NormalizedChart


class ChartNotFoundError(FileNotFoundError):
    """Raised when a chart file does not exist in the local chart repository."""


class ChartParseError(ValueError):
    """Raised when a chart file is invalid JSON or fails schema adaptation."""


def parse_local_holodori_chart(raw: bytes, song_id: str, difficulty: str) -> NormalizedChart:
    """Load a private Holodori chart with its required source metadata."""
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("notes"), list):
        raise ValueError("Expected a chart object with a notes list")
    chart = get_chart_adapter(GameId.HOLODORI).parse(payload, song_id=song_id, difficulty=difficulty)
    if chart.expected_combo is None:
        raise ValueError("expected_combo is required for a local Holodori chart")
    if chart.source_sha256 is None:
        raise ValueError("source_sha256 is required for a local Holodori chart")
    if not chart.notes:
        raise ValueError("Local Holodori chart has no playable notes")
    if len(chart.notes) != len(payload["notes"]):
        raise ValueError("Local Holodori chart contains unrecognized notes")
    if any(
        not isfinite(time_ms)
        for note in chart.notes
        for time_ms in (note.start_ms, note.end_ms, *(point.time_ms for point in note.waypoints))
    ):
        raise ValueError("Local Holodori chart contains non-finite note timing")
    return chart


def resolve_default_charts_dir() -> Path:
    """Resolve charts directory across MFAAvalonia data/charts, staged bundle, and dev repo."""
    cwd = Path.cwd()
    repo_root = Path(__file__).resolve().parents[3]
    for candidate in (
        cwd / "data" / "charts",
        cwd / "charts",
        repo_root / "data" / "charts",
        repo_root / "charts",
        repo_root / "assets" / "charts",
    ):
        if candidate.is_dir():
            return candidate
    return repo_root / "assets" / "charts"


class ChartRepository:
    """Loads and adapts cached chart JSON files from charts/<game>/ or assets/charts/<game>/."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = root_dir if root_dir is not None else resolve_default_charts_dir()
        if root_dir is None:
            cfg_env = os.environ.get("MAARHYTHM_CONFIG_DIR", "").strip()
            self._local_root = (Path(cfg_env) / "local_charts") if cfg_env else (Path.cwd() / "config" / "local_charts")
        else:
            self._local_root = None

    def resolve_path(self, game: GameId, song_id: str, difficulty: str) -> Path:
        """Resolve a chart path, preferring an existing private Holodori chart."""
        return self._resolve_chart(game, song_id, difficulty)[0]

    def chart_directories(self, game: GameId) -> list[Path]:
        """Catalog locations in the same priority order as chart resolution."""
        folders = [self.root_dir / game.value]
        if self._local_root is not None:
            folders.insert(0, self._local_root / game.value)
        return folders

    def _resolve_chart(self, game: GameId, song_id: str, difficulty: str) -> tuple[Path, bool]:
        safe_diff = difficulty.strip().lower()
        relative = Path(game.value) / f"{song_id}_{safe_diff}.json"
        if self._local_root is not None:
            local_path = self._local_root / relative
            try:
                local_path.stat()
            except FileNotFoundError:
                pass
            else:
                return local_path, (game == GameId.HOLODORI)
        return self.root_dir / relative, False

    def load_chart(self, game: GameId, song_id: str, difficulty: str) -> NormalizedChart:
        """Read JSON chart from disk and parse via the game-specific adapter."""
        path, private = self._resolve_chart(game, song_id, difficulty)
        try:
            if private:
                return parse_local_holodori_chart(path.read_bytes(), song_id, difficulty)
            raw = json.loads(path.read_text(encoding="utf-8"))
            adapter = get_chart_adapter(game)
            return adapter.parse(raw, song_id=song_id, difficulty=difficulty)
        except FileNotFoundError as exc:
            raise ChartNotFoundError(f"Chart file not found: {path}") from exc
        except Exception as exc:
            raise ChartParseError(f"Failed to parse chart {path}: {exc}") from exc
