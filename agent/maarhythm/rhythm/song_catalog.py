"""Installed chart titles shared by the picker and conservative OCR recognition."""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass
from collections.abc import Iterable
from difflib import SequenceMatcher

from maarhythm.config.models import GameId
from maarhythm.rhythm.chart_cache import ChartRepository
from maarhythm.rhythm.jacket_matcher import JacketIndex, load_holodori_archive_meta

DIFFICULTIES = ("easy", "normal", "hard", "expert", "special", "master")
OcrBox = tuple[int, int, int, int]
OcrEntry = tuple[str, OcrBox | None]


_KANJI_VARIANT_MAP = str.maketrans(
    "霊戦夢悪桜龍剣楽駅黒変続響輝撃輪涙嘘絵恋関気昼辺覚伝広実満読鉄転願誰絶対脳風飛馬鳥魚鳴麗華闇",
    "灵战梦恶樱龙剑乐站黑变续响辉击轮泪嘘绘恋关气昼边觉传广实满读铁转愿谁绝对脑风飞马鸟鱼鸣丽华暗",
)


def _normalized(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).translate(_KANJI_VARIANT_MAP).casefold()
    return "".join(char for char in folded if char.isalnum())


@dataclass(frozen=True)
class ChartChoice:
    song_id: str
    difficulty: str
    title: str
    level: str = ""
    aliases: tuple[str, ...] = ()
    title_en: str = ""
    artist: str = ""

    @property
    def label(self) -> str:
        display = self.title
        if self.title_en and _normalized(self.title_en) != _normalized(self.title):
            display = f"{self.title} / {self.title_en}"
        if self.artist:
            display = f"{display} · {self.artist}"
        return f"{self.difficulty.upper()} {self.level} · {display} · {self.song_id}".replace("  ·", " ·")


class SongCatalog:
    def __init__(self, choices: Iterable[ChartChoice], *, game: GameId | None = None) -> None:
        self.game = game
        self.choices = tuple(sorted(choices, key=lambda item: (item.song_id, DIFFICULTIES.index(item.difficulty))))

    @classmethod
    def load(cls, repository: ChartRepository, game: GameId) -> SongCatalog:
        metadata: dict[str, dict[str, str]] = {}
        folders = repository.chart_directories(game)
        for folder in reversed(folders):
            path = folder / "catalog.csv"
            if path.is_file():
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    for row in csv.DictReader(stream):
                        song_id = row.get("song_id", "")
                        if song_id:
                            metadata[song_id] = row
        archive_meta = load_holodori_archive_meta() if game == GameId.HOLODORI else {}
        installed: dict[tuple[str, str], ChartChoice] = {}
        for folder in reversed(folders):
            for path in sorted(folder.glob("*_*.json")):
                song_id, _, difficulty = path.stem.rpartition("_")
                if difficulty not in DIFFICULTIES or song_id.casefold() == "demo_song":
                    continue
                row = metadata.get(song_id, {})
                title_en = (row.get("title_en") or "").strip()
                artist = (row.get("artist") or "").strip()
                raw_aliases: list[str] = []
                for field in ("title_ja", "title_en", "title"):
                    val = (row.get(field) or "").strip()
                    if val and val not in raw_aliases:
                        raw_aliases.append(val)
                for extra in (row.get("aliases") or "").split("|"):
                    val = extra.strip()
                    if val and val not in raw_aliases:
                        raw_aliases.append(val)
                if archive_meta:
                    arch_row = archive_meta.get(song_id, {})
                    for val in arch_row.get("aliases") or ():
                        cleaned = str(val).strip()
                        if cleaned and cleaned not in raw_aliases:
                            raw_aliases.append(cleaned)
                primary = raw_aliases[0] if raw_aliases else song_id
                installed[song_id, difficulty] = ChartChoice(
                    song_id,
                    difficulty,
                    primary,
                    row.get(f"{difficulty}_level", ""),
                    tuple(raw_aliases),
                    title_en=title_en,
                    artist=artist,
                )
        return cls(installed.values(), game=game)

    def get(self, song_id: str, difficulty: str) -> ChartChoice | None:
        return next((item for item in self.choices if (item.song_id, item.difficulty) == (song_id, difficulty)), None)

    def _match_texts(self, texts: Iterable[str]) -> set[str]:
        lines = [_normalized(text) for text in texts if text.strip()]
        # Joining adjacent fragments handles titles wrapped onto two or three OCR lines.
        fragments = lines + ["".join(lines[index:index + count]) for count in (2, 3) for index in range(len(lines) - count + 1)]
        candidates_by_song: dict[str, tuple[str, ...]] = {}
        for item in self.choices:
            if item.song_id in candidates_by_song:
                continue
            forms = item.aliases or (item.title,)
            norms = tuple(dict.fromkeys(_normalized(form) for form in forms if _normalized(form)))
            candidates_by_song[item.song_id] = norms
        found: set[str] = set()
        for fragment in fragments:
            exact = {
                song
                for song, norms in candidates_by_song.items()
                if fragment in norms or fragment == _normalized(song)
            }
            if exact:
                found.update(exact)
                continue
            # Long complete titles may have an OCR difficulty/level or favorite glyph attached.
            matches = [
                (song, norm)
                for song, norms in candidates_by_song.items()
                for norm in norms
                if len(norm) >= 6 and norm in fragment
            ]
            for song, norm in matches:
                if not any(norm != other and norm in other for _, other in matches):
                    found.add(song)
        return found

    def recognize_song(
        self,
        texts: Iterable[str | OcrEntry],
        *,
        frame_shape: tuple[int, int] = (720, 1600),
    ) -> str | None:
        items = list(texts)
        entries: list[OcrEntry] = [
            (item, None) if isinstance(item, str) else item for item in items
        ]
        found = self._match_texts(text for text, _ in entries)
        if len(found) > 1 and any(box is not None for _, box in entries):
            frame_h, frame_w = frame_shape
            # Prefer highlighted Song Select card (left-mid band), top header (Team Confirm), or bottom Result banner.
            priority_zones = (
                lambda bx: 0.08 * frame_w <= (bx[0] + bx[2] / 2) <= 0.48 * frame_w and 0.35 * frame_h <= (bx[1] + bx[3] / 2) <= 0.67 * frame_h,
                lambda bx: (bx[1] + bx[3] / 2) <= 0.16 * frame_h,
                lambda bx: (bx[1] + bx[3] / 2) >= 0.78 * frame_h and (bx[0] + bx[2] / 2) <= 0.50 * frame_w,
            )
            for in_zone in priority_zones:
                zoned = [text for text, box in entries if box is not None and in_zone(box)]
                zoned_hits = self._match_texts(zoned)
                if len(zoned_hits) == 1:
                    return next(iter(zoned_hits))
        if len(found) > 1:
            raise ValueError("画面包含多首曲目，无法确定当前选中哪首。请在任务设置中搜索并选择具体谱面，或进入只显示一首歌的开歌确认页再识别。")
        return next(iter(found), None)

    def visible_song_list_rows(
        self,
        entries: Iterable[str | OcrEntry],
        frame_shape: tuple[int, int] = (720, 1600),
    ) -> tuple[tuple[str, tuple[int, int]], ...]:
        """Return ordered ((song_id, (cx, cy)), ...) visible in the left Song Select list."""
        frame_h, frame_w = frame_shape
        rows: list[tuple[int, str, tuple[int, int]]] = []
        seen: set[str] = set()
        for item in entries:
            if isinstance(item, str):
                continue
            text, box = item
            if box is None or len(box) != 4 or min(box[2], box[3]) <= 0:
                continue
            cx = box[0] + box[2] / 2.0
            cy = box[1] + box[3] / 2.0
            if not (0.06 * frame_w <= cx <= 0.50 * frame_w and 0.05 * frame_h <= cy <= 0.94 * frame_h):
                continue
            hits = self._match_texts([text])
            if len(hits) != 1:
                continue
            sid = next(iter(hits))
            if sid in seen:
                continue
            seen.add(sid)
            rows.append((int(round(cy)), sid, (int(round(cx)), int(round(cy)))))
        rows.sort(key=lambda row: row[0])
        return tuple((sid, pt) for _, sid, pt in rows)

    def locate_song_list_row(
        self,
        entries: Iterable[str | OcrEntry],
        song_id: str,
        frame_shape: tuple[int, int] = (720, 1600),
    ) -> tuple[int, int] | None:
        """Locate the clickable center of a target song_id row in the visible Song Select list."""
        items = list(entries)
        for sid, pt in self.visible_song_list_rows(items, frame_shape=frame_shape):
            if sid == song_id:
                return pt
        # Fallback for split OCR boxes or minor 1-2 char PPOCR typos on long non-ASCII/localized titles.
        target_norms = tuple(dict.fromkeys(
            _normalized(form)
            for item in self.choices
            if item.song_id == song_id
            for form in (item.aliases or (item.title,))
            if len(_normalized(form)) >= 6
        ))
        if not target_norms:
            return None
        frame_h, frame_w = frame_shape
        candidates: list[tuple[float, float, str]] = []
        for item in items:
            if isinstance(item, str):
                continue
            text, box = item
            if box is None or len(box) != 4 or min(box[2], box[3]) <= 0:
                continue
            cx = box[0] + box[2] / 2.0
            cy = box[1] + box[3] / 2.0
            if not (0.06 * frame_w <= cx <= 0.50 * frame_w and 0.05 * frame_h <= cy <= 0.94 * frame_h):
                continue
            candidates.append((cy, cx, str(text)))
        candidates.sort(key=lambda row: (row[0], row[1]))
        frags: list[tuple[float, float, float, str]] = []
        for i, (cy, cx, text) in enumerate(candidates):
            n1 = _normalized(text)
            if len(n1) >= 5:
                frags.append((1.0, cy, cx, n1))
            if i + 1 < len(candidates) and abs(candidates[i + 1][0] - cy) <= 0.045 * frame_h:
                n2 = _normalized(text + candidates[i + 1][2])
                if len(n2) >= 6:
                    frags.append((0.99, (cy + candidates[i + 1][0]) / 2.0, (cx + candidates[i + 1][1]) / 2.0, n2))
        best_score = 0.0
        best_pt: tuple[int, int] | None = None
        for _, cy, cx, frag in frags:
            for norm in target_norms:
                if norm in frag:
                    return (int(round(cx)), int(round(cy)))
                if abs(len(frag) - len(norm)) <= max(4, len(norm) // 3):
                    score = SequenceMatcher(None, frag, norm).ratio()
                    if score >= 0.80 and score > best_score:
                        best_score = score
                        best_pt = (int(round(cx)), int(round(cy)))
        return best_pt

    def resolve_song_token(self, token: str) -> str | None:
        """Resolve a user-supplied song ID or title token to an installed catalog song_id."""
        cleaned = token.strip()
        if not cleaned:
            return None
        by_id = {c.song_id.casefold(): c.song_id for c in self.choices}
        if cleaned.casefold() in by_id:
            return by_id[cleaned.casefold()]
        hits = self._match_texts([cleaned])
        if len(hits) == 1:
            return next(iter(hits))
        norm_tok = _normalized(cleaned)
        if not norm_tok:
            return None
        partial = {
            c.song_id
            for c in self.choices
            if norm_tok in _normalized(c.title)
            or (c.title_en and norm_tok in _normalized(c.title_en))
            or any(norm_tok in _normalized(a) for a in c.aliases)
        }
        if len(partial) == 1:
            return next(iter(partial))
        return None

    def _is_song_select_highlight(
        self,
        entries: list[OcrEntry],
        song_id: str,
        frame_shape: tuple[int, int],
    ) -> bool:
        frame_h, frame_w = frame_shape
        highlighted = [
            text
            for text, box in entries
            if box is not None
            and 0.08 * frame_w <= (box[0] + box[2] / 2) <= 0.48 * frame_w
            and 0.35 * frame_h <= (box[1] + box[3] / 2) <= 0.67 * frame_h
        ]
        return song_id in self._match_texts(highlighted)

    def recognize_song_with_frame(
        self,
        texts: Iterable[str | OcrEntry],
        frame_bgr: object | None = None,
        *,
        screen_state: str = "unknown",
        jacket_index: JacketIndex | None = None,
    ) -> tuple[str | None, str]:
        """Fuse OCR song matching with visual jacket recognition (returns (song_id, source))."""
        entries: list[OcrEntry] = [
            (item, None) if isinstance(item, str) else item for item in texts
        ]
        if frame_bgr is not None and hasattr(frame_bgr, "shape"):
            shape = getattr(frame_bgr, "shape")
            frame_shape = (int(shape[0]), int(shape[1]))
        else:
            frame_shape = (720, 1600)

        ocr_id: str | None = None
        ocr_error: ValueError | None = None
        try:
            ocr_id = self.recognize_song(entries, frame_shape=frame_shape)
        except ValueError as exc:
            ocr_error = exc

        jmatch = None
        if frame_bgr is not None and (jacket_index is not None or self.game == GameId.HOLODORI):
            idx = jacket_index if jacket_index is not None else JacketIndex.load()
            if idx is not None:
                installed_ids = {item.song_id for item in self.choices}
                jmatch = idx.recognize_frame(
                    frame_bgr,  # type: ignore[arg-type]
                    screen_state=screen_state,
                    allowed_ids=installed_ids,
                )

        if jmatch is not None and not jmatch.is_ambiguous:
            if ocr_id == jmatch.song_id:
                return ocr_id, "ocr+jacket"
            if ocr_id is None:
                return jmatch.song_id, "jacket"
            if (
                screen_state == "song_select"
                and jmatch.score >= 0.78
                and jmatch.margin >= 0.18
                and not self._is_song_select_highlight(entries, ocr_id, frame_shape)
            ):
                return jmatch.song_id, "jacket"
            raise ValueError(
                f"画面曲绘识别为 {jmatch.song_id}，与文字识别 {ocr_id} 不一致。请手动选择具体谱面，或进入只显示一首歌的开歌确认页重试。"
            )

        if jmatch is not None and jmatch.is_ambiguous:
            if ocr_id is not None and ocr_id in jmatch.ambiguous_ids:
                return ocr_id, "ocr+jacket"
            if ocr_id is not None:
                return ocr_id, "ocr"
            raise ValueError(
                f"画面曲绘同时匹配多首相同封面曲目（{' / '.join(jmatch.ambiguous_ids)}），请在曲目选择中手动指定具体谱面。"
            )

        if ocr_id is not None:
            return ocr_id, "ocr"
        if ocr_error is not None:
            raise ocr_error
        return None, "none"


def song_select_difficulty_point(
    frame_shape: tuple[int, int],
    difficulty: str,
    entries: Iterable[OcrEntry] = (),
) -> tuple[int, int]:
    """Compute click coordinates for a difficulty pill on Holodori song_select."""
    h, w = int(frame_shape[0]), int(frame_shape[1])
    diff_norm = difficulty.strip().lower()
    offsets = {"easy": 480.0, "normal": 390.0, "hard": 300.0, "expert": 210.0}
    scale = min(h / 720.0, w / 1280.0)
    y_origin = 0.5 * (h - 720.0 * scale)
    decide_cx: float | None = None
    for text, box in entries:
        if box is None or len(box) != 4 or min(box[2], box[3]) <= 0:
            continue
        cleaned = _normalized(text)
        if any(tok in cleaned for tok in ("决定", "決定", "decide")):
            cx = box[0] + box[2] / 2.0
            cy = box[1] + box[3] / 2.0
            if cx >= 0.70 * w and cy >= 0.72 * h:
                decide_cx = cx
                break
    if decide_cx is None:
        decide_cx = w - 127.0 * scale
    offset_left = offsets.get(diff_norm, 210.0)
    return (
        max(0, min(w - 1, int(round(decide_cx - offset_left * scale)))),
        max(0, min(h - 1, int(round(y_origin + 620.0 * scale)))),
    )


def _detect_song_select_difficulty_pill(
    frame_bgr: object | None,
    entries: Iterable[OcrEntry] = (),
) -> str | None:
    """Detect the white-highlighted difficulty slot on Holodori song_select in pure NumPy."""
    if frame_bgr is None or not hasattr(frame_bgr, "shape") or not hasattr(frame_bgr, "__getitem__"):
        return None
    shape = getattr(frame_bgr, "shape")
    if len(shape) < 3 or int(shape[2]) < 3:
        return None
    h, w = int(shape[0]), int(shape[1])
    if h < 120 or w < 200:
        return None

    import numpy as np

    if not isinstance(frame_bgr, np.ndarray):
        return None

    scale = min(h / 720.0, w / 1280.0)
    y_origin = 0.5 * (h - 720.0 * scale)
    decide_cx: float | None = None
    for text, box in entries:
        if box is None or len(box) != 4 or min(box[2], box[3]) <= 0:
            continue
        cleaned = _normalized(text)
        if any(tok in cleaned for tok in ("决定", "決定", "decide")):
            cx = box[0] + box[2] / 2.0
            cy = box[1] + box[3] / 2.0
            if cx >= 0.70 * w and cy >= 0.72 * h:
                decide_cx = cx
                break
    if decide_cx is None:
        decide_cx = w - 127.0 * scale

    y0 = max(0, min(h - 1, int(round(y_origin + 585.0 * scale))))
    y1 = max(y0 + 1, min(h, int(round(y_origin + 655.0 * scale))))
    half_slot = 42.0 * scale
    scores: list[tuple[float, str]] = []
    for diff_name, offset_left in (("easy", 480.0), ("normal", 390.0), ("hard", 300.0), ("expert", 210.0), ("create", 130.0)):
        cx = decide_cx - offset_left * scale
        x0 = max(0, int(round(cx - half_slot)))
        x1 = min(w, int(round(cx + half_slot)))
        if x1 - x0 < 8 or y1 - y0 < 8:
            scores.append((0.0, diff_name))
            continue
        roi = frame_bgr[y0:y1, x0:x1]
        b = roi[:, :, 0].astype(np.int16, copy=False)
        g = roi[:, :, 1].astype(np.int16, copy=False)
        r = roi[:, :, 2].astype(np.int16, copy=False)
        cmax = np.maximum(np.maximum(b, g), r)
        cmin = np.minimum(np.minimum(b, g), r)
        white = (b >= 225) & (g >= 225) & (r >= 225) & ((cmax - cmin) <= 30)
        scores.append((float(white.mean()), diff_name))

    scores.sort(key=lambda pair: pair[0], reverse=True)
    if len(scores) < 2:
        return None
    best_frac, best_diff = scores[0]
    second_frac, _ = scores[1]
    if best_frac >= 0.24 and best_frac >= 2.2 * max(0.01, second_frac) and (best_frac - second_frac) >= 0.14:
        return best_diff
    return None


def recognize_difficulty(
    texts: Iterable[str | OcrEntry],
    *,
    frame_bgr: object | None = None,
    screen_state: str = "unknown",
) -> str | None:
    entries: list[OcrEntry] = [(item, None) if isinstance(item, str) else item for item in texts]
    if frame_bgr is not None and screen_state == "song_select":
        visual_diff = _detect_song_select_difficulty_pill(frame_bgr, entries)
        if visual_diff is not None:
            return visual_diff

    aliases = {"简单": "easy", "普通": "normal", "困难": "hard", "专家": "expert", "エキスパート": "expert"}
    normalized_lines = [unicodedata.normalize("NFKC", text).strip().casefold() for text, _ in entries]
    found: set[str] = set()
    for text in normalized_lines:
        if text in aliases:
            found.add(aliases[text])
        for word in re.findall(r"(?<![a-z])(easy|normal|hard|expert|special|master)(?=(?:\s*\d|\b))", text):
            found.add(word)
    if not found:
        for text in normalized_lines:
            tail = re.search(r"\s(easy|normal|hard|expert|special|master)(?:\s*(?:lv\.?\s*)?\d{1,2})?$", text)
            if tail:
                found.add(tail[1])

    if len(found) == 1:
        return next(iter(found))
    if frame_bgr is not None:
        return _detect_song_select_difficulty_pill(frame_bgr, entries)
    return None
