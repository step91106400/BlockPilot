"""Anti-cheat watchdog. Watches chat for anti-cheat style messages and lets the agent (LLM) decide.

Servers broadcast plenty of lines that merely contain such words (other players, ads, jokes), so the
watchdog does not decide on its own. On a suspicious line it opens an alert and, if a job is running,
holds it (printer off, no further actions) until the agent calls resolve_alert. If nobody answers within
alert_timeout seconds the job is paused for the user. A disconnect during a job is reported with the
kick reason from the game log.
"""
import re
import threading
import time
from pathlib import Path

from .bridge import BridgeError

POLL_S = 1.0
CONTEXT_LINES = 6


class Watchdog:
    def __init__(self, settings, store, bridge, jobs):
        self.settings, self.store, self.bridge, self.jobs = settings, store, bridge, jobs
        self._lock = threading.Lock()
        self.alerts: list[dict] = []
        self._next_id = 1
        self._seq = None
        self._recent: list[dict] = []
        self._was_in_world = None
        self._player = None
        threading.Thread(target=self._loop, name="watchdog", daemon=True).start()

    # -------------------------------------------------------------- public

    def open_alerts(self) -> list[dict]:
        with self._lock:
            return [dict(a) for a in self.alerts if a["state"] in ("open", "holding")]

    def resolve(self, alert_id: int, related: bool, note: str = "") -> dict:
        with self._lock:
            alert = next((a for a in self.alerts if a["id"] == alert_id), None)
            if alert is None:
                raise KeyError(alert_id)
            if alert["state"] not in ("open", "holding"):
                return dict(alert)
            alert["state"] = "related" if related else "unrelated"
            alert["note"] = note
            others_holding = any(a["state"] == "holding" for a in self.alerts if a is not alert)
        job_id = alert.get("job_id")
        if related:
            self._pause_job(f"anti-cheat alert {alert_id} judged related to us: {note}")
        elif not others_holding:
            self.jobs.hold(False)
        self.store.log(job_id, f"alert {alert_id} resolved by agent as {'RELATED' if related else 'unrelated'}"
                       + (f": {note}" if note else ""))
        return dict(alert)

    # -------------------------------------------------------------- loop

    def _loop(self):
        while True:
            time.sleep(POLL_S)
            try:
                self._tick()
            except BridgeError:
                pass
            except Exception as e:  # noqa: BLE001 - the watchdog must never die
                self.store.log(None, f"watchdog error: {e!r}")

    def _tick(self):
        self._expire()
        try:
            st = self.bridge.call("status")
        except BridgeError:
            # No answer is not a disconnect: the game can stall for seconds. Only the game
            # itself saying "not in a world" counts.
            return
        in_world = bool(st.get("in_world"))
        if st.get("player_name"):
            self._player = st["player_name"]
        self._out_count = 0 if in_world else getattr(self, "_out_count", 0) + 1
        if self._was_in_world and self._out_count == 2 and self.jobs.active_id() is not None:
            self._open("disconnected", self._kick_lines(), hold=False)    # two checks in a row, 1 s apart
        if in_world or self._out_count >= 2:
            self._was_in_world = in_world
        if not in_world:
            return

        if self._seq is None:      # start from now: old lines were seen (or not) before we started
            self._seq = self.bridge.call("chat", since=0, limit=1).get("last_seq", 0)
            return
        chat = self.bridge.call("chat", since=self._seq, limit=100)
        self._seq = chat.get("last_seq", self._seq)
        for line in chat.get("lines", []):
            if line.get("kind") == "bridge":
                continue
            self._recent = (self._recent + [line])[-CONTEXT_LINES:]
            if self._suspicious(line.get("text", "")):
                self._open("chat", [dict(l) for l in self._recent], hold=True)

    def _suspicious(self, text: str) -> bool:
        low = text.lower()
        return any(k.lower() in low for k in self.settings.alert_keywords)

    def _open(self, kind: str, lines: list, hold: bool):
        job_id = self.jobs.active_id()
        holding = hold and job_id is not None
        with self._lock:
            alert = {"id": self._next_id, "kind": kind, "time": time.time(), "state": "holding" if holding else "open",
                     "you_are": self._player, "lines": [{"kind": l.get("kind"), "text": l.get("text")} for l in lines],
                     "job_id": job_id, "activity": self._activity(job_id),
                     "deadline": time.time() + self.settings.alert_timeout if holding else None}
            self._next_id += 1
            self.alerts = (self.alerts + [alert])[-50:]
        if holding:
            self.jobs.hold(True)
        what = alert["lines"][-1]["text"] if alert["lines"] else kind
        self.store.log(job_id, f"ALERT {alert['id']} ({kind}): {what[:160]}"
                       + (f" - job held, resolve_alert within {self.settings.alert_timeout}s" if holding else ""))

    def _activity(self, job_id) -> dict:
        out = {}
        if job_id is not None:
            job = self.store.get_job(job_id) or {}
            out["job"] = f"{job.get('kind')} ({job.get('state')}): {job.get('message', '')[:120]}"
        try:
            out["task"] = self.bridge.call("task").get("kind")
            out["printer_on"] = self.bridge.call("printer_config", names=["workingSwitch"]).get("workingSwitch") == "true"
        except BridgeError:
            pass
        return out

    def _expire(self):
        now = time.time()
        expired = []
        with self._lock:
            for a in self.alerts:
                if a["state"] == "holding" and a["deadline"] and now > a["deadline"]:
                    a["state"] = "timed_out"
                    expired.append(a)
        for a in expired:
            self._pause_job(f"anti-cheat alert {a['id']} not resolved within {self.settings.alert_timeout}s")

    def _pause_job(self, why: str):
        job_id = self.jobs.active_id()
        if job_id is not None:
            try:
                self.jobs.control("pause", job_id)      # pause first, so releasing the hold resumes nothing
            except Exception:  # noqa: BLE001
                pass
        self.jobs.hold(False)
        if job_id is not None:
            self.store.update_job(job_id, message=f"paused: {why}")
        self.store.log(job_id, f"job paused for the user: {why}")

    def _kick_lines(self) -> list:
        """Disconnect / kick reason from the tail of the game log."""
        log = Path(self.settings.game_dir) / "logs" / "latest.log"
        try:
            tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
        except OSError:
            return [{"kind": "log", "text": "disconnected (game log unreadable)"}]
        pat = re.compile(r"disconnect|kick|lost connection|反作弊|作弊", re.I)
        hits = [l for l in tail if pat.search(l)][-4:]
        return [{"kind": "log", "text": l[-300:]} for l in hits] or [{"kind": "log", "text": "disconnected (no reason in log)"}]
