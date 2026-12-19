"""Exercise the optional offline importer with a hand-authored Holodori chart."""

import hashlib
import json

import pytest

from maarhythm.config.models import GameId
from maarhythm.rhythm.chart_cache import ChartRepository
from maarhythm.rhythm.ir import FlickDirection, NoteType
from tools.import_holodori_chart import main


SYNTHETIC_SUS = """\
#MUSIC_ID synthetic
#WAVEOFFSET 0.125
#BPM01: 120
#BPM02: 240
#00008: 01
#00108: 02
#00012: 0x02120x01
#000340: 00120000
#001360: 00220000
#00156: 00120000
#0015c: 00001100
#002381: 11002100
"""
# Two single notes, nine judgments on the slide, and five on the hold.
EXPECTED_COMBO = 16


@pytest.fixture
def run_import(tmp_path):
    pytest.importorskip("rg_converters")
    source = tmp_path / "test.sus"
    charts = tmp_path / "charts"

    def run(chart=SYNTHETIC_SUS, combo=EXPECTED_COMBO):
        source.write_text(chart, encoding="utf-8")
        raw = source.read_bytes()
        code = main([
            str(source), "--song-id", "synthetic", "--difficulty", "Expert",
            "--expected-combo", str(combo), "--charts-dir", str(charts),
        ])
        assert source.read_bytes() == raw
        return code, raw

    return run, charts


def test_import_preserves_timing_geometry_and_flicks(run_import):
    run, charts = run_import
    code, source = run()
    assert code == 0

    raw = json.loads((charts / "holodori" / "synthetic_expert.json").read_text())
    assert raw["expected_combo"] == EXPECTED_COMBO
    assert raw["source_sha256"] == hashlib.sha256(source).hexdigest()
    chart = ChartRepository(charts).load_chart(GameId.HOLODORI, "synthetic", "expert")
    assert chart.lane_count == 12
    assert chart.expected_combo == EXPECTED_COMBO
    assert chart.source_sha256 == raw["source_sha256"]
    slide, tap, flick, hold = chart.notes
    assert slide.note_type == NoteType.SLIDE
    assert slide.flick_dir == FlickDirection.UP
    assert [p.time_ms for p in slide.waypoints] == pytest.approx([375, 1875, 2125])
    assert [p.lane for p in slide.waypoints] == pytest.approx([2.5, 4.0, 4.5])
    assert (tap.note_type, tap.start_ms, tap.lane) == (NoteType.TAP, 875, 0.5)
    assert (flick.note_type, flick.start_ms, flick.lane) == (NoteType.FLICK, 2375, 10)
    assert flick.flick_dir == FlickDirection.UP
    assert (hold.note_type, hold.start_ms, hold.end_ms, hold.lane) == (NoteType.HOLD, 2875, 3375, 6)


def test_import_preserves_existing_file_on_combo_mismatch(run_import, capsys):
    run, charts = run_import
    output = charts / "holodori" / "synthetic_expert.json"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"previous chart")
    code, _ = run(combo=EXPECTED_COMBO - 1)
    assert code != 0
    assert "expected 15, parsed 16" in capsys.readouterr().err
    assert output.read_bytes() == b"previous chart"


def test_import_preserves_invisible_slide_waypoint(run_import):
    run, charts = run_import
    code, _ = run(chart=SYNTHETIC_SUS + "#000330: 00005100\n")
    assert code == 0
    slide = ChartRepository(charts).load_chart(GameId.HOLODORI, "synthetic", "expert").notes[0]
    assert [point.time_ms for point in slide.waypoints] == pytest.approx([375, 875, 1875, 2125])
    assert [point.lane for point in slide.waypoints] == pytest.approx([2.5, 1, 10 / 3, 4.5])


@pytest.mark.parametrize(("chart", "error"), [
    (SYNTHETIC_SUS + "#000350: 00004100\n", "Bézier"),
    (SYNTHETIC_SUS + "#00054: 00220000\n", "easing"),
    (SYNTHETIC_SUS + "#00012: 0x0\n", "line"),
    (SYNTHETIC_SUS + "#004372: 21\n", "complete slides"),
    (SYNTHETIC_SUS.replace("#00108: 02", "#00108: 03"), "undefined BPM"),
    (SYNTHETIC_SUS.replace("#MUSIC_ID synthetic", "#MUSIC_ID other"), "song ID"),
])
def test_import_rejects_unsupported_or_malformed_chart(run_import, capsys, chart, error):
    run, charts = run_import
    code, _ = run(chart=chart)
    assert code != 0
    assert error in capsys.readouterr().err
    assert not charts.exists()


def test_import_directory_loads_official_filenames_through_chart_cache(tmp_path, capsys):
    pytest.importorskip("rg_converters")
    sources = tmp_path / "sus"
    nested = sources / "jp"
    nested.mkdir(parents=True)
    charts = tmp_path / "charts"
    expert_sus = SYNTHETIC_SUS.replace("#MUSIC_ID synthetic", "#MUSIC_ID m0303").encode("utf-8")
    (nested / "chart_m0303_EXPERT.SUS").write_bytes(expert_sus)
    (sources / "m0040_hard.sus").write_text(
        SYNTHETIC_SUS.replace("#MUSIC_ID synthetic", "#MUSIC_ID m0040"), encoding="utf-8",
    )
    (sources / "README.txt").write_text("Ignore files other than SUS.", encoding="utf-8")

    assert main([str(sources), "--charts-dir", str(charts)]) == 0

    cache = ChartRepository(charts)
    expert = cache.load_chart(GameId.HOLODORI, "m0303", "expert")
    hard = cache.load_chart(GameId.HOLODORI, "m0040", "hard")
    assert expert.expected_combo == hard.expected_combo == EXPECTED_COMBO
    assert expert.source_sha256 == hashlib.sha256(expert_sus).hexdigest()
    assert len(expert.notes) == len(hard.notes) == 4
    assert "2 imported, 0 failed" in capsys.readouterr().out


def test_import_directory_reports_invalid_and_duplicate_files_without_overwriting_them(tmp_path, capsys):
    pytest.importorskip("rg_converters")
    sources = tmp_path / "sus"
    sources.mkdir()
    charts = tmp_path / "charts"
    existing = charts / "holodori" / "m0303_expert.json"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"previous chart")
    source_ids = {
        "chart_m0303_expert.sus": "m0303",
        "m0303_EXPERT.SUS": "m0303",
        "chart_m0040_master.sus": "m0040",
        "chart_m0041_normal.sus": "m0040",
        "chart_m0042_easy.sus": "m0042",
        "missing-id.sus": "m0043",
    }
    for filename, song_id in source_ids.items():
        (sources / filename).write_text(
            SYNTHETIC_SUS.replace("#MUSIC_ID synthetic", f"#MUSIC_ID {song_id}"), encoding="utf-8",
        )

    assert main([str(sources), "--charts-dir", str(charts)]) == 1

    messages = capsys.readouterr()
    assert "1 imported, 5 failed" in messages.out
    for filename in source_ids.keys() - {"chart_m0042_easy.sus"}:
        assert filename in messages.err
    assert "Duplicate" in messages.err
    assert "master" in messages.err
    assert "song ID 'm0040' differs from 'm0041'" in messages.err
    assert existing.read_bytes() == b"previous chart"
    assert sorted(file.name for file in existing.parent.iterdir()) == ["m0042_easy.json", "m0303_expert.json"]
