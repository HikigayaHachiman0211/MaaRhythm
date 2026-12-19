package com.fox.MFAAvalonia;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.content.Intent;
import android.content.ComponentName;
import android.graphics.Path;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.os.Process;
import android.os.SystemClock;
import android.util.Log;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.io.DataInputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.ArrayDeque;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;

public final class MfaAccessibilityService extends AccessibilityService {
    private static volatile MfaAccessibilityService instance;
    private static volatile String lastError = "";
    private static volatile String foregroundPackage = "";
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final HandlerThread pumpThread = createPumpThread();
    private final Handler pumpHandler = new Handler(pumpThread.getLooper());
    private volatile boolean armed;

    private static HandlerThread createPumpThread() {
        HandlerThread thread = new HandlerThread("MfaGesturePump", Process.THREAD_PRIORITY_URGENT_DISPLAY);
        thread.setDaemon(true);
        thread.start();
        return thread;
    }
    private volatile MfaTouchStream stream;
    private volatile boolean inFlight;
    private long gestureGeneration;
    private Map<Long, GestureDescription.StrokeDescription> continuing = new HashMap<>();
    private Map<Long, float[]> endpoints = new HashMap<>();
    private volatile MfaGameHandoff target;
    private volatile long lastActivePackageProbeMs;
    private volatile String lastActivePackageCache = "";
    private volatile long targetLostSinceMs = -1L;
    private final ArrayDeque<String> recentGestures = new ArrayDeque<>();
    private final Runnable pump = this::pump;
    private volatile ServerSocket loopbackServer;
    private volatile Socket loopbackClient;
    private volatile byte[] loopbackTokenBytes;
    private volatile int loopbackCaptureW, loopbackCaptureH;
    private volatile Thread loopbackThread;
    private static final String LOOPBACK_IPC_NAME = "mfa_touch_ipc.txt";
    private final List<MfaTouchStream.Segment> deferredNewStrokes = new java.util.ArrayList<>();
    private MfaTouchStream deferredStream;
    private final Map<Long, Long> physicalDownUptimeMs = new java.util.HashMap<>();
    private final java.util.Set<Long> movedSegments = new java.util.HashSet<>();

    private static boolean isOverlayHelperPackage(String pkg) {
        return pkg == null || pkg.isEmpty()
            || "android".equals(pkg)
            || "com.android.systemui".equals(pkg)
            || "com.oplus.games".equals(pkg)
            || "com.oplus.cosa".equals(pkg)
            || "com.oplus.gesture".equals(pkg)
            || "com.oplus.exsystemservice".equals(pkg)
            || "com.coloros.gamespace".equals(pkg)
            || "com.coloros.smartsidebar".equals(pkg)
            || "com.coloros.floatassistant".equals(pkg)
            || "com.miui.gamecenter".equals(pkg)
            || "com.miui.securitycenter".equals(pkg)
            || "com.samsung.android.game.gametools".equals(pkg)
            || "com.vivo.gamecube".equals(pkg);
    }

    @Override protected void onServiceConnected() { instance = this; lastError = ""; }
    @Override public void onAccessibilityEvent(AccessibilityEvent event) {
        if (event.getEventType() == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED && event.getPackageName() != null) {
            String pkg = event.getPackageName().toString();
            if (pkg.equals(getPackageName()) || isOverlayHelperPackage(pkg)) {
                if (armed && target != null && target.confirmed) {
                    return;
                }
                // Non-focusable accessibility overlays and OEM game-space bars emit window events;
                // resolve the real application window so game handoff and overlays remain accurate.
                String active = activePackage();
                if (!active.isEmpty() && !isOverlayHelperPackage(active)) {
                    pkg = active;
                } else if (isOverlayHelperPackage(pkg)) {
                    return;
                }
            }
            foregroundPackage = pkg;
            lastActivePackageCache = pkg;
            lastActivePackageProbeMs = SystemClock.uptimeMillis();
        }
    }
    @Override public void onInterrupt() { stopInput(); }
    @Override public void onDestroy() {
        armed = false;
        deferredNewStrokes.clear();
        deferredStream = null;
        physicalDownUptimeMs.clear();
        movedSegments.clear();
        pumpHandler.removeCallbacksAndMessages(null);
        handler.removeCallbacksAndMessages(null);
        stopLoopbackBridge();
        pumpThread.quitSafely();
        if (instance == this) instance = null;
        super.onDestroy();
    }

    public static boolean isEnabled() { return instance != null; }
    public static android.content.Context serviceContext() { return instance; }
    public static String foregroundPackage() {
        MfaAccessibilityService s = instance;
        if (s == null) return foregroundPackage;
        long now = SystemClock.uptimeMillis();
        if (now - s.lastActivePackageProbeMs >= 350) {
            String active = s.activePackage();
            s.lastActivePackageProbeMs = now;
            if (!active.isEmpty() && !isOverlayHelperPackage(active)) {
                foregroundPackage = active;
                s.lastActivePackageCache = active;
                return active;
            }
        }
        return !foregroundPackage.isEmpty() ? foregroundPackage : s.lastActivePackageCache;
    }

    private String activePackageFast(boolean allowIpcProbe) {
        if (!allowIpcProbe && target != null && target.confirmed && (!foregroundPackage.isEmpty() || !lastActivePackageCache.isEmpty())) {
            return !foregroundPackage.isEmpty() ? foregroundPackage : lastActivePackageCache;
        }
        long now = SystemClock.uptimeMillis();
        if (!allowIpcProbe && !foregroundPackage.isEmpty() && now - lastActivePackageProbeMs < 500) {
            return foregroundPackage;
        }
        String probed = activePackage();
        lastActivePackageProbeMs = now;
        if (!probed.isEmpty()) {
            lastActivePackageCache = probed;
            return probed;
        }
        return !foregroundPackage.isEmpty() ? foregroundPackage : lastActivePackageCache;
    }

    private String activeApplicationWindowPackage(String preferredPackage) {
        List<AccessibilityWindowInfo> windows = getWindows();
        if (windows == null) return "";
        String focusedApp = "";
        String firstApp = "";
        for (AccessibilityWindowInfo win : windows) {
            if (win == null) continue;
            try {
                if (win.getType() != AccessibilityWindowInfo.TYPE_APPLICATION) continue;
                AccessibilityNodeInfo root = win.getRoot();
                if (root == null) continue;
                try {
                    CharSequence pkgSeq = root.getPackageName();
                    if (pkgSeq == null) continue;
                    String pkg = pkgSeq.toString();
                    if (isOverlayHelperPackage(pkg)) continue;
                    if (preferredPackage != null && preferredPackage.equals(pkg)) return pkg;
                    if ((win.isActive() || win.isFocused()) && focusedApp.isEmpty()) focusedApp = pkg;
                    if (firstApp.isEmpty()) firstApp = pkg;
                } finally {
                    root.recycle();
                }
            } catch (RuntimeException ignored) {
            }
        }
        if (!focusedApp.isEmpty()) return focusedApp;
        return firstApp;
    }

    private String activePackage() {
        MfaGameHandoff currentTarget = target;
        String appPkg = activeApplicationWindowPackage(currentTarget != null ? currentTarget.packageName : null);
        if (!appPkg.isEmpty()) return appPkg;
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return "";
        try {
            String pkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            return isOverlayHelperPackage(pkg) ? "" : pkg;
        } finally { root.recycle(); }
    }

    public static int prepareGame(String packageName) {
        return onMain(() -> {
            MfaAccessibilityService s = instance;
            if (packageName == null || !packageName.matches("[A-Za-z][A-Za-z0-9_]*(\\.[A-Za-z0-9_]+)+")
                    || packageName.equals(s.getPackageName())) return -2;
            s.target = new MfaGameHandoff(packageName);
            if (packageName.equals(s.activePackage())) return 0;
            Intent launch = s.getPackageManager().getLaunchIntentForPackage(packageName);
            if (launch == null) { lastError = "未找到所选游戏，请核对资源版本与游戏安装"; return -2; }
            s.startActivity(launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            return 0;
        });
    }

    public static boolean targetReady() { return onMain(() -> instance.checkTargetReady() ? 0 : -1) == 0; }

    private boolean checkTargetReady() {
        MfaGameHandoff value = target;
        if (value == null) return false;
        long now = SystemClock.uptimeMillis();
        String activePkg = activePackageFast(!value.confirmed);
        if (!value.confirmed) {
            targetLostSinceMs = -1L;
            return value.ready(activePkg, MfaScreenCaptureService.isReadyForInput(),
                MfaNativeBridge.getFrameCount(), now);
        }
        boolean ok = value.packageName.equals(activePkg) && MfaScreenCaptureService.hasSession();
        if (ok) {
            targetLostSinceMs = -1L;
            return true;
        }
        if (targetLostSinceMs < 0L) {
            targetLostSinceMs = now;
            return true;
        }
        return (now - targetLostSinceMs) < 800L;
    }
    public static String status() {
        if (!isEnabled()) return "未启用无障碍服务";
        String state = "无障碍已连接；" + MfaScreenCaptureService.status();
        if (!lastError.isEmpty()) return state + "；输入已停止：" + lastError;
        MfaTouchStream s = instance.stream;
        if (s != null && !s.error().isEmpty()) return state + "；输入已停止：" + s.error();
        MfaGameHandoff target = instance.target;
        if (target != null && !target.confirmed) return state + "；正在切换并等待游戏画面";
        return state;
    }

    private static int runOnHandler(Handler targetHandler, java.util.concurrent.Callable<Integer> action) {
        try {
            if (Looper.myLooper() == targetHandler.getLooper()) return action.call();
            FutureTask<Integer> task = new FutureTask<>(action);
            targetHandler.post(task);
            try { return task.get(2, TimeUnit.SECONDS); }
            catch (Exception error) { task.cancel(false); throw error; }
        } catch (Exception error) { lastError = error.toString(); return -1; }
    }

    private static int onMain(java.util.concurrent.Callable<Integer> action) {
        MfaAccessibilityService service = instance;
        if (service == null) return -1;
        return runOnHandler(service.handler, action);
    }

    private static int onPump(java.util.concurrent.Callable<Integer> action) {
        MfaAccessibilityService service = instance;
        if (service == null) return -1;
        return runOnHandler(service.pumpHandler, action);
    }

    public static boolean arm() {
        return onPump(() -> {
            MfaAccessibilityService s = instance;
            if (s.armed && s.stream != null && s.stream.error().isEmpty() && MfaScreenCaptureService.isRunning()) return 0;
            if (!MfaScreenCaptureService.isRunning() || s.inFlight || !s.continuing.isEmpty()) return -1;
            s.stream = new MfaTouchStream(MfaScreenCaptureService.width(), MfaScreenCaptureService.height(),
                GestureDescription.getMaxStrokeCount());
            lastError = "";
            s.armed = true;
            s.ensureLoopbackBridge();
            MfaNativeBridge.setAccessibilityInput(true);
            return 0;
        }) == 0;
    }

    private void ensureLoopbackBridge() {
        int capW = MfaScreenCaptureService.width();
        int capH = MfaScreenCaptureService.height();
        if (loopbackServer != null && !loopbackServer.isClosed() && loopbackTokenBytes != null
                && loopbackCaptureW == capW && loopbackCaptureH == capH) return;
        try {
            ServerSocket server = loopbackServer;
            byte[] tokenBytes = loopbackTokenBytes;
            boolean needNewServer = (server == null || server.isClosed() || tokenBytes == null);
            String hexStr;
            if (needNewServer) {
                byte[] raw = new byte[16];
                new SecureRandom().nextBytes(raw);
                StringBuilder hex = new StringBuilder(32);
                for (byte value : raw) hex.append(String.format("%02x", value & 0xFF));
                hexStr = hex.toString();
                tokenBytes = hexStr.getBytes(StandardCharsets.US_ASCII);
                server = new ServerSocket(0, 4, InetAddress.getByName("127.0.0.1"));
            } else {
                hexStr = new String(tokenBytes, StandardCharsets.US_ASCII);
            }
            File ipcFile = new File(getFilesDir(), LOOPBACK_IPC_NAME);
            File tmpFile = new File(getFilesDir(), LOOPBACK_IPC_NAME + ".tmp");
            byte[] payload = (server.getLocalPort() + "\n" + hexStr + "\n" + capW + "\n" + capH + "\n")
                .getBytes(StandardCharsets.US_ASCII);
            try (FileOutputStream fos = new FileOutputStream(tmpFile)) {
                fos.write(payload);
                fos.getFD().sync();
            }
            if (!tmpFile.renameTo(ipcFile)) {
                try (FileOutputStream fos = new FileOutputStream(ipcFile)) { fos.write(payload); }
                tmpFile.delete();
            }
            ipcFile.setReadable(true, true);
            ipcFile.setWritable(true, true);
            loopbackCaptureW = capW;
            loopbackCaptureH = capH;
            if (needNewServer) {
                loopbackTokenBytes = tokenBytes;
                loopbackServer = server;
                final ServerSocket activeServer = server;
                final byte[] activeToken = tokenBytes;
                Thread acceptThread = new Thread(() -> runLoopbackAccept(activeServer, activeToken), "MfaTouchLoopback");
                acceptThread.setDaemon(true);
                loopbackThread = acceptThread;
                acceptThread.start();
            }
        } catch (Exception error) {
            Log.w("MfaAccessibility", "Loopback bridge start failed: " + error);
        }
    }

    private void stopLoopbackBridge() {
        Socket client = loopbackClient;
        loopbackClient = null;
        if (client != null) { try { client.close(); } catch (IOException ignored) {} }
        ServerSocket server = loopbackServer;
        loopbackServer = null;
        if (server != null) { try { server.close(); } catch (IOException ignored) {} }
        loopbackTokenBytes = null;
        try { new File(getFilesDir(), LOOPBACK_IPC_NAME).delete(); } catch (Exception ignored) {}
    }

    private void runLoopbackAccept(ServerSocket server, byte[] tokenBytes) {
        while (!server.isClosed() && loopbackServer == server) {
            try {
                Socket client = server.accept();
                Socket prev = loopbackClient;
                loopbackClient = client;
                if (prev != null && prev != client) { try { prev.close(); } catch (IOException ignored) {} }
                handleLoopbackClient(client, tokenBytes);
            } catch (IOException ignored) {
                if (server.isClosed()) break;
            }
        }
    }

    private static int readIntBE(byte[] b, int off) {
        return ((b[off] & 0xFF) << 24) | ((b[off + 1] & 0xFF) << 16)
            | ((b[off + 2] & 0xFF) << 8) | (b[off + 3] & 0xFF);
    }

    private void handleLoopbackClient(Socket client, byte[] tokenBytes) {
        try {
            client.setTcpNoDelay(true);
            DataInputStream dis = new DataInputStream(client.getInputStream());
            OutputStream out = client.getOutputStream();
            byte[] lineBuf = new byte[128];
            int lineLen = 0;
            while (lineLen < lineBuf.length) {
                int ch = dis.read();
                if (ch < 0 || ch == '\n') break;
                if (ch != '\r') lineBuf[lineLen++] = (byte) ch;
            }
            byte[] supplied = new byte[lineLen];
            System.arraycopy(lineBuf, 0, supplied, 0, lineLen);
            if (!MessageDigest.isEqual(tokenBytes, supplied)) {
                client.close();
                return;
            }
            out.write(1);
            out.flush();
            byte[] frame = new byte[16];
            byte[] timedExtra = new byte[4];
            long streamAnchorUptimeMs = -1L;
            while (!client.isClosed()) {
                dis.readFully(frame);
                int kind = readIntBE(frame, 0);
                int contact = readIntBE(frame, 4);
                int x = readIntBE(frame, 8);
                int y = readIntBE(frame, 12);
                if (kind == 15) {
                    MfaTouchStream current = this.stream;
                    long lead = Math.max(0L, Math.min(200L, (long) contact));
                    long minAnchor = (current != null && current.lastEventTime() >= 0) ? current.lastEventTime() + 1L : 0L;
                    streamAnchorUptimeMs = Math.max(minAnchor, SystemClock.uptimeMillis() + lead);
                } else if (kind >= 16 && kind <= 18) {
                    dis.readFully(timedExtra);
                    int relMs = readIntBE(timedExtra, 0);
                    MfaTouchStream current = this.stream;
                    if (armed && current != null && MfaScreenCaptureService.isRunning() && current.error().isEmpty()) {
                        long due = streamAnchorUptimeMs >= 0
                            ? streamAnchorUptimeMs + Math.max(0L, (long) relMs)
                            : SystemClock.uptimeMillis();
                        long last = current.lastEventTime();
                        if (last > due) due = last;
                        boolean accepted = current.offer(kind - 10, contact, x, y, due);
                        pumpHandler.post(() -> {
                            if (this.stream != current || !armed) return;
                            if (!accepted) fail(current.error()); else schedulePump();
                        });
                    }
                } else if (kind >= 6 && kind <= 8) {
                    MfaTouchStream current = this.stream;
                    if (armed && current != null && MfaScreenCaptureService.isRunning() && current.error().isEmpty()) {
                        long now = Math.max(SystemClock.uptimeMillis(), current.lastEventTime());
                        boolean accepted = current.offer(kind, contact, x, y, now);
                        pumpHandler.post(() -> {
                            if (this.stream != current || !armed) return;
                            if (!accepted) fail(current.error()); else schedulePump();
                        });
                    }
                } else if (kind == 9) {
                    MfaTouchStream current = this.stream;
                    if (current != null && armed && MfaScreenCaptureService.isRunning()) {
                        awaitIdle();
                    }
                    out.write(1);
                    out.flush();
                } else if (kind == 10) {
                    streamAnchorUptimeMs = -1L;
                    MfaTouchStream current = this.stream;
                    if (current != null && armed) {
                        current.releasePending(SystemClock.uptimeMillis());
                        pumpHandler.post(() -> {
                            if (this.stream == current && armed) schedulePump();
                        });
                    }
                    out.write(1);
                    out.flush();
                }
            }
        } catch (IOException ignored) {
        } finally {
            if (loopbackClient == client) loopbackClient = null;
            try { client.close(); } catch (IOException ignored) {}
        }
    }

    /** Called only inside this process by libmfabridge; no exported command socket. */
    public static int input(int method, int x, int y, int key, byte[] utf8) {
        MfaAccessibilityService s = instance;
        if (s == null || !s.armed || !MfaScreenCaptureService.isRunning() || s.stream == null
                || !s.stream.error().isEmpty()) return -1;
        if (method == 0) return s.stream.hasRequestedContacts() || s.awaitIdle() ? 0 : -1;
        if (method >= 6 && method <= 8) {
            MfaTouchStream current = s.stream;
            boolean accepted = current.offer(method, key, x, y, SystemClock.uptimeMillis());
            s.pumpHandler.post(() -> {
                if (s.stream != current || !s.armed) return;
                if (!accepted) s.fail(current.error()); else s.schedulePump();
            });
            return accepted ? 0 : -1;
        }
        String text = utf8 == null ? "" : new String(utf8, StandardCharsets.UTF_8);
        if (!s.awaitIdle()) return -1;
        return onMain(() -> {
            if (method == 1) {
                if (!text.matches("[A-Za-z][A-Za-z0-9_]*(\\.[A-Za-z0-9_]+)+")) return -2;
                Intent launch = s.getPackageManager().getLaunchIntentForPackage(text);
                if (launch == null) return -2;
                s.target = new MfaGameHandoff(text);
                s.startActivity(launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                return 0;
            }
            // Accessibility cannot force-stop another package. StopApp returns to the home screen.
            if (method == 2) return s.performGlobalAction(GLOBAL_ACTION_HOME) ? 0 : -1;
            if (method == 4) {
                AccessibilityNodeInfo root = s.getRootInActiveWindow();
                if (root == null) return -2;
                AccessibilityNodeInfo node = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
                try {
                    if (node == null || !node.isEditable()) return -2;
                    Bundle args = new Bundle();
                    args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text);
                    return node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args) ? 0 : -1;
                } finally { if (node != null) node.recycle(); root.recycle(); }
            }
            int global = key == 4 ? GLOBAL_ACTION_BACK : key == 3 ? GLOBAL_ACTION_HOME
                : key == 187 ? GLOBAL_ACTION_RECENTS : -1;
            if (method == 10) return global >= 0 ? 0 : -2;
            return method == 9 && global >= 0 && s.performGlobalAction(global) ? 0 : -2;
        });
    }

    private boolean awaitIdle() {
        MfaTouchStream current = stream;
        long deadline = SystemClock.uptimeMillis() + 2000;
        while (armed && stream == current && current.error().isEmpty() && MfaScreenCaptureService.isRunning()) {
            if (current.isIdle() && !inFlight) return true;
            if (Looper.myLooper() == Looper.getMainLooper() || Looper.myLooper() == pumpThread.getLooper()) return false;
            if (SystemClock.uptimeMillis() >= deadline) {
                current.fail("等待触摸完成超时");
                pumpHandler.post(() -> fail(current.error()));
                return false;
            }
            try { Thread.sleep(2); }
            catch (InterruptedException error) { Thread.currentThread().interrupt(); return false; }
        }
        return false;
    }

    private void schedulePump() {
        pumpHandler.removeCallbacks(pump);
        if (!armed || inFlight || stream == null) return;
        long at = stream.readyAt();
        if (at >= 0) pumpHandler.postAtTime(pump, Math.max(at, SystemClock.uptimeMillis()));
    }

    private void pump() {
        if (!armed || inFlight || stream == null) return;
        if (!checkTargetReady()) { fail("游戏画面未就绪或已离开前台；任务已停止，录屏授权仍保留"); return; }
        inFlight = true;
        if (deferredStream != stream) {
            deferredNewStrokes.clear();
            deferredStream = stream;
            physicalDownUptimeMs.clear();
            movedSegments.clear();
        }
        boolean usingDeferred = false;
        List<MfaTouchStream.Segment> segments;
        if (!deferredNewStrokes.isEmpty()) {
            segments = new java.util.ArrayList<>(deferredNewStrokes);
            deferredNewStrokes.clear();
            usingDeferred = true;
        } else {
            segments = stream.poll(SystemClock.uptimeMillis());
            if (!stream.error().isEmpty()) { inFlight = false; fail(stream.error()); return; }
            if (segments == null) { inFlight = false; schedulePump(); return; }
        }
        boolean hasClosingContinued = false;
        boolean hasNewStroke = false;
        long earliestClosingEnd = Long.MAX_VALUE;
        long latestNewStart = -1L;
        for (MfaTouchStream.Segment seg : segments) {
            if (!seg.willContinue && seg.end < earliestClosingEnd) earliestClosingEnd = seg.end;
            if (seg.continued && !seg.willContinue) hasClosingContinued = true;
            else if (!seg.continued) {
                hasNewStroke = true;
                if (seg.start > latestNewStart) latestNewStart = seg.start;
            }
        }
        // Android 13 MotionEventInjector can corrupt action=(1<<8)|DOWN when a closing stroke
        // shares a GestureDescription with a new stroke starting at or after its lift.
        if (hasNewStroke && ((hasClosingContinued) || (earliestClosingEnd < Long.MAX_VALUE && latestNewStart >= earliestClosingEnd))) {
            List<MfaTouchStream.Segment> firstWave = new java.util.ArrayList<>();
            List<MfaTouchStream.Segment> restWave = new java.util.ArrayList<>();
            for (MfaTouchStream.Segment seg : segments) {
                if (seg.continued || (!hasClosingContinued && !seg.willContinue && seg.end <= earliestClosingEnd)) {
                    firstWave.add(seg);
                } else {
                    restWave.add(seg);
                }
            }
            if (!firstWave.isEmpty() && !restWave.isEmpty()) {
                for (int ri = restWave.size() - 1; ri >= 0; --ri) {
                    deferredNewStrokes.add(0, restWave.get(ri));
                }
                deferredStream = stream;
                segments = firstWave;
            }
        }
        try {
            GestureDescription.Builder builder = new GestureDescription.Builder();
            Map<Long, GestureDescription.StrokeDescription> next = new HashMap<>();
            Map<Long, float[]> ends = new HashMap<>();
            MfaCaptureGeometry.Mapping mapping = MfaScreenCaptureService.mapping();
            if (mapping == null) { inFlight = false; fail("游戏画面尚未就绪"); return; }
            long dispatchStart = SystemClock.uptimeMillis();
            boolean hasContinued = usingDeferred && !continuing.isEmpty();
            long minNewStart = 1L;
            long deferredBase = Long.MAX_VALUE;
            if (usingDeferred) {
                for (MfaTouchStream.Segment seg : segments) {
                    if (seg.start < deferredBase) deferredBase = seg.start;
                }
                if (deferredBase == Long.MAX_VALUE) deferredBase = 0L;
            } else {
                for (MfaTouchStream.Segment seg : segments) {
                    if (seg.continued) {
                        hasContinued = true;
                        if (!seg.willContinue && seg.end <= 2L) minNewStart = Math.max(minNewStart, seg.end + 1L);
                    }
                }
            }
            int segCount = segments.size();
            long[] waveStarts = new long[segCount];
            long[] waveEnds = new long[segCount];
            long maxSegEnd = 2L;
            for (int si = 0; si < segCount; ++si) {
                MfaTouchStream.Segment seg = segments.get(si);
                boolean segMoved = false;
                int[] firstPt = seg.points.get(0);
                float prevPx = mapping.x(firstPt[0]), prevPy = mapping.y(firstPt[1]);
                for (int pi = 1; pi < seg.points.size(); ++pi) {
                    int[] pt = seg.points.get(pi);
                    float px = mapping.x(pt[0]), py = mapping.y(pt[1]);
                    if (Math.abs(px - prevPx) >= 0.5f || Math.abs(py - prevPy) >= 0.5f) {
                        segMoved = true;
                        prevPx = px;
                        prevPy = py;
                    }
                }
                if (segMoved) movedSegments.add(seg.id);
                long s;
                long e;
                if (usingDeferred) {
                    long relStart = Math.max(0L, seg.start - deferredBase);
                    long origDur = Math.max(1L, seg.end - seg.start);
                    s = (!seg.continued && hasContinued) ? Math.max(minNewStart, relStart) : relStart;
                    e = s + origDur;
                } else {
                    s = (!seg.continued && hasContinued) ? Math.max(minNewStart, seg.start) : seg.start;
                    e = Math.max(s + 1L, seg.end);
                }
                if (!seg.willContinue) {
                    long minPhysicalMs = movedSegments.contains(seg.id) ? 36L : 22L;
                    if (!seg.continued) {
                        e = Math.max(e, s + minPhysicalMs);
                    } else {
                        Long downAt = physicalDownUptimeMs.get(seg.id);
                        if (downAt != null) {
                            long minEnd = Math.min(s + minPhysicalMs, downAt + minPhysicalMs - dispatchStart);
                            if (minEnd > e) e = minEnd;
                        }
                    }
                }
                waveStarts[si] = s;
                waveEnds[si] = e;
                if (e > maxSegEnd) maxSegEnd = e;
            }
            boolean hasMovementOrLifecycle = false;
            StringBuilder trace = new StringBuilder();
            if (usingDeferred && !continuing.isEmpty()) {
                long keepDuration = Math.max(2L, maxSegEnd);
                for (Map.Entry<Long, GestureDescription.StrokeDescription> entry : continuing.entrySet()) {
                    float[] pt = endpoints.get(entry.getKey());
                    if (pt == null) continue;
                    Path keepPath = new Path();
                    keepPath.moveTo(pt[0], pt[1]);
                    GestureDescription.StrokeDescription keepStroke = entry.getValue().continueStroke(keepPath, 0L, keepDuration, true);
                    builder.addStroke(keepStroke);
                    next.put(entry.getKey(), keepStroke);
                    ends.put(entry.getKey(), pt);
                }
            }
            for (int si = 0; si < segCount; ++si) {
                MfaTouchStream.Segment segment = segments.get(si);
                if (!segment.continued || !segment.willContinue) hasMovementOrLifecycle = true;
                Path path = new Path();
                int[] first = segment.points.get(0);
                float fx = mapping.x(first[0]), fy = mapping.y(first[1]);
                path.moveTo(fx, fy);
                float lastPx = fx, lastPy = fy;
                for (int i = 1; i < segment.points.size(); ++i) {
                    int[] point = segment.points.get(i);
                    float px = mapping.x(point[0]), py = mapping.y(point[1]);
                    if (Math.abs(px - lastPx) >= 0.5f || Math.abs(py - lastPy) >= 0.5f) {
                        path.lineTo(px, py);
                        lastPx = px;
                        lastPy = py;
                        hasMovementOrLifecycle = true;
                    }
                }
                float tx = lastPx, ty = lastPy;
                GestureDescription.StrokeDescription previous = continuing.get(segment.id);
                if (segment.continued && previous == null) { inFlight = false; fail("Missing finger continuation"); return; }
                long segStart = waveStarts[si];
                long segEnd = segment.willContinue ? Math.max(waveEnds[si], maxSegEnd) : waveEnds[si];
                if (!segment.continued) {
                    physicalDownUptimeMs.put(segment.id, dispatchStart + segStart);
                }
                if (!segment.willContinue) {
                    physicalDownUptimeMs.remove(segment.id);
                    movedSegments.remove(segment.id);
                }
                GestureDescription.StrokeDescription stroke = previous == null
                    ? new GestureDescription.StrokeDescription(path, segStart, segEnd - segStart, segment.willContinue)
                    : previous.continueStroke(path, segStart, segEnd - segStart, segment.willContinue);
                builder.addStroke(stroke);
                if (trace.length() > 0) trace.append("; ");
                trace.append("id=").append(segment.id).append(",c=").append(segment.contact)
                    .append(",cont=").append(segment.continued).append(",t=").append(segStart)
                    .append("..").append(segEnd).append(",keep=").append(segment.willContinue)
                    .append(",pts=").append(segment.points.size())
                    .append(",(").append(Math.round(fx)).append(",").append(Math.round(fy))
                    .append("->").append(Math.round(tx)).append(",").append(Math.round(ty)).append(")");
                if (segment.willContinue) {
                    next.put(segment.id, stroke);
                    ends.put(segment.id, new float[] { tx, ty });
                }
            }
            if (!hasMovementOrLifecycle) {
                inFlight = false;
                schedulePump();
                return;
            }
            String gestureSummary = "gen=" + (gestureGeneration + 1) + " @t=" + SystemClock.uptimeMillis()
                + " pkg=" + foregroundPackage + " [" + trace + "]";
            if (recentGestures.size() >= 12) recentGestures.removeFirst();
            recentGestures.addLast(gestureSummary);
            inFlight = true;
            long generation = ++gestureGeneration;
            boolean accepted = dispatchGesture(builder.build(), new GestureResultCallback() {
                @Override public void onCompleted(GestureDescription gesture) {
                    if (gestureGeneration != generation) return;
                    inFlight = false; continuing = next; endpoints = ends;
                    if (!armed) releaseContinuations(); else schedulePump();
                }
                @Override public void onCancelled(GestureDescription gesture) {
                    if (gestureGeneration != generation) return;
                    Log.w("MfaAccessibility", "Gesture cancelled at gen=" + generation + ": " + String.join(" | ", recentGestures));
                    inFlight = false; continuing.clear(); endpoints.clear();
                    fail("系统或手动触摸取消了手势，请停止任务后重新连接");
                }
            }, pumpHandler);
            if (!accepted) { inFlight = false; fail("Android rejected the gesture"); }
            else pumpHandler.postDelayed(() -> {
                if (inFlight && gestureGeneration == generation) {
                    inFlight = false; continuing = next; endpoints = ends;
                    fail("手势回调超时，已停止输入");
                }
            }, 2000);
        } catch (Exception error) { inFlight = false; fail(error.toString()); }
    }

    private void fail(String error) {
        Log.w("MfaAccessibility", "fail: " + error + " active=" + foregroundPackage
            + " fg=" + foregroundPackage + " ready=" + MfaScreenCaptureService.isReadyForInput());
        lastError = error; armed = false;
        deferredNewStrokes.clear();
        deferredStream = null;
        physicalDownUptimeMs.clear();
        movedSegments.clear();
        if (stream != null) stream.fail(error);
        pumpHandler.removeCallbacks(pump);
        if (!inFlight) releaseContinuations();
        sendBroadcast(new Intent().setComponent(new ComponentName(getPackageName(),
            "com.fox.mfa.AndroidAccessibilityStopReceiver")));
    }

    public static void stopInput() {
        MfaAccessibilityService s = instance;
        if (s == null) return;
        s.armed = false;
        s.deferredNewStrokes.clear();
        s.deferredStream = null;
        s.physicalDownUptimeMs.clear();
        s.movedSegments.clear();
        Socket client = s.loopbackClient;
        s.loopbackClient = null;
        if (client != null) { try { client.close(); } catch (IOException ignored) {} }
        MfaTouchStream stoppedStream = s.stream;
        s.pumpHandler.post(() -> {
            if (s.stream != stoppedStream) return;
            s.pumpHandler.removeCallbacks(s.pump);
            if (s.stream != null) s.stream.fail("任务已停止");
            if (!s.inFlight) s.releaseContinuations();
        });
    }

    private void releaseContinuations() {
        if (inFlight || continuing.isEmpty()) return;
        try {
            GestureDescription.Builder builder = new GestureDescription.Builder();
            for (Map.Entry<Long, GestureDescription.StrokeDescription> entry : continuing.entrySet()) {
                float[] point = endpoints.get(entry.getKey());
                Path path = new Path(); path.moveTo(point[0], point[1]);
                builder.addStroke(entry.getValue().continueStroke(path, 0, 1, false));
            }
            inFlight = true;
            long generation = ++gestureGeneration;
            boolean accepted = dispatchGesture(builder.build(), new GestureResultCallback() {
                @Override public void onCompleted(GestureDescription gesture) { if (generation == gestureGeneration) inFlight = false; }
                @Override public void onCancelled(GestureDescription gesture) { if (generation == gestureGeneration) inFlight = false; }
            }, pumpHandler);
            if (!accepted) inFlight = false;
            else pumpHandler.postDelayed(() -> {
                if (inFlight && gestureGeneration == generation) { inFlight = false; lastError = "触摸释放回调超时"; }
            }, 2000);
        } catch (Exception error) { inFlight = false; lastError = error.toString(); }
        continuing.clear(); endpoints.clear();
    }
}
