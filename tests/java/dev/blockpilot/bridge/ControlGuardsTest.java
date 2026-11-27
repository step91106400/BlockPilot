package dev.blockpilot.bridge;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicInteger;

/** Plain JDK regression tests; does not initialize Minecraft or connect to a game. */
public final class ControlGuardsTest {
    private static void check(boolean value, String message) {
        if (!value) throw new AssertionError(message);
    }

    public static void main(String[] args) throws Exception {
        queuedRequestsExpire();
        runningRequestsStayUncertain();
        deadlineRaceHasOneWinner();
        expiredLeaseStopsAndCannotRevive();
        normalHeartbeatAndDisarmPreserveManualControl();
        disarmStopsAfterEarlierRpcWasLost();
        failedStopIsRetriedInsteadOfDisarmed();
        System.out.println("7 control-guard scenarios passed");
    }

    private static void queuedRequestsExpire() {
        AtomicInteger clicks = new AtomicInteger();
        RequestDeadline request = new RequestDeadline(100);
        check(request.expireBeforeStart(), "queued operation must be definitively cancellable");
        if (request.begin(50)) clicks.incrementAndGet();
        check(clicks.get() == 0, "HTTP timeout must invalidate a late client-thread click");
        RequestDeadline waitingInHttpPool = new RequestDeadline(100);
        check(!waitingInHttpPool.begin(101), "caller deadline must survive an HTTP worker backlog");
        check(waitingInHttpPool.expireBeforeStart(), "no action ran after caller deadline");
    }

    private static void runningRequestsStayUncertain() {
        RequestDeadline request = new RequestDeadline(100);
        check(request.begin(50), "a timely request should run");
        check(!request.expireBeforeStart(), "started click cannot be reported as never executed");
        check(!request.begin(60), "the same queued request must not start twice");
    }

    private static void deadlineRaceHasOneWinner() throws Exception {
        for (int n = 0; n < 100; n++) {
            RequestDeadline request = new RequestDeadline(100);
            CountDownLatch go = new CountDownLatch(1);
            boolean[] outcome = new boolean[2];
            Thread client = new Thread(() -> {
                try { go.await(); } catch (InterruptedException e) { throw new AssertionError(e); }
                outcome[0] = request.begin(50);
            });
            Thread http = new Thread(() -> {
                try { go.await(); } catch (InterruptedException e) { throw new AssertionError(e); }
                outcome[1] = request.expireBeforeStart();
            });
            client.start(); http.start(); go.countDown(); client.join(); http.join();
            check(outcome[0] != outcome[1], "execution and confirmed non-execution cannot both win");
        }
    }

    private static void expiredLeaseStopsAndCannotRevive() {
        AtomicInteger stops = new AtomicInteger();
        boolean[] printerAndMovement = {true, true};
        ControlLease lease = new ControlLease(() -> {
            printerAndMovement[0] = false;
            printerAndMovement[1] = false;
            stops.incrementAndGet();
        });
        lease.arm(true, 0, 30_000);
        lease.check(29_999);
        check(printerAndMovement[0], "normal work must not be stopped early");
        lease.check(30_000);
        check(!printerAndMovement[0] && !printerAndMovement[1], "expiry must stop both consumers");
        check(lease.expired(), "status must tell the runtime why control stopped");
        lease.touch(30_001);
        lease.check(60_000);
        check(!lease.isArmed(30_001), "late RPC must not silently revive an expired job");
        check(stops.get() == 1, "expiry must be a one-time stop, not interfere with later manual play");
        lease.arm(true, 60_000, 30_000);
        check(lease.isArmed(60_001) && !lease.expired(), "explicit resume may re-arm the job");
    }

    private static void normalHeartbeatAndDisarmPreserveManualControl() {
        AtomicInteger stops = new AtomicInteger();
        ControlLease lease = new ControlLease(stops::incrementAndGet);
        lease.arm(true, 0, 30_000);
        lease.touch(20_000);
        lease.check(30_001);
        check(lease.isArmed(30_001), "heartbeat should extend a live lease");
        lease.arm(false, 31_000, 30_000);
        lease.check(100_000);
        check(stops.get() == 1 && !lease.expired(), "disarm stops once; a completed job must not later stop manual controls");
        lease.arm(true, 200_000, 30_000);
        lease.touch(230_001);
        check(stops.get() == 2 && lease.expired(), "heartbeat must detect expiry even before the next tick");
    }

    private static void disarmStopsAfterEarlierRpcWasLost() {
        boolean[] active = {true, true}; // earlier printer_stop/task_cancel requests did not execute
        ControlLease lease = new ControlLease(() -> { active[0] = false; active[1] = false; });
        lease.arm(true, 0, 30_000);
        lease.arm(false, 1_000, 30_000);
        check(!active[0] && !active[1], "disarm must stop orphaned printer and movement itself");
        check(!lease.isArmed(1_000), "only then may it release the lease");
    }

    private static void failedStopIsRetriedInsteadOfDisarmed() {
        AtomicInteger attempts = new AtomicInteger();
        ControlLease lease = new ControlLease(() -> {
            if (attempts.incrementAndGet() == 1) throw new IllegalStateException("temporary stop failure");
        });
        lease.arm(true, 0, 30_000);
        try {
            lease.arm(false, 1_000, 30_000);
            throw new AssertionError("failed stop must not return successful disarm");
        } catch (IllegalStateException expected) {
            check(lease.expired(), "failed stop must prevent further controls and renewal");
        }
        lease.touch(1_001);  // even the watchdog's heartbeat must retry stopping, not extend the deadline
        check(attempts.get() == 2 && !lease.isArmed(1_001), "failed stop must be retried before disarming");
        lease.check(40_000);
        check(attempts.get() == 2, "successful stop should not repeat");
    }
}
