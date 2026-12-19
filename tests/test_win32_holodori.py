"""Offline unit and E2E tests for hololive Dreams PC (Steam Win32) support."""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import (
    ANDROID_KEYCODE_BACK,
    VK_ESCAPE,
    GameId,
    HumanizationConfig,
    KeyActionKind,
    KeyboardMapping,
    parse_key_spec,
)
from maarhythm.maa_plugins.rhythm_plugins import (
    FastSlowCalibratorAction,
    RhythmAutoPlayAction,
)
from maarhythm.maa_plugins.runtime import CustomAction
from maarhythm.maa_plugins.story_plugins import StoryStepAction
from maarhythm.rhythm.ir import (
    FlickDirection,
    NormalizedChart,
    NormalizedNote,
    NoteType,
    SlidePoint,
)
from maarhythm.rhythm.keyboard_scheduler import (
    KeyEvent,
    MaaControllerKeyboardBackend,
    RecordingKeyboardBackend,
    compile_key_events,
    map_lane_to_key_index,
)
from maarhythm.rhythm.player import KeyboardAutoPlayer
from tools.validate_assets import ASSETS_DIR, SCHEMAS_DIR, validate_all
from tools.win32_helper import (
    Win32WindowInfo,
    check_window_display,
    filter_matching_windows,
)


class _FakeClock:
    def __init__(self, start_ms: float = 1000.0) -> None:
        self.now_ms = start_ms

    def __call__(self) -> float:
        return self.now_ms

    def sleep(self, sec: float) -> None:
        self.now_ms += max(0.0, sec * 1000.0)


@dataclass
class _FakeJob:
    result: object = None

    def wait(self) -> "_FakeJob":
        return self

    def get(self) -> object:
        return self.result


@dataclass
class _FakeOcrItem:
    text: str
    box: tuple[int, int, int, int] = (0, 0, 100, 40)


@dataclass
class _FakeRecoDetail:
    hit: bool
    all_results: list[_FakeOcrItem]


class _Win32FakeController:
    def __init__(self) -> None:
        self._image = object()
        self.clicks: list[tuple[int, int]] = []
        self.touches: list[tuple[str, int, int | None, int | None]] = []
        self.clicked_keys: list[int] = []
        self.key_events: list[tuple[str, int]] = []

    def post_click(self, x: int, y: int) -> _FakeJob:
        self.clicks.append((x, y))
        return _FakeJob()

    def post_click_key(self, key: int) -> _FakeJob:
        self.clicked_keys.append(key)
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


class _FakeTasker:
    def __init__(self, controller: _Win32FakeController) -> None:
        self.controller = controller


class _FakeContext:
    def __init__(
        self,
        controller: _Win32FakeController,
        ocr_items: list[_FakeOcrItem] | None = None,
    ) -> None:
        self.tasker = _FakeTasker(controller)
        self.ocr_items = ocr_items or []
        self.overrides: list[tuple[str, list[str]]] = []

    def run_recognition(self, entry: str, image: object, pipeline_override: dict | None = None) -> _FakeRecoDetail:
        return _FakeRecoDetail(hit=bool(self.ocr_items), all_results=self.ocr_items)

    def override_next(self, node_name: str, next_list: list[str]) -> bool:
        self.overrides.append((node_name, next_list))
        return True


def _assert_keys_balanced(events: list) -> None:
    held: set[int] = set()
    last_time = -1.0
    for ev in events:
        assert ev.time_ms >= last_time
        last_time = ev.time_ms
        if ev.kind == KeyActionKind.DOWN:
            assert ev.keycode not in held, f"Double DOWN on key 0x{ev.keycode:X} at {ev.time_ms}ms"
            held.add(ev.keycode)
        else:
            assert ev.keycode in held, f"Orphan UP on key 0x{ev.keycode:X} at {ev.time_ms}ms"
            held.remove(ev.keycode)
    assert held == set(), f"Keys still held at end: {held}"


def test_keyboard_mapping_parsing_and_validation() -> None:
    default_map = KeyboardMapping()
    assert default_map.lane_keys == (0x53, 0x44, 0x46, 0x4A, 0x4B, 0x4C)
    assert default_map.back_vk_code == VK_ESCAPE

    custom = KeyboardMapping.from_key_spec("d, f, g, h, j, k")
    assert custom.lane_keys == (ord("D"), ord("F"), ord("G"), ord("H"), ord("J"), ord("K"))

    mixed = parse_key_spec("A, 0x53, 68, SPACE, LEFT, RIGHT")
    assert mixed == (ord("A"), 0x53, 68, 0x20, 0x25, 0x27)

    with pytest.raises(ValueError, match="Duplicate"):
        KeyboardMapping.from_key_spec("S,S,F,J,K,L")
    with pytest.raises(ValueError, match="Unsupported"):
        parse_key_spec("S,D,BADKEY,J,K,L")


def test_map_lane_to_key_index_supports_6_and_12_sublanes() -> None:
    assert [map_lane_to_key_index(float(i), 6, 6) for i in range(6)] == [0, 1, 2, 3, 4, 5]
    assert [map_lane_to_key_index(float(i), 12, 6) for i in range(12)] == [
        0,
        0,
        1,
        1,
        2,
        2,
        3,
        3,
        4,
        4,
        5,
        5,
    ]


def test_compile_key_events_tap_hold_slide_directional_flick_and_overlap() -> None:
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="win32_spec",
        difficulty="expert",
        lane_count=6,
        notes=[
            NormalizedNote(note_id="tap1", note_type=NoteType.TAP, start_ms=100.0, lane=0.0),
            NormalizedNote(
                note_id="hold1",
                note_type=NoteType.HOLD,
                start_ms=200.0,
                end_ms=450.0,
                lane=1.0,
            ),
            # Overlapping tap on same key while hold1 is active: must be ref-counted cleanly.
            NormalizedNote(note_id="overlap_tap", note_type=NoteType.TAP, start_ms=300.0, lane=1.0),
            NormalizedNote(
                note_id="flick_r",
                note_type=NoteType.DIRECTIONAL_FLICK,
                start_ms=600.0,
                lane=2.0,
                flick_dir=FlickDirection.RIGHT,
            ),
            NormalizedNote(
                note_id="flick_l",
                note_type=NoteType.DIRECTIONAL_FLICK,
                start_ms=800.0,
                lane=2.0,
                flick_dir=FlickDirection.LEFT,
            ),
            NormalizedNote(
                note_id="slide1",
                note_type=NoteType.SLIDE,
                start_ms=1000.0,
                end_ms=1300.0,
                lane=0.0,
                end_lane=3.0,
                waypoints=[
                    SlidePoint(time_ms=1000.0, lane=0.0),
                    SlidePoint(time_ms=1300.0, lane=3.0),
                ],
            ),
        ],
    )
    mapping = KeyboardMapping()
    events = compile_key_events(chart, mapping)
    _assert_keys_balanced(events)

    # Check directional flick order: RIGHT hits lane 2 ('F') then lane 3 ('J').
    flick_r_downs = [ev for ev in events if ev.kind == KeyActionKind.DOWN and 600.0 <= ev.time_ms < 700.0]
    assert [ev.keycode for ev in flick_r_downs] == [ord("F"), ord("J")]

    # LEFT hits lane 2 ('F') then lane 1 ('D').
    flick_l_downs = [ev for ev in events if ev.kind == KeyActionKind.DOWN and 800.0 <= ev.time_ms < 900.0]
    assert [ev.keycode for ev in flick_l_downs] == [ord("F"), ord("D")]

    # Slide from lane 0 to 3 traverses intermediate lanes S -> D -> F -> J with overlap.
    slide_downs = [ev for ev in events if ev.kind == KeyActionKind.DOWN and ev.time_ms >= 1000.0]
    assert [ev.keycode for ev in slide_downs] == [ord("S"), ord("D"), ord("F"), ord("J")]

    # Ensure outgoing slide key releases AFTER incoming key presses (slide_overlap_ms).
    d_down = next(ev.time_ms for ev in events if ev.time_ms >= 1000.0 and ev.keycode == ord("D") and ev.kind == KeyActionKind.DOWN)
    s_up = next(ev.time_ms for ev in events if ev.time_ms >= 1000.0 and ev.keycode == ord("S") and ev.kind == KeyActionKind.UP)
    assert s_up > d_down


def test_compile_key_events_clamps_jack_taps_and_is_seeded() -> None:
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="jack",
        difficulty="expert",
        lane_count=6,
        notes=[
            NormalizedNote(note_id="j1", note_type=NoteType.TAP, start_ms=100.0, lane=4.0),
            NormalizedNote(note_id="j2", note_type=NoteType.TAP, start_ms=115.0, lane=4.0),
        ],
    )
    mapping = KeyboardMapping(tap_hold_ms=30.0)
    events = compile_key_events(chart, mapping)
    _assert_keys_balanced(events)
    downs = [ev for ev in events if ev.kind == KeyActionKind.DOWN]
    assert len(downs) == 2

    hum = HumanizationConfig(enabled=True, timing_jitter_ms=8.0, position_jitter_px=5, seed=7)
    run_a = compile_key_events(chart, mapping, humanization=hum)
    run_b = compile_key_events(chart, mapping, humanization=hum)
    assert run_a == run_b


def test_repeated_short_flicks_keep_separate_keyboard_down_edges() -> None:
    chart = NormalizedChart(GameId.HOLODORI, "flicks", "expert", 6, [
        NormalizedNote("f1", NoteType.FLICK, 100.0, 2, flick_dir=FlickDirection.RIGHT),
        NormalizedNote("f2", NoteType.FLICK, 125.0, 2, flick_dir=FlickDirection.RIGHT),
    ])
    events = compile_key_events(chart, KeyboardMapping())
    _assert_keys_balanced(events)
    assert [(event.note_id, event.keycode, event.time_ms) for event in events if event.kind == KeyActionKind.DOWN] == [
        ("f1", ord("F"), 100.0), ("f1", ord("J"), 118.0),
        ("f2", ord("F"), 125.0), ("f2", ord("J"), 143.0),
    ]
    first_primary_release = next(
        event.time_ms for event in events if event.kind == KeyActionKind.UP and event.keycode == ord("F")
    )
    assert 118.0 < first_primary_release < 125.0


def test_strict_flick_reports_neighbor_conflict_without_breaking_hold() -> None:
    chart = NormalizedChart(GameId.HOLODORI, "collision", "expert", 6, [
        NormalizedNote("hold", NoteType.HOLD, 100.0, 3, 500.0),
        NormalizedNote("flick", NoteType.FLICK, 200.0, 2, flick_dir=FlickDirection.RIGHT),
    ])
    mapping = KeyboardMapping()
    with pytest.raises(ValueError, match="[Ff]lick.*flick.*hold"):
        compile_key_events(chart, mapping, require_distinct_flicks=True)
    events = compile_key_events(chart, mapping)
    _assert_keys_balanced(events)
    assert [(event.kind, event.time_ms) for event in events if event.keycode == ord("J")] == [
        (KeyActionKind.DOWN, 100.0), (KeyActionKind.UP, 500.0),
    ]


def test_player_posts_a_chord_before_waiting_and_reports_job_status() -> None:
    clock = _FakeClock()
    calls = []

    class Job:
        def __init__(self, key: int, *, succeeded: bool = True) -> None:
            self.key = key
            self.succeeded = succeeded

        def wait(self) -> None:
            calls.append(("wait", self.key, clock()))
            clock.sleep(0.007)

    class Controller:
        def post_key_down(self, key: int) -> Job:
            calls.append(("down", key, clock()))
            return Job(key, succeeded=key != ord("D"))

        def post_key_up(self, key: int) -> Job:
            calls.append(("up", key, clock()))
            return Job(key)

    events = [KeyEvent(0.0, KeyActionKind.DOWN, ord(key), lane, key) for lane, key in enumerate("SDF")]
    timings = []
    player = KeyboardAutoPlayer(MaaControllerKeyboardBackend(Controller()), clock_ms=clock, sleep_fn=clock.sleep)
    result = player.play_events(events, song_start_ms=1000.0, timing_callback=timings.append)

    assert calls[:3] == [("down", ord(key), 1000.0) for key in "SDF"]
    assert calls[3:6] == [("wait", ord(key), 1000.0 + lane * 7.0) for lane, key in enumerate("SDF")]
    assert {key for action, key, _ in calls[6:] if action == "up"} == set(map(ord, "SDF"))
    assert not result.completed and result.aborted
    assert result.dispatched_events == 3
    assert [(timing.note_id, timing.target_ms, timing.posted_ms, timing.ack_ms, bool(timing.error)) for timing in timings] == [
        ("S", 1000.0, 1000.0, 1007.0, False),
        ("D", 1000.0, 1000.0, 1014.0, True),
        ("F", 1000.0, 1000.0, 1021.0, False),
    ]


def test_playback_can_reject_stale_events_without_posting() -> None:
    clock = _FakeClock()
    backend = RecordingKeyboardBackend()
    player = KeyboardAutoPlayer(backend, clock_ms=clock, sleep_fn=clock.sleep)
    result = player.play_events(
        [KeyEvent(1.0, KeyActionKind.DOWN, ord("S"), 0, "late")],
        song_start_ms=980.0,
        max_lateness_ms=5.0,
    )
    assert not result.completed and result.aborted
    assert "late" in result.error
    assert backend.events == []


def test_keyboard_autoplayer_completes_and_releases_on_error_or_stop() -> None:
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="mini",
        difficulty="expert",
        lane_count=6,
        notes=[
            NormalizedNote(note_id="n1", note_type=NoteType.HOLD, start_ms=10.0, end_ms=80.0, lane=0.0),
            NormalizedNote(note_id="n2", note_type=NoteType.TAP, start_ms=30.0, lane=5.0),
        ],
    )
    mapping = KeyboardMapping()
    clock = _FakeClock()
    backend = RecordingKeyboardBackend()
    player = KeyboardAutoPlayer(backend=backend, clock_ms=clock, sleep_fn=clock.sleep)

    result = player.play_chart(chart, mapping)
    assert result.completed is True
    assert result.aborted is False
    assert backend.active_keys == set()
    assert len(backend.events) == 4

    class _ExplodingKeyboardBackend(RecordingKeyboardBackend):
        def __init__(self) -> None:
            super().__init__()
            self._calls = 0

        def key_down(self, keycode: int) -> None:
            self._calls += 1
            super().key_down(keycode)
            if self._calls == 2:
                raise RuntimeError("injected Win32 key error")

    exploding = _ExplodingKeyboardBackend()
    clock2 = _FakeClock()
    res_err = KeyboardAutoPlayer(backend=exploding, clock_ms=clock2, sleep_fn=clock2.sleep).play_chart(
        chart, mapping
    )
    assert res_err.completed is False
    assert res_err.aborted is True
    assert "injected Win32 key error" in res_err.error
    assert exploding.active_keys == set()

    stop = threading.Event()
    stop.set()
    stopped_backend = RecordingKeyboardBackend()
    res_stop = KeyboardAutoPlayer(backend=stopped_backend, clock_ms=clock, sleep_fn=clock.sleep).play_chart(
        chart, mapping, stop_event=stop
    )
    assert res_stop.completed is False
    assert res_stop.aborted is True
    assert stopped_backend.active_keys == set()


def test_story_step_uses_vk_escape_on_win32_and_android_back_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctrl_win32 = _Win32FakeController()
    ctx_win32 = _FakeContext(ctrl_win32, ocr_items=[])
    action = StoryStepAction()

    # With stuck_frame_limit=2: attempt 1 (frame 2) taps safe corner; attempt 2 (frame 4) emits 'back'.
    for _ in range(4):
        action.run(
            ctx_win32,
            CustomAction.RunArg(
                node_name="StoryStepCustom",
                custom_action_param=json.dumps(
                    {
                        "game": "holodori",
                        "platform_mode": "win32",
                        "policy": {"stuck_frame_limit": 2},
                        "observation": {"frame_hash": "stuck_pc"},
                    }
                ),
            ),
        )
    assert ctrl_win32.clicked_keys == [VK_ESCAPE]

    # Auto-detect Win32 via PI_CONTROLLER when platform_mode is omitted.
    ctrl_env = _Win32FakeController()
    ctx_env = _FakeContext(ctrl_env, ocr_items=[])
    monkeypatch.setenv("PI_CONTROLLER", "HolodoriWin32")
    action_env = StoryStepAction()
    for _ in range(4):
        action_env.run(
            ctx_env,
            CustomAction.RunArg(
                node_name="StoryStepCustom",
                custom_action_param=json.dumps(
                    {
                        "game": "holodori",
                        "policy": {"stuck_frame_limit": 2},
                        "observation": {"frame_hash": "stuck_env"},
                    }
                ),
            ),
        )
    assert ctrl_env.clicked_keys == [VK_ESCAPE]

    # Android controller stays on Android KEYCODE_BACK (4).
    monkeypatch.setenv("PI_CONTROLLER", "AndroidAdb")
    ctrl_adb = _Win32FakeController()
    ctx_adb = _FakeContext(ctrl_adb, ocr_items=[])
    action_adb = StoryStepAction()
    for _ in range(4):
        action_adb.run(
            ctx_adb,
            CustomAction.RunArg(
                node_name="StoryStepCustom",
                custom_action_param=json.dumps(
                    {
                        "game": "holodori",
                        "policy": {"stuck_frame_limit": 2},
                        "observation": {"frame_hash": "stuck_adb"},
                    }
                ),
            ),
        )
    assert ctrl_adb.clicked_keys == [ANDROID_KEYCODE_BACK]


def test_rhythm_plugins_win32_keyboard_dispatch_and_pc_profile_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_CONTROLLER", "HolodoriWin32")
    ctrl = _Win32FakeController()
    judgment_lines = ("PERFECT 100", "GREAT 24", "GOOD 0", "BAD 0", "MISS 0", "FAST 20 SLOW 4")
    ctx = _FakeContext(ctrl, ocr_items=[_FakeOcrItem(line) for line in judgment_lines])

    cal = FastSlowCalibratorAction()
    assert cal.run(
        ctx,
        CustomAction.RunArg(
            node_name="CalibrateFastSlowEntry",
            custom_action_param=json.dumps(
                {
                    "game": "holodori",
                    "platform_mode": "win32",
                    "profile_dir": str(tmp_path),
                }
            ),
        ),
    )
    pc_profile = tmp_path / "holodori_pc_default.json"
    assert pc_profile.is_file()
    assert not (tmp_path / "holodori_default.json").exists()

    short_charts = tmp_path / "charts" / "holodori"
    short_charts.mkdir(parents=True)
    (short_charts / "pc_mini_expert.json").write_text(
        json.dumps(
            {
                "laneCount": 6,
                "notes": [
                    {"id": "1", "type": "tap", "timeMs": 5, "lane": 0},
                    {"id": "2", "type": "tap", "timeMs": 10, "lane": 5},
                ],
            }
        ),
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
                    "song_id": "pc_mini",
                    "difficulty": "expert",
                    "play_mode": "strict_ap",
                    "platform_mode": "win32",
                    "input_mode": "keyboard",
                    "keymap": "A,S,D,J,K,L",
                    "profile_dir": str(tmp_path),
                    "charts_dir": str(tmp_path / "charts"),
                    "sync_mode": "immediate",
                }
            ),
        ),
    )
    assert ctrl.touches == []
    assert ctrl.key_events == [
        ("down", ord("A")),
        ("down", ord("L")),
        ("up", ord("A")),
        ("up", ord("L")),
    ]


def test_interface_win32_controller_layer_and_validator_catch_broken_attach(
    tmp_path: Path,
) -> None:
    iface = json.loads((ASSETS_DIR / "interface.json").read_text(encoding="utf-8"))
    ctrls = {c["name"]: c for c in iface["controller"]}
    assert "HolodoriWin32" in ctrls
    win32 = ctrls["HolodoriWin32"]
    assert win32["type"] == "Win32"
    assert win32["display_short_side"] == 720
    assert win32["attach_resource_path"] == ["./resource/games/holodori/win32"]
    assert win32["win32"]["screencap"] == "FramePool"
    assert win32["win32"]["mouse"] == "Seize"
    assert win32["win32"]["keyboard"] == "Seize"

    resources = {r["name"]: r for r in iface["resource"]}
    assert resources["holodori_cn"]["controller"] == ["AndroidAdb", "HolodoriWin32"]
    assert resources["holodori_jp"]["controller"] == ["AndroidAdb", "HolodoriWin32"]
    assert resources["bandori_cn"]["controller"] == ["AndroidAdb"]
    assert resources["ournotes_jp"]["controller"] == ["AndroidAdb"]

    assert validate_all(ASSETS_DIR, SCHEMAS_DIR) == []

    # Copy assets to tmp_path and break attach_resource_path -> validator must catch it.
    tmp_assets = tmp_path / "assets"
    shutil.copytree(ASSETS_DIR, tmp_assets)
    broken_iface_path = tmp_assets / "interface.json"
    broken_iface = json.loads(broken_iface_path.read_text(encoding="utf-8"))
    for c in broken_iface["controller"]:
        if c["name"] == "HolodoriWin32":
            c["attach_resource_path"] = ["./resource/games/holodori/nonexistent_win32"]
    broken_iface_path.write_text(json.dumps(broken_iface, ensure_ascii=False, indent=2), encoding="utf-8")

    errs = validate_all(tmp_assets, SCHEMAS_DIR)
    assert any("missing attach_resource_path" in e for e in errs)


def test_win32_helper_filters_and_checks_aspect_ratio() -> None:
    profile = get_game_profile(GameId.HOLODORI)
    windows = [
        Win32WindowInfo(0x1001, "hololive Dreams", "UnityWndClass", 1280, 720, visible=True),
        Win32WindowInfo(0x1002, "ホロライブ ドリームス", "UnityWndClass", 1920, 1080, visible=True),
        Win32WindowInfo(0x1003, "hololive Dreams", "UnityWndClass", 0, 0, visible=False),
        Win32WindowInfo(0x1004, "Notepad", "Notepad", 1280, 720, visible=True),
        Win32WindowInfo(0x1005, "hololive Dreams", "UnityWndClass", 1200, 900, visible=True),
    ]

    matched = filter_matching_windows(
        windows,
        class_regex=profile.win32_class_regex,
        window_regex=profile.win32_window_regex,
    )
    assert [w.hwnd for w in matched] == [0x1001, 0x1002, 0x1005]

    c720 = check_window_display(matched[0])
    assert c720.matches_720p is True
    assert c720.matches_16_9 is True
    assert c720.warning == ""

    c1080 = check_window_display(matched[1])
    assert c1080.matches_720p is False
    assert c1080.matches_16_9 is True

    c43 = check_window_display(matched[2])
    assert c43.matches_16_9 is False
    assert "-popupwindow -screen-width 1280 -screen-height 720" in c43.warning
