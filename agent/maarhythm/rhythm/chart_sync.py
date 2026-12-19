"""Match a live opening to a local chart using multi-frame regression."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from statistics import median, quantiles
import time

from maarhythm.config.models import GameId
from maarhythm.rhythm.fast_capture import FastFrameCapture
from maarhythm.rhythm.highway import (
    HighwayTransform,
    compute_scaled_controller_size,
    detect_highway_state,
    get_highway_spec,
)
from maarhythm.rhythm.ir import NormalizedChart, NormalizedNote, NoteType
from maarhythm.rhythm.vision_player import DetectedNoteSegment, VisionNoteDetector, VisionNoteKind


@dataclass(frozen=True)
class ChartSync:
    song_start_ms: float
    controller_width: int
    controller_height: int
    scroll_rate: float
    phase_spread_ms: float


@dataclass(frozen=True)
class _FrameObs:
    frame_ms: float
    raw_width: int
    raw_height: int
    bars: tuple[DetectedNoteSegment, ...]


@dataclass(frozen=True)
class _RegressionFit:
    rate: float
    song_start_ms: float
    residuals_ms: tuple[float, ...]
    motion_rate: float | None


def _note_lane_band_at(note: NormalizedNote, time_ms: float) -> tuple[float, float]:
    """Return expected (lane_center, width) for a hold or slide at chart time_ms."""
    if note.note_type == NoteType.SLIDE and note.waypoints:
        wps = note.waypoints
        if time_ms <= wps[0].time_ms:
            return wps[0].lane, wps[0].width
        if time_ms >= wps[-1].time_ms:
            return wps[-1].lane, wps[-1].width
        for w0, w1 in zip(wps, wps[1:]):
            if w0.time_ms <= time_ms <= w1.time_ms:
                span = w1.time_ms - w0.time_ms
                if span <= 1e-6:
                    return w1.lane, w1.width
                frac = (time_ms - w0.time_ms) / span
                return (
                    w0.lane + (w1.lane - w0.lane) * frac,
                    w0.width + (w1.width - w0.width) * frac,
                )
    return note.lane, note.width


def _matches_lane(bar: DetectedNoteSegment, lane: float, lane_count: int, width: float = 1.0) -> bool:
    tol = max(0.75, 0.5 * max(1.0, width) + 0.45)
    return abs(bar.u_center * lane_count - (lane + 0.5)) <= tol


def _matching_bars(
    bars: list[DetectedNoteSegment] | tuple[DetectedNoteSegment, ...],
    lane: float,
    lane_count: int,
    width: float = 1.0,
) -> list[DetectedNoteSegment]:
    return [bar for bar in bars if _matches_lane(bar, lane, lane_count, width)]


def _ols_fit(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-6:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    return slope, intercept


def _bar_explained_by_opening(
    bar: DetectedNoteSegment,
    frame_ms: float,
    t0: float,
    rate: float,
    opening: list[NormalizedNote],
    lane_count: int,
) -> bool:
    if not -1.35 <= bar.s_val <= 0.04:
        return True
    bar_chart_ms = frame_ms - bar.s_val / rate - t0
    for note in opening:
        s_start = rate * (frame_ms - (t0 + note.start_ms))
        if abs(bar.s_val - s_start) <= 0.16 and _matches_lane(bar, note.lane, lane_count, note.width):
            return True
        if note.note_type in (NoteType.HOLD, NoteType.SLIDE) and note.end_ms > note.start_ms + 2:
            s_end = rate * (frame_ms - (t0 + note.end_ms))
            if s_end - 0.12 <= bar.s_val <= s_start + 0.08:
                lane_at_t, width_at_t = _note_lane_band_at(
                    note, min(note.end_ms, max(note.start_ms, bar_chart_ms))
                )
                if _matches_lane(bar, lane_at_t, lane_count, width_at_t):
                    return True
    return False


def _verify_frame_consistency(
    frame: _FrameObs,
    t0: float,
    rate: float,
    opening: list[NormalizedNote],
    lane_count: int,
    *,
    require_later_notes: bool = False,
) -> bool:
    first_ms = opening[0].start_ms
    visible_matches = 0
    for note in opening:
        s_pred = rate * (frame.frame_ms - (t0 + note.start_ms))
        if -1.25 <= s_pred <= -0.10:
            if require_later_notes and note.start_ms > first_ms + 2:
                return False
            matched = any(
                abs(bar.s_val - s_pred) <= 0.16 and _matches_lane(bar, note.lane, lane_count, note.width)
                for bar in frame.bars
            )
            if not matched:
                return False
            visible_matches += 1
    if visible_matches == 0:
        return False
    for bar in frame.bars:
        if -1.32 <= bar.s_val <= -0.06 and not _bar_explained_by_opening(
            bar, frame.frame_ms, t0, rate, opening, lane_count
        ):
            return False
    return True


def _joint_fit_hypothesis(
    frames: list[_FrameObs],
    opening: list[NormalizedNote],
    lane_count: int,
    t0_init: float,
    rate_init: float,
) -> _RegressionFit | None:
    """Refine (t0, rate) across recent frames using all matching opening notes."""
    t0 = t0_init
    rate = rate_init
    track_samples: dict[int, list[tuple[float, float]]] = {}
    all_xs: list[float] = []
    all_ys: list[float] = []
    matched_pairs: list[tuple[float, float, NormalizedNote]] = []

    for iteration in range(2):
        all_xs.clear()
        all_ys.clear()
        matched_pairs.clear()
        track_samples.clear()
        cand_pairs: list[tuple[float, float, NormalizedNote, int]] = []
        for obs in frames:
            for idx, note in enumerate(opening):
                s_pred = rate * (obs.frame_ms - (t0 + note.start_ms))
                if not -1.48 <= s_pred <= 0.04:
                    continue
                best: DetectedNoteSegment | None = None
                best_err = 0.16
                for bar in obs.bars:
                    if not _matches_lane(bar, note.lane, lane_count, note.width):
                        continue
                    err = abs(bar.s_val - s_pred)
                    if err < best_err:
                        best_err = err
                        best = bar
                if best is not None:
                    cand_pairs.append((obs.frame_ms, best.s_val, note, idx))
        if len(cand_pairs) < 4:
            return None
        # Compute residuals relative to robust median phase at current rate so edge outliers cannot tilt OLS slope.
        phases = [fm - s_val / rate - note.start_ms for fm, s_val, note, _ in cand_pairs]
        med_phase = median(phases)
        inliers = [
            item
            for item, ph in zip(cand_pairs, phases)
            if abs(ph - med_phase) <= 12.0
        ]
        if len(inliers) < max(4, int(0.70 * len(cand_pairs))):
            inliers = cand_pairs
        for fm, s_val, note, idx in inliers:
            all_xs.append(fm - note.start_ms)
            all_ys.append(s_val)
            matched_pairs.append((fm, s_val, note))
            track_samples.setdefault(idx, []).append((fm, s_val))
        fitted = _ols_fit(all_xs, all_ys)
        if fitted is None:
            return None
        new_rate, new_intercept = fitted
        if new_rate <= 1e-6:
            return None
        rate = new_rate
        t0 = -new_intercept / rate

    if len(matched_pairs) < 4:
        return None
    # One final robust trim pass around median(phases) at converged OLS rate.
    final_phases = [fm - s_val / rate - note.start_ms for fm, s_val, note in matched_pairs]
    med_final = median(final_phases)
    trimmed = [
        item for item, ph in zip(matched_pairs, final_phases) if abs(ph - med_final) <= 11.0
    ]
    if 4 <= len(trimmed) < len(matched_pairs) and len(trimmed) >= 0.65 * len(matched_pairs):
        refit = _ols_fit(
            [fm - note.start_ms for fm, _, note in trimmed],
            [s_val for _, s_val, _ in trimmed],
        )
        if refit is not None and refit[0] > 1e-6:
            rate, intercept = refit
            t0 = -intercept / rate
            matched_pairs = trimmed
            track_samples.clear()
            for fm, s_val, note in matched_pairs:
                idx = next((i for i, n in enumerate(opening) if n is note), 0)
                track_samples.setdefault(idx, []).append((fm, s_val))

    # Verify frame-to-frame motion within individual tracks matches joint slope.
    motion_slopes: list[float] = []
    for samples in track_samples.values():
        if len(samples) >= 3 and samples[-1][0] - samples[0][0] >= 35.0:
            slope_fit = _ols_fit([t for t, _ in samples], [s for _, s in samples])
            if slope_fit is not None and slope_fit[0] > 0:
                motion_slopes.append(slope_fit[0])
    motion_rate = median(motion_slopes) if motion_slopes else None
    residuals = tuple(frame_ms - s_val / rate - note.start_ms - t0 for frame_ms, s_val, note in matched_pairs)
    return _RegressionFit(rate=rate, song_start_ms=t0, residuals_ms=residuals, motion_rate=motion_rate)


def _try_multi_note_anchor(
    frames: list[_FrameObs],
    opening: list[NormalizedNote],
    anchor_time_ms: float,
    lane_count: int,
    *,
    minimum_rate: float,
    max_rate: float,
    now_ms: float,
    input_offset_ms: float,
    settle_opening: bool,
    min_headroom_ms: float = 24.0,
    require_opening_headroom: bool = False,
) -> ChartSync | None:
    latest = frames[-1]
    earliest_time = opening[0].start_ms
    is_shifted_anchor = anchor_time_ms > earliest_time + 2.0
    anchor_group = [n for n in opening if abs(n.start_ms - anchor_time_ms) <= 2.0]
    later_notes = [n for n in opening if n.start_ms > anchor_time_ms + 2.0]
    if not anchor_group or not later_notes:
        return None
    anchor_first = anchor_group[0]
    flick_lead_pad = (
        24.0
        if any(n.note_type in (NoteType.FLICK, NoteType.DIRECTIONAL_FLICK) for n in anchor_group)
        else 0.0
    )
    earliest_flick_pad = (
        24.0
        if any(
            n.note_type in (NoteType.FLICK, NoteType.DIRECTIONAL_FLICK)
            and abs(n.start_ms - earliest_time) <= 2.0
            for n in opening
        )
        else 0.0
    )
    headroom_offset_ms = anchor_first.start_ms - flick_lead_pad
    if require_opening_headroom and is_shifted_anchor:
        headroom_offset_ms = min(headroom_offset_ms, earliest_time - earliest_flick_pad)
    earlier_anchor_times = sorted(
        {round(n.start_ms, 3) for n in opening if n.start_ms < anchor_time_ms - 2.0}
    )

    seeds: list[tuple[float, float]] = []
    for head_note in anchor_group:
        head_bars = _matching_bars(latest.bars, head_note.lane, lane_count, head_note.width)
        for head in head_bars:
            for partner in later_notes:
                gap_ms = partner.start_ms - head_note.start_ms
                if gap_ms <= 2.0:
                    continue
                for following in _matching_bars(latest.bars, partner.lane, lane_count, partner.width):
                    rate = (head.s_val - following.s_val) / gap_ms
                    if not minimum_rate <= rate <= max_rate:
                        continue
                    t0 = latest.frame_ms - head.s_val / rate - head_note.start_ms
                    if t0 + headroom_offset_ms + input_offset_ms < now_ms + min_headroom_ms:
                        continue
                    if not _verify_frame_consistency(latest, t0, rate, opening, lane_count):
                        continue
                    if not any(abs(t0 - s_t0) <= 20.0 and abs(rate / s_r - 1.0) <= 0.08 for s_t0, s_r in seeds):
                        seeds.append((t0, rate))

    frame_ts = sorted({obs.frame_ms for obs in frames})
    frame_dts = [b - a for a, b in zip(frame_ts, frame_ts[1:]) if b > a]
    sparse_capture = bool(frame_dts) and median(frame_dts) >= 50.0
    valid_results: list[ChartSync] = []
    for t0_init, rate_init in seeds:
        fit = _joint_fit_hypothesis(frames, opening, lane_count, t0_init, rate_init)
        if fit is None:
            continue
        if not minimum_rate <= fit.rate <= max_rate:
            continue
        if fit.song_start_ms + headroom_offset_ms + input_offset_ms < now_ms + min_headroom_ms:
            continue
        anchor_s_now = fit.rate * (latest.frame_ms - (fit.song_start_ms + anchor_first.start_ms))
        if settle_opening:
            headroom_left = fit.song_start_ms + headroom_offset_ms + input_offset_ms - now_ms
            min_anchor_s = (
                -0.88
                if (headroom_left <= min_headroom_ms + 90.0 or sparse_capture or input_offset_ms < -40.0)
                else -0.68
            )
            if anchor_s_now < min_anchor_s:
                continue
        if is_shifted_anchor:
            # Allow late recovery only once opening[0] is near/past judgment and no earlier shift explains latest.bars.
            earliest_s_now = fit.rate * (latest.frame_ms - (fit.song_start_ms + earliest_time))
            if earliest_s_now < -0.35:
                continue
            if any(
                _verify_frame_consistency(
                    latest,
                    fit.song_start_ms + (anchor_first.start_ms - prev_t),
                    fit.rate,
                    opening,
                    lane_count,
                )
                for prev_t in earlier_anchor_times
            ):
                continue
        if fit.motion_rate is not None and abs(fit.motion_rate / fit.rate - 1.0) > 0.08:
            continue
        # Ensure we didn't accidentally lock onto a brief single frame without temporal span.
        matching_frames = sorted({
            obs.frame_ms
            for obs in frames
            for fn in anchor_group
            for bar in _matching_bars(obs.bars, fn.lane, lane_count, fn.width)
            if abs((obs.frame_ms - bar.s_val / fit.rate - fn.start_ms) - fit.song_start_ms) <= 15.0
        })
        min_frames = (4 if sparse_capture else 6) if settle_opening else 3
        if len(matching_frames) < min_frames:
            continue
        elapsed_ms = matching_frames[-1] - matching_frames[0]
        if elapsed_ms < (100.0 if settle_opening else 35.0):
            continue
        if not _verify_frame_consistency(latest, fit.song_start_ms, fit.rate, opening, lane_count):
            continue
        res = fit.residuals_ms
        full_spread = max(res) - min(res)
        if settle_opening and len(res) >= 4:
            p25, _, p75 = quantiles(res, n=4, method="inclusive")
            spread = p75 - p25
            if full_spread > 18.0 or spread > 12.0:
                continue
        else:
            spread = full_spread
            limit = 16.0 if len(res) >= 4 else 12.0
            if spread > limit:
                continue
        cw, ch = compute_scaled_controller_size(latest.raw_width, latest.raw_height)
        valid_results.append(ChartSync(fit.song_start_ms, cw, ch, fit.rate, spread))

    if len(valid_results) == 1:
        return valid_results[0]
    if len(valid_results) > 1:
        # Pick unambiguous minimum-spread consensus only if all survivors agree within 10ms.
        best = min(valid_results, key=lambda item: item.phase_spread_ms)
        if all(abs(item.song_start_ms - best.song_start_ms) <= 10.0 for item in valid_results):
            return best
    return None


def _try_multi_note_sync(
    frames: list[_FrameObs],
    opening: list[NormalizedNote],
    lane_count: int,
    *,
    minimum_rate: float,
    max_rate: float,
    now_ms: float,
    input_offset_ms: float,
    settle_opening: bool,
    min_headroom_ms: float = 24.0,
    require_opening_headroom: bool = False,
) -> ChartSync | None:
    if settle_opening:
        # Use only recent trailing windows so early biased top-of-highway detections wash out cleanly.
        dts = [frames[i].frame_ms - frames[i - 1].frame_ms for i in range(1, len(frames)) if frames[i].frame_ms > frames[i - 1].frame_ms]
        req_frames = 4 if (dts and median(dts) >= 50.0) else 7
        if len(frames) < req_frames:
            return None
        if len(frames) >= 10:
            candidate_windows = [frames[-10:], frames[-req_frames:]]
        else:
            candidate_windows = [frames[-req_frames:]] if len(frames) > req_frames else [frames]
    else:
        candidate_windows = [frames]
    first_t = opening[0].start_ms
    anchor_times = sorted(
        {round(n.start_ms, 3) for n in opening if n.start_ms <= first_t + 1800.0}
    )
    if len(anchor_times) < 6:
        anchor_times = sorted(
            {round(n.start_ms, 3) for n in opening if n.start_ms <= first_t + 7500.0}
        )[:12]
    for win in candidate_windows:
        for anchor_t in anchor_times:
            sync = _try_multi_note_anchor(
                win,
                opening,
                anchor_t,
                lane_count,
                minimum_rate=minimum_rate,
                max_rate=max_rate,
                now_ms=now_ms,
                input_offset_ms=input_offset_ms,
                settle_opening=settle_opening,
                min_headroom_ms=min_headroom_ms,
                require_opening_headroom=require_opening_headroom,
            )
            if sync is not None:
                return sync
    return None


def _try_single_note_sync(
    frames: list[_FrameObs],
    opening: list[NormalizedNote],
    lane_count: int,
    *,
    minimum_rate: float,
    max_rate: float,
    now_ms: float,
    input_offset_ms: float,
    settle_opening: bool,
    min_headroom_ms: float = 24.0,
    reject_counts: dict[str, int] | None = None,
) -> ChartSync | None:
    """Fallback alignment for wide-gap openings where second note is still off-screen."""
    def _rej(key: str) -> None:
        if reject_counts is not None:
            reject_counts[key] = reject_counts.get(key, 0) + 1

    min_frames_default = 5 if settle_opening else 4
    if len(frames) < (4 if settle_opening else min_frames_default):
        _rej("s_few_frames")
        return None
    if settle_opening:
        if len(frames) > 8:
            candidate_windows = [frames[-12:], frames[-8:], frames[-6:]]
        elif len(frames) > 6:
            candidate_windows = [frames[-8:], frames[-6:]]
        else:
            candidate_windows = [frames]
    else:
        candidate_windows = [frames]
    for win in candidate_windows:
        win_ts = sorted({obs.frame_ms for obs in win})
        win_dts = [b - a for a, b in zip(win_ts, win_ts[1:]) if b > a]
        sparse_capture = bool(win_dts) and median(win_dts) >= 50.0
        min_frames = (4 if sparse_capture else 5) if settle_opening else 4
        max_step_s = 0.55 if sparse_capture else 0.35
        if len(win) < min_frames:
            continue
        latest = win[-1]
        first = opening[0]
        first_group = [n for n in opening if abs(n.start_ms - first.start_ms) <= 2.0]
        flick_lead_pad = (
            24.0
            if any(n.note_type in (NoteType.FLICK, NoteType.DIRECTIONAL_FLICK) for n in first_group)
            else 0.0
        )
        # Prefer flat bar types over top-chevron FLICK bars inside mixed opening chords.
        non_flick_first = [n for n in first_group if n.note_type not in (NoteType.FLICK, NoteType.DIRECTIONAL_FLICK)]
        track_groups = [non_flick_first, first_group] if (non_flick_first and len(non_flick_first) < len(first_group)) else [first_group]
        xs: list[float] = []
        ys: list[float] = []
        min_span_ms = 100.0 if settle_opening else 70.0
        for group in track_groups:
            xs.clear()
            ys.clear()
            for head_note in group:
                best_track: list[tuple[float, float]] = []
                # Try recent endpoint frames and top candidates so slide tails or 1-frame drops do not break tracking.
                is_sustained = (
                    head_note.note_type in (NoteType.HOLD, NoteType.SLIDE)
                    and head_note.end_ms > head_note.start_ms + 2.0
                )
                seed_indices = range(len(win) - 1, max(-1, len(win) - 3), -1)
                for seed_idx in seed_indices:
                    seed_cands = [
                        b for b in _matching_bars(win[seed_idx].bars, head_note.lane, lane_count, head_note.width)
                        if -1.58 <= b.s_val <= -0.04
                        and not (is_sustained and b.kind == VisionNoteKind.HOLD_TAIL)
                    ]
                    if not seed_cands:
                        continue
                    ordered_seeds = sorted(
                        seed_cands,
                        key=lambda b: -b.s_val,
                    )[:3]
                    for seed_bar in ordered_seeds:
                        track: list[tuple[float, float]] = [(win[seed_idx].frame_ms, seed_bar.s_val)]
                        last_s = seed_bar.s_val
                        last_frame_ms = win[seed_idx].frame_ms
                        for obs in reversed(win[:seed_idx]):
                            cands = [
                                b for b in _matching_bars(obs.bars, head_note.lane, lane_count, head_note.width)
                                if -1.58 <= b.s_val <= -0.04
                                and not (is_sustained and b.kind == VisionNoteKind.HOLD_TAIL)
                            ]
                            if not cands:
                                continue
                            dt_ms = last_frame_ms - obs.frame_ms
                            if dt_ms <= 0:
                                continue
                            step_budget = min(max_step_s * 1.8, max(0.08, dt_ms * max_rate + 0.06))
                            earlier = [
                                b for b in cands if b.s_val <= last_s + 0.03 and last_s - b.s_val <= step_budget
                            ]
                            if not earlier:
                                continue
                            chosen = max(earlier, key=lambda b: b.s_val)
                            track.append((obs.frame_ms, chosen.s_val))
                            last_s = chosen.s_val
                            last_frame_ms = obs.frame_ms
                        track.reverse()
                        if (
                            len(track) >= min_frames
                            and track[-1][0] - track[0][0] >= min_span_ms
                            and track[-1][1] - track[0][1] >= 0.22
                        ):
                            best_track = track
                            break
                    if best_track:
                        break
                if best_track:
                    xs.extend(t for t, _ in best_track)
                    ys.extend(s for _, s in best_track)
            if len(xs) >= min_frames:
                break

        if len(xs) < min_frames:
            _rej("s_no_track")
            continue
        fitted = _ols_fit(xs, ys)
        if fitted is None:
            _rej("s_ols")
            continue
        rate, intercept = fitted
        if not minimum_rate <= rate <= max_rate:
            _rej("s_rate")
            continue
        t0 = -intercept / rate - first.start_ms
        if t0 + first.start_ms + input_offset_ms - flick_lead_pad < now_ms + min_headroom_ms:
            _rej("s_headroom")
            continue
        span_ms = max(xs) - min(xs)
        ds = max(ys) - min(ys)
        residuals = [t - s / rate - first.start_ms - t0 for t, s in zip(xs, ys)]
        spread = max(residuals) - min(residuals)
        first_s_now = rate * (latest.frame_ms - (t0 + first.start_ms))
        if settle_opening:
            headroom_left = t0 + first.start_ms + input_offset_ms - flick_lead_pad - now_ms
            min_single_s = (
                -0.85
                if (headroom_left <= min_headroom_ms + 80.0 or sparse_capture)
                else -0.66
            )
            req_upper_pts = 4 if sparse_capture else 6
            req_upper_span = 140.0
            req_upper_ds = 0.28 if sparse_capture else 0.34
            req_upper_spread = 12.0 if (sparse_capture or input_offset_ms < -40.0) else 10.0
            if first_s_now < min_single_s:
                # Allow upper-highway lock only when trajectory span is wide and ultra-consistent.
                if not (
                    first_s_now >= -1.08
                    and len(xs) >= req_upper_pts
                    and span_ms >= req_upper_span
                    and ds >= req_upper_ds
                    and spread <= req_upper_spread
                ):
                    _rej("s_upper")
                    continue
            elif spread > 12.0 or (span_ms < 160.0 and spread > (12.0 if (sparse_capture or input_offset_ms < -40.0) else 10.0)):
                _rej("s_spread")
                continue
        has_nearby_later = any(
            first.start_ms + 2.0 < n.start_ms <= first.start_ms + 350.0
            for n in opening
        )
        if not _verify_frame_consistency(
            latest, t0, rate, opening, lane_count, require_later_notes=has_nearby_later
        ):
            _rej("s_verify")
            continue
        if any(
            -1.32 <= bar.s_val <= -0.06
            and not _bar_explained_by_opening(bar, obs.frame_ms, t0, rate, opening, lane_count)
            for obs in win[:-1]
            for bar in obs.bars
        ):
            _rej("s_verify")
            continue
        if spread > 28.0:
            _rej("s_spread28")
            continue
        cw, ch = compute_scaled_controller_size(latest.raw_width, latest.raw_height)
        return ChartSync(t0, cw, ch, rate, spread)
    return None


def align_chart_opening(
    capture: FastFrameCapture,
    chart: NormalizedChart,
    *,
    timeout_ms: float,
    input_offset_ms: float,
    clock_ms: Callable[[], float] | None = None,
    settle_opening: bool = False,
    should_stop: Callable[[], bool] | None = None,
    min_headroom_ms: float = 24.0,
    abort_states: tuple[str, ...] = (),
    inactive_timeout_ms: float | None = None,
    require_opening_headroom: bool = False,
    diag_out: dict[str, Any] | None = None,
) -> ChartSync | None:
    """Accept only a moving, unambiguous match with enough time before the first input."""
    first = chart.first_note()
    if first is None:
        return None
    opening = [note for note in chart.notes[:12] if note.start_ms <= first.start_ms + 2600.0]

    now = clock_ms or (lambda: time.perf_counter() * 1000.0)
    deadline = now() + timeout_ms
    spec = get_highway_spec(chart.game)
    # A Holodori chart can open at half speed on top of the player's note speed.
    minimum_rate = (0.20 if chart.game == GameId.HOLODORI else 0.45) * spec.default_scroll_k
    max_rate = 2.0 * spec.default_scroll_k
    detector: VisionNoteDetector | None = None
    frame_size: tuple[int, int] | None = None
    sequence = 0
    clock_offset: float | None = None
    frames: deque[_FrameObs] = deque(maxlen=16)
    seen_frames = 0
    active_frames = 0
    nonempty_bars_frames = 0
    max_bars = 0
    cleared_gaps = 0
    prev_active_ms: float | None = None
    active_dts: list[float] = []
    first_lane_seen_times: list[float] = []
    first_lane_samples: deque[list[Any]] = deque(maxlen=6)
    reject_counts: dict[str, int] = {}

    def _finish_diag(result: ChartSync | None, reason: str) -> ChartSync | None:
        if diag_out is not None:
            diag_out.clear()
            diag_out.update(
                seen=seen_frames,
                active=active_frames,
                bars_frames=nonempty_bars_frames,
                max_bars=max_bars,
                cleared_gaps=cleared_gaps,
                shape=frame_size,
                dt_avg_ms=round(sum(active_dts) / len(active_dts), 1) if active_dts else None,
                dt_max_ms=round(max(active_dts), 1) if active_dts else None,
                rejects=reject_counts,
                first_samples=list(first_lane_samples) if result is None else [],
                exit_reason=reason,
            )
        return result

    abort_streak = 0
    last_active_ms = now()
    session_start_ms = last_active_ms
    while (remaining_ms := deadline - now()) > 0:
        if should_stop is not None and should_stop():
            return _finish_diag(None, "stopped")
        wait_s = min(0.1, remaining_ms / 1000.0) if should_stop is not None else remaining_ms / 1000.0
        item = capture.wait_for_frame(timeout_s=wait_s, after_seq=sequence)
        if item is None:
            if should_stop is not None:
                continue
            return _finish_diag(None, "no_frame")
        if should_stop is not None and should_stop():
            return _finish_diag(None, "stopped")
        sequence, packet = item
        seen_frames += 1
        frame_ms = packet.capture_ts_ms
        if packet.device_ts_ms > 0:
            # Estimate clock offset + minimum USB transport time within this alignment session only,
            # so cross-song host/device clock drift cannot bias song_start_ms early on later retries.
            sample_offset = frame_ms - packet.device_ts_ms
            if clock_offset is None or abs(sample_offset - clock_offset) > 500.0:
                clock_offset = sample_offset
            elif not frames and (sample_offset - clock_offset) > 20.0:
                clock_offset = sample_offset
            else:
                clock_offset = min(clock_offset, sample_offset)
            frame_ms = packet.device_ts_ms + clock_offset
        frame = packet.bgr
        if now() >= deadline:
            return _finish_diag(None, "deadline")
        # Drop isolated severely delayed frames without discarding valid earlier trajectory history.
        if now() - frame_ms > 180.0:
            continue
        height, width = frame.shape[:2]
        state = detect_highway_state(frame, spec)
        if state != "active":
            # The pre-live settings or No Life dialog can precede or interrupt live entry.
            frames.clear()
            first_lane_seen_times.clear()
            prev_active_ms = None
            if state in abort_states:
                abort_streak += 1
                if abort_streak >= 2:
                    return _finish_diag(None, f"abort:{state}")
            else:
                abort_streak = 0
            if inactive_timeout_ms is not None and (now() - last_active_ms) >= inactive_timeout_ms:
                return _finish_diag(None, "inactive_timeout")
            continue
        abort_streak = 0
        last_active_ms = now()
        active_frames += 1
        if prev_active_ms is not None:
            active_dts.append(frame_ms - prev_active_ms)
        prev_active_ms = frame_ms
        if detector is None or frame_size != (width, height):
            frame_size = (width, height)
            detector = VisionNoteDetector(
                HighwayTransform(width, height, spec), min_note_u_width=min(0.125, 0.94 / chart.lane_count)
            )
            frames.clear()
            first_lane_seen_times.clear()
        bars, _ = detector.detect(frame)
        if bars:
            nonempty_bars_frames += 1
            if len(bars) > max_bars:
                max_bars = len(bars)
            first_matches = _matching_bars(tuple(bars), first.lane, chart.lane_count, first.width)
            if first_matches:
                first_lane_samples.append([
                    round(frame_ms - session_start_ms, 1),
                    [(round(b.s_val, 3), b.kind.value, round(b.u_center * chart.lane_count - 0.5, 1)) for b in first_matches[:3]],
                ])
            if any(-0.95 <= b.s_val <= -0.04 for b in first_matches):
                first_lane_seen_times.append(frame_ms)
        gap_reset_ms = 750.0 if (packet.device_ts_ms > 0 and clock_offset is not None) else 350.0
        if frames and (frame_ms <= frames[-1].frame_ms or frame_ms - frames[-1].frame_ms > gap_reset_ms):
            cleared_gaps += 1
            frames.clear()
            first_lane_seen_times.clear()
        frames.append(
            _FrameObs(
                frame_ms=frame_ms,
                raw_width=packet.raw_width or width,
                raw_height=packet.raw_height or height,
                bars=tuple(bars),
            )
        )
        # Keep 600ms sliding window at high FPS, expanding to 900ms under <20 FPS controller capture.
        window_ms = 900.0 if (len(active_dts) >= 3 and median(active_dts[-8:]) >= 50.0) else 600.0
        while len(frames) > 1 and frame_ms - frames[0].frame_ms > window_ms:
            frames.popleft()

        window = list(frames)
        sync = _try_multi_note_sync(
            window,
            opening,
            chart.lane_count,
            minimum_rate=minimum_rate,
            max_rate=max_rate,
            now_ms=now(),
            input_offset_ms=input_offset_ms,
            settle_opening=settle_opening,
            min_headroom_ms=min_headroom_ms,
            require_opening_headroom=require_opening_headroom,
        )
        if sync is not None:
            return _finish_diag(sync, "multi_ok")
        opening_first_passed = (
            require_opening_headroom
            and len(first_lane_seen_times) >= 3
            and (frame_ms - first_lane_seen_times[0]) > 1350.0
        )
        if not opening_first_passed:
            sync = _try_single_note_sync(
                window,
                opening,
                chart.lane_count,
                minimum_rate=minimum_rate,
                max_rate=max_rate,
                now_ms=now(),
                input_offset_ms=input_offset_ms,
                settle_opening=settle_opening,
                min_headroom_ms=min_headroom_ms,
                reject_counts=reject_counts,
            )
            if sync is not None:
                return _finish_diag(sync, "single_ok")
        else:
            reject_counts["s_blocked"] = reject_counts.get("s_blocked", 0) + 1
    return _finish_diag(None, "timeout")

