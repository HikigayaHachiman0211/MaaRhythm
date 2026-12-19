"""Playback connection-health, transport-jitter, and timing root-cause diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from maarhythm.config.serialization import JsonModelMixin

if TYPE_CHECKING:
    from maarhythm.rhythm.player import PlaybackEventTiming
    from maarhythm.rhythm.result import LiveResult


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = max(0, min(len(sorted_vals) - 1, int(round((len(sorted_vals) - 1) * (pct / 100.0)))))
    return float(sorted_vals[idx])


def _is_disconnect_text(text: str) -> bool:
    low = text.lower()
    return any(
        tok in low
        for tok in (
            "offline",
            "disconnect",
            "eof",
            "closed",
            "broken pipe",
            "not found",
            "device",
            "reset",
            "truncated",
            "timeout",
        )
    )


@dataclass
class PlaybackDiagnostics(JsonModelMixin):
    """Per-attempt latency breakdown across host scheduler, touch IPC, and ADB capture."""

    root_cause: str
    severity: str
    dispatched_events: int
    post_avg_ms: float
    post_p95_ms: float
    post_max_ms: float
    post_spikes_10ms: int
    ack_avg_ms: float
    ack_p95_ms: float
    ack_max_ms: float
    ack_spikes_15ms: int
    ack_spikes_30ms: int
    worst_ack_note_id: str = ""
    worst_ack_ms: float = 0.0
    capture_fps: float = 0.0
    capture_max_gap_ms: float = 0.0
    capture_stalls: int = 0
    capture_error: str = ""
    phase_spread_ms: float | None = None
    fast_detections: int = 0
    slow_detections: int = 0
    bidirectional_jitter: bool = False
    findings: list[str] = field(default_factory=list)
    summary_line: str = ""


_ROOT_CAUSE_LABELS = {
    "adb_disconnect": "ADB 连接或高速截图流中断",
    "capture_usb_stall": "ADB 截图流卡帧/USB 带宽拥堵",
    "adb_touch_jitter": "触控/ADB 回包延迟突发波动",
    "host_scheduler_jitter": "本机调度线程唤醒延迟抖动",
    "opening_sync_spread": "开歌视觉对齐散布偏大",
    "bidirectional_timing_jitter": "局内双向判定抖动（连接或帧率波动）",
    "fixed_offset_drift": "连接稳定，仅存在单向设备偏移",
    "intentional_stop": "检测到偏离或异常，已主动暂停重开",
    "playback_error": "输入事件执行报错",
    "stable": "连接与调度通道稳定",
}


def analyze_playback_diagnostics(
    *,
    timings: Sequence[PlaybackEventTiming],
    playback_error: str = "",
    capture_stats: Mapping[str, Any] | None = None,
    capture_error: str = "",
    phase_spread_ms: float | None = None,
    live_feedback_stats: Mapping[str, Any] | None = None,
    result: LiveResult | None = None,
    intentional_stop: bool = False,
) -> PlaybackDiagnostics:
    """Attribute playback jitter, sudden Great/Miss, or mid-song drops to exact subsystem metrics."""
    post_vals: list[float] = []
    ack_vals: list[float] = []
    worst_ack_note = ""
    worst_ack_val = 0.0
    failed_events: list[str] = []

    for item in timings:
        if item.posted_ms is not None:
            post_vals.append(max(0.0, float(item.posted_ms) - float(item.target_ms)))
        if item.ack_ms is not None and item.posted_ms is not None:
            ack_ms = max(0.0, float(item.ack_ms) - float(item.posted_ms))
            ack_vals.append(ack_ms)
            if ack_ms >= worst_ack_val:
                worst_ack_val = ack_ms
                worst_ack_note = str(item.note_id or "")
        if item.error:
            failed_events.append(str(item.error))

    sorted_post = sorted(post_vals)
    sorted_ack = sorted(ack_vals)
    post_avg = round(sum(post_vals) / len(post_vals), 2) if post_vals else 0.0
    post_p95 = round(_percentile(sorted_post, 95.0), 2)
    post_max = round(sorted_post[-1], 2) if sorted_post else 0.0
    post_spikes_10 = sum(1 for v in post_vals if v >= 10.0)

    ack_avg = round(sum(ack_vals) / len(ack_vals), 2) if ack_vals else 0.0
    ack_p95 = round(_percentile(sorted_ack, 95.0), 2)
    ack_max = round(sorted_ack[-1], 2) if sorted_ack else 0.0
    ack_spikes_15 = sum(1 for v in ack_vals if v >= 15.0)
    ack_spikes_30 = sum(1 for v in ack_vals if v >= 30.0)

    cap = dict(capture_stats or {})
    cap_fps = round(float(cap.get("fps", 0.0) or 0.0), 1)
    cap_gap = round(float(cap.get("max_gap_ms", 0.0) or 0.0), 1)
    cap_stalls = int(round(float(cap.get("stalls", 0.0) or 0.0)))
    cap_err = str(capture_error or "").strip()

    fb = dict(live_feedback_stats or {})
    fast_cnt = int(fb.get("fast_detections", 0) or 0)
    slow_cnt = int(fb.get("slow_detections", 0) or 0)
    res_fast = int(result.fast or 0) if result is not None and result.fast is not None else 0
    res_slow = int(result.slow or 0) if result is not None and result.slow is not None else 0
    total_fast = max(fast_cnt, res_fast)
    total_slow = max(slow_cnt, res_slow)
    bidirectional = total_fast > 0 and total_slow > 0

    spread_rounded = round(float(phase_spread_ms), 2) if phase_spread_ms is not None else None
    err_blob = " | ".join(part for part in (playback_error, cap_err, *failed_events) if part)

    findings: list[str] = []
    if cap_err or any(_is_disconnect_text(msg) for msg in (playback_error, *failed_events)):
        findings.append(f"连接异常：{cap_err or playback_error or failed_events[0]}")
    if ack_max >= 25.0 or ack_spikes_15 >= 2:
        findings.append(
            f"ADB/触控回包波动（P95={ack_p95:.1f}ms, max={ack_max:.1f}ms, >=15ms共{ack_spikes_15}次"
            + (f", 峰值@{worst_ack_note}" if worst_ack_note else "")
            + "）"
        )
    if post_max >= 15.0 or post_spikes_10 >= 2:
        findings.append(f"宿主线程调度抖动（P95={post_p95:.1f}ms, max={post_max:.1f}ms, >=10ms共{post_spikes_10}次）")
    if cap_stalls > 0 or cap_gap >= 800.0:
        findings.append(f"高速截图流存在卡顿/断流间隔（最长间隔 {cap_gap:.0f}ms, 卡顿 {cap_stalls} 次）")
    if spread_rounded is not None and spread_rounded >= 8.0:
        findings.append(f"开歌视觉对齐散布偏大（{spread_rounded:.1f}ms）")
    if bidirectional:
        findings.append(f"同局同时出现 FAST({total_fast}) 与 SLOW({total_slow})，属延迟/帧率双向波动")

    non_ap_issue = result is not None and not result.all_perfect
    is_intentional_abort = intentional_stop or "stopped by stop_event" in playback_error.lower()
    if cap_err or any(_is_disconnect_text(msg) for msg in (cap_err, *failed_events)):
        root_cause = "adb_disconnect"
        severity = "error"
    elif ack_max >= 25.0 or ack_spikes_15 >= 2 or ("late" in err_blob.lower() and ack_max >= 12.0):
        root_cause = "adb_touch_jitter"
        severity = "error" if (playback_error and not is_intentional_abort) or ack_max >= 40.0 else "warn"
    elif cap_stalls > 0 or cap_gap >= 800.0:
        root_cause = "capture_usb_stall"
        severity = "warn"
    elif post_max >= 15.0 or post_spikes_10 >= 2 or "late" in err_blob.lower():
        root_cause = "host_scheduler_jitter"
        severity = "error" if (playback_error and not is_intentional_abort) else "warn"
    elif spread_rounded is not None and spread_rounded >= 8.0 and non_ap_issue:
        root_cause = "opening_sync_spread"
        severity = "warn"
    elif bidirectional:
        root_cause = "bidirectional_timing_jitter"
        severity = "warn"
    elif (total_fast > 0 or total_slow > 0) and non_ap_issue:
        root_cause = "fixed_offset_drift"
        severity = "ok"
    elif is_intentional_abort:
        root_cause = "intentional_stop"
        severity = "ok"
    elif playback_error or failed_events:
        root_cause = "playback_error"
        severity = "error"
    else:
        root_cause = "stable"
        severity = "ok"

    label = _ROOT_CAUSE_LABELS.get(root_cause, root_cause)
    summary_line = (
        f"[延迟诊断] 结论={label} | 触控回包 avg={ack_avg:.1f}ms P95={ack_p95:.1f}ms max={ack_max:.1f}ms(>=15ms:{ack_spikes_15}次)"
        f" | 调度 max={post_max:.1f}ms | 截图 {cap_fps:.1f}fps(最长间隔{cap_gap:.0f}ms)"
    )

    return PlaybackDiagnostics(
        root_cause=root_cause,
        severity=severity,
        dispatched_events=len(timings),
        post_avg_ms=post_avg,
        post_p95_ms=post_p95,
        post_max_ms=post_max,
        post_spikes_10ms=post_spikes_10,
        ack_avg_ms=ack_avg,
        ack_p95_ms=ack_p95,
        ack_max_ms=ack_max,
        ack_spikes_15ms=ack_spikes_15,
        ack_spikes_30ms=ack_spikes_30,
        worst_ack_note_id=worst_ack_note,
        worst_ack_ms=round(worst_ack_val, 2),
        capture_fps=cap_fps,
        capture_max_gap_ms=cap_gap,
        capture_stalls=cap_stalls,
        capture_error=cap_err,
        phase_spread_ms=spread_rounded,
        fast_detections=total_fast,
        slow_detections=total_slow,
        bidirectional_jitter=bidirectional,
        findings=findings,
        summary_line=summary_line,
    )
