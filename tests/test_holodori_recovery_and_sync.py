"""Regression tests for Holodori state recovery, UI button safety, English catalog titles, and opening alignment."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from maarhythm.config.models import GameId, InputMode, PlayMode
from maarhythm.maa_plugins.rhythm_plugins import RhythmAutoPlayAction
from maarhythm.rhythm.chart_sync import ChartSync, align_chart_opening
from maarhythm.rhythm.fast_capture import FramePacket
from maarhythm.rhythm.highway import HighwayTransform, get_highway_spec
from maarhythm.rhythm.ir import NormalizedChart, NormalizedNote, NoteType
from maarhythm.rhythm.player import PlaybackResult
from maarhythm.rhythm.result import find_modal_button, parse_live_result
from maarhythm.rhythm.song_catalog import SongCatalog, recognize_difficulty
from maarhythm.rhythm.vision_player import DetectedNoteSegment, VisionNoteKind


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.prepare_phone import KNOWN_GAME_PACKAGES  # noqa: E402


class _FakeCapture:
    def __init__(self, frames: list[tuple[float, list[DetectedNoteSegment]]], width: int = 1600, height: int = 720) -> None:
        self._frames = frames
        self._width = width
        self._height = height
        self._idx = 0
        self.bars_by_seq: dict[int, list[DetectedNoteSegment]] = {}

    def wait_for_frame(self, *, timeout_s: float = 1.0, after_seq: int = 0) -> tuple[int, FramePacket] | None:
        del timeout_s
        if self._idx >= len(self._frames):
            return None
        frame_ms, bars = self._frames[self._idx]
        seq = self._idx + 1
        self._idx += 1
        self.bars_by_seq[seq] = bars
        # Stamp seq into pixel (0, 0) so patched detector knows which frame it is inspecting.
        img = np.zeros((self._height, self._width, 3), dtype=np.uint8)
        img[0, 0, 0] = seq & 0xFF
        img[0, 0, 1] = (seq >> 8) & 0xFF
        return seq, FramePacket(
            bgr=img,
            capture_ts_ms=frame_ms,
            device_ts_ms=int(round(frame_ms)),
            raw_width=self._width,
            raw_height=self._height,
        )


def _patch_vision(monkeypatch: pytest.MonkeyPatch, cap: _FakeCapture) -> None:
    monkeypatch.setattr("maarhythm.rhythm.chart_sync.detect_highway_state", lambda frame, spec: "active")

    class _FakeDetector:
        def __init__(self, tf: HighwayTransform, *, min_note_u_width: float = 0.125) -> None:
            del tf, min_note_u_width

        def detect(self, frame: np.ndarray) -> tuple[list[DetectedNoteSegment], list[DetectedNoteSegment]]:
            seq = int(frame[0, 0, 0]) | (int(frame[0, 0, 1]) << 8)
            return cap.bars_by_seq[seq], []

    monkeypatch.setattr("maarhythm.rhythm.chart_sync.VisionNoteDetector", _FakeDetector)


def _bar(lane: float, s_val: float, lane_count: int = 12, kind: VisionNoteKind = VisionNoteKind.TAP, *, width: float = 1.44) -> DetectedNoteSegment:
    u_center = (lane + 0.5) / lane_count
    u_width = width / lane_count
    return DetectedNoteSegment(
        row_top=10,
        row_bot=14,
        y_px=500.0,
        s_val=s_val,
        u_left=max(0.0, u_center - 0.5 * u_width),
        u_right=min(1.0, u_center + 0.5 * u_width),
        u_center=u_center,
        u_width=u_width,
        kind=kind,
        score=1.0,
    )


def _make_chart(notes: list[tuple[float, float, NoteType]], *, lane_count: int = 12) -> NormalizedChart:
    return NormalizedChart(
        game=GameId.HOLODORI,
        song_id="test_song",
        difficulty="expert",
        lane_count=lane_count,
        notes=[
            NormalizedNote(
                note_id=f"n{i}",
                note_type=kind,
                start_ms=start_ms,
                lane=lane,
                end_ms=start_ms + (200.0 if kind == NoteType.SLIDE else 0.0),
            )
            for i, (start_ms, lane, kind) in enumerate(notes)
        ],
        expected_combo=len(notes),
    )


def test_align_chart_opening_handles_trills_harmonics_and_usb_lag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rapid alternating trills (m0321-like) and >60ms USB lag spikes still lock accurately."""
    trill_notes = [(500.0 + i * 62.5, 6.5 if i % 2 == 0 else 4.5, NoteType.TAP) for i in range(10)]
    chart = _make_chart(trill_notes)
    true_t0 = 10_000.0
    rate = 0.0026
    frames: list[tuple[float, list[DetectedNoteSegment]]] = []
    # Simulate frames every 28ms from t=9960 to t=10360; frame at 10184 suffers 95ms delivery lag.
    wall_cursor = [0.0]
    for k in range(14):
        fms = 9980.0 + k * 28.0
        bars = []
        for note in chart.notes:
            s_val = rate * (fms - (true_t0 + note.start_ms))
            if -1.62 <= s_val <= -0.06:
                bars.append(_bar(note.lane, s_val, chart.lane_count))
        frames.append((fms, sorted(bars, key=lambda b: b.s_val, reverse=True)))

    cap = _FakeCapture(frames)
    _patch_vision(monkeypatch, cap)
    orig_wait = cap.wait_for_frame

    def wait_with_lag(*, timeout_s: float = 1.0, after_seq: int = 0):
        item = orig_wait(timeout_s=timeout_s, after_seq=after_seq)
        if item is not None:
            seq, pkt = item
            # Inject transient 95ms lag on packet 6 (>60ms old threshold, <180ms guard)
            wall_cursor[0] = pkt.capture_ts_ms + (95.0 if seq == 6 else 18.0)
        return item

    monkeypatch.setattr(cap, "wait_for_frame", wait_with_lag)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=20_000.0,
        input_offset_ms=-40.0,
        clock_ms=lambda: wall_cursor[0],
        settle_opening=True,
    )
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(true_t0, abs=4.0)


def test_align_chart_opening_rejects_repeated_lane_harmonics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated later notes on second's lane (m0349-style) do not trigger false multi-candidate failure."""
    notes = [
        (1200.0, 1.0, NoteType.TAP),
        (1200.0, 8.5, NoteType.TAP),
        (1350.0, 3.5, NoteType.TAP),
        (1500.0, 6.5, NoteType.TAP),
        (1650.0, 3.5, NoteType.TAP),
        (1800.0, 10.5, NoteType.TAP),
    ]
    chart = _make_chart(notes)
    true_t0 = 5000.0
    rate = 0.00255
    frames = []
    wall = [5000.0]
    for fms in range(5580, 6080, 28):
        bars = [
            _bar(n.lane, s, chart.lane_count)
            for n in chart.notes
            if -1.62 <= (s := rate * (fms - (true_t0 + n.start_ms))) <= -0.06
        ]
        frames.append((float(fms), sorted(bars, key=lambda b: b.s_val, reverse=True)))
    cap = _FakeCapture(frames)
    _patch_vision(monkeypatch, cap)
    orig_wait = cap.wait_for_frame

    def wait_step(*, timeout_s: float = 1.0, after_seq: int = 0):
        item = orig_wait(timeout_s=timeout_s, after_seq=after_seq)
        if item is not None:
            wall[0] = item[1].capture_ts_ms + 15.0
        return item

    monkeypatch.setattr(cap, "wait_for_frame", wait_step)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=10_000.0,
        input_offset_ms=-40.0,
        clock_ms=lambda: wall[0],
        settle_opening=True,
    )
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(true_t0, abs=4.0)


def test_align_chart_opening_wide_gap_single_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wide-gap opening (2400ms gap, second note off-screen) aligns via trajectory fit."""
    chart = _make_chart([(1200.0, 5.5, NoteType.SLIDE), (3600.0, 5.5, NoteType.SLIDE)])
    true_t0 = 8000.0
    rate = 0.00256
    frames = []
    wall = [8000.0]
    for fms in range(8620, 9100, 28):
        s_val = rate * (fms - (true_t0 + 1200.0))
        bars = [_bar(5.5, s_val, chart.lane_count, VisionNoteKind.TAP)] if -1.60 <= s_val <= -0.06 else []
        frames.append((float(fms), bars))
    cap = _FakeCapture(frames)
    _patch_vision(monkeypatch, cap)
    orig_wait = cap.wait_for_frame

    def wait_step(*, timeout_s: float = 1.0, after_seq: int = 0):
        item = orig_wait(timeout_s=timeout_s, after_seq=after_seq)
        if item is not None:
            wall[0] = item[1].capture_ts_ms + 15.0
        return item

    monkeypatch.setattr(cap, "wait_for_frame", wait_step)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=10_000.0,
        input_offset_ms=-40.0,
        clock_ms=lambda: wall[0],
        settle_opening=True,
    )
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(true_t0, abs=4.0)


def test_align_chart_opening_slide_handles_tail_interference_and_dropped_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wide-gap opening SLIDE aligns even when HOLD_TAIL appears and 1 frame drops HOLD_HEAD."""
    first = NormalizedNote("n0", NoteType.SLIDE, 1200.0, 5.5, width=12.0, end_ms=1500.0)
    later = NormalizedNote("n1", NoteType.SLIDE, 3600.0, 5.5, width=12.0, end_ms=3900.0)
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0350_test", difficulty="expert", lane_count=12, notes=[first, later])
    true_t0 = 8000.0
    rate = 0.00256
    frames = []
    wall = [8000.0]
    for step, fms in enumerate(range(8620, 9120, 28)):
        s_head = rate * (fms - (true_t0 + 1200.0))
        s_tail = rate * (fms - (true_t0 + 1500.0))
        bars = []
        if -1.50 <= s_head <= -0.06 and step != 6:
            bars.append(_bar(5.5, s_head, chart.lane_count, VisionNoteKind.HOLD_HEAD, width=12.0))
        if -1.50 <= s_tail <= -0.06:
            bars.append(_bar(5.5, s_tail, chart.lane_count, VisionNoteKind.HOLD_TAIL, width=10.0))
        frames.append((float(fms), bars))
    cap = _FakeCapture(frames)
    _patch_vision(monkeypatch, cap)
    orig_wait = cap.wait_for_frame

    def wait_step(*, timeout_s: float = 1.0, after_seq: int = 0):
        item = orig_wait(timeout_s=timeout_s, after_seq=after_seq)
        if item is not None:
            wall[0] = item[1].capture_ts_ms + 15.0
        return item

    monkeypatch.setattr(cap, "wait_for_frame", wait_step)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=10_000.0,
        input_offset_ms=-108.0,
        clock_ms=lambda: wall[0],
        settle_opening=True,
        require_opening_headroom=True,
    )
    assert sync is not None
    assert sync.song_start_ms == pytest.approx(true_t0, abs=4.0)


@pytest.mark.parametrize("tail_kind", [VisionNoteKind.HOLD_TAIL, VisionNoteKind.TAP])
def test_align_chart_opening_slide_never_false_locks_onto_tail_after_head_expires(
    monkeypatch: pytest.MonkeyPatch,
    tail_kind: VisionNoteKind,
) -> None:
    """Late capture of a wide-gap SLIDE must not lock onto the tail (+300ms error) as if it were the head."""
    first = NormalizedNote("n0", NoteType.SLIDE, 1200.0, 5.5, width=12.0, end_ms=1500.0)
    later = NormalizedNote("n1", NoteType.SLIDE, 3600.0, 5.5, width=12.0, end_ms=3900.0)
    chart = NormalizedChart(GameId.HOLODORI, "m0350_test", "expert", 12, [first, later])
    true_t0 = 8000.0
    rate = 0.00256
    frames = []
    wall = [8000.0]
    for fms in range(8980, 9500, 35):
        s_head = rate * (fms - (true_t0 + 1200.0))
        s_tail = rate * (fms - (true_t0 + 1500.0))
        bars = []
        if -1.50 <= s_head <= -0.02:
            bars.append(_bar(5.5, s_head, chart.lane_count, VisionNoteKind.HOLD_HEAD, width=12.0))
        if -1.50 <= s_tail <= -0.02:
            bars.append(_bar(5.5, s_tail, chart.lane_count, tail_kind, width=10.0))
        frames.append((float(fms), bars))
    cap = _FakeCapture(frames)
    _patch_vision(monkeypatch, cap)
    orig_wait = cap.wait_for_frame

    def wait_step(*, timeout_s: float = 1.0, after_seq: int = 0):
        item = orig_wait(timeout_s=timeout_s, after_seq=after_seq)
        if item is not None:
            wall[0] = item[1].capture_ts_ms + 15.0
        return item

    monkeypatch.setattr(cap, "wait_for_frame", wait_step)
    sync = align_chart_opening(
        cap,
        chart,
        timeout_ms=10_000.0,
        input_offset_ms=-123.4,
        clock_ms=lambda: wall[0],
        settle_opening=True,
        require_opening_headroom=True,
    )
    assert sync is None


def test_result_states_and_modal_button_safety() -> None:
    """All Holodori modals are separated cleanly and forbidden/body texts are never clicked."""
    no_life_entries = [
        ("NoLife", (561, 294, 400, 107)),
        ("生命值已耗尽。", (663, 416, 176, 32)),
        ("放弃", (451, 504, 79, 31)),
        ("C重试", (718, 504, 81, 31)),
        ("续关", (988, 506, 75, 29)),
    ]
    assert parse_live_result(no_life_entries).state == "no_life"
    assert find_modal_button(no_life_entries, ("重试",)) == (758, 519)
    assert find_modal_button(no_life_entries, ("续关", "CONTINUE")) is None

    quit_entries = [
        ("确认", (770, 160, 60, 28)),
        ("要放弃并结束演出吗？", (610, 290, 260, 32)),
        ("×算了", (601, 525, 79, 34)),
        ("放弃", (831, 528, 82, 29)),
    ]
    assert parse_live_result(quit_entries).state == "quit_confirm"
    assert find_modal_button(quit_entries, ("算了",)) == (640, 542)
    # Body sentence sits above min_y_frac and is long; clicking 放弃 must find the bottom button, not body.
    assert find_modal_button(quit_entries, ("放弃",)) == (872, 542)

    assert parse_live_result([("是否从头开始演出？", None), ("×算了", None), ("C重试", None)]).state == "retry_confirm"
    assert parse_live_result([("演出已暂停。", None), ("✔返回演出", None), ("C重试", None)]).state == "pause"
    assert parse_live_result([("GET!", None), ("点击关闭", (716, 621, 88, 29))]).state == "reward_get"
    assert parse_live_result([("达成奖励", None), ("游玩次数", None), ("最高得分", None)]).state == "reward_summary"
    assert parse_live_result(
        [
            ("达成奖励", None),
            ("最高得分", None),
            ("⭐游玩次数", None),
            ("🎵 最大连击", None),
            ("EASY", None),
            ("NORMAL", None),
            ("HARD", None),
            ("EXPERT", None),
        ]
    ).state == "reward_summary"

    reward_page = [
        ("游戏结果", (221, 14, 84, 29)),
        ("Result", (221, 45, 117, 38)),
        ("分数奖励", (773, 242, 128, 34)),
        ("→下", (1206, 641, 62, 22)),
        ("步", (1280, 641, 23, 21)),
    ]
    assert parse_live_result(reward_page).state == "result_rewards"
    assert find_modal_button(reward_page, ("下一步",)) == (1254, 652)

    glued_team = [
        ("J A Tale of Six Trillion Years and a Night ExPERT", (120, 20, 560, 32)),
        ("领队", (60, 120, 50, 24)),
        ("推荐编队", (1020, 640, 110, 28)),
        ("√决定", (1218, 639, 80, 29)),
    ]
    assert parse_live_result(glued_team).state == "team_confirm"
    assert find_modal_button(glued_team, ("决定",)) == (1258, 653)
    assert recognize_difficulty(glued_team) == "expert"


def test_song_catalog_english_title_and_highlighted_card(tmp_path: Path) -> None:
    holodori_dir = tmp_path / "holodori"
    holodori_dir.mkdir(parents=True)
    (holodori_dir / "catalog.csv").write_text(
        "song_id,title_ja,title_en,expert_level,expert_combo,expert_available\n"
        "m0001,Shiny Smily Story (2022 ver.),Shiny Smily Story (2022 ver.),22,664,True\n"
        "m0303,六兆年と一夜物語,A Tale of Six Trillion Years and a Night,30,1520,True\n"
        "m0300,夢色ワンダー,yumeiro wonder,29,1777,True\n",
        encoding="utf-8",
    )
    for sid in ("m0001", "m0303", "m0300"):
        (holodori_dir / f"{sid}_expert.json").write_text("{}", encoding="utf-8")

    from maarhythm.rhythm.chart_cache import ChartRepository

    catalog = SongCatalog.load(ChartRepository(tmp_path), GameId.HOLODORI)
    assert catalog.recognize_song(["A Tale of Six Trillion Years and a Night"]) == "m0303"
    # Highlighted Song Select card sits in left-mid band while other songs appear below.
    entries = [
        ("F yumeiro wonder", (211, 334, 300, 32)),
        ("Shiny Smily Story (2022 ver.)", (285, 588, 357, 32)),
    ]
    assert catalog.recognize_song(entries, frame_shape=(720, 1600)) == "m0300"


def test_rhythm_autoplay_recovers_no_life_and_dismisses_reward_overlays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chart_dir = tmp_path / "charts" / "holodori"
    chart_dir.mkdir(parents=True)
    (chart_dir / "catalog.csv").write_text(
        "song_id,title_ja,title_en,expert_level,expert_combo,expert_available\n"
        "m0303,六兆年と一夜物語,A Tale of Six Trillion Years and a Night,30,2,True\n",
        encoding="utf-8",
    )
    (chart_dir / "m0303_expert.json").write_text(
        json.dumps([{"type": "tap", "timeMs": 500, "lane": 2}, {"type": "tap", "timeMs": 900, "lane": 4}]),
        encoding="utf-8",
    )

    screens = [
        [("可以在演出中游玩了。", (580, 70, 320, 40)), ("KINGWORLD", (660, 560, 220, 32))],
        [("No Life", (561, 294, 400, 107)), ("C重试", (718, 504, 81, 31)), ("续关", (988, 506, 75, 29))],
        [("确认", (770, 160, 60, 28)), ("是否从头开始演出？", (610, 290, 260, 32)), ("×算了", (601, 525, 79, 34)), ("C重试", (831, 528, 82, 29))],
        [("A Tale of Six Trillion Years and a Night", (140, 20, 420, 30)), ("EXPERT", (140, 56, 70, 20)), ("✅决定", (1218, 639, 80, 29))],
        [("演出前设置", (680, 90, 160, 35)), ("✓决定", (1019, 577, 80, 28))],
        [("开始下载新增数据。", (640, 310, 300, 40)), ("✓ OK", (1304, 641, 80, 28))],
        [("SCORE 00010000", (180, 40, 180, 30)), ("LIFE 1000", (1220, 40, 120, 30))],
        [("GET!", (678, 54, 166, 66)), ("点击关闭", (716, 621, 88, 29))],
        [("达成奖励", (700, 120, 120, 30)), ("游玩次数", (380, 520, 90, 28)), ("最高得分", (380, 240, 90, 28)), ("最大连击", (780, 240, 90, 28))],
        [("PERFECT 2", None), ("GREAT 0", None), ("GOOD 0", None), ("BAD 0", None), ("MISS 0", None), ("FAST 0", None), ("SLOW 0", None)],
    ]
    clicks: list[tuple[int, int]] = []
    idx = {"i": 0}

    @dataclass
    class _DoneJob:
        def wait(self):
            return self

    class _FakeCtrl:
        def post_click(self, x: int, y: int):
            clicks.append((x, y))
            return _DoneJob()

    def _next_ocr(ctx, img, node="OcrFullScreen"):
        cur = idx["i"]
        idx["i"] += 1
        return screens[min(cur, len(screens) - 1)]

    fake_frame = np.zeros((720, 1600, 3), dtype=np.uint8)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.grab_controller_frame", lambda ctrl: fake_frame)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.extract_ocr_entries", _next_ocr)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.time.sleep", lambda *_: None)
    monkeypatch.setattr(
        RhythmAutoPlayAction,
        "_visual_sync_song_start",
        staticmethod(lambda **kw: ChartSync(song_start_ms=1000.0, controller_width=1600, controller_height=720, scroll_rate=0.0026, phase_spread_ms=1.5)),
    )
    monkeypatch.setattr(
        "maarhythm.maa_plugins.rhythm_plugins.RhythmAutoPlayer.play_chart",
        lambda self, **kw: PlaybackResult(completed=True, dispatched_events=2),
    )

    ctx = SimpleNamespace(tasker=SimpleNamespace(controller=_FakeCtrl(), stopping=False))
    argv = SimpleNamespace(
        custom_action_param=json.dumps({
            "game": "holodori",
            "song_id": "m0303",
            "difficulty": "expert",
            "play_mode": PlayMode.STRICT_AP.value,
            "input_mode": InputMode.TOUCH.value,
            "sync_mode": "visual",
            "verify_result": True,
            "charts_dir": str(tmp_path / "charts"),
            "profile_dir": str(tmp_path / "profiles"),
        })
    )
    assert RhythmAutoPlayAction().run(ctx, argv) is True
    # Clicked Unlock X -> NoLife Retry -> Retry Confirm -> Team Confirm -> Settings -> Download OK -> GET -> Reward Summary X
    assert (int(0.916 * 1600), int(0.080 * 720)) in clicks
    assert (758, 519) in clicks
    assert (872, 542) in clicks
    assert (1258, 653) in clicks
    assert (1059, 591) in clicks
    assert (1344, 655) in clicks
    assert (760, 635) in clicks
    assert (int(round(1600 / 2.0 + 0.614 * 720)), int(round(0.143 * 720))) in clicks


def test_prepare_phone_recognizes_holodori_jp_package() -> None:
    assert KNOWN_GAME_PACKAGES["game.qualiarts.hololive.dreams.jp"] == ("holodori", "holodori_jp")
    assert KNOWN_GAME_PACKAGES["game.qualiarts.hololive.dreams.com"] == ("holodori", "holodori_jp")


def test_align_chart_opening_blocks_second_slide_false_lock_after_sparse_first_slide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When opening[0] passes with 3+ frames unlocked, identical later slide bc must not false-lock +2400ms."""
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="m0350_bc_guard",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("s0", NoteType.SLIDE, 1200.0, 5.5, end_ms=1500.0, end_lane=5.5, width=12.0),
            NormalizedNote("bc", NoteType.SLIDE, 3600.0, 5.5, end_ms=3900.0, end_lane=5.5, width=12.0),
            NormalizedNote("n2", NoteType.FLICK, 5300.0, 5.5, width=8.0),
        ],
    )
    true_start = 10000.0
    rate = 0.0025
    frames: list[tuple[float, list[DetectedNoteSegment]]] = []
    for dt in range(920, 3600, 25):
        bars: list[DetectedNoteSegment] = []
        if 920 <= dt <= 1000:
            bars.append(_bar(5.5, (dt - 1200.0) * rate, 12, VisionNoteKind.HOLD_HEAD, width=12.0))
        elif 3200 <= dt <= 3550:
            bars.append(_bar(5.5, (dt - 3600.0) * rate, 12, VisionNoteKind.HOLD_HEAD, width=12.0))
        frames.append((true_start + dt, bars))

    cur_t = [frames[0][0]]
    cap = _FakeCapture(frames)
    orig_wait = cap.wait_for_frame

    def _wait(**kw):
        res = orig_wait(**kw)
        if res is not None:
            cur_t[0] = res[1].capture_ts_ms
        return res

    monkeypatch.setattr(cap, "wait_for_frame", _wait)
    _patch_vision(monkeypatch, cap)
    res = align_chart_opening(
        cap, chart, timeout_ms=20000.0, input_offset_ms=-123.44,
        clock_ms=lambda: cur_t[0], require_opening_headroom=True,
    )
    assert res is None

