"""Offline regressions for cancellation, retry boundaries and client ownership."""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from blockpilot.bridge import BridgeError
from blockpilot.jobs import JobCancelled, JobCtx, JobManager, SkillError
from blockpilot.store import Store
from blockpilot import service


class JobTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store._db.close)
        self.bridge = Mock()
        self.bridge.call.return_value = {"armed": True}

    def ctx(self):
        ctx = JobCtx(self.store.create_job("test", {}), self.store, self.bridge)
        ctx.sleep = Mock()
        return ctx

    def test_click_with_lost_response_is_not_replayed(self):
        state = {"clicks": 0, "cursor": False}
        def click(*args, **kwargs):
            state["clicks"] += 1
            state["cursor"] = not state["cursor"]
            raise BridgeError("TIMEOUT", "reply lost after taking the stack")
        self.bridge.call.side_effect = click
        with self.assertRaises(SkillError) as caught:
            self.ctx().call("container_click", slot=4, mode="PICKUP")
        self.assertEqual(caught.exception.code, "ACTION_UNCONFIRMED")
        self.assertTrue(caught.exception.blocked)
        self.assertEqual(state, {"clicks": 1, "cursor": True})

    def test_read_can_retry_after_timeout(self):
        self.bridge.call.side_effect = [BridgeError("TIMEOUT", "busy"), {"slots": []}]
        self.assertEqual(self.ctx().call("inventory"), {"slots": []})
        self.assertEqual(self.bridge.call.call_count, 2)

    def test_skill_fallback_cannot_send_more_actions_after_uncertainty(self):
        ctx = self.ctx()
        self.bridge.call.side_effect = BridgeError("ACTION_UNCONFIRMED", "lost click response")
        with self.assertRaises(SkillError):
            ctx.call("container_click", slot=1)
        # A skill caught the first error and tries its old fallback path.
        self.bridge.call.side_effect = None
        with self.assertRaises(SkillError) as caught:
            ctx.call("use_block", x=1, y=64, z=1)
        self.assertEqual(caught.exception.code, "ACTION_UNCONFIRMED")
        self.assertEqual(self.bridge.call.call_count, 1)

    def test_swallowed_uncertainty_cannot_publish_success(self):
        ctx = self.ctx()
        def bridge(method, **params):
            if method == "container_click":
                raise BridgeError("ACTION_UNCONFIRMED", "lost response")
            return {}
        self.bridge.call.side_effect = bridge
        def skill(context):
            try:
                context.call("container_click", slot=1)
            except SkillError:
                pass
            return {"finished": True}
        manager = JobManager(self.store, self.bridge, {"test": skill})
        state, _, _ = manager._run_skill(ctx, "test", {})
        self.assertEqual(state, "blocked")
        self.assertEqual(ctx.progress["error"]["code"], "ACTION_UNCONFIRMED")
        self.assertNotIn("result", ctx.progress)

    def test_rejected_or_expired_click_can_retry(self):
        for code in ("PAUSED", "SAFETY", "REQUEST_EXPIRED", "NOT_IN_WORLD", "GAME_NOT_RUNNING"):
            with self.subTest(code=code):
                self.bridge.reset_mock()
                self.bridge.call.side_effect = [BridgeError(code, "not executed"), {"ok": True}]
                self.assertEqual(self.ctx().call("container_click", slot=4), {"ok": True})
                self.assertEqual(self.bridge.call.call_count, 2)

    def test_cancel_during_retry_does_not_send_another_click(self):
        ctx = self.ctx()
        self.bridge.call.side_effect = BridgeError("PAUSED", "not executed")
        ctx.sleep.side_effect = lambda seconds: ctx.cancel_event.set()
        with self.assertRaises(JobCancelled):
            ctx.call("container_click", slot=4)
        self.assertEqual(self.bridge.call.call_count, 1)

    def test_expired_lease_blocks_job(self):
        self.bridge.call.return_value = {"health": 20, "safety": {"lease_expired": True}}
        with self.assertRaises(SkillError) as caught:
            self.ctx().call("status")
        self.assertEqual(caught.exception.code, "CONTROL_LEASE_EXPIRED")

    def test_concurrent_start_has_only_one_owner(self):
        entered, release_create, release_skill = (threading.Event() for _ in range(3))
        real_create = self.store.create_job
        def slow_create(*args):
            entered.set()
            release_create.wait(2)
            return real_create(*args)
        manager = JobManager(self.store, self.bridge,
                             {"test": lambda ctx: release_skill.wait(3)})
        results, errors = [], []
        def start():
            try:
                results.append(manager.start("test", {}))
            except SkillError as exc:
                errors.append(exc.code)
        with patch.object(self.store, "create_job", side_effect=slow_create):
            first = threading.Thread(target=start)
            second = threading.Thread(target=start)
            first.start()
            self.assertTrue(entered.wait(1))
            second.start()
            # Keep the first request inside creation long enough for the second
            # to hit the old check/create race, without requiring concurrent entry.
            time.sleep(0.03)
            release_create.set()
            first.join(2)
            second.join(2)
        try:
            self.assertEqual(len(results), 1)
            self.assertEqual(errors, ["JOB_RUNNING"])
            self.assertEqual(manager.active_id(), results[0])
        finally:
            release_skill.set()
            manager._active[2].join(2)

    def test_resume_competes_with_start_for_same_slot(self):
        release = threading.Event()
        manager = JobManager(self.store, self.bridge, {"test": lambda ctx: release.wait(3)})
        old = self.store.create_job("test", {})
        self.store.update_job(old, state="blocked")
        barrier = threading.Barrier(2)
        accepted, rejected = [], []
        def run(resume):
            barrier.wait(2)
            try:
                accepted.append(manager.control("resume", old) if resume else manager.start("test", {}))
            except SkillError as exc:
                rejected.append(exc.code)
        threads = [threading.Thread(target=run, args=(value,)) for value in (True, False)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(2)
        try:
            self.assertEqual(len(accepted), 1)
            self.assertEqual(rejected, ["JOB_RUNNING"])
        finally:
            release.set()
            manager._active[2].join(2)

    def test_direct_tools_cannot_change_container_during_job(self):
        release = threading.Event()
        entered = threading.Event()
        def skill(ctx):
            entered.set()
            return release.wait(3)
        manager = JobManager(self.store, self.bridge, {"test": skill})
        manager.start("test", {})
        try:
            self.assertTrue(entered.wait(1))
            with patch.object(service, "_jobs", manager), patch.object(service, "_bridge", self.bridge), \
                    patch.object(service, "_store", self.store):
                self.bridge.reset_mock()
                result = service.click_container(0)
                self.assertEqual(result["error"], "JOB_RUNNING")
                self.bridge.call.assert_not_called()
        finally:
            release.set()
            manager._active[2].join(2)

    def test_set_state_call_with_lost_reply_is_retried(self):
        self.bridge.call.side_effect = [BridgeError("TIMEOUT", "busy"), {"id": 3}]
        self.assertEqual(self.ctx().call("goto", x=1, y=2, z=3), {"id": 3})
        self.assertEqual(self.bridge.call.call_count, 2)

    def test_direct_tools_may_act_while_the_job_is_parked_and_keep_it_parked(self):
        release, entered, after = threading.Event(), threading.Event(), []
        def skill(ctx):
            entered.set()
            release.wait(3)
            ctx.checkpoint()                 # parks here while paused
            after.append(time.monotonic())
        manager = JobManager(self.store, self.bridge, {"test": skill})
        job = manager.start("test", {})
        try:
            self.assertTrue(entered.wait(1))
            ctx = manager._active[1]
            ctx.pause_event.set()
            with self.assertRaises(SkillError):          # paused, but not parked yet: still acting
                with manager.direct_control():
                    pass
            release.set()
            for _ in range(100):
                if ctx.parked.is_set():
                    break
                time.sleep(0.01)
            with manager.direct_control():
                ctx.pause_event.clear()                  # resumed meanwhile: still waits for the tool
                time.sleep(0.7)
                self.assertEqual(after, [])
                done = time.monotonic()
            manager._active[2].join(2)
            self.assertTrue(after and after[0] >= done)
        finally:
            release.set()
            ctx.pause_event.clear()
            manager._active[2].join(2)
        self.assertEqual(self.store.get_job(job)["state"], "done")

    def test_direct_owner_prevents_start_until_finished(self):
        release = threading.Event()
        manager = JobManager(self.store, self.bridge, {"test": lambda ctx: release.wait(3)})
        ids = []
        with manager.direct_control():
            thread = threading.Thread(target=lambda: ids.append(manager.start("test", {})))
            thread.start()
            time.sleep(0.03)
            self.assertEqual(ids, [])
        thread.join(2)
        try:
            self.assertEqual(len(ids), 1)
        finally:
            release.set()
            manager._active[2].join(2)

    def test_pending_recovery_runs_before_skill_and_can_block_it(self):
        skill, recovery = Mock(), Mock(side_effect=SkillError("SHULKER_RECOVERY_REQUIRED", "check box", blocked=True))
        manager = JobManager(self.store, self.bridge, {"test": skill}, before_skill=recovery)
        ctx = self.ctx()
        state, _, _ = manager._run_skill(ctx, "test", {})
        self.assertEqual(state, "blocked")
        recovery.assert_called_once_with(ctx)
        skill.assert_not_called()

    def test_unconfirmed_arm_cannot_start_a_job_without_fail_stop(self):
        for reply in ({}, {"armed": False}):
            with self.subTest(reply=reply):
                self.bridge.call.return_value = reply
                skill = Mock()
                manager = JobManager(self.store, self.bridge, {"test": skill})
                state, _, _ = manager._run_skill(self.ctx(), "test", {}, {})
                self.assertEqual(state, "blocked")
                skill.assert_not_called()

    def test_lost_arm_response_blocks_before_recovery_and_skill(self):
        def call(method, **params):
            if method == "safety_arm":
                raise BridgeError("ACTION_UNCONFIRMED", "arm reply lost")
            return {}
        self.bridge.call.side_effect = call
        recovery, skill = Mock(), Mock()
        manager = JobManager(self.store, self.bridge, {"test": skill}, before_skill=recovery)
        state, _, _ = manager._run_skill(self.ctx(), "test", {}, {})
        self.assertEqual(state, "blocked")
        recovery.assert_not_called()
        skill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
