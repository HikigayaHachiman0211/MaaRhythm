"""Game-aware daily routine planner shared across bandori, ournotes, and holodori."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from maarhythm.config.models import GameId, LocaleId
from maarhythm.config.serialization import JsonModelMixin, require_range


class DailyStepKind(str, Enum):
    """Standard daily routine step categories across supported games."""

    LOGIN_BONUS = "login_bonus"
    GIFT_BOX = "gift_box"
    FREE_GACHA = "free_gacha"
    MISSION_CLAIM = "mission_claim"
    UNREAD_STORIES = "unread_stories"
    STAMINA_LIVE = "stamina_live"


@dataclass
class DailyStepSpec(JsonModelMixin):
    """Single planned daily routine step."""

    step: DailyStepKind
    game: GameId
    pipeline_node: str
    max_retries: int = 2
    requires_safety_check: bool = False

    def __post_init__(self) -> None:
        require_range(self.max_retries, 0, 5, "max_retries")


@dataclass
class DailyRunOptions(JsonModelMixin):
    """Toggleable user options controlling daily routine composition."""

    enable_login_bonus: bool = True
    enable_gift_box: bool = True
    enable_free_gacha: bool = True
    enable_mission_claim: bool = True
    enable_unread_stories: bool = True
    enable_stamina_live: bool = True


@dataclass
class DailyStepResult(JsonModelMixin):
    """Outcome of running one daily routine step."""

    step: DailyStepKind
    status: Literal["success", "skipped", "failed", "paused_by_safety"]
    attempts: int = 1
    message: str = ""


@dataclass
class DailyRunSummary(JsonModelMixin):
    """Aggregate execution report of a daily routine run."""

    game: GameId
    locale: LocaleId
    results: list[DailyStepResult] = field(default_factory=list)
    aborted_by_safety: bool = False

    def all_succeeded(self) -> bool:
        """Return True if no step failed or aborted due to safety pause."""
        return not self.aborted_by_safety and all(
            r.status in {"success", "skipped"} for r in self.results
        )


_GAME_STEP_PIPELINES: dict[GameId, list[tuple[DailyStepKind, str, bool]]] = {
    GameId.BANDORI: [
        (DailyStepKind.LOGIN_BONUS, "BandoriDailyLogin", False),
        (DailyStepKind.GIFT_BOX, "BandoriDailyGiftBox", False),
        (DailyStepKind.FREE_GACHA, "BandoriDailyFreeGacha", True),
        (DailyStepKind.MISSION_CLAIM, "BandoriDailyMission", False),
        (DailyStepKind.UNREAD_STORIES, "BandoriDailyUnreadStories", True),
        (DailyStepKind.STAMINA_LIVE, "BandoriDailyStaminaLive", False),
    ],
    GameId.OURNOTES: [
        (DailyStepKind.LOGIN_BONUS, "OurNotesDailyLogin", False),
        (DailyStepKind.GIFT_BOX, "OurNotesDailyGiftBox", False),
        (DailyStepKind.FREE_GACHA, "OurNotesDailyFreeGacha", True),
        (DailyStepKind.MISSION_CLAIM, "OurNotesDailyMission", False),
        (DailyStepKind.UNREAD_STORIES, "OurNotesDailyUnreadStories", True),
        (DailyStepKind.STAMINA_LIVE, "OurNotesDailyStaminaLive", False),
    ],
    GameId.HOLODORI: [
        (DailyStepKind.LOGIN_BONUS, "HolodoriDailyLogin", False),
        (DailyStepKind.GIFT_BOX, "HolodoriDailyGiftBox", False),
        (DailyStepKind.FREE_GACHA, "HolodoriDailyFreeGacha", True),
        (DailyStepKind.MISSION_CLAIM, "HolodoriDailyMission", False),
        (DailyStepKind.UNREAD_STORIES, "HolodoriDailyUnreadStories", True),
        (DailyStepKind.STAMINA_LIVE, "HolodoriDailyStaminaLive", False),
    ],
}

_OPTION_FLAG_BY_STEP: dict[DailyStepKind, str] = {
    DailyStepKind.LOGIN_BONUS: "enable_login_bonus",
    DailyStepKind.GIFT_BOX: "enable_gift_box",
    DailyStepKind.FREE_GACHA: "enable_free_gacha",
    DailyStepKind.MISSION_CLAIM: "enable_mission_claim",
    DailyStepKind.UNREAD_STORIES: "enable_unread_stories",
    DailyStepKind.STAMINA_LIVE: "enable_stamina_live",
}


class DailyTaskPlanner:
    """Builds and runs ordered, idempotent daily routines for each supported game."""

    def build_plan(
        self,
        game: GameId,
        options: DailyRunOptions | None = None,
    ) -> list[DailyStepSpec]:
        """Construct the enabled step sequence for the given game."""
        opts = options or DailyRunOptions()
        specs: list[DailyStepSpec] = []
        for step_kind, node_name, needs_safety in _GAME_STEP_PIPELINES[game]:
            flag_name = _OPTION_FLAG_BY_STEP[step_kind]
            if getattr(opts, flag_name):
                specs.append(
                    DailyStepSpec(
                        step=step_kind,
                        game=game,
                        pipeline_node=node_name,
                        requires_safety_check=needs_safety,
                    )
                )
        return specs

    def run(
        self,
        game: GameId,
        locale: LocaleId,
        executor: Callable[[DailyStepSpec], DailyStepResult],
        options: DailyRunOptions | None = None,
    ) -> DailyRunSummary:
        """Execute planned steps sequentially, retrying failures and aborting on safety pause."""
        plan = self.build_plan(game, options)
        summary = DailyRunSummary(game=game, locale=locale)

        for spec in plan:
            final_result: DailyStepResult | None = None
            attempts = 0
            while attempts <= spec.max_retries:
                attempts += 1
                res = executor(spec)
                res.attempts = attempts
                final_result = res
                if res.status in {"success", "skipped", "paused_by_safety"}:
                    break
            assert final_result is not None
            summary.results.append(final_result)
            if final_result.status == "paused_by_safety":
                summary.aborted_by_safety = True
                break

        return summary
