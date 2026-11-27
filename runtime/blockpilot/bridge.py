"""Client for the in-game BlockPilot Bridge mod (JSON-RPC over loopback HTTP)."""
import json
import threading
import time
import urllib.error
import urllib.request

from .settings import Settings


# Only these calls can be replayed when a response was lost. In particular a click,
# command, bucket use or inventory swap is not safe merely because HTTP timed out.
REPLAY_SAFE = frozenset({
    "methods", "status", "input_debug", "inventory", "blocks", "voxels", "chat", "container",
    "items_nearby", "task", "lit_schematics", "lit_placements", "lit_verify", "lit_expected",
    "view_point", "printer_config", "mod_config", "safety", "best_tool",
    "printer_stop", "task_cancel", "mod_config_restore",
    # Calls that set a state rather than add to one: sending one twice ends where sending it once does
    # (a goto restarts the same move). On a lagging server a lost reply to these stopped the job for a
    # human to check; they are retried like reads. Not mod_config_set: a repeated temporary set would
    # save the temporary values as the user's own.
    "select_slot", "set_flying", "look", "goto", "path", "lit_select", "lit_layer",
    "printer_set", "printer_start", "safety_arm", "render_distance",
})


class BridgeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class Bridge:
    """Talks to one running game. Several games (windows/accounts) can run at once: each mod binds the first
    free port from the configured one and lists itself in config/blockpilot-instances/. With settings.account
    set, the bridge picks the game whose player has that name, and re-checks now and then, so a window opened
    or closed later never redirects commands to another account."""
    IDENTITY_CHECK_S = 10.0

    def __init__(self, settings: Settings):
        self.settings = settings
        self._port = None
        self._token = None
        self._base_port = None
        self._checked = 0.0
        self._lock = threading.Lock()

    def _load_credentials(self):
        path = self.settings.bridge_config
        if not path.exists():
            raise BridgeError("BRIDGE_NOT_CONFIGURED", f"{path} not found; start the game once with the mod installed")
        cfg = json.loads(path.read_text(encoding="utf-8"))
        self._base_port, self._token = cfg["port"], cfg["token"]

    def _ports(self) -> list[int]:
        ports = [self._base_port]
        inst = self.settings.bridge_config.parent / "blockpilot-instances"
        for f in sorted(inst.glob("*.json")) if inst.is_dir() else []:
            try:
                ports.append(int(json.loads(f.read_text(encoding="utf-8"))["port"]))
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return list(dict.fromkeys(ports))

    def _raw(self, port: int, method: str, timeout: float, params: dict, expect: bool = True):
        # Both processes run on this host. A queued HTTP/client-thread request must
        # not start acting after its caller has already timed out and stopped.
        body = json.dumps({"method": method, "params": params,
                           "deadline_ms": int((time.time() + timeout) * 1000)}).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self._token}"}
        if expect and self.settings.account:
            headers["X-BlockPilot-Player"] = self.settings.account.strip()   # another account's game refuses
        req = urllib.request.Request(f"http://{self.settings.bridge_host}:{port}/rpc", data=body, method="POST",
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self._token = None  # token may have been regenerated; reload next time
            try:
                return json.loads(e.read())
            except ValueError:
                raise BridgeError("HTTP_ERROR", str(e)) from None

    def _player_at(self, port: int) -> tuple[bool, str | None]:
        """(a game answers there, its player name or None when not in a world)."""
        try:
            data = self._raw(port, "status", 2.0, {}, expect=False)
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, BridgeError):
            return False, None
        r = data.get("result") or {} if data.get("ok") else {}
        return True, r.get("player_name")

    def games(self) -> list[dict]:
        """Every running game with the mod: [{port, player}]."""
        if self._token is None:
            self._load_credentials()
        out = []
        for port in self._ports():
            alive, player = self._player_at(port)
            if alive:
                out.append({"port": port, "player": player})
        return out

    def _select(self):
        want = (self.settings.account or "").strip().lower()
        games = self.games()
        if want:
            match = [g for g in games if (g["player"] or "").lower() == want]
            if not match and self._port is not None and any(g["port"] == self._port and g["player"] is None for g in games):
                return                  # our game is between worlds (menu, reconnecting): keep it
            if not match:
                seen = ", ".join(f"{g['player'] or '(not in a world)'}@{g['port']}" for g in games) or "none"
                raise BridgeError("GAME_NOT_RUNNING", f"no running game is logged in as '{self.settings.account}' "
                                  f"(games found: {seen})")
            self._port = match[0]["port"]
        else:
            # no account configured: the game on the configured port (the first one started), else the only one
            if any(g["port"] == self._base_port for g in games):
                self._port = self._base_port
            elif len(games) == 1:
                self._port = games[0]["port"]
            elif games:
                raise BridgeError("AMBIGUOUS_GAME", "several games are running; set 'account' in the runtime settings "
                                  f"to pick one: {[g['player'] for g in games]}")
            else:
                raise BridgeError("GAME_NOT_RUNNING", "cannot reach the bridge mod; is Minecraft running?")
        self._checked = time.monotonic()

    @staticmethod
    def _transport_error(method: str, error: Exception):
        refused = isinstance(getattr(error, "reason", error), ConnectionRefusedError)
        if refused or method in REPLAY_SAFE:
            raise BridgeError("GAME_NOT_RUNNING", f"cannot reach the bridge mod ({error})") from None
        raise BridgeError("ACTION_UNCONFIRMED", f"response to {method} was lost; it may already have executed. "
                          "Inspect the world/inventory before resuming; do not repeat the action blindly") from None

    def call(self, method: str, timeout: float = 15.0, **params):
        with self._lock:
            if self._token is None:
                self._load_credentials()
            if self._port is None:
                self._select()
            elif self.settings.account and time.monotonic() - self._checked > self.IDENTITY_CHECK_S:
                alive, player = self._player_at(self._port)
                if not alive or (player is not None and player.lower() != self.settings.account.strip().lower()):
                    self._select()
                self._checked = time.monotonic()
            port = self._port
        try:
            data = self._raw(port, method, timeout, params)
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            refused = isinstance(getattr(e, "reason", e), ConnectionRefusedError) or isinstance(e, ConnectionRefusedError)
            with self._lock:
                self._port = None               # find it again next time (closed, or another port now)
            if refused:
                # nothing was delivered, so trying the game we find now is safe
                try:
                    with self._lock:
                        self._select()
                        port = self._port
                    data = self._raw(port, method, timeout, params)
                except (urllib.error.URLError, ConnectionError, TimeoutError) as retry_error:
                    self._transport_error(method, retry_error)
            else:
                self._transport_error(method, e)
        if not data.get("ok") and (data.get("error") or {}).get("code") == "WRONG_PLAYER":
            # another account's game now sits on that port (ours closed, a new window took it); it refused, so
            # nothing ran there: find our game and send it there instead
            with self._lock:
                self._port = None
                self._select()
                port = self._port
            try:
                data = self._raw(port, method, timeout, params)
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                self._transport_error(method, e)
        if not data.get("ok"):
            err = data.get("error", {})
            if err.get("code") == "ACTION_UNCONFIRMED" and method in REPLAY_SAFE:
                raise BridgeError("TIMEOUT", err.get("message", "read timed out"))
            if err.get("code") in ("TIMEOUT", "ACTION_UNCONFIRMED") and method not in REPLAY_SAFE:
                raise BridgeError("ACTION_UNCONFIRMED", f"{method}: {err.get('message', '')}; "
                                  "check its outcome before resuming")
            raise BridgeError(err.get("code", "UNKNOWN"), err.get("message", ""))
        return data.get("result")
