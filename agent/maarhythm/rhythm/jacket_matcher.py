"""Pure-NumPy Holodori jacket visual recognition and archive metadata loader."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
from typing import Any

import numpy as np


def resolve_holodori_data_dir() -> Path | None:
    """Locate bundled holodori common/data assets across runtime bundle and source repo."""
    cwd = Path.cwd()
    repo_root = Path(__file__).resolve().parents[3]
    candidates = (
        cwd / "resource" / "games" / "holodori" / "common" / "data",
        cwd / "assets" / "resource" / "games" / "holodori" / "common" / "data",
        repo_root / "assets" / "resource" / "games" / "holodori" / "common" / "data",
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


@lru_cache(maxsize=8)
def _load_archive_meta_cached(resolved_path: str) -> dict[str, dict[str, Any]]:
    payload = json.loads(Path(resolved_path).read_text(encoding="utf-8"))
    songs = payload.get("songs")
    return songs if isinstance(songs, dict) else {}


def load_holodori_archive_meta(data_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load derived archive song metadata JSON without desktop dependencies."""
    base = data_dir if data_dir is not None else resolve_holodori_data_dir()
    if base is None:
        return {}
    meta_path = base / "holodori_archive_meta.json"
    if not meta_path.is_file():
        return {}
    return _load_archive_meta_cached(str(meta_path.resolve()))


def _build_song_select_mask(grid: int = 16) -> np.ndarray:
    """Zero out overlaid rank badge, score pill, tag, and zoom icon on song-select jacket."""
    mask = np.ones((grid, grid), dtype=np.float32)
    r_half = grid // 2
    c_half = grid // 2
    r_top = max(1, (3 * grid) // 16)
    c_tag = max(1, (5 * grid) // 16)
    c_zoom = min(grid - 1, (13 * grid) // 16)
    mask[r_half:, :c_half] = 0.0
    mask[:r_top, :c_tag] = 0.0
    mask[:r_top, c_zoom:] = 0.0
    return mask


_SONG_SELECT_MASK_16 = _build_song_select_mask(16)


def _resize_bgr_to_rgb_grid(crop_bgr: np.ndarray, grid: int = 16) -> np.ndarray:
    """Area-average (or bilinear upsample) a BGR crop to (grid, grid, 3) float32 RGB in pure NumPy."""
    if crop_bgr.ndim != 3 or crop_bgr.shape[2] < 3:
        raise ValueError("Expected 3-channel BGR image crop")
    rgb = crop_bgr[:, :, 2::-1].astype(np.float32, copy=False)
    h, w = rgb.shape[:2]
    if h <= 0 or w <= 0:
        raise ValueError("Empty crop")

    if h >= grid and w >= grid:
        ys = np.linspace(0, h, grid + 1, dtype=np.intp)
        xs = np.linspace(0, w, grid + 1, dtype=np.intp)
        row_blocks = np.empty((grid, w, 3), dtype=np.float32)
        for r in range(grid):
            y0 = int(ys[r])
            y1 = max(y0 + 1, int(ys[r + 1]))
            row_blocks[r] = rgb[y0:y1].mean(axis=0)
        out = np.empty((grid, grid, 3), dtype=np.float32)
        for c in range(grid):
            x0 = int(xs[c])
            x1 = max(x0 + 1, int(xs[c + 1]))
            out[:, c] = row_blocks[:, x0:x1].mean(axis=1)
        return out

    y_coords = (np.arange(grid, dtype=np.float32) + 0.5) * (float(h) / float(grid)) - 0.5
    x_coords = (np.arange(grid, dtype=np.float32) + 0.5) * (float(w) / float(grid)) - 0.5
    y0 = np.clip(np.floor(y_coords).astype(np.intp), 0, h - 1)
    y1 = np.clip(y0 + 1, 0, h - 1)
    wy = np.clip(y_coords - y0, 0.0, 1.0)[:, None, None]
    x0 = np.clip(np.floor(x_coords).astype(np.intp), 0, w - 1)
    x1 = np.clip(x0 + 1, 0, w - 1)
    wx = np.clip(x_coords - x0, 0.0, 1.0)[None, :, None]

    top = rgb[y0][:, x0] * (1.0 - wx) + rgb[y0][:, x1] * wx
    bot = rgb[y1][:, x0] * (1.0 - wx) + rgb[y1][:, x1] * wx
    return top * (1.0 - wy) + bot * wy


def _normalized_masked_batch(descriptors: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """Flatten descriptors over active mask cells and normalize each item to zero-mean unit norm."""
    n, g1, g2, c = descriptors.shape
    if mask is not None:
        if mask.shape != (g1, g2):
            raise ValueError(f"Mask shape {mask.shape} does not match descriptor grid {(g1, g2)}")
        active = mask.reshape(-1) > 0.0
        flat = descriptors.reshape(n, g1 * g2, c)[:, active, :].reshape(n, -1).astype(np.float32, copy=False)
    else:
        flat = descriptors.reshape(n, -1).astype(np.float32, copy=False)
    centered = flat - flat.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(centered, axis=1, keepdims=True)
    norms = np.where(norms > 1e-6, norms, 1.0)
    return centered / norms


@dataclass(frozen=True)
class JacketMatch:
    song_id: str
    score: float
    margin: float
    roi_name: str
    second_song_id: str | None = None
    ambiguous_ids: tuple[str, ...] = ()

    @property
    def is_ambiguous(self) -> bool:
        return len(self.ambiguous_ids) > 1


@lru_cache(maxsize=4)
def _load_jacket_index_cached(resolved_path: str) -> JacketIndex:
    with np.load(resolved_path, allow_pickle=False) as data:
        song_ids = tuple(str(x) for x in data["song_ids"].tolist())
        descriptors = np.asarray(data["descriptors"], dtype=np.float32)
        sha256 = tuple(str(x) for x in data["sha256"].tolist()) if "sha256" in data else ()
    return JacketIndex(song_ids=song_ids, descriptors=descriptors, sha256=sha256)


class JacketIndex:
    """Compressed RGB descriptor index for fast offline song-jacket identification."""

    def __init__(
        self,
        song_ids: tuple[str, ...] | list[str],
        descriptors: np.ndarray,
        sha256: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.song_ids = tuple(str(s) for s in song_ids)
        self.descriptors = np.asarray(descriptors, dtype=np.float32)
        if self.descriptors.ndim != 4 or self.descriptors.shape[0] != len(self.song_ids):
            raise ValueError("Jacket descriptors must have shape (N, grid, grid, 3)")
        self.grid_size = int(self.descriptors.shape[1])
        self.sha256 = tuple(str(x) for x in sha256) if sha256 else ("",) * len(self.song_ids)
        self._id_to_idx = {sid: idx for idx, sid in enumerate(self.song_ids)}
        self._default_mask = (
            _SONG_SELECT_MASK_16 if self.grid_size == 16 else _build_song_select_mask(self.grid_size)
        )
        self._full_mat = _normalized_masked_batch(self.descriptors, None)
        self._song_select_mat = _normalized_masked_batch(self.descriptors, self._default_mask)

    @classmethod
    def load(cls, path: Path | None = None) -> JacketIndex | None:
        """Load compressed holodori_jackets.npz from explicit path or resource data dir."""
        if path is None:
            data_dir = resolve_holodori_data_dir()
            if data_dir is None:
                return None
            path = data_dir / "holodori_jackets.npz"
        if not path.is_file():
            return None
        return _load_jacket_index_cached(str(path.resolve()))

    def match_crop(
        self,
        crop_bgr: np.ndarray,
        *,
        allowed_ids: set[str] | None = None,
        mask: np.ndarray | None = None,
        roi_name: str = "crop",
        min_score: float = 0.72,
        min_margin: float = 0.14,
    ) -> JacketMatch | None:
        """Match one cropped BGR jacket against indexed songs (respecting occlusion mask & ties)."""
        if not self.song_ids:
            return None
        if allowed_ids is not None:
            indices = [self._id_to_idx[sid] for sid in sorted(allowed_ids) if sid in self._id_to_idx]
            if not indices:
                return None
        else:
            indices = list(range(len(self.song_ids)))

        query_grid = _resize_bgr_to_rgb_grid(crop_bgr, self.grid_size)[None, :, :, :]
        q_vec = _normalized_masked_batch(query_grid, mask)[0]

        if mask is None:
            cand_mat = self._full_mat[indices]
        elif mask is self._default_mask:
            cand_mat = self._song_select_mat[indices]
        else:
            cand_mat = _normalized_masked_batch(self.descriptors[indices], mask)

        scores = cand_mat @ q_vec
        order = np.argsort(-scores)
        best_pos = int(order[0])
        best_idx = indices[best_pos]
        top1_score = float(scores[best_pos])
        if top1_score < min_score:
            return None

        second_idx = indices[int(order[1])] if len(order) > 1 else None
        second_score = float(scores[int(order[1])]) if len(order) > 1 else 0.0
        second_id = self.song_ids[second_idx] if second_idx is not None else None
        margin = top1_score - second_score

        top_sha = self.sha256[best_idx]
        tied = [
            self.song_ids[indices[int(pos)]]
            for pos in order
            if float(scores[int(pos)]) >= top1_score - 0.02
            or (top_sha and self.sha256[indices[int(pos)]] == top_sha)
        ]
        if len(tied) > 1:
            return JacketMatch(
                song_id=self.song_ids[best_idx],
                score=top1_score,
                margin=margin,
                roi_name=roi_name,
                second_song_id=second_id,
                ambiguous_ids=tuple(dict.fromkeys(tied)),
            )

        if len(order) > 1 and margin < min_margin:
            return None

        return JacketMatch(
            song_id=self.song_ids[best_idx],
            score=top1_score,
            margin=margin,
            roi_name=roi_name,
            second_song_id=second_id,
        )

    def recognize_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        screen_state: str = "unknown",
        allowed_ids: set[str] | None = None,
    ) -> JacketMatch | None:
        """Locate and match jacket thumbnails across song_select (16:9/20:9) and result screens."""
        if frame_bgr is None or not hasattr(frame_bgr, "shape") or frame_bgr.ndim < 3 or frame_bgr.shape[2] < 3:
            return None
        h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        if h < 120 or w < 200:
            return None

        rois: list[tuple[str, float, float, float, float, np.ndarray | None]] = []
        if screen_state in ("song_select", "unknown"):
            side = 0.542 * h
            y0 = 0.162 * h
            rois.extend(
                [
                    ("song_select_wide", y0, y0 + side, w - 0.212 * h - side, w - 0.212 * h, self._default_mask),
                    ("song_select_16_9", y0, y0 + side, w - 0.150 * h - side, w - 0.150 * h, self._default_mask),
                    ("song_select_center", y0, y0 + side, 0.5 * w + 0.360 * h, 0.5 * w + 0.360 * h + side, self._default_mask),
                ]
            )
        if screen_state in ("result", "result_rewards", "unknown"):
            side = 0.160 * h
            y0 = 0.790 * h
            rois.extend(
                [
                    ("result_wide", y0, y0 + side, 0.5 * w - 0.745 * h, 0.5 * w - 0.745 * h + side, None),
                    ("result_16_9", y0, y0 + side, 0.045 * w, 0.045 * w + side, None),
                ]
            )

        best_unambiguous: JacketMatch | None = None
        best_ambiguous: JacketMatch | None = None
        for roi_name, fy0, fy1, fx0, fx1, mask in rois:
            y0_i = max(0, min(h - 1, int(round(fy0))))
            y1_i = max(0, min(h, int(round(fy1))))
            x0_i = max(0, min(w - 1, int(round(fx0))))
            x1_i = max(0, min(w, int(round(fx1))))
            if (y1_i - y0_i) < 24 or (x1_i - x0_i) < 24:
                continue
            crop = frame_bgr[y0_i:y1_i, x0_i:x1_i]
            match = self.match_crop(crop, allowed_ids=allowed_ids, mask=mask, roi_name=roi_name)
            if match is None:
                continue
            rank = match.score + 0.5 * max(0.0, match.margin)
            if not match.is_ambiguous:
                if best_unambiguous is None or rank > (best_unambiguous.score + 0.5 * max(0.0, best_unambiguous.margin)):
                    best_unambiguous = match
            else:
                if best_ambiguous is None or match.score > best_ambiguous.score:
                    best_ambiguous = match

        return best_unambiguous if best_unambiguous is not None else best_ambiguous
