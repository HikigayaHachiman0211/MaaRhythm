package com.fox.MFAAvalonia;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Android-independent buffering of simultaneous fingers, shared by the service and JVM tests. */
public final class MfaTouchStream {
    public static final int WINDOW_MS = 24;
    private final int width, height, maxStrokes;
    private final ArrayDeque<Event> pending = new ArrayDeque<>();
    private final Map<Integer, Boolean> requested = new HashMap<>();
    private final Map<Integer, Segment> held = new LinkedHashMap<>();
    private long nextStart = -1, nextId = 1, lastEvent = -1;
    private String error = "";

    private static final class Event {
        final int kind, contact, x, y;
        final long time;
        Event(int kind, int contact, int x, int y, long time) {
            this.kind = kind; this.contact = contact; this.x = x; this.y = y; this.time = time;
        }
    }

    public static final class Segment {
        public final long id;
        public final int contact;
        public final boolean continued;
        public final long start;
        public long end;
        public boolean willContinue = true;
        public long elapsedMs;
        public boolean moved;
        public final List<int[]> points = new ArrayList<>();
        Segment(long id, int contact, boolean continued, long start, int x, int y) {
            this.id = id; this.contact = contact; this.continued = continued; this.start = start;
            points.add(new int[] {x, y});
        }
        int[] last() { return points.get(points.size() - 1); }
    }

    public MfaTouchStream(int width, int height, int maxStrokes) {
        if (width <= 0 || height <= 0 || maxStrokes <= 0) throw new IllegalArgumentException("Invalid touch bounds");
        this.width = width; this.height = height; this.maxStrokes = maxStrokes;
    }

    public synchronized boolean offer(int kind, int contact, int x, int y, long now) {
        if (!error.isEmpty()) return false;
        if (kind < 6 || kind > 8 || contact < 0 || contact >= maxStrokes || now < lastEvent)
            return fail("Invalid touch event/order");
        if (kind != 8 && (x < 0 || y < 0 || x >= width || y >= height))
            return fail("Touch is outside the captured display");
        if (kind == 8 && !requested.containsKey(contact)) return true; // release_all is idempotent
        if (kind == 6 && requested.containsKey(contact)) return fail("Finger pressed twice");
        if (kind == 7 && !requested.containsKey(contact)) return fail("Move without a pressed finger");
        if (pending.size() >= 4096) return fail("Touch queue overflow");
        if (kind == 6) requested.put(contact, true);
        if (kind == 8) requested.remove(contact);
        pending.addLast(new Event(kind, contact, x, y, now));
        lastEvent = now;
        return true;
    }

    public synchronized long readyAt() {
        if (nextStart < 0 && !pending.isEmpty()) nextStart = pending.peekFirst().time;
        return nextStart < 0 ? -1 : nextStart + WINDOW_MS;
    }

    public synchronized List<Segment> poll(long now) {
        long ready = readyAt();
        if (!error.isEmpty() || ready < 0 || now < ready) return null;
        long lag = now - ready;
        if (lag > 250) { fail("Gesture callbacks fell over 250 ms behind; input stopped"); return null; }
        long cutoff = ready + (lag > 5L ? Math.min(36L, lag) : 0L);
        long span = Math.max(WINDOW_MS, cutoff - nextStart);
        double scale = span > WINDOW_MS ? (double) WINDOW_MS / (double) span : 1.0;
        List<Segment> out = new ArrayList<>();
        Map<Integer, Long> lastEndedByContact = new HashMap<>();
        for (Map.Entry<Integer, Segment> entry : held.entrySet()) {
            Segment previous = entry.getValue();
            int[] p = previous.last();
            Segment segment = new Segment(previous.id, previous.contact, true, 0, p[0], p[1]);
            segment.elapsedMs = previous.elapsedMs + Math.max(0L, previous.end - previous.start);
            segment.moved = previous.moved;
            entry.setValue(segment);
            out.add(segment);
        }
        boolean hasClosingContinued = false;
        long maxClosingContinuedEnd = 2L;
        while (!pending.isEmpty() && pending.peekFirst().time < cutoff) {
            Event event = pending.removeFirst();
            long rawT = Math.max(0L, Math.round((event.time - nextStart) * scale));
            long maxAllowedT = scale < 1.0 ? WINDOW_MS - 2L : WINDOW_MS - 1L;
            long t = Math.min(maxAllowedT, rawT);
            Segment segment = held.get(event.contact);
            if (event.kind == 6) {
                Long prevEnded = lastEndedByContact.get(event.contact);
                long safeStart = (prevEnded != null && scale < 1.0) ? Math.max(t, prevEnded + 1L) : t;
                segment = new Segment(nextId++, event.contact, false, safeStart, event.x, event.y);
                segment.end = Math.min(Math.max(WINDOW_MS, safeStart + 4L), safeStart + 4L);
                held.put(event.contact, segment);
                out.add(segment);
            } else if (segment != null && event.kind == 7) {
                segment.points.add(new int[] {event.x, event.y});
                int[] firstPt = segment.points.get(0);
                if (Math.abs(event.x - firstPt[0]) >= 4 || Math.abs(event.y - firstPt[1]) >= 4) {
                    segment.moved = true;
                }
                boolean roundTrip = segment.points.size() >= 3
                    && Math.abs(firstPt[0] - event.x) <= 4
                    && Math.abs(firstPt[1] - event.y) <= 4;
                long minMoveSpan = roundTrip ? 20L : 6L;
                segment.end = Math.max(segment.end, Math.max(Math.min(WINDOW_MS, t + 2L), segment.start + minMoveSpan));
            } else if (segment != null) {
                long minEnd = segment.start + 1L;
                // Keep compressed catch-up taps >= 18ms and moving flick strokes >= 36ms (>= 2 frames at 60Hz).
                if (scale < 1.0) {
                    if (segment.moved) {
                        minEnd = Math.max(minEnd, segment.start + Math.max(1L, 36L - segment.elapsedMs));
                    } else if (!segment.continued && segment.points.size() == 1) {
                        minEnd = Math.max(minEnd, segment.start + 18L);
                    }
                }
                segment.end = Math.max(minEnd, t);
                segment.willContinue = false;
                if (segment.continued) {
                    hasClosingContinued = true;
                    if (segment.end > maxClosingContinuedEnd) maxClosingContinuedEnd = segment.end;
                }
                lastEndedByContact.put(event.contact, segment.end);
                held.remove(event.contact);
            }
        }
        if (out.size() > maxStrokes) { fail("Too many stroke lifetimes in one gesture"); return null; }
        long maxContinuedHeldEnd = maxClosingContinuedEnd;
        long maxAllHeldEnd = 2L;
        for (Segment segment : held.values()) {
            int[] firstPt = segment.points.get(0);
            int[] lastPt = segment.points.get(segment.points.size() - 1);
            boolean roundTrip = segment.points.size() >= 3
                && Math.abs(firstPt[0] - lastPt[0]) <= 4
                && Math.abs(firstPt[1] - lastPt[1]) <= 4;
            long minHeld = segment.start + (roundTrip ? 20L : (segment.points.size() > 1 ? 6L : (segment.continued ? 2L : 4L)));
            long capEnd = Math.max(WINDOW_MS, segment.start + 4L);
            long end = Math.min(capEnd, Math.max(segment.end, minHeld));
            segment.end = end;
            if (end > maxAllHeldEnd) maxAllHeldEnd = end;
            if (segment.continued && end > maxContinuedHeldEnd) maxContinuedHeldEnd = end;
        }
        for (Segment segment : held.values()) {
            segment.end = (hasClosingContinued && segment.continued) ? maxContinuedHeldEnd : maxAllHeldEnd;
        }
        // Continued strokes stay down between gestures; an idle hold needs no periodic resubmission.
        nextStart = -1;
        return out.isEmpty() ? null : out;
    }

    public synchronized boolean fail(String message) {
        if (error.isEmpty()) error = message;
        pending.clear(); requested.clear(); held.clear(); nextStart = -1;
        return false;
    }
    public synchronized long lastEventTime() { return lastEvent; }
    public synchronized void releasePending(long now) {
        if (!error.isEmpty()) return;
        long releaseAt = Math.max(now, lastEvent);
        pending.clear();
        nextStart = -1;
        for (int c = 0; c < maxStrokes; ++c) {
            if (held.containsKey(c) && !requested.containsKey(c)) {
                requested.put(c, Boolean.TRUE);
            }
            if (requested.containsKey(c)) offer(8, c, 0, 0, releaseAt);
        }
    }
    public synchronized String error() { return error; }
    public synchronized boolean hasRequestedContacts() { return !requested.isEmpty(); }
    public synchronized boolean isIdle() { return pending.isEmpty() && held.isEmpty(); }
}
