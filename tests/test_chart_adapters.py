"""Tests for Bestdori, OurNotes, and Holodori chart adapters."""

import pytest

from maarhythm.config.models import GameId
from maarhythm.rhythm.adapters import (
    BestdoriAdapter,
    HolodoriAdapter,
    OurNotesAdapter,
    get_chart_adapter,
)
from maarhythm.rhythm.ir import FlickDirection, NoteType


def test_bestdori_adapter_handles_bpm_changes_holds_slides_and_directional_flicks() -> None:
    raw = [
        {"type": "BPM", "beat": 0.0, "bpm": 120.0},
        {"type": "Single", "beat": 2.0, "lane": 3},  # 1000 ms
        {"type": "BPM", "beat": 4.0, "bpm": 240.0},  # at 2000 ms
        {"type": "Directional", "beat": 6.0, "lane": 5, "direction": "Left", "width": 2},  # 2500 ms, lane 4.5
        {"type": "Long", "connections": [{"beat": 4.0, "lane": 1}, {"beat": 6.0, "lane": 1}]},
        {
            "type": "Slide",
            "connections": [
                {"beat": 8.0, "lane": 0},
                {"beat": 9.0, "lane": 3},
                {"beat": 10.0, "lane": 6, "flick": True},
            ],
        },
    ]
    chart = BestdoriAdapter().parse(raw, song_id="test", difficulty="expert")
    assert chart.game == GameId.BANDORI
    assert chart.lane_count == 7
    assert len(chart.notes) == 4

    tap = chart.notes[0]
    assert tap.note_type == NoteType.TAP
    assert tap.start_ms == pytest.approx(1000.0)
    assert tap.lane == pytest.approx(3.0)

    hold = chart.notes[1]
    assert hold.note_type == NoteType.HOLD
    assert hold.start_ms == pytest.approx(2000.0)
    assert hold.end_ms == pytest.approx(2500.0)

    dflick = chart.notes[2]
    assert dflick.note_type == NoteType.DIRECTIONAL_FLICK
    assert dflick.start_ms == pytest.approx(2500.0)
    assert dflick.lane == pytest.approx(4.5)
    assert dflick.flick_dir == FlickDirection.LEFT

    slide = chart.notes[3]
    assert slide.note_type == NoteType.SLIDE
    assert slide.flick_dir == FlickDirection.UP
    assert len(slide.waypoints) == 3
    assert slide.end_ms == pytest.approx(3500.0)


def test_ournotes_adapter_parses_beats_and_directional_flicks() -> None:
    raw = {
        "lane_count": 7,
        "bpm_changes": [{"beat": 0.0, "bpm": 150.0}],
        "notes": [
            {"id": "n1", "type": "tap", "beat": 1.0, "lane": 2},
            {"id": "n2", "type": "flick", "beat": 2.0, "lane": 4, "direction": "right"},
            {"id": "n3", "type": "hold", "beat": 3.0, "end_beat": 5.0, "lane": 0},
            {
                "id": "n4",
                "type": "slide",
                "waypoints": [{"beat": 6.0, "lane": 1}, {"beat": 7.0, "lane": 5}],
            },
        ],
    }
    chart = OurNotesAdapter().parse(raw, song_id="on_test", difficulty="hard")
    assert chart.game == GameId.OURNOTES
    assert chart.notes[0].start_ms == pytest.approx(400.0)
    assert chart.notes[1].note_type == NoteType.DIRECTIONAL_FLICK
    assert chart.notes[1].flick_dir == FlickDirection.RIGHT
    assert chart.notes[2].end_ms == pytest.approx(2000.0)
    assert chart.notes[3].note_type == NoteType.SLIDE


def test_holodori_adapter_supports_6_and_12_lanes_and_multi_width() -> None:
    raw = {
        "laneCount": 12,
        "offsetMs": 50.0,
        "notes": [
            {"id": "h1", "type": "tap", "timeMs": 400, "lane": 4, "width": 2},  # center 4.5
            {"id": "h2", "type": "flick", "timeMs": 800, "lane": 10, "flickDirection": "up"},
            {"id": "h3", "type": "hold", "timeMs": 1000, "durationMs": 500, "lane": 2},
            {"id": "h4", "type": "slide", "path": [{"timeMs": 1600, "lane": 1}, {"timeMs": 1900, "lane": 8}]},
        ],
    }
    chart = HolodoriAdapter().parse(raw, song_id="hd_test", difficulty="master")
    assert chart.game == GameId.HOLODORI
    assert chart.lane_count == 12
    assert chart.expected_combo is None
    assert chart.source_sha256 is None
    assert chart.notes[0].start_ms == pytest.approx(450.0)
    assert chart.notes[0].lane == pytest.approx(4.5)
    assert chart.notes[1].note_type == NoteType.FLICK
    assert chart.notes[2].end_ms == pytest.approx(1550.0)
    assert chart.notes[3].waypoints[-1].lane == pytest.approx(8.0)


@pytest.mark.parametrize("metadata", [{"expected_combo": True}, {"expected_combo": 0}, {"source_sha256": "bad"}])
def test_holodori_adapter_rejects_invalid_import_metadata(metadata: dict) -> None:
    with pytest.raises(ValueError):
        HolodoriAdapter().parse(metadata, song_id="test", difficulty="expert")


def test_chart_adapter_registry() -> None:
    assert isinstance(get_chart_adapter(GameId.BANDORI), BestdoriAdapter)
    assert isinstance(get_chart_adapter(GameId.OURNOTES), OurNotesAdapter)
    assert isinstance(get_chart_adapter(GameId.HOLODORI), HolodoriAdapter)
