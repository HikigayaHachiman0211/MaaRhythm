"""MaaFramework AgentServer entrypoint (Desktop, Standalone EXE & Android APK compatible)."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

_AGENT_DIR = Path(__file__).resolve().parent
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))


def _hydrate_android_service_env() -> None:
    """Populate MaaRhythm runtime env vars from p4a's PYTHON_SERVICE_ARGUMENT JSON."""
    raw = os.environ.get("PYTHON_SERVICE_ARGUMENT", "").strip()
    if not raw:
        return
    try:
        import json

        payload = json.loads(raw)
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    mapping = (
        ("config_dir", "MAARHYTHM_CONFIG_DIR"),
        ("pause_flag_path", "MAARHYTHM_PAUSE_FLAG"),
        ("runtime_override_path", "MAARHYTHM_RUNTIME_OVERRIDE"),
        ("android_run_mode", "MAARHYTHM_ANDROID_RUN_MODE"),
    )
    for json_key, env_key in mapping:
        value = payload.get(json_key)
        if value and not os.environ.get(env_key):
            os.environ[env_key] = str(value)


_hydrate_android_service_env()


def _is_android_runtime() -> bool:
    return (
        platform.system().lower() == "android"
        or os.environ.get("MFA_ANDROID_OUTPUT_BRIDGED") == "1"
    )


def _agent_server_lib_name() -> str:
    sys_name = platform.system().lower()
    if sys_name == "windows":
        return "MaaAgentServer.dll"
    if sys_name == "darwin":
        return "libMaaAgentServer.dylib"
    return "libMaaAgentServer.so"


def _configure_desktop_maafw_binary_path() -> None:
    """Locate MaaAgentServer native binaries on desktop/frozen EXE before importing maa."""
    if _is_android_runtime():
        return

    lib_name = _agent_server_lib_name()
    configured = os.environ.get("MAAFW_BINARY_PATH", "").strip()
    if configured and (Path(configured) / lib_name).is_file():
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(Path(configured).resolve()))
        return

    cwd = Path.cwd().resolve()
    candidates: list[Path] = [
        cwd / "runtimes" / "win-x64" / "native",
        cwd / "runtimes" / "win-x64",
        cwd / "libs",
        cwd,
    ]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend(
            [
                exe_dir,
                exe_dir / "runtimes" / "win-x64" / "native",
                exe_dir / "libs",
                exe_dir.parent / "runtimes" / "win-x64" / "native",
                exe_dir.parent / "runtimes" / "win-x64",
                exe_dir.parent / "libs",
                exe_dir.parent,
            ]
        )

    # Also support MAA_FRAMEWORK_LIB_DIR if provided by a launcher.
    fw_dir = os.environ.get("MAA_FRAMEWORK_LIB_DIR", "").strip()
    if fw_dir:
        candidates.insert(0, Path(fw_dir))

    seen: set[Path] = set()
    for cand in candidates:
        resolved = cand.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if (resolved / lib_name).is_file():
            os.environ["MAAFW_BINARY_PATH"] = str(resolved)
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(str(resolved))
            return


_configure_desktop_maafw_binary_path()

from maarhythm.maa_plugins import REGISTERED_ACTIONS, REGISTERED_RECOGNITIONS  # noqa: E402
from maarhythm.maa_plugins.runtime import AgentServer, MAA_AVAILABLE, Toolkit  # noqa: E402


def _should_init_toolkit(is_android: bool) -> bool:
    if is_android:
        return False
    if not MAA_AVAILABLE:
        return True
    try:
        from maa.library import Library

        return not Library.is_agent_server()
    except Exception:
        return False


def main() -> None:
    """Start MaaFramework AgentServer on the Client-provided socket identifier."""
    is_android = _is_android_runtime()
    if "--check" in sys.argv[1:]:
        bin_path = os.environ.get("MAAFW_BINARY_PATH", "")
        print(
            f"MAARHYTHM_AGENT_CHECK_OK MAA_AVAILABLE={MAA_AVAILABLE} "
            f"MAAFW_BINARY_PATH={bin_path!r} "
            f"plugins=({len(REGISTERED_RECOGNITIONS)} reco, {len(REGISTERED_ACTIONS)} act)",
            flush=True,
        )
        return

    if "--sync-charts" in sys.argv[1:]:
        import argparse
        import json as _json
        from maarhythm.config.models import GameId
        from maarhythm.rhythm.chart_cache import ChartRepository
        from maarhythm.rhythm.chart_syncer import import_manual_charts, sync_charts_online

        parser = argparse.ArgumentParser(prog="MaaRhythmAgent --sync-charts")
        parser.add_argument("--sync-charts", action="store_true")
        parser.add_argument("--game", default="holodori", choices=[g.value for g in GameId])
        parser.add_argument("--mode", default="auto_online", choices=["auto_online", "full_online", "manual_local"])
        parser.add_argument("--source", default="")
        parser.add_argument("--url", default="")
        parser.add_argument("--overwrite", action="store_true")
        parser.add_argument("--charts-dir", default="")
        parsed = parser.parse_args(sys.argv[1:])

        repo = ChartRepository(Path(parsed.charts_dir)) if parsed.charts_dir else ChartRepository()
        game_id = GameId(parsed.game)

        def _cli_log(level: str, msg: str) -> None:
            print(f"{level}: {msg}", flush=True)

        try:
            if parsed.mode == "manual_local" or parsed.source.strip():
                report = import_manual_charts(parsed.source, game_id, repo, overwrite=parsed.overwrite)
            else:
                report = sync_charts_online(
                    game_id,
                    repo,
                    source_url=parsed.url,
                    overwrite=parsed.overwrite,
                    full_scan=(parsed.mode == "full_online"),
                    log_cb=_cli_log,
                )
            print(f"SYNC_RESULT_JSON={_json.dumps(report.to_dict(), ensure_ascii=False)}", flush=True)
            sys.exit(0 if report.failed == 0 else 1)
        except Exception as exc:
            print(f"error: 同步并处理谱面失败：{exc}", flush=True)
            sys.exit(1)

    if _should_init_toolkit(is_android):
        Toolkit.init_option("./")

    if len(sys.argv) < 2:
        print("Usage: MaaRhythmAgent.exe <socket_id>")
        print(
            f"Loaded {len(REGISTERED_RECOGNITIONS)} recognitions, "
            f"{len(REGISTERED_ACTIONS)} actions (MAA_AVAILABLE={MAA_AVAILABLE})."
        )
        sys.exit(1)

    socket_id = sys.argv[-1]
    print(
        f"[MaaRhythm Agent] mode={'android' if is_android else 'desktop'} "
        f"maa={MAA_AVAILABLE} plugins=({len(REGISTERED_RECOGNITIONS)} reco, {len(REGISTERED_ACTIONS)} act)",
        flush=True,
    )
    AgentServer.start_up(socket_id)
    AgentServer.join()
    AgentServer.shut_down()


if __name__ == "__main__":
    main()
