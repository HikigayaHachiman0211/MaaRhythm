"""End-to-end tests of MaaFramework AgentServer plugins with mocked Context & Controller."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import GameId, TouchActionKind
from maarhythm.maa_plugins import rhythm_plugins
from maarhythm.maa_plugins.daily_plugins import DailyDispatchAction
from maarhythm.maa_plugins.rhythm_plugins import (
    FastSlowCalibratorAction,
    RhythmAutoPlayAction,
)
from maarhythm.maa_plugins.runtime import CustomAction, CustomRecognition
from maarhythm.maa_plugins.story_plugins import SafetyGuardRecognition, StoryStepAction
from maarhythm.rhythm.chart_sync import ChartSync
from maarhythm.rhythm.touch_scheduler import compile_touch_events
import maarhythm.rhythm.touch_scheduler as touch_scheduler
from tools.validate_assets import ASSETS_DIR


@dataclass
class _FakeJob:
    result: object = None

    def wait(self) -> "_FakeJob":
        return self

    def get(self) -> object:
        return self.result


class _FakeController:
    def __init__(self, image: object = None) -> None:
        self._image = image
        self.clicks: list[tuple[int, int]] = []
        self.touches: list[tuple[str, int, int | None, int | None]] = []
        self.keys: list[int] = []
        self.key_events: list[tuple[str, int]] = []

    def post_click(self, x: int, y: int) -> _FakeJob:
        self.clicks.append((x, y))
        return _FakeJob()

    def post_click_key(self, key: int) -> _FakeJob:
        self.keys.append(key)
        return _FakeJob()

    def post_key_down(self, key: int) -> _FakeJob:
        self.key_events.append(("down", key))
        return _FakeJob()

    def post_key_up(self, key: int) -> _FakeJob:
        self.key_events.append(("up", key))
        return _FakeJob()

    def post_touch_down(self, x: int, y: int, contact: int = 0, pressure: int = 1) -> _FakeJob:
        self.touches.append(("down", contact, x, y))
        return _FakeJob()

    def post_touch_move(self, x: int, y: int, contact: int = 0, pressure: int = 1) -> _FakeJob:
        self.touches.append(("move", contact, x, y))
        return _FakeJob()

    def post_touch_up(self, contact: int = 0) -> _FakeJob:
        self.touches.append(("up", contact, None, None))
        return _FakeJob()

    def post_screencap(self) -> _FakeJob:
        return _FakeJob(self._image)

    def cached_image(self) -> object:
        return self._image


@dataclass
class _FakeOcrItem:
    text: str
    box: tuple[int, int, int, int] = (0, 0, 100, 40)


@dataclass
class _FakeRecoDetail:
    hit: bool
    all_results: list[_FakeOcrItem]


class _FakeTasker:
    def __init__(self, controller: _FakeController) -> None:
        self.controller = controller


class _FakeContext:
    def __init__(self, controller: _FakeController, ocr_items: list[_FakeOcrItem] | None = None) -> None:
        self.tasker = _FakeTasker(controller)
        self.ocr_items = ocr_items or []
        self.overrides: list[tuple[str, list[str]]] = []
        self.executed_tasks: list[str] = []

    def run_recognition(self, entry: str, image: object, pipeline_override: dict | None = None) -> _FakeRecoDetail:
        return _FakeRecoDetail(hit=bool(self.ocr_items), all_results=self.ocr_items)

    def run_task(self, entry: str, pipeline_override: dict | None = None) -> bool:
        self.executed_tasks.append(entry)
        return True

    def override_next(self, node_name: str, next_list: list[str]) -> bool:
        self.overrides.append((node_name, next_list))
        return True


def test_safety_guard_recognition_and_story_step_plugin() -> None:
    ctrl = _FakeController()
    ctx = _FakeContext(ctrl, ocr_items=[_FakeOcrItem("有償スターを購入 JPY 1000")])

    reco = SafetyGuardRecognition()
    res = reco.analyze(ctx, CustomRecognition.AnalyzeArg(node_name="SafetyPaidGuardCheck"))
    assert res.box is not None
    assert res.detail["decision"] == "pause_paid_or_gacha"

    action = StoryStepAction()
    ok = action.run(
        ctx,
        CustomAction.RunArg(
            node_name="StoryStepCustom",
            custom_action_param=json.dumps({"game": "holodori", "reset": True}),
        ),
    )
    assert ok is True
    assert ctx.overrides[-1] == ("StoryStepCustom", ["SafetyPaidGuardPause"])

    # Now normal skip button flows through controller.post_click.
    ctx_skip = _FakeContext(ctrl, ocr_items=[_FakeOcrItem("スキップ", box=(1120, 20, 120, 44))])
    ok_skip = action.run(
        ctx_skip,
        CustomAction.RunArg(
            node_name="StoryStepCustom",
            custom_action_param=json.dumps({"game": "holodori", "reset": True}),
        ),
    )
    assert ok_skip is True
    assert ctrl.clicks[-1] == (1180, 42)


def test_daily_dispatch_plugin_runs_and_aborts_on_safety() -> None:
    ctrl = _FakeController()
    ctx = _FakeContext(ctrl, ocr_items=[_FakeOcrItem("每日免费十连")])
    act = DailyDispatchAction()
    assert act.run(
        ctx,
        CustomAction.RunArg(
            node_name="AutoDailyEntry",
            custom_action_param=json.dumps({"game": "bandori"}),
        ),
    )
    assert len(ctx.executed_tasks) == 6

    ctx_paid = _FakeContext(ctrl, ocr_items=[_FakeOcrItem("确认招募 消耗2500星石")])
    assert act.run(
        ctx_paid,
        CustomAction.RunArg(
            node_name="AutoDailyEntry",
            custom_action_param=json.dumps({"game": "ournotes"}),
        ),
    )
    assert ctx_paid.overrides[-1] == ("AutoDailyEntry", ["SafetyPaidGuardPause"])


def test_rhythm_autoplay_and_fast_slow_calibrator_plugins(tmp_path: Path) -> None:
    # The calibrator must see a captured frame containing a complete result table.
    ctrl = _FakeController(image=object())
    ctx = _FakeContext(
        ctrl,
        ocr_items=[
            _FakeOcrItem("PERFECT 100"),
            _FakeOcrItem("GREAT 0"),
            _FakeOcrItem("GOOD 0"),
            _FakeOcrItem("BAD 0"),
            _FakeOcrItem("MISS 0"),
            _FakeOcrItem("FAST 24 SLOW 4"),
        ],
    )

    cal = FastSlowCalibratorAction()
    assert cal.run(
        ctx,
        CustomAction.RunArg(
            node_name="CalibrateFastSlowEntry",
            custom_action_param=json.dumps(
                {
                    "game": "holodori",
                    "profile_id": "test_prof",
                    "profile_dir": str(tmp_path),
                }
            ),
        ),
    )
    prof_file = tmp_path / "test_prof.json"
    assert prof_file.exists()
    prof_data = json.loads(prof_file.read_text(encoding="utf-8"))
    assert prof_data["offset_ms"] > 0.0
    assert prof_data["sample_count"] == 28

    # Run RhythmAutoPlayAction using bundled chart (with short song by copying minimal chart).
    short_charts = tmp_path / "charts" / "holodori"
    short_charts.mkdir(parents=True)
    (short_charts / "mini_expert.json").write_text(
        json.dumps({"laneCount": 6, "notes": [{"id": "1", "type": "tap", "timeMs": 5, "lane": 2}]}),
        encoding="utf-8",
    )

    autoplay = RhythmAutoPlayAction()
    assert autoplay.run(
        ctx,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps(
                {
                    "game": "holodori",
                    "song_id": "mini",
                    "difficulty": "expert",
                    "play_mode": "strict_ap",
                    "profile_id": "test_prof",
                    "profile_dir": str(tmp_path),
                    "charts_dir": str(tmp_path / "charts"),
                    "sync_mode": "immediate",
                }
            ),
        ),
    )
    assert [t[0] for t in ctrl.touches] == ["down", "up"]
    assert ASSETS_DIR.exists()


def test_fast_slow_calibrator_requires_a_result_frame(tmp_path: Path) -> None:
    # OCR text from a stale task result must not update a profile without a frame.
    ctrl = _FakeController()
    ctx = _FakeContext(
        ctrl,
        ocr_items=[
            _FakeOcrItem("PERFECT 100"),
            _FakeOcrItem("GREAT 0"),
            _FakeOcrItem("GOOD 0"),
            _FakeOcrItem("BAD 0"),
            _FakeOcrItem("MISS 0"),
            _FakeOcrItem("FAST 24 SLOW 4"),
        ],
    )

    assert not FastSlowCalibratorAction().run(
        ctx,
        CustomAction.RunArg(
            node_name="CalibrateFastSlowEntry",
            custom_action_param=json.dumps(
                {"game": "holodori", "profile_id": "no_frame", "profile_dir": str(tmp_path)}
            ),
        ),
    )
    assert not (tmp_path / "no_frame.json").exists()


def test_autoplay_result_gate_and_conditional_calibration(tmp_path: Path, capsys) -> None:
    cases = [
        (
            "ap",
            ["PERFECT 1", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0", "FAST 1 SLOW 0"],
            1,
            True,
            "all_perfect",
            True,
        ),
        (
            "great",
            ["PERFECT 0", "GREAT 1", "GOOD 0", "BAD 0", "MISS 0", "FAST 0 SLOW 1"],
            1,
            False,
            "not_all_perfect",
            True,
        ),
        ("no_life", ["NO LIFE"], 1, False, "failed", False),
        (
            "mismatch",
            ["PERFECT 1", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0", "FAST 0 SLOW 0"],
            2,
            False,
            "result_unknown",
            False,
        ),
    ]

    for name, ocr_lines, expected_combo, expected_success, expected_status, writes_profile in cases:
        case_dir = tmp_path / name
        charts_dir = case_dir / "charts"
        chart_dir = charts_dir / "holodori"
        chart_dir.mkdir(parents=True)
        (chart_dir / "case_expert.json").write_text(
            json.dumps(
                {
                    "laneCount": 6,
                    "expected_combo": expected_combo,
                    "notes": [{"id": "1", "type": "tap", "timeMs": 0, "lane": 0}],
                }
            ),
            encoding="utf-8",
        )
        controller = _FakeController(image=object())
        context = _FakeContext(controller, ocr_items=[_FakeOcrItem(line) for line in ocr_lines])
        success = RhythmAutoPlayAction().run(
            context,
            CustomAction.RunArg(
                node_name="AutoLivePlay",
                custom_action_param=json.dumps(
                    {
                        "game": "holodori",
                        "song_id": "case",
                        "difficulty": "expert",
                        "play_mode": "strict_ap",
                        "profile_id": "case_profile",
                        "profile_dir": str(case_dir),
                        "charts_dir": str(charts_dir),
                        "sync_mode": "immediate",
                        "verify_result": True,
                        "auto_calibrate": True,
                        "result_timeout_s": 0,
                    }
                ),
            ),
        )
        assert success is expected_success
        details_line = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[MaaRhythm Live]")][-1]
        details = json.loads(details_line.split("] ", 1)[1])
        assert details["status"] == expected_status
        assert (case_dir / "case_profile.json").exists() is writes_profile


def test_live_options_preserve_chart_mode_and_are_applied_as_a_group(tmp_path: Path) -> None:
    interface = json.loads((ASSETS_DIR / "interface.json").read_text(encoding="utf-8"))
    options = interface["option"]
    nodes = json.loads((ASSETS_DIR / "resource/base/pipeline/common_entry.json").read_text(encoding="utf-8"))
    for override in (
        next(case for case in options["LivePlayMode"]["cases"] if case["name"] == "StrictAP")["pipeline_override"],
        next(case for case in options["LiveDifficulty"]["cases"] if case["name"] == "Hard")["pipeline_override"],
        options["LiveSongId"]["pipeline_override"],
        options["HolodoriPcKeymap"]["pipeline_override"],
    ):
        for name, patch in override.items():
            nodes[name].update(patch)

    # Reproduce the GUI resolving input placeholders with ordinary, non-default values.
    nodes = json.loads(json.dumps(nodes).replace("{SongId}", "selected").replace("{Keymap}", "A,S,D,J,K,L"))
    chart_dir = tmp_path / "holodori"
    chart_dir.mkdir()
    (chart_dir / "selected_hard.json").write_text(
        '{"notes":[{"type":"tap","timeMs":5,"lane":0}]}', encoding="utf-8"
    )
    controller = _FakeController()
    context = _FakeContext(controller)
    context.get_node_data = nodes.get
    assert RhythmAutoPlayAction().run(
        context,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps({"game": "holodori", "charts_dir": str(tmp_path), "sync_mode": "immediate"}),
        ),
    )
    assert len(controller.touches) == 2


def test_gui_attach_layers_merge_game_controller_and_live_options(tmp_path: Path) -> None:
    interface = json.loads((ASSETS_DIR / "interface.json").read_text(encoding="utf-8"))
    nodes = json.loads((ASSETS_DIR / "resource/base/pipeline/common_entry.json").read_text(encoding="utf-8"))

    def merge_layer(layer_path: Path) -> None:
        layer = json.loads(layer_path.read_text(encoding="utf-8"))
        for node_name, patch in layer.items():
            node = nodes.setdefault(node_name, {})
            for key, value in patch.items():
                if key == "attach" and isinstance(value, dict):
                    node.setdefault("attach", {}).update(value)
                else:
                    node[key] = value

    merge_layer(ASSETS_DIR / "resource/games/holodori/common/pipeline/live.json")
    merge_layer(ASSETS_DIR / "resource/games/holodori/win32/pipeline/win32_overrides.json")

    options = interface["option"]
    for override in (
        next(case for case in options["LivePlayMode"]["cases"] if case["name"] == "StrictAP")["pipeline_override"],
        next(case for case in options["LiveDifficulty"]["cases"] if case["name"] == "Hard")["pipeline_override"],
        options["LiveSongId"]["pipeline_override"],
        options["HolodoriPcKeymap"]["pipeline_override"],
    ):
        resolved = json.loads(json.dumps(override).replace("{SongId}", "selected").replace("{Keymap}", "A,S,D,J,K,L"))
        for name, patch in resolved.items():
            for key, value in patch.items():
                if key == "attach" and isinstance(value, dict):
                    nodes[name].setdefault("attach", {}).update(value)
                else:
                    nodes[name][key] = value

    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "selected_hard.json").write_text(
        '{"notes":[{"id":"1","type":"tap","timeMs":0,"lane":0}]}', encoding="utf-8"
    )
    controller = _FakeController()
    context = _FakeContext(controller)
    context.get_node_data = nodes.get
    assert RhythmAutoPlayAction().run(
        context,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps(
                {
                    "charts_dir": str(tmp_path / "charts"),
                    "profile_dir": str(tmp_path / "profiles"),
                    "sync_mode": "immediate",
                }
            ),
        ),
    )
    assert controller.touches == []
    assert controller.key_events == [("down", ord("A")), ("up", ord("A"))]


def test_failed_visual_sync_sends_no_inputs(tmp_path: Path, monkeypatch) -> None:
    controller = _FakeController()
    context = _FakeContext(controller)
    monkeypatch.setattr(RhythmAutoPlayAction, "_visual_sync_song_start", staticmethod(lambda **kwargs: None))
    chart_dir = tmp_path / "holodori"
    chart_dir.mkdir()
    (chart_dir / "unsynced_expert.json").write_text(
        '{"notes":[{"type":"tap","timeMs":5,"lane":0}]}', encoding="utf-8"
    )
    assert not RhythmAutoPlayAction().run(
        context,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps({
                "game": "holodori", "song_id": "unsynced", "charts_dir": str(tmp_path), "sync_mode": "visual"
            }),
        ),
    )
    assert controller.touches == []


def test_visual_sync_scales_controller_and_applies_offset_once(tmp_path: Path, monkeypatch) -> None:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "visual_expert.json").write_text(
        '{"notes":[{"id":"1","type":"tap","timeMs":100,"lane":0}]}', encoding="utf-8"
    )
    profile = type(
        "Profile",
        (),
        {"offset_ms": 25.0, "lane_geometry": get_game_profile(GameId.HOLODORI).default_lane_geometry},
    )()
    monkeypatch.setattr(rhythm_plugins, "load_calibration_profile", lambda **_: profile)
    captured: dict[str, object] = {}

    def fake_sync(**kwargs):
        captured["sync_input_offset_ms"] = kwargs["input_offset_ms"]
        return ChartSync(1000.0, 1610, 720, 1.0, 0.5)

    class CapturingPlayer:
        def __init__(self, backend) -> None:
            captured["backend"] = backend

        def play_chart(self, **kwargs):
            captured.update(kwargs)
            return type("Playback", (), {"dispatched_events": 2, "completed": True, "error": ""})()

    monkeypatch.setattr(RhythmAutoPlayAction, "_visual_sync_song_start", staticmethod(fake_sync))
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", CapturingPlayer)
    context = _FakeContext(_FakeController(image=object()))
    assert RhythmAutoPlayAction().run(
        context,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps(
                {
                    "game": "holodori",
                    "song_id": "visual",
                    "difficulty": "expert",
                    "profile_id": "visual_profile",
                    "profile_dir": str(tmp_path),
                    "charts_dir": str(tmp_path / "charts"),
                    "sync_mode": "visual",
                    "verify_result": False,
                }
            ),
        ),
    )
    assert captured["sync_input_offset_ms"] == 25.0
    assert captured["song_start_ms"] == 1025.0
    assert captured["offset_ms"] == 0.0
    geometry = captured["geometry"]
    assert geometry.screen_width == 1610 and geometry.screen_height == 720
    events = compile_touch_events(captured["chart"], geometry)
    assert all(0 <= event.x < 1610 and 0 <= event.y < 720 for event in events)


def test_m0303_autoplay_uses_verified_multitouch_flick_profile(tmp_path: Path, monkeypatch) -> None:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "m0303_expert.json").write_text(
        '{"laneCount":6,"notes":['
        '{"id":"regular","type":"flick","timeMs":500,"lane":2},'
        '{"id":"terminal","type":"flick","timeMs":1000,"lane":4}],'
        '"expected_combo":2,"source_sha256":"' + "a" * 64 + '"}',
        encoding="utf-8",
    )
    profile = type(
        "Profile",
        (),
        {"offset_ms": -40.0, "lane_geometry": get_game_profile(GameId.HOLODORI).default_lane_geometry},
    )()
    monkeypatch.setattr(rhythm_plugins, "load_calibration_profile", lambda **_: profile)
    captured: dict[str, object] = {}

    class CapturingPlayer:
        def __init__(self, backend) -> None:
            pass

        def play_chart(self, **kwargs):
            captured.update(kwargs)
            return type("Playback", (), {"dispatched_events": 8, "completed": True, "error": ""})()

    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", CapturingPlayer)
    context = _FakeContext(_FakeController())
    assert RhythmAutoPlayAction().run(
        context,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps({
                "game": "holodori", "song_id": "m0303", "difficulty": "expert",
                "profile_dir": str(tmp_path), "charts_dir": str(tmp_path / "charts"),
                "sync_mode": "immediate", "verify_result": False, "play_mode": "strict_ap",
            }),
        ),
    )
    profile_type = getattr(touch_scheduler, "FlickProfile", None)
    assert profile_type is not None, "AutoLive must pass a tuned flick profile to the real touch compiler"
    assert captured["flick_profile"] == profile_type(
        lead_ms=-4.0, duration_ms=80.0, distance_px=175, steps=6, release_ms=18.0,
        terminal_window_ms=81.0, terminal_lead_ms=24.0, terminal_duration_ms=64.0,
        terminal_steps=3, terminal_release_ms=4.0,
    )
    compiled = compile_touch_events(captured["chart"], captured["geometry"], offset_ms=-40.0,
                                    flick_profile=captured["flick_profile"])
    assert len([event for event in compiled if event.note_id == "terminal" and event.kind == TouchActionKind.MOVE]) == 3


def test_other_songs_keep_the_default_flick_profile(tmp_path: Path, monkeypatch) -> None:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "regular_expert.json").write_text(
        '{"notes":[{"type":"flick","timeMs":100,"lane":2}]}', encoding="utf-8"
    )
    monkeypatch.setattr(
        rhythm_plugins, "load_calibration_profile",
        lambda **_: type("Profile", (), {"offset_ms": 0.0,
            "lane_geometry": get_game_profile(GameId.HOLODORI).default_lane_geometry})(),
    )
    captured: dict[str, object] = {}

    class CapturingPlayer:
        def __init__(self, backend) -> None:
            pass

        def play_chart(self, **kwargs):
            captured.update(kwargs)
            return type("Playback", (), {"dispatched_events": 3, "completed": True, "error": ""})()

    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", CapturingPlayer)
    assert RhythmAutoPlayAction().run(
        _FakeContext(_FakeController()),
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps({
                "game": "holodori", "song_id": "regular", "difficulty": "expert",
                "charts_dir": str(tmp_path / "charts"), "sync_mode": "immediate", "verify_result": False,
            }),
        ),
    )
    assert captured["flick_profile"] is None


def test_demo_chart_is_rejected_before_dispatch_even_without_result_verification(tmp_path: Path) -> None:
    controller = _FakeController()
    context = _FakeContext(controller)
    assert not RhythmAutoPlayAction().run(
        context,
        CustomAction.RunArg(
            node_name="AutoLivePlay",
            custom_action_param=json.dumps(
                {
                    "game": "holodori",
                    "song_id": "demo_song",
                    "difficulty": "expert",
                    "charts_dir": str(ASSETS_DIR / "charts"),
                    "sync_mode": "immediate",
                    "verify_result": False,
                }
            ),
        ),
    )
    assert controller.touches == []


def _recognition_chart(tmp_path):
    folder = tmp_path / "charts" / "holodori"
    folder.mkdir(parents=True)
    (folder / "catalog.csv").write_text("song_id,title_ja,expert_level\nm0303,六兆年と一夜物語,30\n", encoding="utf-8")
    (folder / "m0303_expert.json").write_text(
        '{"notes":[{"type":"tap","timeMs":0,"lane":0}]}', encoding="utf-8"
    )
    return {"game": "holodori", "charts_dir": str(tmp_path / "charts"),
            "profile_dir": str(tmp_path / "profiles"), "sync_mode": "immediate"}


def test_autoplay_recognizes_song_and_difficulty_from_new_frame(tmp_path, capsys):
    param = _recognition_chart(tmp_path)
    param.update(song_id="", difficulty="auto")
    controller = _FakeController(image=object())
    context = _FakeContext(controller, [_FakeOcrItem("六兆年と一夜物語"), _FakeOcrItem("EXPERT 30")])
    assert RhythmAutoPlayAction().run(context, CustomAction.RunArg(custom_action_param=param))
    assert [item[0] for item in controller.touches] == ["down", "up"]
    output = capsys.readouterr().out
    assert "info:" in output and "六兆年と一夜物語" in output
    details = json.loads(next(line for line in output.splitlines() if line.startswith("[MaaRhythm Live]")).split("] ", 1)[1])
    assert details["song_id"] == "m0303" and details["difficulty"] == "expert"


def test_picker_overrides_legacy_song_and_difficulty_fields(tmp_path):
    param = _recognition_chart(tmp_path)
    param.update(song_id="old", difficulty="easy")
    controller = _FakeController()
    context = _FakeContext(controller)
    context.get_node_data = lambda name: {"attach": {
        "selected_game": "holodori", "selected_song_id": "m0303", "selected_difficulty": "expert"
    }} if name == "AutoLiveSongSelection" else None
    assert RhythmAutoPlayAction().run(context, CustomAction.RunArg(custom_action_param=param))
    assert len(controller.touches) == 2


def test_no_life_and_missing_or_conflicting_selection_send_no_inputs(tmp_path, capsys):
    param = _recognition_chart(tmp_path)
    cases = [
        ({"song_id": "", "difficulty": "auto"}, ["NO LIFE"], "No Life"),
        ({"song_id": "m0303", "sync_mode": "visual"}, ["NO LIFE"], "No Life"),
        ({"song_id": ""}, ["Unknown"], "未识别到曲目"),
        ({"song_id": "", "difficulty": "auto"}, ["六兆年と一夜物語", "EASY", "EXPERT"], "无法唯一识别"),
        ({"song_id": "m0303", "difficulty": "hard", "sync_mode": "visual"}, ["六兆年と一夜物語", "EXPERT"], "不一致"),
        ({"song_id": "m0303", "difficulty": "hard"}, [], "本地缺少"),
        ({"song_id": "different", "sync_mode": "visual"}, ["六兆年と一夜物語"], "不一致"),
    ]
    for override, lines, message in cases:
        controller = _FakeController(image=object())
        context = _FakeContext(controller, [_FakeOcrItem(line) for line in lines])
        assert not RhythmAutoPlayAction().run(context, CustomAction.RunArg(custom_action_param={**param, **override}))
        assert controller.touches == [] and controller.key_events == []
        output = capsys.readouterr().out
        assert "error: " in output and message in output
        # Errors reach the severity protocol consumed by the visible GUI log.


def test_identify_task_reports_song_without_starting_playback(tmp_path, capsys):
    param = _recognition_chart(tmp_path)
    controller = _FakeController(image=object())
    context = _FakeContext(controller, [_FakeOcrItem("六兆年と一夜物語"), _FakeOcrItem("EXPERT")])
    assert rhythm_plugins.IdentifyLiveSongAction().run(context, CustomAction.RunArg(custom_action_param=param))
    assert controller.touches == [] and controller.clicks == [] and controller.key_events == []
    assert "success: 识别到：六兆年と一夜物語（m0303）" in capsys.readouterr().out


def test_stop_request_reaches_visual_sync_and_playback(tmp_path, monkeypatch):
    param = _recognition_chart(tmp_path)
    param.update(song_id="m0303", sync_mode="visual")
    controller = _FakeController(image=object())
    context = _FakeContext(controller)
    def cancel_sync(**kwargs):
        assert not kwargs["should_stop"]()
        context.tasker.stopping = True
        assert kwargs["should_stop"]()
        return None
    monkeypatch.setattr(RhythmAutoPlayAction, "_visual_sync_song_start", staticmethod(cancel_sync))
    assert not RhythmAutoPlayAction().run(context, CustomAction.RunArg(custom_action_param=param))
    assert controller.touches == []

    context.tasker.stopping = False
    param["sync_mode"] = "immediate"
    class CancelledPlayer:
        def __init__(self, backend):
            pass
        def play_chart(self, **kwargs):
            context.tasker.stopping = True
            assert kwargs["stop_event"].is_set()
            return type("Playback", (), {"dispatched_events": 0, "completed": False, "error": "Stopped"})()
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", CancelledPlayer)
    assert not RhythmAutoPlayAction().run(context, CustomAction.RunArg(custom_action_param=param))
    assert controller.touches == []


def test_device_and_single_apk_profile_resolution_and_seeding(tmp_path: Path, monkeypatch) -> None:
    from maarhythm.config.game_profiles import load_calibration_profile, save_calibration_profile

    # Seed file exists for generic USB phone fallback.
    default_path = tmp_path / "holodori_default.json"
    seed_obj = load_calibration_profile(path=default_path, game=GameId.HOLODORI, profile_id="holodori_default")
    seed_obj.offset_ms = -56.0
    save_calibration_profile(seed_obj, default_path)

    # Each physical USB phone gets an isolated adb_<serial> profile starting cleanly at 0ms.
    usb_ctrl = SimpleNamespace(info={"type": "adb", "adb_path": "adb.exe", "adb_serial": "DEMO_USB_SERIAL_01"})
    pid, seed = rhythm_plugins._resolve_device_profile_id({}, "holodori", usb_ctrl)
    assert (pid, seed) == ("holodori_adb_DEMO_USB_SERIAL_01", None)
    usb_prof, _ = rhythm_plugins._load_device_calibration_profile({"profile_dir": str(tmp_path)}, GameId.HOLODORI, pid, seed)
    assert usb_prof.profile_id == "holodori_adb_DEMO_USB_SERIAL_01"
    assert usb_prof.offset_ms == pytest.approx(0.0)

    # Emulator gets its own serial profile without inheriting physical USB -56ms offset.
    emu_ctrl = SimpleNamespace(info={"type": "adb", "adb_path": "adb.exe", "address": "127.0.0.1:7555"})
    epid, eseed = rhythm_plugins._resolve_device_profile_id({}, "holodori", emu_ctrl)
    assert (epid, eseed) == ("holodori_adb_127.0.0.1_7555", None)
    emu_prof, _ = rhythm_plugins._load_device_calibration_profile({"profile_dir": str(tmp_path)}, GameId.HOLODORI, epid, eseed)
    assert emu_prof.offset_ms == pytest.approx(0.0)

    # Embedded single-APK controller isolates to holodori_apk_local starting cleanly at 0ms.
    class FakeMaaAndroidNativeController:
        pass
    apk_pid, apk_seed = rhythm_plugins._resolve_device_profile_id({}, "holodori", FakeMaaAndroidNativeController())
    assert (apk_pid, apk_seed) == ("holodori_apk_local", None)
    apk_info_pid, _ = rhythm_plugins._resolve_device_profile_id(
        {}, "holodori", SimpleNamespace(info={"type": "android_native"})
    )
    assert apk_info_pid == "holodori_apk_local"


def test_strict_ap_auto_calibrate_retries_after_skewed_result_until_ap(tmp_path: Path, monkeypatch) -> None:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "calib_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 100, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 1}]}),
        encoding="utf-8",
    )
    ctrl = _FakeController(image=object())
    context = _FakeContext(ctrl)
    offsets_used: list[float] = []

    class RecordingPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            # Track effective song_start_ms shift across calibration retries.
            offsets_used.append(round(kwargs["song_start_ms"] - 1000.0, 2))
            return type("Playback", (), {"dispatched_events": 2, "completed": True, "error": ""})()

    results = iter(
        [
            rhythm_plugins.LiveResult(state="result", verified=True, perfect=70, great=20, good=10, bad=0, miss=0, fast=0, slow=30),
            rhythm_plugins.LiveResult(state="result", verified=True, perfect=100, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
        ]
    )
    recoveries: list[str] = []
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", RecordingPlayer)
    monkeypatch.setattr(RhythmAutoPlayAction, "_visual_sync_song_start", staticmethod(lambda **kw: ChartSync(1000.0, 1600, 720, 1.0, 1.0)))
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1600), rhythm_plugins.LiveResult(state="live")))
    monkeypatch.setattr(rhythm_plugins, "_wait_for_result", lambda *a, **kw: next(results))
    monkeypatch.setattr(rhythm_plugins, "_recover_to_live_retry", lambda *a, **kw: recoveries.append(kw["expected_song"]) or True)

    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "calib",
            "difficulty": "expert",
            "play_mode": "strict_ap",
            "profile_id": "retry_prof",
            "profile_dir": str(tmp_path),
            "charts_dir": str(tmp_path / "charts"),
            "sync_mode": "visual",
            "verify_result": True,
            "auto_calibrate": True,
            "max_no_life_retries": 3,
        }
    )
    assert RhythmAutoPlayAction().run(context, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param))
    assert len(offsets_used) == 2
    assert offsets_used[0] == pytest.approx(0.0)
    assert offsets_used[1] <= -20.0
    assert recoveries == ["calib"]


def test_task_stop_throttles_maa_tasker_polling_and_reacts_to_local_event() -> None:
    import threading

    calls = 0

    class FakeMaaTasker:
        __module__ = "maa.tasker"

        @property
        def stopping(self) -> bool:
            nonlocal calls
            calls += 1
            return False

    extra = threading.Event()
    ctx = type("Ctx", (), {"tasker": FakeMaaTasker()})()
    stop = rhythm_plugins._TaskStop(ctx, extra=extra, poll_interval_s=1.0)
    for _ in range(100):
        assert stop.is_set() is False
    assert calls == 1
    extra.set()
    assert stop.is_set() is True


def test_recover_to_live_retry_handles_fade_frames_and_post_confirm_settings(monkeypatch) -> None:
    import numpy as np

    screens = [
        [("PERFECT 2", None), ("GREAT 0", None), ("GOOD 0", None), ("BAD 0", None), ("MISS 0", None), ("→下一步", (1200, 640, 120, 30))],
        [("过渡中", (700, 350, 120, 30))],
        [("游戏结果", (221, 14, 84, 29)), ("成员EXP", (301, 133, 125, 34)), ("→下", (1206, 641, 62, 22)), ("步", (1281, 641, 22, 21))],
        [("EXPERT", (140, 640, 80, 24)), ("HARD", (240, 640, 80, 24)), ("NORMAL", (340, 640, 80, 24)), ("✓决定", (1200, 640, 110, 30))],
        [("LET'S JUST CRASH", (140, 20, 420, 30)), ("EXPERT", (140, 56, 70, 20)), ("推荐编队", (1020, 640, 110, 28)), ("✅决定", (1218, 639, 80, 29))],
        [("演出前设置", (680, 90, 160, 35)), ("✓决定", (1019, 577, 80, 28))],
        [("NOW LOADING", (1380, 650, 120, 24))],
    ]
    clicks: list[tuple[int, int]] = []
    idx = {"i": 0}

    class _DoneJob:
        def wait(self):
            return self

    class _Ctrl:
        def post_click(self, x: int, y: int):
            clicks.append((x, y))
            return _DoneJob()

    def _next_ocr(ctx, img, node="OcrFullScreen"):
        cur = idx["i"]
        idx["i"] += 1
        return screens[min(cur, len(screens) - 1)]

    fake_frame = np.zeros((720, 1600, 3), dtype=np.uint8)
    monkeypatch.setattr(rhythm_plugins, "grab_controller_frame", lambda ctrl: fake_frame)
    monkeypatch.setattr(rhythm_plugins, "extract_ocr_entries", _next_ocr)
    monkeypatch.setattr(rhythm_plugins.time, "sleep", lambda *_: None)

    ctx = type("Ctx", (), {"tasker": type("Tasker", (), {"controller": _Ctrl(), "stopping": False})()})()
    stop = rhythm_plugins._TaskStop(ctx)
    assert rhythm_plugins._recover_to_live_retry(ctx, stop, expected_song="m0304", expected_difficulty="expert", catalog=None) is True
    assert (1254, 652) in clicks  # result_rewards "→下"+"步"
    assert (1258, 653) in clicks  # team_confirm "✅决定"
    assert (1059, 591) in clicks  # settings "✓决定"


def test_manual_device_offset_persists_without_clobbering_auto_calibration(tmp_path: Path) -> None:
    from maarhythm.config.game_profiles import load_calibration_profile, save_calibration_profile
    from maarhythm.config.models import GameId

    path = tmp_path / "holodori_adb_25bf97f.json"
    profile = load_calibration_profile(path=path, game=GameId.HOLODORI, profile_id="holodori_adb_25bf97f")
    applied, offset_ms = rhythm_plugins._apply_manual_offset_setting(profile, path, " -67.5 ")
    assert applied is True
    assert offset_ms == pytest.approx(-67.5)

    reloaded = load_calibration_profile(path=path, game=GameId.HOLODORI, profile_id="holodori_adb_25bf97f")
    assert reloaded.offset_ms == pytest.approx(-67.5)
    assert reloaded.manual_offset_raw == "-67.5"

    # Simulate subsequent auto-calibration refinement; leaving the same manual box string must not overwrite it.
    reloaded.offset_ms = -71.2
    save_calibration_profile(reloaded, path)
    applied2, offset_ms2 = rhythm_plugins._apply_manual_offset_setting(reloaded, path, "-67.5")
    assert applied2 is False
    assert offset_ms2 == pytest.approx(-71.2)

    # Clearing the input box keeps the latest auto-calibrated offset and clears manual_offset_raw.
    applied3, offset_ms3 = rhythm_plugins._apply_manual_offset_setting(reloaded, path, "")
    assert applied3 is False
    assert offset_ms3 == pytest.approx(-71.2)
    assert load_calibration_profile(path=path, game=GameId.HOLODORI, profile_id="holodori_adb_25bf97f").manual_offset_raw is None

    # Interface & pipeline options expose LiveDeviceOffset and enable AutoCalibrate by default.
    iface = json.loads((ASSETS_DIR / "interface.json").read_text(encoding="utf-8"))
    common = json.loads((ASSETS_DIR / "resource/base/pipeline/common_entry.json").read_text(encoding="utf-8"))
    assert "LiveDeviceOffset" in next(t for t in iface["task"] if t["name"] == "AutoLive")["option"]
    assert "LiveDeviceOffset" in next(t for t in iface["task"] if t["name"] == "AutoLiveVerified")["option"]
    assert iface["option"]["LiveAutoCalibrate"]["default_case"] == "Yes"
    vp_preset = next(p for p in iface["preset"] if p["name"] == "VerifiedPureAP")
    assert next(t for t in vp_preset["task"] if t["name"] == "AutoLiveVerified")["option"]["LiveAutoCalibrate"] == "Yes"
    assert common["AutoLiveCalibrationSettings"]["attach"]["auto_calibrate"] is True
    assert common["AutoLiveOffsetSettings"]["attach"]["manual_offset_ms"] == ""


def test_mid_song_slow_break_waits_for_stabilization_pauses_and_retries(tmp_path: Path, monkeypatch) -> None:
    import time
    import numpy as np
    from maarhythm.config.game_profiles import load_calibration_profile

    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "slowtest_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 100, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 1}]}),
        encoding="utf-8",
    )

    frame = np.zeros((720, 1600, 3), dtype=np.uint8)
    # Bright neutral white top-right pause button centroid around (1528, 48).
    frame[36:60, 1516:1540] = (245, 245, 245)

    clicks: list[tuple[int, int]] = []

    class _DoneJob:
        def wait(self):
            return self

    class _Ctrl:
        def post_click(self, x: int, y: int):
            clicks.append((x, y))
            return _DoneJob()

    ctrl = _Ctrl()
    ctx = type("Ctx", (), {"tasker": type("Tasker", (), {"controller": ctrl, "stopping": False})()})()

    attempts = {"n": 0}
    offsets_used: list[float] = []
    recoveries: list[str] = []

    class FakeCapture:
        def __init__(self, **kwargs):
            self.seq = 0
            self.emitted = 0

        def start(self):
            return None

        def close(self):
            return None

        def wait_for_frame(self, timeout_s=0.25, after_seq=0):
            if attempts["n"] == 1 and self.emitted < 24:
                self.emitted += 1
                self.seq = after_seq + 1
                pkt = type("Pkt", (), {"bgr": frame, "capture_ts_ms": float(self.emitted * 400)})()
                return self.seq, pkt
            time.sleep(0.02)
            return None

    class RecordingPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            attempts["n"] += 1
            offsets_used.append(round(kwargs["song_start_ms"] - 1000.0, 2))
            if attempts["n"] == 1:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if kwargs["stop_event"].is_set():
                        return type("Playback", (), {"dispatched_events": 20, "completed": False, "error": "aborted"})()
                    time.sleep(0.01)
                return type("Playback", (), {"dispatched_events": 20, "completed": True, "error": ""})()
            return type("Playback", (), {"dispatched_events": 100, "completed": True, "error": ""})()

    ocr_states = iter(
        [
            [("0", None)],  # before clicking pause
            [("暂停中", (720, 120, 120, 30)), ("重试", (740, 380, 120, 40))],
        ]
    )

    def _mock_detect_pill(bgr, game, *, highway_state=None, require_active_highway=True):
        # Emit persistent SLOW feedback so AdaptiveTimingController moves well past -35ms.
        return "slow"

    monkeypatch.setattr(rhythm_plugins, "AndroidDexFastCapture", FakeCapture)
    monkeypatch.setattr(rhythm_plugins, "extract_adb_target", lambda c: ("adb", "25bf97f"))
    monkeypatch.setattr(rhythm_plugins, "resolve_cap_dex_path", lambda: tmp_path / "cap.dex")
    monkeypatch.setattr(rhythm_plugins, "detect_highway_state", lambda bgr, spec: "active")
    monkeypatch.setattr("maarhythm.rhythm.live_feedback.detect_fast_slow_badge", _mock_detect_pill)
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", RecordingPlayer)
    monkeypatch.setattr(RhythmAutoPlayAction, "_visual_sync_song_start", staticmethod(lambda **kw: ChartSync(1000.0, 1600, 720, 1.0, 1.0)))
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1600), rhythm_plugins.LiveResult(state="live")))
    monkeypatch.setattr(rhythm_plugins, "grab_controller_frame", lambda c: frame)
    monkeypatch.setattr(rhythm_plugins, "extract_ocr_entries", lambda ctx, img, node="OcrFullScreen": next(ocr_states, [("重试", (740, 380, 120, 40))]))
    monkeypatch.setattr(rhythm_plugins, "_wait_for_result", lambda *a, **kw: rhythm_plugins.LiveResult(state="result", verified=True, perfect=100))
    monkeypatch.setattr(rhythm_plugins, "_recover_to_live_retry", lambda *a, **kw: recoveries.append(kw["expected_song"]) or True)

    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "slowtest",
            "difficulty": "expert",
            "play_mode": "strict_ap",
            "profile_dir": str(tmp_path),
            "charts_dir": str(tmp_path / "charts"),
            "sync_mode": "visual",
            "verify_result": True,
            "ap_break_settle_quiet_s": 0.05,
            "ap_break_settle_max_s": 0.30,
        }
    )
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param))
    assert len(offsets_used) == 2
    assert offsets_used[0] == pytest.approx(0.0)
    assert offsets_used[1] <= -40.0
    assert any(x > 1400 and y < 100 for x, y in clicks)
    assert recoveries == ["slowtest"]
    saved = load_calibration_profile(path=tmp_path / "holodori_adb_25bf97f.json", game=rhythm_plugins.GameId.HOLODORI, profile_id="holodori_adb_25bf97f")
    assert saved.offset_ms <= -40.0


def test_strict_ap_auto_retries_on_non_ap_even_with_zero_offset_delta(tmp_path: Path, monkeypatch) -> None:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "retryap_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 100, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 1}]}),
        encoding="utf-8",
    )

    class RecordingPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            return type("Playback", (), {"dispatched_events": 100, "completed": True, "error": ""})()

    results = iter(
        [
            rhythm_plugins.LiveResult(state="result", verified=True, perfect=99, great=1, good=0, bad=0, miss=0, fast=0, slow=0),
            rhythm_plugins.LiveResult(state="result", verified=True, perfect=100, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
        ]
    )
    recoveries: list[str] = []
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", RecordingPlayer)
    monkeypatch.setattr(RhythmAutoPlayAction, "_visual_sync_song_start", staticmethod(lambda **kw: ChartSync(1000.0, 1600, 720, 1.0, 1.0)))
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1600), rhythm_plugins.LiveResult(state="live")))
    monkeypatch.setattr(rhythm_plugins, "_wait_for_result", lambda *a, **kw: next(results))
    monkeypatch.setattr(rhythm_plugins, "_recover_to_live_retry", lambda *a, **kw: recoveries.append(kw["expected_song"]) or True)

    ctx = _FakeContext(_FakeController(image=object()))
    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "retryap",
            "difficulty": "expert",
            "play_mode": "strict_ap",
            "profile_id": "zero_delta",
            "profile_dir": str(tmp_path),
            "charts_dir": str(tmp_path / "charts"),
            "sync_mode": "visual",
            "verify_result": True,
            "auto_calibrate": False,
        }
    )
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param))
    assert recoveries == ["retryap"]


def test_reward_summary_close_and_result_fc_banner_guard(monkeypatch) -> None:
    import numpy as np

    # Build a 20:9 reward_summary frame (1610x720) with the cyan circular close icon at (1247, 103).
    frame = np.full((720, 1610, 3), 240, dtype=np.uint8)
    frame[88:119, 1232:1263] = (235, 195, 45)  # BGR cyan circle
    cx, cy = rhythm_plugins._find_reward_summary_close_button(frame)
    assert abs(cx - 1247) <= 3
    assert abs(cy - 103) <= 3

    # FULL COMBO! banner on result prevents false AP even if minor judgment is misread, and banner_ap reflects it.
    res = rhythm_plugins.parse_live_result(
        ["PERFECT 1122", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0", "FULL COMBO!"]
    )
    assert res.state == "result"
    assert res.verified is True
    assert res.banner_ap is False
    assert res.all_perfect is False


def test_project_aspect_point_scales_across_aspect_ratios() -> None:
    from maarhythm.rhythm.highway import project_aspect_point

    # 16:9 baseline (1280x720) & 20:9 / 20.1:9 (1600x720, 1610x720)
    assert project_aspect_point("center", 0.0, 634.0, 1280, 720) == (640, 634)
    assert project_aspect_point("right", 135.0, 57.4, 1600, 720) == (1465, 57)
    assert project_aspect_point("right", 265.0, 652.0, 1610, 720) == (1345, 652)
    # 21:9 1080p (2520x1080 -> 1.5x vertical UI scale)
    assert project_aspect_point("center", 442.0, 103.0, 2520, 1080) == (1923, 154)
    # 4:3 (1024x768 -> 0.8x width scale vertically centered by +96px)
    assert project_aspect_point("center", 0.0, 360.0, 1024, 768) == (512, 384)
    assert project_aspect_point("left", 100.0, 0.0, 1024, 768) == (80, 96)


def test_recover_to_live_retry_clicks_split_next_on_result_rewards(monkeypatch) -> None:
    import numpy as np

    clicks: list[tuple[int, int]] = []
    ocr_pages = iter(
        [
            [("游戏结果", (120, 40, 120, 36)), ("分数奖励", (240, 80, 120, 40)), ("步", (1358, 634, 17, 18))],
            [
                ("EASY", (200, 500, 60, 30)),
                ("NORMAL", (300, 500, 70, 30)),
                ("HARD", (400, 500, 60, 30)),
                ("EXPERT", (500, 500, 70, 30)),
                ("决定", (1300, 632, 90, 40)),
            ],
            [("小队总分", (140, 200, 120, 40)), ("开始演出", (1218, 633, 100, 40))],
            [("SCORE", (200, 30, 80, 30)), ("LIFE", (1200, 30, 60, 30))],
        ]
    )
    frame = np.zeros((720, 1600, 3), dtype=np.uint8)
    monkeypatch.setattr(rhythm_plugins, "grab_controller_frame", lambda *a, **kw: frame)
    monkeypatch.setattr(rhythm_plugins, "extract_ocr_entries", lambda *a, **kw: next(ocr_pages))
    monkeypatch.setattr(rhythm_plugins, "_click_context_point", lambda ctx, x, y: clicks.append((x, y)))

    ctx = _FakeContext(_FakeController(image=frame))
    ok = rhythm_plugins._recover_to_live_retry(
        context=ctx,
        stop=rhythm_plugins._TaskStop(ctx),
        expected_song="",
        expected_difficulty="",
        timeout_s=5.0,
    )
    assert ok is True
    assert clicks[0] == (1366, 643)
    assert clicks[1] == (1345, 652)
    assert clicks[2] == (1268, 653)


def test_autoplay_retries_on_lateness_abort_or_mid_song_no_life(tmp_path: Path, monkeypatch) -> None:
    from maarhythm.rhythm.result import LiveResult

    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "lateap_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 1, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 2}]}),
        encoding="utf-8",
    )

    attempts = {"n": 0}

    class LateThenPassPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return type(
                    "Playback",
                    (),
                    {"dispatched_events": 10, "completed": False, "error": "Event 'unnamed-100' is 83.6 ms late"},
                )()
            return type("Playback", (), {"dispatched_events": 10, "completed": True, "error": ""})()

    recoveries: list[str] = []
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", LateThenPassPlayer)
    monkeypatch.setattr(
        RhythmAutoPlayAction,
        "_visual_sync_song_start",
        staticmethod(lambda **kw: ChartSync(1000.0, 1610, 720, 1.0, 1.0)),
    )
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1610), LiveResult(state="live")))
    monkeypatch.setattr(
        rhythm_plugins,
        "_capture_ocr_state",
        lambda *a, **kw: (None, [], LiveResult(state="no_life")),
    )
    monkeypatch.setattr(
        rhythm_plugins,
        "_wait_for_result",
        lambda *a, **kw: LiveResult(state="result", verified=True, perfect=1, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
    )
    monkeypatch.setattr(
        rhythm_plugins,
        "_recover_to_live_retry",
        lambda *a, **kw: recoveries.append(kw["expected_song"]) or True,
    )

    ctx = _FakeContext(_FakeController(image=object()))
    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "lateap",
            "difficulty": "expert",
            "play_mode": "strict_ap",
            "profile_id": "late_prof",
            "profile_dir": str(tmp_path),
            "charts_dir": str(tmp_path / "charts"),
            "sync_mode": "visual",
            "verify_result": True,
            "auto_calibrate": False,
        }
    )
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param))
    assert attempts["n"] == 2
    assert recoveries == ["lateap"]


def test_analyze_playback_diagnostics_pinpoints_jitter_and_disconnects() -> None:
    from maarhythm.rhythm.diagnostics import analyze_playback_diagnostics
    from maarhythm.rhythm.player import PlaybackEventTiming
    from maarhythm.rhythm.result import LiveResult

    # 1. ADB touch RTT spike (like v0.4.6 79.8ms ack spike causing unnamed-100 late abort)
    diag_ack = analyze_playback_diagnostics(
        timings=[
            PlaybackEventTiming("n1", "down", 100.0, 102.0, 106.0),
            PlaybackEventTiming("unnamed-99", "down", 200.0, 203.0, 282.8),
        ],
        playback_error="Event 'unnamed-100' is 83.6 ms late",
        capture_stats={"fps": 8.0, "max_gap_ms": 140.0, "stalls": 0.0},
    )
    assert diag_ack.root_cause == "adb_touch_jitter"
    assert diag_ack.severity == "error"
    assert diag_ack.worst_ack_note_id == "unnamed-99"
    assert diag_ack.ack_max_ms >= 79.0

    # 2. Capture stream EOF disconnect
    diag_disc = analyze_playback_diagnostics(
        timings=[PlaybackEventTiming("n1", "down", 100.0, 101.0, 104.0)],
        capture_stats={"fps": 7.5, "max_gap_ms": 950.0, "stalls": 1.0},
        capture_error="ADB fast-capture stream EOF",
    )
    assert diag_disc.root_cause == "adb_disconnect"
    assert diag_disc.capture_stalls == 1

    # 3. Clean stable AP run vs bidirectional timing jitter
    diag_ok = analyze_playback_diagnostics(
        timings=[PlaybackEventTiming("n1", "down", 100.0, 101.5, 105.0)],
        capture_stats={"fps": 8.0, "max_gap_ms": 135.0, "stalls": 0.0},
        phase_spread_ms=3.2,
        result=LiveResult(state="result", verified=True, perfect=1122, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
    )
    assert diag_ok.root_cause == "stable"
    assert diag_ok.severity == "ok"

    diag_bi = analyze_playback_diagnostics(
        timings=[PlaybackEventTiming("n1", "down", 100.0, 101.0, 104.0)],
        live_feedback_stats={"fast_detections": 1, "slow_detections": 2},
    )
    assert diag_bi.root_cause == "bidirectional_timing_jitter"
    assert diag_bi.bidirectional_jitter is True


def test_calibration_benchmark_requires_ap_and_saves_converged_offset(tmp_path: Path, monkeypatch) -> None:
    from maarhythm.config.game_profiles import load_calibration_profile
    from maarhythm.rhythm.result import LiveResult

    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "m0303_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 1000, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 2}]}),
        encoding="utf-8",
    )

    attempts = {"n": 0}

    class CalibPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            attempts["n"] += 1
            return type("Playback", (), {"dispatched_events": 100, "completed": True, "error": ""})()

    # Attempt 1: 10 SLOW -> adjusts offset; Attempt 2: 1 GREAT (not AP) -> must retry; Attempt 3: 1000/1000 AP -> succeeds!
    results = iter(
        [
            LiveResult(state="result", verified=True, perfect=990, great=10, good=0, bad=0, miss=0, fast=0, slow=10),
            LiveResult(state="result", verified=True, perfect=999, great=1, good=0, bad=0, miss=0, fast=0, slow=0),
            LiveResult(state="result", verified=True, perfect=1000, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
        ]
    )
    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", CalibPlayer)
    monkeypatch.setattr(
        RhythmAutoPlayAction,
        "_visual_sync_song_start",
        staticmethod(lambda **kw: ChartSync(1000.0, 1600, 720, 1.0, 1.0)),
    )
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1600), LiveResult(state="live")))
    monkeypatch.setattr(rhythm_plugins, "_wait_for_result", lambda *a, **kw: next(results))
    monkeypatch.setattr(rhythm_plugins, "_recover_to_live_retry", lambda *a, **kw: True)

    ctx = _FakeContext(_FakeController(image=object()))
    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "m0303",
            "difficulty": "expert",
            "profile_id": "calib_bench",
            "profile_dir": str(tmp_path),
            "charts_dir": str(tmp_path / "charts"),
            "sync_mode": "visual",
            "verify_result": True,
            "calibration_only": True,
            "calibration_require_ap": True,
        }
    )
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="CalibrateDevicePlay", custom_action_param=param)) is True
    assert attempts["n"] == 3
    saved = load_calibration_profile(path=tmp_path / "calib_bench.json", game=GameId.HOLODORI, profile_id="calib_bench")
    assert saved.offset_ms < -5.0


def test_cross_game_resource_mismatch_gives_explicit_switch_hint(tmp_path: Path, monkeypatch, capsys) -> None:
    chart_dir = tmp_path / "charts"
    (chart_dir / "holodori").mkdir(parents=True)
    (chart_dir / "holodori" / "catalog.csv").write_text(
        "song_id,title_ja,title_en,expert_level,expert_combo,expert_available\n"
        "m0383,微熱,slight fever,26,680,True\n",
        encoding="utf-8",
    )
    (chart_dir / "holodori" / "m0383_expert.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        rhythm_plugins,
        "_song_screen",
        lambda ctx, **kw: ([("slight fever", (332, 298, 163, 31)), ("EXPERT", (1232, 652, 72, 19))], (720, 1610), rhythm_plugins.LiveResult(state="song_select")),
    )
    ctx = _FakeContext(_FakeController(image=object()))
    param = json.dumps({"game": "bandori", "charts_dir": str(chart_dir), "sync_mode": "visual"})
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param)) is False
    out = capsys.readouterr().out
    assert "BanG Dream!" in out and "hololive Dreams" in out and "m0383" in out


@pytest.mark.parametrize(
    ("usb_mode", "expect_feedback", "expect_preview_toggle"),
    [
        ("standard", True, []),
        ("lightweight", True, [True, False]),
        ("ultra_lightweight", False, [True, False]),
    ],
)
def test_usb_lightweight_modes_control_live_view_and_feedback(
    tmp_path: Path,
    monkeypatch,
    capsys,
    usb_mode: str,
    expect_feedback: bool,
    expect_preview_toggle: list[bool],
) -> None:
    from maarhythm.rhythm.result import LiveResult

    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "usblite_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 1, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 2}]}),
        encoding="utf-8",
    )

    preview_calls: list[bool] = []
    monkeypatch.setattr(rhythm_plugins, "_set_live_view_paused", lambda paused: preview_calls.append(bool(paused)))

    class RecordingPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            return type("Playback", (), {"dispatched_events": 1, "completed": True, "error": ""})()

    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", RecordingPlayer)
    monkeypatch.setattr(
        RhythmAutoPlayAction,
        "_visual_sync_song_start",
        staticmethod(lambda **kw: ChartSync(1000.0, 1600, 720, 1.0, 1.0)),
    )
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1600), LiveResult(state="live")))
    monkeypatch.setattr(
        rhythm_plugins,
        "_wait_for_result",
        lambda *a, **kw: LiveResult(state="result", verified=True, perfect=1, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
    )

    ctx = _FakeContext(_FakeController(image=object()))
    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "usblite",
            "difficulty": "expert",
            "play_mode": "strict_ap",
            "usb_mode": usb_mode,
            "profile_id": "usb_prof",
            "profile_dir": str(tmp_path),
            "charts_dir": str(tmp_path / "charts"),
            "sync_mode": "visual",
            "verify_result": True,
        }
    )
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param)) is True
    assert preview_calls == expect_preview_toggle
    out = capsys.readouterr().out
    marker = "[MaaRhythm Live] "
    payload = json.loads(next(line[len(marker):] for line in reversed(out.splitlines()) if line.startswith(marker)))
    assert payload["usb_mode"] == usb_mode
    if expect_feedback:
        assert payload["live_timing_feedback"]["enabled"] is True
    else:
        assert "live_timing_feedback" not in payload


def test_task_pause_and_resume_during_autoplay(tmp_path: Path, monkeypatch) -> None:
    from maarhythm.rhythm.result import LiveResult

    pause_flag = tmp_path / "pause_test.flag"
    monkeypatch.setenv("MAARHYTHM_PAUSE_FLAG", str(pause_flag))
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "pauseap_expert.json").write_text(
        json.dumps({"laneCount": 6, "expected_combo": 1, "notes": [{"id": "1", "type": "tap", "timeMs": 200, "lane": 2}]}),
        encoding="utf-8",
    )

    attempts = {"n": 0}
    game_paused = {"called": 0}

    class PausingPlayer:
        def __init__(self, backend):
            pass

        def play_chart(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                pause_flag.write_text("paused", encoding="utf-8")
                stop_ev = kwargs["stop_event"]
                # Wait briefly for pause-watch thread to fire, then unpause on pause call.
                import time as _t

                deadline = _t.monotonic() + 2.0
                while _t.monotonic() < deadline and not stop_ev.is_set():
                    _t.sleep(0.05)
                return type("Playback", (), {"dispatched_events": 0, "completed": False, "error": "Stopped by stop_event"})()
            return type("Playback", (), {"dispatched_events": 1, "completed": True, "error": ""})()

    def fake_pause_game(*a, **kw):
        game_paused["called"] += 1
        pause_flag.unlink(missing_ok=True)
        return True

    monkeypatch.setattr(rhythm_plugins, "RhythmAutoPlayer", PausingPlayer)
    monkeypatch.setattr(rhythm_plugins, "_pause_live_for_retry", fake_pause_game)
    monkeypatch.setattr(rhythm_plugins, "_recover_to_live_retry", lambda *a, **kw: True)
    monkeypatch.setattr(
        RhythmAutoPlayAction,
        "_visual_sync_song_start",
        staticmethod(lambda **kw: ChartSync(1000.0, 1600, 720, 1.0, 1.0)),
    )
    monkeypatch.setattr(rhythm_plugins, "_song_screen", lambda ctx, **kw: ([], (720, 1600), LiveResult(state="live")))
    monkeypatch.setattr(
        rhythm_plugins,
        "_wait_for_result",
        lambda *a, **kw: LiveResult(state="result", verified=True, perfect=1, great=0, good=0, bad=0, miss=0, fast=0, slow=0),
    )

    ctx = _FakeContext(_FakeController(image=object()))
    param = json.dumps(
        {
            "game": "holodori",
            "song_id": "pauseap",
            "difficulty": "expert",
            "play_mode": "strict_ap",
            "profile_id": "pause_prof",
            "profile_dir": str(tmp_path),
            "charts_dir": str(chart_dir.parent),
            "sync_mode": "visual",
            "verify_result": True,
            "max_retries": 0,  # Prove pause/resume does NOT consume retry budget
            "auto_retry_no_life": False,
        }
    )
    assert RhythmAutoPlayAction().run(ctx, CustomAction.RunArg(node_name="AutoLivePlay", custom_action_param=param)) is True
    assert game_paused["called"] == 1
    assert attempts["n"] == 2
