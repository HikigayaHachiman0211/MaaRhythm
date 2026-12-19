"""MaaFramework custom action plugin for game-aware daily task dispatch."""

from __future__ import annotations

from typing import Any

from maarhythm.config.models import SafetyPolicy
from maarhythm.daily.planner import (
    DailyRunOptions,
    DailyStepResult,
    DailyStepSpec,
    DailyTaskPlanner,
)
from maarhythm.maa_plugins.runtime import (
    CustomAction,
    extract_ocr_lines_and_boxes,
    parse_json_param,
    register_custom_action,
    resolve_game_and_locale,
    safe_override_next,
    wait_while_paused,
)
from maarhythm.safety.guard import SafetyDecision, SafetyGuard


@register_custom_action("maarhythm_daily_dispatch")
class DailyDispatchAction(CustomAction):
    """Executes enabled daily routine steps for the active game/locale resource."""

    def run(self, context: Any, argv: Any) -> bool:
        param = parse_json_param(getattr(argv, "custom_action_param", None))
        game, locale = resolve_game_and_locale(param)
        options = DailyRunOptions(
            enable_login_bonus=bool(param.get("enable_login_bonus", True)),
            enable_gift_box=bool(param.get("enable_gift_box", True)),
            enable_free_gacha=bool(param.get("enable_free_gacha", True)),
            enable_mission_claim=bool(param.get("enable_mission_claim", True)),
            enable_unread_stories=bool(param.get("enable_unread_stories", True)),
            enable_stamina_live=bool(param.get("enable_stamina_live", True)),
        )
        policy = SafetyPolicy(**param["policy"]) if "policy" in param else SafetyPolicy()
        guard = SafetyGuard(policy)
        planner = DailyTaskPlanner()
        node_name = getattr(argv, "node_name", "") or "DailyDispatchEntry"

        def execute_step(spec: DailyStepSpec) -> DailyStepResult:
            if wait_while_paused(lambda: bool(getattr(getattr(context, "tasker", None), "stopping", False))):
                raise RuntimeError("任务已停止。")
            if spec.requires_safety_check:
                ctrl = getattr(getattr(context, "tasker", None), "controller", None)
                image = None
                if ctrl is not None and hasattr(ctrl, "cached_image"):
                    cached = ctrl.cached_image
                    image = cached() if callable(cached) else cached
                texts, _ = extract_ocr_lines_and_boxes(
                    context=context,
                    image=image,
                    node_name=str(param.get("ocr_node", "OcrFullScreen")),
                )
                safety = guard.evaluate(texts)
                if safety.decision == SafetyDecision.PAUSE_PAID_OR_GACHA:
                    return DailyStepResult(
                        step=spec.step,
                        status="paused_by_safety",
                        message=safety.reason,
                    )

            if param.get("dry_run"):
                return DailyStepResult(step=spec.step, status="success", message="dry_run")

            task_detail = context.run_task(spec.pipeline_node)
            if task_detail is False:
                return DailyStepResult(step=spec.step, status="failed", message="Pipeline step returned False")
            return DailyStepResult(step=spec.step, status="success", message=spec.pipeline_node)

        summary = planner.run(game=game, locale=locale, executor=execute_step, options=options)
        if summary.aborted_by_safety:
            safe_override_next(context, node_name, ["SafetyPaidGuardPause"])
            return True

        return summary.all_succeeded()
