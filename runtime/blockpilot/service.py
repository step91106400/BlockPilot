"""The agent-facing tool surface. Every public function here becomes an MCP tool and a CLI/REST command.

Design rules (so small models stay on track over long tasks):
- few, coarse tools; long work runs as a background job you wait on with wait_job
- every result is small JSON; failures are {"ok": false, "error": CODE, "message", "hint"}
- get_briefing() rebuilds full context after a context reset
"""
import functools
import time
from contextlib import nullcontext
from pathlib import Path

from . import dismantle, skills, storage
from .bridge import Bridge, BridgeError
from .jobs import JobManager, SkillError
from .settings import Settings, load
from .store import Store
from .watchdog import Watchdog

HINTS = {
    "ACTION_UNCONFIRMED": "A response was lost after an action may have executed. Inspect the inventory, cursor, "
                          "container and affected blocks before resuming; do not repeat the raw action blindly.",
    "CONTROL_LEASE_EXPIRED": "The mod stopped printing and movement after losing the runtime lease. "
                             "Inspect the player, then resume the job to re-arm control.",
    "CONTROL_NOT_ARMED": "The bridge did not confirm the job's control lease. Check/update the bridge before resuming.",
    "SHULKER_RECOVERY": "A shulker operation was interrupted. Inspect its saved location and identity; "
                        "do not move or break an unidentified box. Resume after reconciling it.",
    "BRIDGE_UPGRADE_REQUIRED": "This runtime needs the new bridge's collision/fluid data. "
                               "Build and install the matching mod, restart the game, then resume.",
    "GAME_NOT_RUNNING": "Ask the user to start Minecraft with the BlockPilot Bridge mod and log in with the account "
                        "this runtime drives (see the message for the games found). Never use another account's game.",
    "AMBIGUOUS_GAME": "Several games are running and this runtime has no account set; ask the user which to use.",
    "BRIDGE_NOT_CONFIGURED": "The bridge mod has never run; ask the user to install it and start the game once.",
    "NOT_IN_WORLD": "Ask the user to join the server/world.",
    "PAUSED": "The user pressed the in-game pause key to pause the agent. Wait and retry later; do not try to bypass it.",
    "NO_PLACEMENT": "Call list_placements, or place_schematic first.",
    "NOT_FOUND": "Call list_schematics to see valid file names.",
    "JOB_RUNNING": "Poll job_status, or control_job(action='pause'|'cancel') first.",
    "MISSING_MATERIALS": "Get the 'short' items into the inventory (they may be in shulkers), then control_job(action='resume').",
    "NO_SUCH_SCHEMATIC": "Pass the file path exactly as list_schematics returns it.",
    "NO_BUCKET": "Put empty buckets (or water buckets) in the inventory, then control_job(action='resume').",
    "NO_WATER_SOURCE": "Waterlogging needs an infinite water source (a 2x2 pool of water sources) within 10 blocks of "
                       "the build (the machine's own infinite water also counts once the water stage made it). Ask the "
                       "user to make one or to set water_source in the runtime "
                       "settings, then control_job(action='resume').",
    "CANNOT_FLY": "Flight needs the fly command; check read_chat for the server's reply.",
    "COMMAND_NOT_ALLOWED": "Only allowlisted commands can be run; ask the user to add it to blockpilot-settings.json.",
    "MOVE_FAILED": "Try a fly_to waypoint higher up (a job blocked by it: fly_to a few blocks above the build "
                   "near pos, then control_job(action='resume')), or ask the user for help.",
    "PICKUP_TIMEOUT": "Dropped items were left on the ground. Call items_nearby, fly_to right above them "
                      "(the pickup is automatic within about a block), check get_inventory, then "
                      "control_job(action='resume'). If you cannot reach them, tell the user where they are.",
    "MENU_NOT_OPENED": "Close any open screen with close_container and try again.",
    "NO_FOOD": "Put food (golden carrots preferred) into the inventory, then control_job(action='resume').",
    "INVENTORY_FULL": "Free some inventory slots (deposit items), then resume.",
    "NO_SHULKER_SPOT": "Fly somewhere with a solid surface nearby, then resume.",
    "SHULKER_PLACE_FAILED": "Do not retry from the same spot. fly_to a few blocks away over plain solid ground, "
                            "then retry once; if it fails again, stop and tell the user (check get_inventory "
                            "for any shulker box left in the inventory).",
    "SHULKER_LOST": "A shulker box (it may hold many of the user's items) is on the ground and the job already "
                    "searched for it. Do NOT resume or start other jobs: call items_nearby and tell the user "
                    "where it is right away (dropped items can despawn after about 5 minutes).",
    "WAREHOUSE_FULL": "That sub-warehouse is full; deposit elsewhere or ask the user.",
    "MENU_NAVIGATION": "The menu layout may have changed; check view_container and docs/server-ui.md.",
    "SAFETY": "An in-game safety reflex (evading or eating) has control; wait a few seconds and retry.",
    "TOO_LARGE": "Narrow the query with y_min/y_max.",
    "PRINTER_UNSAFE": "Ask the user to set the printer's 'blocks per tick' (placeBlocksPerTick) to the allowed range, "
                      "then control_job(action='resume'). Never change it yourself.",
    "NO_ALERT": "Call job_status or get_briefing to see open alerts and their ids.",
    "SEGMENT_INCOMPLETE": "Read data.result (samples, incomplete_layers); fix the cause if you can, then "
                          "control_job(action='resume') - finished segments are skipped.",
    "BOXES_NOT_RETURNED": "Some shulker boxes borrowed from the warehouse are still in the inventory (see "
                          "data.boxes and the 'borrowed_boxes' note); tell the user, or retry return_borrowed_boxes.",
}

_settings: Settings | None = None
_bridge: Bridge | None = None
_store: Store | None = None
_jobs: JobManager | None = None
_watchdog: Watchdog | None = None


def init(settings: Settings | None = None, watchdog: bool = True):
    global _settings, _bridge, _store, _jobs, _watchdog
    _settings = settings or load()
    skills.GAME_DIR = _settings.game_dir
    _bridge = Bridge(_settings)
    _store = Store(_settings.state_db)
    fly = _settings.fly_command
    storage.ENV = (_settings, _store)
    _jobs = JobManager(_store, _bridge, {
        "build": lambda ctx, **kw: skills.build(ctx, fly, **kw),
        "fly_to": lambda ctx, **kw: skills.fly_to(ctx, fly_command=fly, **kw),
        "restock": lambda ctx, **kw: storage.restock(ctx, **kw),
        "deposit": lambda ctx, **kw: storage.deposit(ctx, **kw),
        "warehouse_scan": lambda ctx, **kw: storage.scan_warehouse(ctx),
        "dismantle": lambda ctx, **kw: dismantle.dismantle(ctx, fly, **kw),
        "extend": lambda ctx, **kw: skills.extend(ctx, fly, **kw),
        "return_boxes": lambda ctx, **kw: storage.return_borrowed(ctx),
        "drain": lambda ctx, name=None, y_min=None, y_max=None: _drain(ctx, fly, name, y_min, y_max),
        "pack_warehouse": lambda ctx, subs=None: storage.pack_loose(ctx, subs),
        "store_boxes": lambda ctx: storage.store_boxes(ctx, None),
    }, _settings.job_mod_settings, before_skill=lambda ctx: storage.recover_pending_shulker(ctx))
    _watchdog = Watchdog(_settings, _store, _bridge, _jobs) if watchdog else None


def reload_skills() -> dict:
    """Load new skill code (pathing, storage, litematic, redstone, skills, fluids, dismantle) into the running daemon, so MCP
    clients stay connected; a restart drops every agent's MCP session. Changes to service/jobs/server still
    need one."""
    if (busy := _jobs.active_id()) is not None:
        return {"ok": False, "error": "JOB_RUNNING", "message": f"job {busy} is running; reload when it has stopped"}
    import importlib
    import py_compile
    from . import fluids, litematic, pathing, redstone
    # skills imports pathing (a reload of skills alone kept the old planner); fluids and dismantle import skills,
    # so they reload after it
    mods = (pathing, storage, litematic, redstone, skills, fluids, dismantle)
    for mod in mods:                                # all or nothing: a syntax error must not half-reload
        try:
            py_compile.compile(mod.__file__, doraise=True)
        except py_compile.PyCompileError as e:
            return {"ok": False, "error": "RELOAD_FAILED", "message": str(e)}
    reloaded = []
    for mod in mods:
        importlib.reload(mod)
        reloaded.append(mod.__name__)
    skills.GAME_DIR = _settings.game_dir
    storage.ENV = (_settings, _store)
    _store.log(None, f"skill code reloaded: {', '.join(reloaded)}")
    return {"ok": True, "reloaded": reloaded}


DIRECT_CONTROL_TOOLS = frozenset({
    "place_schematic", "remove_placement", "run_command", "open_server_menu", "click_container", "close_container",
})


def _tool(fn):
    """Uniform error handling for tool functions; every call is logged for later review."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.monotonic()
        try:
            with (_jobs.direct_control() if fn.__name__ in DIRECT_CONTROL_TOOLS else nullcontext()):
                out = fn(*args, **kwargs)
        except (BridgeError, SkillError) as e:
            out = {"ok": False, "error": e.code, "message": e.message, "hint": HINTS.get(e.code, "")}
            if isinstance(e, SkillError) and e.data:
                out["data"] = e.data
        try:
            ok = not (isinstance(out, dict) and out.get("ok") is False)
            _store.log_tool_call(fn.__name__, kwargs, out, ok, int((time.monotonic() - start) * 1000))
        except Exception:  # noqa: BLE001 - logging must never break a tool
            pass
        return out
    wrapper.is_tool = True
    return wrapper


DISCONNECT_HINT = ("The game lost its connection to the server. A plain network loss (连接中断, timed out, connection "
                   "reset) is not an anti-cheat action; a kick or ban names a reason. Either way answer related=True "
                   "(the job pauses) and tell the user. When the user says they are back on the server, resume the "
                   "same job with control_job(action='resume'); do not cancel it or rebuild it another way.")


def _alerts() -> list[dict]:
    if _watchdog is None:
        return []
    return [{k: a[k] for k in ("id", "kind", "state", "you_are", "lines", "activity")}
            | {"seconds_left": max(0, round(a["deadline"] - time.time())) if a.get("deadline") else None}
            | ({"hint": DISCONNECT_HINT} if a["kind"] == "disconnected" else {})
            for a in _watchdog.open_alerts()]


def _job_summary(job: dict | None) -> dict | None:
    if not job:
        return None
    p = job["progress"]
    out = {"job_id": job["id"], "kind": job["kind"], "state": job["state"], "message": job["message"],
           "updated_s_ago": round(time.time() - job["updated"])}
    for k in ("placement", "layer_index", "layers_total", "layer_y", "layer_todo", "incomplete_layers", "extend",
              "error", "result"):
        if k in p and p[k] not in (None, [], {}):
            out[k] = _short_segments(p[k]) if k in ("extend", "result") else p[k]
    if len(p.get("stages") or []) > 1 and p.get("stage"):
        out["stage"] = f"{p.get('stage_index', 0) + 1}/{len(p['stages'])}: {p['stage']['name']}"
    if job["state"] in ("running", "queued", "done"):
        out.pop("error", None)          # left over from before a resume
    elif (code := (out.get("error") or {}).get("code")) in HINTS:
        out["hint"] = HINTS[code]
    return out


def _short_segments(v):
    """Keep the total segment count and the most recent entries in the agent-facing summary."""
    if not isinstance(v, dict) or len(v.get("segments") or []) <= 5:
        return v
    segs = v["segments"]
    bad = [s for s in segs if not s.get("complete") or (s.get("verified") or {}).get("missing")]
    return {**v, "segments": segs[-3:], "segments_total": len(segs),
            "segments_complete": sum(1 for s in segs if s.get("complete")),
            "segments_with_problems": bad[:10]}


def _compact_status(st: dict) -> dict:
    keys = ("player_name", "in_world", "paused", "server", "dimension", "pos", "gamemode", "flying", "may_fly",
            "health", "food", "held", "screen_title", "target")
    out = {k: st[k] for k in keys if st.get(k) is not None}
    safety = st.get("safety") or {}
    if safety.get("active") or safety.get("no_food"):
        out["safety"] = {k: safety.get(k) for k in ("active", "reason", "no_food", "last_event")}
    return out


# ------------------------------------------------------------------ overview

@_tool
def get_briefing() -> dict:
    """START HERE (and after any context reset). Returns player status, the current/last job with progress,
    recent events, saved notes and a suggested next step."""
    out = {}
    try:
        out["player"] = _compact_status(_bridge.call("status"))
    except BridgeError as e:
        out["player"] = {"error": e.code, "message": e.message, "hint": HINTS.get(e.code, "")}
    if _settings.account:
        out["account"] = _settings.account      # this runtime only ever drives that player's game
    jobs = _store.recent_jobs(3)
    # the job the agent is working on: a blocked build stays "current" while helper jobs (fly_to,
    # deposit, warehouse_scan) run to fix it
    if (cur := _store.current_job_id()) is not None and (not jobs or jobs[0]["id"] != cur):
        jobs = [_store.get_job(cur)] + [j for j in jobs if j["id"] != cur]
    out["current_job"] = _job_summary(jobs[0]) if jobs else None
    if len(jobs) > 1 and jobs[1]["id"] > jobs[0]["id"]:
        out["latest_helper_job"] = {k: jobs[1][k] for k in ("id", "kind", "state", "message")}
    out["recent_events"] = [e["text"] for e in _store.events(limit=8)]
    out["notes"] = _store.notes()
    job = jobs[0] if jobs else None
    alerts = _alerts()
    if alerts:
        out["alerts"] = alerts
    if alerts:
        nxt = ("ANTI-CHEAT ALERT: read alerts[].lines, decide if it is about you, then call resolve_alert "
               "now (the job is held and will be paused for the user when seconds_left reaches 0).")
    elif out["player"].get("error"):
        nxt = out["player"]["hint"]
    elif job and job["state"] == "running":
        nxt = "A job is running: call wait_job (it blocks up to 60 s) until it ends."
    elif job and job["state"] == "blocked":
        nxt = f"Job {job['id']} is blocked ({job['message']}). Fix the cause, then control_job(action='resume')."
    elif job and job["state"] in ("interrupted", "paused"):
        nxt = f"Job {job['id']} is {job['state']}; control_job(action='resume') to continue it."
    else:
        nxt = "No active job. list_schematics -> place_schematic -> verify_build -> start_build."
    out["next_step"] = nxt
    return out


@_tool
def get_status() -> dict:
    """Current player state: position, flight, health, held item, open screen, looked-at block."""
    return _compact_status(_bridge.call("status"))


@_tool
def get_inventory() -> dict:
    """Inventory slots plus item totals ('totals' = loose items, 'in_shulkers' = inside shulker boxes)."""
    inv = _bridge.call("inventory")
    return {"totals": inv["totals"], "in_shulkers": inv["in_shulkers"], "empty_main_slots": inv["empty_main_slots"],
            "slots": [{"slot": s["slot"], "id": s["id"], "count": s["count"]} for s in inv["slots"]]}


@_tool
def items_nearby(radius: float = 16) -> dict:
    """Dropped items on the ground within `radius` blocks (at most 32): id, count and position of each. Walk or
    fly within about a block of one to pick it up (automatic)."""
    return _bridge.call("items_nearby", radius=max(1.0, min(float(radius), 32.0)))


@_tool
def read_chat(since: int = 0, limit: int = 30) -> dict:
    """Chat/system messages newer than sequence number `since` (use last_seq from the previous call)."""
    return _bridge.call("chat", since=since, limit=limit)


# ------------------------------------------------------------------ schematics

@_tool
def list_schematics(contains: str = "") -> dict:
    """Litematica .litematic files available to place. `contains` filters by substring (case-insensitive)."""
    r = _bridge.call("lit_schematics")
    files = [s["file"] for s in r["schematics"] if contains.lower() in s["file"].lower()]
    return {"count": len(files), "files": files[:100]}


@_tool
def analyze_schematic(file: str) -> dict:
    """Read a schematic file (path from list_schematics) and report what building it takes: size, block count,
    materials, and printer_cannot = what the printer will not do by itself (water / lava sources, waterlogged
    blocks, fire, portals, composter levels, items pre-filled in containers, entities such as minecarts).
    redstone lists the parts whose placement order matters (power sources, observers, extended pistons,
    levers that are on, repeater delays, subtract comparators). Works without the game running."""
    from . import litematic
    base = (Path(_settings.game_dir) / "schematics").resolve()
    path = (base / file).resolve()
    if base not in path.parents or path.suffix != ".litematic" or not path.is_file():
        raise SkillError("NO_SUCH_SCHEMATIC", f"{file} is not a .litematic file under the schematics folder")
    return {"file": file, **litematic.analyze(str(path))}


@_tool
def list_placements() -> list | dict:
    """Schematic placements currently loaded in Litematica, with origin, rotation and world bounding box."""
    return _bridge.call("lit_placements")


@_tool
def place_schematic(file: str, x: int, y: int, z: int, rotation: str = "none", name: str = "") -> dict:
    """Load a schematic (path from list_schematics) as a Litematica placement with its origin corner at x,y,z.
    rotation: none | cw90 | cw180 | ccw90. Replaces an existing placement with the same name.
    Check the returned min/max box is where you intend before building."""
    params = dict(file=file, x=x, y=y, z=z, rotation=rotation)
    if name:
        params["name"] = name
    return _bridge.call("lit_place", **params)


@_tool
def remove_placement(name: str) -> dict:
    """Remove a Litematica placement (does not touch the world)."""
    return _bridge.call("lit_remove", name=name)


@_tool
def verify_build(name: str = "", y_min: int | None = None, y_max: int | None = None) -> dict:
    """Compare a placement with the world. Returns counts (missing / wrong_state / wrong_block / extra / unloaded),
    needed_items for what is still missing, remaining blocks per y level, and a few sample positions.
    'unloaded' means those chunks are not loaded, so the counts are incomplete. A build or extend job verifies
    each placement itself while it is near (see its result), so there is no need to fly back to re-check.
    deferred counts what the printer cannot do and is left for later stages (fluid, waterlog, composter level);
    those do not make the build incomplete."""
    params = {"samples": 8, "defer": True, "exclude": list(skills.NO_ITEM_BLOCKS)}
    if storage.ENV:
        params["ignore_props"] = storage.ENV[0].volatile_props
    if name:
        params["name"] = name
    if y_min is not None:
        params["y_min"] = y_min
    if y_max is not None:
        params["y_max"] = y_max
    out = _bridge.call("lit_verify", timeout=60, **params)
    if out.get("unloaded"):
        out["hint"] = (f"{out['unloaded']} blocks are in chunks the client has not loaded (too far away), so this "
                       "check is incomplete. The job that built it verified it up close: use that job's result "
                       "(job_status(job_id)). Only fly near if the user asks for a fresh check.")
    return out


# ------------------------------------------------------------------ jobs

@_tool
def start_build(name: str = "", hover: float = 1.5, max_passes: int = 3, layers_per_pass: str = "auto",
                deposit: bool = True, stages: str = "auto", stage_power: bool | None = None,
                redstone_safety: bool = True) -> dict:
    """Start a background job that builds a placement with the Litematica printer while flying over it,
    verifying as it goes. Missing materials are fetched automatically from carried shulker boxes and the
    warehouse; it blocks only if they are nowhere to be found. When the build is complete, materials fetched
    beyond what was used are stored back automatically (see result.deposited); deposit=False keeps them in the
    inventory, for when another build that uses the same materials follows right away (store them afterwards
    with the deposit tool). For several copies of one schematic in a row use start_extend instead.
    layers_per_pass: 'auto' (default) prints builds at most 2 layers high (roads, floors, bridges) in a single
    pass along their length, taller builds one layer per pass; '1' or '2' forces it (2 is the reach limit).
    stages: 'auto' (default) builds machines in stages: water sources (placed as ice, so it needs ice),
    waterlogging and lava after each layer. Plain builds have one stage. 'off' prints everything in one go.
    stage_power: true also holds power sources (redstone blocks, torches...) back until the layer above stands,
    for machines where powering a part early would set it off (a piston pushing too soon); off by default
    (setting stage_power), since blocks resting on a power source then wait with it. job_status shows the stage.
    redstone_safety=False: fast printing, only when the user asks for it: observers are printed at once (the
    printer's safe-observer option off for the job), power sources are never held back, and the final pass and
    repairs place blocks without checking what their signal would set off. Breaking wrong blocks is still checked.
    Returns job_id; then call wait_job until it ends. If it becomes 'blocked' read error/hint, fix it, and resume."""
    if stages not in ("auto", "off"):
        raise SkillError("BAD_PARAMS", "stages must be 'auto' or 'off'")
    params = {"hover": hover, "max_passes": max_passes, "layers_per_pass": layers_per_pass, "deposit": bool(deposit),
              "stages": stages}
    if stage_power is not None:
        params["stage_power"] = bool(stage_power)
    if not redstone_safety:
        params["redstone_safety"] = False
    if name:
        params["name"] = name
    job_id = _jobs.start("build", params)
    return {"job_id": job_id, "state": "running", "next": "call wait_job until the job ends"}


@_tool
def start_extend(name: str, dx: int, dz: int = 0, dy: int = 0, segments: int = 1,
                 layers_per_pass: str = "auto", redstone_safety: bool = True) -> dict:
    """Continue a repeating structure (road, wall, rail line...) as ONE background job: places copies of the
    placement `name` shifted by (dx, dy, dz) blocks per segment (segment i at origin + i*offset, named
    '<name>+i') and builds them one after another. For a 101-long road whose segments share an end block,
    the offset along it is 100. Between segments, leftover materials and shulker boxes fetched from the
    warehouse stay in the inventory (fewer warehouse trips); when the last segment is done they are stored
    back. Use this instead of placing and building segments one by one. Call wait_job until it ends;
    resume a blocked job with control_job(action='resume') - finished segments are skipped.
    redstone_safety=False: fast printing as in start_build, only when the user asks for it."""
    params = {"name": name, "dx": dx, "dy": dy, "dz": dz, "segments": segments, "layers_per_pass": layers_per_pass}
    if not redstone_safety:
        params["redstone_safety"] = False
    job_id = _jobs.start("extend", params)
    return {"job_id": job_id, "state": "running", "next": "call wait_job until the job ends"}


@_tool
def return_borrowed_boxes() -> dict:
    """Put shulker boxes that a long task borrowed from the warehouse (listed in the 'borrowed_boxes' note)
    back into their warehouse slots. Only needed if such a task was cancelled or failed; waits up to 3 minutes."""
    return _start_and_wait("return_boxes", {}, 180)


@_tool
def start_dismantle(name: str = "", store: bool = False, stand: bool = True) -> dict:
    """Start a background job that removes a placement's blocks from the world, top layer first, and picks
    up the drops. Only blocks that match the schematic are broken; anything else is skipped and reported.
    store=True puts the gained items into the warehouse afterwards. stand=False mines airborne (5x slower;
    only for comparison or when standing is impossible). Poll job_status."""
    params = {"store": store, "stand": stand}
    if name:
        params["name"] = name
    job_id = _jobs.start("dismantle", params)
    return {"job_id": job_id, "state": "running", "next": "call wait_job until the job ends"}


def _drain(ctx, fly: str, name, y_min, y_max) -> dict:
    from . import fluids
    pl = skills._find_placement(ctx, name)
    lo = pl["min"][1] if y_min is None else y_min
    hi = pl["max"][1] if y_max is None else y_max
    left = fluids.drain(ctx, pl, list(range(lo, hi + 1)), fly)
    return {"placement": pl["name"], "layers": [lo, hi], "left": left[:20], "left_count": len(left)}


@_tool
def drain_water(name: str = "", y_min: int | None = None, y_max: int | None = None) -> dict:
    """Start a background job that scoops the water sources and waterlogged blocks out of a placement's layers
    (y_min..y_max, default all) with buckets, in an order in which none refills, and pours it into a pool
    outside. Each one must be reachable from above. Use before taking a machine with water apart, or to stop
    water that runs where it should not. Then wait_job."""
    params = {"y_min": y_min, "y_max": y_max}
    if name:
        params["name"] = name
    job_id = _jobs.start("drain", params)
    return {"job_id": job_id, "state": "running", "next": "call wait_job until the job ends"}


@_tool
def pack_warehouse(subs: list[int] | None = None) -> dict:
    """Start a background job that tidies the warehouse: loose stacks of each sub-warehouse (default all but the
    empty-box one) go into empty shulker boxes from the empty-box sub-warehouse, and each filled box back where
    its stacks were. Needs open ground to place the boxes on. Then wait_job."""
    job_id = _jobs.start("pack_warehouse", {"subs": subs})
    return {"job_id": job_id, "state": "running", "next": "call wait_job until the job ends"}


@_tool
def store_boxes() -> dict:
    """Start a background job that puts every shulker box in the inventory into the warehouse: one holding
    something next to boxes of the same item if there are any, else into the first sub-warehouse with room; an
    empty one into the empty-box sub-warehouse. Then wait_job."""
    job_id = _jobs.start("store_boxes", {})
    return {"job_id": job_id, "state": "running", "next": "call wait_job until the job ends"}


@_tool
def fly_to(x: float, y: float, z: float) -> dict:
    """Fly to a position (enables flight with the server fly command if needed). Waits up to 2 minutes."""
    job_id = _jobs.start("fly_to", {"x": x, "y": y, "z": z})
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        job = _store.get_job(job_id)
        if job["state"] not in ("queued", "running"):
            return _job_summary(job)
        time.sleep(0.5)
    return {"job_id": job_id, "state": "running", "next": "still flying; call wait_job"}


def _start_and_wait(kind: str, params: dict, wait_s: float) -> dict:
    job_id = _jobs.start(kind, params)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        job = _store.get_job(job_id)
        if job["state"] not in ("queued", "running"):
            return _job_summary(job)
        time.sleep(0.5)
    return {"job_id": job_id, "state": "running", "next": "call wait_job"}


@_tool
def restock(items: dict) -> dict:
    """Get items into the inventory as loose stacks, e.g. {"minecraft:white_concrete": 128}. start_build already
    does this by itself when materials run short, so you rarely need it before building. Takes them from
    shulker boxes you carry, then from the warehouse (loose stacks, then shulkers, which are opened nearby,
    emptied as needed, picked up and put back). Runs as a job; waits up to 3 minutes for it."""
    return _start_and_wait("restock", {"items": items}, 180)


@_tool
def deposit(items: dict) -> dict:
    """Store loose items, e.g. {"minecraft:white_concrete": "all"} or {"minecraft:stone": 64}. Goes back into a
    shulker that already holds that item (carried first, then warehouse), otherwise into free warehouse slots."""
    return _start_and_wait("deposit", {"items": items}, 180)


@_tool
def warehouse_scan() -> dict:
    """Re-read all sub-warehouses into the local index (run after the user changes the warehouse by hand)."""
    return _start_and_wait("warehouse_scan", {}, 120)


@_tool
def warehouse_find(item: str) -> dict:
    """Where an item is in the warehouse according to the index (loose or inside which shulker)."""
    rows = storage.find_in_warehouse(item)
    subs = _store.warehouse_subs()
    age = round(time.time() - min(s["scanned"] for s in subs.values())) if subs else None
    return {"item": item, "total": sum(r["count"] for r in rows), "locations": rows, "index_age_s": age,
            "hint": "" if subs else "index is empty: run warehouse_scan"}


@_tool
def job_status(job_id: int | None = None) -> dict:
    """Progress of a job (default: the most recent). States: running, paused, blocked, interrupted, done,
    failed, cancelled. Includes recent events for that job."""
    job = _store.get_job(job_id if job_id is not None else _store.current_job_id())
    if job is None:
        return {"ok": False, "error": "NO_JOB", "message": "no jobs yet", "hint": "start_build to create one"}
    out = _job_summary(job)
    out["events"] = [e["text"] for e in _store.events(job["id"], limit=6)]
    if alerts := _alerts():
        out["alerts"] = alerts
        out["next"] = "ANTI-CHEAT ALERT open: decide and call resolve_alert before seconds_left reaches 0"
    elif job["state"] in ("running", "queued"):
        out["next"] = f"still running: call wait_job(job_id={job['id']}) to wait for it (do not poll job_status)"
    return out


@_tool
def wait_job(job_id: int | None = None, max_wait_s: int = 60) -> dict:
    """Wait for a job without polling: returns as soon as it stops running (done, blocked, failed, paused,
    cancelled), when an anti-cheat alert opens, or after max_wait_s seconds (at most 120), with the same
    information as job_status. While a job runs, call this again and again instead of job_status."""
    job = _store.get_job(job_id if job_id is not None else _store.current_job_id())
    if job is None:
        return {"ok": False, "error": "NO_JOB", "message": "no jobs yet", "hint": "start_build to create one"}
    start = time.monotonic()
    deadline = start + max(1, min(int(max_wait_s), 120))
    while time.monotonic() < deadline:
        job = _store.get_job(job["id"])
        if job["state"] not in ("running", "queued") or _alerts():
            break
        time.sleep(1.0)
    out = job_status.__wrapped__(job["id"])
    out["waited_s"] = round(time.monotonic() - start)
    if out.get("state") in ("running", "queued") and "alerts" not in out:
        out["next"] = "still running: call wait_job again"
    return out


@_tool
def control_job(action: str, job_id: int | None = None) -> dict:
    """Pause, resume or cancel a job (default: the active or most recent one). Resuming a blocked or
    interrupted build continues where it stopped (finished layers are skipped)."""
    out = _job_summary(_jobs.control(action, job_id or _store.current_job_id()))
    if action == "resume":
        # read before the job thread has run: the state and error are still the ones it stopped with
        out.pop("error", None)
        out.pop("hint", None)
        out["next"] = f"resumed: call wait_job(job_id={out['job_id']})"
    return out


@_tool
def resolve_alert(alert_id: int, related: bool, reason: str = "") -> dict:
    """Answer an anti-cheat alert (shown in job_status / get_briefing under 'alerts').
    The watchdog holds the running job when a chat line mentions cheating or anti-cheat, because servers also
    broadcast such words for other players, ads and jokes. Read the alert's lines and decide:
    related=True if it is about YOU: a system/anti-cheat message without another player's name, a line naming
    you_are, a warning sent only to you, or a kick. The job is then paused; tell the user what happened and
    do not resume it yourself.
    related=False if it is clearly about someone else (another player's name, a public chat message, an ad):
    the job continues. Give a short reason either way.
    Not sure? Answer related=True: the job pauses and the user decides, which is cheap; missing a real warning
    is not."""
    if _watchdog is None:
        raise SkillError("NO_ALERT", "the watchdog is not running")
    try:
        a = _watchdog.resolve(alert_id, related, reason)
    except KeyError:
        raise SkillError("NO_ALERT", f"no alert {alert_id}")
    return {"alert_id": a["id"], "state": a["state"],
            "next": ("job paused: report the alert to the user and wait for them" if related
                     else "job continues: call wait_job")}


# ------------------------------------------------------------------ misc control

@_tool
def run_command(command: str) -> dict:
    """Run an allowlisted server command (without the leading slash), e.g. 'fly' or 'home home'.
    Read the server's reply with read_chat."""
    cmd = command.strip().lstrip("/")
    if not any(cmd == p or cmd.startswith(p + " ") for p in _settings.command_allowlist):
        raise SkillError("COMMAND_NOT_ALLOWED", f"'{cmd}' is not in {_settings.command_allowlist}")
    before = _bridge.call("chat", since=10**12, limit=0)["last_seq"]
    _bridge.call("send_command", command=cmd)
    time.sleep(1.0)
    return {"sent": "/" + cmd, "replies": [l["text"] for l in _bridge.call("chat", since=before, limit=10)["lines"]
                                           if l["kind"] != "sent"]}


@_tool
def remember(key: str, text: str = "") -> dict:
    """Save a short note under `key` that appears in get_briefing after a context reset (e.g. where materials
    are stored, what is left to build). Always pass the note in `text`: calling it with empty text DELETES
    the note with that key."""
    _store.set_note(key, text or None)
    return {"notes": _store.notes()}


@_tool
def open_server_menu() -> dict:
    """Open the server's main menu (via the menu command, falling back to Shift+F). Then use view_container."""
    if _settings.menu_command:
        _bridge.call("send_command", command=_settings.menu_command)
        if title := _wait_container_stable(3.0):
            return {"open": True, "title": title, "via": "/" + _settings.menu_command}
    _bridge.call("open_server_menu")
    if title := _wait_container_stable(4.0):
        return {"open": True, "title": title, "via": "shift+F"}
    raise SkillError("MENU_NOT_OPENED", "no menu appeared; check read_chat")


def _wait_container_stable(timeout: float) -> str | None:
    """Menu plugins often close and reopen the screen right away; wait for the same title on two polls in a row."""
    deadline, last = time.monotonic() + timeout, None
    while time.monotonic() < deadline:
        c = _bridge.call("container")
        title = c.get("title") if c.get("open") else None
        if title and title == last:
            return title
        last = title
        time.sleep(0.25)
    return None


@_tool
def view_container() -> dict:
    """The open chest-like screen: title, items per slot (with names/lore) and container item totals.
    Slots with player_inv=true are the player's own inventory."""
    return _bridge.call("container")


@_tool
def click_container(slot: int, mode: str = "PICKUP", button: int = 0) -> dict:
    """Click a slot in the open container. mode: PICKUP (normal click; button 0=left 1=right),
    QUICK_MOVE (shift-click), SWAP (button = hotbar 0-8), THROW, PICKUP_ALL. Use for menu buttons and
    moving items; check the result with view_container."""
    _bridge.call("container_click", slot=slot, mode=mode, button=button)
    time.sleep(0.3)
    c = _bridge.call("container")
    return {"open": c.get("open"), "title": c.get("title"), "carried": c.get("carried")}


@_tool
def close_container() -> dict:
    """Close the open container screen."""
    return _bridge.call("container_close")


TOOLS = {name: fn for name, fn in dict(globals()).items() if getattr(fn, "is_tool", False)}
