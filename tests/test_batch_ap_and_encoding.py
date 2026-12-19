from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from maarhythm.config.models import GameId, InputMode, PlayMode
from maarhythm.maa_plugins.rhythm_plugins import (
    BatchAutoLiveAction,
    RhythmAutoPlayAction,
    _live_log,
    _resolve_batch_queue,
)
from maarhythm.rhythm.chart_cache import ChartRepository
from maarhythm.rhythm.song_catalog import SongCatalog


def _build_batch_test_repo(tmp_path: Path) -> ChartRepository:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    with (chart_dir / "catalog.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "song_id",
                "title_ja",
                "title_en",
                "hard_level",
                "hard_combo",
                "hard_available",
                "expert_level",
                "expert_combo",
                "expert_available",
            ],
        )
        writer.writeheader()
        writer.writerows(
            [
                {
                    "song_id": "m0001",
                    "title_ja": "Shiny Smily Story",
                    "title_en": "Shiny Smily Story",
                    "hard_level": "18",
                    "hard_combo": "400",
                    "hard_available": "True",
                    "expert_level": "25",
                    "expert_combo": "600",
                    "expert_available": "True",
                },
                {
                    "song_id": "m0102",
                    "title_ja": "God knows...",
                    "title_en": "God knows...",
                    "hard_level": "20",
                    "hard_combo": "500",
                    "hard_available": "True",
                    "expert_level": "28",
                    "expert_combo": "800",
                    "expert_available": "True",
                },
                {
                    "song_id": "m0106",
                    "title_ja": "FIRE BIRD",
                    "title_en": "FIRE BIRD",
                    "hard_level": "22",
                    "hard_combo": "550",
                    "hard_available": "True",
                    "expert_level": "29",
                    "expert_combo": "1122",
                    "expert_available": "True",
                },
                {
                    "song_id": "m0303",
                    "title_ja": "六兆年と一夜物語",
                    "title_en": "A Tale of Six Trillion Years and a Night",
                    "hard_level": "23",
                    "hard_combo": "700",
                    "hard_available": "True",
                    "expert_level": "30",
                    "expert_combo": "1520",
                    "expert_available": "True",
                },
            ]
        )
    notes = json.dumps([{"type": "tap", "timeMs": 500, "lane": 2}])
    for sid in ("m0001", "m0102", "m0106", "m0303"):
        for diff in ("hard", "expert"):
            (chart_dir / f"{sid}_{diff}.json").write_text(notes, encoding="utf-8")
    return ChartRepository(tmp_path / "charts")


def test_live_log_handles_non_gbk_characters_on_cp936_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = io.BytesIO()
    gbk_stream = io.TextIOWrapper(raw, encoding="gbk", errors="strict")
    monkeypatch.setattr("sys.stdout", gbk_stream)
    _live_log("warning", "⚠ 轻量化减负模式已启用：Six Trillion Years ♪ → OK")
    gbk_stream.flush()
    decoded = raw.getvalue().decode("gbk", errors="replace")
    assert "warning:" in decoded
    assert "轻量化减负模式已启用" in decoded


def test_resolve_batch_queue_filters_by_difficulties_level_range_and_limit(tmp_path: Path) -> None:
    repo = _build_batch_test_repo(tmp_path)
    catalog = SongCatalog.load(repo, GameId.HOLODORI)

    queue = _resolve_batch_queue(
        {
            "batch_diff_hard": True,
            "batch_diff_expert": True,
            "batch_min_level": "22",
            "batch_max_level": "29",
            "batch_max_songs": "3",
        },
        GameId.HOLODORI,
        catalog,
    )
    assert [(c.song_id, c.difficulty, c.level) for c in queue] == [
        ("m0106", "expert", "29"),
        ("m0102", "expert", "28"),
        ("m0001", "expert", "25"),
    ]


def test_resolve_batch_queue_supports_custom_multi_select_and_validates_bounds(tmp_path: Path) -> None:
    repo = _build_batch_test_repo(tmp_path)
    catalog = SongCatalog.load(repo, GameId.HOLODORI)

    queue = _resolve_batch_queue(
        {
            "batch_pool": "custom",
            "batch_song_ids": "m0303, m0106:hard，Shiny Smily Story",
            "batch_diff_expert": True,
        },
        GameId.HOLODORI,
        catalog,
    )
    assert [(c.song_id, c.difficulty) for c in queue] == [
        ("m0303", "expert"),
        ("m0001", "expert"),
        ("m0106", "hard"),
    ]

    with pytest.raises(ValueError, match="至少一首"):
        _resolve_batch_queue({"batch_pool": "custom", "batch_song_ids": ""}, GameId.HOLODORI, catalog)

    with pytest.raises(ValueError, match="大于最高"):
        _resolve_batch_queue({"batch_min_level": "30", "batch_max_level": "25"}, GameId.HOLODORI, catalog)


def test_batch_autoplay_advances_across_multiple_songs_until_all_ap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _build_batch_test_repo(tmp_path)
    fake_frame = np.zeros((720, 1600, 3), dtype=np.uint8)

    @dataclass
    class _DoneJob:
        def wait(self):
            return self

    state = {"phase": "select_1", "scrolled": False, "clicks": [], "swipes": [], "runs": []}

    # Descending Lv order runs m0303 (EX30) first, then m0001 (EX25) second.
    class _FakeCtrl:
        def post_click(self, x: int, y: int):
            state["clicks"].append((x, y))
            if state["phase"] == "select_1_row" and 180 <= y <= 240:
                state["phase"] = "select_1_hard"
            elif state["phase"] == "select_1_hard" and x >= 1150 and y >= 500:
                state["phase"] = "select_1_decide"
            elif state["phase"] == "select_1_decide" and x >= 1150 and y >= 550:
                state["phase"] = "team_1"
            elif state["phase"] == "result_1" and x >= 1150:
                state["phase"] = "select_2_scrolled" if state["scrolled"] else "select_2_top"
            elif state["phase"] == "select_2_scrolled" and 200 <= y <= 260:
                state["phase"] = "select_2_expert"
            elif state["phase"] == "select_2_expert" and x >= 1150 and y >= 550:
                state["phase"] = "team_2"
            return _DoneJob()

        def post_swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int):
            state["swipes"].append((x1, y1, x2, y2))
            state["scrolled"] = True
            if state["phase"] == "select_2_top":
                state["phase"] = "select_2_scrolled"
            return _DoneJob()

    state["phase"] = "select_1_row"

    def _fake_ocr(_ctx, _img, node="OcrFullScreen"):
        ph = state["phase"]
        if ph == "select_1_row":
            return [
                ("全部", (120, 610, 80, 30)),
                ("六兆年と一夜物語", (220, 210, 280, 30)),
                ("God knows...", (220, 350, 260, 30)),
                ("HARD", (1100, 620, 70, 22)),
                ("决定", (1410, 625, 100, 35)),
                ("最高得分", (960, 120, 90, 25)),
                ("EASY", (900, 620, 60, 22)),
                ("NORMAL", (1000, 620, 70, 22)),
            ]
        if ph == "select_1_hard":
            return [
                ("全部", (120, 610, 80, 30)),
                ("六兆年と一夜物語", (220, 355, 280, 30)),
                ("HARD", (1100, 620, 70, 22)),
                ("EASY", (900, 620, 60, 22)),
                ("NORMAL", (1000, 620, 70, 22)),
                ("EXPERT", (1220, 620, 80, 22)),
                ("决定", (1410, 625, 100, 35)),
                ("最高得分", (960, 120, 90, 25)),
            ]
        if ph == "select_1_decide":
            return [
                ("全部", (120, 610, 80, 30)),
                ("六兆年と一夜物語", (220, 355, 280, 30)),
                ("EXPERT", (1220, 620, 80, 22)),
                ("决定", (1410, 625, 100, 35)),
                ("最高得分", (960, 120, 90, 25)),
            ]
        if ph == "team_1":
            return [("六兆年と一夜物語", (140, 20, 300, 30)), ("EXPERT", (140, 56, 80, 20)), ("决定", (1218, 639, 80, 29))]
        if ph == "result_1":
            return [("PERFECT 1520", None), ("GREAT 0", None), ("GOOD 0", None), ("BAD 0", None), ("MISS 0", None), ("下一步", (1310, 630, 120, 40))]
        if ph == "select_2_top":
            return [
                ("全部", (120, 610, 80, 30)),
                ("六兆年と一夜物語", (220, 355, 280, 30)),
                ("God knows...", (220, 480, 220, 30)),
                ("EASY", (900, 620, 60, 22)),
                ("NORMAL", (1000, 620, 70, 22)),
                ("HARD", (1100, 620, 70, 22)),
                ("决定", (1410, 625, 100, 35)),
            ]
        if ph == "select_2_scrolled":
            return [
                ("全部", (120, 610, 80, 30)),
                ("Shiny Smily Story", (220, 225, 260, 30)),
                ("God knows...", (220, 480, 220, 30)),
                ("EASY", (900, 620, 60, 22)),
                ("NORMAL", (1000, 620, 70, 22)),
                ("HARD", (1100, 620, 70, 22)),
                ("决定", (1410, 625, 100, 35)),
            ]
        if ph == "select_2_expert":
            return [
                ("全部", (120, 610, 80, 30)),
                ("Shiny Smily Story", (220, 355, 260, 30)),
                ("EASY", (900, 620, 60, 22)),
                ("NORMAL", (1000, 620, 70, 22)),
                ("HARD", (1100, 620, 70, 22)),
                ("EXPERT", (1220, 620, 80, 22)),
                ("决定", (1410, 625, 100, 35)),
                ("最高得分", (960, 120, 90, 25)),
            ]
        return [("Shiny Smily Story", (140, 20, 280, 30)), ("EXPERT", (140, 56, 80, 20)), ("决定", (1218, 639, 80, 29))]

    def _fake_single_run(self, _ctx, param: dict, details: dict) -> bool:
        state["runs"].append((param["song_id"], param["difficulty"], param.get("manual_offset_ms")))
        details["status"] = "all_perfect"
        if param["song_id"] == "m0303":
            state["phase"] = "result_1"
        return True

    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.grab_controller_frame", lambda _c: fake_frame)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.extract_ocr_entries", _fake_ocr)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.time.sleep", lambda *_: None)
    monkeypatch.setattr("maarhythm.rhythm.jacket_matcher.JacketIndex.load", staticmethod(lambda *a, **kw: None))
    monkeypatch.setattr(RhythmAutoPlayAction, "_run", _fake_single_run)

    ctx = SimpleNamespace(tasker=SimpleNamespace(controller=_FakeCtrl(), stopping=False))
    argv = SimpleNamespace(
        custom_action_param=json.dumps(
            {
                "game": "holodori",
                "batch_pool": "custom",
                "batch_song_ids": "m0001,m0303",
                "batch_diff_expert": True,
                "play_mode": PlayMode.STRICT_AP.value,
                "input_mode": InputMode.TOUCH.value,
                "manual_offset_ms": "-20.0",
                "charts_dir": str(repo.root_dir),
                "profile_dir": str(tmp_path / "profiles"),
            }
        )
    )
    assert BatchAutoLiveAction().run(ctx, argv) is True
    assert state["runs"] == [("m0303", "expert", "-20.0"), ("m0001", "expert", "")]
    assert len(state["swipes"]) >= 1


def test_batch_autoplay_skips_or_fails_when_song_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _build_batch_test_repo(tmp_path)
    fake_frame = np.zeros((720, 1600, 3), dtype=np.uint8)

    @dataclass
    class _DoneJob:
        def wait(self):
            return self

    def _fake_ctrl_factory():
        cur_state = {"in_team": False}

        class _FakeCtrl:
            def post_click(self, x: int, y: int):
                if x >= 1400 and y >= 600:
                    cur_state["in_team"] = True
                return _DoneJob()

            def post_swipe(self, *args):
                return _DoneJob()

        return cur_state, _FakeCtrl()

    ctrl_state, fake_ctrl = _fake_ctrl_factory()

    def _ocr_locked(_ctx, _img, node="OcrFullScreen"):
        if ctrl_state["in_team"]:
            return [("Shiny Smily Story", (140, 20, 280, 30)), ("EXPERT", (140, 56, 80, 20)), ("决定", (1218, 639, 80, 29))]
        return [
            ("Shiny Smily Story", (220, 355, 260, 30)),
            ("EASY", (900, 620, 60, 22)),
            ("NORMAL", (1000, 620, 70, 22)),
            ("HARD", (1100, 620, 70, 22)),
            ("决定", (1410, 625, 100, 35)),
        ]

    runs: list[str] = []

    def _fake_single_run(self, _ctx, param: dict, details: dict) -> bool:
        runs.append(param["song_id"])
        details["status"] = "all_perfect"
        ctrl_state["in_team"] = False
        return True

    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.grab_controller_frame", lambda _c: fake_frame)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.extract_ocr_entries", _ocr_locked)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.time.sleep", lambda *_: None)
    monkeypatch.setattr("maarhythm.rhythm.jacket_matcher.JacketIndex.load", staticmethod(lambda *a, **kw: None))
    monkeypatch.setattr(RhythmAutoPlayAction, "_run", _fake_single_run)

    ctx = SimpleNamespace(tasker=SimpleNamespace(controller=fake_ctrl, stopping=False))
    base_param = {
        "game": "holodori",
        "batch_pool": "custom",
        "batch_song_ids": "m0303,m0001",
        "batch_diff_expert": True,
        "charts_dir": str(repo.root_dir),
    }
    assert BatchAutoLiveAction().run(ctx, SimpleNamespace(custom_action_param=json.dumps({**base_param, "batch_skip_locked": True}))) is True
    assert runs == ["m0001"]

    assert BatchAutoLiveAction().run(ctx, SimpleNamespace(custom_action_param=json.dumps({**base_param, "batch_skip_locked": False}))) is False


def test_apply_holodori_song_filter_sets_lv_slider_and_gentle_drag(monkeypatch: pytest.MonkeyPatch) -> None:
    from maarhythm.maa_plugins.rhythm_plugins import _TaskStop, _apply_holodori_song_filter, _swipe_point

    fake_frame = np.zeros((720, 1600, 3), dtype=np.uint8)
    # Paint cyan track between x=1215..1430 at y=187 inside Filter drawer.
    fake_frame[184:191, 1215:1430] = (230, 190, 50)

    @dataclass
    class _DoneJob:
        def wait(self):
            return self

    events: list[tuple] = []

    state = {"drawer_open": False}

    class _TouchCtrl:
        def post_click(self, x: int, y: int):
            events.append(("click", x, y))
            if x >= 1100 and y <= 100:
                state["drawer_open"] = not state["drawer_open"]
            return _DoneJob()

        def post_touch_down(self, x: int, y: int, contact: int = 0, pressure: int = 1):
            events.append(("down", x, y))
            return _DoneJob()

        def post_touch_move(self, x: int, y: int, contact: int = 0, pressure: int = 1):
            events.append(("move", x, y))
            return _DoneJob()

        def post_touch_up(self, contact: int = 0):
            events.append(("up",))
            return _DoneJob()

    def _filter_ocr(_ctx, _img, node="OcrFullScreen"):
        if not state["drawer_open"]:
            return [
                ("全部", (120, 610, 80, 30)),
                ("KINGWORLD", (220, 355, 220, 30)),
                ("EASY", (900, 620, 60, 22)),
                ("NORMAL", (1000, 620, 70, 22)),
                ("HARD", (1100, 620, 70, 22)),
                ("EXPERT", (1220, 620, 80, 22)),
                ("决定", (1410, 625, 100, 35)),
            ]
        return [
            ("筛选", (1290, 40, 80, 30)),
            ("乐曲Lv", (1130, 125, 90, 26)),
            ("29", (1140, 180, 26, 22)),
            ("30", (1460, 180, 26, 22)),
            ("未达成AP", (1150, 440, 120, 32)),
            ("重置", (1160, 580, 90, 32)),
        ]

    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.grab_controller_frame", lambda _c: fake_frame)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.extract_ocr_entries", _filter_ocr)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.time.sleep", lambda *_: None)

    ctrl = _TouchCtrl()
    ctx = SimpleNamespace(tasker=SimpleNamespace(controller=ctrl, stopping=False))
    from maarhythm.maa_plugins.rhythm_plugins import _is_all_category_label
    assert _is_all_category_label("全部") is True
    assert _is_all_category_label("全音") is True
    assert _is_all_category_label("原创") is False
    assert _apply_holodori_song_filter(ctx, _TaskStop(ctx), min_level=29, max_level=30, target_difficulty="expert") is True

    downs = [e for e in events if e[0] == "down"]
    moves = [e for e in events if e[0] == "move"]
    clicks = [e for e in events if e[0] == "click"]
    assert len(downs) >= 1 and downs[0][1] < moves[-1][1]  # left knob dragged rightward from 1 -> 29
    assert len(clicks) >= 4  # diff + funnel + reset + close X

    # Gentle carousel drag with stationary hold uses post_touch_down/move/up instead of inertial post_swipe.
    events.clear()
    _swipe_point(ctrl, 448, 403, 448, 274, duration_ms=420, hold_end_s=0.18)
    assert events[0][0] == "down" and events[-1][0] == "up"
    assert len([e for e in events if e[0] == "move"]) >= 8


def test_batch_autoplay_records_and_skips_song_after_two_failed_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _build_batch_test_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    fake_frame = np.zeros((720, 1600, 3), dtype=np.uint8)

    @dataclass
    class _DoneJob:
        def wait(self):
            return self

    calls: list[tuple[str, int]] = []
    screen = {"state": "team_confirm"}

    class _FakeCtrl:
        def post_click(self, x: int = 0, y: int = 0):
            if x >= 1350 and y >= 600:
                screen["state"] = "team_confirm"
            return _DoneJob()

        def post_swipe(self, *a):
            return _DoneJob()

        def post_touch_down(self, *a, **kw):
            return _DoneJob()

        def post_touch_move(self, *a, **kw):
            return _DoneJob()

        def post_touch_up(self, *a, **kw):
            return _DoneJob()

    def _fake_ocr(_ctx, _img, node="OcrFullScreen"):
        if not calls:
            return [("六兆年と一夜物語", (140, 20, 300, 30)), ("EXPERT", (140, 56, 80, 20)), ("决定", (1218, 639, 80, 29))]
        if screen["state"] == "team_confirm":
            return [("Shiny Smily Story", (140, 20, 300, 30)), ("EXPERT", (140, 56, 80, 20)), ("决定", (1218, 639, 80, 29))]
        return [
            ("全部", (120, 610, 80, 30)),
            ("Shiny Smily Story", (220, 355, 260, 30)),
            ("EASY", (900, 620, 60, 22)),
            ("NORMAL", (1000, 620, 70, 22)),
            ("HARD", (1100, 620, 70, 22)),
            ("EXPERT", (1220, 620, 80, 22)),
            ("决定", (1410, 625, 100, 35)),
        ]

    def _fake_single_run(self, _ctx, param: dict, details: dict) -> bool:
        calls.append((param["song_id"], int(param["max_retries"])))
        screen["state"] = "song_select"
        if param["song_id"] == "m0303":
            details.update(status="not_all_perfect", reason="2次重试仍未AP")
            return False
        details["status"] = "all_perfect"
        return True

    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.grab_controller_frame", lambda _c: fake_frame)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.extract_ocr_entries", _fake_ocr)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.time.sleep", lambda *_: None)
    monkeypatch.setattr("maarhythm.rhythm.jacket_matcher.JacketIndex.load", staticmethod(lambda *a, **kw: None))
    monkeypatch.setattr(RhythmAutoPlayAction, "_run", _fake_single_run)

    ctx = SimpleNamespace(tasker=SimpleNamespace(controller=_FakeCtrl(), stopping=False))
    details: dict = {}
    ok = BatchAutoLiveAction()._run(
        ctx,
        {
            "game": "holodori",
            "batch_pool": "custom",
            "batch_song_ids": "m0303,m0001",
            "batch_diff_expert": True,
            "batch_skip_failed_ap": True,
            "batch_max_retries_per_song": 2,
            "play_mode": PlayMode.STRICT_AP.value,
            "input_mode": InputMode.TOUCH.value,
            "charts_dir": str(repo.root_dir),
        },
        details,
    )
    assert ok is True
    assert calls == [("m0303", 2), ("m0001", 2)]
    assert len(details["unable_to_ap"]) == 1 and details["unable_to_ap"][0]["song_id"] == "m0303"
    saved = json.loads((repo.root_dir / "unable_to_ap.json").read_text(encoding="utf-8"))
    assert saved[0]["song_id"] == "m0303" and saved[0]["retries"] == 2


def test_song_select_recognizes_merged_expert_create_and_create_pill() -> None:
    from maarhythm.rhythm.result import parse_live_result
    from maarhythm.rhythm.song_catalog import recognize_difficulty

    entries = [
        ("搜索", (998, 40, 47, 25)),
        ("按乐曲LV排序", (1295, 40, 123, 27)),
        ("NORMAL", (1043, 654, 77, 17)),
        ("HARD", (1146, 655, 52, 16)),
        ("EXPERT CREATE", (1223, 652, 158, 21)),
        ("✔决定", (1436, 625, 75, 24)),
    ]
    assert parse_live_result(entries).state == "song_select"

    # White highlight inside the CREATE slot (decide_cx=1473 - 130 = 1343) reports 'create' so expert click recovers.
    frame = np.zeros((720, 1600, 3), dtype=np.uint8)
    frame[585:655, 1305:1380] = (255, 255, 255)
    assert recognize_difficulty(entries, frame_bgr=frame, screen_state="song_select") == "create"
