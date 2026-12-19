from __future__ import annotations

import csv
import json
import zipfile

from tools.package_holodori_library import build_catalog, build_pack


def test_catalog_and_validated_zip_include_song_ids_titles_and_chart_provenance(tmp_path) -> None:
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "LangMusic_Jpn.json").write_text(json.dumps([
        {"id": "la-music_title-m0001", "data": {"text": "Test Song"}}
    ]), encoding="utf-8")
    (metadata / "MusicDifficulty.json").write_text(json.dumps([
        {"music_id": "m0001", "difficulty_type": 4, "data": {"difficultyLevel": 30}}
    ]), encoding="utf-8")
    (metadata / "MusicDifficultyChart.json").write_text(json.dumps([
        {"music_id": "m0001", "difficulty_type": 4, "data": {"fullComboNoteCount": 2}}
    ]), encoding="utf-8")
    charts = tmp_path / "charts"
    holodori = charts / "holodori"
    holodori.mkdir(parents=True)
    (holodori / "m0001_expert.json").write_text(json.dumps({
        "laneCount": 12, "expected_combo": 2, "source_sha256": "a" * 64,
        "notes": [
            {"id": "a", "type": "tap", "timeMs": 100, "lane": 1},
            {"id": "b", "type": "tap", "timeMs": 200, "lane": 3},
        ],
    }), encoding="utf-8")

    catalog = build_catalog(metadata)
    assert catalog[0]["song_id"] == "m0001"
    assert catalog[0]["title_ja"] == "Test Song"
    assert catalog[0]["expert_level"] == 30
    assert catalog[0]["expert_combo"] == 2
    output = tmp_path / "charts.zip"
    report = build_pack(metadata, charts, output)
    assert report["available"] == report["expected"] == 1
    with zipfile.ZipFile(output) as archive:
        assert "m0001_expert.json" in archive.namelist()
        assert "catalog.csv" in archive.namelist()
        assert "unavailable-charts.csv" in archive.namelist()
        assert next(csv.DictReader(archive.read("catalog.csv").decode("utf-8-sig").splitlines()))["song_id"] == "m0001"
