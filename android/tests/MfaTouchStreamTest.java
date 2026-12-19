package com.fox.MFAAvalonia;

import java.util.List;

public final class MfaTouchStreamTest {
    private static int checks;
    private static void check(boolean condition, String name) {
        ++checks;
        if (!condition) throw new AssertionError(name);
    }
    private static MfaTouchStream stream() { return new MfaTouchStream(1920, 1080, 10); }

    public static void main(String[] args) {
        MfaTouchStream s = stream();
        check(s.offer(6, 0, 100, 800, 100), "first finger down");
        check(s.offer(6, 1, 800, 800, 100), "simultaneous second finger");
        check(s.hasRequestedContacts() && !s.isIdle(), "active touches are visible to the screenshot/navigation barrier");
        s.offer(7, 0, 100, 700, 110); s.offer(8, 0, 0, 0, 120); s.offer(8, 1, 0, 0, 122);
        check(s.poll(123) == null, "collect the complete shared window");
        List<MfaTouchStream.Segment> pair = s.poll(124);
        check(pair.size() == 2 && pair.get(0).start == pair.get(1).start, "two fingers share one gesture");
        check(pair.get(0).points.get(1)[1] == 700 && pair.get(0).end == 20, "flick path and release");
        check(!pair.get(0).willContinue && !pair.get(1).willContinue, "both fingers lifted");
        check(!s.hasRequestedContacts() && s.isIdle(), "completed release drains before screenshot/navigation");

        s = stream(); s.offer(6, 0, 100, 800, 0);
        MfaTouchStream.Segment first = s.poll(24).get(0);
        check(first.willContinue && !first.continued, "hold starts with continuation enabled");
        check(s.readyAt() == -1 && s.poll(9000) == null, "idle hold does not replay or time out");
        s.offer(7, 0, 500, 750, 9001);
        MfaTouchStream.Segment moved = s.poll(9025).get(0);
        check(moved.id == first.id && moved.continued, "same physical finger after an idle hold");
        check(moved.points.get(0)[0] == 100 && moved.points.get(1)[0] == 500, "continuation starts at exact prior endpoint");
        s.offer(8, 0, 0, 0, 9026);
        MfaTouchStream.Segment last = s.poll(9050).get(0);
        check(last.id == first.id && last.continued && !last.willContinue && last.end == 1,
            "release uses a final continuation without a new press");

        s = stream(); s.offer(6, 0, 1, 1, 0); s.offer(8, 0, 0, 0, 0);
        s.offer(6, 0, 2, 2, 3); s.offer(8, 0, 0, 0, 4);
        pair = s.poll(24);
        check(pair.size() == 2 && pair.get(0).id != pair.get(1).id, "contact reuse creates a new stroke lifetime");
        check(pair.get(0).end == 1, "zero-duration tap becomes a valid one-ms stroke");
        check(s.offer(8, 9, 0, 0, 30), "cleanup lift is idempotent");
        check(!s.offer(7, 9, 1, 1, 31), "orphan move rejected");
        check(!s.offer(6, 0, 1, 1, 32), "failed stream remains stopped");

        s = stream(); check(!s.offer(6, 0, 1920, 0, 0), "out-of-bounds input rejected");
        s = stream(); check(!s.offer(6, 10, 1, 1, 0), "contact limit enforced");
        s = stream(); s.offer(6, 0, 1, 1, 10);
        check(!s.offer(7, 0, 1, 1, 9), "out-of-order time rejected");
        s = stream(); s.offer(6, 0, 1, 1, 0);
        check(!s.offer(6, 0, 1, 1, 1), "double-down rejected");

        s = new MfaTouchStream(100, 100, 2);
        for (int i = 0; i < 3; ++i) { s.offer(6, 0, 1, 1, i * 2); s.offer(8, 0, 0, 0, i * 2 + 1); }
        check(s.poll(24) == null && !s.error().isEmpty(), "cumulative stroke limit fails visibly instead of dropping notes");
        s = stream(); s.offer(6, 0, 1, 1, 0);
        check(s.poll(300) == null && s.error().contains("250"), "callback backlog aborts instead of drifting forever");

        s = stream(); s.offer(6, 0, 1, 1, 0);
        for (int i = 1; i < 4096; ++i) check(s.offer(7, 0, 1, 1, i), "queue accepts event " + i);
        check(!s.offer(7, 0, 1, 1, 4096), "unbounded queue prevented");

        // Catch-up window compresses behind-schedule events while preserving >=18ms tap hold.
        s = stream();
        s.offer(6, 0, 100, 800, 100);
        s.offer(8, 0, 0, 0, 128);
        s.offer(6, 1, 500, 800, 130);
        s.offer(8, 1, 0, 0, 158);
        List<MfaTouchStream.Segment> catchup = s.poll(160);
        check(catchup != null && catchup.size() == 2, "catch-up window drains lagged tap pair together");
        check(catchup.get(0).end - catchup.get(0).start >= 18, "catch-up keeps compressed tap >= 18ms");
        check(s.isIdle(), "catch-up completes both closed strokes without lingering state");

        // Compressed held stroke at end of catch-up window must retain positive duration and shared held end.
        s = stream();
        s.offer(6, 0, 100, 800, 100);
        s.offer(6, 1, 500, 800, 159);
        List<MfaTouchStream.Segment> heldCatchup = s.poll(160);
        check(heldCatchup != null && heldCatchup.size() == 2, "catch-up holds boundary strokes cleanly");
        check(heldCatchup.get(1).end > heldCatchup.get(1).start && heldCatchup.get(0).end == heldCatchup.get(1).end,
            "compressed boundary held strokes share positive end > start");

        // Compressed catch-up flick keeps >= 36ms active drag lifetime across 60Hz frames.
        s = stream();
        s.offer(6, 0, 100, 800, 100);
        s.offer(7, 0, 100, 720, 114);
        s.offer(7, 0, 100, 625, 130);
        s.offer(8, 0, 0, 0, 138);
        List<MfaTouchStream.Segment> flickCatchup = s.poll(160);
        check(flickCatchup != null && flickCatchup.size() == 1, "catch-up emits single moving flick");
        check(flickCatchup.get(0).end - flickCatchup.get(0).start >= 36, "catch-up keeps compressed flick >= 36ms");
        check(s.isIdle(), "compressed flick finishes cleanly without lingering state");
        System.out.println("MfaTouchStream: " + checks + " checks passed (not device/AP validation)");
    }
}
