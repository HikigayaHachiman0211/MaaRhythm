package com.fox.MFAAvalonia;

/** Keep the controller canvas fixed while Android rotates/scales the captured display. */
final class MfaCaptureGeometry {
    final int width, height;
    private volatile Mapping current;

    MfaCaptureGeometry(int width, int height) {
        if (width <= height || height <= 0) throw new IllegalArgumentException("Invalid landscape canvas");
        this.width = width; this.height = height;
    }

    boolean update(int screenWidth, int screenHeight, int rotation, long frames, long now) {
        if (screenWidth <= 0 || screenHeight <= 0) return false;
        Mapping previous = current;
        if (previous != null && previous.screenWidth == screenWidth && previous.screenHeight == screenHeight
                && previous.rotation == rotation) return false;
        current = new Mapping(width, height, screenWidth, screenHeight, rotation, frames, now);
        return true;
    }

    Mapping mapping() { return current; }
    boolean ready(long frames, long now) {
        Mapping value = current;
        return value != null && value.screenWidth > value.screenHeight
            && frames > value.afterFrame && now - value.changedAt >= 350;
    }

    static final class Mapping {
        final int screenWidth, screenHeight, rotation;
        final long afterFrame, changedAt;
        private final double scale, left, top;

        Mapping(int width, int height, int screenWidth, int screenHeight, int rotation, long frames, long now) {
            this.screenWidth = screenWidth; this.screenHeight = screenHeight; this.rotation = rotation;
            afterFrame = frames; changedAt = now;
            scale = Math.min((double) width / screenWidth, (double) height / screenHeight);
            left = (width - screenWidth * scale) / 2;
            top = (height - screenHeight * scale) / 2;
        }

        float x(int value) { return coordinate((value - left) / scale, screenWidth); }
        float y(int value) { return coordinate((value - top) / scale, screenHeight); }
        private static float coordinate(double value, int limit) {
            if (value < -0.5 || value > limit - 0.5) throw new IllegalArgumentException("Touch outside captured display");
            return (float) Math.max(0, Math.min(limit - 1, value));
        }
    }
}
