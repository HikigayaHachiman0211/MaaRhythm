"""Per-game 1280x720 default geometry, ROI presets, and calibration file I/O."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from maarhythm.config.models import (
    DeviceCalibrationProfile,
    GameId,
    KeyboardMapping,
    LaneGeometry,
    LocaleId,
)
from maarhythm.config.serialization import JsonModelMixin

Rect = tuple[int, int, int, int]


@dataclass
class GameProfile(JsonModelMixin):
    """Static defaults and ROI layout (1280x720 baseline) for a supported game."""

    game: GameId
    display_name: str
    package_names: dict[LocaleId, str]
    default_lane_geometry: LaneGeometry
    skip_button_roi: Rect
    fast_forward_roi: Rect
    story_dialogue_roi: Rect
    popup_confirm_roi: Rect
    result_fast_slow_roi: Rect
    highway_roi: Rect
    win32_class_regex: str | None = None
    win32_window_regex: str | None = None
    default_pc_keyboard_mapping: KeyboardMapping | None = None
    package_aliases: tuple[str, ...] = ()


DEFAULT_GAME_PROFILES: dict[GameId, GameProfile] = {
    GameId.BANDORI: GameProfile(
        game=GameId.BANDORI,
        display_name="BanG Dream! Girls Band Party!",
        package_names={
            LocaleId.ZH_CN: "com.bilibili.bangdream",
            LocaleId.JA_JP: "jp.co.craftegg.band",
        },
        default_lane_geometry=LaneGeometry(
            screen_width=1280,
            screen_height=720,
            lane_count=7,
            lane_left_x=160.0,
            lane_right_x=1120.0,
            judgment_y=600.0,
            spawn_y=120.0,
            perspective_exponent=1.65,
            flick_distance_px=110,
            flick_duration_ms=40,
        ),
        skip_button_roi=(1130, 15, 135, 65),
        fast_forward_roi=(1020, 15, 105, 65),
        story_dialogue_roi=(180, 500, 920, 190),
        popup_confirm_roi=(320, 220, 640, 320),
        result_fast_slow_roi=(680, 320, 500, 220),
        highway_roi=(140, 110, 1000, 520),
    ),
    GameId.OURNOTES: GameProfile(
        game=GameId.OURNOTES,
        display_name="BanG Dream! Our Notes",
        package_names={
            LocaleId.ZH_CN: "com.bilibili.ournotes",
            LocaleId.JA_JP: "jp.bushiroad.ournotes",
        },
        default_lane_geometry=LaneGeometry(
            screen_width=1280,
            screen_height=720,
            lane_count=7,
            lane_left_x=150.0,
            lane_right_x=1130.0,
            judgment_y=605.0,
            spawn_y=115.0,
            perspective_exponent=1.6,
            flick_distance_px=115,
            flick_duration_ms=38,
        ),
        skip_button_roi=(1130, 15, 135, 65),
        fast_forward_roi=(1010, 15, 115, 65),
        story_dialogue_roi=(170, 490, 940, 200),
        popup_confirm_roi=(300, 200, 680, 340),
        result_fast_slow_roi=(650, 310, 530, 240),
        highway_roi=(130, 105, 1020, 530),
    ),
    GameId.HOLODORI: GameProfile(
        game=GameId.HOLODORI,
        display_name="hololive Dreams",
        package_names={
            LocaleId.ZH_CN: "game.qualiarts.hololive.dreams.com",
            LocaleId.JA_JP: "game.qualiarts.hololive.dreams.jp",
        },
        package_aliases=(
            "game.qualiarts.hololive.dreams.jp",
            "game.qualiarts.hololive.dreams.com",
            "jp.qualiarts.holodreams",
        ),
        default_lane_geometry=LaneGeometry(
            screen_width=1280,
            screen_height=720,
            lane_count=6,
            lane_left_x=190.0,
            lane_right_x=1090.0,
            judgment_y=595.0,
            spawn_y=120.0,
            perspective_exponent=1.55,
            flick_distance_px=110,
            flick_duration_ms=40,
        ),
        skip_button_roi=(1120, 18, 140, 68),
        fast_forward_roi=(1000, 18, 115, 68),
        story_dialogue_roi=(180, 495, 920, 195),
        popup_confirm_roi=(310, 210, 660, 330),
        result_fast_slow_roi=(660, 300, 520, 240),
        highway_roi=(160, 110, 960, 515),
        win32_class_regex=r"^UnityWndClass$",
        win32_window_regex=r"(?i)hololive.*dreams|ホロライブ.*ドリームス",
        default_pc_keyboard_mapping=KeyboardMapping(),
    ),
}


def get_game_profile(game: GameId | str) -> GameProfile:
    """Return static 1280x720 profile for the requested game."""
    key = game if isinstance(game, GameId) else GameId(game)
    return DEFAULT_GAME_PROFILES[key]


def load_calibration_profile(
    path: Path,
    game: GameId,
    profile_id: str = "default",
    device_serial: str = "default",
) -> DeviceCalibrationProfile:
    """Load calibration profile from JSON or initialize defaults when absent."""
    if path.exists():
        return DeviceCalibrationProfile.from_json(path.read_text(encoding="utf-8"))
    preset = get_game_profile(game)
    return DeviceCalibrationProfile(
        profile_id=profile_id,
        game=game,
        device_serial=device_serial,
        offset_ms=0.0,
        lane_geometry=preset.default_lane_geometry,
    )


def save_calibration_profile(profile: DeviceCalibrationProfile, path: Path) -> Path:
    """Persist calibration profile cleanly as UTF-8 JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(profile.to_json(indent=2), encoding="utf-8")
    return path
