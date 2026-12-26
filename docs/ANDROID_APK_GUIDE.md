# MaaRhythm 安卓真机单 APK 编译与使用指南

MaaRhythm 的安卓独立 APK 基于官方 **[MaaXYZ/MFAAvalonia](https://github.com/MaaXYZ/MFAAvalonia)** Android 外壳构建：
- 将三款游戏的 **Project Interface V2 配置、分层 Pipeline 资源、本地谱面库** 与 **内嵌 CPython Agent（`python-for-android`）** 全部打进同一个安装包；
- 通过内置 **Shizuku（免 Root 无线调试）或 Root** 驱动 `AndroidNativeController` 直接截图与多指触控，**手机可完全脱离电脑独立运行**。
- 新增 **当前屏无障碍实验通道**，以系统录屏获取画面，无需 Shizuku；操作范围、首次授权和 AP 限制见 [无障碍使用说明](ANDROID_ACCESSIBILITY.md)。

---

## 一、如何生成单 APK（云端一键打包）

由于 `MFAAvalonia.Android` 需要交叉编译 `python-for-android`（NDK 28）与 `.NET 10 Android` 运行时，工程已内置完整云端工作流 [`.github/workflows/android.yml`](../.github/workflows/android.yml)：

1. 将本仓库推送到 GitHub。
2. 在 GitHub 仓库页面打开 **Actions → Android Standalone APK → Run workflow**：
   - `arm64`（默认）：仅构建 `arm64-v8a`，适合绝大多数安卓真机，编译最快；
   - `all`：同时构建 `arm64-v8a`（真机）与 `x86_64`（安卓模拟器/平板）。
3. 构建完成后在 Run 页面底部 **Artifacts** 下载 `MaaRhythm-*-android-arm64.apk`（附 `.sha256` 校验文件）。
4. 若推送 `v*` 标签（如 `git tag v0.1.0 && git push origin v0.1.0`），将自动构建全架构 APK 并挂载到 GitHub Release。

### （可选）配置正式签名 Keystore
默认使用 .NET Android Debug 签名即可直接安装测试；若希望固定长期升级签名，可在本地生成 Keystore 后填入 GitHub Repository Secrets：
```bash
keytool -genkeypair -v -keystore maarhythm-release.keystore -alias maarhythm -keyalg RSA -keysize 2048 -validity 10000
```
配置 4 个 Secrets 后，`android.yml` 会自动启用正式签名：
- `ANDROID_KEYSTORE_BASE64`（Keystore 文件的 Base64 编码）
- `ANDROID_KEYSTORE_PASSWORD`
- `ANDROID_KEY_ALIAS`
- `ANDROID_KEY_PASSWORD`

---

## 二、真机免 Root（Shizuku 无线调试）启用步骤

1. **安装 APK**：将下载的 `MaaRhythm-*-android-arm64.apk` 安装到 Android 8.0+ 真机（内置已集成 `shizuku.apk` 安装引导）。
2. **开启无线调试并启动 Shizuku**（Android 11+ 免电脑）：
   - 进入手机「设置 → 关于手机」，连续点击版本号开启「开发者选项」；
   - 打开「无线调试」，用 Shizuku App 内的「配对」功能输入 6 位配对码完成授权；
   - 在 Shizuku 内点击「启动」，看到状态显示为运行中即可。
   - *(已 Root 手机也可直接在 MaaRhythm 内选择 Root 授权模式。)*
3. **授予 MaaRhythm Shizuku 权限与悬浮窗权限**：
   - 首次启动 MaaRhythm，允许 **Shizuku 授权** 与 **显示在其他应用上层（悬浮窗）**、**通知权限**（用于后台前台服务保活）。
4. **选择游戏与区服资源包**：
   - 在顶部资源切换栏选择对应游戏：`BanG Dream! 简中/日文`、`Our Notes 简中/日文` 或 `hololive Dreams 简中/日文`。

---

## 三、前台悬浮控制 vs 后台虚拟屏模式

| 运行模式 | 适用场景 | 说明 |
| :--- | :--- | :--- |
| **前台悬浮模式** | 过剧情、清日常、观察运行日志 | 直接操作当前手机前台画面，可通过悬浮窗/音量键随时暂停。 |
| **后台虚拟屏模式** | 挂机刷日常 / 不占手机前台 | 在 720p（1280×720）虚拟屏幕内运行游戏与脚本，可切换前台刷其他软件（Android 14+ 已配置 `foregroundServiceType="dataSync"` 保活）。 |
| **当前屏 · 无障碍（实验）** | 免 Shizuku 的前台操作 | 无障碍触摸 + 系统录屏；只支持横屏默认显示器，尚未验证稳定 AP。 |

---

## 四、国产定制系统防杀后台设置

为防止长剧情或后台服务被系统休眠中断，建议对 **MaaRhythm** 与 **Shizuku** 开启：
- **小米 HyperOS / MIUI**：省电策略设为「无限制」，开启「自启动」并锁定多任务卡片；
- **OPPO ColorOS / 一加**：电池管理允许「完全后台行为」与「自启动」；
- **vivo OriginOS**：后台高耗电设为「允许」，开启「自启动」；
- **三星 OneUI**：从「深度休眠应用」中移除，电池设为「不受限制」。

---

## 五、延迟校准配置与跨版本升级保留

- 自动打歌结算 `FAST/SLOW` 校准数据默认保存在应用数据目录的 `config/local_profiles/` 下（随身谱面目录打包在 `data/charts/`）；
- `MFAAvalonia.Android` 覆盖安装新版 APK 更新资源与 `package.zip` 时会自动保留 `config/` 目录，个人延迟偏移与本地配置不会丢失。

### 多曲目、多难度谱库

仓库提供的日服快照包 **`HolodoriCharts-jpn-2026-12-26.zip`**（可在 [GitHub Releases v0.4.16](https://github.com/HikigayaHachiman0211/MaaRhythm/releases/tag/v0.4.16) 下载）包含 261 首歌的 1042 份可用谱面、曲目目录、未收录清单和来源数据（仅 2 份上游异常：`m0382` Expert 空谱、`m0382` Easy 上游坐标越界）。最新无障碍签名包 **`MaaRhythm-0.4.16-accessibility-arm64.apk`**（同在 GitHub Releases）已直接内置上述 1042 份谱面与 4 篇新手指南；如后续有新谱面 ZIP，仍可在 APK 内 AutoLive「曲目 ID」右侧文件夹按钮中选择一键导入（ZIP 上限已提升至 5000 份）。无障碍模式实测成绩与限制见 [无障碍说明](ANDROID_ACCESSIBILITY.md)。

---

## 六、本地打包前离线自检命令

在推送代码前可在本地随时运行（无需本机安装 Android NDK）：
```powershell
python -m tools.validate_assets
python -m tools.build_android_bundle --output-dir dist/android-payload --zip-out dist/android-package.zip --verify-android-runtime
pytest -v
```
`--verify-android-runtime` 会在屏蔽 `pydantic`、`cv2`、`PIL`、`httpx`、`jsonschema` 的隔离 Python 进程中实测全部插件、谱面解析、纯 NumPy 首键追踪与校准读写，确保打包到手机端零缺库。

Android CI 还会在最终 APK 上运行 `python -m tools.verify_android_apk <apk> --abi arm64-v8a --require-accessibility`，检查内嵌的 Python 服务、CPython/NumPy、多指桥、无障碍服务/录屏/JNI 接口、资源包 SHA-256 与 Holodori 谱面元数据。该检查只验证 APK 文件内容；能安装、启动 Agent 或稳定 AP 仍要由对应手机验证。
