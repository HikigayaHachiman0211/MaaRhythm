"""Tests for DailyTaskPlanner multi-game orchestration, retries, and safety abort."""

import pytest

from maarhythm.config.models import GameId, LocaleId
from maarhythm.daily.planner import (
    DailyRunOptions,
    DailyStepKind,
    DailyStepResult,
    DailyStepSpec,
    DailyTaskPlanner,
)


@pytest.mark.parametrize("game", [GameId.BANDORI, GameId.OURNOTES, GameId.HOLODORI])
def test_planner_builds_ordered_steps_for_all_games(game: GameId) -> None:
    planner = DailyTaskPlanner()
    plan = planner.build_plan(game)
    assert [s.step for s in plan] == [
        DailyStepKind.LOGIN_BONUS,
        DailyStepKind.GIFT_BOX,
        DailyStepKind.FREE_GACHA,
        DailyStepKind.MISSION_CLAIM,
        DailyStepKind.UNREAD_STORIES,
        DailyStepKind.STAMINA_LIVE,
    ]
    assert all(s.game == game for s in plan)


def test_planner_respects_options_and_retries_transient_failures() -> None:
    planner = DailyTaskPlanner()
    opts = DailyRunOptions(enable_free_gacha=False, enable_stamina_live=False)
    attempts: dict[DailyStepKind, int] = {}

    def executor(spec: DailyStepSpec) -> DailyStepResult:
        attempts[spec.step] = attempts.get(spec.step, 0) + 1
        if spec.step == DailyStepKind.MISSION_CLAIM and attempts[spec.step] == 1:
            return DailyStepResult(step=spec.step, status="failed", message="transient")
        return DailyStepResult(step=spec.step, status="success")

    summary = planner.run(GameId.HOLODORI, LocaleId.ZH_CN, executor, options=opts)
    assert summary.all_succeeded()
    assert len(summary.results) == 4
    assert attempts[DailyStepKind.MISSION_CLAIM] == 2


def test_planner_aborts_immediately_on_safety_pause() -> None:
    planner = DailyTaskPlanner()
    executed: list[DailyStepKind] = []

    def executor(spec: DailyStepSpec) -> DailyStepResult:
        executed.append(spec.step)
        if spec.step == DailyStepKind.FREE_GACHA:
            return DailyStepResult(step=spec.step, status="paused_by_safety", message="paid prompt")
        return DailyStepResult(step=spec.step, status="success")

    summary = planner.run(GameId.OURNOTES, LocaleId.JA_JP, executor)
    assert summary.aborted_by_safety is True
    assert summary.all_succeeded() is False
    assert executed == [
        DailyStepKind.LOGIN_BONUS,
        DailyStepKind.GIFT_BOX,
        DailyStepKind.FREE_GACHA,
    ]
