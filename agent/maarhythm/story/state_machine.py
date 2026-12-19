"""Unified story progression state machine shared across all three games."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from maarhythm.config.models import SafetyPolicy
from maarhythm.config.serialization import JsonModelMixin
from maarhythm.safety.guard import SafetyDecision, SafetyGuard

Rect = tuple[int, int, int, int]
Point = tuple[int, int]

_CONFIRM_BUTTON_LABELS: tuple[str, ...] = (
    "确认",
    "確認",
    "确定",
    "確定",
    "下载",
    "下載",
    "解锁",
    "解鎖",
    "解放",
    "はい",
    "OK",
)


class StoryState(str, Enum):
    """Discrete story progression states."""

    PAID_GUARD_PAUSE = "paid_guard_pause"
    DOWNLOAD_CONFIRM = "download_confirm"
    FRAGMENT_UNLOCK_CONFIRM = "fragment_unlock_confirm"
    SKIP_AVAILABLE = "skip_available"
    FAST_FORWARD_AVAILABLE = "fast_forward_available"
    BRANCH_CHOICE = "branch_choice"
    DIALOGUE_ADVANCE = "dialogue_advance"
    STORY_COMPLETE = "story_complete"
    STUCK_RECOVERY = "stuck_recovery"
    UNKNOWN = "unknown"


def _to_rect(val: Any) -> Rect:
    return (int(val[0]), int(val[1]), int(val[2]), int(val[3]))


@dataclass
class StoryObservation(JsonModelMixin):
    """Visual/OCR snapshot passed into the story state machine each tick."""

    frame_hash: str
    ocr_texts: list[str] = field(default_factory=list)
    ocr_boxes: dict[str, Rect] = field(default_factory=dict)
    has_skip_button: bool = False
    has_fast_forward: bool = False
    skip_box: Rect | None = None
    fast_forward_box: Rect | None = None
    choice_boxes: list[Rect] = field(default_factory=list)
    story_end_detected: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StoryObservation":
        """Build StoryObservation cleanly from a JSON dict."""
        raw_boxes = data.get("ocr_boxes") or {}
        ocr_boxes = {str(k): _to_rect(v) for k, v in raw_boxes.items()}
        skip_raw = data.get("skip_box")
        ff_raw = data.get("fast_forward_box")
        return cls(
            frame_hash=str(data["frame_hash"]),
            ocr_texts=[str(x) for x in (data.get("ocr_texts") or [])],
            ocr_boxes=ocr_boxes,
            has_skip_button=bool(data.get("has_skip_button", False)),
            has_fast_forward=bool(data.get("has_fast_forward", False)),
            skip_box=_to_rect(skip_raw) if skip_raw is not None else None,
            fast_forward_box=_to_rect(ff_raw) if ff_raw is not None else None,
            choice_boxes=[_to_rect(r) for r in (data.get("choice_boxes") or [])],
            story_end_detected=bool(data.get("story_end_detected", False)),
        )


@dataclass
class StoryActionPlan(JsonModelMixin):
    """Action decision emitted by StoryStateMachine."""

    state: StoryState
    action: Literal["tap", "pause", "back", "complete", "wait"]
    target: Point | None = None
    reason: str = ""


def _rect_center(rect: Rect) -> Point:
    x, y, w, h = rect
    return (x + w // 2, y + h // 2)


def _find_confirm_target(ocr_boxes: dict[str, Rect], fallback: Point) -> Point:
    for label in _CONFIRM_BUTTON_LABELS:
        for text, rect in ocr_boxes.items():
            if label.upper() in text.upper():
                return _rect_center(rect)
    return fallback


class StoryStateMachine:
    """Deterministic state machine driving story skip/fast-forward/choices safely."""

    def __init__(
        self,
        policy: SafetyPolicy | None = None,
        skip_fallback_tap: Point = (1195, 48),
        fast_forward_fallback_tap: Point = (1070, 48),
        confirm_fallback_tap: Point = (770, 515),
        dialogue_tap: Point = (640, 580),
        safe_corner_tap: Point = (120, 680),
    ) -> None:
        self.policy = policy or SafetyPolicy()
        self.guard = SafetyGuard(self.policy)
        self.skip_fallback_tap = skip_fallback_tap
        self.fast_forward_fallback_tap = fast_forward_fallback_tap
        self.confirm_fallback_tap = confirm_fallback_tap
        self.dialogue_tap = dialogue_tap
        self.safe_corner_tap = safe_corner_tap

        self._last_frame_hash: str | None = None
        self._same_hash_count: int = 0
        self._recovery_attempts: int = 0

    def reset(self) -> None:
        """Reset stuck tracking counters between runs."""
        self._last_frame_hash = None
        self._same_hash_count = 0
        self._recovery_attempts = 0

    def step(self, obs: StoryObservation) -> StoryActionPlan:
        """Evaluate one observation and produce the next safe action plan."""
        # 1. Safety guard ALWAYS takes precedence over everything else.
        safety = self.guard.evaluate(obs.ocr_texts)
        if safety.decision == SafetyDecision.PAUSE_PAID_OR_GACHA:
            return StoryActionPlan(
                state=StoryState.PAID_GUARD_PAUSE,
                action="pause",
                target=None,
                reason=safety.reason,
            )

        # 2. Completion check terminates cleanly.
        if obs.story_end_detected:
            return StoryActionPlan(
                state=StoryState.STORY_COMPLETE,
                action="complete",
                target=None,
                reason="Story completion marker detected.",
            )

        # 3. Stuck-frame detection & bounded recovery escalation.
        if obs.frame_hash == self._last_frame_hash:
            self._same_hash_count += 1
        else:
            self._last_frame_hash = obs.frame_hash
            self._same_hash_count = 1
            self._recovery_attempts = 0

        if self._same_hash_count >= self.policy.stuck_frame_limit:
            self._recovery_attempts += 1
            self._same_hash_count = 0
            if self._recovery_attempts == 1:
                return StoryActionPlan(
                    state=StoryState.STUCK_RECOVERY,
                    action="tap",
                    target=self.safe_corner_tap,
                    reason="Frame stalled; attempting safe corner tap recovery.",
                )
            if self._recovery_attempts == 2:
                return StoryActionPlan(
                    state=StoryState.STUCK_RECOVERY,
                    action="back",
                    target=None,
                    reason="Frame remained stalled; sending back navigation.",
                )
            return StoryActionPlan(
                state=StoryState.STUCK_RECOVERY,
                action="pause",
                target=None,
                reason="Story progression stalled after max recovery attempts; pausing.",
            )

        # 4. Unattended download & fragment unlock confirmations.
        if safety.decision == SafetyDecision.AUTO_CONFIRM_DOWNLOAD:
            target = _find_confirm_target(obs.ocr_boxes, self.confirm_fallback_tap)
            return StoryActionPlan(
                state=StoryState.DOWNLOAD_CONFIRM,
                action="tap",
                target=target,
                reason=safety.reason,
            )

        if safety.decision == SafetyDecision.AUTO_CONFIRM_FRAGMENT_UNLOCK:
            target = _find_confirm_target(obs.ocr_boxes, self.confirm_fallback_tap)
            return StoryActionPlan(
                state=StoryState.FRAGMENT_UNLOCK_CONFIRM,
                action="tap",
                target=target,
                reason=safety.reason,
            )

        # 5. Story progression controls in priority order.
        if obs.has_skip_button:
            target = _rect_center(obs.skip_box) if obs.skip_box else self.skip_fallback_tap
            return StoryActionPlan(
                state=StoryState.SKIP_AVAILABLE,
                action="tap",
                target=target,
                reason="Skip button detected.",
            )

        if obs.has_fast_forward:
            target = (
                _rect_center(obs.fast_forward_box)
                if obs.fast_forward_box
                else self.fast_forward_fallback_tap
            )
            return StoryActionPlan(
                state=StoryState.FAST_FORWARD_AVAILABLE,
                action="tap",
                target=target,
                reason="Fast-forward / auto toggle detected.",
            )

        if obs.choice_boxes:
            return StoryActionPlan(
                state=StoryState.BRANCH_CHOICE,
                action="tap",
                target=_rect_center(obs.choice_boxes[0]),
                reason="Dialogue branch choice detected; selecting first option.",
            )

        return StoryActionPlan(
            state=StoryState.DIALOGUE_ADVANCE,
            action="tap",
            target=self.dialogue_tap,
            reason="Advancing dialogue.",
        )
