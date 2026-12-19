import json

import pytest

from maarhythm.config.models import GameId
from maarhythm.rhythm.chart_cache import ChartParseError, ChartRepository


def test_holodori_local_library_overrides_only_matching_packaged_chart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    packaged = tmp_path / "data" / "charts" / "holodori"
    private = tmp_path / "config" / "local_charts" / "holodori"
    packaged.mkdir(parents=True)
    private.mkdir(parents=True)
    bundled = {"laneCount": 12, "notes": [{"type": "tap", "timeMs": 100, "lane": 2}]}
    for difficulty in ("expert", "hard"):
        (packaged / f"m0303_{difficulty}.json").write_text(json.dumps(bundled), encoding="utf-8")
    local = {**bundled, "expected_combo": 1, "source_sha256": "a" * 64}
    local["notes"] = [{"type": "tap", "timeMs": 500, "lane": 2}]
    override = private / "m0303_expert.json"
    override.write_text(json.dumps(local), encoding="utf-8")

    repo = ChartRepository()
    assert repo.resolve_path(GameId.HOLODORI, "m0303", "Expert") == override
    assert repo.load_chart(GameId.HOLODORI, "m0303", "expert").first_note().start_ms == 500
    assert repo.load_chart(GameId.HOLODORI, "m0303", "hard").first_note().start_ms == 100
    explicit = ChartRepository(packaged.parent)
    assert explicit.load_chart(GameId.HOLODORI, "m0303", "expert").first_note().start_ms == 100

    override.write_text(json.dumps({**local, "expected_combo": 0}), encoding="utf-8")
    with pytest.raises(ChartParseError, match="m0303_expert.json.*expected_combo"):
        repo.load_chart(GameId.HOLODORI, "m0303", "expert")
