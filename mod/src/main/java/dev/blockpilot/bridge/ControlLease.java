package dev.blockpilot.bridge;

/** Client-thread lease. Expiry and explicit disarm both stop automation, including
 * when no survival reflex is active. A late heartbeat cannot resurrect an expired job. */
final class ControlLease {
    private final Runnable stop;
    private boolean armed;
    private boolean expired;
    private long until;

    ControlLease(Runnable stop) {
        this.stop = stop;
    }

    void arm(boolean value, long now, long duration) {
        if (!value) {
            // An earlier printer_stop RPC may have expired without running. The
            // disarm operation itself must stop both consumers before dropping the lease.
            try {
                stop.run();
            } catch (RuntimeException error) {
                armed = true;
                expired = true;
                until = now;             // retry stopping on the next tick; never renew this failed stop
                throw error;
            }
        }
        armed = value;
        expired = false;
        until = now + duration;
    }

    boolean isArmed(long now) {
        return armed && now < until;
    }

    boolean expired() {
        return expired;
    }

    void check(long now) {
        if (armed && now >= until) {
            expired = true;
            stop.run();                 // on failure, leave it due so the next tick retries stopping
            armed = false;
        }
    }

    void touch(long now) {
        check(now);
        if (armed) until = Math.max(until, now + 30_000L);
    }
}
