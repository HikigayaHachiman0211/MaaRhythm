"""Verify the game's judgment table before declaring AP or calibrating timing."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal
from unicodedata import normalize

from maarhythm.rhythm.calibration import FastSlowStats

OcrBox = tuple[int, int, int, int]
OcrEntry = tuple[str, OcrBox | None]
LiveResultState = Literal[
    "result",
    "result_rewards",
    "reward_get",
    "reward_summary",
    "song_unlocked",
    "download_confirm",
    "live",
    "pause",
    "retry_confirm",
    "quit_confirm",
    "settings",
    "team_confirm",
    "song_select",
    "loading",
    "no_life",
    "unknown",
]

_JUDGMENTS = ("perfect", "great", "good", "bad", "miss")
_TIMING = {"FAST": "fast", "早": "fast", "SLOW": "slow", "遅": "slow", "晚": "slow", "迟": "slow", "遲": "slow"}
_FIELDS = {**{name.upper(): name for name in _JUDGMENTS}, **_TIMING}
_LABEL = "(?:" + "|".join(_FIELDS) + ")"
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_LABEL_FIRST = re.compile(rf"({_LABEL})\s*:?\s*({_NUMBER})")
_NUMBER_FIRST = re.compile(rf"({_NUMBER})\s*({_LABEL})")
_NO_LIFE = {"NO LIFE", "NOLIFE", "生命值已耗尽", "生命值已耗盡", "ライフがなくなりました", "ライフが尽きました"}
_SETTINGS = {"演出前设置", "演出前設定", "ライブ前設定", "ライブ設定", "LIVE SETTINGS", "PRE-LIVE SETTINGS"}
_PAUSE_MARKERS = {"演出已暂停", "演出已暫停", "PAUSED", "PAUSE", "ポーズ", "一時停止", "返回演出", "RESUME"}
_LOADING_MARKERS = {
    "LOADING",
    "NOW LOADING",
    "NOWLOADING",
    "加载中",
    "正在加载",
    "下载中",
    "正在下载",
    "通信中",
    "连接中",
    "読み込み中",
    "ダウンロード中",
    "DOWNLOADING",
}
_DIFFICULTY_WORDS = ("EASY", "NORMAL", "HARD", "EXPERT", "SPECIAL", "MASTER")
_FORBIDDEN_BUTTONS = frozenset({"续关", "續關", "CONTINUE", "コンティニュー"})
_ICON_STRIP_RE = re.compile(r"^[×✖✕❌❎✔✓✅☑√○●→←▶◀•\s]+|[×✖✕❌❎✔✓✅☑√○●→←▶◀•\s.。!！]+$")
_LEADING_GLYPH_C_RE = re.compile(r"^[CF](?=[\u4e00-\u9fff\u3040-\u30ff])")


def _clean_button_label(text: str) -> str:
    cleaned = normalize("NFKC", text).strip().upper()
    cleaned = _ICON_STRIP_RE.sub("", cleaned)
    cleaned = _LEADING_GLYPH_C_RE.sub("", cleaned)
    return _ICON_STRIP_RE.sub("", cleaned)


def find_modal_button(
    ocr_lines: Iterable[str | OcrEntry],
    labels: Iterable[str],
    *,
    frame_shape: tuple[int, int] = (720, 1600),
    min_y_frac: float = 0.48,
    max_y_frac: float = 0.98,
) -> tuple[int, int] | None:
    """Locate a clickable button center by OCR label without matching body sentences or forbidden buttons."""
    frame_h, frame_w = frame_shape
    targets = {_clean_button_label(label) for label in labels} - _FORBIDDEN_BUTTONS
    targets.discard("")
    if not targets:
        return None

    boxed: list[tuple[str, OcrBox]] = []
    for item in ocr_lines:
        if isinstance(item, str):
            continue
        text, box = item
        if box is None or len(box) != 4 or min(box[2], box[3]) <= 0:
            continue
        cleaned = _clean_button_label(text)
        if not cleaned or cleaned in _FORBIDDEN_BUTTONS:
            continue
        x, y, w, h = box
        cy = y + h / 2.0
        if not min_y_frac * frame_h <= cy <= max_y_frac * frame_h:
            continue
        if len(cleaned) <= 8 and cleaned in targets:
            return int(x + w / 2), int(y + h / 2)
        if len(cleaned) <= 5:
            boxed.append((cleaned, box))

    # Merge adjacent glyphs on the same row (e.g., "→下" + "步" -> "下一步").
    boxed.sort(key=lambda pair: (pair[1][1], pair[1][0]))
    for idx, (t1, (x1, y1, w1, h1)) in enumerate(boxed):
        for t2, (x2, y2, w2, h2) in boxed[idx + 1 : idx + 6]:
            if abs((y1 + h1 / 2) - (y2 + h2 / 2)) > max(h1, h2, 24):
                continue
            gap = x2 - (x1 + w1)
            if -8 <= gap <= max(frame_w * 0.045, 50):
                merged = f"{t1}{t2}"
                if merged in targets or (merged == "下步" and "下一步" in targets):
                    left, right = min(x1, x2), max(x1 + w1, x2 + w2)
                    top, bot = min(y1, y2), max(y1 + h1, y2 + h2)
                    return int((left + right) / 2), int((top + bot) / 2)
    return None


@dataclass(frozen=True)
class LiveResult:
    state: LiveResultState = "unknown"
    verified: bool = False
    perfect: int | None = None
    great: int | None = None
    good: int | None = None
    bad: int | None = None
    miss: int | None = None
    fast: int | None = None
    slow: int | None = None
    banner_ap: bool | None = None

    @property
    def total(self) -> int | None:
        if self.state != "result":
            return None
        return sum(getattr(self, name) or 0 for name in _JUDGMENTS)

    @property
    def all_perfect(self) -> bool:
        return (
            self.verified
            and self.banner_ap is not False
            and bool(self.perfect)
            and self.perfect == self.total
        )

    @property
    def fast_slow(self) -> FastSlowStats | None:
        if not self.verified or (self.fast is None and self.slow is None):
            return None
        non_perfect = (self.great or 0) + (self.good or 0)
        bad = self.bad or 0
        fast = self.fast
        slow = self.slow
        if fast is None:
            fast = _infer_missing_timing(slow, non_perfect, bad)  # type: ignore[arg-type]
        elif slow is None:
            slow = _infer_missing_timing(fast, non_perfect, bad)
        if fast is None or slow is None or fast + slow > (self.total or 0):
            return None
        return FastSlowStats(
            fast=fast,
            slow=slow,
            perfect=self.perfect or 0,
            great=self.great or 0,
            good=self.good or 0,
            miss=self.miss or 0,
        )


def _infer_missing_timing(known: int, non_perfect: int, bad: int) -> int | None:
    """Infer an occluded FAST/SLOW pill when the visible pill + judged counts unambiguously determine it."""
    if non_perfect == 0 and bad == 0:
        return 0
    if known == 0 and bad == 0 and non_perfect > 0:
        return non_perfect
    if bad == 0 and non_perfect >= known > 0:
        return non_perfect - known
    return None


def _position_cost(label: OcrBox, number: OcrBox) -> float | None:
    """Match a nearby number to the right or underneath its label."""
    x, y, w, h = label
    nx, ny, nw, nh = number
    if min(w, h, nw, nh) <= 0:
        return None
    dx = abs((x + w / 2) - (nx + nw / 2))
    dy = abs((y + h / 2) - (ny + nh / 2))
    right_gap = nx - (x + w)
    below_gap = ny - (y + h)
    if 0 <= right_gap <= max(3 * w, 8 * h) and dy <= 0.5 * max(h, nh):
        return right_gap / max(w, h) + 2 * dy / max(h, nh)
    if 0 <= below_gap <= 2.5 * h and dx <= 0.5 * max(w, nw):
        return below_gap / h + 2 * dx / max(w, nw)
    return None


def parse_live_result(
    ocr_lines: Iterable[str | OcrEntry],
    boxes: Mapping[str, OcrBox] | None = None,
    *,
    expected_note_count: int | None = None,
) -> LiveResult:
    """Read a frame with all five numbered judgments. An expected count includes judged ticks."""
    entries: list[OcrEntry] = []
    for line in ocr_lines:
        text, box = (line, boxes.get(line) if boxes else None) if isinstance(line, str) else line
        entries.append((normalize("NFKC", text).strip().upper(), box))

    markers = {text.strip(" .。!！") for text, _ in entries}
    cleaned_buttons = {_clean_button_label(text) for text, _ in entries}
    joined = " ".join(text for text, _ in entries)
    if (markers & _NO_LIFE) or any(m in joined for m in _NO_LIFE):
        return LiveResult(state="no_life")
    if any(k in joined for k in ("是否从头开始演出", "從頭開始演出", "最初からやり直", "RESTART THE LIVE")) or (
        "确认" in markers and "算了" in cleaned_buttons and "重试" in cleaned_buttons
    ):
        return LiveResult(state="retry_confirm")
    if any(k in joined for k in ("要放弃并结束演出吗", "放棄並結束演出", "リタイアしますか", "QUIT THE LIVE")):
        return LiveResult(state="quit_confirm")
    if (markers & _PAUSE_MARKERS) or ("返回演出" in cleaned_buttons) or any(k in joined for k in ("演出已暂停", "演出已暫停")):
        return LiveResult(state="pause")
    if ("GET" in markers) and any(k in joined for k in ("点击关闭", "點擊關閉", "TAP TO CLOSE", "タップ")):
        return LiveResult(state="reward_get")
    if any(k in joined for k in ("可以在演出中游玩了", "可在演出中游玩", "可以在演出中遊玩", "プレイできるようになりました", "AVAILABLE IN LIVE")):
        return LiveResult(state="song_unlocked")
    if any(k in joined for k in ("开始下载新增数据", "開始下載新增資料", "追加データ", "DOWNLOAD NEW DATA", "ADDITIONAL DATA", "推荐您使用WIFI下载")):
        return LiveResult(state="download_confirm")
    if markers & _SETTINGS:
        return LiveResult(state="settings")

    values: dict[str, set[int]] = {}
    labels: list[tuple[str, OcrBox]] = []
    numbers: dict[OcrBox, int] = {}
    for text, box in entries:
        matches = list(_LABEL_FIRST.finditer(text))
        if matches and not _LABEL_FIRST.sub("", text).strip(" |"):
            for match in matches:
                label, number = match.groups()
                values.setdefault(_FIELDS[label], set()).add(int(number.replace(",", "")))
            continue
        reverse = _NUMBER_FIRST.fullmatch(text)
        if reverse:
            number, label = reverse.groups()
            values.setdefault(_FIELDS[label], set()).add(int(number.replace(",", "")))
        elif box is not None:
            if text in _FIELDS:
                labels.append((_FIELDS[text], box))
            elif re.fullmatch(_NUMBER, text):
                numbers[box] = int(text.replace(",", ""))

    proposed: dict[OcrBox, list[str]] = {}
    for name, label_box in labels:
        candidates = sorted(
            (cost, number_box)
            for number_box in numbers
            if (cost := _position_cost(label_box, number_box)) is not None
        )
        if candidates and (len(candidates) == 1 or candidates[0][0] != candidates[1][0]):
            proposed.setdefault(candidates[0][1], []).append(name)
    for number_box, names in proposed.items():
        if len(set(names)) == 1:
            values.setdefault(names[0], set()).add(numbers[number_box])

    counts = {name: next(iter(options)) for name, options in values.items() if len(options) == 1}
    if all(name in counts for name in _JUDGMENTS):
        total = sum(counts[name] for name in _JUDGMENTS)
        if total > 0:
            verified = expected_note_count is None or total == expected_note_count
            has_ap_banner = "ALL PERFECT" in joined
            has_fc_banner = "FULL COMBO" in joined
            banner_ap = True if (has_ap_banner and not has_fc_banner) else (False if has_fc_banner else None)
            return LiveResult(state="result", verified=verified, banner_ap=banner_ap, **counts)

    # Do not treat broken/incomplete judgment tables as rewards.
    has_any_judgment_label = any(
        any(tok == name.upper() or re.search(rf"\b{name.upper()}\b", tok) for name in _JUDGMENTS)
        for tok, _ in entries
    )
    if (
        not has_any_judgment_label
        and any(m in joined for m in ("游戏结果", "RESULT", "分數獎勵", "分数奖励", "成员EXP", "獲得的活動獎勵", "获得的活动奖励"))
        and (
            any(m in joined for m in ("分数奖励", "分數獎勵", "成员EXP", "獲得EXP", "获得EXP", "获得的活动奖励", "獲得的活動獎勵", "梦幻RANK"))
            or "下一步" in cleaned_buttons
            or ("步" in markers and any("下" in m for m in markers))
        )
    ):
        return LiveResult(state="result_rewards")

    diff_hits = {
        word
        for word in _DIFFICULTY_WORDS
        if any(re.search(rf"(?:^|\s){word}(?:\s+(?:CREATE|LV\.?\s*\d{{1,2}}|\d{{1,2}}))?$", m) for m in markers)
    }
    has_decide = any(b in cleaned_buttons for b in ("决定", "決定", "DECIDE", "CONFIRM", "START", "开始演出", "開始演出"))
    if ("达成奖励" in markers or "達成獎勵" in markers) and ("游玩次数" in joined or "遊玩次數" in joined):
        return LiveResult(state="reward_summary")
    if "LIVE PORTAL" in joined or ("个人演出" in joined and ("共同演出" in joined or "SOLO" in markers)):
        return LiveResult(state="live_portal")
    if (len(diff_hits) >= 3 and (has_decide or "最高得分" in joined or "搜索" in joined)) or (
        len(diff_hits) >= 2 and "搜索" in joined and ("按乐曲LV排序" in joined or "热门" in joined or "封面" in joined)
    ):
        return LiveResult(state="song_select")
    if len(diff_hits) == 1 and has_decide and "个人演出" not in joined:
        return LiveResult(state="team_confirm")
    if "个人演出" not in joined and has_decide and any(
        k in joined for k in ("小队总分", "推荐编队", "服装技能", "UNIT SCORE", "RECOMMENDATION", "OUTFIT SKILL", "CLEAR REQUIREMENTS")
    ):
        return LiveResult(state="team_confirm")
    if len(diff_hits) == 1 and "个人演出" not in joined and any(
        k in joined for k in ("领队", "推荐编队", "合计加成", "LEADER", "RECOMMENDATION", "UNIT SCORE")
    ):
        return LiveResult(state="team_confirm")

    has_score = any(re.fullmatch(rf"SCORE(?:\s+{_NUMBER})?", marker) for marker in markers)
    has_life = any(re.fullmatch(rf"LIFE(?:\s+{_NUMBER})?", marker) for marker in markers)
    if has_score and has_life:
        return LiveResult(state="live")
    if (markers & _LOADING_MARKERS) or any(k in joined for k in ("正在下载", "下载中", "DOWNLOADING")):
        return LiveResult(state="loading")
    return LiveResult(state="unknown")
