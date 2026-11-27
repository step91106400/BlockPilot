"""Background jobs: one job controls the player at a time. Skills receive a JobCtx and stay deterministic."""
import threading
import time
import traceback
from contextlib import contextmanager

from .bridge import Bridge, BridgeError, REPLAY_SAFE
from .store import Store


class JobCancelled(Exception):
    pass


class SkillError(Exception):
    """Expected failure. blocked=True means the job can be resumed after the cause is fixed."""

    def __init__(self, code: str, message: str, data: dict | None = None, blocked: bool = False):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.data, self.blocked = code, message, data or {}, blocked


HURT_HEALTH = 12        # at or under this health (of 20) a job stops: blocked HURT (DEAD at 0)
HEALTH_EVERY = 1.0      # seconds between health checks while tasks are polled


class JobCtx:
    def __init__(self, job_id: int, store: Store, bridge: Bridge):
        self.id = job_id
        self.store = store
        self.bridge = bridge
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()
        self.hold_event = threading.Event()      # set by the watchdog while an alert awaits the agent
        self.direct_event = threading.Event()    # a direct tool is using the client: stay parked
        self.parked = threading.Event()          # waiting in checkpoint: sends nothing until released
        self._progress = (store.get_job(job_id) or {}).get("progress", {})
        self._message = "running"
        self._health_at = 0.0
        self._blocked_error: SkillError | None = None

    def checkpoint(self):
        if self.cancel_event.is_set():
            raise JobCancelled()
        if self._blocked_error is not None:
            raise self._blocked_error
        try:
            while self.pause_event.is_set() or self.hold_event.is_set() or self.direct_event.is_set():
                self.parked.set()
                if self.cancel_event.wait(0.5):
                    raise JobCancelled()
        finally:
            self.parked.clear()

    def sleep(self, seconds: float):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self.checkpoint()
            time.sleep(min(left, 0.25))

    def call(self, method: str, **params):
        """Bridge call that waits out a user pause (in-game pause key, default F7) and short game hiccups instead of failing."""
        waited_for_game = 0.0
        waited = False
        while True:
            self.checkpoint()
            try:
                result = self.bridge.call(method, **params)
                if waited:
                    self.end_wait()
                self._watch_health(method, result)
                return result
            except BridgeError as e:
                if e.code == "ACTION_UNCONFIRMED" or (e.code == "TIMEOUT" and method not in REPLAY_SAFE):
                    self._blocked_error = SkillError("ACTION_UNCONFIRMED", f"{method}: {e.message}",
                                                     {"method": method, "params": params}, blocked=True)
                    raise self._blocked_error from e
                if e.code == "CONTROL_LEASE_EXPIRED":
                    self._blocked_error = SkillError(e.code, e.message, blocked=True)
                    raise self._blocked_error from e
                if e.code == "PAUSED":
                    self.wait_message("waiting: user paused the agent (pause key, default F7)")
                    self.sleep(2)
                elif e.code == "SAFETY":
                    self.wait_message(f"waiting: {e.message}")
                    self.sleep(1)
                elif e.code in ("GAME_NOT_RUNNING", "TIMEOUT", "REQUEST_EXPIRED", "NOT_IN_WORLD") and waited_for_game < 120:
                    self.wait_message(f"waiting: {e.code}")
                    self.sleep(5)
                    waited_for_game += 5
                else:
                    raise
                waited = True

    def _watch_health(self, method: str, result):
        """Stop if status reports injury or death. Recheck health while polling long-running movement and
        breaking tasks."""
        if method == "status":
            if ((result or {}).get("safety") or {}).get("lease_expired"):
                self._blocked_error = SkillError("CONTROL_LEASE_EXPIRED", "the bridge stopped this job after losing "
                                                 "its runtime lease; inspect the player and resume the job", blocked=True)
                raise self._blocked_error
            health = (result or {}).get("health")
        elif method == "task" and time.monotonic() - self._health_at >= HEALTH_EVERY:
            self._health_at = time.monotonic()
            health = self.bridge.call("status").get("health")
        else:
            return
        if health is None or health > HURT_HEALTH:
            return
        for m in ("task_cancel", "printer_stop"):       # let the bridge's own safety reflex get us out
            try:
                self.bridge.call(m)
            except BridgeError:
                pass
        if health <= 0:
            raise SkillError("DEAD", "the player died; the job stopped (respawn, and pick up what was dropped "
                             "within 5 minutes)", {"health": health}, blocked=True)
        raise SkillError("HURT", f"health {health:g} of 20: the job stopped before anything worse (fire, lava, a "
                         "mob?). Get the player safe and healed, then resume", {"health": health}, blocked=True)

    def wait_message(self, msg: str):
        """Temporary status shown while blocked on something outside the job; end_wait() restores the last message."""
        self.store.update_job(self.id, message=msg)

    def end_wait(self):
        self.store.update_job(self.id, message=self._message)

    @property
    def progress(self) -> dict:
        return self._progress

    def update(self, **kv):
        self._progress.update(kv)
        self.store.update_job(self.id, progress=self._progress)

    def set_message(self, msg: str):
        self._message = msg
        self.store.update_job(self.id, message=msg)

    def log(self, text: str):
        self.store.log(self.id, text)
        self.set_message(text)


class JobManager:
    def __init__(self, store: Store, bridge: Bridge, skills: dict, job_mod_settings: dict | None = None,
                 before_skill=None):
        self.store, self.bridge, self.skills = store, bridge, skills
        # {"mod": {"option": "value"}} applied while a job runs, restored afterwards
        self.job_mod_settings = job_mod_settings or {}
        self._lock = threading.RLock()
        self.before_skill = before_skill
        self._active: tuple[int, JobCtx, threading.Thread] | None = None

    def active_id(self) -> int | None:
        with self._lock:
            if self._active and self._active[2].is_alive():
                return self._active[0]
            return None

    def start(self, kind: str, params: dict) -> int:
        # Reserve and start under the same lock. Publishing an unstarted Thread
        # outside this critical section left a second request free to launch too.
        with self._lock:
            if (busy := self.active_id()) is not None:
                raise SkillError("JOB_RUNNING", f"job {busy} is still running; cancel it and wait for it to stop first")
            job_id = self.store.create_job(kind, params)
            self._launch(job_id, kind, params)
            return job_id

    @contextmanager
    def direct_control(self):
        """A synchronous control tool owns the same slot as a background job. A paused or held job that waits
        in its checkpoint sends nothing, so the tool may act then; the job stays parked until the tool is
        done, even if its pause or hold is lifted meanwhile."""
        with self._lock:
            ctx = None
            if (busy := self.active_id()) is not None:
                ctx = self._active[1]
                if not (ctx.pause_event.is_set() or ctx.hold_event.is_set()) or not ctx.parked.is_set():
                    raise SkillError("JOB_RUNNING", f"job {busy} owns the client; pause it (and wait until it shows "
                                     "paused) or stop it before direct control")
                ctx.direct_event.set()
            try:
                yield
            finally:
                if ctx is not None:
                    ctx.direct_event.clear()

    def _launch(self, job_id: int, kind: str, params: dict):
        ctx = JobCtx(job_id, self.store, self.bridge)
        thread = threading.Thread(target=self._run, args=(ctx, kind, params), name=f"job-{job_id}", daemon=True)
        with self._lock:
            self._active = (job_id, ctx, thread)
        self.store.update_job(job_id, state="running", message="started")
        thread.start()

    def _enter_job_mode(self, ctx: JobCtx) -> dict:
        """Arm the in-game safety reflexes and apply job-time mod settings as temporary values: the mod
        remembers the user's own values and puts them back when the job ends, while the agent is paused
        (F7) and before the game saves its configs."""
        # A job without a confirmed lease has no fail-stop on runtime loss. Do not
        # silently continue after an unavailable/old bridge or a lost arm response.
        armed = ctx.call("safety_arm", armed=True, lease_seconds=30)
        if not (armed or {}).get("armed"):
            raise SkillError("CONTROL_NOT_ARMED", "the bridge did not confirm the control lease", blocked=True)
        restore = {}       # only used with an older mod that lacks mod_config_restore
        for mod, values in self.job_mod_settings.items():
            try:
                restore[mod] = self.bridge.call("mod_config", mod=mod, names=list(values))
                self.bridge.call("mod_config_set", mod=mod, values=values, temporary=True)
            except BridgeError:
                pass   # mod not installed or bridge unavailable; the job still works without it
        return restore

    def _leave_job_mode(self, restore: dict):
        try:
            self.bridge.call("mod_config_restore")
        except BridgeError as e:
            if e.code == "UNKNOWN_METHOD":
                for mod, values in restore.items():
                    try:
                        self.bridge.call("mod_config_set", mod=mod, values=values)
                    except BridgeError:
                        pass
        try:
            self.bridge.call("safety_arm", armed=False)
        except BridgeError:
            pass

    def _run(self, ctx: JobCtx, kind: str, params: dict):
        restore = {}
        try:
            state, message, event = self._run_skill(ctx, kind, params, restore)
        finally:
            self._leave_job_mode(restore)
        # Publish the final state only now: a resume that sees "blocked" must also find the thread gone,
        # otherwise it would treat the job as live and nothing would ever run it again.
        self.store.update_job(ctx.id, state=state, message=message)
        if event:
            self.store.log(ctx.id, event)

    def _run_skill(self, ctx: JobCtx, kind: str, params: dict, restore: dict | None = None) -> tuple[str, str, str | None]:
        """Run the skill; returns (final state, message, event to log)."""
        try:
            if restore is not None:
                restore.update(self._enter_job_mode(ctx))
            if self.before_skill is not None:
                self.before_skill(ctx)
            result = self.skills[kind](ctx, **params)
            # Some existing fallback paths catch SkillError to try another route.
            # They must not hide an uncertain action or publish success after it.
            ctx.checkpoint()
            ctx.update(result=result)
            return "done", "finished", "job finished"
        except JobCancelled:
            self._safe_stop()
            return "cancelled", "cancelled", None
        except SkillError as e:
            ctx.update(error={"code": e.code, "message": e.message, **e.data})
            self._safe_stop()
            state = "blocked" if e.blocked else "failed"
            return state, f"{e.code}: {e.message}", f"{state}: {e.code}: {e.message}"
        except BridgeError as e:
            # where it came from: a bare NO_CONTAINER says nothing about which step met a closed screen
            ctx.update(error={"code": e.code, "message": e.message, "trace": traceback.format_exc()[-1500:]})
            self._safe_stop()
            return "failed", f"{e.code}: {e.message}", None
        except Exception as e:  # noqa: BLE001 - surface anything unexpected to the agent
            ctx.update(error={"code": "INTERNAL", "message": repr(e), "trace": traceback.format_exc()[-1500:]})
            self._safe_stop()
            return "failed", f"INTERNAL: {e!r}", None

    def _safe_stop(self):
        for method in ("printer_stop", "task_cancel"):
            try:
                self.bridge.call(method)
            except BridgeError:
                pass

    def hold(self, on: bool):
        """Freeze (or release) the running job without changing its state: printer and movement stop at once,
        and the job's next bridge call or sleep waits until released."""
        with self._lock:
            active = self._active if self._active and self._active[2].is_alive() else None
        if active is None:
            return
        if on:
            active[1].hold_event.set()
            self._safe_stop()
            time.sleep(0.3)          # a call already in flight (e.g. printer_start) may land after the first stop
            self._safe_stop()
            active[1].wait_message("held: anti-cheat alert waiting for the agent (resolve_alert)")
        elif active[1].hold_event.is_set():
            active[1].hold_event.clear()
            active[1].end_wait()

    def control(self, action: str, job_id: int | None = None) -> dict:
        with self._lock:
            return self._control(action, job_id)

    def _control(self, action: str, job_id: int | None = None) -> dict:
        with self._lock:
            active = self._active if self._active and self._active[2].is_alive() else None
        target = job_id if job_id is not None else (active[0] if active else (self.store.latest_job() or {}).get("id"))
        if target is None:
            raise SkillError("NO_JOB", "there are no jobs")
        job = self.store.get_job(target)
        if job is None:
            raise SkillError("NO_JOB", f"job {target} does not exist")
        live = active and active[0] == target
        if live and job["state"] not in ("running", "paused", "queued"):
            active[2].join(timeout=2.0)          # finished thread still exiting; wait for it
            live = active[2].is_alive()

        if action == "cancel":
            if live:
                active[1].cancel_event.set()
                active[1].pause_event.clear()
            else:
                self.store.update_job(target, state="cancelled", message="cancelled")
        elif action == "pause":
            if not live:
                raise SkillError("NOT_RUNNING", f"job {target} is {job['state']}, not running")
            active[1].pause_event.set()
            self._safe_stop()
            self.store.update_job(target, state="paused", message="paused by agent")
        elif action == "resume":
            if live:
                active[1].pause_event.clear()
                self.store.update_job(target, state="running", message="resumed")
            elif job["state"] in ("blocked", "interrupted", "failed", "cancelled", "paused"):
                if (busy := self.active_id()) is not None:
                    raise SkillError("JOB_RUNNING", f"job {busy} is running")
                self.store.log(target, "resumed")
                self._launch(target, job["kind"], job["params"])
            else:
                raise SkillError("NOT_RESUMABLE", f"job {target} is {job['state']}")
        else:
            raise SkillError("BAD_PARAMS", "action must be pause, resume or cancel")
        return self.store.get_job(target)
