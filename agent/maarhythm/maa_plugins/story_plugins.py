"""MaaFramework custom recognition and action plugins for story progression & safety."""

from __future__ import annotations

from typing import Any

from maarhythm.config.game_profiles import get_game_profile
from maarhythm.config.models import ANDROID_KEYCODE_BACK, VK_ESCAPE, SafetyPolicy
from maarhythm.maa_plugins.runtime import (
    CustomAction,
    CustomRecognition,
    compute_frame_hash,
    extract_ocr_lines_and_boxes,
    grab_controller_frame,
    parse_json_param,
    register_custom_action,
    register_custom_recognition,
    resolve_game_and_locale,
    resolve_platform_mode,
    safe_override_next,
    wait_while_paused,
)
from maarhythm.safety.guard import SafetyDecision, SafetyGuard
from maarhythm.story.state_machine import StoryObservation, StoryStateMachine

_SKIP_KEYWORDS = ("SKIP", "跳过", "跳過", "スキップ")
_FF_KEYWORDS = ("AUTO", "快进", "快進", "早送り", "倍速")
_END_KEYWORDS = ("阅读完成", "閱讀完成", "剧情完成", "読了", "報酬獲得", "报酬获得", "CLEAR")


def _get_current_image(context: Any) -> Any:
    ctrl = getattr(getattr(context, "tasker", None), "controller", None)
    return grab_controller_frame(ctrl)


@register_custom_recognition("maarhythm_safety_guard")
class SafetyGuardRecognition(CustomRecognition):
    """Evaluates SafetyGuard over OCR text and hits whenever a pause/confirm rule fires."""

    def analyze(self, context: Any, argv: Any) -> CustomRecognition.AnalyzeResult:
        param = parse_json_param(getattr(argv, "custom_recognition_param", None))
        policy = SafetyPolicy(**param["policy"]) if "policy" in param else SafetyPolicy()

        if "ocr_texts" in param and isinstance(param["ocr_texts"], list):
            texts = [str(x) for x in param["ocr_texts"]]
        else:
            texts, _ = extract_ocr_lines_and_boxes(
                context=context,
                image=getattr(argv, "image", None),
                node_name=str(param.get("ocr_node", "OcrFullScreen")),
            )

        evaluation = SafetyGuard(policy).evaluate(texts)
        if evaluation.decision == SafetyDecision.ALLOW:
            return CustomRecognition.AnalyzeResult(
                box=None,
                detail={"decision": evaluation.decision.value, "reason": evaluation.reason},
            )

        return CustomRecognition.AnalyzeResult(
            box=(0, 0, 1280, 720),
            detail={
                "decision": evaluation.decision.value,
                "matched_rule": evaluation.matched_rule,
                "matched_text": evaluation.matched_text,
                "reason": evaluation.reason,
            },
        )


@register_custom_action("maarhythm_story_step")
class StoryStepAction(CustomAction):
    """Executes one deterministic StoryStateMachine step via MaaFramework Controller."""

    def __init__(self) -> None:
        super().__init__()
        self._machines: dict[str, StoryStateMachine] = {}

    def _get_machine(self, key: str, policy: SafetyPolicy) -> StoryStateMachine:
        machine = self._machines.get(key)
        if machine is None or machine.policy != policy:
            machine = StoryStateMachine(policy=policy)
            self._machines[key] = machine
        return machine

    def run(self, context: Any, argv: Any) -> bool:
        if wait_while_paused(lambda: bool(getattr(getattr(context, "tasker", None), "stopping", False))):
            return False
        param = parse_json_param(getattr(argv, "custom_action_param", None))
        game, _ = resolve_game_and_locale(param)
        profile = get_game_profile(game)
        policy = SafetyPolicy(**param["policy"]) if "policy" in param else SafetyPolicy()

        machine_key = f"{game.value}:{getattr(argv, 'task_detail', None) or 'default'}"
        machine = self._get_machine(machine_key, policy)
        if param.get("reset"):
            machine.reset()

        obs_dict = param.get("observation")
        if isinstance(obs_dict, dict):
            obs = StoryObservation.from_dict(obs_dict)
        else:
            image = _get_current_image(context)
            texts, boxes = extract_ocr_lines_and_boxes(
                context=context,
                image=image,
                node_name=str(param.get("ocr_node", "OcrFullScreen")),
            )
            skip_box = self._find_keyword_box(boxes, _SKIP_KEYWORDS)
            ff_box = self._find_keyword_box(boxes, _FF_KEYWORDS)
            end_box = self._find_keyword_box(boxes, _END_KEYWORDS)
            obs = StoryObservation(
                ocr_texts=texts,
                ocr_boxes=boxes,
                frame_hash=compute_frame_hash(image),
                has_skip_button=skip_box is not None,
                has_fast_forward=ff_box is not None,
                skip_box=skip_box or profile.skip_button_roi,
                fast_forward_box=ff_box or profile.fast_forward_roi,
                story_end_detected=end_box is not None,
            )

        plan = machine.step(obs)
        ctrl = getattr(getattr(context, "tasker", None), "controller", None)
        node_name = getattr(argv, "node_name", "") or "StoryStepCustom"

        if plan.action == "pause":
            safe_override_next(context, node_name, ["SafetyPaidGuardPause"])
            return True

        if plan.action == "complete":
            safe_override_next(context, node_name, ["StoryExitDone"])
            return True

        if plan.action == "tap" and plan.target is not None and ctrl is not None:
            ctrl.post_click(plan.target[0], plan.target[1]).wait()
        elif plan.action == "back" and ctrl is not None:
            platform_mode = resolve_platform_mode(param)
            if "back_keycode" in param:
                back_keycode = int(param["back_keycode"])
            else:
                back_keycode = VK_ESCAPE if platform_mode == "win32" else ANDROID_KEYCODE_BACK
            if hasattr(ctrl, "post_click_key"):
                ctrl.post_click_key(back_keycode).wait()
            elif hasattr(ctrl, "post_press_key"):
                ctrl.post_press_key(back_keycode).wait()

        return True

    @staticmethod
    def _find_keyword_box(
        boxes: dict[str, tuple[int, int, int, int]],
        keywords: tuple[str, ...],
    ) -> tuple[int, int, int, int] | None:
        for text, rect in boxes.items():
            upper = text.upper()
            if any(k.upper() in upper for k in keywords):
                return rect
        return None
