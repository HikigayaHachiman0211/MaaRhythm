"""Stage, package, and isolate-verify the MFAAvalonia Android resource payload."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]

FORBIDDEN_ANDROID_PACKAGES: frozenset[str] = frozenset(
    {
        "pydantic",
        "pydantic-core",
        "pydantic_core",
        "opencv-python",
        "opencv-python-headless",
        "cv2",
        "pillow",
        "pil",
        "httpx",
        "jsonschema",
        "pytest",
        "maaagentbinary",
    }
)


def _canonical_pkg_name(raw_name: str) -> str:
    return re.sub(r"[-_.]+", "-", raw_name).strip().lower()


def validate_android_requirements(req_path: Path) -> str:
    """Validate requirements-android.txt against MFAAvalonia p4a build constraints."""
    if not req_path.is_file():
        raise FileNotFoundError(f"Missing Android requirements file: {req_path}")

    maafw_version = ""
    for line_no, raw in enumerate(req_path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = re.sub(r"\s+#.*$", "", raw.strip()).strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r", "--requirement", "-c", "--constraint", "-")):
            raise ValueError(f"Unsupported pip option in {req_path}:{line_no}: {line}")

        pkg_match = re.match(r"^([A-Za-z0-9_.-]+)", line)
        if not pkg_match:
            raise ValueError(f"Invalid requirement syntax in {req_path}:{line_no}: {line}")

        pkg_norm = _canonical_pkg_name(pkg_match.group(1))
        if pkg_norm in FORBIDDEN_ANDROID_PACKAGES:
            raise ValueError(
                f"Forbidden desktop-only dependency '{pkg_match.group(1)}' in {req_path}:{line_no}"
            )

        ver_match = re.match(r"^maafw\s*==\s*([^;\s]+)$", line, re.IGNORECASE)
        if pkg_norm == "maafw":
            if not ver_match or "*" in ver_match.group(1):
                raise ValueError(
                    f"Android build requires exact 'maafw==VERSION' pin at {req_path}:{line_no}"
                )
            maafw_version = ver_match.group(1)

    if not maafw_version:
        raise ValueError(f"{req_path} must declare an exact maafw==VERSION requirement")
    return maafw_version


def validate_launcher_icon(icon_path: Path) -> tuple[int, int]:
    """Verify Android launcher PNG exists, has valid PNG signature, and is >= 192x192."""
    if not icon_path.is_file():
        raise FileNotFoundError(f"Missing Android launcher icon: {icon_path}")
    header = icon_path.read_bytes()[:24]
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError(f"Launcher icon is not a valid PNG file: {icon_path}")
    width, height = struct.unpack(">II", header[16:24])
    if width < 192 or height < 192:
        raise ValueError(f"Launcher icon {width}x{height} is below 192x192 minimum")
    return int(width), int(height)


def _ignore_python_cache(_dir: str, names: list[str]) -> list[str]:
    return [n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))]


def _read_external_holodori_charts(charts_dir: Path, output_dir: Path) -> dict[str, bytes]:
    from tools.validate_assets import _ensure_agent_on_path

    _ensure_agent_on_path()
    from maarhythm.rhythm.chart_cache import parse_local_holodori_chart

    if charts_dir.resolve().is_relative_to(output_dir.resolve()):
        raise ValueError("External charts directory must be outside the payload output directory")
    holodori_dir = charts_dir / "holodori"
    charts: dict[str, bytes] = {}
    names: set[str] = set()
    for path in sorted(p for p in holodori_dir.glob("*.json") if p.is_file()):
        if path.name.casefold() == "demo_song_expert.json":
            continue
        song_id, separator, difficulty = path.stem.rpartition("_")
        if not song_id or not separator or not difficulty or path.suffix != ".json":
            raise ValueError(f"{path}: expected <song_id>_<difficulty>.json")
        key = path.name.casefold()
        if key in names:
            raise ValueError(f"{path}: duplicate chart filename")
        try:
            raw = path.read_bytes()
            parse_local_holodori_chart(raw, song_id, difficulty)
        except Exception as exc:
            raise ValueError(f"Invalid external chart {path}: {exc}") from exc
        names.add(key)
        charts[path.name] = raw
    if not charts:
        raise ValueError(f"No Holodori chart JSON files found in {holodori_dir}")
    return charts


def _read_external_holodori_catalog(charts_dir: Path) -> dict[str, bytes]:
    """Copy optional library catalog sidecars next to imported chart JSON files."""
    holodori_dir = charts_dir / "holodori"
    return {
        name: (holodori_dir / name).read_bytes()
        for name in ("catalog.csv", "unavailable-charts.csv", "README.txt")
        if (holodori_dir / name).is_file()
    }


def stage_android_payload(output_dir: Path, project_root: Path = ROOT_DIR, *, charts_dir: Path | None = None) -> Path:
    """Assemble MFAAvalonia.Android compatible payload root directory."""
    req_path = project_root / "requirements-android.txt"
    validate_android_requirements(req_path)
    validate_launcher_icon(project_root / "android" / "icon.png")
    external_charts = _read_external_holodori_charts(charts_dir, output_dir) if charts_dir is not None else {}
    external_catalog = _read_external_holodori_catalog(charts_dir) if charts_dir is not None else {}

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    assets_dir = project_root / "assets"
    shutil.copy2(assets_dir / "interface.json", output_dir / "interface.json")
    shutil.copytree(assets_dir / "resource", output_dir / "resource", ignore=_ignore_python_cache)
    staged_charts = output_dir / "data" / "charts"
    shutil.copytree(assets_dir / "charts", staged_charts, ignore=_ignore_python_cache)
    if external_charts or external_catalog:
        staged_holodori = staged_charts / "holodori"
        staged_holodori.mkdir(exist_ok=True)
        for name, data in external_charts.items():
            (staged_holodori / name).write_bytes(data)
        for name, data in external_catalog.items():
            (staged_holodori / name).write_bytes(data)
    cap_dex = assets_dir / "libs" / "maarhythm_cap.dex"
    if cap_dex.is_file():
        (output_dir / "libs").mkdir(parents=True, exist_ok=True)
        shutil.copy2(cap_dex, output_dir / "libs" / "maarhythm_cap.dex")
    shutil.copytree(project_root / "agent", output_dir / "agent", ignore=_ignore_python_cache)
    shutil.copy2(req_path, output_dir / "requirements-android.txt")

    from tools.validate_assets import validate_all

    errors = validate_all(assets_dir=output_dir, schemas_dir=project_root / "schemas")
    if errors:
        raise RuntimeError("Staged Android payload validation failed:\n" + "\n".join(errors))

    entrypoint = output_dir / "agent" / "main.py"
    if not entrypoint.is_file():
        raise FileNotFoundError(f"Missing Agent entrypoint in staged payload: {entrypoint}")

    return output_dir


def build_package_zip(payload_dir: Path, zip_path: Path) -> tuple[Path, str]:
    """Create deterministic POSIX-path package.zip and matching SHA256 digest file."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in payload_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in files:
            arcname = file_path.relative_to(payload_dir).as_posix()
            zf.write(file_path, arcname=arcname)

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path = zip_path.with_name(f"{zip_path.name}.sha256")
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return zip_path, digest


_ISOLATED_CHECK_SCRIPT = r"""
import importlib.abc
import json
import sys
from pathlib import Path
import numpy as np

BLOCKED = {"pydantic", "pydantic_core", "cv2", "PIL", "httpx", "jsonschema", "pytest"}

class _DesktopImportBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".", 1)[0]
        if root in BLOCKED:
            raise ImportError(f"Blocked desktop-only module in Android runtime check: {fullname}")
        return None

sys.meta_path.insert(0, _DesktopImportBlocker())
cwd = Path.cwd().resolve()
sys.path = [str(cwd), str(cwd / "agent")] + [p for p in sys.path if p not in {"", str(cwd)}]

from maarhythm.config.models import GameId, KeyboardMapping, LocaleId, SafetyPolicy
from maarhythm.config.game_profiles import get_game_profile
from maarhythm.maa_plugins import REGISTERED_ACTIONS, REGISTERED_RECOGNITIONS
from maarhythm.maa_plugins.rhythm_plugins import FastSlowCalibratorAction, resolve_default_profiles_dir
from maarhythm.maa_plugins.runtime import CustomAction
from maarhythm.safety.guard import SafetyDecision, SafetyGuard
from maarhythm.story.state_machine import StoryObservation, StoryState, StoryStateMachine
from maarhythm.daily.planner import DailyStepResult, DailyTaskPlanner
from maarhythm.rhythm.chart_cache import ChartRepository, resolve_default_charts_dir
from maarhythm.rhythm.fast_capture import MRF1_HEADER_STRUCT, parse_mrf1_header, resolve_cap_dex_path
from maarhythm.rhythm.highway import (
    DEFAULT_HIGHWAY_SPECS,
    HighwayTransform,
    compute_scaled_controller_size,
    detect_highway_state,
)
from maarhythm.rhythm.jacket_matcher import JacketIndex, load_holodori_archive_meta
from maarhythm.rhythm.keyboard_scheduler import compile_key_events
from maarhythm.rhythm.sync_tracker import FirstNoteSyncTracker, NoteObservation
from maarhythm.rhythm.touch_scheduler import compile_touch_events
from maarhythm.rhythm.vision_player import VisionAutoPlayer, VisionNoteDetector, VisionPlaybackConfig

assert "maarhythm_safety_guard" in REGISTERED_RECOGNITIONS
assert {
    "maarhythm_story_step",
    "maarhythm_daily_dispatch",
    "maarhythm_rhythm_autoplay",
    "maarhythm_fast_slow_calibrate",
}.issubset(REGISTERED_ACTIONS.keys())

charts_dir = resolve_default_charts_dir()
assert charts_dir == cwd / "data" / "charts", f"Expected {cwd / 'data' / 'charts'}, got {charts_dir}"
repo = ChartRepository()
for gid in GameId:
    chart = repo.load_chart(gid, "demo_song", "expert")
    geom = get_game_profile(gid).default_lane_geometry
    events = compile_touch_events(chart, geom)
    assert len(events) >= 2
    if gid == GameId.HOLODORI:
        key_events = compile_key_events(chart, KeyboardMapping())
        assert len(key_events) >= 2

# Verify SafetyGuard + StoryStateMachine + DailyTaskPlanner in isolated runtime
assert SafetyGuard().evaluate(["有償スター JPY 480"]).decision == SafetyDecision.PAUSE_PAID_OR_GACHA
sm = StoryStateMachine(SafetyPolicy())
assert sm.step(StoryObservation(frame_hash="f1", has_skip_button=True)).state == StoryState.SKIP_AVAILABLE
summary = DailyTaskPlanner().run(
    GameId.HOLODORI,
    LocaleId.ZH_CN,
    lambda spec: DailyStepResult(step=spec.step, status="success"),
)
assert summary.all_succeeded()

# Verify pure-NumPy FirstNoteSyncTracker (no cv2!)
geom = get_game_profile(GameId.BANDORI).default_lane_geometry
tracker = FirstNoteSyncTracker(geometry=geom, target_lane=3.0)
baseline = np.zeros((720, 1280, 3), dtype=np.uint8)
cx = geom.lane_center_x(3.0)
obs = []
for ts in (240.0, 360.0, 480.0, 620.0, 740.0):
    u = (ts - 100.0) / 800.0
    y = int(round(geom.spawn_y + (geom.judgment_y - geom.spawn_y) * (u ** geom.perspective_exponent)))
    frame = baseline.copy()
    frame[max(0, y - 10) : min(720, y + 10), max(0, cx - 12) : min(1280, cx + 12)] = (0, 220, 255)
    det = tracker.detect_note_y(frame, baseline_bgr=baseline)
    assert det is not None
    obs.append(NoteObservation(frame_ts_ms=ts, y_px=det[0], area=det[1]))
est_hit = tracker.estimate_hit_time_ms(obs)
assert est_hit is not None and abs(est_hit - 900.0) < 5.0, f"Bad hit estimate: {est_hit}"

# Verify FastSlowCalibrator writes into persistent cwd/config/local_profiles
assert resolve_default_profiles_dir() == cwd / "config" / "local_profiles"
cal = FastSlowCalibratorAction()
ok = cal.run(
    None,
    CustomAction.RunArg(
        custom_action_param=json.dumps(
            {
                "game": "holodori",
                "profile_id": "android_smoke",
                "ocr_texts": ["PERFECT 80", "GREAT 20", "GOOD 0", "BAD 0", "MISS 0", "FAST 18", "SLOW 2"],
            }
        )
    ),
)
assert ok and (cwd / "config" / "local_profiles" / "android_smoke.json").is_file()

# Verify pure-NumPy real-time vision auto-play & fast-capture runtime helpers
w, h, rw, rh, tns, plen = parse_mrf1_header(
    MRF1_HEADER_STRUCT.pack(b"MRF1", 402, 180, 2772, 1240, 123456, 402 * 180 * 3)
)
assert (w, h, rw, rh, tns, plen) == (402, 180, 2772, 1240, 123456, 402 * 180 * 3)
assert compute_scaled_controller_size(2772, 1240, 720) == (1610, 720)
hw_tf = HighwayTransform(402, 180, DEFAULT_HIGHWAY_SPECS["holodori"])
blank_f = np.zeros((180, 402, 3), dtype=np.uint8)
assert detect_highway_state(blank_f, DEFAULT_HIGHWAY_SPECS["holodori"]) == "inactive"
det_bars, det_ribs = VisionNoteDetector(hw_tf).detect(blank_f)
assert det_bars == [] and det_ribs == []
assert VisionPlaybackConfig().lead_offset_ms > 0.0
archive_meta = load_holodori_archive_meta()
assert len(archive_meta) >= 240, f"Expected derived archive meta, got {len(archive_meta)}"
jacket_index = JacketIndex.load()
assert jacket_index is not None and len(jacket_index.song_ids) >= 240
_ = resolve_cap_dex_path()
print("ISOLATED_ANDROID_RUNTIME_OK")
"""


def verify_android_runtime_isolation(payload_dir: Path) -> None:
    """Execute isolated subprocess smoke test proving zero desktop-only runtime deps."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["MFA_ANDROID_OUTPUT_BRIDGED"] = "1"
    env["PI_RESOURCE"] = "holodori_cn"
    proc = subprocess.run(
        [sys.executable, "-c", _ISOLATED_CHECK_SCRIPT],
        cwd=str(payload_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0 or "ISOLATED_ANDROID_RUNTIME_OK" not in proc.stdout:
        raise RuntimeError(
            "Android isolated runtime check failed:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage and verify MFAAvalonia Android APK payload.")
    parser.add_argument("--output-dir", type=Path, default=ROOT_DIR / "dist" / "android-payload")
    parser.add_argument("--zip-out", type=Path, default=None)
    parser.add_argument("--charts-dir", type=Path, help="Overlay private JSON charts from this cache root's holodori subdirectory.")
    parser.add_argument(
        "--verify-android-runtime",
        action="store_true",
        help="Verify staged payload runs without pydantic, cv2, PIL, httpx, or jsonschema.",
    )
    args = parser.parse_args()

    payload = stage_android_payload(args.output_dir, charts_dir=args.charts_dir)
    maafw_ver = validate_android_requirements(ROOT_DIR / "requirements-android.txt")
    icon_size = validate_launcher_icon(ROOT_DIR / "android" / "icon.png")
    print(
        f"Staged Android payload at {payload} (maafw=={maafw_ver}, icon={icon_size[0]}x{icon_size[1]})"
    )

    if args.verify_android_runtime:
        verify_android_runtime_isolation(payload)
        print("Isolated Android Python runtime verification PASSED (zero desktop dependencies).")
        # Clean synthetic smoke profile created inside staged payload before zipping.
        smoke_cfg = payload / "config"
        if smoke_cfg.exists():
            shutil.rmtree(smoke_cfg)

    if args.zip_out is not None:
        zip_path, digest = build_package_zip(payload, args.zip_out)
        print(f"Built Android package archive {zip_path} (sha256={digest})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
