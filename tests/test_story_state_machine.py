"""Tests for StoryStateMachine priority rules and stuck-frame recovery."""

from maarhythm.config.models import SafetyPolicy
from maarhythm.story.state_machine import StoryObservation, StoryState, StoryStateMachine


def test_story_priority_paid_overrides_skip_and_download() -> None:
    sm = StoryStateMachine(SafetyPolicy())
    obs = StoryObservation(
        ocr_texts=["下载", "购买礼包 ￥68"],
        frame_hash="f1",
        has_skip_button=True,
        has_fast_forward=True,
        choice_boxes=[(300, 300, 400, 60)],
    )
    plan = sm.step(obs)
    assert plan.state == StoryState.PAID_GUARD_PAUSE
    assert plan.action == "pause"


def test_story_priority_order_progression() -> None:
    sm = StoryStateMachine(SafetyPolicy())

    p_dl = sm.step(
        StoryObservation(
            ocr_texts=["追加数据下载", "确认"],
            ocr_boxes={"确认": (700, 500, 120, 40)},
            frame_hash="f_dl",
            has_skip_button=True,
        )
    )
    assert p_dl.state == StoryState.DOWNLOAD_CONFIRM
    assert p_dl.action == "tap"
    assert p_dl.target == (760, 520)

    p_frag = sm.step(
        StoryObservation(
            ocr_texts=["消耗碎片解锁小故事", "解锁"],
            ocr_boxes={"解锁": (600, 480, 100, 40)},
            frame_hash="f_frag",
        )
    )
    assert p_frag.state == StoryState.FRAGMENT_UNLOCK_CONFIRM
    assert p_frag.target == (650, 500)

    p_skip = sm.step(
        StoryObservation(
            frame_hash="f_skip",
            has_skip_button=True,
            has_fast_forward=True,
            skip_box=(1140, 20, 100, 40),
        )
    )
    assert p_skip.state == StoryState.SKIP_AVAILABLE
    assert p_skip.target == (1190, 40)

    p_ff = sm.step(
        StoryObservation(
            frame_hash="f_ff",
            has_fast_forward=True,
            fast_forward_box=(1020, 20, 80, 40),
            choice_boxes=[(400, 300, 400, 60)],
        )
    )
    assert p_ff.state == StoryState.FAST_FORWARD_AVAILABLE
    assert p_ff.target == (1060, 40)

    p_choice = sm.step(
        StoryObservation(
            frame_hash="f_choice",
            choice_boxes=[(400, 300, 400, 60), (400, 400, 400, 60)],
        )
    )
    assert p_choice.state == StoryState.BRANCH_CHOICE
    assert p_choice.target == (600, 330)

    p_adv = sm.step(StoryObservation(frame_hash="f_dlg"))
    assert p_adv.state == StoryState.DIALOGUE_ADVANCE
    assert p_adv.action == "tap"

    p_done = sm.step(StoryObservation(frame_hash="f_done", story_end_detected=True))
    assert p_done.state == StoryState.STORY_COMPLETE
    assert p_done.action == "complete"


def test_stuck_frame_recovery_escalates_and_resets_on_change() -> None:
    sm = StoryStateMachine(SafetyPolicy(stuck_frame_limit=3))

    # First 2 identical frames advance normally; 3rd triggers safe corner tap.
    assert sm.step(StoryObservation(frame_hash="frozen")).state == StoryState.DIALOGUE_ADVANCE
    assert sm.step(StoryObservation(frame_hash="frozen")).state == StoryState.DIALOGUE_ADVANCE
    r1 = sm.step(StoryObservation(frame_hash="frozen"))
    assert r1.state == StoryState.STUCK_RECOVERY
    assert r1.action == "tap"

    # Next 3 identical frames escalate to back navigation.
    for _ in range(2):
        sm.step(StoryObservation(frame_hash="frozen"))
    r2 = sm.step(StoryObservation(frame_hash="frozen"))
    assert r2.state == StoryState.STUCK_RECOVERY
    assert r2.action == "back"

    # Next 3 identical frames escalate to safety pause.
    for _ in range(2):
        sm.step(StoryObservation(frame_hash="frozen"))
    r3 = sm.step(StoryObservation(frame_hash="frozen"))
    assert r3.state == StoryState.STUCK_RECOVERY
    assert r3.action == "pause"

    # New frame hash resets recovery state cleanly.
    p_ok = sm.step(StoryObservation(frame_hash="moving_again"))
    assert p_ok.state == StoryState.DIALOGUE_ADVANCE
