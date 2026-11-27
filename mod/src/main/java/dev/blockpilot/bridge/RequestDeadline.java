package dev.blockpilot.bridge;

/** Separates a request that has not run from one whose result is merely unknown.
 * The HTTP thread may expire it while the client thread is still busy. */
final class RequestDeadline {
    private final long deadline;
    private boolean started;
    private boolean expired;

    RequestDeadline(long deadline) {
        this.deadline = deadline;
    }

    synchronized boolean begin(long now) {
        if (started || expired || now >= deadline) {
            if (!started) expired = true;
            return false;
        }
        started = true;
        return true;
    }

    /** True only when no operation ran and none can run later. */
    synchronized boolean expireBeforeStart() {
        if (started) return false;
        expired = true;
        return true;
    }
}
