package com.maarhythm.cap;

import android.graphics.Bitmap;
import android.graphics.PixelFormat;
import android.graphics.Rect;
import android.hardware.HardwareBuffer;
import android.hardware.display.VirtualDisplay;
import android.media.Image;
import android.media.ImageReader;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.view.Surface;

import java.io.BufferedOutputStream;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;

/**
 * High-speed Android screen capture daemon for MaaRhythm.
 *
 * Streams MRF1 binary BGR24 frames over stdout:
 *   Header (24 bytes LE): "MRF1"(4) | w(u16) | h(u16) | raw_w(u16) | raw_h(u16) | ts_ns(u64) | payload_len(u32)
 */
public final class MaaRhythmCap {

    private static final int HEADER_BYTES = 24;
    private static final byte[] MAGIC = new byte[]{'M', 'R', 'F', '1'};

    private static final class FrameSlot {
        byte[] bgr;
        byte[] header = new byte[HEADER_BYTES];
        int width;
        int height;
        int rawW;
        int rawH;
        long tsNs;
        int payloadLen;
        long seq;
    }

    private static final Object SLOT_LOCK = new Object();
    private static FrameSlot writeSlot = new FrameSlot();
    private static FrameSlot readySlot = new FrameSlot();
    private static boolean hasReady = false;
    private static volatile boolean running = true;
    private static long seqCounter = 0;

    public static void main(String[] args) {
        int maxShortSide = args.length >= 1 ? clampInt(parseIntOr(args[0], 240), 120, 1080) : 240;
        int maxFps = args.length >= 2 ? clampInt(parseIntOr(args[1], 60), 5, 120) : 60;
        String mode = args.length >= 3 ? args[2].trim().toLowerCase() : "auto";
        int displayId = args.length >= 4 ? parseIntOr(args[3], 0) : 0;

        try {
            Looper.prepareMainLooper();
        } catch (Throwable ignored) {
        }

        final OutputStream out = new BufferedOutputStream(new FileOutputStream(FileDescriptor.out), 1 << 20);
        Thread writerThread = new Thread(() -> runWriter(out), "mrf-writer");
        writerThread.setDaemon(true);
        writerThread.start();

        Thread captureThread = new Thread(() -> {
            try {
                runCaptureLoop(maxShortSide, maxFps, mode, displayId);
            } finally {
                running = false;
                synchronized (SLOT_LOCK) {
                    SLOT_LOCK.notifyAll();
                }
                Looper mainLooper = Looper.getMainLooper();
                if (mainLooper != null) {
                    mainLooper.quitSafely();
                }
            }
        }, "mrf-cap");
        captureThread.setDaemon(true);
        captureThread.start();

        try {
            Looper.loop();
        } catch (Throwable ignored) {
        }
    }

    private static void runWriter(OutputStream out) {
        FrameSlot local = new FrameSlot();
        long lastSeq = -1;
        while (running) {
            int len;
            synchronized (SLOT_LOCK) {
                while (running && (!hasReady || readySlot.seq == lastSeq)) {
                    try {
                        SLOT_LOCK.wait(250);
                    } catch (InterruptedException e) {
                        return;
                    }
                }
                if (!running) {
                    return;
                }
                FrameSlot tmp = local;
                local = readySlot;
                readySlot = tmp;
                hasReady = false;
                lastSeq = local.seq;
                len = local.payloadLen;
            }
            try {
                encodeHeader(local.header, local.width, local.height, local.rawW, local.rawH, local.tsNs, len);
                out.write(local.header, 0, HEADER_BYTES);
                out.write(local.bgr, 0, len);
                out.flush();
            } catch (IOException e) {
                running = false;
                return;
            }
        }
    }

    private static void encodeHeader(byte[] h, int w, int ht, int rawW, int rawH, long tsNs, int payloadLen) {
        h[0] = MAGIC[0];
        h[1] = MAGIC[1];
        h[2] = MAGIC[2];
        h[3] = MAGIC[3];
        putU16LE(h, 4, w);
        putU16LE(h, 6, ht);
        putU16LE(h, 8, rawW);
        putU16LE(h, 10, rawH);
        putU64LE(h, 12, tsNs);
        putU32LE(h, 20, payloadLen);
    }

    private static void putU16LE(byte[] b, int off, int v) {
        b[off] = (byte) (v & 0xFF);
        b[off + 1] = (byte) ((v >>> 8) & 0xFF);
    }

    private static void putU32LE(byte[] b, int off, int v) {
        b[off] = (byte) (v & 0xFF);
        b[off + 1] = (byte) ((v >>> 8) & 0xFF);
        b[off + 2] = (byte) ((v >>> 16) & 0xFF);
        b[off + 3] = (byte) ((v >>> 24) & 0xFF);
    }

    private static void putU64LE(byte[] b, int off, long v) {
        for (int i = 0; i < 8; i++) {
            b[off + i] = (byte) ((v >>> (8 * i)) & 0xFF);
        }
    }

    private static void publishBgr(byte[] srcBgr, int w, int h, int rawW, int rawH, long tsNs) {
        int payloadLen = w * h * 3;
        synchronized (SLOT_LOCK) {
            if (writeSlot.bgr == null || writeSlot.bgr.length < payloadLen) {
                writeSlot.bgr = new byte[payloadLen];
            }
            System.arraycopy(srcBgr, 0, writeSlot.bgr, 0, payloadLen);
            writeSlot.width = w;
            writeSlot.height = h;
            writeSlot.rawW = rawW;
            writeSlot.rawH = rawH;
            writeSlot.tsNs = tsNs;
            writeSlot.payloadLen = payloadLen;
            writeSlot.seq = ++seqCounter;

            FrameSlot tmp = writeSlot;
            writeSlot = readySlot;
            readySlot = tmp;
            hasReady = true;
            SLOT_LOCK.notifyAll();
        }
    }

    private static final class DisplayMetricsInfo {
        int width;
        int height;
        int layerStack;
    }

    private static DisplayMetricsInfo queryDisplayInfo(int displayId) {
        DisplayMetricsInfo info = new DisplayMetricsInfo();
        info.width = 1280;
        info.height = 720;
        info.layerStack = 0;
        try {
            Class<?> dmgCls = Class.forName("android.hardware.display.DisplayManagerGlobal");
            Object dmg = dmgCls.getMethod("getInstance").invoke(null);
            Object di = dmgCls.getMethod("getDisplayInfo", int.class).invoke(dmg, displayId);
            if (di != null) {
                Field fw = di.getClass().getField("logicalWidth");
                Field fh = di.getClass().getField("logicalHeight");
                info.width = fw.getInt(di);
                info.height = fh.getInt(di);
                try {
                    info.layerStack = di.getClass().getField("layerStack").getInt(di);
                } catch (Throwable ignored) {
                }
            }
        } catch (Throwable t) {
            System.err.println("[MaaRhythmCap] queryDisplayInfo failed: " + t);
        }
        return info;
    }

    private static int[] computeScaledSize(int rawW, int rawH, int maxShortSide) {
        int shortSide = Math.min(rawW, rawH);
        if (shortSide <= maxShortSide) {
            return new int[]{rawW & ~1, rawH & ~1};
        }
        double scale = (double) maxShortSide / (double) shortSide;
        int w = ((int) Math.round(rawW * scale)) & ~1;
        int h = ((int) Math.round(rawH * scale)) & ~1;
        return new int[]{Math.max(64, w), Math.max(64, h)};
    }

    private interface MirrorSession {
        void close();
    }

    private static MirrorSession tryCreateVirtualDisplayMirror(
            int displayId,
            int rawW,
            int rawH,
            int capW,
            int capH,
            int layerStack,
            Surface surface
    ) {
        try {
            Class<?> dmCls = Class.forName("android.hardware.display.DisplayManager");
            Method m = dmCls.getMethod(
                    "createVirtualDisplay",
                    String.class,
                    int.class,
                    int.class,
                    int.class,
                    Surface.class
            );
            VirtualDisplay vd = (VirtualDisplay) m.invoke(null, "MaaRhythmCap", capW, capH, displayId, surface);
            if (vd != null) {
                System.err.println("[MaaRhythmCap] Mirror via DisplayManager.createVirtualDisplay (static) " + capW + "x" + capH);
                return () -> {
                    try {
                        vd.release();
                    } catch (Throwable ignored) {
                    }
                };
            }
        } catch (Throwable t) {
            System.err.println("[MaaRhythmCap] Method A (DisplayManager.createVirtualDisplay) unavailable: " + unwrap(t));
        }

        try {
            Class<?> scCls = Class.forName("android.view.SurfaceControl");
            boolean secure = Build.VERSION.SDK_INT < Build.VERSION_CODES.R
                    || (Build.VERSION.SDK_INT == Build.VERSION_CODES.R && !"S".equals(Build.VERSION.CODENAME));
            Method createDisp = scCls.getMethod("createDisplay", String.class, boolean.class);
            IBinder token = (IBinder) createDisp.invoke(null, "MaaRhythmCap", secure);
            if (token != null) {
                Method openTx = scCls.getMethod("openTransaction");
                Method closeTx = scCls.getMethod("closeTransaction");
                Method setSurf = scCls.getMethod("setDisplaySurface", IBinder.class, Surface.class);
                Method setProj = scCls.getMethod("setDisplayProjection", IBinder.class, int.class, Rect.class, Rect.class);
                Method setLayer = scCls.getMethod("setDisplayLayerStack", IBinder.class, int.class);
                Method destroyDisp = scCls.getMethod("destroyDisplay", IBinder.class);
                openTx.invoke(null);
                try {
                    setSurf.invoke(null, token, surface);
                    setProj.invoke(null, token, 0, new Rect(0, 0, rawW, rawH), new Rect(0, 0, capW, capH));
                    setLayer.invoke(null, token, layerStack);
                } finally {
                    closeTx.invoke(null);
                }
                System.err.println("[MaaRhythmCap] Mirror via SurfaceControl.createDisplay " + capW + "x" + capH);
                return () -> {
                    try {
                        destroyDisp.invoke(null, token);
                    } catch (Throwable ignored) {
                    }
                };
            }
        } catch (Throwable t) {
            System.err.println("[MaaRhythmCap] Method B (SurfaceControl) unavailable: " + unwrap(t));
        }

        return null;
    }

    private static void rgbaBufferToBgr(
            ByteBuffer buf,
            int w,
            int h,
            int rowStride,
            int pixelStride,
            byte[] outBgr
    ) {
        int dstIdx = 0;
        if (pixelStride == 4 && rowStride == w * 4) {
            int total = w * h * 4;
            byte[] row = new byte[total];
            buf.position(0);
            buf.get(row, 0, total);
            for (int i = 0; i < total; i += 4) {
                outBgr[dstIdx++] = row[i + 2];
                outBgr[dstIdx++] = row[i + 1];
                outBgr[dstIdx++] = row[i];
            }
            return;
        }
        byte[] rowBuf = new byte[rowStride];
        for (int y = 0; y < h; y++) {
            buf.position(y * rowStride);
            int toRead = Math.min(rowStride, buf.remaining());
            buf.get(rowBuf, 0, toRead);
            for (int x = 0; x < w; x++) {
                int p = x * pixelStride;
                outBgr[dstIdx++] = rowBuf[p + 2];
                outBgr[dstIdx++] = rowBuf[p + 1];
                outBgr[dstIdx++] = rowBuf[p];
            }
        }
    }

    private static ImageReader createImageReader(int capW, int capH) {
        if (Build.VERSION.SDK_INT >= 29) {
            try {
                long usage = HardwareBuffer.USAGE_GPU_SAMPLED_IMAGE | HardwareBuffer.USAGE_CPU_READ_OFTEN;
                return ImageReader.newInstance(capW, capH, PixelFormat.RGBA_8888, 3, usage);
            } catch (Throwable t) {
                System.err.println("[MaaRhythmCap] ImageReader(usage) fallback: " + unwrap(t));
            }
        }
        return ImageReader.newInstance(capW, capH, PixelFormat.RGBA_8888, 3);
    }

    private static void runCaptureLoop(int maxShortSide, int maxFps, String mode, int displayId) {
        final long minIntervalNs = 1_000_000_000L / Math.max(1, maxFps);
        byte[] scratchBgr = new byte[1];
        boolean forceScreenCapture = "sc".equals(mode) || "screencapture".equals(mode);

        while (running) {
            DisplayMetricsInfo di = queryDisplayInfo(displayId);
            int rawW = di.width;
            int rawH = di.height;
            int[] capSize = computeScaledSize(rawW, rawH, maxShortSide);
            int capW = capSize[0];
            int capH = capSize[1];
            int payloadLen = capW * capH * 3;
            if (scratchBgr.length < payloadLen) {
                scratchBgr = new byte[payloadLen];
            }

            if (!forceScreenCapture) {
                ImageReader reader = createImageReader(capW, capH);
                MirrorSession session = tryCreateVirtualDisplayMirror(
                        displayId, rawW, rawH, capW, capH, di.layerStack, reader.getSurface()
                );

                if (session != null) {
                    HandlerThread ht = new HandlerThread("mrf-img");
                    ht.start();
                    Handler handler = new Handler(ht.getLooper());
                    final Object frameLock = new Object();
                    final boolean[] frameReady = new boolean[]{false};

                    reader.setOnImageAvailableListener(r -> {
                        synchronized (frameLock) {
                            frameReady[0] = true;
                            frameLock.notifyAll();
                        }
                    }, handler);

                    long lastFrameNs = 0;
                    long lastInfoCheckNs = System.nanoTime();
                    long firstWaitStartMs = SystemClock.uptimeMillis();
                    boolean gotAnyVdFrame = false;
                    boolean geometryChanged = false;
                    try {
                        while (running) {
                            long nowLoop = System.nanoTime();
                            if (nowLoop - lastInfoCheckNs > 500_000_000L) {
                                lastInfoCheckNs = nowLoop;
                                DisplayMetricsInfo cur = queryDisplayInfo(displayId);
                                if (cur.width != rawW || cur.height != rawH) {
                                    System.err.println("[MaaRhythmCap] Display geometry changed: " + cur.width + "x" + cur.height);
                                    geometryChanged = true;
                                    break;
                                }
                            }

                            Image img = reader.acquireLatestImage();
                            if (img == null) {
                                synchronized (frameLock) {
                                    if (!frameReady[0]) {
                                        try {
                                            frameLock.wait(200);
                                        } catch (InterruptedException e) {
                                            return;
                                        }
                                    }
                                    frameReady[0] = false;
                                }
                                img = reader.acquireLatestImage();
                                if (img == null) {
                                    if (!gotAnyVdFrame
                                            && !"vd".equals(mode)
                                            && (SystemClock.uptimeMillis() - firstWaitStartMs) >= 600L) {
                                        System.err.println("[MaaRhythmCap] VirtualDisplay yielded 0 frames in 600ms; switching to ScreenCapture");
                                        break;
                                    }
                                    continue;
                                }
                            }

                            gotAnyVdFrame = true;
                            try {
                                long nowNs = SystemClock.elapsedRealtimeNanos();
                                if (nowNs - lastFrameNs < minIntervalNs) {
                                    continue;
                                }
                                lastFrameNs = nowNs;
                                Image.Plane plane = img.getPlanes()[0];
                                rgbaBufferToBgr(
                                        plane.getBuffer(),
                                        img.getWidth(),
                                        img.getHeight(),
                                        plane.getRowStride(),
                                        plane.getPixelStride(),
                                        scratchBgr
                                );
                                publishBgr(scratchBgr, capW, capH, rawW, rawH, nowNs);
                            } finally {
                                img.close();
                            }
                        }
                    } finally {
                        session.close();
                        reader.close();
                        ht.quitSafely();
                    }
                    if (!running || geometryChanged) {
                        continue;
                    }
                } else {
                    reader.close();
                }
            }

            boolean ok = runScreenCaptureFallback(displayId, maxShortSide, maxFps, scratchBgr);
            if (!ok) {
                System.err.println("[MaaRhythmCap] All Android capture backends failed.");
                return;
            }
        }
    }

    private static boolean runScreenCaptureFallback(int displayId, int maxShortSide, int maxFps, byte[] scratchBgr) {
        try {
            Class<?> scCls = Class.forName("android.window.ScreenCapture");
            Class<?> argsCls = Class.forName("android.window.ScreenCapture$DisplayCaptureArgs");
            Class<?> builderCls = Class.forName("android.window.ScreenCapture$DisplayCaptureArgs$Builder");
            Class<?> scCtrlCls = Class.forName("android.view.SurfaceControl");
            IBinder dispToken = (IBinder) scCtrlCls.getMethod("getInternalDisplayToken").invoke(null);
            if (dispToken == null) {
                Method getPhysicalIds = scCtrlCls.getMethod("getPhysicalDisplayIds");
                long[] ids = (long[]) getPhysicalIds.invoke(null);
                if (ids != null && ids.length > 0) {
                    dispToken = (IBinder) scCtrlCls.getMethod("getPhysicalDisplayToken", long.class).invoke(null, ids[0]);
                }
            }
            if (dispToken == null) {
                System.err.println("[MaaRhythmCap] ScreenCapture: no display token.");
                return false;
            }
            Method captureDisplay = scCls.getMethod("captureDisplay", argsCls);
            Constructor<?> builderCtor = builderCls.getConstructor(IBinder.class);
            Method setFrameScale = builderCls.getMethod("setFrameScale", float.class);
            Method buildMethod = builderCls.getMethod("build");

            System.err.println("[MaaRhythmCap] Mirror via android.window.ScreenCapture.captureDisplay");
            long minIntervalNs = 1_000_000_000L / Math.max(1, maxFps);
            long lastNs = 0;

            while (running) {
                DisplayMetricsInfo di = queryDisplayInfo(displayId);
                int rawW = di.width;
                int rawH = di.height;
                float scale = Math.min(1.0f, (float) maxShortSide / (float) Math.min(rawW, rawH));

                Object builder = builderCtor.newInstance(dispToken);
                setFrameScale.invoke(builder, scale);
                Object captureArgs = buildMethod.invoke(builder);

                long nowNs = SystemClock.elapsedRealtimeNanos();
                long dt = nowNs - lastNs;
                if (dt < minIntervalNs) {
                    try {
                        Thread.sleep((minIntervalNs - dt) / 1_000_000L);
                    } catch (InterruptedException ignored) {
                    }
                    nowNs = SystemClock.elapsedRealtimeNanos();
                }
                lastNs = nowNs;

                Object shb = captureDisplay.invoke(null, captureArgs);
                if (shb == null) {
                    continue;
                }
                Bitmap bmp = (Bitmap) shb.getClass().getMethod("asBitmap").invoke(shb);
                if (bmp == null) {
                    continue;
                }
                try {
                    int w = bmp.getWidth();
                    int h = bmp.getHeight();
                    int need = w * h * 3;
                    if (scratchBgr.length < need) {
                        scratchBgr = new byte[need];
                    }
                    Bitmap sw = bmp.getConfig() == Bitmap.Config.ARGB_8888
                            ? bmp
                            : bmp.copy(Bitmap.Config.ARGB_8888, false);
                    try {
                        ByteBuffer bb = ByteBuffer.allocateDirect(w * h * 4);
                        sw.copyPixelsToBuffer(bb);
                        bb.rewind();
                        rgbaBufferToBgr(bb, w, h, w * 4, 4, scratchBgr);
                        publishBgr(scratchBgr, w, h, rawW, rawH, nowNs);
                    } finally {
                        if (sw != bmp) {
                            sw.recycle();
                        }
                    }
                } finally {
                    bmp.recycle();
                }
                try {
                    HardwareBuffer hb = (HardwareBuffer) shb.getClass().getMethod("getHardwareBuffer").invoke(shb);
                    if (hb != null) {
                        hb.close();
                    }
                } catch (Throwable ignored) {
                }
            }
            return true;
        } catch (Throwable t) {
            System.err.println("[MaaRhythmCap] Method C (ScreenCapture) unavailable: " + unwrap(t));
            return false;
        }
    }

    private static Throwable unwrap(Throwable t) {
        Throwable cur = t;
        while (cur.getCause() != null) {
            cur = cur.getCause();
        }
        return cur;
    }

    private static int parseIntOr(String s, int fallback) {
        try {
            return Integer.parseInt(s.trim());
        } catch (Exception e) {
            return fallback;
        }
    }

    private static int clampInt(int v, int lo, int hi) {
        return Math.max(lo, Math.min(hi, v));
    }
}
