"""Post-live FAST/SLOW OCR parser and EMA offset calibrator."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from maarhythm.config.serialization import JsonModelMixin, require_ge

_FAST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:FAST|早)\s*[:：]?\s*(\d+)", re.IGNORECASE),
    re.compile(r"(\d+)\s*(?:FAST|早)", re.IGNORECASE),
)

_SLOW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:SLOW|晚|遅)\s*[:：]?\s*(\d+)", re.IGNORECASE),
    re.compile(r"(\d+)\s*(?:SLOW|晚|遅)", re.IGNORECASE),
)


@dataclass
class FastSlowStats(JsonModelMixin):
    """Judgment summary parsed from post-live result screen."""

    fast: int
    slow: int
    perfect: int = 0
    great: int = 0
    good: int = 0
    miss: int = 0

    def __post_init__(self) -> None:
        require_ge(self.fast, 0, "fast")
        require_ge(self.slow, 0, "slow")
        require_ge(self.perfect, 0, "perfect")
        require_ge(self.great, 0, "great")
        require_ge(self.good, 0, "good")
        require_ge(self.miss, 0, "miss")


def _match_first_int(text: str, patterns: tuple[re.Pattern[str], ...]) -> int | None:
    for pat in patterns:
        m = pat.search(text)
        if m:
            return int(m.group(1))
    return None


def parse_fast_slow_from_ocr(ocr_texts: Iterable[str]) -> FastSlowStats | None:
    """Extract FAST and SLOW counts from EN/CN/JP OCR strings."""
    combined = " ".join(t.strip() for t in ocr_texts if t and t.strip())
    if not combined:
        return None
    fast = _match_first_int(combined, _FAST_PATTERNS)
    slow = _match_first_int(combined, _SLOW_PATTERNS)
    if fast is None or slow is None:
        return None
    return FastSlowStats(fast=fast, slow=slow)


def compute_offset_adjustment(
    stats: FastSlowStats,
    current_offset_ms: float,
    step_gain_ms: float = 18.0,
    ema_alpha: float = 0.35,
    min_samples: int = 5,
    max_offset_ms: float = 250.0,
) -> tuple[float, float]:
    """Compute EMA-smoothed offset update from FAST/SLOW skew.

    Positive offset_ms delays scheduled taps (correcting FAST / early hits).
    Negative offset_ms advances scheduled taps (correcting SLOW / late hits).
    Returns (new_offset_ms, applied_delta_ms).
    """
    total = stats.fast + stats.slow
    if total < min_samples:
        return current_offset_ms, 0.0

    ratio = float(stats.fast - stats.slow) / float(total)
    raw_delta = ratio * step_gain_ms
    smoothed_delta = ema_alpha * raw_delta
    updated = max(-max_offset_ms, min(max_offset_ms, current_offset_ms + smoothed_delta))
    return updated, updated - current_offset_ms


def compute_adaptive_offset_update(
    stats: FastSlowStats,
    current_offset_ms: float,
    *,
    max_offset_ms: float = 250.0,
    prev_delta_ms: float = 0.0,
) -> tuple[float, float]:
    """Scale offset step by error severity, support small-sample tails, and damp reversals."""
    skew_total = stats.fast + stats.slow
    if skew_total <= 0:
        return current_offset_ms, 0.0
    # Zero Greats across >= 200 Perfects indicates timing is already centered; ignore isolated <= 4 Bad/Miss outliers.
    if stats.great == 0 and stats.perfect >= 200 and skew_total <= 4:
        return current_offset_ms, 0.0
    balance = float(stats.fast - stats.slow) / float(skew_total)
    if abs(balance) < 1e-6:
        return current_offset_ms, 0.0

    judged_total = max(1, stats.perfect + stats.great + stats.good + stats.miss)
    error_rate = float(skew_total) / float(judged_total)
    good_rate = float(stats.good) / float(judged_total)

    if error_rate >= 0.55 or good_rate >= 0.08:
        step_ms = 28.0
    elif (stats.good >= 3 and error_rate >= 0.015) or stats.good >= 10 or error_rate >= 0.20:
        step_ms = 22.0
    elif skew_total >= 15 or error_rate >= 0.03:
        step_ms = 10.0 + 12.0 * min(1.0, error_rate / 0.20)
    else:
        step_ms = min(6.5, 2.2 + 0.32 * float(skew_total))

    raw_delta = balance * step_ms
    if prev_delta_ms != 0.0 and (raw_delta * prev_delta_ms) < 0.0:
        raw_delta *= 0.5
    updated = max(-max_offset_ms, min(max_offset_ms, current_offset_ms + raw_delta))
    return updated, updated - current_offset_ms
