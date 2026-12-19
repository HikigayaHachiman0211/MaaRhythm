"""One-click Android phone readiness check, permission probe, and MaaRhythm auto-binding."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT_DIR / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from tools.adb_helper import (  # noqa: E402
    find_adb_executable,
    list_adb_devices,
    parse_wm_outputs,
)

# Maps Android package name -> (game_id, recommended interface.json resource name).
KNOWN_GAME_PACKAGES: dict[str, tuple[str, str]] = {
    "game.qualiarts.hololive.dreams.com": ("holodori", "holodori_jp"),
    "game.qualiarts.hololive.dreams.jp": ("holodori", "holodori_jp"),
    "com.cover.holodreams.cn": ("holodori", "holodori_cn"),
    "jp.qualiarts.holodreams": ("holodori", "holodori_jp"),
    "com.bilibili.bangdream": ("bandori", "bandori_cn"),
    "jp.co.craftegg.band": ("bandori", "bandori_jp"),
    "com.bilibili.ournotes": ("ournotes", "ournotes_cn"),
    "jp.bushiroad.ournotes": ("ournotes", "ournotes_jp"),
}

REQUIRED_OCR_FILES: tuple[str, ...] = ("det.onnx", "rec.onnx", "keys.txt")
DEFAULT_SCREENCAP_METHODS = 18446744073709551559
DEFAULT_INPUT_METHODS = 18446744073709551607


@dataclass
class PhoneReadinessReport:
    """Structured diagnostic & preparation summary for an Android ADB phone."""

    adb_path: str
    serial: str
    state: str
    brand: str = ""
    model: str = ""
    android_release: str = ""
    width: int | None = None
    height: int | None = None
    density: int | None = None
    shizuku_running: bool = False
    installed_games: list[tuple[str, str, str]] = field(default_factory=list)
    recommended_resource: str = "holodori_jp"
    screencap_ok: bool = False
    screencap_bytes: int = 0
    touch_inject_ok: bool = False
    touch_inject_error: str = ""
    stay_awake_enabled: bool = False
    ocr_models_ok: bool = False
    missing_ocr_files: list[str] = field(default_factory=list)
    bound_configs: list[str] = field(default_factory=list)
    wifi_endpoint: str = ""
    warnings: list[str] = field(default_factory=list)

    def is_ready_for_touch_automation(self) -> bool:
        """True when ADB screencap, touch injection, and OCR models are all ready."""
        return (
            self.state == "device"
            and self.screencap_ok
            and self.touch_inject_ok
            and self.ocr_models_ok
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize report cleanly as JSON-compatible dict."""
        return asdict(self)


def find_preferred_adb_executable(bundle_dir: Path | None = None) -> str | None:
    """Prefer bundled platform-tools/adb.exe when available, otherwise fall back to PATH/SDK."""
    if bundle_dir is not None:
        bundled = bundle_dir / "platform-tools" / ("adb.exe" if sys.platform == "win32" else "adb")
        if bundled.is_file():
            return str(bundled.resolve())
    return find_adb_executable()


def detect_installed_games(pm_packages_output: str) -> list[tuple[str, str, str]]:
    """Detect supported rhythm game packages from `adb shell pm list packages` output."""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for raw_line in pm_packages_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        pkg = line[len("package:") :].strip() if line.startswith("package:") else line
        if pkg in KNOWN_GAME_PACKAGES and pkg not in seen:
            seen.add(pkg)
            game_id, res_name = KNOWN_GAME_PACKAGES[pkg]
            found.append((pkg, game_id, res_name))
    return found


def parse_touch_check_result(
    returncode: int,
    stdout: str,
    stderr: str,
    brand: str = "",
) -> tuple[bool, str]:
    """Evaluate `adb shell input keyevent 0` probe output with OEM-specific remediation hints."""
    combined = f"{stdout}\n{stderr}".strip()
    lower = combined.lower()
    if returncode == 0 and not any(
        marker in lower for marker in ("securityexception", "inject_events", "permission denied")
    ):
        return True, ""

    brand_low = brand.strip().lower()
    if any(b in brand_low for b in ("realme", "oppo", "oneplus", "oplus")):
        hint = (
            "ColorOS / realmeUI 拦截了 ADB 注入权限（INJECT_EVENTS）。请在手机"
            "「设置 -> 其他设置 -> 开发者选项」中开启「禁止权限监控（Disable permission monitoring）」"
            "并重新插拔 USB 或重开 USB 调试。"
        )
    elif any(b in brand_low for b in ("xiaomi", "redmi", "poco")):
        hint = (
            "MIUI / HyperOS 拦截了模拟输入权限。请在手机「开发者选项」中开启"
            "「USB 调试（安全设置）」（允许通过 USB 调试修改权限或模拟点击）。"
        )
    elif any(b in brand_low for b in ("vivo", "iqoo")):
        hint = (
            "OriginOS 拦截了模拟点击权限。请在手机「开发者选项」中开启「USB 模拟点击」。"
        )
    else:
        hint = (
            "Android 拒绝了 ADB INJECT_EVENTS 注入。请在「开发者选项」中开启允许 USB 模拟点击 / "
            "关闭权限监控。"
        )
    detail = f"{hint}（原始错误: {combined or f'exit={returncode}'}）"
    return False, detail


def check_ocr_models(resource_root: Path) -> tuple[bool, list[str]]:
    """Verify required PaddleOCR files exist in `base/model/ocr` under a resource directory."""
    ocr_dir = resource_root / "base" / "model" / "ocr"
    missing: list[str] = []
    for fname in REQUIRED_OCR_FILES:
        fpath = ocr_dir / fname
        if not fpath.is_file() or fpath.stat().st_size <= 0:
            missing.append(str(Path("base") / "model" / "ocr" / fname))
    return len(missing) == 0, missing


def bind_mfa_instance_configs(
    bundle_dir: Path,
    adb_path: str,
    serial: str,
    resource_name: str | None = None,
) -> list[Path]:
    """Pre-bind MFAAvalonia Desktop instance configs to the active phone serial & ADB path."""
    cfg_dir = bundle_dir / "config"
    instances_dir = cfg_dir / "instances"
    instances_dir.mkdir(parents=True, exist_ok=True)

    normalized_adb = str(Path(adb_path).resolve()).replace("\\", "/")
    adb_device_payload: dict[str, Any] = {
        "Name": f"{serial}-{normalized_adb}",
        "AdbPath": normalized_adb,
        "AdbSerial": serial,
        "ScreencapMethods": DEFAULT_SCREENCAP_METHODS,
        "InputMethods": DEFAULT_INPUT_METHODS,
        "Config": "{}",
        "AgentPath": "./libs/MaaAgentBinary",
    }

    written: list[Path] = []
    existing_files = sorted(
        p for p in instances_dir.glob("*.json") if ".bak" not in p.name
    )

    if existing_files:
        for inst_file in existing_files:
            try:
                data = json.loads(inst_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            data["CurrentControllerName"] = "AndroidAdb"
            if resource_name:
                data["Resource"] = resource_name
            data["AdbDevice"] = dict(adb_device_payload)
            inst_file.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            written.append(inst_file)
        return written

    # Fresh bundle before first GUI run: seed instances from interface.json presets cleanly.
    iface_path = bundle_dir / "interface.json"
    presets: list[dict[str, Any]] = []
    if iface_path.is_file():
        iface_data = json.loads(iface_path.read_text(encoding="utf-8"))
        presets = list(iface_data.get("preset") or [])

    if not presets:
        presets = [{"name": "Default", "label": "默认配置"}]

    created_ids: list[str] = []
    first_label = ""
    for idx, preset in enumerate(presets):
        preset_key = str(preset.get("name") or f"preset_{idx}")
        inst_id = f"mfa_{idx}_{re.sub(r'[^a-z0-9]+', '_', preset_key.lower()).strip('_')}"
        inst_label = str(preset.get("label") or preset_key)
        if idx == 0:
            first_label = inst_label
        payload: dict[str, Any] = {
            "CurrentControllerName": "AndroidAdb",
            "InstanceName": inst_label,
            "InstancePresetKey": preset_key,
            "AdbDevice": dict(adb_device_payload),
        }
        if resource_name:
            payload["Resource"] = resource_name
        inst_path = instances_dir / f"{inst_id}.json"
        inst_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(inst_path)
        created_ids.append(inst_id)

    global_cfg_path = cfg_dir / "config.json"
    global_cfg: dict[str, Any] = {}
    if global_cfg_path.is_file():
        try:
            loaded = json.loads(global_cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                global_cfg = loaded
        except json.JSONDecodeError:
            global_cfg = {}
    joined_ids = ",".join(created_ids)
    global_cfg["InstanceList"] = joined_ids
    global_cfg["InstanceOrder"] = joined_ids
    global_cfg["LastActiveInstance"] = created_ids[0]
    global_cfg["LastActiveInstanceName"] = first_label
    global_cfg_path.write_text(
        json.dumps(global_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return written


def _run_adb(adb_exe: str, serial: str, *args: str, timeout: int = 12) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [adb_exe, "-s", serial, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _enable_wifi_adb(adb_exe: str, serial: str, port: int = 5555) -> str:
    ip_proc = _run_adb(adb_exe, serial, "shell", "ip", "route")
    ip_match = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)\b", ip_proc.stdout)
    subprocess.run([adb_exe, "-s", serial, "tcpip", str(port)], capture_output=True, text=True, check=True, timeout=10)
    if ip_match:
        return f"{ip_match.group(1)}:{port}"
    return f"<phone-ip>:{port}"


def prepare_phone(
    serial: str | None = None,
    bundle_dir: Path | None = None,
    resource_override: str | None = None,
    stay_awake: bool = True,
    restore_sleep: bool = False,
    check_only: bool = False,
    enable_wifi_adb: bool = False,
    launch_game: bool = False,
) -> PhoneReadinessReport:
    """Execute full ADB phone readiness checks and optionally pre-bind desktop config."""
    target_bundle = bundle_dir if bundle_dir is not None else (ROOT_DIR / "dist" / "MaaRhythm-win-x64")
    adb_exe = find_preferred_adb_executable(target_bundle if target_bundle.is_dir() else None)
    if not adb_exe:
        raise FileNotFoundError(
            "未找到 adb.exe，请安装 Android platform-tools 或运行 tools.build_windows_exe。"
        )

    subprocess.run([adb_exe, "start-server"], capture_output=True, text=True, timeout=10, check=True)
    devices = list_adb_devices(adb_exe)
    if not devices:
        subprocess.run([adb_exe, "reconnect", "offline"], capture_output=True, text=True, timeout=8)
        devices = list_adb_devices(adb_exe)
    if not devices:
        raise RuntimeError(
            "未检测到任何已连接的安卓设备。"
            "请确认：1) 使用支持数据传输的 USB 线并插入电脑主板/直连口；"
            "2) 手机下拉通知栏将 USB 用途切换为「传输文件 / MTP」；"
            "3) 已开启「开发者选项 -> USB 调试」（ColorOS 需关闭权限监控，小米需开 USB 调试安全设置）。"
            "详见 docs/CONNECTION_GUIDE.md。"
        )

    chosen = None
    if serial:
        chosen = next((d for d in devices if d.serial == serial), None)
        if chosen is None:
            raise RuntimeError(
                f"未找到指定序列号设备 {serial!r}，当前在线列表: {[(d.serial, d.state) for d in devices]}。"
                "若手机切换了无线调试端口或更换了设备，请去掉 --serial 重试。"
            )
    else:
        chosen = next((d for d in devices if d.state == "device"), devices[0])

    if chosen.state == "offline":
        subprocess.run([adb_exe, "reconnect", "offline"], capture_output=True, text=True, timeout=8)
        refreshed = list_adb_devices(adb_exe)
        chosen = next((d for d in refreshed if d.serial == chosen.serial), chosen)

    if chosen.state == "unauthorized":
        raise RuntimeError(
            f"设备 {chosen.serial} 尚未授权 USB 调试（state=unauthorized）。"
            "请解锁手机屏幕，在弹窗中勾选「一律允许使用这台计算机进行调试」并点击确定。"
        )
    if chosen.state != "device":
        raise RuntimeError(
            f"设备 {chosen.serial} ADB 状态异常：{chosen.state}。"
            "请重新插拔 USB 数据线、切换为「传输文件/MTP」模式，或在开发者选项中重新开关 USB 调试（详见 docs/CONNECTION_GUIDE.md）。"
        )

    brand = _run_adb(adb_exe, chosen.serial, "shell", "getprop", "ro.product.brand").stdout.strip()
    model = _run_adb(adb_exe, chosen.serial, "shell", "getprop", "ro.product.model").stdout.strip()
    release = _run_adb(adb_exe, chosen.serial, "shell", "getprop", "ro.build.version.release").stdout.strip()

    wm_size = _run_adb(adb_exe, chosen.serial, "shell", "wm", "size").stdout
    wm_den = _run_adb(adb_exe, chosen.serial, "shell", "wm", "density").stdout
    disp = parse_wm_outputs(wm_size, wm_den, serial=chosen.serial)

    pm_out = _run_adb(adb_exe, chosen.serial, "shell", "pm", "list", "packages", "-3").stdout
    installed = detect_installed_games(pm_out)
    recommended_res = resource_override or (installed[0][2] if installed else "holodori_jp")

    ps_out = _run_adb(adb_exe, chosen.serial, "shell", "ps", "-A").stdout
    shizuku_running = "shizuku_server" in ps_out

    cap_proc = subprocess.run(
        [adb_exe, "-s", chosen.serial, "exec-out", "screencap", "-p"],
        capture_output=True,
        timeout=15,
    )
    screencap_ok = cap_proc.returncode == 0 and cap_proc.stdout.startswith(b"\x89PNG\r\n\x1a\n")
    screencap_bytes = len(cap_proc.stdout) if screencap_ok else 0

    touch_proc = _run_adb(adb_exe, chosen.serial, "shell", "input", "keyevent", "0")
    touch_ok, touch_err = parse_touch_check_result(
        touch_proc.returncode,
        touch_proc.stdout,
        touch_proc.stderr,
        brand=brand,
    )

    stay_awake_ok = False
    if not check_only:
        if restore_sleep:
            _run_adb(adb_exe, chosen.serial, "shell", "svc", "power", "stayon", "false")
            stay_awake_ok = False
        elif stay_awake:
            stay_proc = _run_adb(adb_exe, chosen.serial, "shell", "svc", "power", "stayon", "usb")
            stay_awake_ok = stay_proc.returncode == 0
    else:
        val = _run_adb(adb_exe, chosen.serial, "shell", "settings", "get", "global", "stay_on_while_plugged_in").stdout.strip()
        stay_awake_ok = val not in {"", "0", "null"}

    res_root = (target_bundle / "resource") if (target_bundle / "resource").is_dir() else (ROOT_DIR / "assets" / "resource")
    ocr_ok, missing_ocr = check_ocr_models(res_root)

    bound: list[str] = []
    if not check_only and target_bundle.is_dir() and (target_bundle / "interface.json").is_file():
        written = bind_mfa_instance_configs(
            bundle_dir=target_bundle,
            adb_path=adb_exe,
            serial=chosen.serial,
            resource_name=recommended_res,
        )
        bound = [str(p) for p in written]

    wifi_ep = ""
    if enable_wifi_adb and not check_only:
        wifi_ep = _enable_wifi_adb(adb_exe, chosen.serial)

    if launch_game and installed and not check_only:
        pkg = installed[0][0]
        _run_adb(adb_exe, chosen.serial, "shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1")

    warnings: list[str] = []
    if not disp.matches_baseline:
        warnings.append(
            f"手机分辨率为 {disp.width}x{disp.height}（非 1280x720 16:9 标准比）；过剧情与 OCR 可通过 "
            "display_short_side=720 自适应，但打歌与模板匹配建议使用 tools.calibrate_lanes 校准轨道坐标。"
        )
    if not installed:
        warnings.append("未检测到三款支持的游戏安装包，已默认选用资源包 holodori_jp。")
    if not touch_ok:
        warnings.append(touch_err)
    if not ocr_ok:
        warnings.append(f"缺少 OCR 模型文件: {missing_ocr}")

    return PhoneReadinessReport(
        adb_path=adb_exe,
        serial=chosen.serial,
        state=chosen.state,
        brand=brand,
        model=model,
        android_release=release,
        width=disp.width,
        height=disp.height,
        density=disp.density,
        shizuku_running=shizuku_running,
        installed_games=installed,
        recommended_resource=recommended_res,
        screencap_ok=screencap_ok,
        screencap_bytes=screencap_bytes,
        touch_inject_ok=touch_ok,
        touch_inject_error=touch_err,
        stay_awake_enabled=stay_awake_ok,
        ocr_models_ok=ocr_ok,
        missing_ocr_files=missing_ocr,
        bound_configs=bound,
        wifi_endpoint=wifi_ep,
        warnings=warnings,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="One-click Android phone readiness & auto-binding.")
    parser.add_argument("--serial", default=None, help="Target ADB device serial.")
    parser.add_argument(
        "--bundle-dir",
        type=Path,
        default=ROOT_DIR / "dist" / "MaaRhythm-win-x64",
        help="Desktop bundle directory whose config/instances/*.json will be pre-bound.",
    )
    parser.add_argument("--resource", default=None, help="Override bound resource name (e.g. holodori_jp).")
    parser.add_argument("--no-stay-awake", action="store_true", help="Do not enable USB keep-awake.")
    parser.add_argument("--restore-sleep", action="store_true", help="Restore default screen sleep timeout.")
    parser.add_argument("--check-only", action="store_true", help="Check status without modifying phone or config.")
    parser.add_argument("--wifi-adb", action="store_true", help="Enable ADB over TCP/IP 5555.")
    parser.add_argument("--launch-game", action="store_true", help="Launch detected rhythm game on phone.")
    parser.add_argument("--json", action="store_true", help="Print JSON readiness report.")
    args = parser.parse_args()

    try:
        report = prepare_phone(
            serial=args.serial,
            bundle_dir=args.bundle_dir,
            resource_override=args.resource,
            stay_awake=not args.no_stay_awake,
            restore_sleep=args.restore_sleep,
            check_only=args.check_only,
            enable_wifi_adb=args.wifi_adb,
            launch_game=args.launch_game,
        )
    except Exception as exc:
        print(f"[FAILED] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if report.is_ready_for_touch_automation() else 2

    print(f"[OK] 设备已连接: {report.brand} {report.model} (Android {report.android_release}, serial={report.serial})")
    print(f"     分辨率={report.width}x{report.height} @ {report.density} DPI | Shizuku={'运行中' if report.shizuku_running else '未启动'}")
    print(f"     已装游戏={report.installed_games or '无'} -> 默认绑定资源: {report.recommended_resource}")
    print(f"     截图={'正常 (' + str(report.screencap_bytes) + ' B)' if report.screencap_ok else '失败'} | "
          f"触控注入={'正常' if report.touch_inject_ok else '被系统拦截'} | "
          f"USB常亮={'已开启' if report.stay_awake_enabled else '关闭'} | "
          f"OCR模型={'就绪' if report.ocr_models_ok else '缺失'}")
    if report.wifi_endpoint:
        print(f"     无线ADB已开启: adb connect {report.wifi_endpoint}")
    if report.bound_configs:
        print(f"     已写入桌面配置 ({len(report.bound_configs)} 个实例): {report.bound_configs[0]}")
    for warn in report.warnings:
        print(f"[WARN] {warn}")
    return 0 if report.is_ready_for_touch_automation() else 2


if __name__ == "__main__":
    raise SystemExit(main())
