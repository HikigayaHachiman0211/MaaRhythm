from __future__ import annotations

import gzip
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from maarhythm.config.models import GameId, InputMode, PlayMode
from maarhythm.maa_plugins.rhythm_plugins import RhythmAutoPlayAction, SyncChartsAction
from maarhythm.rhythm.chart_cache import ChartRepository
from maarhythm.rhythm.chart_syncer import (
    convert_sonolus_chart,
    import_manual_charts,
    parse_sonolus_localize,
    sync_charts_online,
)
from maarhythm.rhythm.song_catalog import SongCatalog


def _sonolus_entity(kind: str, values: dict, name: str | None = None) -> dict:
    return {
        "archetype": kind,
        "data": [{"name": k, "value": v} for k, v in values.items()],
        **({"name": name} if name is not None else {}),
    }


def _packed_sonolus_chart() -> bytes:
    payload = {
        "bgmOffset": 0,
        "entities": [
            _sonolus_entity("#BPM_CHANGE", {"#BEAT": 0, "#BPM": 120}),
            _sonolus_entity(
                "NormalTapNote",
                {"#BEAT": 1, "#TIMESCALE_GROUP": "0", "lane": 0, "size": 1, "direction": 0, "connectorEase": 1, "isAttached": 0},
                "tap1",
            ),
            _sonolus_entity(
                "CriticalTraceFlickNote",
                {"#BEAT": 2, "#TIMESCALE_GROUP": "0", "lane": -2, "size": 1, "direction": 0, "connectorEase": 1, "isAttached": 0},
                "flick1",
            ),
        ],
    }
    return gzip.compress(json.dumps(payload).encode("utf-8"))


def test_parse_sonolus_localize_handles_localized_json_and_plain_text() -> None:
    ja, en, aliases = parse_sonolus_localize('##LOCALIZE:{"en":"Kawayo","ja":"かわ世","zhs":"Kawayo"}')
    assert ja == "かわ世"
    assert en == "Kawayo"
    assert "かわ世" in aliases and "Kawayo" in aliases
    assert parse_sonolus_localize("Plain Title") == ("Plain Title", "Plain Title", ["Plain Title"])


def test_convert_sonolus_chart_computes_combo_when_expected_combo_is_none() -> None:
    converted = convert_sonolus_chart(_packed_sonolus_chart(), "m0411", "expert", expected_combo=None)
    assert converted["expected_combo"] == 2
    assert len(converted["notes"]) == 2
    assert converted["laneCount"] == 12
    assert converted["source_sha256"]


def test_sync_holodori_online_incremental_and_updates_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_chart = _packed_sonolus_chart()
    packaged = tmp_path / "data" / "charts" / "holodori"
    packaged.mkdir(parents=True)
    (packaged / "catalog.csv").write_text(
        "song_id,title_ja,title_en,expert_level,expert_combo,expert_available\n"
        "m0001,Shiny Smily Story,Shiny Smily Story,22,500,True\n",
        encoding="utf-8-sig",
    )
    (packaged / "m0001_expert.json").write_text(
        json.dumps({"laneCount": 12, "notes": [{"type": "tap", "timeMs": 100, "lane": 2}]}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    page0 = {
        "pageCount": 2,
        "items": [
            {
                "name": "holodori-m0411-expert",
                "rating": 27,
                "title": '##LOCALIZE:{"en":"Kawayo","ja":"かわ世"}',
                "artists": '##LOCALIZE:{"en":"Nakiri Ayame","ja":"百鬼あやめ"}',
                "data": {"url": "/sonolus/levels/holodori-m0411-expert/data?0.6.0"},
            },
            {
                "name": "holodori-m0001-expert",
                "rating": 22,
                "title": "Shiny Smily Story",
                "data": {"url": "/sonolus/levels/holodori-m0001-expert/data?0.6.0"},
            },
        ],
    }

    calls: list[str] = []

    def _fake_http(url: str, **_kw) -> bytes:
        calls.append(url)
        if "/sonolus/levels/list?page=0" in url:
            return json.dumps(page0).encode("utf-8")
        if "/sonolus/levels/list?page=1" in url:
            return json.dumps({"pageCount": 2, "items": page0["items"][1:]}).encode("utf-8")
        if "holodori-m0411-expert/data" in url:
            return raw_chart
        raise AssertionError(f"Unexpected download for already cached chart: {url}")

    monkeypatch.setattr("maarhythm.rhythm.chart_syncer._http_get_bytes", _fake_http)

    repo = ChartRepository()
    report = sync_charts_online(GameId.HOLODORI, repo)
    assert report.imported == 1
    assert report.skipped_existing == 2
    assert report.failed == 0

    chart = repo.load_chart(GameId.HOLODORI, "m0411", "expert")
    assert chart.expected_combo == 2
    catalog = SongCatalog.load(repo, GameId.HOLODORI)
    choice = catalog.get("m0411", "expert")
    assert choice is not None and choice.title == "かわ世" and choice.level == "27"
    assert catalog.get("m0001", "expert") is not None


def test_import_manual_charts_supports_sonolus_json_and_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    zip_path = tmp_path / "update_pack.zip"
    bandori_raw = json.dumps([{"type": "BPM", "beat": 0, "bpm": 150}, {"type": "Single", "beat": 1, "lane": 3}])
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("holodori-m0412-hard.sonolus", _packed_sonolus_chart())
        zf.writestr(
            "m0413_expert.json",
            json.dumps({"laneCount": 12, "notes": [{"type": "tap", "timeMs": 200, "lane": 4}]}),
        )

    repo = ChartRepository()
    rep = import_manual_charts(zip_path, GameId.HOLODORI, repo)
    assert rep.imported == 2 and rep.failed == 0
    assert repo.load_chart(GameId.HOLODORI, "m0412", "hard").expected_combo == 2
    assert repo.load_chart(GameId.HOLODORI, "m0413", "expert").expected_combo == 1

    # Also check manual Bandori JSON import and Agent CLI --sync-charts entry.
    bd_file = tmp_path / "999_expert.json"
    bd_file.write_text(bandori_raw, encoding="utf-8")
    bd_rep = import_manual_charts(bd_file, GameId.BANDORI, repo)
    assert bd_rep.imported == 1
    assert len(repo.load_chart(GameId.BANDORI, "999", "expert").notes) == 1

    single_sonolus = tmp_path / "m0414-expert.sonolus"
    single_sonolus.write_bytes(_packed_sonolus_chart())
    assert SyncChartsAction().run(
        None,
        SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "game": "holodori",
                    "sync_mode": "manual_local",
                    "sync_source_path": str(single_sonolus),
                }
            )
        ),
    ) is True
    assert repo.load_chart(GameId.HOLODORI, "m0414", "expert").expected_combo == 2


def test_autoplay_auto_fetches_missing_chart_before_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "charts" / "holodori").mkdir(parents=True)
    raw_chart = _packed_sonolus_chart()

    def _fake_http(url: str, **_kw) -> bytes:
        if "holodori-m0499-expert/data" in url:
            return raw_chart
        return json.dumps({"item": {"title": "New Release", "rating": 28}}).encode("utf-8")

    from maarhythm.rhythm.player import PlaybackResult

    monkeypatch.setattr("maarhythm.rhythm.chart_syncer._http_get_bytes", _fake_http)
    monkeypatch.setattr(
        "maarhythm.maa_plugins.rhythm_plugins.KeyboardAutoPlayer.play_chart",
        lambda self, **kw: PlaybackResult(completed=True, dispatched_events=2),
    )

    details: dict = {}
    ok = RhythmAutoPlayAction()._run(
        SimpleNamespace(tasker=SimpleNamespace(controller=None, stopping=False)),
        {
            "game": "holodori",
            "song_id": "m0499",
            "difficulty": "expert",
            "play_mode": PlayMode.STRICT_AP.value,
            "input_mode": InputMode.KEYBOARD.value,
            "sync_mode": "immediate",
            "song_start_ms": 0.0,
            "verify_result": False,
            "auto_sync_missing_chart": True,
            "profile_dir": str(tmp_path / "profiles"),
        },
        details,
    )
    assert ok is True
    assert details["auto_synced_chart"] is True
    assert ChartRepository().load_chart(GameId.HOLODORI, "m0499", "expert").expected_combo == 2


def test_agent_cli_sync_charts_subcommand(tmp_path: Path) -> None:
    sonolus_file = tmp_path / "m0450-expert.sonolus"
    sonolus_file.write_bytes(_packed_sonolus_chart())
    charts_root = tmp_path / "charts_out"
    proc = subprocess.run(
        [
            sys.executable,
            "agent/main.py",
            "--sync-charts",
            "--game",
            "holodori",
            "--mode",
            "manual_local",
            "--source",
            str(sonolus_file),
            "--charts-dir",
            str(charts_root),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "SYNC_RESULT_JSON=" in proc.stdout
    assert ChartRepository(charts_root).load_chart(GameId.HOLODORI, "m0450", "expert").expected_combo == 2
