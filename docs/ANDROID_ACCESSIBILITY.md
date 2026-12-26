# APK 无障碍操作通道

APK 新增「当前屏 · 无障碍（实验）」模式。它使用无障碍服务执行触摸，使用系统 MediaProjection 获取画面，这一模式不要求 Shizuku、Root 或电脑。既有谱面、剧情、日常与结算流程会使用所选控制器；没有新增视觉识别算法，也没有把 Windows 版 Holodori-Auto 小游戏程序移植到 Android。

> [!NOTE]
> **当前版本与实机进度（v0.4.16）**：最新签名包为 `MaaRhythm-0.4.16-accessibility-arm64.apk`（可从 [GitHub Releases](https://github.com/HikigayaHachiman0211/MaaRhythm/releases/tag/v0.4.16) 获取，已内置 **261 首歌 / 1042 份可用谱面**与全部 4 篇新手指南）。在测试真机（`realme RMX3357`，Android 13 / SDK 33，横屏 `2400×1080`）上，本模式已实测达成 **8 首纯 AP**：EX30 `2/2`（`m0321`、`m0303`）、已解锁 EX29 `5/6`（`m0106`、`m0168`、`m0302`、`m0349`、`m0385`）以及 EX27 `m0530`。

应用 ID 为 `io.github.maarhythm.app`。Android v2/v3 签名、完整资源/运行时及无障碍 DEX/XML/JNI 检查已通过。

早期 `0.3.2` 修复了点击开始后要求助手留在前台、切到游戏却被误报授权失效的问题：任务先准备录屏和控制器，再自动切回所选资源对应的游戏，等到稳定的新游戏画面后才执行操作。方向或屏幕尺寸变化会更新画面到触点的映射，保留同一录屏会话；任务通知复用已启动的服务，进度刷新不会在后台反复申请启动前台服务。整页滚动和底部按钮固定布局继续保留。

## 使用入口

1. 在任务页的运行模式中选择「当前屏 · 无障碍（实验）」。
2. 点「准备无障碍/录屏权限」，在 Android 设置中启用「MaaRhythm 游戏操作」。这一步保留原屏幕方向。回到 APK 后再次点该按钮，才切换横屏并申请录屏。状态显示已收到录屏授权即可点开始；程序会等待第一帧并准备控制器，再切回所选游戏，等待目标游戏处于前台、横屏稳定且有新帧后开始任务。准备阶段有可取消的等待和明确超时提示，无需保持助手界面在前台。取消或停止录屏会恢复 APK 原方向。
3. 任务页支持整页上下滚动，横屏也能到达任务和最后一项设置；开始/停止按钮固定在底部。任务页或任务通知的「停止任务」会停止输入并释放触摸，保留录屏会话，下一次任务可直接重新准备控制器。「停止录屏」或录屏通知中的按钮还会结束画面获取并停止任务。此模式不显示普通悬浮窗，以免悬浮窗截获注入的点击；Shizuku 当前屏模式仍使用原悬浮控制。

无障碍开关与录屏授权由 Android 系统管理，APK 不能静默替用户批准。Android 13+ 若侧载安装出现「受限设置」，需在应用信息中允许受限设置后再启用无障碍。Android 14+ 每个新的录屏会话都需要重新授权；同一会话可在多次任务之间保留。第一次选择本模式前出现的 Shizuku 引导可以关闭。

## 已接入的操作

| 操作 | 当前实现与边界 |
| --- | --- |
| 点击、长按、滑动、Flick、多指同时触摸 | 接收现有 MaaFramework 的 DOWN/MOVE/UP，合并成完整手势；跨批次使用 API 26 的 `continueStroke`，保留全部仍按住的手指。 |
| 启动游戏 | 准备好控制器后使用系统应用启动入口切回所选资源对应游戏；确认实际活动窗口和新画面，避免在助手或系统设置页发送游戏操作。 |
| 返回、主页、最近任务 | 使用无障碍全局操作；其他任意硬件按键返回不支持。 |
| 文本输入 | 对获得输入焦点的、系统可访问的可编辑控件设置文本；Unity 自绘输入框未暴露编辑节点时返回失败。 |
| 截图与识别 | 系统录屏 Surface 进入现有原生帧缓存和 Maa/Python Agent，无需无障碍低频截图 API。 |
| 停止任务、异常取消 | 禁止新输入，结束仍按住的连续触摸；系统取消手势后当前任务不能继续发送触摸，重新启动任务才会重新准备控制器。输入失败保留有效录屏授权；系统实际撤销或用户结束录屏才结束会话。 |

无障碍没有强行结束其他应用进程的权限：`StopApp` 的实现是回到主页。此模式只控制默认显示器上的所选游戏，游戏本身需要处于前台；助手可留在后台。录屏使用固定横屏画布，方向和尺寸变化只更新坐标映射，并等待至少 350 ms 的稳定横屏及新帧，不会把正常切屏误当成授权失效。任务开始前还会单独确认目标游戏窗口和新帧；运行时离开目标游戏或画面不稳定会停止输入、保留录屏，避免点到其他应用。系统真正结束录屏或用户点「停止录屏」后，再执行任务需要新的授权。

## 与稳定 AP 的关系（物理边界）

这是免 Shizuku 的实验操作通道。虽然在测试真机 `realme RMX3357` 上已实测达成 **8 首纯 AP**（EX30 `2/2`、已解锁 EX29 `5/6`、EX27 `m0530`），但受 Android 系统无障碍机制限制，整体稳定性仍弱于电脑 USB ADB 通路：

1. **两指并发与系统分窗限制**：无障碍 `dispatchGesture()` 受 **`enforce_two_finger_budget = True`（`<= 2` 指并发）**、`min_slide_move_interval_ms = 42.0`、`hold_release_clear_ms = 26.0`、`WINDOW_MS = 24ms` 分窗及 `36ms` 最短移动滑键保护制约；同一批内的路径由 Android 按长度插值，系统还会引入回调延迟。
2. **无局中实时 `FAST/SLOW` 纠偏**：纯 APK 模式下 `live_timing_feedback.frames_observed = 0`、`capture_fps = 0.0`，开歌后无法像 PC ADB 模式那样通过局中反馈动态微调偏移。
3. **极端开场单长条谱面拟合方差**：像 `m0350`（Lethal Dose Paranoid，EX29）这样开歌 1.8s 内仅 1 条会形变的宽长条、后续存在长空窗的谱面，目前可稳定锁头并打穿全曲完赛，但仍可能因 `±2%` 的 `scroll_rate` 误差在无局中纠偏情况下未能稳拿纯 AP。

触点复用会创建新手势身份；无效坐标、超过系统手势数量上限、队列溢出或待发送事件积压超过 250 ms 会报错停止，不会悄悄丢掉音符继续运行。队列有 4096 条上限。长按在无新事件时保持手指按下，不会反复重新点击。不同品牌手机仍需先做「一键基准延迟校准」后自行验收。

## 开发与离线验证

维护源码在 `android/accessibility/`；`android/patches/mfa-android-accessibility.patch` 只修改外壳接入点。在多指与谱面导入补丁之后运行：

```powershell
python -m tools.install_android_accessibility dist/apk-build/mfa-source
python -m tools.install_android_accessibility dist/apk-build/mfa-source --check
dotnet run --project android/tests/MobileLayout -- dist/apk-build/mfa-source/MFAAvalonia/Views/Mobile/MobileTaskQueueView.axaml
python -m tools.check_android_accessibility --android-jar <Android-SDK>/platforms/android-36/android.jar
python -m tools.verify_android_apk <APK> --abi arm64-v8a --require-accessibility
```

JVM 场景检查覆盖双指、Flick 端点、空闲长按后的续接、同一触点重用、抬手、异常事件、手势数量及队列上限；画面切换检查覆盖竖转横、180° 横屏、尺寸变化、黑边映射、无关显示器事件、旧帧阻断及助手/系统设置/通知栏不被当作目标游戏。安装包检查进一步核对 DEX 中的画面几何、游戏切换与手势代码、无障碍 XML、Manifest 权限及实际 JNI 导出。编译和静态检查不能代替 Android 系统调度与游戏判定的实机验证。

无手机布局回归读取真实任务页 AXAML 的布局容器，用 Avalonia 布局引擎检查 `390×700`、`760×300`、`568×240` 下的任务列表和长设置页。六种场景均检查内容不坍缩、滚轮输入可滚动、最后设置可到达和底部按钮可见；旧布局会出现内容区坍缩。CI 构建 APK 前运行同一检查。此项覆盖布局和滚动事件路由，未代替 Android 触屏实测。

接口依据：[Android 无障碍手势续接](https://developer.android.com/reference/android/accessibilityservice/GestureDescription.StrokeDescription#continueStroke(android.graphics.Path,long,long,boolean))、[MediaProjection 的用户授权与生命周期](https://developer.android.com/media/grow/media-projection)。
