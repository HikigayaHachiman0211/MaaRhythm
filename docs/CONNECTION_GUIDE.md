# 设备连接与故障排查指南（ADB / 无线调试 / 模拟器 / 单 APK / Steam Win32）

本文汇总了 **MaaRhythm 桌面版** 与 **Android 单 APK 版** 在真机和电脑环境下的标准连接流程、品牌系统权限开关、防断连建议以及常见报错的快速定位方式。

> **新手入门推荐**：完整操作步骤、6 套预设说明与校准教程请先阅读 [保姆级完整使用手册](USER_GUIDE.md)，或在软件内点击 **设置 → 关于 → 显示公告** 查看内置指南。

---

## 1. Windows 一键连真机（推荐首次使用）

1. 使用 **支持数据传输的 USB 数据线** 连接手机与电脑（优先使用机箱后置或主板直连口，避免只供电不传数据的充电线与接触不良的 USB 扩展坞）。
2. 在手机上：
   - 打开 **设置 → 关于手机 → 连续点击“版本号” 7 次** 激活开发者模式。
   - 进入 **设置 → 开发者选项**，开启 **USB 调试**。
   - 若系统出现 **USB 用途 / 充电模式弹窗**，切换为 **传输文件 / MTP**（部分机型“仅充电”模式下不会暴露 ADB 接口）。
   - 按品牌打开模拟触控权限（见第 2 节）。
3. 在桌面发布包根目录双击 **`一键连接手机并启动.bat`**（或在源码目录运行）：
   ```powershell
   python -m tools.prepare_phone --launch-game
   ```
   脚本会自动检测并唤醒 `platform-tools/adb.exe`、校验截图与 `INJECT_EVENTS` 触控权限、开启 `svc power stayon usb`（插线时防息屏断连），并将在线设备写入 `config/instances/*.json`（含 `AgentPath: "./libs/MaaAgentBinary"`）。

---

## 2. 各品牌安卓手机必填权限开关

能看到设备但 **无法点击屏幕**，或 `prepare_phone` 提示 `INJECT_EVENTS` / `SecurityException` 时，请按手机品牌检查以下设置：

| 品牌 / 系统 | 开发者选项中必须开启的开关 |
| :--- | :--- |
| **realme / OPPO / OnePlus (ColorOS / realmeUI)** | 开启 **“禁止权限监控（Disable permission monitoring）”**；并在弹窗提示选择“仅充电时”改选 **传输文件/MTP** |
| **小米 / Redmi / POCO (MIUI / HyperOS)** | 开启 **“USB 调试（安全设置）”**（允许通过 USB 调试修改权限或模拟点击，需插卡/登录账号一次确认） |
| **vivo / iQOO (OriginOS)** | 开启 **“USB 模拟点击”** |
| **华为 / 荣耀 (HarmonyOS / MagicOS)** | 开启 **“仅充电模式下允许 ADB 调试”**，插线确认允许调试弹窗 |

> 修改上述开关后，建议在手机上关闭再重新开启一次「USB 调试」，并重新插拔数据线或点击软件右上角刷新按钮。

---

## 3. 常见报错与 ADB 状态排查

软件已支持在连接失败或点击刷新时自动执行 `adb devices -l` 状态探测，并在右下角弹窗与监控日志中直接给出具体原因：

| 提示状态 / 报错 | 含义 | 解决方法 |
| :--- | :--- | :--- |
| **`unauthorized`** / 等待手机授权 | 手机尚未确认电脑 RSA 公钥 | 解锁手机屏幕，在弹出的“允许 USB 调试？”窗口勾选 **“一律允许使用这台计算机”** 并点击确定，再点刷新。若没弹窗，在开发者选项点 **“撤销 USB 调试授权”** 后重插数据线。 |
| **`offline`** | ADB 通道半断开或 USB 传输异常 | 重新插拔 USB 线；通知栏切换 USB 模式为 **传输文件/MTP**；在开发者选项中重开 **USB 调试**；或在命令行运行 `platform-tools\adb.exe reconnect offline`。 |
| **`not_found`** / 未检测到设备 | 电脑未识别到任何手机或模拟器 | 1. 确认不是仅充电线，尝试换一根原装数据线与 USB 接口；<br>2. 手机重新开启 USB 调试并选 MTP；<br>3. 检查电脑设备管理器是否有带黄色叹号的 `ADB Interface` 驱动（可重装手机官方助手驱动或 Google USB Driver，之后卸载/退出占用 ADB 的手机助手）。 |
| **`serial_mismatch`** | 旧配置记住了另一个序列号（或无线调试端口变化） | 点击工具栏 **刷新设备** 重新选中当前在线设备即可（无线调试重开后端口经常会变）。 |
| **`adb_missing`** | 原先保存的外置 `adb.exe` 路径已失效 | 新版程序会自动回退到包内自带的 `platform-tools\adb.exe`。若包内文件被误删，请重新解压完整发布包或到 **连接设置 → ADB 路径** 手动指定。 |
| **设备在线但控制器握手失败** | 其他软件占用了 `adb` 端口（如 Android Studio、手机助手、投屏软件、旧版 `adb.exe` 版本冲突） | 关闭其他手机助手/投屏工具；若曾有不同版本 `adb.exe` 驻留内存，在命令行执行 `adb kill-server`，再在 MaaRhythm 中点刷新/重连。 |

---

## 4. 为什么游玩途中或放置后容易断连？

常见导致中途断连的原因及应对措施：

1. **手机锁屏或息屏休眠**：部分系统锁屏后会断开 USB 数据或降频断网。建议运行一次 `一键连接手机并启动.bat`（会启用 `svc power stayon usb`），或在手机「开发者选项」中开启 **“不锁定屏幕（充电时保持唤醒）”**。
2. **数据线松动 / Windows USB 选择性暂停**：尽量插台式机主板直连 USB 口，笔记本可在 **控制面板 → 电源选项 → 更改计划设置 → 更改高级电源设置 → USB 设置 → USB 选择性暂停设置** 设为 **“已禁用”**。
3. **打歌前未先唤醒软件连接**：建议每次打开手机游戏并停在稳定页面（如单曲确认页）后，再点击 MaaRhythm 顶部刷新按钮确认设备在线后启动任务；长时间未操作后重新插线，请先点刷新确认列表恢复在线。

---

## 5. Wi-Fi 无线 ADB（免数据线）

> ⚠️ **注意**：无线网络存在毫秒级传输抖动，冲击 **Strict AP** 尤其是 Lv.28~30 高难曲目时优先建议 **有线 USB 连接**。若切换有线/无线模式，建议开启一次「曲终自动校准偏移」以适应新链路延迟。

### 方法 A：有线切无线（稳定推荐，适用于支持 TCP/IP 的机型）
1. 先用 USB 线连好手机，运行一键切换参数：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\prepare_phone.ps1 -WifiAdb
   ```
   或在源码环境运行：
   ```powershell
   python -m tools.prepare_phone --wifi-adb
   ```
2. 脚本会开启手机 `5555` 端口并输出 `<手机IP>:5555`。拔掉 USB 线后，在电脑执行或点击软件中的「编辑自定义设备」输入 `<手机IP>:5555` 连接即可。

### 方法 B：Android 11+ 免数据线配对（开发者选项直接配对）
1. 确保手机与电脑连在同一局域网（同路由器 Wi-Fi）。
2. 手机进入 **开发者选项 → 无线调试 → 使用配对码配对设备**，记录 IP、配对端口与 6 位配对码。
3. 电脑运行：
   ```powershell
   .\platform-tools\adb.exe pair <IP>:<配对端口>
   # 按提示输入 6 位配对码
   .\platform-tools\adb.exe connect <IP>:<无线调试主界面端口>
   ```
4. 回到 MaaRhythm 点击右上角 **刷新**，即可在控制器下拉框中看到无线设备。

---

## 6. 电脑安卓模拟器连接（MuMu / 雷电 / BlueStacks 等）

1. 将模拟器分辨率设置为 **1280 × 720（DPI 240）**。
2. 在模拟器设置中开启 **“开启 ADB 调试”**（部分模拟器默认仅监听本地端口如 `127.0.0.1:16384`、`127.0.0.1:7555` 或 `127.0.0.1:5555`）。
3. 先启动模拟器再运行 MaaRhythm 点击刷新；若未自动扫出，可在控制器下拉框右侧点击 **编辑** 手动填入模拟器提供的 `IP:端口`。

---

## 7. Steam Win32 桌面版与 Android 单 APK

- **Steam `hololive Dreams` PC 版（Win32）**：
  - 在控制器类型选择 **`hololive Dreams 电脑版 (Steam Win32)`**。
  - Steam 启动项建议配置为 `-popupwindow -screen-width 1280 -screen-height 720`，默认 6 轨键位 `S D F J K L`，游戏窗口需保持在前台。
  - 若游戏以管理员权限运行，请同样以管理员权限运行 `MaaRhythm.exe`，否则 Windows UIPI 会拦截键盘发送。
- **Android 独立单 APK 版**：
  - 无需电脑连线，但需配合 **Shizuku**（在手机内通过自带「无线调试」激活 Shizuku 服务并授权给 MaaRhythm APK）完成多点触控打歌，详见 [`docs/ANDROID_APK_GUIDE.md`](ANDROID_APK_GUIDE.md)。
