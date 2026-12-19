"""ADB discovery, emulator/real-device resolution checks, and screencap helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class AdbDeviceInfo:
    """Single connected ADB emulator or physical Android device."""

    serial: str
    state: str
    description: str = ""


@dataclass
class DisplayCheckResult:
    """Result of checking device resolution & DPI against 1280x720 (240 DPI) baseline."""

    serial: str
    width: int | None = None
    height: int | None = None
    density: int | None = None
    matches_baseline: bool = False
    warning: str = ""


_WINDOWS_ADB_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMu Player 12\shell\adb.exe",
    r"D:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
    r"C:\leidian\LDPlayer9\adb.exe",
    r"D:\leidian\LDPlayer9\adb.exe",
    r"C:\Program Files\BlueStacks_nxt\HD-Adb.exe",
    r"C:\Program Files\Nox\bin\nox_adb.exe",
)


def find_adb_executable() -> str | None:
    """Locate adb executable from PATH or common Windows Android emulator folders."""
    on_path = shutil.which("adb")
    if on_path:
        return on_path

    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = list(_WINDOWS_ADB_CANDIDATES)
    if local_app:
        candidates.append(str(Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe"))

    for cand in candidates:
        if Path(cand).exists():
            return cand
    return None


def parse_adb_devices_output(raw_output: str) -> list[AdbDeviceInfo]:
    """Parse `adb devices -l` stdout into structured device entries."""
    devices: list[AdbDeviceInfo] = []
    for line in raw_output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        devices.append(
            AdbDeviceInfo(
                serial=parts[0],
                state=parts[1],
                description=parts[2] if len(parts) > 2 else "",
            )
        )
    return devices


def list_adb_devices(adb_path: str | None = None) -> list[AdbDeviceInfo]:
    """Run `adb devices -l` and return parsed connected devices."""
    exe = adb_path or find_adb_executable()
    if not exe:
        raise FileNotFoundError("adb executable not found in PATH or common emulator directories")
    proc = subprocess.run([exe, "devices", "-l"], capture_output=True, text=True, check=True, timeout=10)
    return parse_adb_devices_output(proc.stdout)


def parse_wm_outputs(size_output: str, density_output: str, serial: str = "unknown") -> DisplayCheckResult:
    """Parse `wm size` and `wm density` outputs and check 1280x720 / 240 DPI."""
    m_size = re.search(r"(\d+)\s*x\s*(\d+)", size_output)
    m_den = re.search(r"(\d+)", density_output)
    width = int(m_size.group(1)) if m_size else None
    height = int(m_size.group(2)) if m_size else None
    density = int(m_den.group(1)) if m_den else None

    is_landscape_720p = (width, height) == (1280, 720) or (width, height) == (720, 1280)
    matches = is_landscape_720p and (density in {None, 240})
    warning = ""
    if not matches:
        warning = (
            f"Device {serial} reported {width}x{height} @ {density} DPI; "
            "recommended baseline is 1280x720 @ 240 DPI."
        )
    return DisplayCheckResult(
        serial=serial,
        width=width,
        height=height,
        density=density,
        matches_baseline=matches,
        warning=warning,
    )


def check_display_baseline(serial: str, adb_path: str | None = None) -> DisplayCheckResult:
    """Query device display size and density via ADB shell."""
    exe = adb_path or find_adb_executable()
    if not exe:
        raise FileNotFoundError("adb executable not found")
    size_proc = subprocess.run(
        [exe, "-s", serial, "shell", "wm", "size"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    den_proc = subprocess.run(
        [exe, "-s", serial, "shell", "wm", "density"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return parse_wm_outputs(size_proc.stdout, den_proc.stdout, serial=serial)


def capture_screencap_png(serial: str, output_path: Path, adb_path: str | None = None) -> Path:
    """Capture a raw PNG screenshot from the target ADB device."""
    exe = adb_path or find_adb_executable()
    if not exe:
        raise FileNotFoundError("adb executable not found")
    proc = subprocess.run(
        [exe, "-s", serial, "exec-out", "screencap", "-p"],
        capture_output=True,
        check=True,
        timeout=15,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(proc.stdout)
    return output_path
