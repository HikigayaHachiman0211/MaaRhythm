"""Core typed data models for MaaRhythm configuration and calibration (stdlib-only)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from maarhythm.config.serialization import (
    JsonModelMixin,
    require_ge,
    require_non_empty,
    require_range,
)


class GameId(str, Enum):
    """Supported rhythm games."""

    BANDORI = "bandori"
    OURNOTES = "ournotes"
    HOLODORI = "holodori"


class LocaleId(str, Enum):
    """Supported UI/OCR locales."""

    ZH_CN = "zh_cn"
    JA_JP = "ja_jp"


class PlayMode(str, Enum):
    """Auto-play timing/precision profile."""

    STRICT_AP = "strict_ap"
    HUMANIZED_FC = "humanized_fc"


class TouchActionKind(str, Enum):
    """Atomic multi-touch controller event kinds."""

    DOWN = "down"
    MOVE = "move"
    UP = "up"


class InputMode(str, Enum):
    """Active live gameplay input backend."""

    TOUCH = "touch"
    KEYBOARD = "keyboard"


class KeyActionKind(str, Enum):
    """Atomic keyboard event kinds."""

    DOWN = "down"
    UP = "up"


ANDROID_KEYCODE_BACK = 4
VK_ESCAPE = 0x1B

_NAMED_VK_CODES: dict[str, int] = {
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "ESC": VK_ESCAPE,
    "ESCAPE": VK_ESCAPE,
    "SPACE": 0x20,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "SEMICOLON": 0xBA,
    "OEM_1": 0xBA,
    ";": 0xBA,
    "COMMA": 0xBC,
    "OEM_COMMA": 0xBC,
    ",": 0xBC,
    "PERIOD": 0xBE,
    "OEM_PERIOD": 0xBE,
    ".": 0xBE,
    "SLASH": 0xBF,
    "OEM_2": 0xBF,
    "/": 0xBF,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}


def parse_key_token(token: str | int) -> int:
    """Parse a human-readable key token or integer/hex VK code into a Win32 VK int."""
    if isinstance(token, bool):
        raise ValueError(f"Invalid key token: {token!r}")
    if isinstance(token, int):
        require_range(token, 1, 254, "vk_code")
        return token

    text = str(token).strip().upper()
    if not text:
        raise ValueError("Key token cannot be empty")
    if len(text) == 1 and ("A" <= text <= "Z" or "0" <= text <= "9"):
        return ord(text)
    if text in _NAMED_VK_CODES:
        return _NAMED_VK_CODES[text]
    if text.startswith("0X"):
        try:
            code = int(text, 16)
        except ValueError as exc:
            raise ValueError(f"Invalid hex virtual-key token: {token!r}") from exc
        require_range(code, 1, 254, "vk_code")
        return code
    if text.isdigit():
        code = int(text, 10)
        require_range(code, 1, 254, "vk_code")
        return code
    raise ValueError(f"Unsupported key token: {token!r}")


def parse_key_spec(
    spec: str | list[str | int] | tuple[str | int, ...],
) -> tuple[int, ...]:
    """Parse comma/whitespace separated key names or VK codes into an ordered VK tuple."""
    if isinstance(spec, str):
        raw = spec.strip()
        if not raw:
            raise ValueError("Key spec string cannot be empty")
        tokens: list[str | int] = [
            part.strip()
            for part in (raw.split(",") if "," in raw else raw.split())
            if part.strip()
        ]
    else:
        tokens = list(spec)

    if not tokens:
        raise ValueError("Key spec produced no key tokens")
    return tuple(parse_key_token(tok) for tok in tokens)


@dataclass
class KeyboardMapping(JsonModelMixin):
    """Win32 PC 6-lane keyboard layout and key timing parameters."""

    lane_keys: tuple[int, ...] = (0x53, 0x44, 0x46, 0x4A, 0x4B, 0x4C)
    tap_hold_ms: float = 28.0
    flick_stagger_ms: float = 18.0
    flick_neighbor_hold_ms: float = 24.0
    slide_overlap_ms: float = 12.0
    back_vk_code: int = VK_ESCAPE

    def __post_init__(self) -> None:
        self.lane_keys = tuple(parse_key_token(k) for k in self.lane_keys)
        require_range(len(self.lane_keys), 1, 16, "len(lane_keys)")
        if len(set(self.lane_keys)) != len(self.lane_keys):
            raise ValueError("Duplicate virtual-key codes are not allowed in lane_keys")
        require_range(self.tap_hold_ms, 8.0, 150.0, "tap_hold_ms")
        require_range(self.flick_stagger_ms, 4.0, 80.0, "flick_stagger_ms")
        require_range(self.flick_neighbor_hold_ms, 8.0, 120.0, "flick_neighbor_hold_ms")
        require_range(self.slide_overlap_ms, 0.0, 60.0, "slide_overlap_ms")
        self.back_vk_code = parse_key_token(self.back_vk_code)

    @classmethod
    def from_key_spec(
        cls,
        spec: str | list[str | int] | tuple[str | int, ...],
        **kwargs: Any,
    ) -> "KeyboardMapping":
        """Construct KeyboardMapping from a comma/whitespace key string or list."""
        return cls(lane_keys=parse_key_spec(spec), **kwargs)


@dataclass
class SafetyPolicy(JsonModelMixin):
    """Unattended confirmation & paid-currency guard policy."""

    auto_confirm_download: bool = True
    auto_unlock_fragment_story: bool = True
    pause_on_paid_or_gacha: bool = True
    stuck_frame_limit: int = 8

    def __post_init__(self) -> None:
        require_range(self.stuck_frame_limit, 2, 100, "stuck_frame_limit")


@dataclass
class HumanizationConfig(JsonModelMixin):
    """Bounded jitter configuration for humanized FC playback."""

    enabled: bool = False
    timing_jitter_ms: float = 0.0
    position_jitter_px: int = 0
    seed: int | None = None

    def __post_init__(self) -> None:
        require_range(self.timing_jitter_ms, 0.0, 35.0, "timing_jitter_ms")
        require_range(self.position_jitter_px, 0, 25, "position_jitter_px")


@dataclass
class LaneGeometry(JsonModelMixin):
    """Normalized 1280x720 highway geometry for perspective sync and lane mapping."""

    lane_count: int
    lane_left_x: float
    lane_right_x: float
    judgment_y: float
    spawn_y: float
    screen_width: int = 1280
    screen_height: int = 720
    perspective_exponent: float = 1.6
    flick_distance_px: int = 110
    flick_duration_ms: int = 40

    def __post_init__(self) -> None:
        require_ge(self.screen_width, 320, "screen_width")
        require_ge(self.screen_height, 240, "screen_height")
        require_range(self.lane_count, 1, 16, "lane_count")
        require_ge(self.lane_left_x, 0.0, "lane_left_x")
        if self.lane_right_x <= self.lane_left_x:
            raise ValueError("lane_right_x must be greater than lane_left_x")
        require_ge(self.spawn_y, 0.0, "spawn_y")
        if self.judgment_y <= self.spawn_y:
            raise ValueError("judgment_y must be greater than spawn_y")
        require_range(
            self.perspective_exponent,
            0.2,
            4.0,
            "perspective_exponent",
            low_inclusive=False,
        )
        require_range(self.flick_distance_px, 20, 360, "flick_distance_px")
        require_range(self.flick_duration_ms, 15, 200, "flick_duration_ms")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LaneGeometry":
        """Construct LaneGeometry cleanly from a JSON dict."""
        return cls(
            screen_width=int(data.get("screen_width", 1280)),
            screen_height=int(data.get("screen_height", 720)),
            lane_count=int(data["lane_count"]),
            lane_left_x=float(data["lane_left_x"]),
            lane_right_x=float(data["lane_right_x"]),
            judgment_y=float(data["judgment_y"]),
            spawn_y=float(data["spawn_y"]),
            perspective_exponent=float(data.get("perspective_exponent", 1.6)),
            flick_distance_px=int(data.get("flick_distance_px", 110)),
            flick_duration_ms=int(data.get("flick_duration_ms", 40)),
        )

    def lane_width(self) -> float:
        """Return pixel width of a single lane at the judgment line."""
        return (self.lane_right_x - self.lane_left_x) / float(self.lane_count)

    def lane_center_x(self, lane_index: float) -> int:
        """Map a 0-based (possibly fractional) lane index to clamped screen X pixel."""
        raw_x = self.lane_left_x + (lane_index + 0.5) * self.lane_width()
        return max(0, min(self.screen_width - 1, int(round(raw_x))))

    def judgment_point(self, lane_index: float) -> tuple[int, int]:
        """Return clamped (x, y) judgment target for a lane index."""
        x = self.lane_center_x(lane_index)
        y = max(0, min(self.screen_height - 1, int(round(self.judgment_y))))
        return x, y


@dataclass
class DeviceCalibrationProfile(JsonModelMixin):
    """Persisted per-device, per-game timing offset and calibrated lane geometry."""

    profile_id: str
    game: GameId
    lane_geometry: LaneGeometry
    device_serial: str = "default"
    offset_ms: float = 0.0
    ema_alpha: float = 0.35
    max_offset_ms: float = 250.0
    sample_count: int = 0
    manual_offset_raw: str | None = None

    def __post_init__(self) -> None:
        require_non_empty(self.profile_id, "profile_id")
        if not isinstance(self.game, GameId):
            self.game = GameId(self.game)
        if isinstance(self.lane_geometry, dict):
            self.lane_geometry = LaneGeometry.from_dict(self.lane_geometry)
        require_range(self.ema_alpha, 0.0, 1.0, "ema_alpha", low_inclusive=False)
        require_range(self.max_offset_ms, 0.0, 1000.0, "max_offset_ms", low_inclusive=False)
        require_ge(self.sample_count, 0, "sample_count")
        if self.manual_offset_raw is not None:
            self.manual_offset_raw = str(self.manual_offset_raw).strip() or None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeviceCalibrationProfile":
        """Construct DeviceCalibrationProfile from parsed JSON dict."""
        geom_raw = data["lane_geometry"]
        geom = geom_raw if isinstance(geom_raw, LaneGeometry) else LaneGeometry.from_dict(geom_raw)
        return cls(
            profile_id=str(data["profile_id"]),
            game=GameId(data["game"]),
            lane_geometry=geom,
            device_serial=str(data.get("device_serial", "default")),
            offset_ms=float(data.get("offset_ms", 0.0)),
            ema_alpha=float(data.get("ema_alpha", 0.35)),
            max_offset_ms=float(data.get("max_offset_ms", 250.0)),
            sample_count=int(data.get("sample_count", 0)),
            manual_offset_raw=data.get("manual_offset_raw"),
        )

    @classmethod
    def from_json(cls, raw_json: str) -> "DeviceCalibrationProfile":
        """Parse DeviceCalibrationProfile from a UTF-8 JSON string."""
        loaded = json.loads(raw_json)
        if not isinstance(loaded, dict):
            raise ValueError("Calibration profile JSON must be an object")
        return cls.from_dict(loaded)
