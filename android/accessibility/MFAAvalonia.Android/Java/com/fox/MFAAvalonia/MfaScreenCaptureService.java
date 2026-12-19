package com.fox.MFAAvalonia;

import android.app.Activity;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.Point;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionConfig;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.view.Display;
import android.view.Surface;

/** User-consented, current-screen capture; never reuses an Android 14 projection token. */
public final class MfaScreenCaptureService extends Service {
    public static final int REQUEST_CODE = 4702;
    private static volatile MfaScreenCaptureService instance;
    private static volatile boolean running;
    private static volatile boolean starting;
    private static volatile int captureWidth, captureHeight;
    private static volatile String lastError = "";
    private static final String CHANNEL = "maarhythm_capture";
    private MediaProjection projection;
    private VirtualDisplay display;
    private Surface surface;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private DisplayManager displayManager;
    private boolean stopNotified;
    private MfaCaptureGeometry geometry;
    private final DisplayManager.DisplayListener displayListener = new DisplayManager.DisplayListener() {
        @Override public void onDisplayAdded(int id) { }
        @Override public void onDisplayRemoved(int id) { if (id == Display.DEFAULT_DISPLAY) invalidate("显示器已断开"); }
        @Override public void onDisplayChanged(int id) {
            if (running && id == Display.DEFAULT_DISPLAY) refreshGeometry();
        }
    };

    public static Point screenSize(Context context) {
        DisplayManager manager = (DisplayManager) context.getSystemService(Context.DISPLAY_SERVICE);
        Display screen = manager.getDisplay(Display.DEFAULT_DISPLAY);
        Point size = new Point();
        if (screen != null) screen.getRealSize(size);
        return size;
    }
    public static boolean isRunning() { return running && MfaNativeBridge.getFrameCount() > 0; }
    public static boolean hasSession() { return starting || running; }
    public static boolean isReadyForInput() {
        MfaScreenCaptureService active = instance;
        return running && active != null && active.geometry != null
            && active.geometry.ready(MfaNativeBridge.getFrameCount(), SystemClock.uptimeMillis());
    }
    static MfaCaptureGeometry.Mapping mapping() {
        MfaScreenCaptureService active = instance;
        return active == null || active.geometry == null ? null : active.geometry.mapping();
    }
    public static int width() { return captureWidth; }
    public static int height() { return captureHeight; }
    public static String status() {
        if (isReadyForInput()) return "录屏已就绪；切换游戏不会取消授权";
        if (running) return "录屏授权有效；等待横屏画面稳定";
        if (starting) return "录屏授权已收到，正在准备画面";
        return lastError.isEmpty() ? "尚未授权录屏" : lastError;
    }

    public static void request(Activity activity) {
        if (hasSession()) return;
        if (instance != null) throw new IllegalStateException("录屏正在停止，请稍后重试");
        MediaProjectionManager manager = (MediaProjectionManager) activity.getSystemService(Context.MEDIA_PROJECTION_SERVICE);
        Intent request = Build.VERSION.SDK_INT >= 34
            ? manager.createScreenCaptureIntent(MediaProjectionConfig.createConfigForDefaultDisplay())
            : manager.createScreenCaptureIntent();
        activity.startActivityForResult(request, REQUEST_CODE);
    }

    public static void permissionResult(Activity activity, int resultCode, Intent data) {
        if (resultCode != Activity.RESULT_OK || data == null) { lastError = "录屏授权已取消，可再次点击准备权限"; return; }
        if (hasSession()) return;
        if (instance != null) throw new IllegalStateException("录屏正在停止，请稍后重试");
        Intent service = new Intent(activity, MfaScreenCaptureService.class)
            .putExtra("result", resultCode).putExtra("data", data);
        starting = true; lastError = "";
        try { activity.startForegroundService(service); }
        catch (RuntimeException error) { starting = false; lastError = "录屏服务启动失败：" + error.getMessage(); throw error; }
    }

    public static void stopCapture(Context context) {
        MfaAccessibilityService.stopInput();
        running = false; starting = false;
        if (instance != null) instance.notifyStop();
        context.stopService(new Intent(context, MfaScreenCaptureService.class));
    }

    private void invalidate(String reason) {
        if (instance != this) return;
        running = false; starting = false; lastError = reason;
        MfaAccessibilityService.stopInput();
        notifyStop();
        stopSelf();
    }

    private void notifyStop() {
        if (stopNotified) return;
        stopNotified = true;
        sendBroadcast(new Intent().setComponent(new ComponentName(getPackageName(),
            "com.fox.mfa.AndroidAccessibilityStopReceiver")).putExtra("capture_stopped", true));
    }

    private void refreshGeometry() {
        if (instance != this || geometry == null) return;
        Point size = screenSize(this);
        Display screen = ((DisplayManager) getSystemService(DISPLAY_SERVICE)).getDisplay(Display.DEFAULT_DISPLAY);
        if (screen != null) geometry.update(size.x, size.y, screen.getRotation(),
            MfaNativeBridge.getFrameCount(), SystemClock.uptimeMillis());
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && "stop".equals(intent.getAction())) { invalidate("录屏已停止"); return START_NOT_STICKY; }
        if (running) return START_NOT_STICKY;
        if (!starting) { stopSelf(); return START_NOT_STICKY; }
        instance = this;
        try {
            NotificationManager notifications = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            notifications.createNotificationChannel(new NotificationChannel(CHANNEL, "MaaRhythm 屏幕控制", NotificationManager.IMPORTANCE_LOW));
            PendingIntent stop = PendingIntent.getService(this, 4703,
                new Intent(this, MfaScreenCaptureService.class).setAction("stop"),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            Notification notification = new Notification.Builder(this, CHANNEL)
                .setSmallIcon(getApplicationInfo().icon).setContentTitle("MaaRhythm 正在获取游戏画面")
                .setContentText("点停止可结束录屏并释放全部触摸").setOngoing(true)
                .addAction(new Notification.Action.Builder(null, "停止录屏", stop).build()).build();
            if (Build.VERSION.SDK_INT >= 29) startForeground(4702, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION);
            else startForeground(4702, notification);
            if (intent == null) throw new IllegalStateException("Missing screen-capture consent");
            Intent data = intent.getParcelableExtra("data");
            if (data == null) throw new IllegalStateException("Missing screen-capture consent");
            Point size = screenSize(this);
            if (size.x <= 0 || size.y <= 0) throw new IllegalStateException("暂时无法读取屏幕尺寸，请稍后重试");
            captureWidth = Math.max(size.x, size.y); captureHeight = Math.min(size.x, size.y);
            geometry = new MfaCaptureGeometry(captureWidth, captureHeight);
            MediaProjectionManager manager = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
            projection = manager.getMediaProjection(intent.getIntExtra("result", 0), data);
            if (projection == null) throw new IllegalStateException("录屏授权已失效");
            projection.registerCallback(new MediaProjection.Callback() {
                @Override public void onStop() { invalidate("系统已结束录屏，请重新授权"); }
                @Override public void onCapturedContentResize(int width, int height) {
                    // The same projection mirrors into a fixed canvas; ordinary rotation keeps its consent.
                    refreshGeometry();
                    handler.postDelayed(() -> refreshGeometry(), 100);
                }
            }, handler);
            if (MfaNativeBridge.configureFrameStore(captureWidth, captureHeight) != 0)
                throw new IllegalStateException("上一控制器仍在释放画面，请稍后重新授权");
            surface = MfaNativeBridge.setupCapturer(captureWidth, captureHeight);
            if (surface == null) throw new IllegalStateException("无法准备画面接收器");
            display = projection.createVirtualDisplay("MaaRhythm Current Screen", captureWidth, captureHeight,
                getResources().getConfiguration().densityDpi, DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                surface, null, handler);
            if (display == null) throw new IllegalStateException("无法创建录屏显示器");
            displayManager = (DisplayManager) getSystemService(DISPLAY_SERVICE);
            displayManager.registerDisplayListener(displayListener, handler);
            refreshGeometry();
            lastError = ""; running = true; starting = false;
        } catch (Exception error) { invalidate("录屏失败：" + error.getMessage()); }
        return START_NOT_STICKY;
    }

    @Override public IBinder onBind(Intent intent) { return null; }
    @Override public void onDestroy() {
        boolean ownsCapture = instance == this;
        if (ownsCapture) { running = false; starting = false; MfaAccessibilityService.stopInput(); notifyStop(); }
        handler.removeCallbacksAndMessages(null);
        if (displayManager != null) displayManager.unregisterDisplayListener(displayListener);
        if (display != null) { display.release(); display = null; }
        if (projection != null) { projection.stop(); projection = null; }
        if (surface != null) { surface.release(); surface = null; if (ownsCapture) MfaNativeBridge.releaseCapturer(); }
        if (ownsCapture) instance = null;
        stopForeground(STOP_FOREGROUND_REMOVE);
        super.onDestroy();
    }
}
