"""Schema, cross-reference, and bundled sample chart tests."""

import json
from pathlib import Path

from maarhythm.config.models import GameId
from maarhythm.rhythm.chart_cache import ChartRepository
from tools.validate_assets import ASSETS_DIR, validate_all


def test_assets_validate_cleanly() -> None:
    errors = validate_all()
    assert errors == [], f"Validation errors: {errors}"


def test_interface_contains_all_six_game_locale_resources() -> None:
    iface = json.loads((ASSETS_DIR / "interface.json").read_text(encoding="utf-8"))
    resource_names = {r["name"] for r in iface["resource"]}
    assert resource_names == {
        "bandori_cn",
        "bandori_jp",
        "ournotes_cn",
        "ournotes_jp",
        "holodori_cn",
        "holodori_jp",
    }


def test_bundled_demo_charts_parse_for_all_games() -> None:
    repo = ChartRepository(ASSETS_DIR / "charts")
    for game in GameId:
        chart = repo.load_chart(game=game, song_id="demo_song", difficulty="expert")
        assert chart.game == game
        assert len(chart.notes) >= 4
