from __future__ import annotations

import csv

import pytest

from maarhythm.config.models import GameId
from maarhythm.rhythm.chart_cache import ChartRepository
from maarhythm.rhythm.song_catalog import SongCatalog, recognize_difficulty


def make_catalog(tmp_path):
    folder = tmp_path / "holodori"
    folder.mkdir()
    with (folder / "catalog.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["song_id", "title_ja", "expert_level"])
        writer.writeheader()
        writer.writerows([
            {"song_id": "m0303", "title_ja": "六兆年と一夜物語", "expert_level": "30"},
            {"song_id": "m0001", "title_ja": "Shiny Smily Story (2022 ver.)", "expert_level": "22"},
            {"song_id": "missing", "title_ja": "Unavailable", "expert_level": "31"},
        ])
    for name in ("m0303_expert", "m0303_easy", "m0001_expert", "custom_hard", "demo_song_expert"):
        (folder / f"{name}.json").write_text("{}", encoding="utf-8")
    return SongCatalog.load(ChartRepository(tmp_path), GameId.HOLODORI)


def test_catalog_lists_only_installed_charts_and_keeps_titles_and_levels(tmp_path):
    catalog = make_catalog(tmp_path)
    assert len(catalog.choices) == 4
    choice = catalog.get("m0303", "expert")
    assert choice.title == "六兆年と一夜物語" and choice.level == "30"
    assert catalog.get("missing", "expert") is None
    assert catalog.get("demo_song", "expert") is None
    assert catalog.get("custom", "hard").title == "custom"


@pytest.mark.parametrize("texts, expected", [
    (["六兆年 と 一夜物語", "EXPERT 30"], "m0303"),
    (["Ｓｈｉｎｙ Smily Story（2022 ver.）"], "m0001"),
    (["六兆年と", "一夜物語"], "m0303"),
    (["m0303"], "m0303"),
    (["Unknown song"], None),
    (["Unavailable"], None),
    (["Story"], None),
])
def test_recognize_song_conservatively(tmp_path, texts, expected):
    assert make_catalog(tmp_path).recognize_song(texts) == expected


def test_visible_song_list_is_ambiguous(tmp_path):
    with pytest.raises(ValueError, match="多首"):
        make_catalog(tmp_path).recognize_song(["六兆年と一夜物語", "Shiny Smily Story (2022 ver.)"])


@pytest.mark.parametrize("texts, expected", [
    (["ＥＸＰＥＲＴ ３０"], "expert"),
    (["EASY", "NORMAL", "HARD", "EXPERT"], None),
    (["EASY NORMAL", "HARD", "EXPERT CREATE"], None),
    (["EASY NORMAL HARD", "EXPERT", "CREATE"], None),
    (["HARDCORE"], None),
    (["LV.30", "专家"], "expert"),
])
def test_difficulty_requires_one_unambiguous_label(texts, expected):
    assert recognize_difficulty(texts) == expected


@pytest.mark.parametrize("selected_diff", ["easy", "normal", "hard", "expert"])
def test_recognize_difficulty_reads_white_selected_pill_on_song_select(selected_diff: str) -> None:
    import numpy as np

    # Test both 1610x720 (720p 20:9) and 2400x1080 (1080p 20:9) song_select pills.
    for width, height, scale in ((1610, 720, 1.0), (2400, 1080, 1.5)):
        frame = np.full((height, width, 3), (180, 130, 140), dtype=np.uint8)
        decide_x = int(round((width / scale - 127.0) * scale))
        offsets = {"easy": 480.0, "normal": 390.0, "hard": 300.0, "expert": 210.0}
        cx = int(round(decide_x - offsets[selected_diff] * scale))
        y0, y1 = int(round(590 * scale)), int(round(650 * scale))
        x0, x1 = cx - int(round(28 * scale)), cx + int(round(28 * scale))
        frame[y0:y1, x0:x1] = (248, 248, 248)
        ocr = [
            ("EASY NORMAL", (int(round(976 * scale)), int(round(647 * scale)), int(round(177 * scale)), int(round(26 * scale)))),
            ("HARD", (int(round(1150 * scale)), int(round(654 * scale)), int(round(59 * scale)), int(round(17 * scale)))),
            ("EXPERT CREATE", (int(round(1230 * scale)), int(round(650 * scale)), int(round(158 * scale)), int(round(23 * scale)))),
            ("决定", (decide_x - int(round(38 * scale)), int(round(624 * scale)), int(round(76 * scale)), int(round(26 * scale)))),
        ]
        assert recognize_difficulty(ocr, frame_bgr=frame, screen_state="song_select") == selected_diff
