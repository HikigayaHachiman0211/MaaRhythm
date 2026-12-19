"""Win32 desktop window discovery & 16:9 / 1280x720 display check for PC rhythm games."""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

ROOT_DIR = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT_DIR / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from maarhythm.config.game_profiles import get_game_profile  # noqa: E402
from maarhythm.config.models import GameId  # noqa: E402

STEAM_RECOMMENDED_LAUNCH_OPTIONS = "-popupwindow -screen-width 1280 -screen-height 720"


@dataclass(frozen=True)
class Win32WindowInfo:
    """Metadata describing an enumerated top-level Win32 window."""

    hwnd: int
    title: str
    class_name: str
    client_width: int
    client_height: int
    visible: bool = True


@dataclass(frozen=True)
class Win32DisplayCheckResult:
    """Display aspect/resolution evaluation for a matching PC game window."""

    window: Win32WindowInfo
    matches_16_9: bool
    matches_720p: bool
    warning: str = ""
    launch_options_hint: str = STEAM_RECOMMENDED_LAUNCH_OPTIONS


def filter_matching_windows(
    windows: Iterable[Win32WindowInfo],
    class_regex: str | None = None,
    window_regex: str | None = None,
    visible_only: bool = True,
) -> list[Win32WindowInfo]:
    """Filter window candidates using regex patterns on Win32 class name and window title."""
    class_pat = re.compile(class_regex) if class_regex else None
    title_pat = re.compile(window_regex) if window_regex else None

    matched: list[Win32WindowInfo] = []
    for win in windows:
        if visible_only and not win.visible:
            continue
        if class_pat is not None and not class_pat.search(win.class_name):
            continue
        if title_pat is not None and not title_pat.search(win.title):
            continue
        matched.append(win)
    return matched


def check_window_display(window: Win32WindowInfo) -> Win32DisplayCheckResult:
    """Check whether a game window client area matches 1280x720 or 16:9 widescreen."""
    w = window.client_width
    h = window.client_height
    if w <= 0 or h <= 0:
        return Win32DisplayCheckResult(
            window=window,
            matches_16_9=False,
            matches_720p=False,
            warning=(
                f"Window '{window.title}' (hwnd=0x{window.hwnd:X}) appears minimized or has empty "
                f"client area ({w}x{h}). Restore the window and use Steam launch options: "
                f"{STEAM_RECOMMENDED_LAUNCH_OPTIONS}"
            ),
        )

    matches_720p = (w, h) == (1280, 720)
    aspect = float(w) / float(h)
    matches_16_9 = abs(aspect - (16.0 / 9.0)) <= 0.02

    warning = ""
    if not matches_16_9:
        warning = (
            f"Window '{window.title}' client area is {w}x{h} (aspect {aspect:.3f}, expected 16:9). "
            f"Recommended Steam launch options: {STEAM_RECOMMENDED_LAUNCH_OPTIONS}"
        )
    elif not matches_720p:
        warning = (
            f"Window '{window.title}' client area is {w}x{h} (16:9 valid via display_short_side=720, "
            f"optional exact 1280x720 launch options: {STEAM_RECOMMENDED_LAUNCH_OPTIONS})."
        )

    return Win32DisplayCheckResult(
        window=window,
        matches_16_9=matches_16_9,
        matches_720p=matches_720p,
        warning=warning,
    )


def list_windows() -> list[Win32WindowInfo]:
    """Enumerate top-level desktop windows on Windows using ctypes.windll.user32."""
    if sys.platform != "win32":
        raise RuntimeError("Win32 window enumeration is only supported on Windows.")

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    windows: list[Win32WindowInfo] = []

    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        visible = bool(user32.IsWindowVisible(hwnd))
        title_len = user32.GetWindowTextLengthW(hwnd)
        title_buf = ctypes.create_unicode_buffer(title_len + 1)
        if title_len > 0:
            user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
        class_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buf, 256)

        rect = wintypes.RECT()
        if user32.GetClientRect(hwnd, ctypes.byref(rect)):
            client_w = max(0, int(rect.right - rect.left))
            client_h = max(0, int(rect.bottom - rect.top))
        else:
            client_w, client_h = 0, 0

        windows.append(
            Win32WindowInfo(
                hwnd=int(hwnd),
                title=title_buf.value,
                class_name=class_buf.value,
                client_width=client_w,
                client_height=client_h,
                visible=visible,
            )
        )
        return True

    user32.EnumWindows(enum_proc_type(_callback), 0)
    return windows


def find_game_windows(
    game: GameId = GameId.HOLODORI,
    class_regex: str | None = None,
    window_regex: str | None = None,
    include_hidden: bool = False,
) -> list[Win32DisplayCheckResult]:
    """Find running Win32 game windows and validate client resolution against 16:9 / 720p."""
    profile = get_game_profile(game)
    effective_class = class_regex if class_regex is not None else profile.win32_class_regex
    effective_window = window_regex if window_regex is not None else profile.win32_window_regex
    if not effective_window and not effective_class:
        raise ValueError(f"Game {game.value} does not define Win32 window matching rules")

    matched = filter_matching_windows(
        list_windows(),
        class_regex=effective_class,
        window_regex=effective_window,
        visible_only=not include_hidden,
    )
    return [check_window_display(win) for win in matched]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Discover Windows PC game windows and verify 16:9 / 1280x720 layout."
    )
    parser.add_argument(
        "--game",
        default=GameId.HOLODORI.value,
        choices=[g.value for g in GameId],
        help="Target game profile (default: holodori).",
    )
    parser.add_argument("--class-regex", default=None, help="Override Win32 class regex.")
    parser.add_argument("--window-regex", default=None, help="Override Win32 window title regex.")
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include invisible/minimized hidden windows.",
    )
    args = parser.parse_args()

    try:
        results = find_game_windows(
            game=GameId(args.game),
            class_regex=args.class_regex,
            window_regex=args.window_regex,
            include_hidden=args.include_hidden,
        )
    except Exception as exc:
        print(f"Win32 discovery error: {exc}", file=sys.stderr)
        return 1

    if not results:
        profile = get_game_profile(args.game)
        print(
            f"No matching Win32 window found for '{args.game}' "
            f"(class={args.class_regex or profile.win32_class_regex}, "
            f"window={args.window_regex or profile.win32_window_regex})."
        )
        print(f"Recommended Steam launch options: {STEAM_RECOMMENDED_LAUNCH_OPTIONS}")
        return 0

    print(f"Found {len(results)} matching window(s) for '{args.game}':")
    for item in results:
        win = item.window
        status = "OK 1280x720" if item.matches_720p else ("OK 16:9" if item.matches_16_9 else "WARN")
        print(
            f"  - hwnd=0x{win.hwnd:08X} [{status}] class={win.class_name!r} "
            f"size={win.client_width}x{win.client_height} title={win.title!r}"
        )
        if item.warning:
            print(f"    -> {item.warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
