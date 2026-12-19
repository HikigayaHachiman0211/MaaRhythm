"""Tests for hard paid-currency & gacha safety guard."""

import pytest

from maarhythm.config.models import SafetyPolicy
from maarhythm.safety.guard import SafetyDecision, SafetyGuard


@pytest.mark.parametrize(
    "ocr_lines",
    [
        ["购买星石礼包", "JPY 480"],
        ["确认充值 ￥98"],
        ["Buy Pack $4.99 USD"],
        ["有償スターを購入しますか？"],
        ["使用有偿星石进行招募"],
        ["确认招募 消耗2500星石"],
        ["ガチャを引く 1500スターを消費"],
        ["スターを消費してガチャを引く"],
        ["ホロコインを消費してスカウト実行"],
        ["課金確認画面"],
        # Combined paid + unlock MUST still hard-pause!
        ["消耗有償スター解锁剧情", "确认"],
        ["购买碎片 ￥30解锁小故事"],
    ],
)
def test_paid_and_non_free_gacha_always_pause(ocr_lines: list[str]) -> None:
    guard = SafetyGuard(SafetyPolicy())
    result = guard.evaluate(ocr_lines)
    assert result.decision == SafetyDecision.PAUSE_PAID_OR_GACHA


@pytest.mark.parametrize(
    "ocr_lines",
    [
        ["每日免费招募", "确认招募"],
        ["無料ガチャ", "ガチャを引く"],
        ["0星石", "确认招募"],
    ],
)
def test_explicit_free_pull_is_allowed(ocr_lines: list[str]) -> None:
    guard = SafetyGuard(SafetyPolicy())
    result = guard.evaluate(ocr_lines)
    assert result.decision == SafetyDecision.ALLOW


@pytest.mark.parametrize(
    "ocr_lines",
    [
        ["发现追加数据，是否下载？ (128MB)", "确认"],
        ["データダウンロードを行いますか？", "OK"],
    ],
)
def test_download_prompt_auto_confirms(ocr_lines: list[str]) -> None:
    guard = SafetyGuard(SafetyPolicy(auto_confirm_download=True))
    result = guard.evaluate(ocr_lines)
    assert result.decision == SafetyDecision.AUTO_CONFIRM_DOWNLOAD


@pytest.mark.parametrize(
    "ocr_lines",
    [
        ["是否消耗普通碎片解锁小故事？", "确认"],
        ["かけらを使用してストーリー解放しますか？", "はい"],
    ],
)
def test_regular_fragment_unlock_auto_confirms(ocr_lines: list[str]) -> None:
    guard = SafetyGuard(SafetyPolicy(auto_unlock_fragment_story=True))
    result = guard.evaluate(ocr_lines)
    assert result.decision == SafetyDecision.AUTO_CONFIRM_FRAGMENT_UNLOCK
