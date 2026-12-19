package com.fox.MFAAvalonia;

/** A game becomes actionable only after its own stable, fresh captured frame. */
final class MfaGameHandoff {
    final String packageName;
    volatile boolean confirmed;
    private long since = -1, firstFrame;

    MfaGameHandoff(String packageName) { this.packageName = packageName; }

    boolean ready(String foreground, boolean captureReady, long frames, long now) {
        if (!packageName.equals(foreground) || !captureReady) { since = -1; return false; }
        if (since < 0) { since = now; firstFrame = frames; return false; }
        if (now - since < 350 || frames <= firstFrame) return false;
        confirmed = true;
        return true;
    }
}
