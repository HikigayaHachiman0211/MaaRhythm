"""Safety guard rules for unattended confirmation vs. paid-currency hard pause."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from maarhythm.config.models import SafetyPolicy
from maarhythm.config.serialization import JsonModelMixin


class SafetyDecision(str, Enum):
    """Outcome of scanning screen OCR text against the safety policy."""

    ALLOW = "allow"
    AUTO_CONFIRM_DOWNLOAD = "auto_confirm_download"
    AUTO_CONFIRM_FRAGMENT_UNLOCK = "auto_confirm_fragment_unlock"
    PAUSE_PAID_OR_GACHA = "pause_paid_or_gacha"


@dataclass
class SafetyEvaluation(JsonModelMixin):
    """Structured safety evaluation result with matched evidence."""

    decision: SafetyDecision
    matched_rule: str = ""
    matched_text: str = ""
    reason: str = ""


_REAL_MONEY_OR_PAID_TOKENS: tuple[str, ...] = (
    "有償",
    "有偿",
    "付费",
    "付費",
    "充值",
    "購買",
    "购买",
    "課金",
    "课金",
    "JPY",
    "USD",
    "￥",
    "¥",
    "付费星石",
    "有償スター",
    "有償ホロコイン",
)

_NON_FREE_GACHA_OR_CURRENCY_TOKENS: tuple[str, ...] = (
    "确认招募",
    "確認招募",
    "ガチャを引く",
    "スカウト実行",
    "消耗星石",
    "スターを消費",
    "ホロコインを消費",
    "星石不足",
    "スター不足",
)

_FREE_PULL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:免费|免費|無料)"),
    re.compile(r"(?<!\d)0\s*(?:星石|スター|ホロコイン|コイン)"),
    re.compile(r"\bFREE\b", re.IGNORECASE),
)

_DOWNLOAD_CONFIRM_TOKENS: tuple[str, ...] = (
    "下载",
    "下載",
    "追加数据",
    "追加數據",
    "データダウンロード",
    "追加ダウンロード",
    "DOWNLOAD",
)

_FRAGMENT_UNLOCK_TOKENS: tuple[str, ...] = (
    "解锁小故事",
    "解鎖小故事",
    "解锁剧情",
    "解鎖劇情",
    "ストーリー解放",
    "エピソード解放",
    "碎片",
    "かけら",
)


def _find_token(haystack: str, tokens: Iterable[str]) -> str | None:
    upper = haystack.upper()
    for token in tokens:
        if token.upper() in upper:
            return token
    return None


def _find_free_pull_marker(haystack: str) -> str | None:
    for pat in _FREE_PULL_PATTERNS:
        m = pat.search(haystack)
        if m:
            return m.group(0)
    return None


class SafetyGuard:
    """Evaluates OCR lines using strict priority: paid guard > download > fragment unlock."""

    def __init__(self, policy: SafetyPolicy | None = None) -> None:
        self.policy = policy or SafetyPolicy()

    def evaluate(self, ocr_texts: Iterable[str]) -> SafetyEvaluation:
        """Evaluate all OCR strings from the current frame."""
        lines = [line.strip() for line in ocr_texts if line and line.strip()]
        combined = "\n".join(lines)
        if not combined:
            return SafetyEvaluation(
                decision=SafetyDecision.ALLOW,
                matched_rule="empty",
                reason="No OCR text detected",
            )

        # 1. Highest priority: real-money / explicit paid currency MUST always pause.
        if self.policy.pause_on_paid_or_gacha:
            paid_hit = _find_token(combined, _REAL_MONEY_OR_PAID_TOKENS)
            if paid_hit:
                return SafetyEvaluation(
                    decision=SafetyDecision.PAUSE_PAID_OR_GACHA,
                    matched_rule="paid_or_real_money",
                    matched_text=paid_hit,
                    reason=f"Detected paid/real-money token '{paid_hit}'; hard pause enforced.",
                )

            gacha_hit = _find_token(combined, _NON_FREE_GACHA_OR_CURRENCY_TOKENS)
            if gacha_hit:
                free_hit = _find_free_pull_marker(combined)
                if not free_hit:
                    return SafetyEvaluation(
                        decision=SafetyDecision.PAUSE_PAID_OR_GACHA,
                        matched_rule="non_free_gacha_or_currency",
                        matched_text=gacha_hit,
                        reason=(
                            f"Detected gacha/currency consumption '{gacha_hit}' "
                            "without explicit free-pull marker; hard pause enforced."
                        ),
                    )

        # 2. Unattended resource download confirmation.
        if self.policy.auto_confirm_download:
            dl_hit = _find_token(combined, _DOWNLOAD_CONFIRM_TOKENS)
            if dl_hit:
                return SafetyEvaluation(
                    decision=SafetyDecision.AUTO_CONFIRM_DOWNLOAD,
                    matched_rule="auto_confirm_download",
                    matched_text=dl_hit,
                    reason=f"Detected resource download prompt '{dl_hit}'.",
                )

        # 3. Unattended regular fragment story unlock confirmation.
        if self.policy.auto_unlock_fragment_story:
            frag_hit = _find_token(combined, _FRAGMENT_UNLOCK_TOKENS)
            if frag_hit:
                return SafetyEvaluation(
                    decision=SafetyDecision.AUTO_CONFIRM_FRAGMENT_UNLOCK,
                    matched_rule="auto_unlock_fragment_story",
                    matched_text=frag_hit,
                    reason=f"Detected regular fragment story unlock '{frag_hit}'.",
                )

        return SafetyEvaluation(
            decision=SafetyDecision.ALLOW,
            matched_rule="clear",
            reason="No restricted or special confirmation keywords detected.",
        )
