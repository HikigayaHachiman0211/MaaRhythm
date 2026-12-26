# MaaRhythm

[![Version](https://img.shields.io/badge/version-0.4.16-blue.svg)](https://github.com/HikigayaHachiman0211/MaaRhythm/releases/tag/v0.4.16)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](pyproject.toml)
[![Android](https://img.shields.io/badge/android-8.0%2B%20(arm64)-3DDC84.svg)](docs/ANDROID_APK_GUIDE.md)

基于 **MaaFramework (Project Interface V2)** + **MFAAvalonia** + **Python AgentServer** 构建的开源音游自动化套件，当前主力深度实测支持 **`hololive Dreams` 谱面自动打歌、一键延迟校准与批量推 AP**，底层架构同时兼容 **`BanG Dream! 少女乐团派对！`** 与 **`BanG Dream! Our Notes`**。

> [!WARNING]
> **合规与封号风险提示**
> 第三方自动化操作（尤其是自动打歌）违反多数网络音游的服务条款（ToS），存在被警告、扣除成绩、移除排名甚至封号的风险。本项目坚持纯视觉黑盒交互（**不注入客户端进程、不篡改游戏内存、不伪造网络包**），且内置付费/抽卡/续关强制暂停护栏。请仅在充分理解并接受风险的前提下自行决定使用范围。

> [!TIP]
> **完全没用过的新手？** 先看下面「一、先看能力边界」确认是否符合你的游戏和设备，再跟着「三、0 基础新手 5 分钟上手」操作即可！软件内置了 4 篇弹窗式新手教程，启动即看，随时可在 **设置 → 关于 → 显示公告** 重新打开。

---

## 一、先看能力边界：当前能做什么、不能做什么？

为了避免新手浪费时间踩坑，这里如实列出 **`v0.4.16`** 各游戏与平台的真实状态（不夸大、不隐瞒限制）：

### 1. 各游戏 × 平台能力矩阵

| 游戏 / 运行通道 | 当前状态 | 真实能力边界说明 |
| :--- | :---: | :--- |
| **`hololive Dreams`（日服/英文界面）· Windows 电脑 + 手机 USB ADB** | **主力可用（深度实测）** | 真机已实测通过 **28 首 EX28–30 纯 AP**（Lv.30 全 2 首、已解锁 Lv.29 全 6 首、已解锁 Lv.28 全 20 首）；支持 261 首歌 / **1042 份可用谱面**（日服 2026-12-26 快照，HolodoriDB `51d9af0` / archive `rev 134`；仅 2 份上游源异常不可用）、中/英/日双语+歌手搜歌、纯 NumPy 曲绘视觉识曲、局中 `FAST/SLOW` 实时闭环纠偏、53 套角色轨道皮肤与 3 套音符皮肤兼容、破 AP / `No Life` 自动重试。 |
| **`hololive Dreams` · Android 单 APK 无障碍模式（免电脑/免 Shizuku）** | **实验可用** | 真机已实测通过 **8 首纯 AP**（EX30 2/2：`m0321`、`m0303`；已解锁 EX29 5/6：`m0106`、`m0168`、`m0302`、`m0349`、`m0385`；EX27 `m0530`）。**物理限制**：受 Android 无障碍接口限制，最多 **2 指并发**、`24ms` 分窗、`36ms` 最短滑键保护，且**无局中实时 `FAST/SLOW` 纠偏**；极端高密或开场单长条谱面（如 `m0350`）目前可完赛但暂未稳过纯 AP，稳定性弱于 PC USB ADB。 |
| **`hololive Dreams` · Android 单 APK Shizuku 模式** | **已集成（待多机型实测）** | 已内置 Shizuku 多点触控桥与 720p 后台虚拟屏，并通过隔离运行时与 APK 签名校验；不同手机显示延迟与触控路径仍需真机实测校准。 |
| **`hololive Dreams` · Steam 电脑版（Win32 + 6 轨键盘）** | **框架就绪（未全曲验收）** | 支持 `FramePool` 截图 + 6 轨键盘 `S D F J K L`（建议 1280×720 无边框窗口化并保持前台），并集成上游 **Holodori-Auto** 五项小游戏桌面辅助入口；暂未在 Steam PC 客户端做全曲库 AP 实机验收。 |
| **`BanG Dream! 少女乐团派对！`（国服 / 日服）** | **仅框架（待补模板）** | 协议、7 轨透视几何、谱面格式与状态机已搭建并通过离线测试，但**尚未内置实机 UI 按钮模板与正式曲库（仅含 1 份演示谱 `demo_song`）**，暂不能开箱即用。 |
| **`BanG Dream! Our Notes`（国服 / 日服）** | **仅框架（待补模板）** | 同上：基础架构已就绪并通过离线测试，**尚未内置实机 UI 按钮模板与正式曲库（仅含 1 份演示谱 `demo_song`）**，暂不能开箱即用。 |
| **自动过剧情（`AutoStory`）/ 日常一条龙（`AutoDaily`）** | **框架与护栏就绪** | 统一状态机、卡死帧哈希自愈与硬性付费拦截已通过离线测试；全自动无人值守运行依赖对应游戏/区服补齐实机 UI 模板截图。 |

### 2. 项目绝不做的事（安全红线）

- **不注入游戏进程、不读取/修改内存、不修改客户端文件、不伪造网络包**。
- **硬性安全护栏（`SafetyGuard`）**：遇到真实货币（`JPY` / `￥` / `USD`）、有偿星石 / ホロコイン、非免费抽卡确认或付费续关（`CONTINUE` / `续关`）弹窗时**最高优先级强制暂停**。
- **不直接帮用户点开未确认的续关/买活**；遇 `No Life` 只会按配置重开或跳过。
- **不盲猜多首同屏/多难度**：自动识曲仅在唯一匹配时执行，否则打印中文原因并拒绝误打。

---

## 二、实测环境与验证数据

| 项目 | 实测配置 / 数值 |
| :--- | :--- |
| **测试真机** | `realme RMX3357`（Android 13 / SDK 33，物理横屏 `2400 × 1080`，控制器缩放 `1600 × 720`） |
| **测试客户端** | `hololive Dreams` 日服（`game.qualiarts.hololive.dreams.jp`；部分界面已兼容英文文案 `Confirm` / `Unit Score` / `Leader`） |
| **游戏内推荐参数** | 下落速度 `10.00`、镜像关闭、官方 AUTO 关闭、体力消耗 `×0 \| ×1` |
| **参考设备偏移** | 测试机参考：USB 有线约 `-61.0ms`；Android 无障碍约 `-108.0 ~ -123.4ms`（**严禁直接照搬**，换机必须先跑一键校准！） |
| **开发与构建环境** | Windows 10/11 x64、Python 3.10 / 3.11、`maafw==5.16.1`、.NET 10 / Avalonia 11.3.13 |
| **PC USB ADB 实机成绩** | **28 首 EX28–30 纯 AP**（Lv.30 全 2 首、已解锁 Lv.29 全 6 首、已解锁 Lv.28 全 20 首；另有 `m0064`、`m0121`、`m0300` 因测试账号未解锁暂未测） |
| **Android 无障碍实机成绩** | **8 首纯 AP**（EX30 `m0321`/`m0303`、EX29 `m0106`/`m0168`/`m0302`/`m0349`/`m0385`、EX27 `m0530`；`m0350` 可完赛打穿全曲但因开场单长条拟合方差与无局中纠偏暂未 AP） |
| **日服谱库快照** | 2026-12-26 快照（HolodoriDB `51d9af0` / archive `rev 134`）：261 首歌 / **1042 份可用谱面**（763 份通过独立时间线核验，279 份标 `timeline_verified: false`；全部 1042 份通过官方短版 MP3 时长审计 0 异常）；仅 2 份上游源异常不可用（`m0382` Expert 空谱、`m0382` Easy 上游坐标越界）；原 2026-11-27 快照缺失的 8 份谱面已全部补齐 |
| **自动化回归验证** | **282 passed**（pytest 全量离线测试）、官方 `interface.schema.json` / `pipeline.schema.json` 校验通过、Android 零桌面依赖隔离运行时检查通过；无障碍通道通过 **4120** 项手势断言、**29** 项切屏/游戏切换断言、**6** 项移动端布局滚动检查 |

---

## 三、0 基础新手 5 分钟上手

前往 **[GitHub Releases v0.4.16](https://github.com/HikigayaHachiman0211/MaaRhythm/releases/tag/v0.4.16)** 下载对应文件：

| 文件名 | 适用谁 | 说明 |
| :--- | :--- | :--- |
| **`MaaRhythm-0.4.16-win-x64.zip`** | **绝大多数新手（推荐）** | Windows 便携版，已自带 EXE、Agent、OCR 模型、1042 份曲库、4 篇内置新手指南及上游 `Holodori-Auto` 小游戏辅助，解压即用，**无需安装 Python** |
| **`MaaRhythm-0.4.16-accessibility-arm64.apk`** | 想脱离电脑纯手机运行 | Android 8.0+ 64 位单 APK（免电脑 / 免 Root 无障碍模式，亦含 Shizuku 支持；**已内置 1042 份可用谱面与全部 4 篇内置指南**） |
| **`HolodoriCharts-jpn-2026-12-26.zip`** | 独立谱库 / 旧版 APK 用户 | 日服 261 首 / 1042 份可用谱面库快照，支持在 APK 内一键导入（上限已提升至 5000 份） |

### 方案 A（最推荐 · 最稳）：Windows 电脑 + 手机 USB 数据线

1. **解压** `MaaRhythm-0.4.16-win-x64.zip` 到普通目录（如 `D:\MaaRhythm`，**不要直接在压缩包内双击运行**）。
2. **手机开启调试与模拟触控权限**（**不开品牌开关将只能看画面不能点击**）：
   - 设置 → 关于手机 → 连点 **版本号 7 次** 打开开发者模式。
   - 设置 → 开发者选项 → 打开 **USB 调试**。
   - 品牌必填开关：
     - **realme / OPPO / 一加**：开启 **禁止权限监控**
     - **小米 / Redmi / POCO**：开启 **USB 调试（安全设置）**
     - **vivo / iQOO**：开启 **USB 模拟点击**
     - **华为 / 荣耀**：开启 **仅充电模式下允许 ADB 调试**
3. **连接电脑**：用**能传数据的 USB 线**连接，手机选择 **传输文件 / MTP**，弹出授权提示勾选 **一律允许** 并确定。
4. **一键启动**：双击发布包根目录的 **`一键连接手机并启动.bat`**，脚本会自动校验 ADB/触控权限、开启插线常亮、自动绑定设备并拉起 `MaaRhythm.exe`。
5. **首次校准 + 开打**：
   - 资源选择 **`hololive Dreams (日文)`** 或 **`(简中)`**。
   - 第一次使用先勾选 **`★ 一键打歌校准设备延迟（基准难曲）`**（默认 `EXPERT 30 · 六兆年と一夜物語`），在游戏**单曲开歌确认页**点开始 → 看到日志“等待谱面开头对齐”后在游戏点开歌，等待自动收敛出纯 AP 并保存本机专属偏移。
   - 校准完成后，直接切换 **`★ 已验证纯 AP 专打 (EX28–30)`** 或 **`谱面自动打歌 + 校准`** 搜歌畅玩！

### 方案 B（免电脑 · 免 Root）：Android 独立单 APK（无障碍模式）

1. 下载并安装 **`MaaRhythm-0.4.16-accessibility-arm64.apk`**。
2. **Android 13+ 解除受限设置**：长按桌面 MaaRhythm 图标 → **应用信息** → 右上角 `⋮` → **允许受限设置**。
3. 打开软件，顶部运行模式切换为 **「当前屏 · 无障碍（实验）」**（如弹出 Shizuku 引导，直接关闭即可）。
4. **点两次「准备无障碍/录屏权限」**：第 1 次在系统无障碍中开启 **「MaaRhythm 游戏操作」** 后返回；第 2 次自动切横屏并同意屏幕录制授权。
5. **（可选）导入新谱库**：`v0.4.16` APK 已直接内置 261 首歌的 1042 份可用谱面；后续如有新谱面压缩包，可在 AutoLive 的「曲目 ID」右侧文件夹按钮中选择 `HolodoriCharts-jpn-2026-12-26.zip` 等 ZIP 一键导入（覆盖升级 APK 时保留）。
6. 确认已授权录屏后点击底部 **开始**，程序会自动切回游戏并在画面稳定后运行。

> **版本说明**：`v0.4.16` 的 Windows 便携包与 Android 无障碍签名 APK 均已同步内置 **1042 份可用谱面**、`holodori-archive` rev 134 派生识别索引与全部 4 篇新版弹窗指南。

### 方案 C：Android Shizuku / 模拟器 / Steam 电脑版

- **Android Shizuku 模式**：免 Root 无线调试启动 Shizuku 并授权给 MaaRhythm，详见 [安卓单 APK 使用指南](docs/ANDROID_APK_GUIDE.md)。
- **安卓模拟器（MuMu / 雷电 / BlueStacks）**：设为 `1280 × 720 (DPI 240)` 并开启 ADB 调试，详见 [设备连接与故障排查指南](docs/CONNECTION_GUIDE.md)。
- **`hololive Dreams` Steam 电脑版（Win32）**：Steam 启动项填入 `-popupwindow -screen-width 1280 -screen-height 720`，默认 6 轨键位 `S D F J K L`，在软件控制器选择 `hololive Dreams 电脑版 (Steam Win32)` 并保持游戏在前台；同时可在「hololive Dreams 桌面小游戏辅助」中一键打开随包附带的 `Holodori-Auto`（比大小、钓鱼、蹦蹦大跳绳、料理、漂漂大乱斗）。

---

## 四、软件内置使用指南

`v0.4.16` 已在源码、Windows 便携包与 Android 无障碍 APK 中内置了 4 篇面向零基础用户的 Markdown 使用指南（`assets/resource/announcement/`）：

1. **`01_新手必看与快速上手.md`** — 选型、5 步启动、游戏内推荐设置、紧急停止
2. **`02_自动打歌与延迟校准教程.md`** — 必做校准、28 首专打、搜歌识曲、批量推 AP 与新歌同步
3. **`03_能力边界与实测环境说明.md`** — 完整能力矩阵、物理限制、实测数据与安全红线
4. **`04_常见报错与连线排错手册.md`** — 品牌开关、ADB 报错表、APK 常见坑点与打歌排错

首次启动软件会自动弹出；关闭后可随时在 **设置 → 关于 → 显示公告** 中重新打开查阅。

---

## 五、文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| **[保姆级完整使用手册](docs/USER_GUIDE.md)** | 逐项介绍全部 6 套预设、所有任务与设置项、批量推 AP 策略、排错流程与 FAQ |
| **[设备连接与故障排查指南](docs/CONNECTION_GUIDE.md)** | USB/无线 ADB 连接、各品牌模拟触控开关、常见报错表、模拟器与 Win32 注意事项 |
| **[桌面版选曲、识曲与谱库说明](docs/DESKTOP_SONG_SELECTION.md)** | 1042 份曲库搜歌、28 首纯 AP 专打、曲绘+OCR 识曲与新歌同步 |
| **[安卓单 APK 构建与 Shizuku 指南](docs/ANDROID_APK_GUIDE.md)** | GitHub Actions 一键构建 APK、签名配置、Shizuku 配对与防杀后台 |
| **[安卓无障碍通道说明与限制](docs/ANDROID_ACCESSIBILITY.md)** | 免 Shizuku 无障碍 + MediaProjection 实机战绩、物理边界与离线验证说明 |
| **[Holodori 谱库构建与来源说明](docs/HOLODORI_CHART_LIBRARY.md)** | 2026-12-26 日服快照结构（1042 份可用）、2 份上游异常清单、来源与授权说明 |

---

## 六、开发者从源码运行与构建

```powershell
# 1. 安装开发与校验依赖
pip install -e ".[dev,maa]"

# 2. 校验 Interface V2 与全部 Pipeline Schema
python -m tools.validate_assets

# 3. 验证 Android 资源包构建与零桌面依赖隔离运行时
python -m tools.build_android_bundle --output-dir dist/android-payload --zip-out dist/android-package.zip --verify-android-runtime

# 4. 运行全部离线单元测试
pytest -v
```

- **补采 BanG Dream! / Our Notes / 新区服 UI 模板**（1280×720 DPI 240）：
  ```powershell
  python -m tools.capture_template --list-missing
  python -m tools.capture_template --game holodori --locale zh_cn --slot skip_btn --roi 1120,18,140,68 --serial 127.0.0.1:16384
  ```
- **转换本地 `.sus` 谱面**：先 `pip install -r requirements-chart-import.txt`，再执行 `python -m tools.import_holodori_chart song.sus --song-id song_id --difficulty expert --expected-combo 1234 --charts-dir assets/charts`。
- **同步轻量派生识别资产**（双语别名 / 曲绘索引 / 皮肤档案）：`python -m tools.sync_holodori_archive --archive-root <本地归档目录>`。
- **构建 Windows 独立发布包**：见 [`tools/build_windows_exe.py`](tools/build_windows_exe.py) 参数说明（支持 `--chart-library` 与 `--holodori-auto-archive`）。
- **云端构建 Android 单 APK**：打开本仓库 **Actions → Android Standalone APK → Run workflow**，详见 [安卓单 APK 指南](docs/ANDROID_APK_GUIDE.md)。

---

## 七、免责声明与开源许可

- 本项目主体代码采用 **[MIT License](LICENSE)** 开源。
- 随 Windows 发布包附带的 **`Holodori-Auto`** 为独立上游程序（含 AGPL-3.0-only 的跳绳实现与模型），相关许可与源码说明见 **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**。
- 所有非官方谱面目录、谱面数据与游戏美术资源的著作权归原游戏权利人所有，本项目仅提供自动化研究工具与格式转换能力，请仅访问和使用你有权获取的数据。
- 本项目使用 **[MaaFramework](https://github.com/MaaXYZ/MaaFramework)** 与 **[MFAAvalonia](https://github.com/MaaXYZ/MFAAvalonia)** 构建，特此致谢。
