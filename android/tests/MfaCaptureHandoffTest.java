package com.fox.MFAAvalonia;

public final class MfaCaptureHandoffTest {
    private static int checks;
    private static void check(boolean value, String name) {
        ++checks;
        if (!value) throw new AssertionError(name);
    }
    private static void near(float actual, float expected, String name) {
        check(Math.abs(actual - expected) < 0.02, name + ": " + actual);
    }

    public static void main(String[] args) {
        MfaCaptureGeometry capture = new MfaCaptureGeometry(2400, 1080);
        check(capture.update(1080, 2400, 0, 0, 0), "initial portrait accepted without replacing the capture session");
        check(!capture.ready(100, 10000), "portrait waits for the game instead of allowing game touches");
        check(capture.update(2400, 1080, 1, 100, 10000), "landscape handoff updates geometry");
        check(!capture.ready(101, 10200), "rotation must settle");
        check(!capture.ready(100, 11000), "stale frames cannot unblock startup");
        check(capture.ready(101, 10350), "fresh settled game frame unblocks startup");
        check(capture.width == 2400 && capture.height == 1080, "controller canvas survives rotation unchanged");
        near(capture.mapping().x(1200), 1200, "unscaled input x");
        near(capture.mapping().y(1079), 1079, "bottom row remains reachable");
        check(!capture.update(2400, 1080, 1, 101, 11000), "non-geometric display events do not reset readiness");
        check(capture.ready(101, 11000), "refresh-rate event preserves readiness");
        check(capture.update(2400, 1080, 3, 200, 12000), "opposite landscape accepted in the same capture session");
        check(!capture.ready(200, 14000), "180-degree rotation also needs a new frame");
        check(capture.ready(201, 12350), "180-degree rotation recovers without new consent");
        capture.update(1600, 720, 3, 201, 13000);
        near(capture.mapping().x(1200), 800, "screen scaling maps to physical x");
        near(capture.mapping().y(540), 360, "screen scaling maps to physical y");
        capture.update(1920, 1080, 3, 202, 14000);
        near(capture.mapping().x(240), 0, "letterbox left edge maps to display origin");
        near(capture.mapping().x(1200), 960, "letterboxed center maps to display center");
        try { capture.mapping().x(20); throw new AssertionError("black bar accepted as a touch"); }
        catch (IllegalArgumentException expected) { check(true, "black bar touches rejected"); }

        String game = "game.qualiarts.hololive.dreams.com";
        MfaGameHandoff handoff = new MfaGameHandoff(game);
        check(!handoff.ready("io.github.maarhythm.app", true, 20, 0), "the helper page cannot start game actions");
        check(!handoff.ready(game, false, 21, 100), "foreground game with unstable capture waits");
        check(!handoff.ready(game, true, 22, 200), "first foreground observation starts settling");
        check(!handoff.ready(game, true, 22, 1000), "APK's last frame cannot pass as a game frame");
        check(handoff.ready(game, true, 23, 1000) && handoff.confirmed, "prepared game becomes actionable");
        check(!handoff.ready("com.android.systemui", true, 24, 1100), "notification shade cannot receive game touches");
        check(!handoff.ready(game, true, 25, 1200), "return to game starts another settling interval");
        check(handoff.ready(game, true, 26, 1550), "return recovers after a fresh game frame");
        check(!handoff.ready("com.android.settings", true, 30, 2000), "settings never become the game target");
        check(!new MfaGameHandoff(game).ready(game, true, 9999, 3000), "a new run cannot reuse prior handoff readiness");
        System.out.println("Capture/game handoff: " + checks + " checks passed (not device validation)");
    }
}
