"""Tests for multi-touch FingerSlotAllocator, touch compiler, and safe release."""

import pytest

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import GameId, HumanizationConfig, TouchActionKind
from maarhythm.rhythm.ir import (
    FlickDirection,
    NormalizedChart,
    NormalizedNote,
    NoteType,
    SlidePoint,
)
from maarhythm.rhythm.player import RhythmAutoPlayer
from maarhythm.rhythm.touch_scheduler import (
    DirectSocketTouchBackend,
    FingerSlotAllocator,
    FlickProfile,
    MaaControllerTouchBackend,
    RecordingTouchBackend,
    TouchEvent,
    TooManySimultaneousContactsError,
    compile_touch_events,
)
import maarhythm.rhythm.touch_scheduler as touch_scheduler


def test_direct_socket_touch_backend_streams_and_falls_back(tmp_path) -> None:
    import socket
    import struct
    import threading

    received: list[tuple[int, int, int, int]] = []
    ready = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    token = "deadbeefcafebabe0123456789abcdef"

    def _serve() -> None:
        ready.set()
        conn, _ = srv.accept()
        with conn:
            line = b""
            while not line.endswith(b"\n"):
                chunk = conn.recv(1)
                if not chunk:
                    return
                line += chunk
            assert line.decode("ascii").strip() == token
            conn.sendall(b"\x01")
            fmt = struct.Struct("!4i")
            while True:
                buf = b""
                while len(buf) < fmt.size:
                    chunk = conn.recv(fmt.size - len(buf))
                    if not chunk:
                        return
                    buf += chunk
                pkt = fmt.unpack(buf)
                received.append(pkt)
                if pkt[0] in (9, 10):
                    conn.sendall(b"\x01")
                if pkt[0] == 10:
                    return

    th = threading.Thread(target=_serve, daemon=True)
    th.start()
    ready.wait(timeout=2.0)
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (tmp_path / "mfa_touch_ipc.txt").write_text(f"{port}\n{token}\n2400\n1080\n", encoding="ascii")

    class _Fallback(RecordingTouchBackend):
        def __init__(self) -> None:
            super().__init__()
            self.synced = False

        def post_event(self, event: TouchEvent) -> None:
            self.events.append(event)

        def sync(self) -> None:
            self.synced = True

    fallback = _Fallback()
    backend = DirectSocketTouchBackend.try_connect(fallback, config_dir=cfg_dir, width=1600, height=720)
    assert backend is not None
    backend.post_event(TouchEvent(time_ms=10.0, kind=TouchActionKind.DOWN, contact=0, x=664, y=578))
    backend.post_event(TouchEvent(time_ms=20.0, kind=TouchActionKind.MOVE, contact=0, x=800, y=578))
    backend.post_event(TouchEvent(time_ms=30.0, kind=TouchActionKind.UP, contact=0, x=800, y=578))
    backend.sync()
    backend.release_all()
    th.join(timeout=2.0)
    srv.close()

    assert received == [
        (6, 0, 996, 867),
        (7, 0, 1200, 867),
        (8, 0, 1200, 867),
        (9, 0, 0, 0),
        (10, 0, 0, 0),
    ]
    assert fallback.synced is True
    assert [e.kind for e in fallback.events] == []
    # Socket is now closed; further post_event calls transparently fall back.
    backend.post_event(TouchEvent(time_ms=40.0, kind=TouchActionKind.DOWN, contact=1, x=500, y=800))
    assert [(e.kind, e.contact, e.x, e.y) for e in fallback.events] == [(TouchActionKind.DOWN, 1, 500, 800)]


def test_finger_slot_allocator_supports_10_and_rejects_11th() -> None:
    alloc = FingerSlotAllocator(max_contacts=10)
    contacts = [alloc.allocate(100.0, 200.0) for _ in range(10)]
    assert contacts == list(range(10))
    with pytest.raises(TooManySimultaneousContactsError):
        alloc.allocate(150.0, 220.0)
    # After 205ms slots are free again.
    assert alloc.allocate(205.0, 250.0) == 0


def test_compile_touch_events_pairs_all_down_up_and_flick_geometry() -> None:
    geom = get_game_profile(GameId.BANDORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.BANDORI,
        song_id="test",
        difficulty="expert",
        lane_count=7,
        notes=[
            NormalizedNote(note_id="t1", note_type=NoteType.TAP, start_ms=100.0, end_ms=100.0, lane=0),
            NormalizedNote(
                note_id="f1",
                note_type=NoteType.DIRECTIONAL_FLICK,
                start_ms=100.0,
                end_ms=100.0,
                lane=6,
                end_lane=6,
                flick_dir=FlickDirection.LEFT,
            ),
            NormalizedNote(
                note_id="h1",
                note_type=NoteType.HOLD,
                start_ms=110.0,
                end_ms=500.0,
                lane=2,
                end_lane=2,
            ),
            NormalizedNote(
                note_id="s1",
                note_type=NoteType.SLIDE,
                start_ms=200.0,
                end_ms=420.0,
                lane=3,
                end_lane=5,
                flick_dir=FlickDirection.UP,
                waypoints=[SlidePoint(time_ms=200.0, lane=3), SlidePoint(time_ms=420.0, lane=5)],
            ),
        ],
    )
    events = compile_touch_events(chart, geom, offset_ms=0.0)
    assert events == sorted(events, key=lambda e: e.time_ms)

    # Every DOWN must match a unique UP on the same (note_id, contact).
    open_touches: dict[tuple[str, int], int] = {}
    for ev in events:
        key = (ev.note_id, ev.contact)
        if ev.kind == TouchActionKind.DOWN:
            assert key not in open_touches
            open_touches[key] = 1
        elif ev.kind == TouchActionKind.UP:
            assert key in open_touches
            del open_touches[key]
    assert open_touches == {}

    # Directional LEFT flick must move strictly leftward by flick_distance_px.
    flick_events = [e for e in events if e.note_id == "f1"]
    assert flick_events[0].kind == TouchActionKind.DOWN
    assert flick_events[-1].kind == TouchActionKind.UP
    assert flick_events[0].x - flick_events[-1].x == geom.flick_distance_px


def test_humanized_playback_respects_bounds_and_is_seeded() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="seed_test",
        difficulty="hard",
        lane_count=6,
        notes=[
            NormalizedNote(note_id=f"n{i}", note_type=NoteType.TAP, start_ms=200.0 * (i + 1), end_ms=200.0 * (i + 1), lane=i % 6)
            for i in range(6)
        ],
    )
    cfg = HumanizationConfig(enabled=True, timing_jitter_ms=10.0, position_jitter_px=6, seed=42)
    e1 = compile_touch_events(chart, geom, humanization=cfg)
    e2 = compile_touch_events(chart, geom, humanization=cfg)
    assert e1 == e2

    strict = compile_touch_events(chart, geom, humanization=HumanizationConfig(enabled=False))
    strict_downs = {e.note_id: e for e in strict if e.kind == TouchActionKind.DOWN}
    for ev in e1:
        if ev.kind == TouchActionKind.DOWN:
            base = strict_downs[ev.note_id]
            assert abs(ev.time_ms - base.time_ms) <= 10.0 + 1e-6
            assert abs(ev.x - base.x) <= 6
            assert abs(ev.y - base.y) <= 6


def test_flick_keeps_contact_after_the_last_move() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(GameId.HOLODORI, "test", "expert", 6, [
        NormalizedNote("flick", NoteType.FLICK, 100.0, 2),
    ])
    events = compile_touch_events(chart, geometry, flick_steps=6, flick_release_ms=18.0)
    moves = [event for event in events if event.kind == TouchActionKind.MOVE]
    assert len(moves) == 6
    assert moves[-1].time_ms == 100.0 + geometry.flick_duration_ms
    assert events[-1].time_ms == moves[-1].time_ms + 18.0


def test_chart_specific_flick_profile_preserves_calibration_and_terminal_sweep() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(GameId.HOLODORI, "m0303", "expert", 6, [
        NormalizedNote("regular", NoteType.FLICK, 500.0, 2),
        NormalizedNote("terminal", NoteType.FLICK, 1000.0, 4),
    ])
    profile_type = getattr(touch_scheduler, "FlickProfile", None)
    assert profile_type is not None, "touch scheduler must expose a configurable per-chart FlickProfile"
    profile = profile_type(
        lead_ms=-4.0, duration_ms=80.0, distance_px=175, steps=6, release_ms=18.0,
        terminal_window_ms=81.0, terminal_lead_ms=24.0, terminal_duration_ms=64.0,
        terminal_steps=3, terminal_release_ms=4.0,
    )
    events = compile_touch_events(chart, geometry, offset_ms=-40.0, flick_profile=profile)
    regular = [event for event in events if event.note_id == "regular"]
    terminal = [event for event in events if event.note_id == "terminal"]
    assert [event.kind for event in regular].count(TouchActionKind.MOVE) == 6
    assert regular[0].time_ms == 464.0
    assert regular[-2].time_ms == 544.0
    assert regular[-1].time_ms == 562.0
    assert regular[0].y - regular[-2].y == 175
    assert [event.kind for event in terminal].count(TouchActionKind.MOVE) == 3
    assert terminal[0].time_ms == 936.0
    assert terminal[-2].time_ms == 1000.0
    assert terminal[-1].time_ms == 1004.0
    assert terminal[0].y - terminal[-2].y == 175
    assert {event.contact for event in terminal} == {terminal[0].contact}


def test_touch_compiler_spreads_twelve_sublanes_across_six_lane_geometry() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="sublanes",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("first", NoteType.TAP, 100.0, 0),
            NormalizedNote("last", NoteType.TAP, 100.0, 11),
            NormalizedNote(
                "slide", NoteType.SLIDE, 200.0, 1, 300.0, 10,
                waypoints=[SlidePoint(200.0, 1), SlidePoint(300.0, 10)],
            ),
        ],
    )
    events = compile_touch_events(chart, geometry)
    downs = {event.note_id: event.x for event in events if event.kind == TouchActionKind.DOWN}
    assert downs == {"first": 228, "last": 1052, "slide": 302}
    slide_moves = [event.x for event in events if event.note_id == "slide" and event.kind == TouchActionKind.MOVE]
    assert slide_moves == sorted(slide_moves)
    assert slide_moves[-1] == 978
    slide_end = [event for event in events if event.note_id == "slide" and event.time_ms == 300.0]
    assert [event.kind for event in slide_end] == [TouchActionKind.MOVE, TouchActionKind.UP]


def test_touch_player_batches_and_retries_a_failed_release_during_cleanup() -> None:
    calls = []

    class Job:
        def __init__(self, action: str, contact: int, *, succeeded: bool = True) -> None:
            self.action = action
            self.contact = contact
            self.succeeded = succeeded

        def wait(self) -> None:
            calls.append(("wait", self.action, self.contact))

    class Controller:
        def post_touch_down(self, x: int, y: int, *, contact: int, pressure: int) -> Job:
            calls.append(("post", "down", contact))
            return Job("down", contact)

        def post_touch_up(self, *, contact: int) -> Job:
            calls.append(("post", "up", contact))
            failed = contact == 1 and calls.count(("post", "up", 1)) == 1
            return Job("up", contact, succeeded=not failed)

    events = [
        TouchEvent(0.0, TouchActionKind.DOWN, 0, 100, 200),
        TouchEvent(0.0, TouchActionKind.DOWN, 1, 200, 200),
        TouchEvent(0.0, TouchActionKind.UP, 0, 100, 200),
        TouchEvent(0.0, TouchActionKind.UP, 1, 200, 200),
    ]
    result = RhythmAutoPlayer(MaaControllerTouchBackend(Controller()), clock_ms=lambda: 1000.0).play_events(events)
    assert not result.completed
    assert calls == [
        ("post", "down", 0), ("post", "down", 1), ("post", "up", 0), ("post", "up", 1),
        ("wait", "down", 0), ("wait", "down", 1), ("wait", "up", 0), ("wait", "up", 1),
        ("post", "up", 1), ("wait", "up", 1),
    ]


def test_player_always_releases_held_contacts_on_mid_song_error() -> None:
    geom = get_game_profile(GameId.OURNOTES).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.OURNOTES,
        song_id="abort_test",
        difficulty="expert",
        lane_count=7,
        notes=[
            NormalizedNote(note_id="hold1", note_type=NoteType.HOLD, start_ms=0.0, end_ms=500.0, lane=2, end_lane=2),
            NormalizedNote(note_id="tap2", note_type=NoteType.TAP, start_ms=250.0, end_ms=250.0, lane=4, end_lane=4),
        ],
    )

    class FailingBackend(RecordingTouchBackend):
        def touch_down(self, contact: int, x: int, y: int, pressure: int = 1) -> None:
            if len(self.events) >= 1:
                raise RuntimeError("Simulated ADB disconnect")
            super().touch_down(contact, x, y, pressure)

    backend = FailingBackend()
    now = [0.0]

    def fake_sleep(sec: float) -> None:
        now[0] += sec * 1000.0

    player = RhythmAutoPlayer(backend=backend, clock_ms=lambda: now[0], sleep_fn=fake_sleep)
    res = player.play_chart(chart, geom, song_start_ms=0.0)
    assert res.completed is False
    assert res.aborted is True
    assert backend.active_contacts == set()


def test_stop_during_a_long_note_gap_releases_held_contacts_promptly():
    import threading
    stop = threading.Event()
    now = [0.0]
    backend = RecordingTouchBackend()
    def sleep_and_stop(seconds):
        now[0] += seconds * 1000
        stop.set()
    events = [
        TouchEvent(0, TouchActionKind.DOWN, 0, 100, 100, note_id="hold"),
        TouchEvent(5000, TouchActionKind.UP, 0, 100, 100, note_id="hold"),
    ]
    result = RhythmAutoPlayer(backend, clock_ms=lambda: now[0], sleep_fn=sleep_and_stop).play_events(events, stop_event=stop)
    assert result.aborted and not result.completed
    assert now[0] <= 50 and not backend.active_contacts
    assert [event[0] for event in backend.events] == ["down", "up"]


def test_tight_overlapping_wide_flicks_are_separated_within_note_widths() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="m0321_tight",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("f1", NoteType.FLICK, 27750.0, 3.5, flick_dir=FlickDirection.UP, width=4.0),
            NormalizedNote("f2", NoteType.FLICK, 27770.83, 1.5, flick_dir=FlickDirection.UP, width=4.0),
            # Adjacent non-overlapping wide flick pair (m0303 style) remains centered.
            NormalizedNote("ok1", NoteType.FLICK, 66784.0, 3.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("ok2", NoteType.FLICK, 66811.0, 5.0, flick_dir=FlickDirection.UP, width=3.0),
        ],
    )
    events = compile_touch_events(chart, geom, offset_ms=0.0)
    downs = {e.note_id: e.x for e in events if e.kind == TouchActionKind.DOWN}
    assert downs["f1"] - downs["f2"] > 260
    # Non-overlapping m0303 pair retains exact symmetric placement.
    plain_ok = compile_touch_events(
        NormalizedChart(GameId.HOLODORI, "ok", "expert", 12, [
            NormalizedNote("ok1", NoteType.FLICK, 66784.0, 3.0, flick_dir=FlickDirection.UP),
            NormalizedNote("ok2", NoteType.FLICK, 66811.0, 5.0, flick_dir=FlickDirection.UP),
        ]),
        geom,
        offset_ms=0.0,
    )
    ok_downs = {e.note_id: e.x for e in plain_ok if e.kind == TouchActionKind.DOWN}
    assert (downs["ok1"], downs["ok2"]) == (ok_downs["ok1"], ok_downs["ok2"])


def test_converging_slides_maintain_minimum_pixel_separation() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    slides = [
        NormalizedNote(
            f"s{i}", NoteType.SLIDE, 100.0 * i, 1.0 if i % 2 == 0 else 10.0, 700.0, 5.5,
            waypoints=[SlidePoint(100.0 * i, 1.0 if i % 2 == 0 else 10.0), SlidePoint(250.0 + 50.0 * i, 5.5), SlidePoint(700.0, 5.5)],
        )
        for i in range(4)
    ]
    chart = NormalizedChart(GameId.HOLODORI, "converge", "expert", 12, slides)
    events = compile_touch_events(chart, geom, offset_ms=0.0)
    active: dict[int, tuple[int, int]] = {}
    for ev in events:
        if ev.kind == TouchActionKind.UP:
            active.pop(ev.contact, None)
        else:
            active[ev.contact] = (ev.x, ev.y)
        pts = list(active.values())
        for a_idx in range(len(pts)):
            for b_idx in range(a_idx + 1, len(pts)):
                assert max(abs(pts[a_idx][0] - pts[b_idx][0]), abs(pts[a_idx][1] - pts[b_idx][1])) >= 40


def test_colocated_wide_slides_fold_under_contact_limit() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    slides = []
    for side_idx, (start_lane, end_base) in enumerate(((1.5, 1.0), (9.5, 9.0))):
        for k in range(6):
            slides.append(
                NormalizedNote(
                    f"w_{side_idx}_{k}",
                    NoteType.SLIDE,
                    500.0,
                    start_lane,
                    900.0 + 40.0 * k,
                    end_base,
                    width=4.0,
                    waypoints=[
                        SlidePoint(500.0, start_lane, width=4.0),
                        SlidePoint(700.0, 5.5 if side_idx == 0 else 6.5, width=4.0),
                        SlidePoint(900.0 + 40.0 * k, end_base + 0.1 * k, width=4.0),
                    ],
                )
            )
    chart = NormalizedChart(GameId.HOLODORI, "stacked12", "expert", 12, slides)
    events = compile_touch_events(chart, geom, offset_ms=0.0, max_contacts=10)
    downs = [e for e in events if e.kind == TouchActionKind.DOWN]
    assert len(downs) <= 3


def test_converging_multi_slides_hand_off_to_stay_under_three_contacts() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    slides = [
        NormalizedNote(
            "b7", NoteType.SLIDE, 100.0, 9.5, 950.0, 5.5, width=4.0,
            waypoints=[SlidePoint(100.0, 9.5, 4.0), SlidePoint(250.0, 5.5, 4.0), SlidePoint(950.0, 5.5, 4.0)],
        ),
        NormalizedNote(
            "ff", NoteType.SLIDE, 250.0, 1.5, 975.0, 3.5, width=4.0, flick_dir=FlickDirection.UP,
            waypoints=[SlidePoint(250.0, 1.5, 4.0), SlidePoint(400.0, 5.5, 4.0), SlidePoint(950.0, 5.5, 4.0), SlidePoint(975.0, 3.5, 4.0)],
        ),
        NormalizedNote(
            "120", NoteType.SLIDE, 400.0, 9.5, 975.0, 7.5, width=4.0, flick_dir=FlickDirection.UP,
            waypoints=[SlidePoint(400.0, 9.5, 4.0), SlidePoint(550.0, 5.5, 4.0), SlidePoint(950.0, 5.5, 4.0), SlidePoint(975.0, 7.5, 4.0)],
        ),
        NormalizedNote(
            "124", NoteType.SLIDE, 550.0, 1.5, 1000.0, 1.5, width=4.0, flick_dir=FlickDirection.UP,
            waypoints=[SlidePoint(550.0, 1.5, 4.0), SlidePoint(700.0, 5.5, 4.0), SlidePoint(975.0, 5.5, 4.0), SlidePoint(1000.0, 1.5, 4.0)],
        ),
        NormalizedNote(
            "128", NoteType.SLIDE, 700.0, 9.5, 1000.0, 9.5, width=4.0, flick_dir=FlickDirection.UP,
            waypoints=[SlidePoint(700.0, 9.5, 4.0), SlidePoint(850.0, 5.5, 4.0), SlidePoint(975.0, 5.5, 4.0), SlidePoint(1000.0, 9.5, 4.0)],
        ),
    ]
    chart = NormalizedChart(GameId.HOLODORI, "m0168_like", "expert", 12, slides)
    events = compile_touch_events(chart, geom, offset_ms=0.0)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


        if ev.time_ms < 965.0:
            assert len(active) <= 2
    assert any(e.kind == TouchActionKind.DOWN and "ff" in e.note_id for e in events)
    assert any(e.kind == TouchActionKind.DOWN and "120" in e.note_id for e in events)


def test_later_onset_covered_hold_splits_into_tap_when_stacked() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    notes = [
        NormalizedNote("h0", NoteType.HOLD, 100.0, 5.5, 2000.0, 5.5, width=6.0),
        NormalizedNote("h1", NoteType.HOLD, 500.0, 5.5, 2000.0, 5.5, width=8.0),
        NormalizedNote("h2", NoteType.HOLD, 900.0, 5.5, 2000.0, 5.5, width=10.0),
        NormalizedNote("h3", NoteType.HOLD, 1200.0, 5.5, 2000.0, 5.5, width=12.0, flick_dir=FlickDirection.UP),
    ]
    chart = NormalizedChart(GameId.HOLODORI, "stacked_holds", "expert", 12, notes)
    events = compile_touch_events(chart, geom, offset_ms=0.0)
    active: set[int] = set()
    peak = 0
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            peak = max(peak, len(active))
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    # Continuous holds never reach 4 simultaneous contacts.
    assert peak <= 3
    assert any(e.kind == TouchActionKind.DOWN and abs(e.time_ms - 1200.0) < 1e-6 for e in events)
    assert any(e.kind == TouchActionKind.MOVE and abs(e.time_ms - 2040.0) < 5.0 and e.y < geom.judgment_y for e in events)


def test_tight_flick_staircase_expands_bordering_outer_note_to_prevent_crowding() -> None:
    geom = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="m0304_flick3",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("f0", NoteType.FLICK, 1000.0, 6.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("f1", NoteType.FLICK, 1020.3, 4.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("f2", NoteType.FLICK, 1040.5, 2.0, flick_dir=FlickDirection.UP, width=5.0),
        ],
    )
    events = compile_touch_events(chart, geom, offset_ms=0.0)
    downs = {e.note_id: e.x for e in events if e.kind == TouchActionKind.DOWN}
    assert downs["f0"] - downs["f1"] > 180
    assert downs["f1"] - downs["f2"] > 180


def test_dense_three_flick_burst_compresses_duration_to_limit_concurrent_swipes() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="burst",
        difficulty="expert",
        lane_count=6,
        notes=[
            NormalizedNote("f0", NoteType.FLICK, 1000.0, 5, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote("f1", NoteType.FLICK, 1024.6, 3, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote("f2", NoteType.FLICK, 1049.2, 0, flick_dir=touch_scheduler.FlickDirection.UP),
        ],
    )
    profile = touch_scheduler.FlickProfile(
        lead_ms=-4.0,
        duration_ms=80.0,
        distance_px=175,
        steps=5,
        release_ms=18.0,
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile)

    active: set[int] = set()
    max_concurrent = 0
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            max_concurrent = max(max_concurrent, len(active))
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    assert max_concurrent <= 2

    for nid in ("f0", "f1", "f2"):
        note_evs = [e for e in events if e.note_id == nid]
        moves = [e for e in note_evs if e.kind == TouchActionKind.MOVE]
        assert 1 <= len(moves) <= 3
        assert note_evs[0].y - moves[-1].y == 175
        assert note_evs[-1].time_ms - moves[-1].time_ms <= 4.0


def test_two_finger_budget_shortens_tap_and_flick_chord_tails_before_third_note() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="chord_burst",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("t0", NoteType.TAP, 1000.0, 9.5, width=4.0),
            NormalizedNote("f0", NoteType.FLICK, 1000.0, 6.0, width=3.0, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote("f1", NoteType.FLICK, 1020.25, 4.0, width=3.0, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote(
                "s_long", NoteType.SLIDE, 2000.0, 10.0, 2600.0, 10.0,
                waypoints=[SlidePoint(2000.0, 10.0), SlidePoint(2600.0, 10.0)],
            ),
            NormalizedNote(
                "s_a", NoteType.SLIDE, 2100.0, 6.0, 2300.0, 6.0,
                waypoints=[SlidePoint(2100.0, 6.0), SlidePoint(2300.0, 6.0)],
            ),
            NormalizedNote(
                "s_b", NoteType.SLIDE, 2300.0, 3.0, 2500.0, 3.0,
                waypoints=[SlidePoint(2300.0, 3.0), SlidePoint(2500.0, 3.0)],
            ),
        ],
    )
    profile = touch_scheduler.FlickProfile(
        lead_ms=-4.0, duration_ms=80.0, distance_px=175, steps=6, release_ms=18.0,
        terminal_window_ms=81.0, terminal_lead_ms=24.0, terminal_duration_ms=64.0,
        terminal_steps=3, terminal_release_ms=4.0,
    )
    events = compile_touch_events(chart, geometry, offset_ms=-61.0, flick_profile=profile)

    active: set[int] = set()
    max_concurrent = 0
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            max_concurrent = max(max_concurrent, len(active))
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    assert max_concurrent <= 2

    sa_up = max(e.time_ms for e in events if e.note_id == "s_a" and e.kind == TouchActionKind.UP)
    sb_down = min(e.time_ms for e in events if e.note_id == "s_b" and e.kind == TouchActionKind.DOWN)
    assert sa_up <= sb_down - 2.0


def test_chord_flick_stream_rotates_slots_and_keeps_terminal_pair_uncompressed() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="chord_flick_stream",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("c0_l", NoteType.FLICK, 1000.0, 3.5, width=4.0, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote("c0_r", NoteType.FLICK, 1000.0, 7.5, width=4.0, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote("c1_l", NoteType.FLICK, 1035.7, 2.5, width=4.0, flick_dir=touch_scheduler.FlickDirection.UP),
            NormalizedNote("c1_r", NoteType.FLICK, 1035.7, 8.5, width=4.0, flick_dir=touch_scheduler.FlickDirection.UP),
        ],
    )
    profile = touch_scheduler.FlickProfile(
        lead_ms=-4.0, duration_ms=80.0, distance_px=175, steps=6, release_ms=18.0,
        terminal_window_ms=0.0, terminal_lead_ms=0.0, terminal_duration_ms=80.0,
        terminal_steps=6, terminal_release_ms=18.0,
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile)

    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)



    c0_contacts = {e.contact for e in events if e.note_id in ("c0_l", "c0_r")}
    c1_contacts = {e.contact for e in events if e.note_id in ("c1_l", "c1_r")}
    assert c0_contacts.isdisjoint(c1_contacts)

    c1_l_moves = [e for e in events if e.note_id == "c1_l" and e.kind == TouchActionKind.MOVE]
    assert len(c1_l_moves) == 6


def test_fold_same_onset_branched_slides_reduces_to_two_contacts() -> None:
    """Three identical-onset slides sharing a long stem fold without holding 3 fingers."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="same_onset_branch",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "s1", NoteType.SLIDE, 1000.0, 7.5, end_ms=1650.0, end_lane=6.5, width=3.0,
                flick_dir=touch_scheduler.FlickDirection.UP,
                waypoints=[
                    SlidePoint(1000.0, 7.5, 8.0),
                    SlidePoint(1600.0, 7.2, 3.0),
                    SlidePoint(1650.0, 6.5, 4.0),
                ],
            ),
            NormalizedNote(
                "s2", NoteType.SLIDE, 1000.0, 7.5, end_ms=1850.0, end_lane=5.0, width=3.0,
                flick_dir=touch_scheduler.FlickDirection.UP,
                waypoints=[
                    SlidePoint(1000.0, 7.5, 8.0),
                    SlidePoint(1600.0, 7.2, 3.0),
                    SlidePoint(1800.0, 5.8, 3.0),
                    SlidePoint(1850.0, 5.0, 5.0),
                ],
            ),
            NormalizedNote(
                "s3", NoteType.SLIDE, 1000.0, 7.5, end_ms=2050.0, end_lane=3.0, width=3.0,
                flick_dir=touch_scheduler.FlickDirection.UP,
                waypoints=[
                    SlidePoint(1000.0, 7.5, 8.0),
                    SlidePoint(1600.0, 7.2, 3.0),
                    SlidePoint(1800.0, 5.8, 3.0),
                    SlidePoint(2000.0, 4.0, 3.0),
                    SlidePoint(2050.0, 3.0, 7.0),
                ],
            ),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    active: set[int] = set()
    win_start: float | None = None
    max_3c_span = 0.0
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            if len(active) > 2 and win_start is None:
                win_start = ev.time_ms
        elif ev.kind == TouchActionKind.UP:
            if len(active) > 2 and win_start is not None:
                max_3c_span = max(max_3c_span, ev.time_ms - win_start)
                win_start = None
            active.discard(ev.contact)
    assert max_3c_span <= 105.0


def test_fold_brief_crossover_slides_hands_off_long_body() -> None:
    """Slides that separate for <20ms at onset and re-overlap over a wide bridge hand off."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="brief_crossover",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "bridge", NoteType.SLIDE, 1000.0, 4.0, end_ms=3000.0, end_lane=5.5, width=6.0,
                waypoints=[
                    SlidePoint(1000.0, 4.0, 3.0),
                    SlidePoint(1005.0, 5.5, 6.0),
                    SlidePoint(3000.0, 5.5, 6.0),
                ],
            ),
            NormalizedNote(
                "left_arc", NoteType.SLIDE, 1000.0, 7.0, end_ms=3000.0, end_lane=5.5, width=3.0,
                waypoints=[
                    SlidePoint(1000.0, 7.0, 3.0),
                    SlidePoint(1005.0, 4.0, 3.0),
                    SlidePoint(3000.0, 4.0, 3.0),
                ],
            ),
            NormalizedNote(
                "right_arc", NoteType.SLIDE, 1000.0, 7.0, end_ms=3000.0, end_lane=8.0, width=3.0,
                waypoints=[
                    SlidePoint(1000.0, 7.0, 3.0),
                    SlidePoint(1005.0, 7.5, 3.0),
                    SlidePoint(3000.0, 8.0, 3.0),
                ],
            ),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    active: set[int] = set()
    win_start: float | None = None
    max_3c_span = 0.0
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            if len(active) > 2 and win_start is None:
                win_start = ev.time_ms
        elif ev.kind == TouchActionKind.UP:
            if len(active) > 2 and win_start is not None:
                max_3c_span = max(max_3c_span, ev.time_ms - win_start)
                win_start = None
            active.discard(ev.contact)
    assert max_3c_span <= 30.0


def test_two_finger_budget_serializes_slide_chord_and_staggered_flicks() -> None:
    """Simultaneous tap + staggered flicks over an active slide stay <=2 contacts within slack."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="slide_flick_burst",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "s1", NoteType.SLIDE, 1000.0, 3.5, end_ms=1600.0, end_lane=5.5, width=4.0,
                waypoints=[SlidePoint(1000.0, 3.5, 4.0), SlidePoint(1600.0, 5.5, 4.0)],
            ),
            NormalizedNote("f1", NoteType.FLICK, 1150.0, 1.5, flick_dir=FlickDirection.UP, width=4.0),
            NormalizedNote("t1", NoteType.TAP, 1150.0, 8.5, width=2.0),
            NormalizedNote("f2", NoteType.FLICK, 1175.0, 3.5, flick_dir=FlickDirection.UP, width=4.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    downs = {ev.note_id: ev.time_ms for ev in events if ev.kind == TouchActionKind.DOWN}
    assert abs(downs["t1"] - 1150.0) <= 20.0
    assert abs(downs["f1"] - 1150.0) <= 20.0
    assert abs(downs["f2"] - 1175.0) <= 28.0


def test_two_finger_budget_compresses_end_flick_before_two_note_chord() -> None:
    """Two end-flicks releasing just before a 2-note chord clear cleanly without splitting the chord."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="endflick_chord",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("h1", NoteType.HOLD, 500.0, 2.0, end_ms=1000.0, flick_dir=FlickDirection.UP, width=2.0),
            NormalizedNote("h2", NoteType.HOLD, 500.0, 9.0, end_ms=1000.0, flick_dir=FlickDirection.UP, width=2.0),
            NormalizedNote("c1", NoteType.FLICK, 1028.0, 4.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("c2", NoteType.FLICK, 1028.0, 8.0, flick_dir=FlickDirection.UP, width=3.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    downs = {ev.note_id: ev.time_ms for ev in events if ev.kind == TouchActionKind.DOWN}
    assert downs["c1"] == downs["c2"] == 1028.0


def test_uncrowded_edge_touching_slide_and_hold_do_not_merge_onto_zero_width_seam() -> None:
    """Adjacent holds/slides with only a 0-width edge seam keep separate contacts when <3 notes overlap."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="edge_seam_pair",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "s_sweep", NoteType.SLIDE, 1000.0, 1.5, end_ms=1250.0, end_lane=9.5, width=4.0,
                waypoints=[SlidePoint(1000.0, 1.5, 4.0), SlidePoint(1125.0, 5.5, 4.0), SlidePoint(1250.0, 9.5, 4.0)],
            ),
            NormalizedNote("h_mid", NoteType.HOLD, 1000.0, 5.5, end_ms=1750.0, end_lane=5.5, width=4.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    by_note = {e.note_id for e in events if e.kind == TouchActionKind.DOWN}
    assert by_note == {"s_sweep", "h_mid"}


def test_spread_colliding_contacts_returns_to_center_once_clear() -> None:
    """A contact pushed off-center during a close slide crossing snaps back to lane center after clearing."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="spread_recover",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "short_s", NoteType.SLIDE, 1000.0, 7.5, end_ms=1200.0, end_lane=9.5, width=4.0,
                waypoints=[SlidePoint(1000.0, 7.5, 4.0), SlidePoint(1200.0, 9.5, 4.0)],
            ),
            NormalizedNote(
                "long_s", NoteType.SLIDE, 1000.0, 7.5, end_ms=1800.0, end_lane=10.0, width=3.0,
                waypoints=[
                    SlidePoint(1000.0, 7.5, 3.0),
                    SlidePoint(1300.0, 10.0, 3.0),
                    SlidePoint(1800.0, 10.0, 3.0),
                ],
            ),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    expected_x = int(round(touch_scheduler.map_chart_lane_to_x(10.0, 12, geometry)))
    late_moves = [e for e in events if e.note_id == "long_s" and e.time_ms >= 1350.0 and e.kind == TouchActionKind.MOVE]
    assert late_moves and all(abs(e.x - expected_x) <= 2 for e in late_moves)


def test_tight_flick_separation_keeps_outer_flick_inside_trapezoid_margin() -> None:
    """Mixed chord tight flick bursts must not push an outer width=3 edge flick onto lane 11.0."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="m0413_edge_flick",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("w", NoteType.FLICK, 1000.0, 5.5, flick_dir=FlickDirection.UP, width=12.0),
            NormalizedNote("l1", NoteType.FLICK, 1026.9, 2.0, flick_dir=FlickDirection.UP, width=5.0),
            NormalizedNote("r1", NoteType.FLICK, 1026.9, 9.0, flick_dir=FlickDirection.UP, width=5.0),
            NormalizedNote("l2", NoteType.FLICK, 1053.8, 1.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("r2", NoteType.FLICK, 1053.8, 10.0, flick_dir=FlickDirection.UP, width=3.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    downs = {e.note_id: e.x for e in events if e.kind == TouchActionKind.DOWN}
    max_safe_x = touch_scheduler.map_chart_lane_to_x(10.2, 12, geometry)
    min_safe_x = touch_scheduler.map_chart_lane_to_x(0.8, 12, geometry)
    assert downs["r2"] <= max_safe_x + 1.0
    assert downs["w"] >= min_safe_x - 1.0


def test_hold_with_distant_end_flick_not_crushed_by_earlier_collision() -> None:
    """Earlier flick contention must not crush a straight hold body or a distant end-flick."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="hold_endflick_preserve",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("h_prior", NoteType.HOLD, 700.0, 2.0, end_ms=1000.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("h_body", NoteType.HOLD, 1000.0, 8.0, end_ms=1300.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("f1", NoteType.FLICK, 1028.0, 3.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("f2", NoteType.FLICK, 1054.0, 5.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("h_far", NoteType.HOLD, 1300.0, 9.0, end_ms=1800.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("f3", NoteType.FLICK, 1500.0, 2.0, flick_dir=FlickDirection.UP, width=3.0),
            NormalizedNote("f4", NoteType.FLICK, 1525.0, 4.0, flick_dir=FlickDirection.UP, width=3.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    by_id: dict[str, list] = {}
    active: set[int] = set()
    for ev in events:
        by_id.setdefault(ev.note_id, []).append(ev)
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    # Straight hold+end_flick body must reach end_ms=1300 before lifting, and h_far's distant end-flick stays uncrushed.
    assert by_id["h_body"][-1].time_ms >= 1320.0
    assert by_id["h_far"][-1].time_ms - 1800.0 >= 42.0


def test_overlapping_slide_hands_off_before_boundary_flick_on_longer_receiver() -> None:
    """Co-located donor slide ending right at a flick folds early onto a continuing receiver slide."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="slide_boundary_handoff",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "s_short", NoteType.SLIDE, 1000.0, 8.5, end_ms=1600.0, end_lane=8.5, width=6.0,
                waypoints=[SlidePoint(1000.0, 8.5, 6.0), SlidePoint(1600.0, 8.5, 6.0)],
            ),
            NormalizedNote(
                "s_long", NoteType.SLIDE, 1300.0, 8.5, end_ms=2200.0, end_lane=8.5, width=6.0,
                waypoints=[SlidePoint(1300.0, 8.5, 6.0), SlidePoint(2200.0, 8.5, 6.0)],
            ),
            NormalizedNote("f1", NoteType.FLICK, 1600.0, 5.5, flick_dir=FlickDirection.UP, width=4.0),
            NormalizedNote("f2", NoteType.FLICK, 1625.0, 3.5, flick_dir=FlickDirection.UP, width=4.0),
            NormalizedNote("f3", NoteType.FLICK, 1650.0, 1.5, flick_dir=FlickDirection.UP, width=4.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    short_ups = [e.time_ms for e in events if e.note_id == "s_short" and e.kind == TouchActionKind.UP]
    f1_down = next(e.time_ms for e in events if e.note_id == "f1" and e.kind == TouchActionKind.DOWN)
    assert short_ups and short_ups[0] <= 1560.0
    assert f1_down <= 1600.0


def test_incoming_hold_delays_start_when_prior_end_flick_clears_under_active_slide() -> None:
    """An incoming hold waits briefly for a releasing end-flick instead of opening a 3rd contact."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="hold_after_endflick_budget",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("h_end", NoteType.HOLD, 500.0, 2.5, end_ms=820.0, flick_dir=FlickDirection.UP, width=5.0),
            NormalizedNote("h_stay", NoteType.HOLD, 500.0, 8.5, end_ms=1200.0, flick_dir=FlickDirection.NONE, width=5.0),
            NormalizedNote("h_next", NoteType.HOLD, 820.0, 4.5, end_ms=1150.0, flick_dir=FlickDirection.NONE, width=4.0),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    next_down = next(e.time_ms for e in events if e.note_id == "h_next" and e.kind == TouchActionKind.DOWN)
    assert 820.0 <= next_down <= 852.0


def test_tier4_dense_flick_cascade_stays_two_finger_within_budget() -> None:
    """A 25ms chord cascade settles within 2 simultaneous fingers via Tier 4 28ms compression."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    notes = []
    for step in range(9):
        t = 2000.0 + step * 25.0
        notes.append(NormalizedNote(f"fl_{step}_l", NoteType.FLICK, t, 2.0 + (step % 2), flick_dir=FlickDirection.UP, width=3.0))
        notes.append(NormalizedNote(f"fl_{step}_r", NoteType.FLICK, t, 8.0 + (step % 2), flick_dir=FlickDirection.UP, width=3.0))
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="tier4_cascade",
        difficulty="expert",
        lane_count=12,
        notes=notes,
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    orig_map = {n.note_id: n.start_ms for n in notes}
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            assert ev.time_ms - orig_map[ev.note_id] <= 44.0


def test_maa_touch_backend_pipelines_without_waiting_each_event() -> None:
    calls: list[tuple[str, str, int]] = []

    class Job:
        done = False

        def __init__(self, action: str, contact: int, succeeded: bool = True) -> None:
            self.action = action
            self.contact = contact
            self.succeeded = succeeded

        def wait(self) -> None:
            self.done = True
            calls.append(("wait", self.action, self.contact))

    class Controller:
        def post_touch_down(self, x: int, y: int, *, contact: int, pressure: int) -> Job:
            calls.append(("post", "down", contact))
            return Job("down", contact)

        def post_touch_move(self, x: int, y: int, *, contact: int, pressure: int) -> Job:
            calls.append(("post", "move", contact))
            return Job("move", contact)

        def post_touch_up(self, *, contact: int) -> Job:
            calls.append(("post", "up", contact))
            return Job("up", contact)

    events = [
        TouchEvent(0.0, TouchActionKind.DOWN, 0, 100, 200),
        TouchEvent(0.0, TouchActionKind.MOVE, 0, 150, 200),
        TouchEvent(0.0, TouchActionKind.UP, 0, 150, 200),
    ]
    backend = MaaControllerTouchBackend(Controller(), wait_ack=False)
    result = RhythmAutoPlayer(backend, clock_ms=lambda: 1000.0).play_events(events)
    assert result.completed
    # All posts finish before waits are drained at sync/release time.
    assert calls[:3] == [("post", "down", 0), ("post", "move", 0), ("post", "up", 0)]
    assert calls[3:] == [("wait", "down", 0), ("wait", "move", 0), ("wait", "up", 0)]


def test_compile_tap_duration_and_hold_release_clear_ms() -> None:
    """Custom tap_duration_ms keeps taps in 20ms and hold_release_clear_ms clears consecutive holds."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="win24",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("t1", NoteType.TAP, 500.0, 2.0),
            NormalizedNote("h1", NoteType.HOLD, 1000.0, 2.0, end_ms=1062.5),
            NormalizedNote("h2", NoteType.HOLD, 1062.5, 4.0, end_ms=1125.0),
        ],
    )
    events = compile_touch_events(
        chart,
        geometry,
        offset_ms=0.0,
        tap_duration_ms=20.0,
        hold_release_clear_ms=26.0,
    )
    t1_down = next(e.time_ms for e in events if e.note_id == "t1" and e.kind == TouchActionKind.DOWN)
    t1_up = next(e.time_ms for e in events if e.note_id == "t1" and e.kind == TouchActionKind.UP)
    assert pytest.approx(t1_up - t1_down, abs=0.01) == 20.0

    h1_up = next(e.time_ms for e in events if e.note_id == "h1" and e.kind == TouchActionKind.UP)
    h2_down = next(e.time_ms for e in events if e.note_id == "h2" and e.kind == TouchActionKind.DOWN)
    assert pytest.approx(h2_down - h1_up, abs=0.01) == 26.0

    with pytest.raises(ValueError):
        compile_touch_events(chart, geometry, tap_duration_ms=0.0)
    with pytest.raises(ValueError):
        compile_touch_events(chart, geometry, hold_release_clear_ms=-1.0)


def test_compile_without_two_finger_budget_preserves_flick_and_hold_durations() -> None:
    """Multi-stroke backends skip 2-finger shrinking so concurrent holds and flicks keep full span."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="multi_acc",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote("s1", NoteType.SLIDE, 1000.0, 1.5, end_ms=1300.0, end_lane=1.5, flick_dir=FlickDirection.UP, width=4.0, waypoints=[SlidePoint(1000.0, 1.5, 4.0), SlidePoint(1300.0, 1.5, 4.0)]),
            NormalizedNote("s2", NoteType.SLIDE, 1000.0, 6.5, end_ms=1300.0, end_lane=6.5, flick_dir=FlickDirection.UP, width=4.0, waypoints=[SlidePoint(1000.0, 6.5, 4.0), SlidePoint(1300.0, 6.5, 4.0)]),
            NormalizedNote("f1", NoteType.FLICK, 1325.0, 3.5, flick_dir=FlickDirection.UP, width=4.0),
            NormalizedNote("f2", NoteType.FLICK, 1325.0, 9.5, flick_dir=FlickDirection.UP, width=4.0),
        ],
    )
    fp = FlickProfile(lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0)
    events = compile_touch_events(
        chart,
        geometry,
        offset_ms=0.0,
        flick_profile=fp,
        hold_release_clear_ms=26.0,
        enforce_two_finger_budget=False,
    )
    f1_down = next(e.time_ms for e in events if e.note_id == "f1" and e.kind == TouchActionKind.DOWN)
    f1_up = next(e.time_ms for e in events if e.note_id == "f1" and e.kind == TouchActionKind.UP)
    assert pytest.approx(f1_up - f1_down, abs=0.01) == 76.0
    contacts_used = {e.contact for e in events if e.kind == TouchActionKind.DOWN}
    assert len(contacts_used) == 4


def test_compile_clears_moving_slide_tail_before_next_onset_preserving_final_x() -> None:
    """Moving-tail slides also retreat by hold_release_clear_ms while still reaching final lane x."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="slide_clear",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "s1",
                NoteType.SLIDE,
                1000.0,
                1.5,
                end_ms=1300.0,
                end_lane=5.5,
                waypoints=[
                    SlidePoint(1000.0, 1.5, 2.0),
                    SlidePoint(1285.0, 5.2, 2.0),
                    SlidePoint(1300.0, 5.5, 2.0),
                ],
            ),
            NormalizedNote("t1", NoteType.TAP, 1300.0, 9.5),
        ],
    )
    events = compile_touch_events(chart, geometry, offset_ms=0.0, hold_release_clear_ms=26.0)
    s1_up = next(e for e in events if e.note_id == "s1" and e.kind == TouchActionKind.UP)
    t1_down = next(e for e in events if e.note_id == "t1" and e.kind == TouchActionKind.DOWN)
    from maarhythm.rhythm.touch_scheduler import map_chart_lane_to_x

    assert pytest.approx(t1_down.time_ms - s1_up.time_ms, abs=0.01) == 26.0
    expected_final_x = int(round(map_chart_lane_to_x(5.5, 12, geometry)))
    assert abs(s1_up.x - expected_final_x) <= 1


def test_single_hold_does_not_absorb_flick_when_two_finger_serialization_fits() -> None:
    """When a slide overlaps a tap+flick block, compacting/delaying beats absorbing the flick into hold."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    chart = NormalizedChart(
        game=GameId.HOLODORI,
        song_id="m0349_slice",
        difficulty="expert",
        lane_count=12,
        notes=[
            NormalizedNote(
                "s1",
                NoteType.SLIDE,
                1000.0,
                7.5,
                end_ms=1600.0,
                end_lane=7.5,
                waypoints=[SlidePoint(1000.0, 7.5, 2.0), SlidePoint(1600.0, 7.5, 2.0)],
            ),
            NormalizedNote("t1", NoteType.TAP, 1150.0, 2.5),
            NormalizedNote("f1", NoteType.FLICK, 1150.0, 9.5, flick_dir=FlickDirection.UP),
            NormalizedNote("f2", NoteType.FLICK, 1175.0, 7.5, flick_dir=FlickDirection.UP),
        ],
    )
    fp = FlickProfile(lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0)
    events = compile_touch_events(
        chart,
        geometry,
        offset_ms=0.0,
        flick_profile=fp,
        tap_duration_ms=28.0,
        hold_release_clear_ms=26.0,
        enforce_two_finger_budget=True,
    )
    f2_downs = [e for e in events if e.note_id == "f2" and e.kind == TouchActionKind.DOWN]
    assert len(f2_downs) == 1
    assert abs(f2_downs[0].time_ms - (1175.0 - 6.0)) <= 45.0


def test_two_finger_budget_pulls_blocking_flick_before_delaying_tap() -> None:
    """Simultaneous hold + flick + tap followed +25ms later by flick pulls the blocking flick earlier instead of shifting the tap +16ms late."""
    from maarhythm.config.models import LaneGeometry
    from maarhythm.maa_plugins.rhythm_plugins import _HOLODORI_ANDROID_ACCESSIBILITY_FLICK_PROFILE

    geometry = LaneGeometry(lane_count=12, lane_left_x=320, lane_right_x=1280, judgment_y=612, spawn_y=120)
    fp = _HOLODORI_ANDROID_ACCESSIBILITY_FLICK_PROFILE
    chart = NormalizedChart(
        song_id="m0349_triad",
        difficulty="expert",
        game=GameId.HOLODORI,
        lane_count=12,
        notes=[
            NormalizedNote(
                note_id="hold",
                note_type=NoteType.SLIDE,
                start_ms=1000.0,
                lane=7.5,
                end_ms=1600.0,
                end_lane=7.5,
                waypoints=[SlidePoint(time_ms=1000.0, lane=7.5), SlidePoint(time_ms=1600.0, lane=7.5)],
            ),
            NormalizedNote(
                note_id="f1",
                note_type=NoteType.FLICK,
                start_ms=1150.0,
                lane=9.5,
                end_ms=1150.0,
                end_lane=9.5,
                flick_dir=FlickDirection.UP,
            ),
            NormalizedNote(
                note_id="tap",
                note_type=NoteType.TAP,
                start_ms=1150.0,
                lane=2.5,
                end_ms=1150.0,
                end_lane=2.5,
            ),
            NormalizedNote(
                note_id="f2",
                note_type=NoteType.FLICK,
                start_ms=1175.0,
                lane=7.5,
                end_ms=1175.0,
                end_lane=7.5,
                flick_dir=FlickDirection.UP,
            ),
        ],
    )
    events = compile_touch_events(
        chart,
        geometry,
        offset_ms=0.0,
        flick_profile=fp,
        min_slide_move_interval_ms=34.0,
        tap_duration_ms=20.0,
        hold_release_clear_ms=26.0,
        enforce_two_finger_budget=True,
    )
    tap_downs = [e for e in events if e.note_id == "tap" and e.kind == TouchActionKind.DOWN]
    f2_downs = [e for e in events if e.note_id == "f2" and e.kind == TouchActionKind.DOWN]
    assert len(tap_downs) == 1 and tap_downs[0].time_ms <= 1157.0
    assert len(f2_downs) == 1 and f2_downs[0].time_ms <= 1182.0


def test_rhythm_auto_player_uses_timed_lead_dispatch():
    from maarhythm.rhythm.touch_scheduler import TouchEvent

    class _TimedBackend:
        lead_ms = 55.0

        def __init__(self, clock_box):
            self.clock_box = clock_box
            self.sent = []
            self.synced = 0
            self.released = 0

        def touch_down(self, contact, x, y, pressure=1):
            raise AssertionError("fallback path should not be called")

        def touch_move(self, contact, x, y, pressure=1):
            raise AssertionError("fallback path should not be called")

        def touch_up(self, contact):
            raise AssertionError("fallback path should not be called")

        def post_timed_event(self, event, target_ms, now_ms):
            self.sent.append((event.kind, event.contact, target_ms, now_ms))

        def sync(self):
            self.synced += 1

        def release_all(self):
            self.released += 1

    now = [1000.0]

    def fake_sleep(dt_s: float) -> None:
        now[0] += dt_s * 1000.0

    backend = _TimedBackend(now)
    events = [
        TouchEvent(time_ms=120.0, kind=TouchActionKind.DOWN, contact=0, x=500, y=800, note_id="n1"),
        TouchEvent(time_ms=150.0, kind=TouchActionKind.UP, contact=0, x=500, y=800, note_id="n1"),
    ]
    res = RhythmAutoPlayer(backend, clock_ms=lambda: now[0], sleep_fn=fake_sleep).play_events(
        events, song_start_ms=1000.0, max_lateness_ms=10.0
    )
    assert res.completed and not res.aborted
    assert backend.synced == 1 and backend.released == 1
    assert backend.sent[0] == (TouchActionKind.DOWN, 0, 1120.0, 1065.0)
    assert backend.sent[1] == (TouchActionKind.UP, 0, 1150.0, 1095.0)


def test_staircase_burst_compresses_adjacent_flicks_without_overlap() -> None:
    """25ms staircase flicks under Accessibility keep >=38ms gesture lifetime for 60Hz Horodori and <=2 active fingers."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(
        lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0,
        terminal_window_ms=0.0,
    )
    notes = [
        NormalizedNote(f"f{i}", NoteType.FLICK, 10000.0 + i * 25.0, float(1.5 + i), flick_dir=FlickDirection.UP)
        for i in range(6)
    ]
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="stair25", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile, enforce_two_finger_budget=True)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


    for i in range(6):
        down_i = min(e.time_ms for e in events if e.note_id == f"f{i}" and e.kind == TouchActionKind.DOWN)
        up_i = max(e.time_ms for e in events if e.note_id == f"f{i}" and e.kind == TouchActionKind.UP)
        assert 38.0 <= (up_i - down_i) <= 44.0


def test_injected_flick_tracks_moving_slide_x() -> None:
    """In-place flick injection onto a diagonal slide must keep tracking the slide's X path."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(
        lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0,
    )
    from maarhythm.rhythm.ir import SlidePoint
    s1 = NormalizedNote(
        "s1", NoteType.SLIDE, 1000.0, 1.0, end_ms=1600.0, end_lane=6.0, width=2.0,
        waypoints=[
            SlidePoint(1000.0, 1.0, 2.0),
            SlidePoint(1250.0, 3.0, 2.0),
            SlidePoint(1320.0, 4.5, 2.0),
            SlidePoint(1600.0, 6.0, 2.0),
        ],
    )
    s2 = NormalizedNote(
        "s2", NoteType.SLIDE, 1000.0, 10.0, end_ms=1600.0, end_lane=10.0, width=2.0,
    )
    flick = NormalizedNote("flk", NoteType.FLICK, 1280.0, 5.5, width=12.0, flick_dir=FlickDirection.UP)
    chart = NormalizedChart(
        game=GameId.HOLODORI, song_id="inj_move", difficulty="expert", lane_count=12, notes=[s1, s2, flick]
    )
    events = compile_touch_events(
        chart, geometry, offset_ms=0.0, min_slide_move_interval_ms=42.0,
        flick_profile=profile, enforce_two_finger_budget=True,
    )
    s1_moves = [e for e in events if e.note_id == "s1" and 1260.0 <= e.time_ms <= 1340.0]
    flick_peak = min(s1_moves, key=lambda e: e.y)
    assert flick_peak.y < int(round(geometry.judgment_y)) - 80
    peak_xs = [e.x for e in s1_moves if e.y == flick_peak.y]
    # Should advance rightward along s1 rather than freezing all upward/peak points at start X
    assert peak_xs[-1] > s1_moves[0].x + 20


def test_dense_double_chord_cascade_coalesces_into_two_continuous_sweeps() -> None:
    """m0350-style 25ms double-chord flick cascades coalesce into two continuous sweeps (<=2 active, >=80ms span)."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(
        lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0,
    )
    notes = []
    for step in range(8):
        t = 5000.0 + step * 25.0
        if step % 2 == 0 and step in (2, 6):
            notes.append(NormalizedNote(f"w_{step}", NoteType.FLICK, t, 5.5, flick_dir=FlickDirection.UP, width=12.0))
        else:
            notes.append(NormalizedNote(f"l_{step}", NoteType.FLICK, t, 1.5 + 2.0 * (step % 2), flick_dir=FlickDirection.UP, width=4.0))
            notes.append(NormalizedNote(f"r_{step}", NoteType.FLICK, t, 9.5 - 2.0 * (step % 2), flick_dir=FlickDirection.UP, width=4.0))
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0350_cas", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile, enforce_two_finger_budget=True)
    downs = [e for e in events if e.kind == TouchActionKind.DOWN]
    assert len(downs) == 2
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)




def test_hold_after_tight_flick_pulls_flick_clear_within_two_finger_budget() -> None:
    """When a slide overlaps a flick and a new slide starts +6ms after the flick, pull flick earlier to stay <=2."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(
        lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0,
    )
    from maarhythm.rhythm.ir import SlidePoint
    notes = [
        NormalizedNote("s1", NoteType.SLIDE, 18518.5, 7.0, end_ms=19074.1, end_lane=1.5, width=3.0,
                       waypoints=[SlidePoint(18518.5, 7.0, 3.0), SlidePoint(19074.1, 1.5, 3.0)]),
        NormalizedNote("f0", NoteType.FLICK, 18796.3, 1.5, width=4.0, flick_dir=FlickDirection.UP),
        NormalizedNote("f1", NoteType.FLICK, 18888.9, 3.5, width=4.0, flick_dir=FlickDirection.UP),
        NormalizedNote("s2", NoteType.SLIDE, 18888.9, 10.0, end_ms=19074.1, end_lane=10.0, width=3.0),
    ]
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0385_c2", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile, enforce_two_finger_budget=True)
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)




def test_three_note_flick_staircase_with_concurrent_tap_coalesces() -> None:
    """m0350-style 3-note monotonic flick staircase overlapping one tap coalesces cleanly."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(
        lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0,
    )
    notes = [
        NormalizedNote("tap_r", NoteType.TAP, 42000.0, 9.5, width=2.0),
        NormalizedNote("f0", NoteType.FLICK, 42000.0, 1.5, width=2.0, flick_dir=FlickDirection.UP),
        NormalizedNote("f1", NoteType.FLICK, 42025.0, 3.5, width=2.0, flick_dir=FlickDirection.UP),
        NormalizedNote("f2", NoteType.FLICK, 42050.0, 5.5, width=2.0, flick_dir=FlickDirection.UP),
    ]
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0350_3f", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile, enforce_two_finger_budget=True)
    downs = [e for e in events if e.kind == TouchActionKind.DOWN]
    assert len(downs) == 2
    ups = {e.contact: e for e in events if e.kind == TouchActionKind.UP}
    tap_down = next(e for e in downs if e.note_id == "tap_r")
    sweep_down = next(e for e in downs if e.note_id == "f0")
    assert ups[tap_down.contact].time_ms - tap_down.time_ms >= 26.0
    assert ups[sweep_down.contact].time_ms - sweep_down.time_ms >= 80.0
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)




def test_two_note_flick_staircase_after_endflick_with_concurrent_slide_coalesces() -> None:
    """m0350-style 2-note flick pair after an end-flicked slide (concurrent w/ another slide) coalesces."""
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(
        lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0,
    )
    notes = [
        NormalizedNote("prev_s", NoteType.SLIDE, 60300.0, 5.5, end_ms=60600.0, end_lane=5.5, width=4.0, flick_dir=FlickDirection.UP,
                       waypoints=[SlidePoint(60300.0, 5.5, 4.0), SlidePoint(60600.0, 5.5, 4.0)]),
        NormalizedNote("hold_r", NoteType.SLIDE, 60600.0, 9.5, end_ms=61500.0, end_lane=9.5, width=4.0,
                       waypoints=[SlidePoint(60600.0, 9.5, 4.0), SlidePoint(61500.0, 9.5, 4.0)]),
        NormalizedNote("f0", NoteType.FLICK, 60625.0, 7.5, width=4.0, flick_dir=FlickDirection.UP),
        NormalizedNote("f1", NoteType.FLICK, 60650.0, 9.5, width=4.0, flick_dir=FlickDirection.UP),
    ]
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0350_2f", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(chart, geometry, offset_ms=0.0, flick_profile=profile, enforce_two_finger_budget=True)
    downs = [e for e in events if e.kind == TouchActionKind.DOWN]
    assert [e.note_id for e in downs] == ["prev_s", "hold_r", "f0"]
    ups = {e.contact: e for e in events if e.kind == TouchActionKind.UP}
    f0_down = downs[2]
    assert f0_down.time_ms <= 60632.0
    assert ups[f0_down.contact].time_ms - f0_down.time_ms >= 44.0
    assert ups[f0_down.contact].x > f0_down.x
    active: set[int] = set()
    for ev in events:
        if ev.kind == TouchActionKind.DOWN:
            active.add(ev.contact)
            assert len(active) <= 2
        elif ev.kind == TouchActionKind.UP:
            active.discard(ev.contact)


def test_flick_before_tight_tap_caps_duration_to_clear_next_onset() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0)
    notes = [
        NormalizedNote("f0", NoteType.FLICK, 117625.0, 8.5, width=4.0, flick_dir=FlickDirection.UP),
        NormalizedNote("t1", NoteType.TAP, 117675.0, 4.0, width=5.0),
    ]
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0350_trill", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(
        chart, geometry, offset_ms=0.0, flick_profile=profile,
        hold_release_clear_ms=26.0, enforce_two_finger_budget=True,
    )
    f0_evs = [e for e in events if e.note_id == "f0"]
    t1_down = next(e for e in events if e.note_id == "t1" and e.kind == TouchActionKind.DOWN)
    f0_down, f0_up = f0_evs[0], f0_evs[-1]
    assert f0_up.time_ms <= t1_down.time_ms - 8.0
    assert f0_up.time_ms - f0_down.time_ms >= 36.0


def test_hold_end_flick_pulls_start_earlier_to_preserve_38ms_swipe() -> None:
    geometry = get_game_profile(GameId.HOLODORI).default_lane_geometry
    profile = touch_scheduler.FlickProfile(lead_ms=6.0, duration_ms=64.0, distance_px=175, steps=4, release_ms=12.0)
    notes = [
        NormalizedNote("h0", NoteType.HOLD, 60000.0, 1.5, end_ms=60300.0, end_lane=1.5, width=4.0, flick_dir=FlickDirection.UP),
        NormalizedNote("h1", NoteType.HOLD, 60300.0, 5.5, end_ms=60600.0, end_lane=5.5, width=4.0, flick_dir=FlickDirection.UP),
        NormalizedNote("f0", NoteType.FLICK, 60325.0, 3.5, width=4.0, flick_dir=FlickDirection.UP),
    ]
    chart = NormalizedChart(game=GameId.HOLODORI, song_id="m0350_h_ef", difficulty="expert", lane_count=12, notes=notes)
    events = compile_touch_events(
        chart, geometry, offset_ms=0.0, flick_profile=profile,
        hold_release_clear_ms=26.0, enforce_two_finger_budget=True,
    )
    h0_moves = [e for e in events if e.note_id == "h0" and e.kind == TouchActionKind.MOVE]
    h0_up = next(e for e in events if e.note_id == "h0" and e.kind == TouchActionKind.UP)
    assert h0_moves[0].time_ms < 60300.0
    assert h0_up.time_ms - 60286.0 >= 36.0

