"""MaaFramework custom actions for chart auto-play and post-live FAST/SLOW calibration."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from collections.abc import Callable

import numpy as np

from maarhythm.config.game_profiles import (
    get_game_profile,
    load_calibration_profile,
    save_calibration_profile,
)
from maarhythm.config.models import (
    DeviceCalibrationProfile,
    GameId,
    HumanizationConfig,
    InputMode,
    KeyboardMapping,
    LaneGeometry,
    PlayMode,
)
from maarhythm.maa_plugins.runtime import (
    CustomAction,
    extract_ocr_entries,
    get_controller,
    grab_controller_frame,
    is_task_paused,
    load_runtime_overrides,
    parse_json_param,
    register_custom_action,
    resolve_config_dir,
    resolve_game_and_locale,
    resolve_input_mode,
    resolve_platform_mode,
    wait_while_paused,
)
from maarhythm.rhythm.calibration import FastSlowStats, compute_adaptive_offset_update
from maarhythm.rhythm.chart_cache import ChartNotFoundError, ChartRepository
from maarhythm.rhythm.chart_syncer import (
    ensure_chart_available_online,
    import_manual_charts,
    sync_charts_online,
)
from maarhythm.rhythm.chart_sync import ChartSync, align_chart_opening
from maarhythm.rhythm.diagnostics import analyze_playback_diagnostics
from maarhythm.rhythm.fast_capture import (
    AndroidDexFastCapture,
    _is_android_agent_runtime,
    create_fast_capture,
    extract_adb_target,
    resolve_cap_dex_path,
)
from maarhythm.rhythm.highway import detect_highway_state, get_highway_spec, project_aspect_point
from maarhythm.rhythm.ir import NormalizedChart
from maarhythm.rhythm.jacket_matcher import resolve_holodori_data_dir
from maarhythm.rhythm.keyboard_scheduler import MaaControllerKeyboardBackend
from maarhythm.rhythm.live_feedback import AdaptiveTimingController, TimingFeedbackConfig
from maarhythm.rhythm.player import (
    KeyboardAutoPlayer,
    PlaybackEventTiming,
    RhythmAutoPlayer,
    high_res_windows_timer,
)
from maarhythm.rhythm.result import LiveResult, OcrEntry, find_modal_button, parse_live_result
from maarhythm.rhythm.song_catalog import (
    DIFFICULTIES,
    ChartChoice,
    SongCatalog,
    recognize_difficulty,
    song_select_difficulty_point,
)
from maarhythm.rhythm.touch_scheduler import (
    DirectSocketTouchBackend,
    FlickProfile,
    MaaControllerTouchBackend,
    TouchEvent,
    compile_touch_events,
)


_HOLODORI_STRICT_FLICK_PROFILE = FlickProfile(
    lead_ms=-4.0,
    duration_ms=80.0,
    distance_px=175,
    steps=6,
    release_ms=18.0,
    terminal_window_ms=81.0,
    terminal_lead_ms=24.0,
    terminal_duration_ms=64.0,
    terminal_steps=3,
    terminal_release_ms=4.0,
)
_HOLODORI_ANDROID_ACCESSIBILITY_FLICK_PROFILE = FlickProfile(
    lead_ms=6.0,
    duration_ms=64.0,
    distance_px=175,
    steps=4,
    release_ms=12.0,
    terminal_window_ms=75.0,
    terminal_lead_ms=20.0,
    terminal_duration_ms=56.0,
    terminal_steps=3,
    terminal_release_ms=8.0,
)


_LIVE_SETTINGS = (
    "AutoLiveGame",
    "AutoLiveControllerSettings",
    "AutoLiveModeSettings",
    "AutoLiveDifficultySettings",
    "AutoLiveSongSettings",
    "AutoLiveKeymapSettings",
    "AutoLiveCalibrationSettings",
    "AutoLiveOffsetSettings",
    "AutoLiveSongSelection",
    "AutoLiveUsbSettings",
    "AutoLiveBatchDifficultySettings",
    "AutoLiveBatchFilterSettings",
    "AutoLiveChartSyncSettings",
    "AutoLiveAutoSyncMissingSettings",
)


def _set_live_view_paused(paused: bool) -> None:
    """Signal the MFA desktop shell to pause or resume background LiveView ADB screencaps."""
    print(f"[MaaRhythm LiveView] {'pause' if paused else 'resume'}", flush=True)


def _live_params(context: Any, argv: Any) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    get_node_data = getattr(context, "get_node_data", None)
    if callable(get_node_data):
        for name in _LIVE_SETTINGS:
            node = get_node_data(name) or {}
            attach = node.get("attach")
            if isinstance(attach, dict):
                settings.update(attach)
    settings.update(parse_json_param(getattr(argv, "custom_action_param", None)))
    if settings.get("selected_song_id"):
        settings["song_id"] = settings["selected_song_id"]
        settings["difficulty"] = settings.get("selected_difficulty", "")
    return settings


def _live_log(level: str, message: str) -> None:
    # The MFA shell forwards its severity protocol to the visible task log.
    clean = f"{level}: {message.replace(chr(10), ' ').replace(chr(13), ' ')}"
    try:
        print(clean, flush=True)
    except UnicodeEncodeError:
        stream = getattr(sys, "stdout", None)
        enc = getattr(stream, "encoding", None) or "ascii"
        safe = clean.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, flush=True)


class _TaskStop:
    def __init__(
        self,
        context: Any,
        extra: threading.Event | None = None,
        *,
        poll_interval_s: float = 0.20,
    ) -> None:
        self.tasker = context.tasker
        self.extra = extra
        # Real MaaFramework Tasker.stopping triggers an IPC round-trip in AgentServer; throttle it.
        tasker_mod = getattr(type(self.tasker), "__module__", "")
        self._poll_interval_s = float(poll_interval_s) if tasker_mod.startswith("maa.") else 0.0
        self._next_poll_mono = 0.0
        self._cached_tasker_stopping = False

    def is_set(self) -> bool:
        if self.extra is not None and self.extra.is_set():
            return True
        if self._cached_tasker_stopping:
            return True
        if self._poll_interval_s <= 0.0:
            return bool(getattr(self.tasker, "stopping", False))
        now_s = time.monotonic()
        if now_s < self._next_poll_mono:
            return False
        self._next_poll_mono = now_s + self._poll_interval_s
        self._cached_tasker_stopping = bool(getattr(self.tasker, "stopping", False))
        return self._cached_tasker_stopping


_high_res_windows_timer = high_res_windows_timer


def _click_point(controller: Any, x: int, y: int) -> None:
    if controller is None:
        return
    post_click = getattr(controller, "post_click", None)
    if not callable(post_click):
        return
    job = post_click(int(x), int(y))
    wait = getattr(job, "wait", None)
    if callable(wait):
        wait()


def _click_context_point(context: Any, x: int, y: int) -> None:
    """Fetch the active controller handle and click once (avoids AgentServer handle staleness)."""
    _click_point(get_controller(context), x, y)


def _swipe_point(
    controller: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    duration_ms: int = 260,
    hold_end_s: float = 0.0,
) -> None:
    if controller is None:
        return
    post_down = getattr(controller, "post_touch_down", None)
    post_move = getattr(controller, "post_touch_move", None)
    post_up = getattr(controller, "post_touch_up", None)
    # Prefer controlled touch-move + stationary hold before lift when inertia suppression is requested.
    if (hold_end_s > 0.0 or not callable(getattr(controller, "post_swipe", None))) and callable(post_down) and callable(post_move) and callable(post_up):
        down_job = post_down(int(x1), int(y1), contact=0, pressure=1)
        if callable(getattr(down_job, "wait", None)):
            down_job.wait()
        steps = max(8, min(18, int(duration_ms // 28)))
        dt = max(0.012, (duration_ms / 1000.0) / steps)
        for i in range(1, steps + 1):
            frac = i / steps
            nx = int(round(x1 + (x2 - x1) * frac))
            ny = int(round(y1 + (y2 - y1) * frac))
            move_job = post_move(nx, ny, contact=0, pressure=1)
            if callable(getattr(move_job, "wait", None)):
                move_job.wait()
            time.sleep(dt)
        if hold_end_s > 0.0:
            time.sleep(hold_end_s)
        up_job = post_up(contact=0)
        if callable(getattr(up_job, "wait", None)):
            up_job.wait()
        return
    post_swipe = getattr(controller, "post_swipe", None)
    if callable(post_swipe):
        job = post_swipe(int(x1), int(y1), int(x2), int(y2), int(duration_ms))
        wait = getattr(job, "wait", None)
        if callable(wait):
            wait()
        return


def _swipe_context(
    context: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    duration_ms: int = 260,
    hold_end_s: float = 0.0,
) -> None:
    _swipe_point(
        get_controller(context), x1, y1, x2, y2, duration_ms=duration_ms, hold_end_s=hold_end_s
    )


def _capture_ocr_state(
    context: Any,
    ocr_node: str = "OcrFullScreen",
    expected_note_count: int | None = None,
    *,
    fast_cap: Any | None = None,
) -> tuple[Any, list[OcrEntry], LiveResult]:
    frame = fast_cap.grab(context) if fast_cap is not None else grab_controller_frame(get_controller(context))
    if frame is None:
        return None, [], LiveResult()
    entries = extract_ocr_entries(context, frame, ocr_node)
    parsed = parse_live_result(entries, expected_note_count=expected_note_count)
    return frame, entries, parsed


class _UiFastCapture:
    """Reusable ADB fast capture for low-latency modal/result OCR polling."""

    def __init__(self, context: Any, *, short_side: int = 720, max_fps: int = 12) -> None:
        self._cap: AndroidDexFastCapture | None = None
        self._last_seq: int = 0
        adb_target = extract_adb_target(get_controller(context))
        dex_path = resolve_cap_dex_path() if adb_target is not None else None
        if adb_target is not None and dex_path is not None:
            adb_path, serial = adb_target
            try:
                cap = AndroidDexFastCapture(
                    adb_path=adb_path,
                    serial=serial,
                    dex_path=dex_path,
                    short_side=short_side,
                    max_fps=max_fps,
                )
                if hasattr(cap, "latest") and hasattr(cap, "wait_for_frame"):
                    cap.start()
                    self._cap = cap
            except Exception:
                self._cap = None

    def mark_action(self) -> None:
        if self._cap is not None:
            seq, _ = self._cap.latest()
            self._last_seq = max(self._last_seq, int(seq))

    def grab(self, context: Any, *, timeout_s: float = 0.45) -> Any:
        if self._cap is not None:
            cur_seq, _ = self._cap.latest()
            item = self._cap.wait_for_frame(timeout_s=timeout_s, after_seq=max(cur_seq, self._last_seq))
            if item is not None:
                seq, pkt = item
                self._last_seq = max(self._last_seq, int(seq))
                if getattr(pkt, "bgr", None) is not None:
                    return pkt.bgr
            _, pkt = self._cap.latest()
            if pkt is not None and getattr(pkt, "bgr", None) is not None:
                return pkt.bgr
        return grab_controller_frame(get_controller(context))

    def close(self) -> None:
        if self._cap is not None:
            self._cap.close()
            self._cap = None

    def __enter__(self) -> "_UiFastCapture":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def _find_reward_summary_close_button(frame: Any) -> tuple[int, int]:
    """Locate the cyan circular close icon on the reward_summary modal across aspect ratios."""
    h, w = (int(frame.shape[0]), int(frame.shape[1])) if hasattr(frame, "shape") and len(frame.shape) >= 2 else (720, 1600)
    fallback = project_aspect_point("center", 442.0, 103.0, w, h)
    if not isinstance(frame, np.ndarray) or frame.ndim < 3 or h <= 0 or w <= 0:
        return fallback
    x0, y0 = project_aspect_point("center", 240.0, 36.0, w, h)
    x1, y1 = project_aspect_point("center", 640.0, 187.0, w, h)
    roi = frame[y0:y1, x0:x1]
    if roi.size == 0:
        return fallback
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    cyan = (b >= 200) & (g >= 150) & (r <= 120) & ((b - r) >= 100)
    ys, xs = np.where(cyan)
    if xs.size < 30:
        return fallback
    return (int(round(x0 + float(np.median(xs)))), int(round(y0 + float(np.median(ys)))))


def _dismiss_or_retry_modal(
    context: Any,
    frame: Any,
    entries: list[OcrEntry],
    parsed: LiveResult,
    *,
    allow_retry: bool,
    allow_settings_confirm: bool = False,
    ocr_node: str = "OcrFullScreen",
    fast_cap: _UiFastCapture | None = None,
) -> tuple[bool, bool]:
    """Handle transient popups and No Life/Pause retries. Returns (acted, consumed_retry_budget)."""
    shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
    h, w = int(shape[0]), int(shape[1])

    def _click_and_mark(x: int, y: int) -> None:
        _click_context_point(context, x, y)
        if fast_cap is not None:
            fast_cap.mark_action()

    if parsed.state == "loading":
        time.sleep(0.25)
        return True, False
    if parsed.state == "quit_confirm":
        cancel_xy = find_modal_button(entries, ("算了", "CANCEL", "いいえ", "キャンセル"), frame_shape=(h, w))
        if cancel_xy is not None:
            _click_and_mark(*cancel_xy)
            time.sleep(0.30)
            return True, False
    if parsed.state == "reward_get":
        close_xy = find_modal_button(
            entries, ("点击关闭", "點擊關閉", "TAP TO CLOSE", "关闭", "閉じる"), frame_shape=(h, w), min_y_frac=0.65
        ) or project_aspect_point("center", 0.0, 634.0, w, h)
        _click_and_mark(*close_xy)
        time.sleep(0.35)
        return True, False
    if parsed.state == "reward_summary":
        _click_and_mark(*_find_reward_summary_close_button(frame))
        time.sleep(0.35)
        return True, False
    if parsed.state == "song_unlocked":
        _click_and_mark(*project_aspect_point("right", 135.0, 57.4, w, h))
        time.sleep(0.35)
        return True, False
    if parsed.state == "download_confirm":
        if allow_settings_confirm:
            ok_xy = find_modal_button(
                entries, ("OK", "确定", "決定"), frame_shape=(h, w), min_y_frac=0.80
            ) or project_aspect_point("right", 256.0, 655.0, w, h)
            _live_log("info", "检测到新增数据下载确认，自动点击 OK 开始下载……")
            _click_and_mark(*ok_xy)
            time.sleep(0.35)
        else:
            cancel_xy = find_modal_button(
                entries, ("算了", "CANCEL", "いいえ", "キャンセル"), frame_shape=(h, w), min_y_frac=0.80
            ) or project_aspect_point("right", 488.0, 655.0, w, h)
            _click_and_mark(*cancel_xy)
            time.sleep(0.35)
        return True, False
    if parsed.state == "settings":
        if allow_settings_confirm:
            decide_xy = find_modal_button(
                entries, ("决定", "決定", "DECIDE", "START"), frame_shape=(h, w), min_y_frac=0.72
            ) or project_aspect_point("center", 259.0, 591.0, w, h)
            _live_log("info", "检测到演出前设置弹窗，自动确认并开始演出……")
            _click_and_mark(*decide_xy)
            time.sleep(0.25)
        else:
            _click_and_mark(*project_aspect_point("center", 442.0, 101.0, w, h))
            time.sleep(0.35)
        return True, False
    if parsed.state == "retry_confirm" and allow_retry:
        confirm_xy = find_modal_button(entries, ("重试", "RETRY", "リトライ"), frame_shape=(h, w))
        if confirm_xy is not None:
            _live_log("warning", "检测到重试确认弹窗，正在自动确认重试……")
            _click_and_mark(*confirm_xy)
            time.sleep(0.30)
            return True, False
    if parsed.state == "no_life" and allow_retry:
        retry_xy = find_modal_button(entries, ("重试", "RETRY", "リトライ"), frame_shape=(h, w))
        if retry_xy is not None:
            _live_log("warning", "检测到 No Life（生命耗尽），正在自动重试……")
            _click_and_mark(*retry_xy)
            time.sleep(0.55)
            f2, e2, p2 = _capture_ocr_state(context, ocr_node=ocr_node, fast_cap=fast_cap)
            if p2.state == "retry_confirm":
                s2 = f2.shape[:2] if hasattr(f2, "shape") else (h, w)
                c2 = find_modal_button(e2, ("重试", "RETRY", "リトライ"), frame_shape=s2) or (int(0.545 * s2[1]), int(0.753 * s2[0]))
                _click_and_mark(*c2)
                time.sleep(0.30)
            return True, True
    if parsed.state == "pause" and allow_retry:
        retry_xy = find_modal_button(entries, ("重试", "RETRY", "リトライ"), frame_shape=(h, w))
        if retry_xy is not None:
            _live_log("warning", "检测到演出暂停，正在自动重试……")
            _click_and_mark(*retry_xy)
            time.sleep(0.55)
            f2, e2, p2 = _capture_ocr_state(context, ocr_node=ocr_node, fast_cap=fast_cap)
            if p2.state == "retry_confirm":
                s2 = f2.shape[:2] if hasattr(f2, "shape") else (h, w)
                c2 = find_modal_button(e2, ("重试", "RETRY", "リトライ"), frame_shape=s2) or (int(0.545 * s2[1]), int(0.753 * s2[0]))
                _click_and_mark(*c2)
                time.sleep(0.30)
            return True, True
    return False, False


def _song_screen_with_frame(
    context: Any, *, allow_no_life_retry: bool = True, max_recoveries: int = 4
) -> tuple[Any, list[OcrEntry], tuple[int, int], LiveResult]:
    recoveries = 0
    for _ in range(max_recoveries + 2):
        if _TaskStop(context).is_set():
            raise RuntimeError("任务已停止。")
        frame = grab_controller_frame(get_controller(context))
        if frame is None:
            raise RuntimeError("无法获取游戏画面。请检查设备连接，并让游戏显示在屏幕上。")
        entries = extract_ocr_entries(context, frame)
        if _TaskStop(context).is_set():
            raise RuntimeError("任务已停止。")
        parsed = parse_live_result(entries)
        acted, used_retry = _dismiss_or_retry_modal(
            context,
            frame,
            entries,
            parsed,
            allow_retry=allow_no_life_retry and recoveries < max_recoveries,
        )
        if acted:
            if used_retry:
                recoveries += 1
            continue
        if parsed.state == "no_life":
            raise ValueError("当前是 No Life（生命耗尽）页面。请先在游戏中返回选曲或重试确认页，再启动任务；本次没有发送演奏输入。")
        if parsed.state == "result":
            raise ValueError("当前是结算页面。请先返回选曲或开歌确认页，再启动识曲/打歌任务。")
        shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
        return frame, entries, (int(shape[0]), int(shape[1])), parsed
    raise ValueError("当前页面处于过渡或弹窗状态，未能进入可识曲/打歌界面。")


def _song_screen(
    context: Any, *, allow_no_life_retry: bool = True, max_recoveries: int = 4
) -> tuple[list[OcrEntry], tuple[int, int], LiveResult]:
    _, entries, shape, parsed = _song_screen_with_frame(
        context, allow_no_life_retry=allow_no_life_retry, max_recoveries=max_recoveries
    )
    return entries, shape, parsed


_DEFAULT_SONG_SCREEN = _song_screen


def _recover_to_live_retry(
    context: Any,
    stop: _TaskStop,
    *,
    timeout_s: float = 25.0,
    expected_song: str = "",
    expected_difficulty: str = "",
    catalog: SongCatalog | None = None,
    game: GameId | None = None,
) -> bool:
    """Attempt to transition from No Life / Pause / Result / Confirm dialogs into a fresh chart attempt."""
    deadline = time.monotonic() + timeout_s
    retried = False
    unknown_streak = 0
    spec = get_highway_spec(game) if game is not None else None
    with _UiFastCapture(context, short_side=720, max_fps=12) as fast_cap:
        while time.monotonic() < deadline and not stop.is_set():
            frame = fast_cap.grab(context)
            if frame is None:
                time.sleep(0.20)
                continue
            if retried and spec is not None and isinstance(frame, np.ndarray):
                if detect_highway_state(frame, spec) == "active":
                    return True
            entries = extract_ocr_entries(context, frame, "OcrFullScreen")
            parsed = parse_live_result(entries)
            if parsed.state == "live" or (parsed.state == "loading" and retried):
                return retried
            if parsed.state == "loading":
                unknown_streak = 0
                time.sleep(0.25)
                continue
            acted, used_retry = _dismiss_or_retry_modal(
                context, frame, entries, parsed, allow_retry=True, allow_settings_confirm=True, fast_cap=fast_cap
            )
            if used_retry:
                retried = True
            if acted:
                unknown_streak = 0
                if parsed.state in ("retry_confirm", "no_life", "pause"):
                    return True
                if parsed.state == "settings":
                    retried = True
                    time.sleep(0.25)
                    continue
                if parsed.state == "download_confirm":
                    time.sleep(0.30)
                    continue
                continue
            shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
            if parsed.state == "live_portal":
                solo_xy = find_modal_button(entries, ("个人演出", "SOLO", "ソロライブ"), frame_shape=shape)
                if solo_xy is not None:
                    unknown_streak = 0
                    _click_context_point(context, *solo_xy)
                    fast_cap.mark_action()
                    time.sleep(0.45)
                    continue
            if parsed.state in ("result", "result_rewards"):
                next_xy = _find_next_button(entries, shape)
                unknown_streak = 0
                _click_context_point(context, *next_xy)
                fast_cap.mark_action()
                time.sleep(0.35)
                continue
            if parsed.state == "song_select":
                if expected_difficulty:
                    diff_xy = find_modal_button(entries, (expected_difficulty.upper(),), frame_shape=shape, min_y_frac=0.50)
                    if diff_xy is not None:
                        _click_context_point(context, *diff_xy)
                        fast_cap.mark_action()
                        time.sleep(0.20)
                decide_xy = find_modal_button(entries, ("决定", "決定", "DECIDE"), frame_shape=shape) or project_aspect_point(
                    "right", 265.0, 652.0, shape[1], shape[0]
                )
                unknown_streak = 0
                _click_context_point(context, *decide_xy)
                fast_cap.mark_action()
                time.sleep(0.45)
                continue
            if parsed.state == "team_confirm":
                if catalog is not None and expected_song:
                    rec, _ = catalog.recognize_song_with_frame(entries, frame, screen_state="team_confirm")
                    if rec and rec != expected_song:
                        # Re-check after a short settle delay to avoid transient fade-in jacket misreads.
                        time.sleep(0.35)
                        settle_frame = fast_cap.grab(context)
                        if settle_frame is not None:
                            settle_entries = extract_ocr_entries(context, settle_frame, "OcrFullScreen")
                            settle_parsed = parse_live_result(settle_entries)
                            if settle_parsed.state == "team_confirm":
                                rec2, _ = catalog.recognize_song_with_frame(
                                    settle_entries, settle_frame, screen_state="team_confirm"
                                )
                                if rec2 and rec2 != expected_song:
                                    raise ValueError(
                                        f"重试前检测到选曲变为 {rec2}（预期 {expected_song}），已停止自动重开。"
                                    )
                            else:
                                entries, frame, parsed = settle_entries, settle_frame, settle_parsed
                                continue
                        else:
                            raise ValueError(f"重试前检测到选曲变为 {rec}（预期 {expected_song}），已停止自动重开。")
                decide_xy = find_modal_button(
                    entries, ("决定", "決定", "DECIDE", "CONFIRM", "START", "开始演出", "開始演出"), frame_shape=shape
                ) or project_aspect_point("right", 342.0, 653.0, shape[1], shape[0])
                unknown_streak = 0
                retried = True
                _click_context_point(context, *decide_xy)
                fast_cap.mark_action()
                time.sleep(0.45)
                continue
            # Tolerate brief fade-in/animation frames between Result, Rewards, and Song Select.
            unknown_streak += 1
            if unknown_streak >= 8:
                return retried
            time.sleep(0.25)
    return retried


_RECOGNITION_SOURCE_LABELS = {
    "ocr+jacket": "OCR+曲绘",
    "jacket": "曲绘视觉",
    "ocr": "OCR文字",
    "none": "未命中",
}

_GAME_DISPLAY_LABELS = {
    GameId.BANDORI: "BanG Dream!",
    GameId.OURNOTES: "Our Notes",
    GameId.HOLODORI: "hololive Dreams",
}


def _raise_if_cross_game_song(
    repo: ChartRepository,
    selected_game: GameId,
    entries: list[OcrEntry],
    frame: Any,
    screen_state: str,
) -> None:
    """Emit an actionable resource-switch hint when the foreground screen belongs to another game."""
    for other_game in GameId:
        if other_game == selected_game:
            continue
        other_catalog = SongCatalog.load(repo, other_game)
        try:
            other_song, _ = other_catalog.recognize_song_with_frame(entries, frame, screen_state=screen_state)
        except ValueError:
            other_song = None
        if other_song:
            cur_label = _GAME_DISPLAY_LABELS.get(selected_game, selected_game.value)
            other_label = _GAME_DISPLAY_LABELS.get(other_game, other_game.value)
            raise ValueError(
                f"当前左上角资源类型为「{cur_label}」，但画面识别到「{other_label}」曲目 {other_song}！"
                f"请先在左上角将「资源类型」切换为「{other_label}」后再启动。"
            )


@register_custom_action("maarhythm_identify_song")
class IdentifyLiveSongAction(CustomAction):
    """Inspect the current song without starting a live or posting inputs."""

    def run(self, context: Any, argv: Any) -> bool:
        try:
            param = _live_params(context, argv)
            game, _ = resolve_game_and_locale(param)
            repo = ChartRepository(Path(param["charts_dir"]) if param.get("charts_dir") else None)
            catalog = SongCatalog.load(repo, game)
            _live_log("info", "正在识别当前曲目（只读取画面）……")
            if _song_screen is _DEFAULT_SONG_SCREEN:
                frame, entries, _, parsed = _song_screen_with_frame(context, allow_no_life_retry=False)
            else:
                frame = None
                entries, _, parsed = _song_screen(context, allow_no_life_retry=False)
            song_id, rec_source = catalog.recognize_song_with_frame(
                entries, frame, screen_state=parsed.state
            )
            if song_id is None:
                _raise_if_cross_game_song(repo, game, entries, frame, parsed.state)
                raise ValueError("未识别到本地谱库中的完整歌名。请进入只显示一首歌的开歌确认页，或在「曲目选择」中按歌名/ID搜索。")
            choices = [item for item in catalog.choices if item.song_id == song_id]
            difficulty = recognize_difficulty(entries, frame_bgr=frame, screen_state=parsed.state)
            available = "、".join(f"{item.difficulty.upper()} {item.level}".strip() for item in choices)
            src_label = _RECOGNITION_SOURCE_LABELS.get(rec_source, rec_source)
            _live_log("success", f"识别到：{choices[0].title}（{song_id}）；画面难度：{difficulty.upper() if difficulty else '未能唯一确定，请手动选择'}；本地谱面：{available}；识别方式：{src_label}。")
            return True
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            _live_log("error", str(exc))
            return False


def resolve_default_profiles_dir() -> Path:
    """Resolve calibration profiles directory inside MFA persistent config/ folder."""
    cfg_env = os.environ.get("MAARHYTHM_CONFIG_DIR", "").strip()
    if cfg_env:
        return Path(cfg_env) / "local_profiles"
    if (Path.cwd() / "interface.json").is_file():
        return Path.cwd() / "config" / "local_profiles"
    return Path(__file__).resolve().parents[3] / "config" / "local_profiles"


def _profile_path(param: dict[str, Any], profile_id: str) -> Path:
    base = Path(param["profile_dir"]) if param.get("profile_dir") else resolve_default_profiles_dir()
    return base / f"{profile_id}.json"


def _is_single_apk_controller(controller: Any) -> bool:
    if controller is None or extract_adb_target(controller) is not None:
        return False
    raw_info = getattr(controller, "info", None)
    info = raw_info() if callable(raw_info) else raw_info
    if isinstance(info, dict) and "android" in str(info.get("type", "")).strip().lower():
        return True
    pi_controller = os.environ.get("PI_CONTROLLER", "").strip().lower()
    if "androidnative" in pi_controller or "accessibility" in pi_controller:
        return True
    type_name = type(controller).__name__.lower()
    if "androidnative" in type_name or "accessibility" in type_name:
        return True
    return "ANDROID_ARGUMENT" in os.environ or "ANDROID_ROOT" in os.environ


def _sanitize_profile_token(raw: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", raw.strip())
    return cleaned.strip("_.") or "unknown"


def _resolve_device_profile_id(
    param: dict[str, Any], game_value: str, controller: Any = None
) -> tuple[str, str | None]:
    """Return (profile_id, optional_seed_profile_id) scoped by platform, ADB device, or local APK."""
    explicit = param.get("profile_id")
    if explicit:
        return str(explicit), None
    platform_mode = resolve_platform_mode(param)
    if platform_mode == "win32":
        return f"{game_value}_pc_default", None
    adb_target = extract_adb_target(controller)
    if adb_target is not None:
        _, serial = adb_target
        if serial.strip():
            token = _sanitize_profile_token(serial)
            return f"{game_value}_adb_{token}", None
    if _is_single_apk_controller(controller):
        run_mode = (
            os.environ.get("MAARHYTHM_ANDROID_RUN_MODE", "").strip().lower()
            or str(param.get("android_run_mode", "") or "").strip().lower()
        )
        if run_mode == "accessibility":
            return f"{game_value}_apk_accessibility", None
        return f"{game_value}_apk_local", None
    return f"{game_value}_default", None


def _resolve_profile_id(param: dict[str, Any], game_value: str) -> str:
    profile_id, _ = _resolve_device_profile_id(param, game_value, controller=None)
    return profile_id


def _load_device_calibration_profile(
    param: dict[str, Any], game: GameId, profile_id: str, seed_profile_id: str | None = None
) -> tuple[Any, Path]:
    path = _profile_path(param, profile_id)
    if not path.exists() and seed_profile_id and seed_profile_id != profile_id:
        seed_path = _profile_path(param, seed_profile_id)
        if seed_path.exists():
            seeded = load_calibration_profile(path=seed_path, game=game, profile_id=seed_profile_id)
            return replace(seeded, profile_id=profile_id, sample_count=0), path
    return load_calibration_profile(path=path, game=game, profile_id=profile_id), path


def _build_keyboard_mapping(param: dict[str, Any], game: Any) -> KeyboardMapping:
    base = get_game_profile(game).default_pc_keyboard_mapping or KeyboardMapping()
    kwargs = {
        "tap_hold_ms": float(param.get("tap_hold_ms", base.tap_hold_ms)),
        "flick_stagger_ms": float(param.get("flick_stagger_ms", base.flick_stagger_ms)),
        "flick_neighbor_hold_ms": float(
            param.get("flick_neighbor_hold_ms", base.flick_neighbor_hold_ms)
        ),
        "slide_overlap_ms": float(param.get("slide_overlap_ms", base.slide_overlap_ms)),
        "back_vk_code": int(param.get("back_vk_code", base.back_vk_code)),
    }
    keymap = param.get("keymap")
    if keymap:
        return KeyboardMapping.from_key_spec(keymap, **kwargs)
    return KeyboardMapping(lane_keys=base.lane_keys, **kwargs)


def _scale_controller_geometry(
    game: GameId, geometry: LaneGeometry, width: int, height: int
) -> LaneGeometry:
    sx, sy = width / geometry.screen_width, height / geometry.screen_height
    left = geometry.lane_left_x * sx
    right = geometry.lane_right_x * sx
    judgment_y = geometry.judgment_y * sy
    if game == GameId.HOLODORI and geometry == get_game_profile(game).default_lane_geometry:
        spec = get_highway_spec(game)
        center = width * spec.x_center_frac
        half_width = min(0.49 * width, height * spec.hw_judg_h_frac)
        left, right = center - half_width, center + half_width
        judgment_y = height * spec.y_judg_frac
    return replace(
        geometry,
        screen_width=width,
        screen_height=height,
        lane_left_x=left,
        lane_right_x=right,
        judgment_y=judgment_y,
        spawn_y=geometry.spawn_y * sy,
    )


def _controller_geometry(game: GameId, geometry: LaneGeometry, sync: ChartSync) -> LaneGeometry:
    return _scale_controller_geometry(game, geometry, sync.controller_width, sync.controller_height)


def _wait_for_result(
    context: Any,
    *,
    timeout_s: float,
    expected_combo: int | None,
    ocr_node: str = "OcrFullScreen",
    game: GameId | None = None,
) -> LiveResult:
    start_mono = time.monotonic()
    deadline = start_mono + timeout_s
    last_result = LiveResult()
    spec = get_highway_spec(game) if game is not None else None
    with _UiFastCapture(context, short_side=720, max_fps=12) as fast_cap:
        while not getattr(context.tasker, "stopping", False):
            frame = fast_cap.grab(context)
            if frame is not None:
                if (
                    spec is not None
                    and isinstance(frame, np.ndarray)
                    and (time.monotonic() - start_mono) < 3.5
                    and detect_highway_state(frame, spec) == "active"
                ):
                    time.sleep(0.20)
                    continue
                entries = extract_ocr_entries(context, frame, ocr_node)
                result = parse_live_result(entries, expected_note_count=expected_combo)
                if result.state in ("reward_get", "reward_summary", "song_unlocked", "loading"):
                    acted, _ = _dismiss_or_retry_modal(
                        context, frame, entries, result, allow_retry=False, ocr_node=ocr_node, fast_cap=fast_cap
                    )
                    if acted:
                        continue
                if result.verified or result.state == "no_life":
                    return result
                if result.state == "result" or last_result.state == "unknown":
                    last_result = result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
    return last_result


def _find_next_button(entries: list[OcrEntry], frame_shape: tuple[int, int]) -> tuple[int, int]:
    """Locate the bottom-right '下一步 / NEXT' pill even when OCR only captures a split character ('步'/'下')."""
    h, w = int(frame_shape[0]), int(frame_shape[1])
    matched = find_modal_button(entries, ("下一步", "NEXT", "次へ"), frame_shape=(h, w), min_y_frac=0.72)
    if matched is not None:
        return matched
    for item in entries:
        if isinstance(item, str):
            continue
        text, box = item
        if box is None or len(box) != 4 or min(box[2], box[3]) <= 0:
            continue
        cleaned = str(text or "").strip()
        if any(tok in cleaned for tok in ("步", "下")):
            cx = box[0] + box[2] / 2.0
            cy = box[1] + box[3] / 2.0
            if cx >= 0.68 * w and 0.78 * h <= cy <= 0.97 * h:
                return (int(round(cx)), int(round(cy)))
    return project_aspect_point("right", 265.0, 652.0, w, h)


def _find_live_pause_button(frame: Any) -> tuple[int, int]:
    """Locate the top-right in-game pause icon centroid across aspect ratios."""
    h, w = (int(frame.shape[0]), int(frame.shape[1])) if hasattr(frame, "shape") and len(frame.shape) >= 2 else (720, 1600)
    fallback = project_aspect_point("right", 72.0, 49.0, w, h)
    if not isinstance(frame, np.ndarray) or frame.ndim < 3 or h <= 0 or w <= 0:
        return fallback
    x0, y0 = project_aspect_point("right", 192.0, 14.0, w, h)
    x1, y1 = w, max(1, project_aspect_point("right", 0.0, 101.0, w, h)[1])
    roi = frame[y0:y1, x0:x1]
    if roi.size == 0:
        return fallback
    b, g, r = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
    cmin = np.minimum(np.minimum(r, g), b)
    cmax = np.maximum(np.maximum(r, g), b)
    mask = (cmin >= 205) & ((cmax - cmin) <= 40)
    ys, xs = np.where(mask)
    if xs.size < 12:
        return fallback
    return (int(round(x0 + float(np.median(xs)))), int(round(y0 + float(np.median(ys)))))


def _pause_live_for_retry(context: Any, stop: _TaskStop, *, max_clicks: int = 3) -> bool:
    """Click the in-game Pause icon mid-song until the pause or retry/result modal is visible."""
    stop_states = ("pause", "retry_confirm", "no_life", "result", "result_rewards", "song_select", "team_confirm")
    with _UiFastCapture(context, short_side=720, max_fps=12) as fast_cap:
        frame, _, parsed = _capture_ocr_state(context, fast_cap=fast_cap)
        if parsed.state in stop_states:
            return True
        for _ in range(max_clicks):
            if stop.is_set():
                return False
            px, py = _find_live_pause_button(frame)
            _click_context_point(context, px, py)
            fast_cap.mark_action()
            time.sleep(0.35)
            frame, _, parsed = _capture_ocr_state(context, fast_cap=fast_cap)
            if parsed.state in stop_states:
                return True
        return parsed.state in stop_states


def _normalize_manual_offset_raw(raw_val: Any) -> str:
    if raw_val is None:
        return ""
    text = str(raw_val).strip()
    if not text or text == "{DeviceOffsetMs}":
        return ""
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"手填设备延迟偏移无效：{text}（请输入毫秒数字，如 -67.5）") from exc
    if not math.isfinite(value):
        raise ValueError(f"手填设备延迟偏移无效：{text}")
    return text


def _apply_manual_offset_setting(
    profile: DeviceCalibrationProfile, path: Path, raw_val: Any
) -> tuple[bool, float]:
    """Apply a user-entered offset string once while keeping future auto-calibrations intact."""
    normalized = _normalize_manual_offset_raw(raw_val)
    max_offset_ms = float(getattr(profile, "max_offset_ms", 250.0))
    prev_raw = getattr(profile, "manual_offset_raw", None)
    if not normalized:
        if prev_raw:
            profile.manual_offset_raw = None
            save_calibration_profile(profile, path)
        return False, float(profile.offset_ms)
    clamped = max(-max_offset_ms, min(max_offset_ms, float(normalized)))
    if normalized != (prev_raw or ""):
        profile.offset_ms = round(clamped, 2)
        profile.manual_offset_raw = normalized
        save_calibration_profile(profile, path)
        return True, float(profile.offset_ms)
    return False, float(profile.offset_ms)


def _persist_live_offset_if_needed(
    profile: DeviceCalibrationProfile, path: Path, offset_ms: float, enabled: bool
) -> float | None:
    if not enabled:
        return None
    max_offset_ms = float(getattr(profile, "max_offset_ms", 250.0))
    clamped = max(-max_offset_ms, min(max_offset_ms, float(offset_ms)))
    if abs(clamped - profile.offset_ms) < 0.05:
        return None
    profile.offset_ms = round(clamped, 2)
    save_calibration_profile(profile, path)
    return float(profile.offset_ms)


def _save_timing_calibration(
    profile: Any, path: Path, stats: FastSlowStats, *, prev_delta_ms: float = 0.0
) -> float:
    profile.offset_ms, delta_ms = compute_adaptive_offset_update(
        stats=stats,
        current_offset_ms=profile.offset_ms,
        max_offset_ms=profile.max_offset_ms,
        prev_delta_ms=prev_delta_ms,
    )
    profile.sample_count += stats.fast + stats.slow
    save_calibration_profile(profile, path)
    return delta_ms


@register_custom_action("maarhythm_rhythm_autoplay")
class RhythmAutoPlayAction(CustomAction):
    """Align a selected chart, dispatch inputs, then verify the in-game result."""

    def run(self, context: Any, argv: Any) -> bool:
        details: dict[str, Any] = {}
        try:
            return self._run(context, _live_params(context, argv), details)
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            import traceback

            traceback.print_exc(file=sys.stderr)
            details.update(status="failed", reason=str(exc))
            return False
        finally:
            if details.get("reason"):
                _live_log("error", str(details["reason"]))
            elif details.get("status") == "all_perfect":
                if details.get("calibrated_offset_ms") is not None:
                    cal_ms = details["calibrated_offset_ms"]
                    prof = details.get("profile_id", "default")
                    _live_log(
                        "success",
                        f"基准校准并通过 All Perfect 验证：已为设备 [{prof}] 保存并应用延迟 {float(cal_ms):+.1f}ms（后续全曲库曲目自动沿用）。",
                    )
                else:
                    _live_log("success", "游戏结算已确认：All Perfect。")
            elif details.get("status") == "calibration_converged":
                cal_ms = details.get("calibrated_offset_ms", details.get("updated_input_offset_ms", 0.0))
                prof = details.get("profile_id", "default")
                _live_log(
                    "success",
                    f"基准校准完成：已为设备 [{prof}] 保存并应用延迟偏移 {float(cal_ms):+.1f}ms（后续全曲库曲目将自动沿用）。",
                )
            elif details.get("status") == "not_all_perfect":
                _live_log("warning", "演奏结束，游戏结算未达到 All Perfect。")
            print(f"[MaaRhythm Live] {json.dumps(details, ensure_ascii=True)}", flush=True)

    def _run(self, context: Any, param: dict[str, Any], details: dict[str, Any]) -> bool:
        game, _ = resolve_game_and_locale(param)
        song_id = str(param.get("song_id") or "").strip()
        difficulty = str(param.get("difficulty", "expert")).strip().lower()
        profile_id, seed_profile_id = _resolve_device_profile_id(param, game.value, get_controller(context))
        calibration_only = bool(param.get("calibration_only", False))
        calibration_require_ap = bool(param.get("calibration_require_ap", True))
        rt_overrides = load_runtime_overrides()
        raw_usb = param.get("usb_mode", "standard")
        if rt_overrides.get("usb_mode") in ("standard", "lightweight", "ultra_lightweight"):
            raw_usb = rt_overrides["usb_mode"]
        usb_mode = "standard" if calibration_only else str(raw_usb or "standard").strip().lower()
        if usb_mode not in ("standard", "lightweight", "ultra_lightweight"):
            raise ValueError(f"不支持的 USB 传输减负模式：{usb_mode}")
        details["usb_mode"] = usb_mode
        play_mode = PlayMode.STRICT_AP if calibration_only else PlayMode(str(param.get("play_mode", PlayMode.HUMANIZED_FC.value)))
        input_mode = resolve_input_mode(param)
        verify_result = bool(param.get("verify_result", False))
        stop = _TaskStop(context)
        if stop.is_set():
            raise RuntimeError("任务已停止。")
        if param.get("selected_song_id") and param.get("selected_game", game.value) != game.value:
            raise ValueError("所选谱面属于其他游戏。请切换到对应资源，或重新选择曲目。")
        charts_dir = Path(param["charts_dir"]) if param.get("charts_dir") else None
        repo = ChartRepository(root_dir=charts_dir)
        catalog = SongCatalog.load(repo, game)
        visual_sync = "song_start_ms" not in param and param.get("sync_mode", "immediate") == "visual"
        auto_retry_no_life = bool(param.get("auto_retry_no_life", True))
        can_retry = auto_retry_no_life and visual_sync and input_mode == InputMode.TOUCH
        entry_frame = None
        entry_frame_shape = (720, 1600)
        entry_entries: list[OcrEntry] = []
        entry_state = LiveResult()
        if visual_sync or not song_id or difficulty == "auto":
            _live_log("info", "正在检查游戏页面和曲目信息……")
            if _song_screen is _DEFAULT_SONG_SCREEN:
                entry_frame, entry_entries, entry_frame_shape, entry_state = _song_screen_with_frame(
                    context, allow_no_life_retry=can_retry and bool(song_id)
                )
            else:
                entry_entries, entry_frame_shape, entry_state = _song_screen(
                    context, allow_no_life_retry=can_retry and bool(song_id)
                )
            try:
                recognized_song, rec_source = catalog.recognize_song_with_frame(
                    entry_entries, entry_frame, screen_state=entry_state.state
                )
            except ValueError:
                if not song_id:
                    raise
                recognized_song, rec_source = None, "none"
            if recognized_song is not None:
                details["recognition_source"] = rec_source
            if not song_id:
                if recognized_song is None:
                    _raise_if_cross_game_song(repo, game, entry_entries, entry_frame, entry_state.state)
                    raise ValueError("未识别到曲目。请在「谱面自动打歌」设置的「曲目选择」中按歌名/ID搜索，或在游戏的单曲开歌确认页重试自动识别。")
                song_id = recognized_song
            elif recognized_song and recognized_song != song_id:
                raise ValueError(f"画面识别到 {recognized_song}，与所选谱面 {song_id} 不一致。请在游戏和助手中选择同一首歌。")
            screen_difficulty = recognize_difficulty(
                entry_entries, frame_bgr=entry_frame, screen_state=entry_state.state
            )
            if difficulty == "auto":
                if screen_difficulty is None:
                    raise ValueError("无法唯一识别当前难度。请手动选择具体谱面或难度；画面同时出现多个难度标签时不会猜测。")
                difficulty = screen_difficulty
            elif screen_difficulty and screen_difficulty != difficulty:
                raise ValueError(f"画面难度 {screen_difficulty.upper()} 与所选 {difficulty.upper()} 不一致。请确认游戏难度。")
        details.update(game=game.value, song_id=song_id, difficulty=difficulty, input=input_mode.value, mode=play_mode.value)
        if not re.fullmatch(r"[\w.-]+", song_id) or not re.fullmatch(r"[\w-]+", difficulty):
            raise ValueError("请选择有效的曲目和难度。可在任务设置中搜索歌名，或填写本地曲目 ID。")
        if song_id.casefold() == "demo_song":
            raise ValueError("demo_song 是演示谱面。请在任务设置中选择真实曲目。")

        details["chart_path"] = str(repo.resolve_path(game, song_id, difficulty))
        try:
            chart = repo.load_chart(game=game, song_id=song_id, difficulty=difficulty)
        except ChartNotFoundError as exc:
            fetched_path: Path | None = None
            if bool(param.get("auto_sync_missing_chart", False)):
                try:
                    fetched_path = ensure_chart_available_online(
                        game,
                        song_id,
                        difficulty,
                        repo,
                        source_url=str(param.get("sync_source_url", "") or ""),
                    )
                except Exception:
                    fetched_path = None
            if fetched_path is not None:
                _live_log("info", f"已自动在线同步并转换新谱面：{song_id} / {difficulty.upper()}。")
                details["chart_path"] = str(fetched_path)
                details["auto_synced_chart"] = True
                chart = repo.load_chart(game=game, song_id=song_id, difficulty=difficulty)
                catalog = SongCatalog.load(repo, game)
            else:
                raise ValueError(
                    f"本地缺少 {song_id} / {difficulty.upper()} 谱面。请先运行「同步并处理最新谱面」或手动导入对应谱面。查找位置：{repo.resolve_path(game, song_id, difficulty)}"
                ) from exc
        if chart.first_note() is None:
            raise ValueError("所选谱面没有可演奏音符，请重新导入有效谱面。")
        choice = catalog.get(song_id, difficulty)
        _live_log("info", f"已选谱面：{choice.label if choice else song_id + ' / ' + difficulty.upper()}。")
        expected_combo = getattr(chart, "expected_combo", None)
        profile, path = _load_device_calibration_profile(param, game, profile_id, seed_profile_id)
        if bool(param.get("reset_device_offset", False)):
            profile.offset_ms = 0.0
            profile.sample_count = 0
            profile.manual_offset_raw = None
            save_calibration_profile(profile, path)
            _live_log("info", f"已重置设备 [{profile_id}] 记忆延迟偏移为 0.0ms。")
        applied_manual, _ = _apply_manual_offset_setting(profile, path, param.get("manual_offset_ms"))
        if applied_manual:
            _live_log("info", f"已保存并应用手填设备延迟偏移：{profile.offset_ms:+.1f}ms（设备 {profile_id}）。")
        _live_log(
            "info",
            f"当前设备 [{profile_id}] 生效延迟偏移：{profile.offset_ms:+.1f}ms（累计样本 {int(getattr(profile, 'sample_count', 0))}）。",
        )
        details.update(
            profile_id=getattr(profile, "profile_id", profile_id),
            expected_combo=expected_combo,
            source_sha256=getattr(chart, "source_sha256", None),
            input_offset_ms=profile.offset_ms,
        )
        is_android_agent = _is_android_agent_runtime()
        flick_profile = None
        if input_mode == InputMode.TOUCH:
            if "flick_profile" in param:
                if not isinstance(param["flick_profile"], dict):
                    raise ValueError("flick_profile must be an object")
                flick_profile = FlickProfile(**param["flick_profile"])
            elif game == GameId.HOLODORI and play_mode == PlayMode.STRICT_AP:
                flick_profile = (
                    _HOLODORI_ANDROID_ACCESSIBILITY_FLICK_PROFILE
                    if is_android_agent
                    else _HOLODORI_STRICT_FLICK_PROFILE
                )
        details["flick_profile"] = flick_profile.to_dict() if flick_profile is not None else None

        if play_mode == PlayMode.HUMANIZED_FC:
            humanization = HumanizationConfig(
                enabled=True,
                timing_jitter_ms=float(param.get("timing_jitter_ms", 8.0)),
                position_jitter_px=int(param.get("position_jitter_px", 5)),
                seed=param.get("seed"),
            )
        else:
            humanization = HumanizationConfig(enabled=False)

        ctrl = context.tasker.controller
        base_song_start_ms: float | None = (
            float(param["song_start_ms"]) if "song_start_ms" in param else None
        )
        base_geometry = profile.lane_geometry
        working_offset_ms = float(profile.offset_ms)
        profile_mtime_ns = path.stat().st_mtime_ns if path.is_file() else 0
        auto_calibrate_enabled = (
            True
            if calibration_only
            else bool(
                rt_overrides["auto_calibrate"]
                if "auto_calibrate" in rt_overrides
                else param.get("auto_calibrate", True)
            )
        )
        live_feedback_enabled = (
            True
            if calibration_only
            else (False if usb_mode == "ultra_lightweight" else bool(param.get("live_timing_feedback", True)))
        )
        if usb_mode == "lightweight":
            _live_log("warning", "⚠ 轻量化减负模式已启用：开局后将暂停画面预览以减轻 USB 传输压力（曲终恢复），兼容性略低于默认完整模式。")
        elif usb_mode == "ultra_lightweight":
            _live_log("warning", "⚠ 极致轻量化模式已启用：将暂停画面预览并关闭局中实时调偏，仅按谱面与已存偏移全速输入并定时低频巡检状态（兼容性低于默认模式，建议仅用于已稳 AP 曲目）。")
        max_retries = max(0, int(param.get("max_retries", param.get("max_no_life_retries", 5)))) if can_retry else 0
        calib_verify_left = max(0, int(param.get("calibration_verify_passes", 1))) if calibration_only else 0
        retries_used = 0
        prev_calib_delta = 0.0
        calib_history: list[dict[str, Any]] = []
        auto_confirm_start = bool(param.get("auto_confirm_start", True))

        precompiled_geom: LaneGeometry | None = None
        precompiled_events: list[TouchEvent] | None = None
        min_slide_interval_ms = 42.0 if is_android_agent else 10.0
        tap_duration_ms = 28.0
        hold_release_clear_ms = 26.0 if is_android_agent else 0.0
        enforce_two_finger_budget = True
        if input_mode == InputMode.TOUCH and visual_sync and entry_frame_shape is not None:
            pre_h, pre_w = int(entry_frame_shape[0]), int(entry_frame_shape[1])
            if pre_h > 0 and pre_w > 0:
                precompiled_geom = _scale_controller_geometry(game, base_geometry, pre_w, pre_h)
                precompiled_events = compile_touch_events(
                    chart=chart,
                    geometry=precompiled_geom,
                    offset_ms=0.0,
                    humanization=humanization,
                    flick_profile=flick_profile,
                    min_slide_move_interval_ms=min_slide_interval_ms,
                    tap_duration_ms=tap_duration_ms,
                    hold_release_clear_ms=hold_release_clear_ms,
                    enforce_two_finger_budget=enforce_two_finger_budget,
                )

        auto_confirmed_start = False
        pending_recover = False
        nav_recoveries = 0
        max_nav_recoveries = 8
        _nav_states = (
            "song_select",
            "team_confirm",
            "settings",
            "download_confirm",
            "live_portal",
            "reward_get",
            "reward_summary",
            "song_unlocked",
        )

        if visual_sync and auto_confirm_start and entry_state.state in _nav_states:
            if entry_state.state == "team_confirm":
                decide_xy = find_modal_button(
                    entry_entries,
                    ("决定", "決定", "DECIDE", "CONFIRM", "START", "开始演出", "開始演出"),
                    frame_shape=entry_frame_shape,
                )
                if decide_xy is not None:
                    _live_log("info", "已在开歌确认页点击开始演出……")
                    _click_context_point(context, *decide_xy)
                    auto_confirmed_start = True
                    for _ in range(3):
                        time.sleep(0.35)
                        f_set, e_set, p_set = _capture_ocr_state(context)
                        if p_set.state in ("settings", "download_confirm"):
                            _dismiss_or_retry_modal(
                                context, f_set, e_set, p_set, allow_retry=False, allow_settings_confirm=True
                            )
                            continue
                        if p_set.state == "loading":
                            continue
                        break
            else:
                _live_log("info", f"检测到开歌前置页面（{entry_state.state}），正在快速自动推进至开歌……")
                auto_confirmed_start = _recover_to_live_retry(
                    context,
                    stop,
                    expected_song=song_id,
                    expected_difficulty=difficulty,
                    catalog=catalog,
                    game=game,
                )

        while True:
            if wait_while_paused(stop.is_set):
                raise RuntimeError("任务已停止。")
            live_rt = load_runtime_overrides()
            if not calibration_only and live_rt:
                if live_rt.get("usb_mode") in ("standard", "lightweight", "ultra_lightweight"):
                    usb_mode = str(live_rt["usb_mode"])
                    live_feedback_enabled = False if usb_mode == "ultra_lightweight" else bool(param.get("live_timing_feedback", True))
                if "auto_calibrate" in live_rt:
                    auto_calibrate_enabled = bool(live_rt["auto_calibrate"])
            cur_mtime = path.stat().st_mtime_ns if path.is_file() else 0
            if cur_mtime and cur_mtime != profile_mtime_ns:
                try:
                    reloaded = load_calibration_profile(path=path, game=game, profile_id=profile_id)
                    profile = reloaded
                    working_offset_ms = float(reloaded.offset_ms)
                    profile_mtime_ns = cur_mtime
                except Exception:
                    pass
            if pending_recover:
                pending_recover = False
                _recover_to_live_retry(
                    context,
                    stop,
                    expected_song=song_id,
                    expected_difficulty=difficulty,
                    catalog=catalog,
                    game=game,
                )
                if stop.is_set():
                    raise RuntimeError("任务已停止。")

            song_start_ms = base_song_start_ms
            geometry = base_geometry
            if visual_sync:
                _live_log("info", "正在等待谱面开头对齐（最长45秒）。请在游戏开歌确认页开始演奏；可随时点击停止。")
                sync_budget_ms = float(param.get("sync_timeout_ms", 45_000))
                sync_deadline_s = time.monotonic() + sync_budget_ms / 1000.0
                sync: ChartSync | None = None
                retry_from_sync = False
                proactive_sync = can_retry and (auto_confirmed_start or retries_used > 0 or entry_state.state != "team_confirm")
                while True:
                    rem_ms = max(500.0, (sync_deadline_s - time.monotonic()) * 1000.0)
                    with _high_res_windows_timer():
                        sync = self._visual_sync_song_start(
                            controller=get_controller(context),
                            chart=chart,
                            input_offset_ms=working_offset_ms,
                            timeout_ms=rem_ms,
                            should_stop=stop.is_set,
                            inactive_timeout_ms=8_000.0 if proactive_sync else None,
                            precompiled=precompiled_events is not None,
                            require_opening_headroom=play_mode == PlayMode.STRICT_AP,
                        )
                    if sync is not None or stop.is_set():
                        break
                    if not can_retry:
                        break
                    _, _, check_state = _capture_ocr_state(context)
                    if check_state.state in _nav_states and nav_recoveries < max_nav_recoveries:
                        nav_recoveries += 1
                        pending_recover = True
                        _live_log("info", f"对齐前检测到页面 {check_state.state}，正在自动处理并继续……")
                        retry_from_sync = True
                        break
                    if check_state.state in ("no_life", "retry_confirm", "pause", "quit_confirm", "result", "result_rewards") and retries_used < max_retries:
                        retries_used += 1
                        pending_recover = True
                        _live_log("warning", f"对齐阶段检测到 {check_state.state}，正在自动重试（{retries_used}/{max_retries}）……")
                        retry_from_sync = True
                        break
                    if not proactive_sync or check_state.state not in ("loading", "live"):
                        break
                    if time.monotonic() >= sync_deadline_s:
                        break
                if retry_from_sync:
                    continue
                if sync is None:
                    reason = "任务已停止。" if stop.is_set() else "未能在时限内对齐谱面开头，本次未发送演奏输入。请确认游戏与所选曲目/难度一致，在开歌前启动任务，再在游戏点击开始。"
                    details.update(status="failed", reason=reason, retries_used=retries_used)
                    return False
                song_start_ms = sync.song_start_ms
                details["sync"] = asdict(sync)
                geometry = _controller_geometry(game, geometry, sync)
                _live_log("info", f"谱面开头已对齐（散布 {sync.phase_spread_ms:.1f}ms），开始演奏……")

            no_life_abort = threading.Event()
            ap_break_abort = threading.Event()
            user_pause_abort = threading.Event()
            attempt_stop = _TaskStop(context, no_life_abort)
            live_tracker = (
                AdaptiveTimingController(
                    game=game,
                    initial_offset_ms=working_offset_ms,
                    config=TimingFeedbackConfig(
                        max_shift_ms=min(55.0, max(35.0, float(getattr(profile, "max_offset_ms", 250.0)))),
                        step_ms=5.5,
                        cooldown_ms=500.0,
                        slow_capture_dt_ms=550.0,
                    ),
                )
                if live_feedback_enabled
                else None
            )
            monitor_thread: threading.Thread | None = None
            monitor_stop = threading.Event()
            watch_no_life = bool(can_retry and retries_used < max_retries)
            watch_ap_break = bool(
                watch_no_life
                and play_mode == PlayMode.STRICT_AP
                and live_tracker is not None
                and param.get("auto_abort_on_ap_break", True)
            )
            ap_settle_quiet_s = max(0.0, float(param.get("ap_break_settle_quiet_s", 4.0)))
            ap_settle_max_s = max(ap_settle_quiet_s, float(param.get("ap_break_settle_max_s", 14.0)))
            ap_settle_min_single_s = float(
                param.get(
                    "ap_break_settle_min_single_s",
                    min(ap_settle_max_s, 7.0) if "ap_break_settle_quiet_s" not in param else ap_settle_quiet_s,
                )
            )
            ultra_light = usb_mode == "ultra_lightweight"
            mon_adb = (
                extract_adb_target(get_controller(context))
                if (watch_no_life or live_tracker is not None)
                else None
            )
            mon_dex = resolve_cap_dex_path() if mon_adb is not None else None
            mon_cap_snapshot: dict[str, Any] = {}
            if mon_adb is not None and mon_dex is not None:
                adb_path, serial = mon_adb
                cap_short_side = 160 if ultra_light else 180
                cap_max_fps = 1 if ultra_light else 8
                ultra_poll_s = max(1.0, float(param.get("ultra_light_poll_interval_s", 2.5)))

                def _watch_no_life() -> None:
                    spec = get_highway_spec(game)
                    try:
                        mon_cap = AndroidDexFastCapture(
                            adb_path=adb_path,
                            serial=serial,
                            dex_path=mon_dex,
                            short_side=cap_short_side,
                            max_fps=cap_max_fps,
                        )
                        mon_cap.start()
                    except Exception as exc:
                        mon_cap_snapshot["error"] = str(exc)
                        return
                    seq = 0
                    consecutive_modal = 0
                    first_ap_break_mono: float | None = None
                    last_ap_adj_mono: float | None = None
                    ap_adj_count = 0
                    try:
                        # Poll only local Python state here; calling Tasker.stopping concurrently
                        # with playback touch IPC can wedge MaaAgentServer.
                        while not monitor_stop.is_set():
                            if is_task_paused():
                                user_pause_abort.set()
                                no_life_abort.set()
                                return
                            if ultra_light:
                                elapsed = 0.0
                                while elapsed < ultra_poll_s:
                                    if monitor_stop.wait(timeout=0.25):
                                        return
                                    if is_task_paused():
                                        user_pause_abort.set()
                                        no_life_abort.set()
                                        return
                                    elapsed += 0.25
                                checked = 0
                                while checked < 2 and not monitor_stop.is_set():
                                    item = mon_cap.wait_for_frame(timeout_s=1.2, after_seq=seq)
                                    if item is None:
                                        break
                                    checked += 1
                                    seq, pkt = item
                                    if detect_highway_state(pkt.bgr, spec) == "no_life":
                                        consecutive_modal += 1
                                        if watch_no_life and consecutive_modal >= 2:
                                            no_life_abort.set()
                                            return
                                    else:
                                        consecutive_modal = 0
                                continue
                            item = mon_cap.wait_for_frame(timeout_s=0.25, after_seq=seq)
                            if item is not None:
                                seq, pkt = item
                                hw_state = detect_highway_state(pkt.bgr, spec)
                                if hw_state == "no_life":
                                    consecutive_modal += 1
                                    if watch_no_life and consecutive_modal >= 3:
                                        no_life_abort.set()
                                        return
                                else:
                                    consecutive_modal = 0
                                    if live_tracker is not None:
                                        adj = live_tracker.observe(
                                            pkt.bgr,
                                            pkt.capture_ts_ms,
                                            highway_state=hw_state,
                                        )
                                        if adj is not None:
                                            _live_log(
                                                "info",
                                                f"实时判定自适应调节：{adj.direction.upper()} {adj.delta_ms:+.1f}ms -> {adj.effective_offset_ms:.1f}ms",
                                            )
                                            if watch_ap_break:
                                                now_mono = time.monotonic()
                                                ap_adj_count += 1
                                                if first_ap_break_mono is None:
                                                    first_ap_break_mono = now_mono
                                                    _live_log(
                                                        "info",
                                                        "检测到局中判定偏移（本次 AP 已破），等待设备延迟收敛稳定后将自动暂停重试……",
                                                    )
                                                last_ap_adj_mono = now_mono
                            if watch_ap_break and first_ap_break_mono is not None and last_ap_adj_mono is not None:
                                now_mono = time.monotonic()
                                settled_multi = ap_adj_count >= 2 and (now_mono - last_ap_adj_mono) >= ap_settle_quiet_s
                                settled_single = (now_mono - first_ap_break_mono) >= ap_settle_min_single_s and (now_mono - last_ap_adj_mono) >= ap_settle_quiet_s
                                if settled_multi or settled_single or (now_mono - first_ap_break_mono) >= ap_settle_max_s:
                                    ap_break_abort.set()
                                    no_life_abort.set()
                                    return
                    finally:
                        mon_cap_snapshot["stats"] = mon_cap.stats() if hasattr(mon_cap, "stats") else {}
                        mon_cap_snapshot["error"] = mon_cap.last_error() if hasattr(mon_cap, "last_error") else ""
                        mon_cap.close()

                monitor_thread = threading.Thread(target=_watch_no_life, name="no-life-watch", daemon=True)
                monitor_thread.start()
            else:
                def _watch_pause_only() -> None:
                    while not monitor_stop.wait(timeout=0.20):
                        if is_task_paused():
                            user_pause_abort.set()
                            no_life_abort.set()
                            return

                monitor_thread = threading.Thread(target=_watch_pause_only, name="pause-watch", daemon=True)
                monitor_thread.start()

            # Shift the host schedule once. Keeping the visual origin independent also
            # allows a negative correction on a note at chart time zero.
            play_ctrl = get_controller(context)
            timings: list[PlaybackEventTiming] = []
            default_max_lateness = (130.0 if is_android_agent else 45.0) if (visual_sync and play_mode == PlayMode.STRICT_AP) else None
            playback_options = {
                "song_start_ms": None if song_start_ms is None else song_start_ms + working_offset_ms,
                "offset_ms": working_offset_ms if song_start_ms is None else 0.0,
                "humanization": humanization,
                "timing_callback": timings.append,
                "stop_event": attempt_stop,
                "max_lateness_ms": param.get("max_lateness_ms", default_max_lateness),
                "dynamic_offset_fn": live_tracker.get_offset_ms if live_tracker is not None else None,
            }

            pause_preview = usb_mode in ("lightweight", "ultra_lightweight")
            try:
                if pause_preview:
                    _set_live_view_paused(True)
                with _high_res_windows_timer():
                    if input_mode == InputMode.KEYBOARD:
                        mapping = _build_keyboard_mapping(param, game)
                        kb_player = KeyboardAutoPlayer(backend=MaaControllerKeyboardBackend(play_ctrl))
                        result = kb_player.play_chart(
                            chart=chart,
                            mapping=mapping,
                            require_distinct_flicks=play_mode == PlayMode.STRICT_AP,
                            **playback_options,
                        )
                    else:
                        fallback_backend = MaaControllerTouchBackend(
                            play_ctrl,
                            wait_ack=not is_android_agent,
                            max_in_flight=256 if is_android_agent else 24,
                        )
                        direct_backend = (
                            DirectSocketTouchBackend.try_connect(
                                fallback_backend,
                                config_dir=resolve_config_dir(),
                                width=geometry.screen_width,
                                height=geometry.screen_height,
                            )
                            if is_android_agent
                            else None
                        )
                        if direct_backend is not None:
                            _live_log("info", "已启用无障碍直连极速触控通道（TCP_NODELAY）。")
                        touch_player = RhythmAutoPlayer(
                            backend=direct_backend if direct_backend is not None else fallback_backend
                        )
                        touch_kwargs = dict(playback_options)
                        if precompiled_events is not None and geometry == precompiled_geom:
                            touch_kwargs["precompiled_events"] = precompiled_events
                        else:
                            touch_kwargs["min_slide_move_interval_ms"] = min_slide_interval_ms
                            touch_kwargs["tap_duration_ms"] = tap_duration_ms
                            touch_kwargs["hold_release_clear_ms"] = hold_release_clear_ms
                            touch_kwargs["enforce_two_finger_budget"] = enforce_two_finger_budget
                        result = touch_player.play_chart(
                            chart=chart,
                            geometry=geometry,
                            flick_profile=flick_profile,
                            **touch_kwargs,
                        )
            finally:
                if pause_preview:
                    _set_live_view_paused(False)
                monitor_stop.set()
                if monitor_thread is not None and monitor_thread.is_alive():
                    monitor_thread.join(timeout=2.0)

            live_delta_ms = live_tracker.get_offset_ms() if live_tracker is not None else 0.0
            if live_tracker is not None:
                details["live_timing_feedback"] = live_tracker.stats()
            if abs(live_delta_ms) >= 0.05:
                max_offset_ms = float(getattr(profile, "max_offset_ms", 250.0))
                working_offset_ms = max(
                    -max_offset_ms,
                    min(max_offset_ms, working_offset_ms + live_delta_ms),
                )
            details.update(
                retries_used=retries_used,
                dispatched_events=result.dispatched_events,
                effective_offset_ms=round(working_offset_ms, 2),
                max_post_lateness_ms=max((t.posted_ms - t.target_ms for t in timings if t.posted_ms is not None), default=None),
                max_ack_delay_ms=max((t.ack_ms - t.posted_ms for t in timings if t.ack_ms is not None and t.posted_ms is not None), default=None),
            )
            sync_info = details.get("sync")
            phase_spread_ms = float(sync_info["phase_spread_ms"]) if isinstance(sync_info, dict) and "phase_spread_ms" in sync_info else None

            def _emit_diagnostics(live_res: LiveResult | None = None, *, log_it: bool = True) -> None:
                diag = analyze_playback_diagnostics(
                    timings=timings,
                    playback_error=str(result.error or ""),
                    capture_stats=mon_cap_snapshot.get("stats"),
                    capture_error=str(mon_cap_snapshot.get("error", "")),
                    phase_spread_ms=phase_spread_ms,
                    live_feedback_stats=details.get("live_timing_feedback"),
                    result=live_res,
                    intentional_stop=bool(ap_break_abort.is_set() or no_life_abort.is_set() or user_pause_abort.is_set()),
                )
                details["diagnostics"] = asdict(diag)
                if log_it and (not stop.is_set()):
                    _live_log("warning" if diag.severity != "ok" else "info", diag.summary_line)

            if user_pause_abort.is_set() and not stop.is_set():
                _pause_live_for_retry(context, stop)
                _live_log("warning", "任务已暂停（游戏已进入暂停状态），等待点击「继续」……")
                if wait_while_paused(stop.is_set):
                    raise RuntimeError("任务已停止。")
                pending_recover = True
                _live_log("info", "任务已恢复继续，正在自动回到演出……")
                continue

            if ap_break_abort.is_set() and not stop.is_set() and retries_used < max_retries:
                _emit_diagnostics()
                saved_ms = _persist_live_offset_if_needed(profile, path, working_offset_ms, auto_calibrate_enabled)
                if saved_ms is not None:
                    working_offset_ms = saved_ms
                    details["updated_input_offset_ms"] = saved_ms
                    _live_log("info", f"设备 [{profile_id}] 稳定延迟已保存：{saved_ms:+.1f}ms")
                _pause_live_for_retry(context, stop)
                retries_used += 1
                pending_recover = True
                _live_log(
                    "warning",
                    f"设备延迟已收敛（{working_offset_ms:+.1f}ms），正在暂停重试冲刺 AP（{retries_used}/{max_retries}）……",
                )
                continue
            if (
                no_life_abort.is_set()
                or (not result.completed and bool(param.get("auto_retry_lateness", True)))
            ) and not stop.is_set() and retries_used < max_retries:
                _, _, mid_state = _capture_ocr_state(context)
                if mid_state.state in (
                    "no_life",
                    "retry_confirm",
                    "pause",
                    "quit_confirm",
                    "result",
                    "result_rewards",
                    "reward_summary",
                    "reward_get",
                    "song_select",
                    "team_confirm",
                ):
                    _emit_diagnostics()
                    if _persist_live_offset_if_needed(profile, path, working_offset_ms, auto_calibrate_enabled) is not None:
                        _live_log("info", f"设备 [{profile_id}] 延迟已保存：{profile.offset_ms:+.1f}ms")
                    retries_used += 1
                    pending_recover = True
                    _live_log("warning", f"演奏中途检测到 {mid_state.state}，正在自动重试（{retries_used}/{max_retries}）……")
                    continue
                if not result.completed and "late" in str(result.error or "").lower():
                    _emit_diagnostics()
                    if _persist_live_offset_if_needed(profile, path, working_offset_ms, auto_calibrate_enabled) is not None:
                        _live_log("info", f"设备 [{profile_id}] 延迟已保存：{profile.offset_ms:+.1f}ms")
                    _pause_live_for_retry(context, stop)
                    retries_used += 1
                    pending_recover = True
                    _live_log(
                        "warning",
                        f"演奏输入发生时序抖动（{result.error}），正在暂停自动重试（{retries_used}/{max_retries}）……",
                    )
                    continue
            if not result.completed:
                _emit_diagnostics()
                details.update(status="failed", reason="任务已停止，已释放触摸/按键。" if stop.is_set() else f"演奏输入中断：{result.error}")
                return False
            if not verify_result:
                _emit_diagnostics()
                details.update(status="input_completed")
                return True

            _live_log("info", "演奏输入完成，正在读取游戏结算……")
            verified = _wait_for_result(
                context, timeout_s=float(param.get("result_timeout_s", 55)), expected_combo=expected_combo, game=game
            )
            details["result"] = asdict(verified)
            _emit_diagnostics(verified)
            fs_text = (
                f"FAST {verified.fast_slow.fast} / SLOW {verified.fast_slow.slow}"
                if verified.fast_slow is not None
                else "FAST - / SLOW -"
            )
            if verified.state == "result":
                _live_log(
                    "info",
                    f"本局判定：Perfect {verified.perfect} / Great {verified.great} / Good {verified.good} / Bad {verified.bad} / Miss {verified.miss}（{fs_text}）。",
                )
            if not verified.verified:
                if verified.state in ("no_life", "pause", "retry_confirm"):
                    if can_retry and retries_used < max_retries:
                        if _persist_live_offset_if_needed(profile, path, working_offset_ms, auto_calibrate_enabled) is not None:
                            _live_log("info", f"设备 [{profile_id}] 延迟已保存：{profile.offset_ms:+.1f}ms")
                        retries_used += 1
                        pending_recover = True
                        _live_log("warning", f"曲末结算检测到 {verified.state}，正在自动重试（{retries_used}/{max_retries}）……")
                        continue
                    details.update(status="failed", reason="游戏显示 No Life（生命耗尽），本局未通过。请返回选曲或重试确认页。")
                else:
                    reason = "游戏判定总数与谱面不一致，请确认曲目和难度。" if verified.state == "result" else "未确认游戏结算画面，不能记为 AP。"
                    details.update(status="result_unknown", reason=reason)
                return False
            details.update(status="all_perfect" if verified.all_perfect else "not_all_perfect")
            delta_ms = 0.0
            stats = verified.fast_slow
            if auto_calibrate_enabled and (stats is not None or abs(working_offset_ms - profile.offset_ms) >= 0.05):
                before_offset = profile.offset_ms
                _persist_live_offset_if_needed(profile, path, working_offset_ms, True)
                skip_outlier_calib = (
                    stats is not None
                    and int(getattr(profile, "sample_count", 0)) >= 200
                    and (
                        (phase_spread_ms is not None and phase_spread_ms >= 13.0)
                        or (stats.fast + stats.slow) >= 120
                    )
                )
                if skip_outlier_calib:
                    spread_txt = f"{phase_spread_ms:.1f}ms" if phase_spread_ms is not None else "-"
                    _live_log(
                        "warning",
                        f"本局异常偏差过大（散布 {spread_txt}，FAST {stats.fast} / SLOW {stats.slow}），已跳过自动校准更新以免污染设备偏移。",
                    )
                    post_delta_ms = 0.0
                else:
                    post_delta_ms = (
                        _save_timing_calibration(profile, path, stats, prev_delta_ms=prev_calib_delta)
                        if stats is not None
                        else 0.0
                    )
                working_offset_ms = float(profile.offset_ms)
                delta_ms = profile.offset_ms - before_offset
                prev_calib_delta = post_delta_ms if abs(post_delta_ms) > 1e-6 else prev_calib_delta
                calib_history.append(
                    {
                        "attempt": retries_used + 1,
                        "fast": stats.fast if stats is not None else 0,
                        "slow": stats.slow if stats is not None else 0,
                        "live_delta_ms": round(live_delta_ms, 2),
                        "from_offset_ms": round(before_offset, 2),
                        "to_offset_ms": round(profile.offset_ms, 2),
                        "delta_ms": round(delta_ms, 2),
                    }
                )
                details["updated_input_offset_ms"] = profile.offset_ms
                details["calibration_history"] = calib_history
                if abs(delta_ms) >= 0.05:
                    _live_log(
                        "info",
                        f"已保存设备 [{profile_id}] 校准偏移：{before_offset:+.1f}ms -> {profile.offset_ms:+.1f}ms（FAST {stats.fast if stats else 0} / SLOW {stats.slow if stats else 0}，实调 {live_delta_ms:+.1f}ms）。",
                    )
            if calibration_only:
                if verified.all_perfect:
                    details["calibrated_offset_ms"] = profile.offset_ms
                    details["status"] = "all_perfect"
                    return True
                if not calibration_require_ap:
                    settle_thr = float(param.get("calibration_settle_threshold_ms", 3.0))
                    if (
                        abs(delta_ms) >= settle_thr
                        and can_retry
                        and retries_used < max_retries
                        and calib_verify_left > 0
                    ):
                        calib_verify_left -= 1
                        retries_used += 1
                        pending_recover = True
                        _live_log(
                            "info",
                            f"基准偏移刚调整 {delta_ms:+.1f}ms（当前 {profile.offset_ms:+.1f}ms），正在自动验证稳定性（{retries_used}/{max_retries}）……",
                        )
                        continue
                    details["calibrated_offset_ms"] = profile.offset_ms
                    details["status"] = "calibration_converged"
                    return True
                if can_retry and retries_used < max_retries:
                    retries_used += 1
                    pending_recover = True
                    _live_log(
                        "warning",
                        f"基准校准曲目尚未达到 All Perfect（当前延迟 {working_offset_ms:+.1f}ms），已保存更新偏移并自动重开冲刺 AP 验证（{retries_used}/{max_retries}）……",
                    )
                    continue
                details["calibrated_offset_ms"] = profile.offset_ms
                return False
            if (
                not verified.all_perfect
                and play_mode == PlayMode.STRICT_AP
                and can_retry
                and bool(param.get("auto_retry_not_ap", param.get("auto_calibrate_retry", True)))
                and retries_used < max_retries
            ):
                retries_used += 1
                pending_recover = True
                _live_log(
                    "warning",
                    f"本局未达到 All Perfect（当前设备延迟 {working_offset_ms:+.1f}ms），正在自动重试冲刺 AP（{retries_used}/{max_retries}）……",
                )
                continue
            return verified.all_perfect or play_mode != PlayMode.STRICT_AP

    @staticmethod
    def _visual_sync_song_start(
        controller: Any,
        chart: NormalizedChart,
        input_offset_ms: float,
        timeout_ms: float,
        should_stop: Callable[[], bool] | None = None,
        inactive_timeout_ms: float | None = None,
        *,
        precompiled: bool = False,
        require_opening_headroom: bool = False,
    ) -> ChartSync | None:
        capture = create_fast_capture(controller)
        diag: dict[str, Any] = {}
        try:
            if isinstance(capture, AndroidDexFastCapture):
                _live_log("info", "已启用 ADB 高速截图，正在等待开歌画面。")
            elif extract_adb_target(controller) is not None:
                _live_log("warning", "高速截图暂不可用，正在使用控制器截图；若对齐超时，请检查连接和截图速度。")
            sync = align_chart_opening(
                capture,
                chart,
                timeout_ms=timeout_ms,
                input_offset_ms=input_offset_ms,
                settle_opening=(chart.game == GameId.HOLODORI),
                should_stop=should_stop,
                min_headroom_ms=(
                    (28.0 if precompiled else 55.0)
                    if isinstance(capture, AndroidDexFastCapture)
                    else 24.0
                ),
                abort_states=("no_life",),
                inactive_timeout_ms=inactive_timeout_ms,
                require_opening_headroom=require_opening_headroom,
                diag_out=diag,
            )
            if sync is None and diag:
                _live_log("info", f"[SyncDiag] {json.dumps(diag, ensure_ascii=True)}")
            return sync
        finally:
            capture.close()


@register_custom_action("maarhythm_fast_slow_calibrate")
class FastSlowCalibratorAction(CustomAction):
    """Extracts FAST/SLOW judgment counts from result screen and updates offset profile."""

    def run(self, context: Any, argv: Any) -> bool:
        param = parse_json_param(getattr(argv, "custom_action_param", None))
        game, _ = resolve_game_and_locale(param)
        ctrl = getattr(getattr(context, "tasker", None), "controller", None)
        profile_id, seed_profile_id = _resolve_device_profile_id(param, game.value, ctrl)
        # Keep the text-only path for the isolated Android smoke test, while a
        # live Maa context must obtain OCR from a freshly captured result frame.
        if context is None and "ocr_texts" in param and isinstance(param["ocr_texts"], list):
            result = parse_live_result(str(line) for line in param["ocr_texts"])
        else:
            result = _wait_for_result(
                context, timeout_s=0, expected_combo=None,
                ocr_node=str(param.get("ocr_node", "OcrFullScreen")),
            )

        stats = result.fast_slow
        if stats is None:
            return False

        profile, path = _load_device_calibration_profile(param, game, profile_id, seed_profile_id)
        _save_timing_calibration(profile, path, stats)
        return True


def _load_verified_ap_chart_keys(game: GameId) -> set[tuple[str, str]]:
    """Load verified All-Perfect (song_id, difficulty) keys from bundled game data."""
    if game != GameId.HOLODORI:
        return set()
    data_dir = resolve_holodori_data_dir()
    if data_dir is None:
        return set()
    verified_path = data_dir / "holodori_verified_ap.json"
    if not verified_path.is_file():
        return set()
    try:
        payload = json.loads(verified_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    keys: set[tuple[str, str]] = set()
    for item in payload.get("verified_charts", ()):
        if isinstance(item, dict) and item.get("song_id") and item.get("difficulty"):
            keys.add((str(item["song_id"]).strip(), str(item["difficulty"]).strip().lower()))
    return keys


def _parse_int_setting(value: Any, default: int) -> int:
    text = str(value or "").strip()
    if not text:
        return default
    return int(text)


def _resolve_batch_difficulties(param: dict[str, Any]) -> tuple[str, ...]:
    raw = param.get("batch_difficulties")
    picked: list[str] = []
    if isinstance(raw, (list, tuple)):
        picked.extend(str(item).strip().lower() for item in raw if str(item).strip())
    elif isinstance(raw, str) and raw.strip():
        picked.extend(part.strip().lower() for part in re.split(r"[,，;；\s]+", raw.strip()) if part.strip())
    for diff in ("easy", "normal", "hard", "expert", "special", "master"):
        if bool(param.get(f"batch_diff_{diff}", False)) and diff not in picked:
            picked.append(diff)
    if not picked:
        return ("expert",)
    valid = [d for d in DIFFICULTIES if d in set(picked)]
    if not valid:
        raise ValueError(f"未识别的难度筛选：{picked}")
    return tuple(valid)


def _resolve_batch_queue(
    param: dict[str, Any],
    game: GameId,
    catalog: SongCatalog,
) -> list[ChartChoice]:
    """Filter, validate, and order the batch target charts by user selection & difficulty/level range."""
    if not catalog.choices:
        raise ValueError("当前游戏本地没有已安装谱面，无法启动批量推 AP。")

    pool = str(param.get("batch_pool", "catalog") or "catalog").strip().lower()
    if pool not in ("catalog", "verified", "custom"):
        raise ValueError(f"不支持的选曲范围：{pool}")

    difficulties = _resolve_batch_difficulties(param)
    min_level = _parse_int_setting(param.get("batch_min_level"), 1)
    max_level = _parse_int_setting(param.get("batch_max_level"), 99)
    if min_level > max_level:
        raise ValueError(f"难度等级区间无效：最低 Lv.{min_level} 大于最高 Lv.{max_level}。")

    max_songs_val = _parse_int_setting(param.get("batch_max_songs"), 0)
    raw_song_ids = param.get("batch_song_ids", "")
    if isinstance(raw_song_ids, (list, tuple)):
        tokens = [str(tok).strip() for tok in raw_song_ids if str(tok).strip()]
    else:
        tokens = [
            tok.strip()
            for tok in re.split(r"[,，;；\r\n]+", str(raw_song_ids or ""))
            if tok.strip()
        ]

    if pool == "custom" and not tokens:
        raise ValueError("已选「仅打勾选/手填曲目」模式，请点击「多选 / 指定曲目」按钮勾选至少一首曲目。")

    verified_keys = _load_verified_ap_chart_keys(game) if pool == "verified" else set()
    if pool == "verified" and not verified_keys:
        raise ValueError("当前游戏暂未配置实机已验证 AP 谱面池，请改选「全曲库按难度/区间筛选」。")

    def _level_num(choice: ChartChoice) -> int:
        digits = re.search(r"\d+", str(choice.level or ""))
        return int(digits.group(0)) if digits else 0

    def _matches_filter(choice: ChartChoice, *, enforce_diff: bool = True, enforce_level: bool = True) -> bool:
        if choice.song_id.casefold() == "demo_song":
            return False
        if enforce_diff and choice.difficulty not in difficulties:
            return False
        if pool == "verified" and (choice.song_id, choice.difficulty) not in verified_keys:
            return False
        if enforce_level:
            lv = _level_num(choice)
            if lv > 0 and not (min_level <= lv <= max_level):
                return False
        return True

    queue: list[ChartChoice] = []
    seen_pairs: set[tuple[str, str]] = set()
    diff_rank = {d: idx for idx, d in enumerate(DIFFICULTIES)}

    def _append_choice(choice: ChartChoice) -> None:
        key = (choice.song_id, choice.difficulty)
        if key not in seen_pairs:
            seen_pairs.add(key)
            queue.append(choice)

    if tokens:
        for tok in tokens:
            explicit_diff: str | None = None
            song_query = tok
            if ":" in tok:
                head, tail = tok.rsplit(":", 1)
                if tail.strip().lower() in diff_rank:
                    song_query = head.strip()
                    explicit_diff = tail.strip().lower()
            resolved_id = catalog.resolve_song_token(song_query)
            if resolved_id is None:
                raise ValueError(f"未能从本地曲库识别多选曲目「{tok}」，请使用列表弹窗选择或填写正确曲目 ID（如 m0303）。")
            song_choices = [c for c in catalog.choices if c.song_id == resolved_id]
            song_choices.sort(key=lambda c: (-_level_num(c), -diff_rank.get(c.difficulty, 0)))
            if explicit_diff is not None:
                matched = [c for c in song_choices if c.difficulty == explicit_diff]
                if not matched:
                    raise ValueError(f"曲目 {resolved_id} 本地缺少 {explicit_diff.upper()} 谱面。")
                for item in matched:
                    _append_choice(item)
            else:
                for item in song_choices:
                    if _matches_filter(item, enforce_diff=True, enforce_level=(pool != "custom")):
                        _append_choice(item)
        # Always descend from highest difficulty/level to lowest so scroll_select works top-to-bottom cleanly.
        queue.sort(key=lambda c: (-_level_num(c), -diff_rank.get(c.difficulty, 0), c.song_id))
    else:
        filtered = [c for c in catalog.choices if _matches_filter(c)]
        filtered.sort(key=lambda c: (-_level_num(c), -diff_rank.get(c.difficulty, 0), c.song_id))
        for item in filtered:
            _append_choice(item)

    if not queue:
        raise ValueError("当前难度、定级区间或已选曲目条件下未匹配到任何可用谱面，请检查筛选条件。")

    if max_songs_val > 0:
        queue = queue[:max_songs_val]
    return queue


def _return_to_song_select(
    context: Any,
    stop: _TaskStop,
    *,
    expected_first_song: str = "",
    expected_first_diff: str = "",
    catalog: SongCatalog | None = None,
    timeout_s: float = 45.0,
) -> str:
    """Navigate cleanly from Result / Rewards / Team Confirm / Live Portal back to song_select."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if wait_while_paused(stop.is_set) or stop.is_set():
            raise RuntimeError("任务已停止。")
        frame = grab_controller_frame(get_controller(context))
        if frame is None:
            time.sleep(0.20)
            continue
        entries = extract_ocr_entries(context, frame, "OcrFullScreen")
        parsed = parse_live_result(entries)
        shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
        h, w = int(shape[0]), int(shape[1])

        if parsed.state == "song_select":
            return "song_select"
        if parsed.state == "team_confirm":
            if expected_first_song and catalog is not None:
                rec_song, _ = catalog.recognize_song_with_frame(entries, frame, screen_state="team_confirm")
                rec_diff = recognize_difficulty(entries, frame_bgr=frame, screen_state="team_confirm")
                if rec_song == expected_first_song and (not expected_first_diff or rec_diff == expected_first_diff):
                    return "team_confirm_ready"
            back_xy = find_modal_button(
                entries, ("返回", "BACK", "戻る"), frame_shape=(h, w), min_y_frac=0.0, max_y_frac=0.22
            ) or project_aspect_point("left", 70.0, 48.0, w, h)
            _click_context_point(context, *back_xy)
            time.sleep(0.55)
            continue

        if parsed.state == "quit_confirm":
            confirm_xy = find_modal_button(
                entries, ("放弃", "确定", "确认", "退出", "OK", "QUIT", "リタイア"), frame_shape=(h, w), min_y_frac=0.45
            )
            if confirm_xy is not None:
                _click_context_point(context, *confirm_xy)
                time.sleep(0.55)
                continue
        if parsed.state in ("no_life", "pause", "retry_confirm"):
            quit_xy = find_modal_button(entries, ("放弃", "退出", "QUIT", "リタイア"), frame_shape=(h, w))
            if quit_xy is not None:
                _click_context_point(context, *quit_xy)
                time.sleep(0.50)
                continue

        acted, _ = _dismiss_or_retry_modal(
            context, frame, entries, parsed, allow_retry=False, allow_settings_confirm=False, fast_cap=None
        )
        if acted:
            time.sleep(0.35)
            continue
        if parsed.state == "live_portal":
            solo_xy = find_modal_button(entries, ("个人演出", "SOLO", "ソロライブ"), frame_shape=(h, w))
            if solo_xy is not None:
                _click_context_point(context, *solo_xy)
                time.sleep(0.70)
                continue
        if parsed.state in ("result", "result_rewards"):
            next_xy = _find_next_button(entries, (h, w))
            _click_context_point(context, *next_xy)
            time.sleep(0.55)
            continue
        time.sleep(0.28)
    raise RuntimeError("未能在时限内回到选曲界面（song_select）。请确认游戏停留在选曲或结算界面。")


def _dismiss_song_locked_modal_if_any(
    context: Any, frame: Any, entries: list[OcrEntry], fast_cap: _UiFastCapture | None = None
) -> bool:
    shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
    h, w = int(shape[0]), int(shape[1])
    joined = " ".join(str(t) for t, _ in entries)
    if any(tok in joined for tok in ("解锁", "商店", "购买", "Unlock", "UNLOCK", "Shop", "購入", "解放")):
        close_xy = find_modal_button(
            entries, ("关闭", "取消", "算了", "返回", "CLOSE", "CANCEL", "閉じる", "キャンセル"), frame_shape=(h, w)
        )
        if close_xy is not None:
            _click_context_point(context, *close_xy)
            if fast_cap is not None:
                fast_cap.mark_action()
            time.sleep(0.35)
            return True
    return False


def _locate_holodori_lv_slider(frame: Any, w: int, h: int) -> tuple[int, int, int]:
    """Detect (left_knob_x, right_knob_x, track_y) in Holodori's Filter drawer from cyan track pixels."""
    fallback_left, fallback_y = project_aspect_point("right", 406.0, 187.0, w, h)
    fallback_right, _ = project_aspect_point("right", 153.0, 187.0, w, h)
    if not isinstance(frame, np.ndarray) or frame.ndim < 3 or h <= 0 or w <= 0:
        return fallback_left, fallback_right, fallback_y
    x0, y0 = int(round(0.68 * w)), int(round(0.16 * h))
    # Cap at 0.935*w so the vertical scrollbar along the right drawer edge (~0.97*w) is excluded.
    x1, y1 = int(round(0.935 * w)), int(round(0.36 * h))
    roi = frame[y0:y1, x0:x1]
    if roi.size == 0:
        return fallback_left, fallback_right, fallback_y
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    cyan = (b >= 195) & (g >= 160) & (r <= 130)
    ys, xs = np.where(cyan)
    if xs.size < 25:
        return fallback_left, fallback_right, fallback_y
    bar_x0 = x0 + int(xs.min())
    bar_x1 = x0 + int(xs.max())
    if bar_x1 - bar_x0 < max(20, int(0.06 * w)):
        return fallback_left, fallback_right, fallback_y
    bar_y = y0 + int(round(float(np.median(ys))))
    knob_pad = int(round(0.011 * w))
    return max(0, bar_x0 - knob_pad), min(w - 1, bar_x1 + knob_pad), bar_y


def _is_filter_drawer_open(entries: list[OcrEntry]) -> bool:
    joined = " ".join(str(t) for t, _ in entries)
    return ("筛选" in joined or "Filter" in joined or "フィルター" in joined) and (
        "重置" in joined or "乐曲Lv" in joined or "未达成" in joined or "Reset" in joined
    )


def _is_all_category_label(text: str) -> bool:
    clean = str(text or "").strip()
    if any(tok in clean for tok in ("全部", "ALL", "All", "すべて")):
        return True
    # Holodori's rotating circle arrow frequently overlaps the 2nd char of "全部" (e.g. OCR -> "全音 147"/"全 147").
    alpha = re.sub(r"[\d\s🎵♪・/|]+", "", clean)
    return 1 <= len(alpha) <= 3 and alpha.startswith("全") and not any(bad in alpha for bad in ("全连", "全完美"))


_NON_ALL_WHEEL_TOKENS = (
    "原创",
    "翻唱",
    "喜爱",
    "课题",
    "收藏",
    "活动",
    "ORIGINAL",
    "COVER",
    "FAVORITE",
    "ASSIGNMENT",
    "オリジナル",
    "カバー",
    "お気に入り",
    "課題曲",
)


def _ensure_song_select_all_category(
    context: Any,
    stop: _TaskStop,
    fast_cap: _UiFastCapture | None = None,
) -> bool:
    """Ensure the bottom-left category wheel on Holodori song_select is switched to '全部' (All songs)."""
    clicked = False
    settling_reads = 0
    for _ in range(10):
        if wait_while_paused(stop.is_set) or stop.is_set():
            raise RuntimeError("任务已停止。")
        # Always pull a direct post_screencap frame so post-spin OCR never sees stale buffered fast-capture frames.
        frame = grab_controller_frame(get_controller(context))
        if frame is None:
            return False
        shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
        h, w = int(shape[0]), int(shape[1])
        entries = extract_ocr_entries(context, frame, "OcrFullScreen")
        if _is_filter_drawer_open(entries):
            close_xy = project_aspect_point("right", 59.0, 55.0, w, h)
            _click_context_point(context, *close_xy)
            if fast_cap is not None:
                fast_cap.mark_action()
            time.sleep(0.55)
            continue
        if parse_live_result(entries).state != "song_select":
            return False
        bottom_left = [
            str(text or "")
            for text, box in entries
            if box is not None
            and 0.02 * w <= (box[0] + box[2] / 2.0) <= 0.24 * w
            and 0.70 * h <= (box[1] + box[3] / 2.0) <= 0.99 * h
        ]
        if any(_is_all_category_label(txt) for txt in bottom_left):
            if clicked:
                _live_log("info", "已将选歌左下角切换为「全部」曲库。")
            return True
        joined_bl = " ".join(bottom_left).upper()
        if not any(tok in joined_bl for tok in _NON_ALL_WHEEL_TOKENS) and settling_reads < 1:
            # Wait once before clicking if wheel text wasn't read yet (e.g. fade-in right after result_rewards).
            settling_reads += 1
            time.sleep(0.42)
            continue
        wheel_xy = project_aspect_point("left", 180.0, 616.0, w, h)
        _click_context_point(context, *wheel_xy)
        clicked = True
        if fast_cap is not None:
            fast_cap.mark_action()
        time.sleep(0.68)
    return False


def _apply_holodori_song_filter(
    context: Any,
    stop: _TaskStop,
    *,
    min_level: int,
    max_level: int,
    target_difficulty: str = "",
) -> bool:
    """Open Holodori song_select Filter drawer, narrow Lv range [min_level..max_level], and close."""
    lv_lo = max(1, min(30, int(min_level)))
    lv_hi = max(lv_lo, min(30, int(max_level)))
    if lv_lo <= 1 and lv_hi >= 30:
        return False

    _ensure_song_select_all_category(context, stop)
    frame = grab_controller_frame(get_controller(context))
    if frame is None:
        return False
    shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
    h, w = int(shape[0]), int(shape[1])
    entries = extract_ocr_entries(context, frame, "OcrFullScreen")
    if parse_live_result(entries).state != "song_select":
        return False

    # Match the difficulty tab first so the in-game Lv filter matches our target difficulty scale.
    if target_difficulty:
        diff_xy = find_modal_button(
            entries, (target_difficulty.upper(),), frame_shape=(h, w), min_y_frac=0.50
        ) or song_select_difficulty_point((h, w), target_difficulty, entries)
        _click_context_point(context, *diff_xy)
        time.sleep(0.28)

    filter_xy = project_aspect_point("right", 365.0, 68.0, w, h)
    _click_context_point(context, *filter_xy)

    opened = False
    f_frame = frame
    f_entries = entries
    for _ in range(5):
        time.sleep(0.32)
        if wait_while_paused(stop.is_set) or stop.is_set():
            raise RuntimeError("任务已停止。")
        grabbed = grab_controller_frame(get_controller(context))
        if grabbed is None:
            continue
        f_frame = grabbed
        f_entries = extract_ocr_entries(context, f_frame, "OcrFullScreen")
        if _is_filter_drawer_open(f_entries):
            opened = True
            break
    if not opened:
        return False

    fh, fw = f_frame.shape[:2] if hasattr(f_frame, "shape") else (h, w)
    reset_xy = find_modal_button(
        f_entries, ("重置", "RESET", "リセット"), frame_shape=(fh, fw), min_y_frac=0.70
    ) or project_aspect_point("right", 406.0, 592.0, fw, fh)
    _click_context_point(context, *reset_xy)
    time.sleep(0.35)
    grabbed = grab_controller_frame(get_controller(context))
    if grabbed is not None:
        f_frame = grabbed

    knob_lo_x, knob_hi_x, track_y = _locate_holodori_lv_slider(f_frame, fw, fh)
    span = max(20, knob_hi_x - knob_lo_x)
    # Move high knob first when < 30 so left knob stays at Lv.1 and short drags (>= 26px) overcome Android touch slop.
    if lv_hi < 30:
        dst_hi = int(round(knob_lo_x + span * ((lv_hi - 1) / 29.0)))
        if abs(knob_hi_x - dst_hi) < 26:
            pre_hi = max(knob_lo_x + 24, knob_hi_x - max(72, int(round(0.06 * fw))))
            _swipe_context(context, knob_hi_x, track_y, pre_hi, track_y, duration_ms=360, hold_end_s=0.12)
            time.sleep(0.20)
            _swipe_context(context, pre_hi, track_y, dst_hi, track_y, duration_ms=320, hold_end_s=0.14)
        else:
            _swipe_context(context, knob_hi_x, track_y, dst_hi, track_y, duration_ms=420, hold_end_s=0.14)
        time.sleep(0.25)
    if lv_lo > 1:
        dst_lo = int(round(knob_lo_x + span * ((lv_lo - 1) / 29.0)))
        _swipe_context(context, knob_lo_x, track_y, dst_lo, track_y, duration_ms=420, hold_end_s=0.14)
        time.sleep(0.25)

    # Verify OCR Lv numbers didn't overshoot past requested bounds (never hide target songs).
    verify_frame = grab_controller_frame(get_controller(context))
    if verify_frame is not None:
        v_entries = extract_ocr_entries(context, verify_frame, "OcrFullScreen")
        lv_nums: list[tuple[float, int]] = []
        for text, box in v_entries:
            if box is None:
                continue
            cy = box[1] + box[3] / 2.0
            cx = box[0] + box[2] / 2.0
            if 0.62 * fw <= cx <= 0.99 * fw and 0.14 * fh <= cy <= 0.40 * fh:
                for tok in re.findall(r"\d{1,2}", str(text or "")):
                    val = int(tok)
                    if 1 <= val <= 30:
                        lv_nums.append((cx, val))
        if lv_nums:
            lv_nums.sort(key=lambda item: item[0])
            actual_lo, actual_hi = lv_nums[0][1], lv_nums[-1][1]
            # Right knob stays untouched at 30 when lv_hi == 30, so only verify lower bound then.
            too_narrow = actual_lo > lv_lo or (lv_hi < 30 and actual_hi < lv_hi)
            if too_narrow:
                _live_log("warning", f"游戏内筛选滑块读取为 Lv.{actual_lo}-{actual_hi}（窄于目标 {lv_lo}-{lv_hi}），自动重置以防漏曲。")
                _click_context_point(context, *reset_xy)
                time.sleep(0.25)
        elif lv_hi < 30:
            _live_log("warning", f"游戏内筛选滑块数值未能确认（目标 Lv.{lv_lo}-{lv_hi}），自动重置以防误筛漏曲。")
            _click_context_point(context, *reset_xy)
            time.sleep(0.25)

    close_xy = project_aspect_point("right", 59.0, 55.0, fw, fh)
    for _ in range(3):
        _click_context_point(context, *close_xy)
        time.sleep(0.55)
        check_frame = grab_controller_frame(get_controller(context))
        if check_frame is None:
            break
        check_entries = extract_ocr_entries(context, check_frame, "OcrFullScreen")
        if not _is_filter_drawer_open(check_entries) or parse_live_result(check_entries).state == "song_select":
            break
    _live_log("info", f"已通过游戏「筛选」锁定乐曲 Lv.{lv_lo}–{lv_hi}，开始精确点选目标曲目……")
    return True


def _select_song_and_enter_live(
    context: Any,
    stop: _TaskStop,
    *,
    song_id: str,
    difficulty: str,
    catalog: SongCatalog,
    ensure_all_category: bool = True,
    max_swipes_down: int = 90,
    max_swipes_up: int = 60,
) -> str:
    """Locate a song in Holodori song_select, switch difficulty, and click Decide to enter team_confirm."""
    def _grab_song_select() -> tuple[Any, list[OcrEntry], LiveResult, tuple[int, int]]:
        frame = grab_controller_frame(get_controller(context))
        if frame is None:
            raise RuntimeError("选曲阶段未能获取游戏画面。")
        entries = extract_ocr_entries(context, frame, "OcrFullScreen")
        parsed = parse_live_result(entries)
        shape = frame.shape[:2] if hasattr(frame, "shape") else (720, 1600)
        return frame, entries, parsed, (int(shape[0]), int(shape[1]))

    def _is_highlighted(frame: Any, entries: list[OcrEntry], parsed: LiveResult) -> bool:
        try:
            rec_id, rec_src = catalog.recognize_song_with_frame(entries, frame, screen_state=parsed.state)
        except ValueError:
            # Trust explicit highlighted-card OCR when a rank badge overlay confuses jacket matching.
            return parsed.state == "song_select" and catalog._is_song_select_highlight(entries, song_id, shape)
        if rec_id != song_id:
            if parsed.state == "song_select" and rec_id is None:
                row_pt = catalog.locate_song_list_row(entries, song_id, frame_shape=shape)
                return row_pt is not None and (0.35 * shape[0] <= row_pt[1] <= 0.67 * shape[0])
            return False
        if rec_src == "ocr" and parsed.state == "song_select":
            row_pt = catalog.locate_song_list_row(entries, song_id, frame_shape=shape)
            if row_pt is not None and not (0.35 * shape[0] <= row_pt[1] <= 0.67 * shape[0]):
                return False
        return True

    def _focus_visible_song_row(initial_pt: tuple[int, int]) -> bool:
        nonlocal frame, entries, parsed, shape
        pt = initial_pt
        for click_try in range(2):
            _click_context_point(context, *pt)
            for _ in range(4):
                time.sleep(0.35)
                frame, entries, parsed, shape = _grab_song_select()
                if parsed.state != "song_select":
                    return False
                if _is_highlighted(frame, entries, parsed):
                    return True
            if click_try == 0:
                next_pt = catalog.locate_song_list_row(entries, song_id, frame_shape=shape)
                if next_pt is None:
                    break
                pt = next_pt
        return False

    frame, entries, parsed, shape = _grab_song_select()
    if _is_filter_drawer_open(entries):
        _click_context_point(context, *project_aspect_point("right", 59.0, 55.0, shape[1], shape[0]))
        time.sleep(0.55)
        frame, entries, parsed, shape = _grab_song_select()
    if parsed.state == "live_portal":
        solo_xy = find_modal_button(entries, ("个人演出", "SOLO", "ソロライブ"), frame_shape=shape)
        if solo_xy is not None:
            _click_context_point(context, *solo_xy)
            time.sleep(1.2)
            frame, entries, parsed, shape = _grab_song_select()
    if ensure_all_category and parsed.state == "song_select":
        _ensure_song_select_all_category(context, stop)
        frame, entries, parsed, shape = _grab_song_select()
    if parsed.state != "song_select":
        for _ in range(3):
            if _is_filter_drawer_open(entries):
                _click_context_point(context, *project_aspect_point("right", 59.0, 55.0, shape[1], shape[0]))
            time.sleep(0.55)
            frame, entries, parsed, shape = _grab_song_select()
            if parsed.state == "song_select":
                break
        if parsed.state != "song_select":
            _return_to_song_select(context, stop, timeout_s=10.0)
            frame, entries, parsed, shape = _grab_song_select()
    if parsed.state != "song_select":
        return "locked_or_missing"
    found_highlighted = _is_highlighted(frame, entries, parsed)

    if not found_highlighted:
        row_pt = catalog.locate_song_list_row(entries, song_id, frame_shape=shape)
        if row_pt is not None:
            found_highlighted = _focus_visible_song_row(row_pt)

    if not found_highlighted and parsed.state == "song_select":
        # First walk cleanly up to the top of the filtered list (checking along the way), then sweep down.
        prev_ids: tuple[str, ...] = tuple(sid for sid, _ in catalog.visible_song_list_rows(entries, shape))
        unchanged_up = 0
        for _ in range(max_swipes_up):
            if wait_while_paused(stop.is_set) or stop.is_set():
                raise RuntimeError("任务已停止。")
            h, w = shape
            swipe_x = int(round(0.28 * w))
            _swipe_context(context, swipe_x, int(round(0.36 * h)), swipe_x, int(round(0.62 * h)), duration_ms=340, hold_end_s=0.14)
            time.sleep(0.28)
            frame, entries, parsed, shape = _grab_song_select()
            if parsed.state != "song_select":
                break
            if _is_highlighted(frame, entries, parsed):
                found_highlighted = True
                break
            row_pt = catalog.locate_song_list_row(entries, song_id, frame_shape=shape)
            if row_pt is not None and _focus_visible_song_row(row_pt):
                found_highlighted = True
                break
            cur_ids = tuple(sid for sid, _ in catalog.visible_song_list_rows(entries, shape))
            if cur_ids == prev_ids:
                unchanged_up += 1
                if unchanged_up >= 2:
                    break
            else:
                unchanged_up = 0
            prev_ids = cur_ids

        if not found_highlighted and parsed.state == "song_select":
            unchanged_streak = 0
            prev_ids = tuple(sid for sid, _ in catalog.visible_song_list_rows(entries, shape))
            for _ in range(max_swipes_down):
                if wait_while_paused(stop.is_set) or stop.is_set():
                    raise RuntimeError("任务已停止。")
                h, w = shape
                swipe_x = int(round(0.28 * w))
                # Short controlled drag (~12% height, slow + stationary hold) moves ~1 row without carousel overshoot.
                y_hi = int(round(0.54 * h))
                y_lo = int(round(0.42 * h))
                _swipe_context(context, swipe_x, y_hi, swipe_x, y_lo, duration_ms=420, hold_end_s=0.18)
                time.sleep(0.30)
                frame, entries, parsed, shape = _grab_song_select()
                if parsed.state != "song_select":
                    break
                if _is_highlighted(frame, entries, parsed):
                    found_highlighted = True
                    break
                row_pt = catalog.locate_song_list_row(entries, song_id, frame_shape=shape)
                if row_pt is not None and _focus_visible_song_row(row_pt):
                    found_highlighted = True
                    break
                cur_ids = tuple(sid for sid, _ in catalog.visible_song_list_rows(entries, shape))
                if cur_ids == prev_ids:
                    unchanged_streak += 1
                    if unchanged_streak >= 2:
                        break
                else:
                    unchanged_streak = 0
                prev_ids = cur_ids

    if not found_highlighted:
        return "locked_or_missing"

    # Switch difficulty pill and verify highlighted slot before confirming Decide.
    for _ in range(3):
        if wait_while_paused(stop.is_set) or stop.is_set():
            raise RuntimeError("任务已停止。")
        cur_diff = recognize_difficulty(entries, frame_bgr=frame, screen_state=parsed.state)
        if cur_diff == difficulty:
            break
        diff_xy = find_modal_button(entries, (difficulty.upper(),), frame_shape=shape, min_y_frac=0.50) or song_select_difficulty_point(
            shape, difficulty, entries
        )
        _click_context_point(context, *diff_xy)
        time.sleep(0.38)
        frame, entries, parsed, shape = _grab_song_select()

    cur_diff = recognize_difficulty(entries, frame_bgr=frame, screen_state=parsed.state)
    if cur_diff is not None and cur_diff != difficulty:
        return "locked_or_missing"

    for _ in range(2):
        decide_xy = find_modal_button(entries, ("决定", "決定", "DECIDE"), frame_shape=shape) or project_aspect_point(
            "right", 265.0, 652.0, shape[1], shape[0]
        )
        _click_context_point(context, *decide_xy)
        deadline = time.monotonic() + 2.2
        while time.monotonic() < deadline:
            time.sleep(0.32)
            frame, entries, parsed, shape = _grab_song_select()
            if parsed.state in ("team_confirm", "settings", "download_confirm", "loading", "live"):
                return "started"
            if _dismiss_song_locked_modal_if_any(context, frame, entries):
                return "locked_or_missing"
    return "locked_or_missing"


@register_custom_action("maarhythm_rhythm_batch_ap")
class BatchAutoLiveAction(CustomAction):
    """Play a multi-selected / difficulty-filtered queue of charts sequentially until All Perfect."""

    def run(self, context: Any, argv: Any) -> bool:
        details: dict[str, Any] = {}
        try:
            return self._run(context, _live_params(context, argv), details)
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            import traceback

            traceback.print_exc(file=sys.stderr)
            details.update(status="failed", reason=str(exc))
            _live_log("error", str(exc))
            return False

    def _run(self, context: Any, param: dict[str, Any], details: dict[str, Any]) -> bool:
        game, _ = resolve_game_and_locale(param)
        charts_dir = Path(param["charts_dir"]) if param.get("charts_dir") else None
        repo = ChartRepository(root_dir=charts_dir)
        if bool(param.get("auto_sync_before_batch", False)):
            try:
                sync_rep = sync_charts_online(
                    game,
                    repo,
                    source_url=str(param.get("sync_source_url", "") or ""),
                    overwrite=False,
                    full_scan=False,
                    log_cb=_live_log,
                )
                details["pre_batch_sync"] = sync_rep.to_dict()
                _live_log(
                    "info",
                    f"开打前自动同步完成：新增 {sync_rep.imported}，跳过已有 {sync_rep.skipped_existing}。",
                )
            except Exception as exc:
                _live_log("warning", f"开打前自动在线同步未成功，继续使用本地已有曲库：{exc}")
        catalog = SongCatalog.load(repo, game)
        queue = _resolve_batch_queue(param, game, catalog)
        skip_locked = bool(param.get("batch_skip_locked", True))
        play_mode = str(param.get("play_mode", PlayMode.STRICT_AP.value))
        stop = _TaskStop(context)

        preview_titles = " / ".join(f"{c.difficulty.upper()} {c.level} {c.title}" for c in queue[:5])
        suffix = f" 等共 {len(queue)} 张谱面" if len(queue) > 5 else f"（共 {len(queue)} 张谱面）"
        _live_log("info", f"批量连续推 AP 队列已就绪：{preview_titles}{suffix}。")

        ap_done: list[str] = []
        skipped_locked: list[str] = []
        unable_to_ap: list[dict[str, Any]] = []
        failed_songs: list[str] = []
        single_player = RhythmAutoPlayAction()

        skip_failed_ap = bool(param.get("batch_skip_failed_ap", False))
        per_song_max_retries = (
            max(0, int(param.get("batch_max_retries_per_song", 2 if skip_failed_ap else 5)))
        )

        q_levels = []
        for qc in queue:
            m_lv = re.search(r"\d+", str(qc.level or ""))
            if m_lv:
                q_levels.append(int(m_lv.group(0)))
        fallback_min_lv = min(q_levels) if q_levels else _parse_int_setting(param.get("batch_min_level"), 1)
        fallback_max_lv = max(q_levels) if q_levels else _parse_int_setting(param.get("batch_max_level"), 30)

        manual_offset_consumed = False
        for idx, choice in enumerate(queue):
            if wait_while_paused(stop.is_set) or stop.is_set():
                raise RuntimeError("任务已停止。")
            live_rt = load_runtime_overrides()
            if "batch_skip_failed_ap" in live_rt:
                skip_failed_ap = bool(live_rt["batch_skip_failed_ap"])
                per_song_max_retries = max(
                    0, int(param.get("batch_max_retries_per_song", 2 if skip_failed_ap else 5))
                )

            label = f"[{idx + 1}/{len(queue)}] {choice.difficulty.upper()} {choice.level} · {choice.title} ({choice.song_id})"
            _live_log("info", f"准备推进下一首：{label}……")

            nav_state = _return_to_song_select(
                context,
                stop,
                expected_first_song=choice.song_id if idx == 0 else "",
                expected_first_diff=choice.difficulty if idx == 0 else "",
                catalog=catalog,
            )
            if nav_state != "team_confirm_ready":
                filter_applied = False
                # Re-apply bottom-left "全部" and narrow Lv filter around this song before resetting scroll to top.
                if game == GameId.HOLODORI and nav_state == "song_select":
                    m_cur = re.search(r"\d+", str(choice.level or ""))
                    if m_cur:
                        cur_lv = max(1, min(30, int(m_cur.group(0))))
                        # Keep right knob at 30 when targeting Lv.29 to avoid Android touch-slop pulling 30->28.
                        song_lo, song_hi = cur_lv, (30 if cur_lv >= 29 else cur_lv)
                    else:
                        song_lo, song_hi = fallback_min_lv, fallback_max_lv
                    filter_applied = _apply_holodori_song_filter(
                        context,
                        stop,
                        min_level=song_lo,
                        max_level=song_hi,
                        target_difficulty=choice.difficulty,
                    )
                select_res = _select_song_and_enter_live(
                    context,
                    stop,
                    song_id=choice.song_id,
                    difficulty=choice.difficulty,
                    catalog=catalog,
                    ensure_all_category=not filter_applied,
                )
                if select_res != "started":
                    msg = f"{label} 在选歌列表中未找到或尚未解锁"
                    if skip_locked:
                        skipped_locked.append(label)
                        _live_log("warning", f"{msg}，已自动跳过继续下一首。")
                        continue
                    raise ValueError(f"{msg}，已按设置停止批量任务。")

            song_param = dict(param)
            song_param["song_id"] = choice.song_id
            song_param["difficulty"] = choice.difficulty
            song_param["selected_song_id"] = ""
            song_param["selected_difficulty"] = ""
            song_param["play_mode"] = play_mode
            song_param["auto_confirm_start"] = True
            song_param["verify_result"] = True
            song_param["calibration_only"] = False
            song_param["max_retries"] = per_song_max_retries
            song_param["max_no_life_retries"] = per_song_max_retries
            if manual_offset_consumed:
                # Preserve calibrated offset saved by earlier songs instead of re-applying initial UI override.
                song_param["manual_offset_ms"] = ""
                song_param["reset_device_offset"] = False
            manual_offset_consumed = True

            song_details: dict[str, Any] = {}
            try:
                ok = single_player._run(context, song_param, song_details)
            except Exception as exc:
                if stop.is_set() or (isinstance(exc, RuntimeError) and "任务已停止" in str(exc)):
                    raise
                ok = False
                song_details["reason"] = str(exc) or exc.__class__.__name__
            if ok and (song_details.get("status") == "all_perfect" or play_mode != PlayMode.STRICT_AP.value):
                ap_done.append(label)
                _live_log("success", f"{label} 已完成 All Perfect（累计 AP {len(ap_done)}/{len(queue)}）。")
            else:
                reason = str(song_details.get("reason") or song_details.get("status") or "未达到 All Perfect")
                if skip_failed_ap:
                    record = {
                        "game": game.value,
                        "song_id": choice.song_id,
                        "difficulty": choice.difficulty,
                        "level": choice.level,
                        "title": choice.title,
                        "retries": per_song_max_retries,
                        "reason": reason,
                        "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    unable_to_ap.append(record)
                    try:
                        record_base = getattr(repo, "_local_root", None) or repo.root_dir
                        rec_path = Path(record_base) / "unable_to_ap.json"
                        rec_path.parent.mkdir(parents=True, exist_ok=True)
                        existing_recs: list[dict[str, Any]] = []
                        if rec_path.is_file():
                            try:
                                loaded = json.loads(rec_path.read_text(encoding="utf-8"))
                                if isinstance(loaded, list):
                                    existing_recs = loaded
                            except ValueError:
                                existing_recs = []
                        existing_recs = [
                            r
                            for r in existing_recs
                            if not (
                                r.get("game") == record["game"]
                                and r.get("song_id") == record["song_id"]
                                and r.get("difficulty") == record["difficulty"]
                            )
                        ]
                        existing_recs.append(record)
                        rec_path.write_text(
                            json.dumps(existing_recs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                        )
                    except OSError:
                        pass
                    _live_log(
                        "warning",
                        f"{label} 重试 {per_song_max_retries} 次后仍未达成 AP，已记录为「暂时无法 AP」并跳过，继续推进下一首（原因：{reason}）。",
                    )
                    continue
                failed_songs.append(f"{label}: {reason}")
                _live_log("error", f"{label} 未通过（{reason}）。")

        details.update(
            status="completed" if not failed_songs else "partial_failed",
            total=len(queue),
            ap_done=ap_done,
            skipped_locked=skipped_locked,
            unable_to_ap=unable_to_ap,
            failed_songs=failed_songs,
        )
        summary = f"批量推 AP 结束：成功 AP {len(ap_done)}/{len(queue)} 首"
        if skipped_locked:
            summary += f"，跳过未解锁/未找到 {len(skipped_locked)} 首"
        if unable_to_ap:
            summary += f"，记录暂时无法 AP（已跳过）{len(unable_to_ap)} 首"
        if failed_songs:
            summary += f"，未达标 {len(failed_songs)} 首"
            _live_log("warning", summary + "。")
            return False
        _live_log("success", summary + "，批量任务推进完成！")
        return True


@register_custom_action("maarhythm_sync_charts")
class SyncChartsAction(CustomAction):
    """Synchronize latest online charts or process local files into MaaRhythm chart format."""

    def run(self, context: Any, argv: Any) -> bool:
        try:
            param = _live_params(context, argv)
            game, _ = resolve_game_and_locale(param)
            charts_dir = Path(param["charts_dir"]) if param.get("charts_dir") else None
            repo = ChartRepository(root_dir=charts_dir)

            mode = str(param.get("sync_mode", "auto_online") or "auto_online").strip().lower()
            source_path = str(param.get("sync_source_path", "") or "").strip()
            source_url = str(param.get("sync_source_url", "") or "").strip()
            overwrite = bool(param.get("sync_overwrite", False))

            if mode == "manual_local" or source_path:
                if not source_path:
                    raise ValueError("已选「手动导入并处理本地谱面」，请填写或点选本地 .sonolus / .json / .zip / 目录路径。")
                _live_log("info", f"正在手动导入并转换本地谱面：{source_path}……")
                report = import_manual_charts(source_path, game, repo, overwrite=overwrite)
            else:
                full_scan = mode == "full_online"
                label = "全量补齐" if full_scan else "在线增量"
                _live_log("info", f"正在检查并{label}同步 {game.value} 最新谱面与曲库目录……")
                report = sync_charts_online(
                    game,
                    repo,
                    source_url=source_url,
                    overwrite=overwrite,
                    full_scan=full_scan,
                    log_cb=_live_log,
                )

            sample = "、".join(report.imported_labels[:5])
            extra = f"（{sample}{' 等' if len(report.imported_labels) > 5 else ''}）" if sample else ""
            summary = (
                f"谱面同步与处理完成：新增 {report.imported}，更新 {report.updated}，"
                f"跳过已有 {report.skipped_existing}，失败 {report.failed}{extra}。"
            )
            if report.failed and report.imported == 0 and report.updated == 0:
                _live_log("error", f"{summary} 错误：{'; '.join(report.errors[:3])}")
                return False
            if report.failed:
                _live_log("warning", f"{summary} 部分失败：{'; '.join(report.errors[:3])}")
            else:
                _live_log("success", summary)
            return True
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            _live_log("error", f"谱面同步失败：{exc}")
            return False
