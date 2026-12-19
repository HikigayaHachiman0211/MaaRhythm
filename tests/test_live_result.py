from types import SimpleNamespace

import pytest

from maarhythm.maa_plugins import runtime
from maarhythm.rhythm.result import parse_live_result


@pytest.mark.parametrize(
    ("texts", "state"),
    [
        (["FAST 24 SLOW 4"], "unknown"),
        (["ALL PERFECT", "FULL COMBO"], "unknown"),
        (["演出前设置", "音符速度", "FAST 24 SLOW 4"], "settings"),
        (["NO LIFE", "生命值已耗尽。", "MISS"], "no_life"),
        (["SCORE", "LIFE 300", "MISS"], "live"),
        (["PERFECT 900", "GREAT 0", "GOOD 0", "MISS 0", "FAST 0 SLOW 0"], "unknown"),
        (["PERFECT 900", "PERFECT 990", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0"], "unknown"),
        (["PERFECT 0", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0"], "unknown"),
    ],
)
def test_incomplete_or_non_result_ocr_never_verifies_ap_or_timing(texts, state):
    result = parse_live_result(texts)
    assert result.state == state
    assert result.verified is False
    assert result.all_perfect is False
    assert result.fast_slow is None


def test_perfect_requires_all_numbered_judgment_counts_and_matching_known_total():
    lines = ["LIVE RESULT", "PERFECT １，０２４", "GREAT 0", "GOOD 0 BAD 0", "MISS 0"]

    result = parse_live_result(lines, expected_note_count=1024)
    assert result.state == "result"
    assert result.verified is True
    assert result.perfect == result.total == 1024
    assert result.all_perfect is True

    mismatch = parse_live_result(lines, expected_note_count=1034)
    assert mismatch.state == "result"
    assert mismatch.verified is False
    assert mismatch.all_perfect is False


def test_full_combo_with_great_counts_is_not_all_perfect():
    lines = ["FULL COMBO", "PERFECT 800", "GREAT 32", "GOOD 0", "BAD 0", "MISS 0", "早：20", "遅：12"]
    result = parse_live_result(lines, expected_note_count=832)

    assert result.state == "result"
    assert result.verified is True
    assert result.great == 32
    assert result.all_perfect is False
    assert result.fast_slow is not None
    assert (result.fast_slow.fast, result.fast_slow.slow) == (20, 12)

    mismatch = parse_live_result(lines, expected_note_count=833)
    assert mismatch.fast_slow is None


def test_separately_boxed_counts_match_geometry_with_repeated_zero_values():
    entries = [
        ("321", (260, 112, 35, 18)),
        ("0", (261, 235, 21, 18)),
        ("0", (261, 153, 21, 18)),
        ("0", (261, 276, 21, 18)),
        ("0", (261, 194, 21, 18)),
        ("999", (150, 14, 40, 16)),
        ("PERFECT", (120, 112, 76, 18)),
        ("GREAT", (120, 153, 55, 18)),
        ("GOOD", (120, 194, 50, 18)),
        ("BAD", (120, 235, 35, 18)),
        ("MISS", (120, 276, 40, 18)),
    ]

    result = parse_live_result(entries)
    assert result.perfect == 321
    assert result.all_perfect is True


def test_ocr_entries_keep_duplicate_numbers_and_existing_wrapper_shape():
    items = [SimpleNamespace(text="0", box=[200, y, 18, 18]) for y in (100, 140)]
    result = SimpleNamespace(hit=True, all_results=items)
    context = SimpleNamespace(run_recognition=lambda *a, **kw: result)

    entries = runtime.extract_ocr_entries(context, None)
    assert entries == [("0", (200, 100, 18, 18)), ("0", (200, 140, 18, 18))]
    assert runtime.extract_ocr_lines_and_boxes(context, None) == (["0", "0"], {"0": (200, 140, 18, 18)})


def test_fast_slow_infers_occluded_sibling_pill_when_determinable():
    ap_missing_fast = parse_live_result(
        ["PERFECT 1341", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0", "SLOW 0"],
        expected_note_count=1341,
    )
    assert ap_missing_fast.fast is None and ap_missing_fast.slow == 0
    stats_ap = ap_missing_fast.fast_slow
    assert stats_ap is not None and (stats_ap.fast, stats_ap.slow) == (0, 0)

    one_great_missing_slow = parse_live_result(
        ["PERFECT 2021", "GREAT 1", "GOOD 0", "BAD 0", "MISS 0", "FAST 0"],
        expected_note_count=2022,
    )
    stats_slow = one_great_missing_slow.fast_slow
    assert stats_slow is not None and (stats_slow.fast, stats_slow.slow) == (0, 1)

    neither_pill = parse_live_result(
        ["PERFECT 100", "GREAT 0", "GOOD 0", "BAD 0", "MISS 0"],
        expected_note_count=100,
    )
    assert neither_pill.fast_slow is None
    assert parse_live_result(["Live Portal", "SOLO", "个人演出", "共同演出"]).state == "live_portal"
