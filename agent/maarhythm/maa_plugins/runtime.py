"""MaaFramework runtime bridge with clean offline shim fallback and plugin registry."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypeVar

from maarhythm.config.models import GameId, InputMode, LocaleId

T = TypeVar("T")

REGISTERED_ACTIONS: dict[str, type[Any]] = {}
REGISTERED_RECOGNITIONS: dict[str, type[Any]] = {}

try:
    from maa.agent.agent_server import AgentServer as _RealAgentServer
    from maa.context import Context as _RealContext
    from maa.custom_action import CustomAction as _RealCustomAction
    from maa.custom_recognition import CustomRecognition as _RealCustomRecognition
    from maa.toolkit import Toolkit as _RealToolkit

    MAA_AVAILABLE = True
    AgentServer = _RealAgentServer
    Context = _RealContext
    CustomAction = _RealCustomAction
    CustomRecognition = _RealCustomRecognition
    Toolkit = _RealToolkit
except ImportError:
    MAA_AVAILABLE = False

    class _ShimToolkit:
        @staticmethod
        def init_option(user_path: str = "./", default_config: dict[str, Any] | None = None) -> bool:
            return True

    class _ShimContext:
        tasker: Any

        def run_recognition(
            self,
            entry: str,
            image: Any,
            pipeline_override: dict[str, Any] | None = None,
        ) -> Any:
            return None

        def run_task(
            self,
            entry: str,
            pipeline_override: dict[str, Any] | None = None,
        ) -> Any:
            return None

        def override_next(self, node_name: str, next_list: list[str]) -> bool:
            return True

    class _ShimCustomAction:
        @dataclass
        class RunArg:
            task_detail: Any = None
            node_name: str = ""
            custom_action_name: str = ""
            custom_action_param: str = ""
            reco_detail: Any = None
            box: tuple[int, int, int, int] = (0, 0, 0, 0)

        @dataclass
        class RunResult:
            success: bool = True

        def run(self, context: Any, argv: RunArg) -> Any:
            raise NotImplementedError

    class _ShimCustomRecognition:
        @dataclass
        class AnalyzeArg:
            task_detail: Any = None
            node_name: str = ""
            custom_recognition_name: str = ""
            custom_recognition_param: str = ""
            image: Any = None
            roi: tuple[int, int, int, int] = (0, 0, 0, 0)

        @dataclass
        class AnalyzeResult:
            box: tuple[int, int, int, int] | list[int] | None = None
            detail: Any = field(default_factory=dict)

        def analyze(self, context: Any, argv: AnalyzeArg) -> AnalyzeResult:
            raise NotImplementedError

    class _ShimAgentServer:
        @staticmethod
        def custom_action(name: str) -> Callable[[type[T]], type[T]]:
            def decorator(cls: type[T]) -> type[T]:
                REGISTERED_ACTIONS[name] = cls
                return cls

            return decorator

        @staticmethod
        def custom_recognition(name: str) -> Callable[[type[T]], type[T]]:
            def decorator(cls: type[T]) -> type[T]:
                REGISTERED_RECOGNITIONS[name] = cls
                return cls

            return decorator

        @staticmethod
        def start_up(socket_id: str) -> bool:
            return True

        @staticmethod
        def join() -> None:
            return None

        @staticmethod
        def shut_down() -> None:
            return None

    AgentServer = _ShimAgentServer
    Context = _ShimContext
    CustomAction = _ShimCustomAction
    CustomRecognition = _ShimCustomRecognition
    Toolkit = _ShimToolkit


def register_custom_action(name: str) -> Callable[[type[T]], type[T]]:
    """Register a CustomAction with MaaFramework AgentServer AND local validation registry."""

    def decorator(cls: type[T]) -> type[T]:
        REGISTERED_ACTIONS[name] = cls
        if MAA_AVAILABLE:
            return AgentServer.custom_action(name)(cls)
        return cls

    return decorator


def register_custom_recognition(name: str) -> Callable[[type[T]], type[T]]:
    """Register a CustomRecognition with MaaFramework AgentServer AND local validation registry."""

    def decorator(cls: type[T]) -> type[T]:
        REGISTERED_RECOGNITIONS[name] = cls
        if MAA_AVAILABLE:
            return AgentServer.custom_recognition(name)(cls)
        return cls

    return decorator


def parse_json_param(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    """Safely parse custom_*_param JSON payloads."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw).strip()
    if not text:
        return {}
    loaded = json.loads(text)
    return loaded if isinstance(loaded, dict) else {"value": loaded}


def resolve_game_and_locale(param: dict[str, Any]) -> tuple[GameId, LocaleId]:
    """Resolve (GameId, LocaleId) from action params or PI_RESOURCE env variable."""
    pi_resource = os.environ.get("PI_RESOURCE", "").strip().lower()
    raw_game = str(param.get("game", "")).strip().lower()
    raw_locale = str(param.get("locale", "")).strip().lower()

    if not raw_game and pi_resource:
        if "_" in pi_resource:
            raw_game = pi_resource.split("_", 1)[0]
        else:
            raw_game = pi_resource

    if not raw_locale and pi_resource:
        if pi_resource.endswith("_cn") or "zh_cn" in pi_resource:
            raw_locale = "zh_cn"
        elif pi_resource.endswith("_jp") or "ja_jp" in pi_resource:
            raw_locale = "ja_jp"

    game_aliases = {
        "bandori": GameId.BANDORI,
        "ournotes": GameId.OURNOTES,
        "holodori": GameId.HOLODORI,
    }
    locale_aliases = {
        "cn": LocaleId.ZH_CN,
        "zh_cn": LocaleId.ZH_CN,
        "jp": LocaleId.JA_JP,
        "ja_jp": LocaleId.JA_JP,
    }
    return (
        game_aliases.get(raw_game, GameId.BANDORI),
        locale_aliases.get(raw_locale, LocaleId.ZH_CN),
    )


def resolve_platform_mode(param: dict[str, Any]) -> str:
    """Resolve active controller platform ('win32' or 'android') from params or PI_CONTROLLER."""
    raw = str(param.get("platform_mode", "")).strip().lower()
    if raw in {"win32", "pc", "windows"}:
        return "win32"
    if raw in {"android", "adb"}:
        return "android"

    pi_controller = os.environ.get("PI_CONTROLLER", "").strip().lower()
    if "win32" in pi_controller:
        return "win32"
    return "android"


def resolve_input_mode(param: dict[str, Any]) -> InputMode:
    """Resolve live gameplay input mode ('keyboard' on Win32 by default, 'touch' on Android)."""
    raw = str(param.get("input_mode", "")).strip().lower()
    if raw == InputMode.KEYBOARD.value:
        return InputMode.KEYBOARD
    if raw == InputMode.TOUCH.value:
        return InputMode.TOUCH
    return InputMode.KEYBOARD if resolve_platform_mode(param) == "win32" else InputMode.TOUCH


def extract_ocr_lines_and_boxes(
    context: Any,
    image: Any,
    node_name: str = "OcrFullScreen",
    roi: tuple[int, int, int, int] | None = None,
) -> tuple[list[str], dict[str, tuple[int, int, int, int]]]:
    """Run an OCR pipeline node via Context and normalize results into (texts, boxes)."""
    entries = extract_ocr_entries(context, image, node_name, roi)
    return [text for text, _ in entries], {text: box for text, box in entries if box is not None}


def extract_ocr_entries(
    context: Any,
    image: Any,
    node_name: str = "OcrFullScreen",
    roi: tuple[int, int, int, int] | None = None,
) -> list[tuple[str, tuple[int, int, int, int] | None]]:
    """Keep each OCR string and its box, including repeated text in different rows."""
    override: dict[str, Any] | None = None
    if roi is not None:
        override = {node_name: {"roi": list(roi)}}
    reco = context.run_recognition(node_name, image, pipeline_override=override) if context else None
    if reco is None or not getattr(reco, "hit", False):
        return []

    entries: list[tuple[str, tuple[int, int, int, int] | None]] = []
    candidates = getattr(reco, "filtered_results", None) or getattr(reco, "all_results", None)
    if not candidates:
        best = getattr(reco, "best_result", None)
        candidates = [best] if best is not None else []

    for item in candidates:
        if item is None:
            continue
        text = str(getattr(item, "text", "") or "").strip()
        if not text:
            continue
        box = getattr(item, "box", None)
        if box is not None and len(box) == 4:
            entries.append((text, (int(box[0]), int(box[1]), int(box[2]), int(box[3]))))
        else:
            entries.append((text, None))
    return entries


def compute_frame_hash(image: Any) -> str:
    """Compute compact deterministic hash of a frame array or fallback object."""
    if image is None:
        return "empty"
    if hasattr(image, "tobytes"):
        return hashlib.sha1(image.tobytes()).hexdigest()[:16]
    return hashlib.sha1(repr(image).encode("utf-8")).hexdigest()[:16]


def get_controller(context: Any) -> Any:
    """Fetch the active controller handle from context.tasker without caching stale proxies."""
    return getattr(getattr(context, "tasker", None), "controller", None)


def grab_controller_frame(controller: Any) -> Any:
    """Capture or read cached screenshot frame from a MaaFramework controller."""
    if controller is None:
        return None
    if hasattr(controller, "post_screencap"):
        job = controller.post_screencap()
        if hasattr(job, "wait"):
            job.wait()
        if hasattr(job, "get"):
            try:
                frame = job.get()
                if frame is not None:
                    return frame
            except Exception:
                pass
    cached = getattr(controller, "cached_image", None)
    return cached() if callable(cached) else cached


def resolve_config_dir() -> Path:
    """Resolve persistent MFA config directory across Desktop and Android p4a runtimes."""
    override = os.environ.get("MAARHYTHM_CONFIG_DIR", "").strip()
    if override:
        return Path(override)
    return Path.cwd() / "config"


def resolve_pause_flag_paths() -> list[Path]:
    """Resolve active pause flag files written by the MFAAvalonia Pause button."""
    override = os.environ.get("MAARHYTHM_PAUSE_FLAG", "").strip()
    if override:
        return [Path(override)]
    cfg_dir = resolve_config_dir()
    paths: list[Path] = []
    inst_env = os.environ.get("MFA_INSTANCE_ID", "").strip()
    if inst_env:
        paths.append(cfg_dir / f"pause_{inst_env}.flag")
    for arg in sys.argv[1:]:
        if arg.startswith("instance_id="):
            inst = arg.split("=", 1)[1].strip()
            if inst:
                paths.append(cfg_dir / f"pause_{inst}.flag")
    if not paths:
        paths.extend(sorted(cfg_dir.glob("pause_*.flag")) if cfg_dir.is_dir() else [])
    return paths


def load_runtime_overrides() -> dict[str, Any]:
    """Read live runtime adjustments written by Mobile floating overlay / quick controls."""
    candidates: list[Path] = []
    override = os.environ.get("MAARHYTHM_RUNTIME_OVERRIDE", "").strip()
    if override:
        candidates.append(Path(override))
    cfg_dir = resolve_config_dir()
    inst_env = os.environ.get("MFA_INSTANCE_ID", "").strip()
    if inst_env:
        candidates.append(cfg_dir / f"runtime_overrides_{inst_env}.json")
    candidates.append(cfg_dir / "runtime_overrides.json")
    for path in candidates:
        if path.is_file():
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return {}
    return {}


def is_task_paused() -> bool:
    """Return True when the user toggled Pause in the GUI."""
    return any(path.is_file() for path in resolve_pause_flag_paths())


def wait_while_paused(
    stop_check: Callable[[], bool] | None = None,
    *,
    poll_s: float = 0.2,
) -> bool:
    """Block cooperatively while paused; returns True if stop was requested."""
    while is_task_paused():
        if stop_check is not None and stop_check():
            return True
        time.sleep(poll_s)
    return bool(stop_check is not None and stop_check())


def safe_override_next(context: Any, node_name: str, next_list: list[str]) -> None:
    """Call context.override_next compatibly across real maafw and 1-arg test stubs."""
    if not hasattr(context, "override_next"):
        return
    try:
        context.override_next(node_name, next_list)
    except TypeError:
        context.override_next(next_list)
