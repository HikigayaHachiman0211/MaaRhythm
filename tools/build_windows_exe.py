"""Build turnkey Windows x64 MaaRhythm.exe + MaaRhythmAgent.exe standalone bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_MFA_SOURCE = ROOT_DIR / "dist" / "apk-build" / "mfa-source"
DEFAULT_MAAFW_PYTHON = ROOT_DIR / "dist" / "apk-build" / "maafw-python-source" / "source" / "binding" / "Python"
DEFAULT_ICON_ICO = ROOT_DIR / "windows" / "icon.ico"
DEFAULT_OUTPUT_DIR = ROOT_DIR / "dist" / "MaaRhythm-win-x64"
AVALONIA_DESKTOP_VERSION = "11.3.13"


def ensure_windows_icon(
    png_path: Path = ROOT_DIR / "android" / "icon.png",
    ico_path: Path = DEFAULT_ICON_ICO,
) -> Path:
    """Convert android/icon.png into a multi-resolution Windows .ico file."""
    if ico_path.is_file():
        return ico_path
    from PIL import Image

    if not png_path.is_file():
        raise FileNotFoundError(f"Missing source launcher PNG for icon conversion: {png_path}")
    ico_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(png_path) as img:
        rgba = img.convert("RGBA")
        rgba.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
    return ico_path


def align_mfa_desktop_csproj(
    desktop_csproj: Path,
    ico_path: Path | None = None,
    output_exe_name: str = "MaaRhythm",
) -> None:
    """Align Avalonia versions, output executable name, and custom icon inside MFAAvalonia.Desktop.csproj."""
    if not desktop_csproj.is_file():
        raise FileNotFoundError(f"Missing MFAAvalonia.Desktop.csproj: {desktop_csproj}")

    tree = ET.parse(desktop_csproj)
    root = tree.getroot()
    changed = False
    for ref in root.findall(".//PackageReference"):
        name = ref.get("Include")
        if name in {"Avalonia.Desktop", "Avalonia.Diagnostics"} and ref.get("Version") != AVALONIA_DESKTOP_VERSION:
            ref.set("Version", AVALONIA_DESKTOP_VERSION)
            changed = True

    first_pg = root.find("./PropertyGroup")
    if first_pg is not None:
        desired_tags = {
            "AssemblyName": output_exe_name,
            "OutputName": output_exe_name,
        }
        if ico_path is not None:
            desired_tags["ApplicationIcon"] = str(ico_path.resolve())
        for tag, value in desired_tags.items():
            el = first_pg.find(tag)
            if el is None:
                el = ET.SubElement(first_pg, tag)
            if el.text != value:
                el.text = value
                changed = True

    if changed:
        ET.indent(tree, space="    ")
        tree.write(desktop_csproj, encoding="utf-8", xml_declaration=False)


def _run_checked(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    print(f"[RUN] {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, check=True)


def publish_mfa_desktop_exe(
    mfa_source: Path,
    ico_path: Path,
    rid: str = "win-x64",
) -> Path:
    """Publish MFAAvalonia.Desktop self-contained Windows executable named MaaRhythm.exe."""
    desktop_csproj = mfa_source / "MFAAvalonia.Desktop" / "MFAAvalonia.Desktop.csproj"
    nuget_cfg = mfa_source / "MFAAvalonia" / "NuGet.Config"
    align_mfa_desktop_csproj(desktop_csproj, ico_path=ico_path, output_exe_name="MaaRhythm")

    restore_cmd = [
        "dotnet",
        "restore",
        str(desktop_csproj),
        "-r",
        rid,
        "-p:SelfContained=true",
    ]
    if nuget_cfg.is_file():
        restore_cmd.extend(["--configfile", str(nuget_cfg)])
    _run_checked(restore_cmd, cwd=mfa_source)

    publish_cmd = [
        "dotnet",
        "publish",
        str(desktop_csproj),
        "-c",
        "Release",
        "-r",
        rid,
        "--no-restore",
        "-p:SelfContained=true",
    ]
    _run_checked(publish_cmd, cwd=mfa_source)

    candidates = [
        mfa_source / "bin" / "x64" / "Release" / rid / "publish",
        mfa_source / "bin" / "AnyCPU" / "Release" / rid / "publish",
        desktop_csproj.parent / "bin" / "Release" / "net10.0" / rid / "publish",
    ]
    for cand in candidates:
        if (cand / "MaaRhythm.exe").is_file():
            return cand
    found = list(mfa_source.rglob("publish/MaaRhythm.exe"))
    if found:
        return found[0].parent
    raise FileNotFoundError(f"Failed to locate published MaaRhythm.exe under {mfa_source}")


def build_agent_exe(
    staging_work_dir: Path,
    maafw_python_root: Path,
    ico_path: Path,
) -> Path:
    """Bundle agent/main.py + maarhythm + maa Python binding + numpy into MaaRhythmAgent.exe."""
    if not (maafw_python_root / "maa" / "agent" / "agent_server.py").is_file():
        raise FileNotFoundError(f"Missing pure-Python maa binding at {maafw_python_root / 'maa'}")

    dist_root = staging_work_dir / "pyinstaller-dist"
    work_root = staging_work_dir / "pyinstaller-build"
    spec_root = staging_work_dir / "pyinstaller-spec"
    for d in (dist_root, work_root, spec_root):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onedir",
        "--console",
        "--noconfirm",
        "--clean",
        "--name",
        "MaaRhythmAgent",
        "--icon",
        str(ico_path.resolve()),
        "--distpath",
        str(dist_root),
        "--workpath",
        str(work_root),
        "--specpath",
        str(spec_root),
        "--paths",
        str((ROOT_DIR / "agent").resolve()),
        "--paths",
        str(maafw_python_root.resolve()),
        "--collect-submodules",
        "maarhythm",
        "--collect-submodules",
        "maa",
        "--hidden-import",
        "strenum",
        "--hidden-import",
        "numpy",
        "--exclude-module",
        "cv2",
        "--exclude-module",
        "PIL",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "matplotlib",
        str((ROOT_DIR / "agent" / "main.py").resolve()),
    ]
    _run_checked(cmd, cwd=ROOT_DIR)

    agent_dir = dist_root / "MaaRhythmAgent"
    if not (agent_dir / "MaaRhythmAgent.exe").is_file():
        raise FileNotFoundError(f"PyInstaller output missing {agent_dir / 'MaaRhythmAgent.exe'}")
    return agent_dir


def _ignore_python_cache(_dir: str, names: list[str]) -> list[str]:
    return [n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))]


def _copy_platform_tools_if_present(output_dir: Path) -> None:
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local_app) / "Android" / "Sdk" / "platform-tools" if local_app else None,
        Path(os.environ.get("ANDROID_HOME", "")) / "platform-tools"
        if os.environ.get("ANDROID_HOME")
        else None,
    ]
    for cand in candidates:
        if cand is None or not (cand / "adb.exe").is_file():
            continue
        dst = output_dir / "platform-tools"
        dst.mkdir(parents=True, exist_ok=True)
        for fname in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll"):
            src = cand / fname
            if src.is_file():
                shutil.copy2(src, dst / fname)
        return


def _install_holodori_chart_library(archive_path: Path, output_dir: Path) -> int:
    """Validate and install a catalog ZIP into the desktop ChartRepository layout."""
    if str(ROOT_DIR / "agent") not in sys.path:
        sys.path.insert(0, str(ROOT_DIR / "agent"))
    from maarhythm.rhythm.chart_cache import parse_local_holodori_chart

    installed = output_dir / "data" / "charts" / "holodori"
    pending: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    total_bytes = 0
    with ZipFile(archive_path) as archive:
        entries = [entry for entry in archive.infolist() if entry.filename.endswith(".json")]
        if not entries or len(entries) > 1000:
            raise ValueError("Chart ZIP must contain 1–1000 root-level charts")
        for entry in entries:
            name = Path(entry.filename).name
            if entry.filename != name or name in seen or len(name) > 120 or entry.file_size <= 0 or entry.file_size > 8 * 1024 * 1024:
                raise ValueError(f"Unsafe, duplicate, or oversized chart ZIP entry: {entry.filename}")
            seen.add(name)
            raw = archive.read(entry)
            total_bytes += len(raw)
            if total_bytes > 512 * 1024 * 1024:
                raise ValueError("Expanded chart ZIP exceeds 512 MiB")
            stem = Path(name).stem
            song_id, separator, difficulty = stem.rpartition("_")
            if not separator or not song_id or difficulty not in {"easy", "normal", "hard", "expert"}:
                raise ValueError(f"Invalid Holodori chart filename: {name}")
            parse_local_holodori_chart(raw, song_id, difficulty)
            pending.append((name, raw))

        extras = {"catalog.csv", "unavailable-charts.csv", "README.txt"}
        for entry in archive.infolist():
            if entry.filename in extras:
                pending.append((entry.filename, archive.read(entry)))

    collisions = [name for name, _ in pending if (installed / name).exists()]
    if collisions:
        raise FileExistsError("Refusing to overwrite desktop charts: " + ", ".join(collisions[:8]))
    installed.mkdir(parents=True, exist_ok=True)
    for name, raw in pending:
        (installed / name).write_bytes(raw)
    return len(seen)


_ONE_CLICK_BAT_BODY = """@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\\" set "ROOT=%ROOT:~0,-1%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\\prepare_phone.ps1" -Root "%ROOT%"
if errorlevel 1 (
  pause
  exit /b 1
)
echo 正在启动 MaaRhythm.exe ...
start "" "%ROOT%\\MaaRhythm.exe"
endlocal
"""

_PREPARE_PHONE_PS1_BODY = r"""param(
    [string]$Root = $PSScriptRoot,
    [switch]$WifiAdb
)

$ErrorActionPreference = "Stop"
$adb = Join-Path $Root "platform-tools\adb.exe"
if (-not (Test-Path $adb)) {
    Write-Host "[ERR] 未找到 $adb" -ForegroundColor Red
    exit 1
}

function Get-AdbDeviceRows {
    param([string]$AdbExe)
    $raw = & $AdbExe devices -l
    $rows = @()
    foreach ($line in $raw) {
        if ($line -match '^(\S+)\s+(device|unauthorized|offline|authorizing)\b') {
            $rows += [pscustomobject]@{ Serial = $matches[1]; State = $matches[2] }
        }
    }
    return $rows
}

Write-Host "=== MaaRhythm 一键手机准备与启动 ===" -ForegroundColor Cyan
& $adb start-server | Out-Null

$devs = @(Get-AdbDeviceRows -AdbExe $adb)
if ($devs.Count -eq 0 -or ($devs | Where-Object { $_.State -eq "offline" }).Count -gt 0) {
    $null = & $adb reconnect offline 2>&1
    Start-Sleep -Milliseconds 700
    $devs = @(Get-AdbDeviceRows -AdbExe $adb)
}
if ($devs.Count -eq 0) {
    Write-Host "[INFO] 首次扫描未发现设备，尝试重启一次 ADB 服务后重扫..." -ForegroundColor Yellow
    $null = & $adb kill-server 2>&1
    $null = & $adb start-server 2>&1
    Start-Sleep -Milliseconds 800
    $devs = @(Get-AdbDeviceRows -AdbExe $adb)
}

if ($devs.Count -eq 0) {
    Write-Host "[ERR] 仍未检测到任何手机或模拟器。" -ForegroundColor Red
    Write-Host "  1) 确认 USB 线支持数据传输并直插电脑主机接口（避免只充电线/松动扩展坞）" -ForegroundColor Yellow
    Write-Host "  2) 手机通知栏将 USB 用途切换为「传输文件 / File Transfer / MTP」" -ForegroundColor Yellow
    Write-Host "  3) 开启「开发者选项 -> USB 调试」（ColorOS 关禁止权限监控；小米开 USB 调试安全设置）" -ForegroundColor Yellow
    Write-Host "  4) 详细排查指南见：$(Join-Path $Root 'docs\CONNECTION_GUIDE.md')" -ForegroundColor Cyan
    exit 1
}

$ready = $devs | Where-Object { $_.State -eq "device" } | Select-Object -First 1
$unauth = $devs | Where-Object { $_.State -eq "unauthorized" -or $_.State -eq "authorizing" } | Select-Object -First 1
$off = $devs | Where-Object { $_.State -eq "offline" } | Select-Object -First 1
if (-not $ready -and $unauth) {
    Write-Host "[ERR] 手机 $($unauth.Serial) 等待授权（$($unauth.State)）：请解锁手机，勾选「一律允许使用这台计算机」并点击允许。" -ForegroundColor Yellow
    exit 1
}
if (-not $ready -and $off) {
    Write-Host "[ERR] 手机 $($off.Serial) 状态为 offline：请重新插拔数据线并切换为「传输文件/MTP」，或在开发者选项中重开 USB 调试。" -ForegroundColor Yellow
    exit 1
}
if (-not $ready) {
    Write-Host "[ERR] 未找到可用的 device 状态设备（当前：$($devs | ForEach-Object { "$($_.Serial):$($_.State)" } -join ', ')）。" -ForegroundColor Red
    exit 1
}

$serial = [string]$ready.Serial
if ([string]::IsNullOrWhiteSpace($serial)) {
    Write-Host "[ERR] 读取到的设备序列号为空。" -ForegroundColor Red
    exit 1
}

$brand = ((& $adb -s $serial shell getprop ro.product.brand) | Out-String).Trim()
$model = ((& $adb -s $serial shell getprop ro.product.model) | Out-String).Trim()
Write-Host "[OK] 已连接手机: $brand $model ($serial)" -ForegroundColor Green

& $adb -s $serial shell svc power stayon usb | Out-Null

$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$injOut = ((& $adb -s $serial shell input keyevent 0 2>&1) | Out-String).Trim()
$injCode = $LASTEXITCODE
$ErrorActionPreference = $prevPref
if ($injCode -ne 0 -or $injOut -match 'SecurityException|INJECT_EVENTS|permission denied') {
    Write-Host "[WARN] 触控注入被系统权限拦截！realme/OPPO 请开启「开发者选项->禁止权限监控」；小米请开启「USB调试(安全设置)」。" -ForegroundColor Yellow
} else {
    Write-Host "[OK] 截图与触控注入权限均正常" -ForegroundColor Green
}

$pkgs = ((& $adb -s $serial shell pm list packages -3) | Out-String)
$res = "holodori_jp"
if ($pkgs -match 'game\.qualiarts\.hololive\.dreams\.(?:com|jp)|jp\.qualiarts\.holodreams') {
    $res = "holodori_jp"
} elseif ($pkgs -match 'com\.cover\.holodreams\.cn') {
    $res = "holodori_cn"
} elseif ($pkgs -match 'com\.bilibili\.bangdream') {
    $res = "bandori_cn"
} elseif ($pkgs -match 'jp\.co\.craftegg\.band') {
    $res = "bandori_jp"
} elseif ($pkgs -match 'com\.bilibili\.ournotes') {
    $res = "ournotes_cn"
} elseif ($pkgs -match 'jp\.bushiroad\.ournotes') {
    $res = "ournotes_jp"
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$cfgDir = Join-Path $Root "config"
$instDir = Join-Path $cfgDir "instances"
New-Item -ItemType Directory -Force -Path $instDir | Out-Null

$normAdb = $adb.Replace("\", "/")
$adbObj = [ordered]@{
    Name = "$serial-$normAdb"
    AdbPath = $normAdb
    AdbSerial = $serial
    ScreencapMethods = [uint64]18446744073709551559
    InputMethods = [uint64]18446744073709551607
    Config = "{}"
    AgentPath = "./libs/MaaAgentBinary"
}

$existing = Get-ChildItem $instDir -Filter "*.json" | Where-Object { $_.Name -notlike "*.bak*" }
if ($existing.Count -gt 0) {
    foreach ($file in $existing) {
        $j = Get-Content $file.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
        $j | Add-Member -NotePropertyName CurrentControllerName -NotePropertyValue "AndroidAdb" -Force
        $j | Add-Member -NotePropertyName Resource -NotePropertyValue $res -Force
        $j | Add-Member -NotePropertyName AdbDevice -NotePropertyValue $adbObj -Force
        $text = $j | ConvertTo-Json -Depth 12
        [System.IO.File]::WriteAllText($file.FullName, $text + "`n", $utf8NoBom)
    }
} else {
    $ifacePath = Join-Path $Root "interface.json"
    $iface = Get-Content $ifacePath -Raw -Encoding UTF8 | ConvertFrom-Json
    $ids = @()
    $firstLbl = ""
    $idx = 0
    foreach ($p in $iface.preset) {
        $slug = ($p.name.ToLower() -replace '[^a-z0-9]+', '_').Trim('_')
        $id = "mfa_${idx}_${slug}"
        if ($idx -eq 0) { $firstLbl = [string]$p.label }
        $instPayload = [ordered]@{
            CurrentControllerName = "AndroidAdb"
            InstanceName = [string]$p.label
            InstancePresetKey = [string]$p.name
            Resource = $res
            AdbDevice = $adbObj
        }
        $instPath = Join-Path $instDir "$id.json"
        [System.IO.File]::WriteAllText($instPath, ($instPayload | ConvertTo-Json -Depth 12) + "`n", $utf8NoBom)
        $ids += $id
        $idx++
    }
    $gPath = Join-Path $cfgDir "config.json"
    if (Test-Path $gPath) {
        $g = Get-Content $gPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } else {
        $g = [pscustomobject]@{}
    }
    $joined = $ids -join ","
    $g | Add-Member -NotePropertyName InstanceList -NotePropertyValue $joined -Force
    $g | Add-Member -NotePropertyName InstanceOrder -NotePropertyValue $joined -Force
    $g | Add-Member -NotePropertyName LastActiveInstance -NotePropertyValue $ids[0] -Force
    $g | Add-Member -NotePropertyName LastActiveInstanceName -NotePropertyValue $firstLbl -Force
    [System.IO.File]::WriteAllText($gPath, ($g | ConvertTo-Json -Depth 8) + "`n", $utf8NoBom)
}

if ($WifiAdb) {
    try {
        $ipRoute = ((& $adb -s $serial shell ip route) | Out-String)
        & $adb -s $serial tcpip 5555 | Out-Null
        if ($ipRoute -match '\bsrc\s+(\d+\.\d+\.\d+\.\d+)\b') {
            $wifiTarget = "$($matches[1]):5555"
            Start-Sleep -Milliseconds 600
            $null = & $adb connect $wifiTarget 2>&1
            Write-Host "[OK] 无线 ADB 已启用：$wifiTarget（可输入 adb connect $wifiTarget 连接）" -ForegroundColor Green
        } else {
            Write-Host "[OK] 已开启手机 TCP/IP 5555 调试端口，请在手机 Wi-Fi 详情查看 IP 后连接 <IP>:5555" -ForegroundColor Yellow
        }
    } catch {
        Write-Host "[WARN] 开启无线 ADB 失败：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}

Write-Host "[OK] 已自动绑定设备 $serial 与资源包 $res" -ForegroundColor Green
exit 0
"""


def _write_one_click_launcher(output_dir: Path) -> Path:
    ps1_path = output_dir / "prepare_phone.ps1"
    ps1_path.write_text(_PREPARE_PHONE_PS1_BODY.replace("\r\n", "\n").replace("\n", "\r\n"), encoding="utf-8-sig")

    bat_path = output_dir / "一键连接手机并启动.bat"
    bat_path.write_text(_ONE_CLICK_BAT_BODY.replace("\r\n", "\n").replace("\n", "\r\n"), encoding="utf-8")
    return bat_path


def assemble_windows_bundle(
    output_dir: Path,
    gui_publish_dir: Path,
    agent_dir: Path,
) -> Path:
    """Merge MFAAvalonia GUI, MaaRhythmAgent.exe, assets, charts, and interface.json."""
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"Build into a new or empty directory to preserve user settings: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)

    shutil.copytree(gui_publish_dir, output_dir, dirs_exist_ok=True, ignore=_ignore_python_cache)

    exe_path = output_dir / "MaaRhythm.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected launcher executable missing: {exe_path}")

    shutil.copytree(agent_dir, output_dir / "MaaRhythmAgent", ignore=_ignore_python_cache)
    shutil.copytree(ROOT_DIR / "assets" / "resource", output_dir / "resource", ignore=_ignore_python_cache)
    shutil.copytree(ROOT_DIR / "assets" / "charts", output_dir / "data" / "charts", ignore=_ignore_python_cache)
    cap_dex = ROOT_DIR / "assets" / "libs" / "maarhythm_cap.dex"
    if not cap_dex.is_file():
        from tools.build_android_cap import build_dex

        build_dex(cap_dex)
    if cap_dex.is_file():
        (output_dir / "libs").mkdir(parents=True, exist_ok=True)
        shutil.copy2(cap_dex, output_dir / "libs" / "maarhythm_cap.dex")
    shutil.copy2(ROOT_DIR / "README.md", output_dir / "README.md")
    (output_dir / "docs").mkdir(exist_ok=True)
    for doc_name in (
        "USER_GUIDE.md",
        "DESKTOP_SONG_SELECTION.md",
        "CONNECTION_GUIDE.md",
        "ANDROID_APK_GUIDE.md",
        "ANDROID_ACCESSIBILITY.md",
        "HOLODORI_CHART_LIBRARY.md",
    ):
        src_doc = ROOT_DIR / "docs" / doc_name
        if src_doc.is_file():
            shutil.copy2(src_doc, output_dir / "docs" / doc_name)
    if (ROOT_DIR / "LICENSE").is_file():
        shutil.copy2(ROOT_DIR / "LICENSE", output_dir / "LICENSE")
    if (ROOT_DIR / "THIRD_PARTY_NOTICES.md").is_file():
        shutil.copy2(ROOT_DIR / "THIRD_PARTY_NOTICES.md", output_dir / "THIRD_PARTY_NOTICES.md")

    _write_one_click_launcher(output_dir)

    # Stage interface.json configured to launch bundled MaaRhythmAgent.exe with zero external Python.
    iface = json.loads((ROOT_DIR / "assets" / "interface.json").read_text(encoding="utf-8"))
    iface["agent"] = {
        "child_exec": "./MaaRhythmAgent/MaaRhythmAgent.exe",
        "child_args": [],
    }
    (output_dir / "interface.json").write_text(
        json.dumps(iface, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    _copy_platform_tools_if_present(output_dir)

    from tools.validate_assets import validate_all

    errors = validate_all(assets_dir=output_dir, schemas_dir=ROOT_DIR / "schemas")
    if errors:
        raise RuntimeError("Windows bundle asset validation failed:\n" + "\n".join(errors))

    # Smoke-test frozen MaaRhythmAgent.exe against real bundled MaaAgentServer.dll.
    proc = subprocess.run(
        [str(output_dir / "MaaRhythmAgent" / "MaaRhythmAgent.exe"), "--check"],
        cwd=str(output_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    print(proc.stdout.strip(), flush=True)
    if "MAARHYTHM_AGENT_CHECK_OK" not in proc.stdout or "MAA_AVAILABLE=True" not in proc.stdout:
        raise RuntimeError(
            "MaaRhythmAgent.exe failed real MaaFramework DLL check:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return output_dir


def _build_verified_ap_cases(
    manifest_path: Path,
    installed_ids: set[tuple[str, str]] | None = None,
) -> list[dict[str, object]]:
    """Build interface select cases from the SSOT verified Pure-AP manifest."""
    if not manifest_path.is_file():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest.get("verified_charts", [])
    if installed_ids:
        matched = [e for e in entries if (e.get("song_id"), e.get("difficulty")) in installed_ids]
        if matched:
            entries = matched
    cases: list[dict[str, object]] = []
    for entry in entries:
        sid = str(entry["song_id"])
        diff = str(entry.get("difficulty", "expert"))
        cases.append({
            "name": f"verified_holodori_{sid}_{diff}",
            "label": str(entry["label"]),
            "pipeline_override": {"AutoLiveSongSelection": {"attach": {
                "selected_game": "holodori",
                "selected_song_id": sid,
                "selected_difficulty": diff,
            }}},
        })
    return cases


def configure_song_picker(bundle_dir: Path) -> int:
    """Populate searchable interface cases from charts actually present in this bundle."""
    if str(ROOT_DIR / "agent") not in sys.path:
        sys.path.insert(0, str(ROOT_DIR / "agent"))
    from maarhythm.config.models import GameId
    from maarhythm.rhythm.chart_cache import ChartRepository
    from maarhythm.rhythm.song_catalog import SongCatalog

    path = bundle_dir / "interface.json"
    interface = json.loads(path.read_text(encoding="utf-8"))
    option = interface["option"]["LiveSongChoice"]
    cases = [next(case for case in option["cases"] if case["name"] == "Auto")]
    repository = ChartRepository(bundle_dir / "data" / "charts")
    holodori_installed: set[tuple[str, str]] = set()
    for game in GameId:
        catalog = SongCatalog.load(repository, game)
        if game == GameId.HOLODORI:
            holodori_installed = {(c.song_id, c.difficulty) for c in catalog.choices}
        for choice in catalog.choices:
            cases.append({
                "name": f"{game.value}_{choice.song_id}_{choice.difficulty}",
                "label": choice.label,
                "pipeline_override": {"AutoLiveSongSelection": {"attach": {
                    "selected_game": game.value,
                    "selected_song_id": choice.song_id,
                    "selected_difficulty": choice.difficulty,
                }}},
            })
    option["cases"] = cases
    verified_opt = interface.get("option", {}).get("VerifiedApSongChoice")
    if isinstance(verified_opt, dict):
        manifest_path = bundle_dir / "resource" / "games" / "holodori" / "common" / "data" / "holodori_verified_ap.json"
        if not manifest_path.is_file():
            manifest_path = ROOT_DIR / "assets" / "resource" / "games" / "holodori" / "common" / "data" / "holodori_verified_ap.json"
        v_cases = _build_verified_ap_cases(manifest_path, holodori_installed)
        if v_cases:
            verified_opt["cases"] = v_cases
            verified_opt["default_case"] = v_cases[0]["name"]
            cal_opt = interface.get("option", {}).get("CalibrateSongChoice")
            if isinstance(cal_opt, dict):
                auto_case = next((c for c in cal_opt.get("cases", []) if c.get("name") == "Auto"), None)
                cal_opt["cases"] = [*v_cases, *([auto_case] if auto_case is not None else [])]
                cal_opt["default_case"] = v_cases[0]["name"]
    path.write_text(json.dumps(interface, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(cases) - 1


def build_zip_archive(bundle_dir: Path, zip_path: Path) -> tuple[Path, str]:
    """Compress the standalone Windows bundle directory into a portable zip + .sha256."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    files = sorted(
        p for p in bundle_dir.rglob("*")
        if p.is_file() and p.relative_to(bundle_dir).parts[0].casefold() not in {"config", "logs", "debug", "screenshots"}
    )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in files:
            arcname = f"{bundle_dir.name}/{file_path.relative_to(bundle_dir).as_posix()}"
            zf.write(file_path, arcname=arcname)
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path = zip_path.with_name(f"{zip_path.name}.sha256")
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return zip_path, digest


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone Windows MaaRhythm.exe package.")
    parser.add_argument("--mfa-source", type=Path, default=DEFAULT_MFA_SOURCE)
    parser.add_argument("--maafw-python", type=Path, default=DEFAULT_MAAFW_PYTHON)
    parser.add_argument("--icon", type=Path, default=DEFAULT_ICON_ICO)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--zip-out", type=Path, default=None)
    parser.add_argument(
        "--holodori-auto-archive",
        type=Path,
        help="Optionally bundle the pinned official Holodori-Auto v1.3.1 Windows release.",
    )
    parser.add_argument(
        "--holodori-auto-source-archive",
        type=Path,
        help="Matching official Holodori-Auto v1.3.1 source archive, retained for license compliance.",
    )
    parser.add_argument("--seven-zip", type=Path, help="7z.exe used to unpack --holodori-auto-archive.")
    parser.add_argument("--chart-library", type=Path, help="Optional validated Holodori chart ZIP installed in data/charts/holodori.")
    args = parser.parse_args()
    if args.output_dir.exists() and any(args.output_dir.iterdir()):
        raise FileExistsError(f"Choose a new output directory; existing files are preserved: {args.output_dir}")

    from tools.validate_assets import validate_all

    errors = validate_all(assets_dir=ROOT_DIR / "assets", schemas_dir=ROOT_DIR / "schemas")
    if errors:
        raise RuntimeError("Source asset validation failed:\n" + "\n".join(errors))

    ico = ensure_windows_icon(ROOT_DIR / "android" / "icon.png", args.icon)
    gui_publish_dir = publish_mfa_desktop_exe(args.mfa_source, ico)
    agent_dir = build_agent_exe(ROOT_DIR / "dist" / "win-build-work", args.maafw_python, ico)
    bundle = assemble_windows_bundle(args.output_dir, gui_publish_dir, agent_dir)
    if args.chart_library is not None:
        count = _install_holodori_chart_library(args.chart_library, bundle)
        print(f"Installed {count} Holodori charts in the Windows bundle.")
    count = configure_song_picker(bundle)
    print(f"Configured {count} searchable chart choices.")
    if args.holodori_auto_archive is not None:
        from tools.package_holodori_auto import stage_release

        stage_release(
            args.holodori_auto_archive,
            bundle / "Holodori-Auto",
            args.seven_zip,
            args.holodori_auto_source_archive,
        )
    print(f"Standalone Windows bundle ready: {bundle / 'MaaRhythm.exe'}")

    if args.zip_out is not None:
        zip_path, digest = build_zip_archive(bundle, args.zip_out)
        print(f"Created Windows archive: {zip_path} (sha256={digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
