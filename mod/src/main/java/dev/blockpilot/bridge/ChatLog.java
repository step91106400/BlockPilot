package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;

import java.util.ArrayDeque;

/** Ring buffer of received chat/system lines with monotonically increasing sequence numbers. */
public final class ChatLog {
    private record Line(long seq, long time, String kind, String text) {}

    private final int capacity;
    private final ArrayDeque<Line> lines = new ArrayDeque<>();
    private long nextSeq = 1;

    ChatLog(int capacity) {
        this.capacity = capacity;
    }

    public synchronized void add(String kind, String text) {
        lines.addLast(new Line(nextSeq++, System.currentTimeMillis(), kind, text));
        while (lines.size() > capacity) lines.removeFirst();
    }

    public synchronized JsonObject since(long seq, int limit) {
        JsonArray arr = new JsonArray();
        for (Line l : lines) {
            if (l.seq <= seq) continue;
            JsonObject o = new JsonObject();
            o.addProperty("seq", l.seq);
            o.addProperty("time", l.time);
            o.addProperty("kind", l.kind);
            o.addProperty("text", l.text);
            arr.add(o);
        }
        while (arr.size() > limit) arr.remove(0);
        JsonObject out = new JsonObject();
        out.add("lines", arr);
        out.addProperty("last_seq", nextSeq - 1);
        return out;
    }
}
