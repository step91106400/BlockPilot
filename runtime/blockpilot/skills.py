"""Deterministic skills. The LLM only chooses which skill to run; these do the tick-level work via the bridge."""
import hashlib
import json
import math
import time
from contextlib import contextmanager
from pathlib import Path

from . import pathing
from . import storage   # circular with storage -> skills; only attributes are used at call time
from .bridge import BridgeError
from .jobs import JobCtx, SkillError

PLAYER_REACH = 4.5   # survival block interaction range
EYE_HEIGHT = 1.62
# Hover 1.5 above the layer with 0.4 tolerance: the feet must never dip into the layer being printed, or the
# printer refuses to place anything.
HOVER = 1.5
HOVER_TOL = 0.4
TALL_BLOCKS = ("fence", "_wall")    # fences, fence gates (closed) and walls collide 1.5 blocks high
TALL_HOVER, TALL_HOVER_TOL = 1.75, 0.2    # feet at least 1.55 above the top layer
# Print while moving: the printer places at most 1 block/tick, and with cooldowns and RTT adaptation
# about 8/s in practice; flight speed is set so the blocks passing through range match that rate.
SWEEP = True
PLACE_RATE = 8.0
SWEEP_MIN_SPEED = 1.5
SWEEP_MAX_SPEED = 5.0      # Maximum printing speed for a populated cell, in blocks per second.
SWEEP_ICE_MIN_SPEED = 0.5
SWEEP_START_MAX = 15.0   # longest hover at the first point before setting off
GHOST_RECOUNTS = 4       # seconds of inventory recounting before a placed/consumed gap counts as ghosts


# ------------------------------------------------------------------ readiness

def wait_until_playable(ctx: JobCtx):
    """Wait while the pause menu is open: in singleplayer it freezes the world, so verify results would be stale."""
    waited = False
    while True:
        st = ctx.call("status")
        if st.get("screen") != "PauseScreen":
            if waited:
                ctx.end_wait()
            return
        ctx.wait_message("waiting: the game menu (Esc) is open; close it to continue")
        waited = True
        ctx.sleep(2)


# ------------------------------------------------------------------ movement

def ensure_flying(ctx: JobCtx, fly_command: str):
    wait_until_playable(ctx)
    st = ctx.call("status")
    if not st.get("in_world"):
        raise SkillError("NOT_IN_WORLD", "player is not in a world", blocked=True)
    if st["flying"]:
        return
    if not st["may_fly"]:
        ctx.call("send_command", command=fly_command)
        ctx.sleep(1.5)
        st = ctx.call("status")
        if not st["may_fly"]:
            raise SkillError("CANNOT_FLY", f"'/{fly_command}' did not enable flight; check chat with read_chat",
                             blocked=True)
    ctx.call("set_flying", flying=True)


def _run_goto(ctx: JobCtx, x, y, z, tol, mode="auto") -> tuple[bool, str]:
    """One goto attempt. Returns (arrived, failure message). Survives agent pauses by restarting the move."""
    while True:
        task = ctx.call("goto", x=x, y=y, z=z, tolerance=tol, fly=True, mode=mode)
        task_id = task.get("id")
        while True:
            ctx.sleep(0.25)
            t = ctx.call("task")
            if t.get("id") != task_id or t["state"] == "cancelled":
                ctx.checkpoint()          # blocks while paused, raises if the job was cancelled
                break                     # move was interrupted (pause / user) -> restart it
            if t["state"] == "done":
                return True, ""
            if t["state"] == "failed":
                return False, t.get("message", "")


PATH_TURN = 30          # a planned path stops at waypoints where it turns more than this (degrees), and flies
PATH_PASS_TOL = 0.25    # through the others within this Stops on the way must be closer than the 0.2 a node leaves beside the body
PATH_STOP_TOL = 0.15
SNAPSHOTS = Path(__file__).resolve().parent.parent / "snapshots"   # failed planned flights, for offline replay


def _planner_on() -> bool:
    return getattr(storage.ENV[0], "path_planner", True) if storage.ENV else True


def fly_path(ctx: JobCtx, goal, fly_command: str, tol: float, top=None, inside=None) -> bool:
    """Fly to goal (feet position) along a path planned on a voxel snapshot of the way (pathing.py). False when
    the planner is switched off, the trip is too long to plan, there is no way through or the flight fails: the
    caller then goes its old way. `top`: plan up to this height (the build's top); `inside`: the build's box
    ((x1, y1, z1), (x2, y2, z2)), dearer to fly through."""
    return fly_path_any(ctx, [goal], fly_command, tol, top, inside) is not None


def fly_path_any(ctx: JobCtx, goals, fly_command: str, tol: float, top=None, inside=None, extra=None) -> int | None:
    """Like fly_path, to whichever of the goals (spots that each do the job) is quickest to reach: the index of
    the one flown to, or None (planner off, too far, no way to any, the flight failed)."""
    if not _planner_on() or not goals:
        return None
    ensure_flying(ctx, fly_command)
    goals = [tuple(g) for g in goals]
    while True:
        here = tuple(ctx.call("status")["pos"])
        near = min(range(len(goals)), key=lambda k: math.dist(here, goals[k]))
        if math.dist(here, goals[near]) < 0.5:
            return near if _run_goto(ctx, *goals[near], tol, "strafe")[0] else None
        box = pathing.region(here, goals[0], top, *goals[1:])
        if box is None:
            return None
        try:
            reply = ctx.call("voxels", **box)
        except BridgeError as e:
            ctx.log(f"path planner unavailable ({e.code}: {e.message})")
            return None
        vox = pathing.Voxels(reply)
        r = pathing.plan_any(vox, here, goals, inside=inside, log=ctx.log, extra=extra)
        if r is None:
            return None
        k, pts = r
        goal = goals[k]
        ctx.log(f"planned path to {goal[0]:.1f},{goal[1]:.1f},{goal[2]:.1f}: {len(pts)} waypoints, "
                f"{pathing.length(here, pts):.0f} m")
        result, msg = _fly_waypoints(ctx, here, pts, pathing.arrival_tol(vox, goal, tol))
        if result == "done":
            return k
        if result == "failed":
            _save_snapshot(ctx, reply, here, goal, pts, msg)
            ctx.log(f"planned path failed ({msg})")
            return None
        ctx.checkpoint()        # interrupted (pause / user): plan again from wherever we are now


def _fly_waypoints(ctx: JobCtx, here, pts, tol) -> tuple[str, str]:
    """Fly the waypoints, stopping at sharp turns (the flight coasts on past a waypoint it only passes, which
    would cut the corner) and passing through the rest. Returns ("done" | "failed" | "interrupted", message)."""
    legs, leg, prev = [], [], here
    for k, p in enumerate(pts):
        leg.append(p)
        if k + 1 == len(pts) or pathing.turn(prev, p, pts[k + 1]) > PATH_TURN:
            legs.append(leg)
            leg = []
        prev = p
    for n, leg in enumerate(legs):
        last = n + 1 == len(legs)
        task = ctx.call("path", points=[list(p) for p in leg], tolerance=tol if last else PATH_STOP_TOL,
                        pass_tolerance=PATH_PASS_TOL)
        while True:
            ctx.sleep(0.25)
            t = ctx.call("task")
            if t.get("id") != task.get("id") or t["state"] == "cancelled":
                return "interrupted", ""
            if t["state"] == "done":
                break
            if t["state"] == "failed":
                return "failed", t.get("message", "")
    return "done", ""


def _save_snapshot(ctx: JobCtx, reply, start, goal, pts, msg):
    """Keep what the planner saw when its path failed, to replay offline (see docs/pathing-engine-study.md)."""
    try:
        SNAPSHOTS.mkdir(exist_ok=True)
        f = SNAPSHOTS / f"job{ctx.id}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        f.write_text(json.dumps({"voxels": reply, "start": start, "goal": list(goal), "points": pts,
                                 "message": msg}), encoding="utf-8")
        ctx.log(f"saved the failed path's snapshot to {f.name}")
    except OSError as e:
        ctx.log(f"could not save the path snapshot: {e}")


PATH_CHECK = 6.0     # flights at least this long have their straight line checked first
PATH_STEP = 2.0      # length of each piece of the line checked with one query
PATH_RAISES = 8      # times the way across is raised over what blocks it before trying anyway


def _blocked_top(ctx: JobCtx, a, b) -> int | None:
    """Highest block in the way of the body flying straight from a to b (feet positions), or None if the line is
    clear. Checked piece by piece, so a diagonal flight is not judged by one big box around it."""
    from . import dismantle
    n = max(1, math.ceil(math.dist(a, b) / PATH_STEP))
    top = None
    for i in range(n):
        p = [a[k] + (b[k] - a[k]) * i / n for k in range(3)]
        q = [a[k] + (b[k] - a[k]) * (i + 1) / n for k in range(3)]
        box = dict(x1=math.floor(min(p[0], q[0]) - 0.3), y1=math.floor(min(p[1], q[1])),
                   z1=math.floor(min(p[2], q[2]) - 0.3), x2=math.floor(max(p[0], q[0]) + 0.3),
                   y2=math.floor(max(p[1], q[1]) + 1.8), z2=math.floor(max(p[2], q[2]) + 0.3))
        r = ctx.call("blocks", **box)
        if _build_region(ctx) and "?unloaded" in r["palette"]:
            _region_unloaded(ctx, "flight is obstructed by an unloaded chunk")
        nx, nz = box["x2"] - box["x1"] + 1, box["z2"] - box["z1"] + 1
        for j, d in enumerate(r["data"]):
            if not dismantle._passes(r["palette"][d]):
                y = box["y1"] + j // (nx * nz)
                top = y if top is None else max(top, y)
    return top


# what the bridge's safety reflex eats (Safety.java FOODS and EMERGENCY_FOODS)
FOODS = ("golden_carrot", "cooked_beef", "cooked_porkchop", "cooked_mutton", "cooked_salmon", "baked_potato", "bread",
         "cooked_chicken", "cooked_cod", "carrot", "apple", "golden_apple", "enchanted_golden_apple")


def _has_food(ctx: JobCtx) -> bool:
    """Food the safety reflex would eat is in the inventory. Its no_food flag is only updated while a job
    holds it armed, so it can still say so after food was put in."""
    totals = ctx.call("inventory")["totals"]
    return any(totals.get("minecraft:" + f) for f in FOODS)


def _danger_on_way(ctx: JobCtx, a, b) -> bool:
    """Fire or lava within reach of the body on the straight way from a to b (a voxel snapshot of it; False with
    the planner off or the way too long to snapshot)."""
    if not _planner_on():
        return False
    box = pathing.region(a, b)
    if box is None:
        return False
    try:
        vox = pathing.Voxels(ctx.call("voxels", **box))
    except BridgeError:
        return False
    return vox.segment_danger(a, b)


def fly_to(ctx: JobCtx, x: float, y: float, z: float, fly_command: str, tol: float = 0.8, mode: str = "auto"):
    """Fly to the requested point using the selected movement mode and the configured path planner or
    fallback route."""
    ensure_flying(ctx, fly_command)
    here = ctx.call("status")["pos"]
    if _danger_on_way(ctx, here, (x, y, z)):
        # fire or lava beside the straight way or the spot: only along a planned way that keeps
        # clear of it, else not at all
        if fly_path(ctx, (x, y, z), fly_command, tol):
            return
        # Check vertical and horizontal legs separately so obstacles below the flight path do not
        # block higher routes.
        hi = ctx.progress.get("max")
        high = max(here[1], y, (hi[1] + 2.5) if hi else -1e9) + 1
        legs = [(here[0], high, here[2]), (x, high, z), (x, y, z)]
        if not any(_danger_on_way(ctx, a, b) for a, b in zip([tuple(here)] + legs[:-1], legs)):
            ctx.log(f"no planned way to {x:.1f},{y:.1f},{z:.1f}; going over the top at y={high:.1f}, clear of "
                    "the danger below")
            for leg in legs:
                ok, msg = _run_goto(ctx, *leg, tol if leg == legs[-1] else 0.8, mode)
                if not ok:
                    raise SkillError("MOVE_FAILED", f"could not reach {x:.1f},{y:.1f},{z:.1f}: {msg}")
            return
        raise SkillError("DANGER", f"{x:.1f},{y:.1f},{z:.1f} cannot be reached without passing next to fire or "
                         "lava", {"pos": [x, y, z]}, blocked=True)
    if math.dist(here, (x, y, z)) >= PATH_CHECK and (top := _blocked_top(ctx, here, (x, y, z))) is not None:
        if fly_path(ctx, (x, y, z), fly_command, tol):
            return
        high = max(top + 1.2, here[1], y)
        for _ in range(PATH_RAISES):     # the way across up there can be blocked too (a taller wall)
            top = _blocked_top(ctx, (here[0], high, here[2]), (x, high, z))
            if top is None:
                break
            high = top + 1.2
        ctx.log(f"blocks in the straight way; going over them at y={high:.1f}")
        for wx, wy, wz in ((here[0], high, here[2]), (x, high, z), (x, y, z)):
            ok, msg = _run_goto(ctx, wx, wy, wz, tol if (wx, wy, wz) == (x, y, z) else 0.8, mode)
            if not ok:
                break
        else:
            return
    ok, msg = _run_goto(ctx, x, y, z, tol, mode)
    if ok:
        return
    ctx.log(f"direct flight failed ({msg})")
    if fly_path(ctx, (x, y, z), fly_command, tol):
        return
    # Fallback: climb, cross at altitude, descend.
    st = ctx.call("status")
    px, py, pz = st["pos"]
    high = max(py, y) + 8
    ctx.log(f"direct path failed ({msg}); retrying via y={high:.0f}")
    for wx, wy, wz in ((px, high, pz), (x, high, z), (x, y, z)):
        ok, msg = _run_goto(ctx, wx, wy, wz, tol, mode)
        if not ok:
            raise SkillError("MOVE_FAILED", f"could not reach {x:.1f},{y:.1f},{z:.1f}: {msg}")


# ------------------------------------------------------------------ building

def _serpentine(min_x, max_x, min_z, max_z, step, along=None):
    """Evenly spaced hover points (world coordinates) covering the block range, boustrophedon order.
    With `along`, rows run along the longer side, `step` apart, with points `along` apart in each row."""
    def axis(lo, hi, s):
        extent = hi + 1 - lo
        n = max(1, math.ceil(extent / s))
        return [lo + extent * (i + 0.5) / n for i in range(n)]

    pts = []
    if along is not None and max_z - min_z > max_x - min_x:      # rows along z
        zs = axis(min_z, max_z, along)
        for i, x in enumerate(axis(min_x, max_x, step)):
            for z in (zs if i % 2 == 0 else reversed(zs)):
                pts.append((x, z))
    else:                                                        # rows along x
        xs = axis(min_x, max_x, along or step)
        for i, z in enumerate(axis(min_z, max_z, step)):
            for x in (xs if i % 2 == 0 else reversed(xs)):
                pts.append((x, z))
    return pts


def _todo(v: dict) -> int:
    return v["missing"] + v["wrong_state"] + v["wrong_block"]


def _dead_coral(item: str) -> bool:
    return "dead_" in item and "coral" in item


def _live_coral(needed: dict) -> dict:
    """Dead coral is placed live (printReplaceCoral) and dies out of water: fetch live coral for it."""
    out = {}
    for k, n in needed.items():
        key = k.replace("dead_", "") if _dead_coral(k) else k
        out[key] = out.get(key, 0) + n
    return out


def _creative(ctx: JobCtx) -> bool:
    return ctx.call("status").get("gamemode") == "creative"


def _shortfall(ctx: JobCtx, needed: dict) -> tuple[dict, dict]:
    if _creative(ctx):
        return {}, {}               # the printer picks any block in creative: nothing to fetch
    inv = ctx.call("inventory")
    have, shulk = inv["totals"], inv["in_shulkers"]
    short = {k: n - have.get(k, 0) for k, n in needed.items() if n > have.get(k, 0)}
    for k in [k for k in short if _dead_coral(k)]:      # live coral on hand stands in for dead
        spare = have.get(k.replace("dead_", ""), 0) - needed.get(k.replace("dead_", ""), 0)
        short[k] -= max(0, min(short[k], spare))
        if short[k] <= 0:
            del short[k]
    in_shulkers = {k: shulk[k] for k in short if k in shulk}
    return short, in_shulkers


def _find_placement(ctx: JobCtx, name: str | None) -> dict:
    placements = ctx.call("lit_placements")
    for p in placements:
        if (name is None and p.get("selected")) or p["name"] == name:
            if "min" not in p:
                raise SkillError("EMPTY_PLACEMENT", f"placement {p['name']} has no enabled regions")
            return p
    raise SkillError("NO_PLACEMENT", f"no placement {'selected' if name is None else repr(name)}; use place_schematic")


def _check_printer_rate(ctx: JobCtx) -> int:
    """Check that the configured placement budget is within the accepted range for this server."""
    lo, hi = storage.ENV[0].printer_blocks_per_tick if storage.ENV else (1, 4)
    try:
        bpt = int(ctx.call("printer_config", names=["placeBlocksPerTick"])["placeBlocksPerTick"])
    except (KeyError, ValueError, TypeError):
        raise SkillError("PRINTER_UNSAFE", "could not read the printer's placeBlocksPerTick", blocked=True)
    if not lo <= bpt <= hi:
        raise SkillError("PRINTER_UNSAFE", f"printer placeBlocksPerTick is {bpt}; allowed {lo}-{hi} "
                         "(0 = unlimited triggers anti-cheat)", {"placeBlocksPerTick": bpt, "allowed": [lo, hi]},
                         blocked=True)
    return bpt


def _reach_radius(ctx: JobCtx) -> float:
    try:
        work_range = float(ctx.call("printer_config", names=["workRange"])["workRange"])
    except (BridgeError, KeyError, ValueError, TypeError):
        work_range = 5.0
    return min(work_range, PLAYER_REACH)


def _band_horiz(radius: float, hover: float, layers: int) -> float:
    """Horizontal reach at the bottom layer of a band of `layers`, hovering above its top layer (0 = none)."""
    dy = hover + EYE_HEIGHT - 0.5 + (layers - 1)
    return math.sqrt(radius * radius - dy * dy) if dy < radius else 0.0


SWEEP_CHORD = 4.0      # metres of the sweep every block stays in reach for
SWEEP_DRIFT = 0.5      # how far off a row the sweep may run (it passes points within 1 m, mostly much closer)


def _printer_geometry(radius: float, hover: float, layers: int, spacing: int | None) -> tuple[int, int | None]:
    """(row spacing, point spacing along a row) so every block of the band is within reach of some point.
    Block centres sit half a block inside the range, hence the +1."""
    if spacing:
        return spacing, None
    horiz = max(_band_horiz(radius, hover, layers), 1.0)
    # Allow for waypoint drift and keep blocks between sweep rows within reach long enough to print.
    top = max(_band_horiz(radius, hover, 1), 1.0)
    side = math.sqrt(max(top * top - (SWEEP_CHORD / 2) ** 2, 0.0)) - SWEEP_DRIFT
    across = max(2, min(math.floor(2 * horiz * 0.9), math.floor(2 * side)) + 1)
    half = (across - 1) / 2
    along = max(2, math.floor(2 * math.sqrt(max(horiz * horiz - half * half, 0.25))) + 1)
    return across, along


def _layers_per_pass(ctx: JobCtx, requested, height: int, radius: float, hover: float) -> int:
    """'auto': print a build that is at most 2 layers high in one pass along its length (needs the printer's
    air placement, since lower blocks may end up under upper ones); taller builds go layer by layer."""
    max_k = 1
    while max_k < 4 and _band_horiz(radius, hover, max_k + 1) >= 2.0:
        max_k += 1
    if requested in (None, "", "auto", 0):
        if height > 2:
            return 1
        try:
            air = ctx.call("printer_config", names=["placeInAir"]).get("placeInAir") == "true"
        except BridgeError:
            air = False
        return min(height, max_k) if air else 1
    k = int(requested)
    if k < 1:
        raise SkillError("BAD_PARAMS", "layers_per_pass must be 'auto' or a positive number")
    return min(k, max_k, height)


def _label(band: tuple[int, int]) -> str:
    return f"y={band[0]}" if band[0] == band[1] else f"y={band[0]}..{band[1]}"


def _projected_blocks(ctx: JobCtx, pl) -> int:
    """Non-air blocks Litematica's schematic world holds inside the placement's box, read in pieces under the
    bridge's limit."""
    (x1, y1, z1), (x2, y2, z2) = pl["min"], pl["max"]
    nx = x2 - x1 + 1
    dy = max(1, min(y2 - y1 + 1, BLOCKS_MAX // nx))
    dz = max(1, BLOCKS_MAX // (nx * dy))
    n = 0
    for y in range(y1, y2 + 1, dy):
        for z in range(z1, z2 + 1, dz):
            r = ctx.call("lit_expected", x1=x1, y1=y, z1=z, x2=x2, y2=min(y + dy - 1, y2), z2=min(z + dz - 1, z2))
            air = {i for i, st in enumerate(r["palette"])
                   if st.split("[", 1)[0] in ("minecraft:air", "minecraft:cave_air", "minecraft:void_air")}
            n += sum(1 for i in r["data"] if i not in air)
    return n


def _check_projection(ctx: JobCtx, pl) -> dict:
    """Compare projected coverage with the schematic file. Reload an incomplete projection once and report a
    persistent mismatch."""
    if pl.get("regions") != 1 or pl.get("mirror", "none") != "none":
        return pl
    try:
        from . import litematic
        path = Path(ctx.call("lit_schematics")["base_dir"]) / pl["file"]
        want = sum(n for k, n in litematic.block_counts(str(path)).items() if "#" not in k)
    except Exception as e:                  # unreadable here: nothing to compare with
        ctx.log(f"could not read the schematic to check the projection ({e})")
        return pl
    if _verify(ctx, name=pl["name"], samples=0, count_extra=False)["unloaded"]:
        return pl
    have = _projected_blocks(ctx, pl)
    if have >= want:
        return pl
    ctx.log(f"projection of {pl['name']} holds {have} of the schematic's {want} blocks (a part of it did not load); "
            "loading the placement again")
    ctx.call("lit_remove", name=pl["name"])
    ctx.call("lit_place", file=pl["file"], x=pl["origin"][0], y=pl["origin"][1], z=pl["origin"][2],
             rotation=pl.get("rotation", "none"), name=pl["name"])
    ctx.sleep(1.0)
    pl = _find_placement(ctx, pl["name"])
    have = _projected_blocks(ctx, pl)
    if have < want:
        raise SkillError("PROJECTION_INCOMPLETE",
                         f"the projection holds {have} of {want} blocks even after loading it again",
                         {"placement": pl["name"], "projected": have, "schematic": want}, blocked=True)
    ctx.log(f"projection complete now ({have} blocks)")
    return pl


def build(ctx: JobCtx, fly_command: str, name: str | None = None, hover: float = HOVER, spacing: int | None = None,
          max_passes: int = 3, stall_seconds: float = 3.0, dwell_max: float = 25.0, layers_per_pass="auto",
          deposit: bool = True, stages: str = "auto", stage_power: bool | None = None,
          redstone_safety: bool = True):
    pl = _find_placement(ctx, name)
    regions = _plan_build_regions(ctx, pl)
    if not regions:
        pl = _check_projection(ctx, pl)
    name = pl["name"]
    # redstone_safety=False: print fast, for builds where nothing can go off early
    ctx.update(redstone_checks=bool(redstone_safety))
    (min_x, min_y, min_z), (max_x, max_y, max_z) = pl["min"], pl["max"]
    bpt = _check_printer_rate(ctx)
    # a rate learned by earlier sweeps of this job (extend segments) holds while the setting stays the same
    learned = ctx.progress.get("learned_rate") if ctx.progress.get("rate_bpt") == bpt else _saved_rate(bpt)
    ctx.update(place_rate=learned or _base_rate(bpt), rate_bpt=bpt, learned_rate=learned)
    if regions:
        # Extend the old snapshot before the first scoped restock. Existing amounts belong to the original job.
        old = ctx.progress.get("materials_before") or {}
        loaded = _carried_before(ctx, _materials(ctx, name) - old.keys())
        ctx.update(materials_before={**loaded, **old})
    elif "materials_before" not in ctx.progress:   # Keep the initial inventory baseline across resumes.
        need_all = _verify(ctx, name=name, samples=0, count_extra=False)["needed_items"]
        ctx.update(materials_before=_carried_before(ctx, need_all))
    # Fences, walls and closed gates stand 1.5 high. Coming up to a hover point from below stopped 0.4
    # short (feet at 135.2 over a top layer at 134): the printer could not place gates under us and the
    # sweep ran into the ones ahead. Hover a little higher and arrive more exactly, so the feet stay
    # above them; not higher still, or the reach no longer covers a 5-wide road and 2 layers in one row.
    items = set(ctx.progress["materials_before"]) | set(ctx.progress.get("segment_materials") or {})
    tall = any(t in i for i in items for t in TALL_BLOCKS)
    if tall:
        hover = max(hover, TALL_HOVER)
    ctx.update(hover_tol=TALL_HOVER_TOL if tall else HOVER_TOL)
    radius = _reach_radius(ctx)
    k = _layers_per_pass(ctx, layers_per_pass, max_y - min_y + 1, radius, hover)
    across, along = _printer_geometry(radius, hover, k, spacing)
    bands = [(y, min(y + k - 1, max_y)) for y in range(min_y, max_y + 1, k)]
    ctx.update(placement=name, min=pl["min"], max=pl["max"], spacing=across, layers_per_pass=k,
               layers_total=max_y - min_y + 1, incomplete_layers=ctx.progress.get("incomplete_layers", []))
    ctx.log(f"build {name}: {max_x-min_x+1}x{max_y-min_y+1}x{max_z-min_z+1}, {k} layer(s) per pass, "
            f"rows {across} apart" + (f", points {along} apart" if along else ""))
    incomplete = list(ctx.progress["incomplete_layers"]) if regions else []
    plan = _plan_stages(ctx, pl, stages, stage_power)
    try:
        if regions:
            _check_region_projection(ctx, pl, regions, fly_command)
        for si in range(ctx.progress.get("stage_index", 0), len(plan)):
            stage = plan[si]
            ctx.update(stage_index=si, stage=stage, stages=[s["name"] for s in plan])
            if len(plan) > 1:
                ctx.log(f"stage {si + 1}/{len(plan)}: {stage['name']}")
                incomplete = [e for e in incomplete if e.get("needs_user")]   # a later stage redoes the rest
            _apply_stage(ctx, stage)
            finish = {"name": name, "stage": stage, "pl": pl, "geometry": (across, along), "hover": hover,
                      "fly_command": fly_command, "passes": (max_passes, stall_seconds, dwell_max),
                      "incomplete": incomplete}
            if regions:
                _build_region_stage(ctx, pl, regions, bands, finish, radius, spacing)
            else:
                for bi, band in enumerate(bands):
                    _before_band(ctx, bands, bi, finish)
                    _build_band(ctx, band, finish, radius, spacing)
                _after_bands(ctx, bands, finish)
                if stage.get("lag") or any(e.get("todo") or e.get("covered") for e in incomplete):
                    ctx.update(final_pass=_final_pass(ctx, name, pl, fly_command))
                if stage.get("waterlog"):
                    _final_waterlog(ctx, name, pl, fly_command, (across, along), incomplete)
        final = (_verify_built_regions(ctx, pl, regions, fly_command) if regions else None)
    finally:
        try:
            ctx.bridge.call("printer_stop")
            ctx.bridge.call("lit_layer", mode="all")
            _restore_printer(ctx)
            _note_fetched(ctx)          # cancelled or blocked: what was fetched is known to the next build
        except BridgeError:
            pass
        ctx.update(stage=None)

    if final is None:
        final = _verify(ctx, name=name, samples=10, count_extra=True, exclude=[], fluids=False)
    result = {"placement": name, "complete": final["complete"], "missing": final["missing"],
              "wrong_state": final["wrong_state"], "wrong_block": final["wrong_block"], "extra": final["extra"],
              "unloaded": final["unloaded"], "incomplete_layers": incomplete, "samples": final["samples"]}
    if regions:
        result["regions"] = final["regions"]
    if len(plan) > 1:
        result["stages"] = [s["name"] for s in plan]
    if ctx.progress.get("waterlog"):
        result["waterlog"] = ctx.progress["waterlog"]
    if ctx.progress.get("final_pass"):
        result["final_pass"] = ctx.progress["final_pass"]
    if any((final.get("deferred") or {}).values()):
        result["later_stages"] = final["deferred"]
        result["later_stages_note"] = ("the printer cannot place these: fluid = water/lava still to pour, waterlog = "
                                       "blocks still to fill with water, composter = composters still to fill to "
                                       "their level, staged = blocks no item places (a piston head appears when its "
                                       "piston is powered; fire needs flint and steel). Tell the user; the blocks "
                                       "themselves are done.")
    if deposit:
        # unfinished too; what the missing blocks take stays, for whoever places them
        result["deposited"] = _deposit_leftovers(ctx, keep={} if final["complete"] else final.get("needed_items"))
        if ctx.progress.get("not_stored"):
            result["not_stored"] = ctx.progress["not_stored"]
            result["not_stored_note"] = "the warehouse had no room for these; they stay in the inventory"
    if deposit and not ctx.progress.get("keep_boxes") and not _creative(ctx):
        # boxes of this build's materials go home too, finished or not (what is left to place is loose by then)
        try:
            if boxes := storage.store_boxes(ctx, _materials(ctx, name)):
                result["boxes_stored"] = boxes
        except (SkillError, BridgeError) as e:
            ctx.log(f"could not store the shulker boxes ({e.code}: {e.message}); they stay in the inventory")
    return result


def _footprint(pl):
    (ax, _, az), (bx, _, bz) = pl["min"], pl["max"]
    return ax, bx, az, bz


def _build_region(ctx):
    return getattr(ctx, "build_region", None)


def _record_incomplete(ctx, incomplete, entry):
    if region := _build_region(ctx):
        entry["region"] = region["region_id"]
    incomplete.append(entry)
    ctx.update(incomplete_layers=incomplete)


def _region_clip(pl):
    ax, bx, az, bz = _footprint(pl)
    return dict(x1=ax, x2=bx, z1=az, z2=bz)


def _region_boxes(pl, edge):
    def spans(lo, hi):
        start, end = lo // 16, hi // 16
        chunks = end - start + 1
        sizes, extra = divmod(chunks, math.ceil(chunks / edge))
        while start <= end:
            stop = start + sizes + (extra > 0)
            yield max(lo, start * 16), min(hi, stop * 16 - 1)
            start, extra = stop, extra - 1

    (ax, ay, az), (bx, by, bz) = pl["min"], pl["max"]
    return [[[x1, ay, z1], [x2, by, z2]]
            for z1, z2 in spans(az, bz) for x1, x2 in spans(ax, bx)]


def _placement_identity(pl):
    return {key: pl.get(key) for key in ("name", "file", "origin", "rotation", "mirror", "min", "max", "regions")}


def _world_identity(ctx):
    status = ctx.call("status")
    return {key: status.get(key) for key in ("server", "dimension")}


def _plan_build_regions(ctx, pl):
    saved = ctx.progress.get("build_regions")
    if not saved:
        ax, bx, az, bz = _footprint(pl)
        volume = (bx - ax + 1) * (bz - az + 1) * (pl["max"][1] - pl["min"][1] + 1)
        # Tiny footprints use the existing build path. For larger ones, size the tiles for the view from
        # a corner, leaving a chunk at the edge for neighbours and the flight corridor.
        if max(bx // 16 - ax // 16, bz // 16 - az // 16) <= 1 and volume <= 4_000_000:
            return []
        try:
            view = ctx.call("render_distance").get("effective", 10)
        except BridgeError as e:
            if e.code != "UNKNOWN_METHOD":
                raise
            view = 10
        height = pl["max"][1] - pl["min"][1] + 1
        verify_edge = max(1, math.isqrt(4_000_000 // (256 * height)))
        edge = min(7, verify_edge, max(1, math.isqrt(view * view // 2)))
        boxes = _region_boxes(pl, edge)
        if len(boxes) == 1 and volume <= 4_000_000:
            return []
    else:
        boxes = saved["boxes"]

    try:
        scope = ctx.call("printer_scope")
    except BridgeError as e:
        if e.code != "UNKNOWN_METHOD":
            raise
        scope = {}
    if not scope.get("supported"):
        raise SkillError("BRIDGE_UPGRADE_REQUIRED", "partitioned builds require the supported Hana printer range guard",
                         blocked=True)
    identity = _placement_identity(pl)
    for other in ctx.call("lit_placements"):
        if (other["name"] != pl["name"] and other.get("enabled", True) and other.get("min")
                and all(a <= d and c <= b for a, b, c, d in zip(pl["min"], pl["max"], other["min"], other["max"]))):
            raise SkillError("OVERLAPPING_PLACEMENT", f"{other['name']} overlaps {pl['name']}", blocked=True)
    try:
        path = Path(ctx.call("lit_schematics")["base_dir"]) / pl["file"]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, TypeError, KeyError) as e:
        raise SkillError("SCHEMATIC_UNAVAILABLE", "cannot identify the file for the partitioned build", blocked=True) from e
    world = _world_identity(ctx)
    if saved:
        if (identity, digest, world) != (saved["placement"], saved["file_sha256"], saved["world"]):
            raise SkillError("BUILD_CHANGED", "the placement, schematic file or world changed since this build began",
                             blocked=True)
    else:
        if ctx.progress.get("placement") and any(ctx.progress.get(key) != value for key, value in
                                                 (("placement", pl["name"]), ("min", pl["min"]), ("max", pl["max"]))):
            raise SkillError("BUILD_CHANGED", "the placement differs from the saved build footprint", blocked=True)
        from . import litematic
        expected = None
        if pl.get("regions") == 1:
            try:
                expected = sum(n for k, n in litematic.block_counts(str(path)).items() if "#" not in k)
            except (OSError, ValueError, KeyError) as e:
                raise SkillError("SCHEMATIC_UNAVAILABLE", "cannot read the projection block count", blocked=True) from e
        saved = dict(placement=identity, file_sha256=digest, world=world, boxes=boxes, expected=expected,
                     flight_step=min(64, edge * 16))
        ctx.update(build_regions=saved)
    ctx.update(region_count=len(boxes))
    return [{**pl, "min": lo, "max": hi, "region_id": i} for i, (lo, hi) in enumerate(boxes, 1)]


@contextmanager
def _in_build_region(ctx, region):
    ctx.build_region = region
    try:
        if _world_identity(ctx) != ctx.progress["build_regions"]["world"]:
            raise SkillError("BUILD_CHANGED", "the world changed during the build", blocked=True)
        ctx.update(region=region["region_id"])
        ctx.call("printer_stop")
        yield
    finally:
        try:
            ctx.bridge.call("printer_stop")
        except BridgeError:
            pass  # disarming the job also stops the client printer
        finally:
            ctx.build_region = None


def _region_verification(ctx, pl, band, fly_command, **options):
    v = _verify(ctx, name=pl["name"], y_min=band[0], y_max=band[1], allow_unloaded=True, **options)
    if v["unloaded"] or v.get("unloaded_margin"):
        return _await_loaded(ctx, pl["name"], band, pl, fly_command, **options)
    return v


def _scan_region(ctx, pl, fly_command, **options):
    # Bound the work on the client tick thread, even for tall placements.
    for lo in range(pl["min"][1], pl["max"][1] + 1, 16):
        yield _region_verification(ctx, pl, (lo, min(lo + 15, pl["max"][1])), fly_command, **options)


def _check_region_projection(ctx, pl, regions, fly_command):
    saved = ctx.progress["build_regions"]
    if "expected_by_y" in saved:
        return
    expected_by_y = {}
    for region in regions:
        with _in_build_region(ctx, region):
            counts = {}
            for part in _scan_region(ctx, region, fly_command, samples=0, count_extra=False, exclude=[],
                                     expected_counts=True):
                if "expected_by_y" not in part:
                    raise SkillError("BRIDGE_UPGRADE_REQUIRED", "partitioned verification counts unavailable",
                                     blocked=True)
                counts.update(part["expected_by_y"])
            expected_by_y[str(region["region_id"])] = counts
    projected = sum(sum(counts.values()) for counts in expected_by_y.values())
    if saved["expected"] is not None and projected != saved["expected"]:
        raise SkillError("PROJECTION_INCOMPLETE",
                         f"partitioned projection has {projected} of {saved['expected']} expected blocks",
                         blocked=True)
    ctx.update(build_regions={**saved, "expected_by_y": expected_by_y})
    ctx.log(f"projection checked across {len(regions)} regions ({projected} blocks)")


def _before_band(ctx, bands, bi, finish):
    if bi >= 1:
        _finish_band(ctx, bands[bi - 1], finish)
    stage = finish["stage"]
    if stage.get("lag") and bi >= 2 and _open_above(ctx, bands[bi - 1][1]):
        name, pl, fly_command = finish["name"], finish["pl"], finish["fly_command"]
        hover_y = bands[bi - 1][1] + finish["hover"]
        _place_power(ctx, name, stage, bands[bi - 2], hover_y, pl, fly_command, finish["incomplete"])
        _settle_observers(ctx, name, bands[bi - 2], hover_y, fly_command, finish["incomplete"])


def _after_bands(ctx, bands, finish):
    _finish_band(ctx, bands[-1], finish)
    stage = finish["stage"]
    if stage.get("lag"):
        name, pl, fly_command = finish["name"], finish["pl"], finish["fly_command"]
        hover_y = bands[-1][1] + finish["hover"]
        for band in bands[-2:]:
            _place_power(ctx, name, stage, band, hover_y, pl, fly_command, finish["incomplete"])
            _settle_observers(ctx, name, band, hover_y, fly_command, finish["incomplete"])


def _build_region_stage(ctx, pl, regions, bands, finish, radius, spacing):
    fly_command, incomplete = finish["fly_command"], finish["incomplete"]
    key = [ctx.progress["stage_index"], ctx.progress["layers_per_pass"]]
    checkpoint = ctx.progress.get("region_stage") or {}
    start = checkpoint["next_band"] if checkpoint.get("key") == key else 0
    for bi in range(start, len(bands)):
        band = bands[bi]
        order = regions if bi % 2 == 0 else reversed(regions)
        for region in order:
            local = {**finish, "pl": region}
            with _in_build_region(ctx, region):
                ctx.update(layer_y=band[0], layer_index=band[0] - pl["min"][1] + 1)
                ctx.log(f"layer {_label(band)}: region {region['region_id']}/{len(regions)}")
                for attempt in range(2):
                    try:
                        loaded = _region_verification(ctx, region, band, fly_command, samples=4096,
                                                      count_extra=False, expected_counts=True)
                        incomplete[:] = [e for e in incomplete
                                         if (e.get("region"), e.get("y")) != (region["region_id"], band[0])]
                        _before_band(ctx, bands, bi, local)
                        if bi and any(local["stage"].get(key) for key in ("lag", "water", "waterlog", "lava")):
                            loaded = _region_verification(ctx, region, band, fly_command, samples=4096,
                                                          count_extra=False)
                        _build_band(ctx, band, local, radius, spacing, verification=loaded)
                        break
                    except SkillError as e:
                        if e.code != "REGION_UNLOADED" or attempt:
                            raise
                        ctx.call("printer_stop")
                        ctx.call("task_cancel")
                        ctx.log(f"region {region['region_id']} lost chunks; rechecking {_label(band)}")
        ctx.update(region_stage={"key": key, "next_band": bi + 1}, incomplete_layers=incomplete)
    final_passes = []
    for region in regions if len(bands) % 2 == 0 else reversed(regions):
        local = {**finish, "pl": region}
        stage = local["stage"]
        final_pass = stage.get("lag") or any(e.get("region") == region["region_id"]
                                            and (e.get("todo") or e.get("covered")) for e in incomplete)
        if not (final_pass or any(stage.get(key) for key in ("water", "waterlog", "lava"))):
            continue
        with _in_build_region(ctx, region):
            _region_verification(ctx, region, bands[-1], fly_command, samples=0, count_extra=False,
                                 expected_counts=True)
            _after_bands(ctx, bands, local)
            if final_pass:
                final_passes.append({"region": region["region_id"],
                                     **_final_pass(ctx, pl["name"], region, fly_command)})
            if local["stage"].get("waterlog"):
                _final_waterlog(ctx, pl["name"], region, fly_command, local["geometry"], incomplete)
    if final_passes:
        ctx.update(final_pass={"regions": final_passes})


def _verify_built_regions(ctx, pl, regions, fly_command):
    if _world_identity(ctx) != ctx.progress["build_regions"]["world"]:
        raise SkillError("BUILD_CHANGED", "the world changed during the build", blocked=True)
    keys = ("missing", "wrong_state", "wrong_block", "extra", "unloaded")
    total = dict.fromkeys(keys, 0)
    total.update(complete=True, regions=[], needed_items={}, deferred={}, samples={})
    for region in regions:
        subtotals = dict.fromkeys(keys, 0)
        with _in_build_region(ctx, region):
            for part in _scan_region(ctx, region, fly_command, samples=10, count_extra=True, exclude=[],
                                     fluids=False, expected_counts=True):
                for key in keys:
                    subtotals[key] += part[key]
                total["complete"] &= part["complete"]
                for group in ("needed_items", "deferred"):
                    for key, n in part.get(group, {}).items():
                        total[group][key] = total[group].get(key, 0) + n
                for key, sample in part["samples"].items():
                    bucket = total["samples"].setdefault(key, [])
                    bucket.extend(sample[:10 - len(bucket)])
        for key in keys:
            total[key] += subtotals[key]
        total["regions"].append({"region": region["region_id"], **_region_clip(region), **subtotals})
    ctx.update(region=None)
    return total


def _build_band(ctx: JobCtx, band, finish, radius, spacing, verification=None):
    name, stage, pl = finish["name"], finish["stage"], finish["pl"]
    across, along = finish["geometry"]
    hover, fly_command = finish["hover"], finish["fly_command"]
    max_passes, stall_seconds, dwell_max = finish["passes"]
    incomplete = finish["incomplete"]
    min_x, min_y, min_z = pl["min"]
    max_x, _, max_z = pl["max"]
    k = ctx.progress["layers_per_pass"]
    lo, hi = band
    label = _label(band)
    ctx.checkpoint()
    wait_until_playable(ctx)
    ctx.update(layer_y=lo, layer_index=lo - min_y + 1)
    v = verification if verification is not None else _verify(
        ctx, name=name, y_min=lo, y_max=hi, samples=4096, count_extra=False)
    if v["unloaded"]:
        v = _await_loaded(ctx, name, band, pl, fly_command)
    initial = v
    if stage.get("exclude") and _baseline_key(ctx, band) not in (ctx.progress.get("repair_baselines") or {}):
        initial = _verify(ctx, name=name, y_min=lo, y_max=hi, samples=4096,
                          count_extra=False, exclude=[])
    baseline = _remember_repair_baseline(ctx, band, initial)
    if v["complete"]:
        return
    if _todo(v) == 0 and not v["unloaded"]:   # unloaded blocks count as nothing missing nothing to print, only what later steps do (water, waterlogging): do that now while it is open. After a resume this band was printed again for 146 s, placing nothing, and its waterlogging was never done
        _finish_band(ctx, band, finish)
        return
    band_hover, band_geometry = hover, (across, along)
    if not _open_above(ctx, hi):
        if not _open_above(ctx, hi + 1):
            _covered(ctx, name, band, incomplete)
            return
        # only the next layer has begun and the one above it is empty: print from over it, a block
        # higher, rows closer for the longer reach down, rather than leave the band
        band_hover = hover + 1
        band_geometry = _printer_geometry(radius, band_hover, k, spacing)
        ctx.log(f"layer {label}: part of the layer above already stands; printing from a block higher, "
                f"rows {band_geometry[0]} apart")
    cells = _cells(min_x, max_x, min_z, max_z, *band_geometry)
    # start from whichever end of the route is nearer: consecutive passes alternate direction
    # (decided before restocking, which fetches what the start of the route needs first)
    px, _, pz = ctx.call("status")["pos"]
    if math.dist((px, pz), cells[-1][:2]) < math.dist((px, pz), cells[0][:2]):
        cells.reverse()
    short, in_shulkers = _shortfall(ctx, v["needed_items"])
    if not short and _auto_restock() and not _creative(ctx) \
            and ctx.call("inventory")["empty_main_slots"] < ROOM_SLOTS:
        # before it is full, not only when a restock finds no room (a restock does this itself)
        _make_room(ctx, name, band, v["needed_items"])
        _note_fetched(ctx)
    if short and _auto_restock():
        # restock where printing starts: the boxes come out there and the sweep sets off right away
        px, py, pz = ctx.call("status")["pos"]
        if py >= hi and math.dist((px, pz), cells[0][:2]) > 16:
            ensure_flying(ctx, fly_command)
            fly_to(ctx, cells[0][0], hi + band_hover, cells[0][1], fly_command, tol=HOVER_TOL)
        ctx.log(f"layer {label}: short of {short}, restocking")
        _restock_for(ctx, name, band, cells, v["needed_items"])
        _note_fetched(ctx)
    elif short:
        raise SkillError("MISSING_MATERIALS",
                         f"layer {label} needs items not in the inventory (loose): {short}",
                         {"layer_y": lo, "short": short, "in_shulkers": in_shulkers}, blocked=True)

    # no hunger in creative: no food needed there
    if not _creative(ctx) and (ctx.call("status").get("safety") or {}).get("no_food") \
            and not _has_food(ctx):
        raise SkillError("NO_FOOD", "hungry and no food in the inventory", {"layer_y": lo}, blocked=True)
    # The initial conflicts were saved before printing (and survive a resume).
    ensure_flying(ctx, fly_command)
    if lo == hi:
        ctx.call("lit_layer", mode="single", value=lo)
    else:
        ctx.call("lit_layer", mode="range", min=lo, max=hi)
    hover_y = hi + band_hover
    # The printer is (re)started only after arriving at a hover point, so it never builds
    # over our head while we travel; and never enter the footprint from below the layer.
    ctx.call("printer_stop")
    _approach_from_outside(ctx, fly_command, _footprint(ctx.progress), lo, hover_y)
    survival = ctx.call("status").get("gamemode") == "survival"
    todo_before = _todo(v)
    inv_before = _item_counts(ctx, v["needed_items"])
    ctx.moved_items = {}             # what restocks bring in and store away meanwhile (_restock_for)
    v = _print_layer(ctx, name, band, cells, hover_y, fly_command, max_passes, stall_seconds, dwell_max)

    if _build_region(ctx):
        ctx.call("printer_stop")

    # Ghost-block check (survival only): every accepted placement consumes one item, so if the
    # client sees more new blocks than items were used, the server rejected some placements.
    ghosts = 0
    for _ in range(4):
        if not survival:
            break
        placed = todo_before - _todo(v)
        # Include restocks in the inventory delta before estimating ghost blocks.
        moved = getattr(ctx, "moved_items", None) or {}
        for _wait in range(GHOST_RECOUNTS):
            ctx.sleep(1.0)
            inv_after = _item_counts(ctx, inv_before)
            consumed = sum(n + moved.get(k, 0) - inv_after.get(k, 0) for k, n in inv_before.items())
            ghosts = placed - consumed
            if ghosts <= 0:
                break
        if ghosts <= 0:
            break
        ctx.update(ghosts_detected=ctx.progress.get("ghosts_detected", 0) + ghosts)
        ctx.log(f"layer {label}: {placed} blocks shown but {consumed} items used "
                f"-> ~{ghosts} ghost blocks, resyncing")
        _refresh_layer(ctx, pl, cells, band, hover_y, fly_command, placed)
        after = _verify(ctx, name=name, y_min=lo, y_max=hi, samples=0, count_extra=False)
        if _todo(after) <= _todo(v):
            # Nothing disappeared: the server agrees with what we see, so the gap was inventory timing.
            ctx.log(f"layer {label}: resync found no ghost blocks; "
                    f"item-count gap of {ghosts} was sync noise")
            ghosts = 0
            break
        v = _print_layer(ctx, name, band, cells, hover_y, fly_command, max_passes, stall_seconds, dwell_max)
        if _build_region(ctx):
            ctx.call("printer_stop")
    if ghosts > 0 and v["complete"]:
        _record_incomplete(ctx, incomplete, {"y": lo, "unconfirmed_ghosts": ghosts})
        ctx.log(f"layer {label}: ~{ghosts} blocks still unconfirmed after 4 resync rounds")
    if storage.ENV and storage.ENV[0].fix_wrong_blocks and v["wrong_state"] + v["wrong_block"] > 0:
        # in a machine, layer k is fixed before layer k-1's power sources go in: wrong redstone
        # parts this build placed can still be redone safely
        fixed_v, needs_user = _fix_wrong(ctx, name, band, baseline, cells, hover_y, fly_command, {
            "bounds": (pl["min"], pl["max"]), "passes": (max_passes, stall_seconds, dwell_max)},
            redstone=bool(stage.get("lag")) and not _build_region(ctx))
        v = fixed_v or v
        if needs_user:
            _record_incomplete(ctx, incomplete, {"y": lo, "needs_user": needs_user[:20], "needs_user_count": len(needs_user)})
    if stage.get("lag") and not v["complete"]:
        v = _exact_pass(ctx, name, band, hover_y, fly_command, pl, incomplete) or v
    if not v["complete"]:
        short, in_shulkers = _shortfall(ctx, v["needed_items"])
        # print -> restock -> print until done; a restock may only bring part of what is short when
        # it does not all fit in the inventory. Stop when a round makes no progress.
        rounds = 0
        while short and _auto_restock() and not v["complete"] and rounds < RESTOCK_ROUNDS:
            rounds += 1
            before = _todo(v)
            ctx.log(f"layer {label}: ran out of {short}, restocking (round {rounds})")
            ctx.call("printer_stop")
            _restock_for(ctx, name, band, cells, v["needed_items"])
            v = _print_layer(ctx, name, band, cells, hover_y, fly_command, max_passes, stall_seconds,
                             dwell_max)
            short, in_shulkers = _shortfall(ctx, v["needed_items"]) if not v["complete"] else ({}, {})
            if _todo(v) >= before:
                break
        if v["complete"]:
            return
        if short:
            raise SkillError("MISSING_MATERIALS", f"ran out while printing layer {label}: {short}",
                             {"layer_y": lo, "short": short, "in_shulkers": in_shulkers}, blocked=True)
        _record_incomplete(ctx, incomplete, {"y": lo, "todo": _todo(v), "samples": v["samples"]})
        ctx.log(f"layer {label} left incomplete ({_todo(v)} blocks), continuing")


# progress keys that belong to one build; cleared before each segment of an extend job
BUILD_KEYS = ("stage_info", "stage_index", "stage", "stages", "waterlog", "waterlog_done", "waterlog_left",
              "repair_baselines", "build_regions", "region_stage", "region", "region_count",
              "final_pass",
              "materials_all", "cannot_store", "not_stored",
              "water_sources",
              "materials_before", "incomplete_layers", "layer_y", "layer_index", "layer_todo", "layers_total",
              "ghosts_detected", "placement", "min", "max", "error", "result")


def _segment_materials(ctx: JobCtx, base: dict, need: dict) -> dict:
    """Read the full segment's material requirements from the schematic file, independent of loaded chunks."""
    if not (counts := ctx.progress.get("segment_materials")):
        try:
            from . import litematic
            counts = litematic.item_counts(str(Path(ctx.call("lit_schematics")["base_dir"]) / base["file"]))
        except Exception as e:              # unreadable file: fall back to what verify saw
            ctx.log(f"could not read {base.get('file')} for its material list ({e}); using what is loaded")
            counts = {}
        ctx.update(segment_materials=counts)
    return {k: max(n, counts.get(k, 0)) for k, n in need.items()} | \
        {k: n for k, n in counts.items() if k not in need}


def extend(ctx: JobCtx, fly_command: str, name: str, dx: int, dy: int = 0, dz: int = 0, segments: int = 1,
           hover: float = HOVER, max_passes: int = 3, layers_per_pass="auto", redstone_safety: bool = True):
    """Build `segments` more copies of placement `name`, segment i shifted by i*(dx,dy,dz), as one job.
    Item cache: leftovers stay in the inventory between segments. Box cache: shulkers fetched from the
    warehouse stay in the inventory too. Both go back to the warehouse when the last segment is done."""
    base = _find_placement(ctx, name)
    if segments < 1 or (dx, dy, dz) == (0, 0, 0):
        raise SkillError("BAD_PARAMS", "need segments >= 1 and a non-zero offset (dx, dy, dz)")
    ox, oy, oz = base["origin"]
    ext = ctx.progress.get("extend") or {"done": 0, "segments": []}
    # Older runtimes committed done before checking complete. Repair that persisted checkpoint too.
    if failed := next((s for s in ext["segments"] if not s.get("complete", False)), None):
        ext["done"] = min(ext["done"], failed["segment"] - 1)
        ext["segments"] = [s for s in ext["segments"] if s["segment"] <= ext["done"]]
        ext["current"] = {k: failed[k] for k in ("segment", "name", "origin")}
    before = ctx.progress.get("task_materials_before") or {}
    ctx.update(keep_boxes=True, extend=ext, task_materials_before=before)
    for i in range(ext["done"] + 1, segments + 1):
        ctx.checkpoint()
        seg = f"{name}+{i}"
        origin = [ox + i * dx, oy + i * dy, oz + i * dz]
        ctx.call("lit_place", file=base["file"], x=origin[0], y=origin[1], z=origin[2],
                 rotation=base.get("rotation", "none"), name=seg)
        need = _verify(ctx, name=seg, samples=0, count_extra=False)["needed_items"]
        per_unit = _segment_materials(ctx, base, need)
        ctx.update(lookahead={"per_unit": per_unit, "left": segments - i})
        if i == ext["done"] + 1:
            # every segment (done is i - 1 here): borrow what the remaining segments need beyond the carried
            # boxes, one warehouse visit; a no-op while all places are taken
            try:
                storage.borrow_for_task(ctx, {k: n * (segments - i + 1) for k, n in per_unit.items()})
            except (SkillError, BridgeError) as e:
                ctx.log(f"could not borrow boxes up front ({e.code}: {e.message}); restocking as usual")
        new = [k for k in set(need) | set(_fetched_note()) if k not in before]
        if new:                                   # what we carried before fetching anything for this item
            before.update(_carried_before(ctx, new))
        if (ext.get("current") or {}).get("segment") != i:
            for k in BUILD_KEYS:
                ctx.progress.pop(k, None)
        ext["current"] = {"segment": i, "name": seg, "origin": origin}
        ctx.update(extend=ext, task_materials_before=before)
        ctx.log(f"extend {name}: segment {i}/{segments} '{seg}' at {origin}")
        started = time.time()
        res = build(ctx, fly_command, name=seg, hover=hover, max_passes=max_passes,
                    layers_per_pass=layers_per_pass, deposit=False, redstone_safety=redstone_safety)
        if not res["complete"]:
            # Keep current/done unchanged: resume must retry this segment, including the last one.
            raise SkillError("SEGMENT_INCOMPLETE", f"segment {i} ('{seg}') is not complete after building",
                             {"segment": i, "result": res}, blocked=True)
        ext["segments"].append({"segment": i, "name": seg, "origin": origin, "seconds": round(time.time() - started),
                                "complete": res["complete"],
                                # checked up close, right after building: the authoritative result
                                "verified": {k: res[k] for k in ("missing", "wrong_state", "wrong_block", "extra",
                                                                 "unloaded")}})
        ext["done"] = i
        ext.pop("current", None)
        ctx.update(extend=ext)

    # end of the task: leftovers first (they go into the borrowed boxes that hold them), then the boxes
    ctx.progress["materials_before"] = before
    deposited = _deposit_leftovers(ctx)
    returned = storage.return_borrowed(ctx)
    ctx.update(keep_boxes=False)
    try:
        if boxes := storage.store_boxes(ctx, ctx.progress.get("materials_all") or []):
            returned["boxes_stored"] = boxes
    except (SkillError, BridgeError) as e:
        ctx.log(f"could not store the shulker boxes ({e.code}: {e.message}); they stay in the inventory")
    return {"segments": ext["segments"], "deposited": deposited, **returned}


def _deposit_leftovers(ctx: JobCtx, keep: dict | None = None) -> dict:
    """Return supplies fetched by this build after reserving the amounts in keep and protecting the previous
    inventory baseline."""
    if not (storage.ENV and storage.ENV[0].deposit_leftovers) or _creative(ctx):
        return {}           # creative fetched nothing
    keep = _live_coral(keep or {})
    before = ctx.progress.get("materials_before") or {}
    now = _item_counts(ctx, before)
    extra = {k: now[k] - n - keep.get(k, 0) for k, n in before.items() if now.get(k, 0) > n + keep.get(k, 0)}
    if not extra:
        _note_fetched(ctx)
        return {}
    ctx.log(f"build done; storing leftover materials {extra}" + (f" (keeping {keep})" if keep else ""))
    amounts = {k: "all" if not before[k] and not keep.get(k) else n for k, n in extra.items()}
    try:
        _store(ctx, amounts)
    except (SkillError, BridgeError) as e:
        ctx.log(f"could not store leftovers ({e.code}: {e.message}); they stay in the inventory")
        _note_fetched(ctx)
        return {"failed": e.code, "left_in_inventory": extra}
    after = _item_counts(ctx, extra)
    stuck = set(ctx.progress.get("cannot_store") or [])
    left = {k: after[k] - before[k] - keep.get(k, 0) for k in extra if k in stuck}
    if left := {k: n for k, n in left.items() if n > 0}:
        ctx.log(f"no room in the warehouse for {left}; they stay in the inventory")
        ctx.update(not_stored=left)
    _note_fetched(ctx)
    return {k: n - after.get(k, 0) for k, n in now.items() if k in extra and n > after.get(k, 0)}


FETCHED_NOTE = "fetched_materials"


def _fetched_note() -> dict:
    """{item: count} the last build fetched and did not store (cancelled, blocked, or no room)."""
    try:
        return json.loads(storage.ENV[1].notes().get(FETCHED_NOTE) or "{}")
    except (IndexError, AttributeError, ValueError):
        return {}


def _carried_before(ctx: JobCtx, items) -> dict:
    """Determine the initial player-owned material counts, accounting for outstanding fetches from earlier
    builds."""
    fetched = _fetched_note()
    return {k: max(0, n - fetched.get(k, 0)) for k, n in _item_counts(ctx, set(items) | set(fetched)).items()}


def _note_fetched(ctx: JobCtx):
    """Write down, outside the job, what this build carries beyond what it started with. Bridge calls only: this
    runs in a cancelled job's cleanup too."""
    before = ctx.progress.get("materials_before")
    if before is None or len(storage.ENV) < 2:
        return
    try:
        if ctx.bridge.call("status").get("gamemode") == "creative":
            return
        totals = ctx.bridge.call("inventory")["totals"]
    except BridgeError:
        return
    fetched = {k: totals[k] - n for k, n in before.items() if totals.get(k, 0) > n}
    storage.ENV[1].set_note(FETCHED_NOTE, json.dumps(fetched) if fetched else None)


def _auto_restock() -> bool:
    return bool(storage.ENV and storage.ENV[0].auto_restock)


RESTOCK_ROUNDS = 30
RESTOCK_MARGIN = 0.05


def _restock_for(ctx: JobCtx, name, band, cells, needed: dict):
    """_restock_here, or, when there is nowhere within reach to open a shulker box, beside the build on the
    ground. Over a tall narrow build there is none: the ground is out of reach and every block above
    belongs to a later layer."""
    moved = getattr(ctx, "moved_items", None)
    before = ctx.call("inventory")["totals"] if moved is not None else None
    try:
        return _restock_for_inner(ctx, name, band, cells, needed)
    finally:
        if before is not None:              # the ghost check counts placements by items used
            after = ctx.call("inventory")["totals"]
            for k in set(before) | set(after):
                moved[k] = moved.get(k, 0) + after.get(k, 0) - before.get(k, 0)


def _fits(inv: dict, needed: dict) -> bool:
    """Whether the inventory has room for what a restock is to bring (with its margin)."""
    slots = sum(math.ceil(max(0, n * (1 + RESTOCK_MARGIN) - inv["totals"].get(k, 0)) / storage._stack_max(k))
                for k, n in _live_coral(needed).items())
    return slots <= storage.free_budget(inv)


def _restock_for_inner(ctx: JobCtx, name, band, cells, needed: dict):
    inv = ctx.call("inventory")
    # Make room before fetching materials if the requested stacks would exceed the free inventory
    # budget.
    if inv["empty_main_slots"] < ROOM_SLOTS or not _fits(inv, needed):
        _make_room(ctx, name, band, needed)
    try:
        return _restock_here(ctx, name, band, cells, needed)
    except SkillError as e:
        if e.code != "NO_SHULKER_SPOT" or not ctx.progress.get("min"):
            raise
    if _build_region(ctx) and _restock_over_top(ctx, name, band, cells, needed):
        return None
    ground = _beside_build(ctx)
    if ground is None:
        # a build in the air has no ground in reach, and halfway through a layer the blocks over our
        # head are the next layers'. Over its top nothing is planned: a box goes overhead there.
        if _restock_over_top(ctx, name, band, cells, needed):
            return None
        raise SkillError("NO_SHULKER_SPOT", "no safe place to open a shulker box over the build or beside it; "
                         "move to open ground", blocked=True)
    ctx.log(f"no room for shulker boxes over the build; restocking beside it at {ground}")
    ctx.update(restock_outside=True)        # storage._find_spot keeps every box out of the footprint
    try:
        _restock_here(ctx, name, band, cells, needed)
    finally:
        ctx.update(restock_outside=False)


TOP_CLEAR = 1.2      # feet this far over the build's top layer: an overhead box then sits 2 blocks above it


def _restock_over_top(ctx: JobCtx, name, band, cells, needed: dict) -> bool:
    """Restock right over the build's top, above where we are. False if we cannot get there; the caller's flight
    back to the route comes after."""
    hi = (ctx.progress.get("max") or [None, None])[1]
    if hi is None:
        return False
    px, py, pz = ctx.call("status")["pos"]
    ctx.log(f"no room for shulker boxes here or beside the build; restocking over its top (y={hi + 1})")
    try:
        ensure_flying(ctx, ctx.progress.get("fly_command") or storage.ENV[0].fly_command)
        fly_to(ctx, px, hi + TOP_CLEAR, pz, ctx.progress.get("fly_command") or storage.ENV[0].fly_command)
    except SkillError as e:
        ctx.log(f"could not get over the build's top ({e.code}: {e.message})")
        return False
    _restock_here(ctx, name, band, cells, needed)
    return True


ROOM_SLOTS = 6       # fewer free slots than this at a layer or a restock: store what the next layers do not need
NEAR_LAYERS = 2      # materials kept for this band and this many layers above it (and for gaps left below)


def _materials(ctx: JobCtx, name) -> set:
    """Every item this schematic is built from, plus what the water work uses (empty if the file is unreadable:
    then nothing counts as a spare material)."""
    if "materials_all" not in ctx.progress:
        try:
            from . import litematic
            pl = _find_placement(ctx, name)
            counts = litematic.item_counts(str(Path(ctx.call("lit_schematics")["base_dir"]) / pl["file"]))
        except Exception as e:                 # unreadable: nothing is known to be spare
            ctx.log(f"could not read the schematic's material list ({e})")
            counts = {}
        ctx.update(materials_all=sorted(_live_coral(counts)) + ["minecraft:ice", "minecraft:bucket",
                                                                 "minecraft:water_bucket", "minecraft:lava_bucket"])
    return set(ctx.progress["materials_all"])


def _make_room(ctx: JobCtx, name, band, needed: dict):
    """Store spare materials that are not needed for the current band or its near layers, respecting the
    inventory baseline."""
    mats = _materials(ctx, name)
    if not mats or not ctx.progress.get("max"):
        return
    # from the bottom, not only from this band up: blocks left in lower layers wait for the final pass
    rest = _verify(ctx, name=name, y_min=(ctx.progress.get("min") or [0, band[0]])[1],
                   y_max=min(band[1] + NEAR_LAYERS, ctx.progress["max"][1]), samples=0, count_extra=False,
                   exclude=[]).get("needed_items", {})
    rest = _live_coral(rest)
    stage = ctx.progress.get("stage") or {}
    if stage.get("water"):
        rest["minecraft:ice"] = rest.get("minecraft:ice", 0) + 16     # water sources still to come
    before = ctx.progress.get("materials_before") or {}
    skip = set(ctx.progress.get("cannot_store") or [])
    totals = ctx.call("inventory")["totals"]
    spare = {k: n - before.get(k, 0) - rest.get(k, 0) for k, n in totals.items()
             if k in mats and k not in needed and k not in skip}
    # all of it when none is ours or wanted soon: a part is only stored in whole stacks no bigger than it
    spare = {k: "all" if not before.get(k) and not rest.get(k) else n for k, n in spare.items() if n > 0}
    if spare:
        ctx.log(f"inventory filling up; storing materials the next layers do not need: {spare}")
        _store(ctx, spare)
    if ctx.call("inventory")["empty_main_slots"] >= ROOM_SLOTS:
        return
    # still full: what this band does not need goes back too, later bands fetch it again. 'Carried before' is
    # not kept here: after a restart mid-build it counts the leftovers of earlier runs (and storing only ever
    # moves things into the user's own warehouse).
    totals = ctx.call("inventory")["totals"]
    spare = {k: n for k, n in totals.items() if k in mats and k not in needed and k not in skip}
    if spare:
        ctx.log(f"inventory still nearly full; storing what this layer does not need: {spare}")
        _store(ctx, spare)


def _store(ctx: JobCtx, items: dict):
    """storage.deposit, beside the build if there is no room over it. Items that do not go anywhere (the
    warehouse keeps its last free slots) are remembered, so they are not tried at every restock."""
    before = ctx.call("inventory")["totals"]
    try:
        storage.deposit(ctx, items)
    except SkillError as e:
        if e.code != "NO_SHULKER_SPOT" or _beside_build(ctx) is None:
            raise
        storage.deposit(ctx, items)
    after = ctx.call("inventory")["totals"]
    # nothing moved although a whole stack would have gone: no room. A part smaller than its stacks is no sign
    stuck = [k for k, n in items.items() if after.get(k, 0) >= before.get(k, 0)
             and (n == "all" or n >= storage._stack_max(k))]
    if stuck:
        ctx.update(cannot_store=sorted(set(ctx.progress.get("cannot_store") or []) | set(stuck)))


def _ground_of(col: list, y0: int) -> int | None:
    """The y to stand at on a column of block states (y ascending from y0): over its top solid block with only air
    above it, not on water, lava, fire, cactus or magma; None if there is none."""
    solid = [i for i, st in enumerate(col) if not st.startswith(("minecraft:air", "minecraft:water",
                                                                 "minecraft:lava", "?"))]
    if not solid or any(not st.startswith("minecraft:air") for st in col[solid[-1] + 1:]):
        return None
    if any(h in col[solid[-1]] for h in ("water", "lava", "fire", "cactus", "magma")):
        return None
    return y0 + solid[-1] + 1


BLOCKS_MAX = 4096     # the bridge's limit on one `blocks` read
GROUND_BELOW = 24     # how far under the build's base _ground_round looks for ground


def _ground_round(ctx: JobCtx, footprint: tuple, ay: int, by: int, here, others=()) -> list:
    """Open ground round the build, nearest first: [x, gy, z] cells on the ring 2.5 beyond its edges, no
    higher than the build's base and one block."""
    min_x, max_x, min_z, max_z = footprint
    ring = [(math.floor(x), math.floor(z)) for x, z in _ring(footprint, here, others)]
    # deep enough for a build raised over the ground
    y0 = ay - GROUND_BELOW
    ny = by + 2 - y0 + 1
    found = {}
    span = max(1, BLOCKS_MAX // ny)      # a read is at most BLOCKS_MAX blocks a strip per side, read in pieces along it, only where ring cells are
    for x1, z1, x2, z2 in ((min_x - 3, min_z - 3, min_x - 3, max_z + 3), (max_x + 3, min_z - 3, max_x + 3, max_z + 3),
                           (min_x - 2, min_z - 3, max_x + 2, min_z - 3), (min_x - 2, max_z + 3, max_x + 2, max_z + 3)):
        mine = [c for c in ring if x1 <= c[0] <= x2 and z1 <= c[1] <= z2]
        along = 0 if x1 == x2 else 1     # the strip runs along z (0) or along x (1)
        while mine:
            a = min(c[1 - along] for c in mine)
            part = [c for c in mine if c[1 - along] < a + span]
            mine = [c for c in mine if c[1 - along] >= a + span]
            b = max(c[1 - along] for c in part)
            px1, pz1, px2, pz2 = (x1, a, x2, b) if along == 0 else (a, z1, b, z2)
            r = ctx.call("blocks", x1=px1, y1=y0, z1=pz1, x2=px2, y2=by + 2, z2=pz2)
            nx, nz = px2 - px1 + 1, pz2 - pz1 + 1
            for x, z in part:
                col = [r["palette"][r["data"][(j * nz + z - pz1) * nx + x - px1]] for j in range(ny)]
                gy = _ground_of(col, y0)
                if gy is not None and gy <= ay + 1:
                    found[(x, z)] = [x, gy, z]
    return [found[c] for c in ring if c in found]


def _beside_build(ctx: JobCtx) -> list | None:
    """Fly out of the build's footprint and down onto open ground beside it: whichever spot round it is quickest
    to reach, over the top of the build or round it, never through it. Returns where we stand, or None if no side
    has open ground."""
    (ax, ay, az), (bx, by, bz) = ctx.progress["min"], ctx.progress["max"]
    here = ctx.call("status")["pos"]
    px, py, pz = here
    fly = storage.ENV[0].fly_command if storage.ENV else "fly"
    ground = _ground_round(ctx, (ax, bx, az, bz), ay, by, here, _other_placements(ctx))
    if not ground:
        return None
    top = by + 2.5
    k = fly_path_any(ctx, [(x + 0.5, gy + 0.1, z + 0.5) for x, gy, z in ground], fly, 0.4, top=top,
                     inside=((ax, ay, az), (bx, by, bz)))
    if k is not None:
        return ground[k]
    # no plan: over the top to the nearest, then down
    x, gy, z = ground[0]
    fly_to(ctx, px, max(py, top), pz, fly, tol=0.8)
    fly_to(ctx, x + 0.5, top, z + 0.5, fly, tol=0.8)
    fly_to(ctx, x + 0.5, gy + 0.1, z + 0.5, fly, tol=0.4)
    return [x, gy, z]


def _restock_here(ctx: JobCtx, name, band, cells, needed: dict):
    """Restock for what a band still needs. When it does not all fit in the inventory, take what the route
    needs next (cells in route order) and share the remaining slots out among the materials."""
    needed = _live_coral(needed)
    inv = ctx.call("inventory")
    budget = storage.free_budget(inv)
    if budget < 1:
        raise SkillError("INVENTORY_FULL", "no inventory room to restock (one slot stays free for the shulker "
                         "box); deposit what this build does not need", {"needed": needed}, blocked=True)
    cell_needs = (_verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False,
                          **box).get("needed_items", {}) for _, _, box in cells)
    # a little extra: a count that comes out exactly even costs a whole restock round when the printer
    # uses a few more than verify counted
    exact = dict(needed)
    needed = {k: n + math.ceil(n * RESTOCK_MARGIN) for k, n in needed.items()}
    # Reserve space for other materials needed by this segment.
    if any((inv.get("in_shulkers") or {}).get(k, 0) < n - inv["totals"].get(k, 0) for k, n in needed.items()):
        budget = max(1, budget - 1)
    target = storage.plan_restock(needed, inv["totals"], budget, cell_needs)
    if any(target.get(k, 0) < n for k, n in needed.items()):
        ctx.log(f"not everything fits in the inventory ({budget} free slots): taking {target} for now")
    elif (ahead := ctx.progress.get("lookahead")) and ahead["left"] > 0:
        # extend: the boxes opened now also stock the next segments, as far as the free slots go one
        # slot short of the estimate: filled right up to it, every restock ended "inventory full"
        target = storage.fill_ahead(target, inv["totals"], budget - 1, ahead["per_unit"], ahead["left"])
    try:
        try:
            _restock_into_hotbar(ctx, target, needed)
        except SkillError as e:
            if e.code != "MISSING_MATERIALS" or exact == needed:
                raise
            # the margin asked for more than exists anywhere: the exact amount is all the layer
            # needs. Its "inventory full" goes the same way as the first try's: a layer needing
            # more than fits blocked there
            ctx.log("not enough for the extra margin; restocking just what this layer needs")
            needed = exact
            target = storage.plan_restock(exact, inv["totals"], budget, cell_needs)
            _restock_into_hotbar(ctx, target, exact)
    except SkillError as e:
        if e.code != "INVENTORY_FULL":
            raise
        # the target also shares out spare slots, and the slot estimate can be a little off: when
        # this round did bring materials, build with them and restock again later
        loose = ctx.call("inventory")["totals"]
        if any(loose.get(k, 0) > inv["totals"].get(k, 0) for k in needed):
            ctx.log("inventory full before the whole planned amount was taken; building with what fits")
            _arrange_hotbar(ctx, needed)
            return
        # what the agent did by hand: store loose build materials beyond what this layer needs, then
        # try once more
        materials = set(needed) | set(ctx.progress.get("materials_before") or {}) |             set(ctx.progress.get("task_materials_before") or {})
        surplus = {k: ("all" if target.get(k, 0) == 0 else loose[k] - target[k]) for k in materials
                   if loose.get(k, 0) > target.get(k, 0) and (target.get(k, 0) == 0 or loose[k] - target[k] >= 64)}
        if not surplus:
            raise
        ctx.log(f"inventory full while restocking; storing surplus {surplus} and trying again")
        storage.deposit(ctx, surplus)
        _restock_into_hotbar(ctx, target, needed)


def _restock_into_hotbar(ctx: JobCtx, target, needed):
    storage.restock(ctx, target)
    _arrange_hotbar(ctx, needed)


def _arrange_hotbar(ctx: JobCtx, needed):
    materials = set(needed) | set(ctx.progress.get("materials_before") or {}) |         set(ctx.progress.get("task_materials_before") or {})
    if moved := storage.arrange_hotbar(ctx, materials, needed if isinstance(needed, dict) else None):
        ctx.log(f"put {moved} build materials into the hotbar for the printer")


def _verify(ctx: JobCtx, *, allow_unloaded=False, **params) -> dict:
    """lit_verify that ignores volatile properties (redstone power, neighbour connections, growth...) and leaves
    what the printer cannot do (fluids, waterlogging, composter levels) to later stages as "deferred". During a
    staged build, the current stage's held-back blocks are deferred too, and the water stage counts water sources."""
    if storage.ENV:
        params.setdefault("ignore_props", storage.ENV[0].volatile_props)
    params.setdefault("defer", True)
    params.setdefault("build_states", True)
    stage = getattr(ctx, "progress", {}).get("stage") or {}
    # blocks no item places (an extended piston's head, fire) would keep their layer unfinished forever
    params["exclude"] = list(params.get("exclude", stage.get("exclude") or [])) + list(NO_ITEM_BLOCKS)
    if stage.get("fluids"):
        params.setdefault("fluids", True)
    region = _build_region(ctx)
    whole_region = region and "x1" not in params
    if region:
        clip = _region_clip(region)
        for low, high in (("x1", "x2"), ("z1", "z2")):
            params[low] = max(clip[low], params.get(low, clip[low]))
            params[high] = min(clip[high], params.get(high, clip[high]))
        if params["x1"] > params["x2"] or params["z1"] > params["z2"]:
            raise SkillError("BUILD_CHANGED", "verification falls outside the active region", blocked=True)
        params["check_margin"] = bool(whole_region)
        params["placement_identity"] = ctx.progress["build_regions"]["placement"]
        if whole_region:
            params["expected_counts"] = True
    try:
        result = ctx.call("lit_verify", **params)
    except BridgeError as e:
        if region and e.code in ("BUILD_CHANGED", "NO_PLACEMENT"):
            raise SkillError("BUILD_CHANGED", e.message, blocked=True) from e
        raise
    if not region:
        return result
    if result["unloaded"] or result.get("unloaded_margin"):
        if not allow_unloaded:
            _region_unloaded(ctx, "world or projection chunks went out of view")
        return result
    if whole_region:
        planned = ctx.progress["build_regions"].get("expected_by_y")
        if planned is not None:
            lo = params.get("y_min", region["min"][1])
            hi = params.get("y_max", region["max"][1])
            wanted = {y: n for y, n in planned[str(region["region_id"])].items() if lo <= int(y) <= hi}
            if result.get("expected_by_y") != wanted:
                raise SkillError("PROJECTION_INCOMPLETE", "the loaded projection differs from its preflight",
                                 {"region": region["region_id"], "y_min": lo, "y_max": hi}, blocked=True)
    return result


def _region_unloaded(ctx, message):
    region = _build_region(ctx)
    raise SkillError("REGION_UNLOADED", message,
                     {"region": region["region_id"], "layer_y": ctx.progress.get("layer_y"),
                      **_region_clip(region)}, blocked=True)


def _start_printer(ctx, band):
    region = _build_region(ctx)
    params = {"mode": "printer"}
    if region:
        params["scope"] = {**_region_clip(region), "y_min": band[0], "y_max": band[1],
                           "placement": ctx.progress["build_regions"]["placement"]}
        if _world_identity(ctx) != ctx.progress["build_regions"]["world"]:
            raise SkillError("BUILD_CHANGED", "the world changed during the build", blocked=True)
    try:
        ctx.call("printer_start", **params)
    except BridgeError as e:
        if region and e.code == "REGION_UNLOADED":
            _region_unloaded(ctx, e.message)
        if region and e.code in ("BUILD_CHANGED", "BRIDGE_UPGRADE_REQUIRED"):
            raise SkillError(e.code, e.message, blocked=True) from e
        raise


NO_ITEM_BLOCKS = ("minecraft:piston_head", "minecraft:moving_piston", "minecraft:fire", "minecraft:soul_fire",
                  "minecraft:nether_portal", "minecraft:end_portal", "minecraft:end_gateway")

# Printer options the stages change; their values before the job are put back when it ends.
STAGE_OPTIONS = ("printSkip", "printSkipList", "printIceForWater", "printSafelyObserver", "printReplaceCoral")


def _plan_stages(ctx: JobCtx, pl: dict, stages: str, stage_power: bool | None = None) -> list[dict]:
    """Plan the order of printed layers, fluids and delayed power sources while targets remain accessible."""
    if stages == "off" or not storage.ENV:
        if ctx.progress.get("redstone_checks") is False:
            return [{"name": "blocks", "printer": {"printSafelyObserver": "false"}}]
        return [{"name": "blocks"}]
    settings = storage.ENV[0]
    # An older bridge mod reads list options as null and ignores verify's exclude/fluids: stages would print
    # nothing new and sweep forever, so build in one go there.
    if not isinstance(ctx.call("printer_config", names=["printSkipList"]).get("printSkipList"), list):
        ctx.log("the bridge mod is too old for staged builds (install the new one); building in one stage")
        return [{"name": "blocks"}]
    if (info := ctx.progress.get("stage_info")) is None:
        try:
            from . import litematic
            counts = litematic.block_counts(str(Path(ctx.call("lit_schematics")["base_dir"]) / pl["file"]))
        except Exception as e:               # unreadable file: build in one go, as before
            ctx.log(f"could not read {pl.get('file')} to plan build stages ({e}); building in one stage")
            counts = {}
        power = settings.stage_power if stage_power is None else bool(stage_power)
        info = {"staged": [b for b in settings.staged_blocks if counts.get(b)] if power else [],
                "water_sources": counts.get("minecraft:water#source", 0),
                "waterlogged": counts.get("#waterlogged", 0),
                "lava": counts.get("minecraft:lava#source", 0) + counts.get("minecraft:lava_cauldron", 0),
                "dead_coral": any(_dead_coral(b) for b in counts)}
        ctx.update(stage_info=info)
    stage = {"name": "machine"}
    fast = ctx.progress.get("redstone_checks") is False
    if fast:     # observers printed straight away, power sources too
        stage["printer"] = {"printSafelyObserver": "false"}
    if info["staged"] and not fast:
        skip = sorted(set(info["staged"]) | {b.replace("wall_", "") for b in info["staged"]})  # items too
        stage.update(printer={"printSkip": "true", "printSkipList": skip}, exclude=info["staged"], lag=True)
    if info["water_sources"] and settings.water_stage:
        stage["water"] = True
    if info.get("waterlogged") and settings.water_stage:
        stage["waterlog"] = True
    if info.get("lava") and settings.water_stage:
        stage["lava"] = True
    if info.get("dead_coral"):    # placed live; out of water it dies by itself (the printer's own option)
        stage.setdefault("printer", {})["printReplaceCoral"] = "true"
    if not set(stage) - {"name", "printer"}:
        stage["name"] = "blocks"
    return [stage]


def _apply_stage(ctx: JobCtx, stage: dict):
    """Printer options for this stage: the saved originals, with the stage's own values on top."""
    if not ctx.progress.get("printer_saved"):   # kept across resumes, so a crash mid-stage still restores these
        ctx.update(printer_saved=ctx.call("printer_config", names=list(STAGE_OPTIONS)))
    values = {**ctx.progress["printer_saved"], **(stage.get("printer") or {})}
    ctx.call("printer_set", values=values)


def _restore_printer(ctx: JobCtx):
    if saved := ctx.progress.get("printer_saved"):
        ctx.bridge.call("printer_set", values=saved)
        ctx.update(printer_saved=None)


def _missing_of(ctx: JobCtx, name: str, band: tuple[int, int], block: str, exclude=None) -> list:
    """Missing positions of one block type in a band: [x, y, z, wanted, actual]."""
    params = {} if exclude is None else {"exclude": exclude}
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=4096, count_extra=False, **params)
    return [m for m in v["samples"]["missing"] if m[3].split("[", 1)[0] == block]


BUCKETS = 4          # fetched for waterlogging when none are carried


def _store_buckets(ctx: JobCtx, lava: bool = False):
    """Put the buckets back once a band is waterlogged: they come out of the warehouse as one stack but end
    up one per slot, and filled the inventory before the next band's restock. With lava, the lava buckets
    left after a band's pours too (a slot each; the next band fetches its own)."""
    totals = ctx.call("inventory")["totals"]
    kinds = ("minecraft:bucket", "minecraft:water_bucket") + (("minecraft:lava_bucket",) if lava else ())
    items = {k: "all" for k in kinds if totals.get(k)}
    if not items or not _auto_restock() or _creative(ctx):
        return              # creative fetched none, and its water bucket never empties
    ctx.log(f"storing the buckets back: {items}")
    try:
        storage.deposit(ctx, items)
    except SkillError as e:
        if e.code != "NO_SHULKER_SPOT" or _beside_build(ctx) is None:
            raise
        storage.deposit(ctx, items)


def _open_above(ctx: JobCtx, y: int) -> bool:
    """Nothing built yet in the layer over y, inside the placement's footprint: a band can still be worked on from
    right above. Once the next layer stands, it is walled in (a resume that flew back into a finished lower
    layer got stuck inside the machine)."""
    bounds = _build_region(ctx) or ctx.progress
    (ax, _, az), (bx, by, bz) = bounds["min"], bounds["max"]
    if y + 1 > by:
        return True
    # in strips the bridge accepts
    step = max(1, BLOCKS_MAX // (bz - az + 1))
    for x1 in range(ax, bx + 1, step):
        r = ctx.call("blocks", x1=x1, y1=y + 1, z1=az, x2=min(bx, x1 + step - 1), y2=y + 1, z2=bz)
        if _build_region(ctx) and "?unloaded" in r["palette"]:
            _region_unloaded(ctx, "headroom is outside loaded chunks")
        if not all(st.startswith(("minecraft:air", "minecraft:torch", "minecraft:soul_torch", "minecraft:wall_torch"))
                   for st in r["palette"]):
            return False
    return True


BLOCKS_MAX = 4096       # the most blocks one bridge query returns


LOAD_WAIT = 30.0        # seconds to wait for a band's chunks, before and after flying over the build


def _await_loaded(ctx: JobCtx, name, band, pl, fly_command, **options) -> dict:
    """Wait for a complete band or region view, relocate when necessary, and block the job if coverage stays
    incomplete."""
    options.setdefault("samples", 4096)
    options.setdefault("count_extra", False)
    region = _build_region(ctx)
    for attempt in range(2):
        if attempt or region:
            (ax, _, az), (bx, by, bz) = pl["min"], pl["max"]
            cx, cz = (ax + bx) / 2 + 0.5, (az + bz) / 2 + 0.5
            ctx.log(f"layer {_label(band)}: chunks still not loaded; flying over the build")
            ensure_flying(ctx, fly_command)
            height = by + 3
            if region:
                px, py, pz = ctx.call("status")["pos"]
                height = max(py, band[1] + 3)
                if py < height:
                    _approach_from_outside(ctx, fly_command, _footprint(ctx.progress), band[0], height)
                    px, py, pz = ctx.call("status")["pos"]
                    if py < height - HOVER_TOL:
                        fly_to(ctx, px, height, pz, fly_command)
                step = ctx.progress["build_regions"].get("flight_step", 64)
                hops = max(1, math.ceil(math.dist((px, pz), (cx, cz)) / step))
                for n in range(1, hops + 1):
                    fly_to(ctx, px + (cx - px) * n / hops, height, pz + (cz - pz) * n / hops, fly_command)
            else:
                fly_to(ctx, cx, height, cz, fly_command)
        else:
            ctx.log(f"layer {_label(band)}: part of it is not loaded yet; waiting for the chunks")
        end = time.monotonic() + LOAD_WAIT
        while True:
            v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], allow_unloaded=True, **options)
            if not v["unloaded"] and not v.get("unloaded_margin"):
                return v
            if time.monotonic() >= end:
                break
            ctx.sleep(2.0)
        if region:
            _region_unloaded(ctx, f"{v['unloaded']} positions and {v.get('unloaded_margin', 0)} border chunks "
                                  f"still unloaded from the centre after {LOAD_WAIT:.0f} s")
    raise SkillError("UNLOADED", f"layer {_label(band)}: {v['unloaded']} blocks still not loaded after "
                     f"{2 * LOAD_WAIT:.0f} s, even over the build", {"layer_y": band[0]}, blocked=True)


def _covered(ctx: JobCtx, name, band, incomplete: list):
    """A band left unfinished that the next layer now covers: report what is left, never fly in for it."""
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=20, count_extra=False)
    left = [s[:4] for s in v["samples"]["missing"] + v["samples"]["wrong"]]
    ctx.log(f"layer {_label(band)}: {_todo(v)} blocks left, but the layer above already stands; not flying in")
    _record_incomplete(ctx, incomplete, {"y": band[0], "covered": True, "todo": _todo(v), "left": left})


def _final_waterlog(ctx: JobCtx, name, pl, fly_command, geometry, incomplete):
    """Water what the bands left dry because it only came right later: rails sloping up to the layer above,
    bent by then."""
    from . import fluids
    left = fluids._targets(ctx, name)
    if not left:
        return
    ctx.log(f"{len(left)} blocks still to waterlog now that the layers above stand")
    totals = ctx.call("inventory")["totals"]
    if not totals.get("minecraft:bucket") and not totals.get("minecraft:water_bucket") and _auto_restock():
        cells = _cells(pl["min"][0], pl["max"][0], pl["min"][2], pl["max"][2], *geometry)
        _restock_for(ctx, name, (pl["min"][1], pl["max"][1]), cells, {"minecraft:bucket": BUCKETS})
    r = fluids.waterlog(ctx, name, pl, fly_command)
    if r.get("unreachable_count"):
        _record_incomplete(ctx, incomplete, {"waterlog_unreachable": r["unreachable"], "count": r["unreachable_count"]})
    _store_buckets(ctx)


def _finish_band(ctx: JobCtx, band, f: dict):
    """What a printed band still needs before the next one covers it: water sources, waterlogging, then lava."""
    stage = f["stage"]
    if not (stage.get("water") or stage.get("waterlog") or stage.get("lava")) or not _open_above(ctx, band[1]):
        return
    hover_y = band[1] + f["hover"]
    pl = f["pl"]
    cells = _cells(pl["min"][0], pl["max"][0], pl["min"][2], pl["max"][2], *f["geometry"])
    if stage.get("water"):
        _water_pass(ctx, f["name"], band, cells, hover_y, f["fly_command"], f["passes"], f["incomplete"])
    if stage.get("waterlog"):
        from . import fluids
        if fluids._targets(ctx, f["name"], band) and _auto_restock():
            totals = ctx.call("inventory")["totals"]
            if not totals.get("minecraft:bucket") and not totals.get("minecraft:water_bucket"):
                ctx.log(f"layer {_label(band)}: blocks to waterlog and no bucket on hand; restocking")
                _restock_for(ctx, f["name"], band, cells, {"minecraft:bucket": BUCKETS})
        r = fluids.waterlog(ctx, f["name"], pl, f["fly_command"], band=band)
        if r["waterlogged"]:
            total = (ctx.progress.get("waterlog") or {}).get("waterlogged", 0) + r["waterlogged"]
            ctx.update(waterlog={"waterlogged": total})
        if r.get("unreachable_count"):
            _record_incomplete(ctx, f["incomplete"], {"y": band[0], "waterlog_unreachable": r["unreachable"]})
        _store_buckets(ctx)
    if stage.get("lava"):
        _lava_pass(ctx, f["name"], band, cells, pl, f["fly_command"], f["incomplete"])


LAVA_WALLS = ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1), (0, -1, 0))   # lava never flows up
OPEN = ("minecraft:air", "minecraft:cave_air", "minecraft:water", "minecraft:lava")
LAVA_ROUNDS = 8          # restocks of lava buckets in one layer's lava pass


def _lava_targets(ctx: JobCtx, name, band) -> list:
    """Lava sources still air and lava cauldrons still empty in the band: [x, y, z, wanted, actual]."""
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=4096, count_extra=False, exclude=[],
                fluids=False)
    out = []
    for d in (v.get("samples") or {}).get("deferred", []):
        want, have = d[3], d[4] or ""
        if want.startswith("minecraft:lava[") and "level=0" in want and have.startswith(OPEN[:2]):
            out.append(d)
        elif want.startswith("minecraft:lava_cauldron") and have.startswith("minecraft:cauldron"):
            out.append(d)
    return out


def _lava_walled(ctx: JobCtx, layout, pos) -> str | None:
    """None when every side and the block below stand as the schematic wants, so poured lava stays put; else
    why not."""
    for dx, dy, dz in LAVA_WALLS:
        n = (pos[0] + dx, pos[1] + dy, pos[2] + dz)
        want, have = layout(n), storage._block_at(ctx, n)
        if want.startswith(OPEN):
            return f"the schematic leaves {list(n)} open ({want}): the lava would run out"
        if have.split("[", 1)[0] != want.split("[", 1)[0]:
            return f"{list(n)} is {have}, not yet {want}"
    return None


def _lava_pass(ctx: JobCtx, name, band, cells, pl, fly_command, incomplete: list):
    """A band's lava: sources poured from a lava bucket onto the top of the block below (the bucket pours into
    the block beside the face its ray meets, so only the top face will do), cauldrons filled by using the bucket
    on them. A source waits until its sides and the block below stand, or the lava would run out. Survival
    empties a bucket per pour (they come from the warehouse, or the user puts them in); creative keeps it full."""
    todo = _lava_targets(ctx, name, band)
    if not todo:
        return
    label, layout = _label(band), _layout(ctx)
    ready, left = [], []
    for t in todo:
        why = None if t[3].startswith("minecraft:lava_cauldron") else _lava_walled(ctx, layout, tuple(t[:3]))
        (left if why else ready).append({"pos": t[:3], "block": t[3], "reason": why} if why else t)
    creative = _creative(ctx)
    want = 1 if creative else len(ready)
    have = len(_lava_buckets(ctx))
    if ready and have < want and _auto_restock() and not creative:
        ctx.log(f"layer {label}: {len(ready)} lava to pour, {have} lava buckets on hand; restocking")
        try:
            _restock_for(ctx, name, band, cells, {"minecraft:lava_bucket": want - have})
        except SkillError as e:
            if e.code != "MISSING_MATERIALS":
                raise
            ctx.log(f"layer {label}: the warehouse has too few lava buckets ({e})")
        have = len(_lava_buckets(ctx))
    if ready and not have:
        raise SkillError("NO_LAVA_BUCKET", f"layer {label}: {len(ready)} lava to pour and no lava bucket on hand: "
                         f"put {want} lava bucket(s) in the inventory, then resume", {"lava": len(ready)},
                         blocked=True)
    if ready:
        ctx.log(f"layer {label}: pouring {len(ready)} lava")
        ctx.call("printer_stop")
    from . import fluids
    poured = rounds = 0
    while ready:
        ctx.checkpoint()
        slots = _lava_buckets(ctx)
        if not slots:
            # a lava bucket takes a slot of its own: with a few free, a restock brings a few
            if creative or not _auto_restock() or rounds >= LAVA_ROUNDS:
                break
            rounds += 1
            ctx.log(f"layer {label}: out of lava buckets, {len(ready)} to go; restocking (round {rounds})")
            _store_buckets(ctx)
            try:
                _restock_for(ctx, name, band, cells, {"minecraft:lava_bucket": len(ready)})
            except SkillError as e:
                if e.code != "MISSING_MATERIALS":
                    raise
                break
            if not _lava_buckets(ctx):
                break
            continue
        px, _, pz = ctx.call("status")["pos"]
        t = min(ready, key=lambda t: (t[0] + 0.5 - px) ** 2 + (t[2] + 0.5 - pz) ** 2)
        ready.remove(t)
        x, y, z = t[:3]
        if fluids._held(ctx) != "minecraft:lava_bucket":
            fluids._hold(ctx, slots[0]["slot"])
        cauldron = t[3].startswith("minecraft:lava_cauldron")
        try:
            if cauldron:
                if _go_reach(ctx, (x, y, z), pl, fly_command) is None:
                    left.append({"pos": t[:3], "block": t[3], "reason": "no spot within reach"})
                    continue
                ctx.call("use_block", x=x, y=y, z=z, face="up")
                r = {}
            else:
                r = fluids._go_use(ctx, [x, y - 1, z], "none", fly_command, face="up")
        except BridgeError as e:
            left.append({"pos": t[:3], "block": t[3], "reason": f"bucket: {e.code}"})
            continue
        if r is None:
            left.append({"pos": t[:3], "block": t[3], "reason": "no spot from which the bucket meets the top below"})
            continue
        st = fluids._settled(ctx, (x, y, z), "minecraft:lava")
        if st.startswith("minecraft:lava"):
            poured += 1
        else:
            left.append({"pos": t[:3], "block": t[3], "reason": f"came out as {st}"})
    left += [{"pos": t[:3], "block": t[3], "reason": "no lava bucket left"} for t in ready]
    if poured:
        ctx.log(f"layer {label}: poured {poured} lava")
    if left:
        ctx.log(f"layer {label}: {len(left)} lava left for the user: {left[:3]}")
        _record_incomplete(ctx, incomplete, {"y": band[0], "lava_left": left[:20], "lava_left_count": len(left)})
    _store_buckets(ctx, lava=True)


def _lava_buckets(ctx: JobCtx) -> list:
    return [s for s in ctx.call("inventory")["slots"] if s.get("id") == "minecraft:lava_bucket" and s["slot"] < 36]


def _water_pass(ctx: JobCtx, name, band, cells, hover_y, fly_command, passes, incomplete: list):
    """A band's water sources: the printer places ice there and breaks it (only in survival does broken ice turn
    into water). Verify counts missing sources as work only while the stage says fluids."""
    stage = ctx.progress.get("stage") or {}
    ctx.update(stage={**stage, "fluids": True})
    try:
        v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
        ice = v["needed_items"].get("minecraft:ice", 0)
        if not ice:
            return
        label = _label(band)
        if _creative(ctx):
            left = _pour_sources(ctx, name, band, hover_y, fly_command)
            if left:
                ctx.log(f"layer {label}: {left} water sources did not form")
                _record_incomplete(ctx, incomplete, {"y": band[0], "water_sources_left": left})
            return
        short, _ = _shortfall(ctx, {"minecraft:ice": ice})
        if short and _auto_restock():
            ctx.log(f"layer {label}: {ice} water sources need ice, restocking")
            _restock_for(ctx, name, band, cells, {"minecraft:ice": ice})
        ctx.log(f"layer {label}: placing {ice} water sources (ice the printer breaks)")
        ctx.call("printer_set", values={"printIceForWater": "true"})
        if band[0] == band[1]:
            ctx.call("lit_layer", mode="single", value=band[0])
        else:
            ctx.call("lit_layer", mode="range", min=band[0], max=band[1])
        try:
            v = _print_layer(ctx, name, band, cells, hover_y, fly_command, *passes)
        finally:
            saved = (ctx.progress.get("printer_saved") or {}).get("printIceForWater") or "false"
            ctx.call("printer_set", values={"printIceForWater": saved})
        if _break_ice(ctx, name, band, hover_y, fly_command):
            v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
        left = v["needed_items"].get("minecraft:ice", 0)
        if left:
            ctx.log(f"layer {label}: {left} water sources did not form")
            _record_incomplete(ctx, incomplete, {"y": band[0], "water_sources_left": left})
    finally:
        ctx.update(stage=stage)


TOOLS = ("pickaxe", "_axe", "shovel", "hoe", "sword", "shears", "mace", "spear", "trident")


def _pour_sources(ctx: JobCtx, name, band, hover_y, fly_command) -> int:
    """Creative: broken ice leaves air there (only survival turns it into water), but a water bucket never
    empties. Pour each source from right above it onto the top of the block below, which puts the water in the
    source's own block. A waterloggable block below would take the water itself: those are left. Returns how
    many sources are still missing."""
    from . import fluids
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=4096, count_extra=False)
    todo = [t for t in v["samples"]["missing"] if t[3].startswith("minecraft:water")
            and t[4].startswith(("minecraft:air", "minecraft:ice"))]
    if not todo:
        return v["needed_items"].get("minecraft:ice", 0)
    full = fluids._slots(ctx, "minecraft:water_bucket")
    if not full:
        raise SkillError("NO_BUCKET", f"{len(todo)} water sources to pour: put a water bucket in the inventory "
                         "(creative pours it without emptying it)", {"sources": len(todo)}, blocked=True)
    ctx.log(f"layer {_label(band)}: pouring {len(todo)} water sources from a bucket (creative)")
    ctx.call("printer_stop")
    fluids._hold(ctx, full[0]["slot"])
    while todo:
        ctx.checkpoint()
        px, _, pz = ctx.call("status")["pos"]       # nearest next: the verify order zigzagged along the slice
        t = min(todo, key=lambda t: (t[0] + 0.5 - px) ** 2 + (t[2] + 0.5 - pz) ** 2)
        todo.remove(t)
        x, y, z = t[:3]
        if t[4].startswith("minecraft:ice"):          # creative breaks it into air
            ctx.call("break_block", x=x, y=y, z=z)
            ctx.sleep(0.3)
        below = storage._block_at(ctx, (x, y - 1, z))
        if "waterlogged=" in below or below.startswith(("minecraft:air", "minecraft:water")):
            ctx.log(f"{[x, y, z]}: block below is {below}; cannot pour onto it")
            continue
        fly_to(ctx, x + 0.5, hover_y, z + 0.5, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL),
               mode="strafe")
        try:
            ctx.call("use_item_at", x=x, y=y - 1, z=z, fluid="none")
        except BridgeError as e:
            ctx.log(f"{[x, y, z]}: bucket would not reach the block below ({e.code})")
            continue
        fluids._settled(ctx, (x, y, z), "minecraft:water")
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
    return v["needed_items"].get("minecraft:ice", 0)


def _break_ice(ctx: JobCtx, name, band, hover_y, fly_command) -> int:
    """Ice the printer placed for water but left standing. Broken without silk touch, over a solid block or
    liquid, ice turns into a water source: break it with the fastest pickaxe without silk touch
    (_ice_tool), else by hand. Returns how many broke."""
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=4096, count_extra=False)
    ice = [s for s in v["samples"]["missing"] if s[3].startswith("minecraft:water") and s[4] == "minecraft:ice"]
    if not ice:
        return 0
    inv = ctx.call("inventory")
    pick, _ = _ice_tool(inv)
    swapped = None
    if pick is not None and pick["slot"] >= 9:
        # into the hotbar for the breaking, back afterwards: a slot that holds no build material if there is one
        taken = {sl["slot"]: sl["id"] for sl in inv["slots"] if sl["slot"] < 9}
        swapped = next((i for i in range(9) if i not in taken), None)
        if swapped is None:
            swapped = next((i for i in range(9) if any(t in taken[i] for t in TOOLS)), 8)
        ctx.call("inventory_swap", slot=pick["slot"], hotbar=swapped)
    if pick is not None:
        hand = pick["slot"] if swapped is None else swapped
        how = pick["id"].split(":")[-1]
    else:
        hand = next((sl["slot"] for sl in inv["slots"] if sl["slot"] < 9 and not any(t in sl["id"] for t in TOOLS)),
                    None)
        if hand is None:
            hand = next((i for i in range(9) if i not in {sl["slot"] for sl in inv["slots"]}), None)
        if hand is None:
            ctx.log(f"layer {_label(band)}: {len(ice)} ice blocks to break, but every hotbar slot holds a tool "
                    "and no pickaxe without silk touch is carried")
            return 0
        how = "hand (no pickaxe without silk touch carried: slow while flying)"
    ctx.log(f"layer {_label(band)}: breaking {len(ice)} ice blocks into water sources with {how}")
    ctx.call("printer_stop")
    ctx.call("select_slot", slot=hand)
    broke = 0
    try:
        for s in ice:
            ctx.checkpoint()
            fly_to(ctx, s[0] + 0.5, hover_y, s[2] + 0.5, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL),
                   mode="strafe")
            task = ctx.call("break_block", x=s[0], y=s[1], z=s[2])
            while True:
                ctx.sleep(0.2)
                t = ctx.call("task")
                if t.get("id") != task.get("id") or t["state"] in ("done", "failed", "cancelled"):
                    break
            r = ctx.call("blocks", x1=s[0], y1=s[1], z1=s[2], x2=s[0], y2=s[1], z2=s[2])
            broke += r["palette"][r["data"][0]].startswith("minecraft:water")
    finally:
        # the pickaxe back where it was, a pause or failure on the way too
        if swapped is not None:
            ctx.call("inventory_swap", slot=pick["slot"], hotbar=swapped)
    return broke


ICE_HARDNESS = 0.5
# base mining speed of each pickaxe tier (vanilla ToolMaterial)
PICK_SPEED = {"wooden": 2.0, "stone": 4.0, "copper": 5.0, "iron": 6.0, "diamond": 8.0, "netherite": 9.0,
              "golden": 12.0}
BREAK_GAP = 0.3       # the 5-tick pause after a block that did not break at once, plus the turn to the next one


def _ice_tool(inv: dict) -> tuple[dict | None, float]:
    """The pickaxe ice is broken with: the fastest one without silk touch (silk touch drops the ice and
    leaves no water), else none (the hand). Returns (slot or None, seconds per ice block while flying).
    Off the ground everything digs five times slower: by hand about 3.75 s an ice block, the sweep has to
    allow for that."""
    best, best_speed = None, 1.0
    # an older bridge mod does not say which tool has silk touch: the hand then, which never keeps the ice
    for sl in inv.get("slots", []) if inv.get("enchants_known") else []:
        tier = sl["id"].split(":")[-1].removesuffix("_pickaxe")
        if not sl["id"].endswith("_pickaxe") or tier not in PICK_SPEED or sl["slot"] > 35:
            continue
        ench = sl.get("enchants") or {}
        if "silk_touch" in ench:
            continue
        eff = ench.get("efficiency", 0)
        speed = PICK_SPEED[tier] + (eff * eff + 1 if eff else 0)
        if speed > best_speed:
            best, best_speed = sl, speed
    per_tick = best_speed / ICE_HARDNESS / 30 * 0.2
    if per_tick >= 1:
        return best, 0.05
    return best, math.ceil(1 / per_tick) / 20 + BREAK_GAP


# Blocks whose facing comes from where the player looks: an observer faces that way, the others back toward
# the player (read from their getStateForPlacement).
LOOK_FACING = {"minecraft:observer": False, "minecraft:dropper": True, "minecraft:dispenser": True,
               "minecraft:piston": True, "minecraft:sticky_piston": True}
OPPOSITE = {"north": "south", "south": "north", "east": "west", "west": "east", "up": "down", "down": "up"}


def _layout(ctx: JobCtx):
    from . import redstone
    return redstone.Layout(ctx.call)


def _observer_stands(ctx: JobCtx, pos) -> bool:
    r = ctx.call("blocks", x1=pos[0], y1=pos[1], z1=pos[2], x2=pos[0], y2=pos[1], z2=pos[2])
    return r["palette"][r["data"][0]].split("[", 1)[0] == "minecraft:observer"


def _safe_to_place(ctx: JobCtx, layout, pos, future_pulse: bool = True) -> tuple[bool, str]:
    """Would placing this block now set off something harmful (redstone.simulate)? What it sets off now runs
    through the world as it stands (placing an observer does not fire it). future_pulse: also an observer's own
    pulse when its watched block changes later (only while that can still happen). Returns (safe, reason).
    A build started with redstone_safety=False places without asking."""
    if getattr(ctx, "progress", {}).get("redstone_checks") is False:
        return True, ""
    from . import redstone
    now = redstone.WorldView(ctx.call, {tuple(pos): layout(pos)})
    _, r = redstone.placing_is_safe(layout, tuple(pos), now=now, future_pulse=future_pulse)
    if r["loop"]:
        return False, "it would start a clock"
    if r["harm"]:
        what, at = r["harm"][0]
        return False, f"its pulse would reach the {what} at {list(at)}"
    if r.get("unknown"):
        why, at = r["unknown"][0]
        return False, f"redstone effects are unknown: {why} at {list(at)}"
    return True, ""


def _place_exact(ctx: JobCtx, t: list, hover_y, fly_command, fly: bool = True) -> str | None:
    """Place t = [x, y, z, wanted, ...] with its exact facing from right above (fly=False: from where we stand).
    Returns None or what went wrong."""
    base = t[3].split("[", 1)[0]
    facing = _parse_state(t[3])[1].get("facing")
    look = OPPOSITE[facing] if LOOK_FACING[base] else facing
    if fly:
        fly_to(ctx, t[0] + 0.5, hover_y, t[2] + 0.5, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL),
               mode="strafe")
    try:
        r = ctx.call("place_facing", x=t[0], y=t[1], z=t[2], item=base, look=look)
    except BridgeError as e:
        return e.code
    return None if f"facing={facing}" in r.get("block", "") else f"came out {r.get('block')}"


def _leave_for_user(ctx: JobCtx, incomplete: list, band, entries: list):
    if entries:
        ctx.log(f"layer {_label(band)}: {len(entries)} left for the user: {entries[:3]}")
        _record_incomplete(ctx, incomplete, {"y": band[0], "left_for_user": entries[:20], "left_for_user_count": len(entries)})


def _exact_pass(ctx: JobCtx, name, band, hover_y, fly_command, pl, incomplete: list) -> dict | None:
    """Droppers, dispensers and pistons the printer left missing, and those blocks or observers facing the
    wrong way: placed with the exact rotation. Wrong ones are broken first; a machine layer has no power
    yet. Missing observers are left to _settle_observers, once the blocks they watch may have reached
    their final state. Each placement is checked first: placing a block is itself a change other observers
    may see."""
    from . import dismantle
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=4096, count_extra=False)
    base = lambda st: st.split("[", 1)[0]
    # only what is on hand: the rest comes with the next restock and the printer
    loose = ctx.call("inventory")["totals"]
    targets = [s for s in v["samples"]["missing"] if base(s[3]) in LOOK_FACING and base(s[3]) != "minecraft:observer"
               and loose.get(base(s[3]), 0)]
    wrong = [s for s in v["samples"]["wrong"] if base(s[3]) in LOOK_FACING and base(s[4]) == base(s[3])
             and loose.get(base(s[3]), 0)]
    if not targets and not wrong:
        return None
    layout, left, todo = _layout(ctx), [], []
    for t in targets + wrong:
        if t in wrong and _build_region(ctx) and (_is_redstone(t[3]) or _is_redstone(t[4])):
            left.append({"pos": t[:3], "block": t[3], "reason": "redstone-related block differs; left for the user"})
            continue
        if t in wrong and (why := _repair_reason(ctx, t[:3])):
            left.append({"pos": t[:3], "block": t[3], "reason": why})
            continue
        ok, why = _safe_to_place(ctx, layout, tuple(t[:3]))
        (todo if ok else left).append(t if ok else {"pos": t[:3], "block": t[3], "reason": why})
    label = _label(band)
    ctx.call("printer_stop")
    breaking = [t for t in todo if t in wrong]
    if breaking:
        started = time.time()
        guard = {}
        for w in breaking:
            fly_to(ctx, w[0] + 0.5, hover_y, w[2] + 0.5, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL),
                   mode="strafe")
            dismantle._break_many(ctx, [w], guard=guard, veto=_hopper_veto(ctx),
                                  reach=_reacher(ctx, pl, fly_command))
        dismantle._collect_drops(ctx, (pl["min"], pl["max"]), band[0], started, fly_command, settle=0.3)
        _put_back(ctx, guard, pl, fly_command, band)
        held = {tuple(b["pos"]) for b in guard.get("blocked", [])}
        left += [{"pos": t[:3], "block": t[3], "reason": next(b["reason"] for b in guard["blocked"]
                                                               if tuple(b["pos"]) == tuple(t[:3]))}
                 for t in todo if tuple(t[:3]) in held]
        todo = [t for t in todo if tuple(t[:3]) not in held]
    if todo:
        ctx.log(f"layer {label}: placing {len(todo)} observers/droppers/pistons with an exact facing "
                f"({len(breaking)} broken first)")
    failed = []
    for t in todo:
        ctx.checkpoint()
        err = _place_exact(ctx, t, hover_y, fly_command)
        if err == "UNKNOWN_METHOD":       # an older bridge mod
            ctx.log("the bridge mod cannot place with an exact facing yet (install the new one)")
            if breaking:
                _put_back(ctx, guard, pl, fly_command, band, key="riders")
            return None
        if err:
            failed.append({"pos": t[:3], "want": t[3], "error": err})
    if failed:
        ctx.log(f"layer {label}: {len(failed)} could not be placed with the right facing: {failed[:5]}")
    if breaking:
        _put_back(ctx, guard, pl, fly_command, band, key="riders")
    _leave_for_user(ctx, incomplete, band, left)
    return _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)


def _settle_observers(ctx: JobCtx, name, band, hover_y, fly_command, incomplete: list):
    """Observers the printer's safe placement held back in a band: it waits for the block an observer watches to
    reach its schematic state, which often comes only with the layer above (a note block or rail powered from
    dust there) or the band's power sources. Both are in now, and the band is still reachable from above for the
    last time (the next band covers it). So: let the printer try again; then place what is left with the exact
    facing if its watched block is final (no pulse will follow) or what its pulse sets off is harmless
    (redstone.simulate); leave the rest for the user, with the reason."""
    from . import redstone
    held = _missing_of(ctx, name, band, "minecraft:observer", exclude=[])
    if not held:
        return
    label = _label(band)
    layout = _layout(ctx)

    def watched_final(t, exact: bool = False) -> bool:
        """The watched block stands in its schematic state. exact=False: a property that never changes by
        itself may differ."""
        pos = tuple(t[:3])
        watched = redstone._add(pos, redstone.DIRS[redstone._prop(t[3], "facing")])
        r = ctx.call("blocks", x1=watched[0], y1=watched[1], z1=watched[2], x2=watched[0], y2=watched[1],
                     z2=watched[2])
        have, want = r["palette"][r["data"][0]], layout(watched)
        if have == want or exact:
            return have == want
        (hn, hp), (wn, wp) = _parse_state(have), _parse_state(want)
        return hn == wn and {k: v for k, v in hp.items() if k not in STILL_PROPS} == \
            {k: v for k, v in wp.items() if k not in STILL_PROPS}

    # The printer places a held-back observer only once the block it watches is in its schematic state: asking it
    # again for the others only waits out POWER_WAIT each (about 58 s over three layers of a 64-core slice). One
    # whose watched block differs only in a still property is placed with the exact facing below instead.
    retry = [t for t in held if watched_final(t, exact=True)]
    ctx.log(f"layer {label}: {len(held)} observers held back by safe placement; "
            f"{len(retry)} watch a block that is final now, printer tries those again")
    ctx.call("printer_stop")
    if band[0] == band[1]:
        ctx.call("lit_layer", mode="single", value=band[0])
    else:
        ctx.call("lit_layer", mode="range", min=band[0], max=band[1])
    for t in retry:
        ctx.checkpoint()
        fly_to(ctx, t[0] + 0.5, hover_y, t[2] + 0.5, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL),
               mode="strafe")
        _start_printer(ctx, (t[1], t[1]))
        end = time.time() + POWER_WAIT
        while not _placed(ctx, t) and time.time() < end:
            ctx.sleep(0.25)
        ctx.call("printer_stop")
    held = [t for t in held if not _placed(ctx, t)]
    left, placed = [], 0
    for t in held:
        pos = tuple(t[:3])
        final = watched_final(t)
        ok, why = _safe_to_place(ctx, layout, pos, future_pulse=not final)
        if not ok:
            left.append({"pos": t[:3], "block": t[3], "reason": why})
            continue
        err = _place_exact(ctx, t, hover_y, fly_command)
        if err:
            left.append({"pos": t[:3], "block": t[3], "reason": f"placing failed: {err}"})
        else:
            placed += 1
    if placed:
        ctx.log(f"layer {label}: placed {placed} held-back observers whose pulse is harmless")
    _leave_for_user(ctx, incomplete, band, left)


STILL_PROPS = ("instrument",)   # differ from the schematic harmlessly and never change by themselves
POWER_WAIT = 4.0     # seconds the printer gets to place a power source from right above it
FINAL_ROUNDS = 4     # end-of-build passes over what is left, until one places nothing


def _final_pass(ctx: JobCtx, name, pl, fly_command) -> dict:
    """Once every layer stands, go back for what is left: blocks held back because placing them then would have
    set something off, and blocks that could not stand yet (dust whose support came later). Each is checked
    against the world as it is at that moment (redstone.placing_is_safe), placing an observer does not fire it,
    and the build is done so no later pulse is counted. Order matters (the user's example: the dust over an
    upward observer first, its pulse goes into the air where the observer below will stand; that observer
    after it fires nothing): everything else first, observers last, each from the top layer down. Reached from
    right above when the column over it is open, otherwise from beside the build at the same height."""
    from . import redstone
    layout = _layout(ctx)
    placed, left, done = set(), {}, set()     # done: came out wrong once; placing it again comes out the same
    ctx.call("printer_stop")
    ctx.call("printer_set", values={"printSkip": "false"})    # held-back power sources are placed here too
    try:
        _restock_final(ctx, name, pl)
        rounds, limit = 0, FINAL_ROUNDS
        while rounds < limit:
            rounds += 1
            v = _verify(ctx, name=name, samples=4096, count_extra=False, exclude=[])
            for t in v["samples"]["wrong"]:
                pos = tuple(t[:3])
                if _wall_fan_for_floor(t) and pos not in done:
                    done.add(pos)               # once: a fan redone and still wrong comes out the same again
                    if why := _fix_floor_fan(ctx, t, fly_command):
                        left[pos] = {"pos": t[:3], "block": t[3], "reason": why}
                    else:
                        placed.add(pos)
            todo = [t for t in v["samples"]["missing"]] + [t for t in v["samples"]["wrong"]
                                                            if not _printer_gap(t[3], t[4])
                                                            and not _rail_shape_only(t[3], t[4])
                                                            and not _wall_fan_for_floor(t)]
            if not todo:
                break
            # top layer down, and along the build within a layer (x, then z) to keep the flights short
            todo.sort(key=lambda t: (t[3].startswith("minecraft:observer"), -t[1], t[0], t[2]))
            if rounds == 1:
                ctx.log(f"end of build: {len(todo)} blocks left; placing what is safe now, observers last")
                limit += sum(t[3].startswith("minecraft:observer") for t in todo)
            progress = False
            loose = ctx.call("inventory")["totals"]
            for t in todo:
                ctx.checkpoint()
                pos = tuple(t[:3])
                if pos in done:
                    continue
                if _stands(ctx, t):         # the printer, there for a neighbour, placed it too
                    placed.add(pos)
                    progress = True
                    left.pop(pos, None)
                    continue
                # not worth a flight: no item on hand, or nothing to stand on yet (dust over
                # an observer still to come)
                if (why := _cannot_yet(ctx, t, loose)) is not None:
                    left[pos] = {"pos": t[:3], "block": t[3], "reason": why}
                    continue
                why = _final_one(ctx, layout, t, pl, fly_command)
                if why is not None and why.startswith(CAME_OUT):
                    done.add(pos)
                if why is None:
                    placed.add(pos)
                    progress = True
                    left.pop(pos, None)
                    # An observer in place can make a block that failed before possible
                    # (it is the dust's support), and that block must come before the
                    # observer under it. Start over.
                    if t[3].startswith("minecraft:observer"):
                        break
                else:
                    # placing itself failed the same way as last round: the next round
                    # goes the same way. A safety reason may clear as others go in.
                    if why.startswith(PLACING_FAILED) and left.get(pos, {}).get("reason") == why:
                        done.add(pos)
                    left[pos] = {"pos": t[:3], "block": t[3], "reason": why}
            if not progress:
                break
    finally:
        ctx.call("printer_stop")
        ctx.call("lit_layer", mode="all")
    out = {"placed": len(placed), "left": list(left.values())[:20], "left_count": len(left)}
    if placed or left:
        ctx.log(f"end of build: placed {len(placed)}, {len(left)} left: {list(left.values())[:3]}")
    return out


def _item_of(state: str) -> str:
    """The item a block is placed with. A water source is placed as ice, broken afterwards (water has no item:
    every missing source read as out of stock, and the water pass stopped after its first sweep)."""
    from . import litematic
    base = state.split("[", 1)[0].removeprefix("minecraft:")
    if base == "water":
        return "minecraft:ice"
    if base not in litematic._ITEM_OF:
        # a block on a wall is placed with the standing one's item; a wall itself (stone_brick_wall)
        # is its own item
        base = base.replace("_wall_", "_").removeprefix("wall_")
    return "minecraft:" + litematic._ITEM_OF.get(base, base)


def _cannot_yet(ctx: JobCtx, t, loose: dict) -> str | None:
    """Why placing t now is hopeless: its item is not on hand, or it stands on the block under it and that is
    not there yet. None: worth a try."""
    from . import dismantle
    item = _item_of(t[3])
    if storage.is_shulker(item):
        # the printer could take any box carried for it, the user's own full ones too
        return "a shulker box in the build: place an empty one by hand"
    if not _creative(ctx) and not loose.get(item, 0):
        return f"no {item.removeprefix('minecraft:')} on hand"
    base = t[3].split("[", 1)[0].removeprefix("minecraft:")
    if base in dismantle.ON_FLOOR or base.endswith(dismantle.ON_FLOOR_SUFFIX):
        below = storage._block_at(ctx, (t[0], t[1] - 1, t[2]))
        if below.split("[", 1)[0] in ("minecraft:air", "minecraft:cave_air", "minecraft:water"):
            return "nothing to stand on yet (the block under it is missing)"
    return None


def _restock_final(ctx: JobCtx, name, pl):
    """Fetch what the blocks still left need before going round them (each one without its item is a flight for
    nothing)."""
    if not _auto_restock():
        return
    v = _verify(ctx, name=name, samples=0, count_extra=False, exclude=[])
    short, _ = _shortfall(ctx, v.get("needed_items") or {})
    short.pop("minecraft:ice", None)
    if short:
        ctx.log(f"end of build: fetching {short} for the blocks still left")
        _restock_for(ctx, name, (pl["min"][1], pl["max"][1]), [], short)


def _hopper_veto(ctx: JobCtx):
    """For dismantle._break_many: refuse to break a hopper whose removal sets something off (an observer on it, a
    comparator reading it)."""
    from . import redstone

    def veto(pos):
        if why := _repair_reason(ctx, pos):
            return why
        now = redstone.WorldView(ctx.call, {tuple(pos): "minecraft:air"})
        r = redstone.simulate(now, changed=[tuple(pos)], before={tuple(pos): storage._block_at(ctx, pos)})
        return "breaking it would set something off or has unknown redstone effects" \
            if r["harm"] or r["loop"] or r.get("unknown") else None
    return veto


def _reacher(ctx: JobCtx, pl, fly_command):
    """For dismantle._break_many: go where a block can be broken from (right above, or beside the build)."""
    def reach(pos):
        _go_reach(ctx, tuple(pos), pl, fly_command)
    return reach


def _put_back(ctx: JobCtx, guard: dict, pl, fly_command, band=None, key="hoppers"):
    """Put back the build's hoppers broken so a drop would not fall into them (guard["hoppers"]), with the printer,
    once the drop is picked up; with key="riders", what hung on a broken block, once that stands again. Then the
    layer shown goes back to the band being printed."""
    hoppers = guard.pop(key, None) or []
    if not hoppers:
        return
    layout, failed = _layout(ctx), []
    ctx.call("printer_stop")
    for h in hoppers:
        r = ctx.call("lit_expected", x1=h[0], y1=h[1], z1=h[2], x2=h[0], y2=h[1], z2=h[2])
        t = [*h, r["palette"][r["data"][0]], "minecraft:air"]
        ok, why = _safe_to_place(ctx, layout, tuple(h), future_pulse=False)
        spot = _go_reach(ctx, tuple(h), pl, fly_command) if ok else None
        if spot is None:
            failed.append({"pos": h, "block": t[3], "reason": why if not ok else "no spot within reach"})
            continue
        ctx.call("lit_layer", mode="single", value=h[1])
        _start_printer(ctx, (h[1], h[1]))
        end = time.time() + POWER_WAIT
        while not _placed(ctx, t) and time.time() < end:
            ctx.sleep(0.25)
        ctx.call("printer_stop")
        if (out := _came_out(ctx, t)) is not None:
            failed.append({"pos": h, "block": t[3], "reason": out})
    if band is not None:
        if band[0] == band[1]:
            ctx.call("lit_layer", mode="single", value=band[0])
        else:
            ctx.call("lit_layer", mode="range", min=band[0], max=band[1])
    ctx.log(f"put back {len(hoppers) - len(failed)} of {len(hoppers)} "
            + ("hoppers" if key == "hoppers" else "blocks that hung on it")
            + (f"; left for the user: {failed[:3]}" if failed else ""))
    if failed:
        ctx.update(hoppers_left=(ctx.progress.get("hoppers_left") or []) + failed)


def _stands(ctx: JobCtx, t) -> bool:
    """The block at t is as the schematic wants, up to what the printer cannot do (water, levels)."""
    r = ctx.call("blocks", x1=t[0], y1=t[1], z1=t[2], x2=t[0], y2=t[1], z2=t[2])
    st = r["palette"][r["data"][0]]
    return st == t[3] or _printer_gap(t[3], st)


def _final_one(ctx: JobCtx, layout, t, pl, fly_command) -> str | None:
    """Place (or replace) one block for _final_pass. Returns None when it stands as the schematic wants, else why
    not."""
    from . import dismantle, redstone
    pos = tuple(t[:3])
    wrong = t[4] not in ("air", "minecraft:air")
    if wrong:     # breaking it is a change too
        if _build_region(ctx) and (_is_redstone(t[3]) or _is_redstone(t[4])):
            return "redstone-related block differs; left for the user"
        if why := _repair_reason(ctx, pos):
            return why
        now = redstone.WorldView(ctx.call, {pos: "minecraft:air"})
        r = redstone.simulate(now, changed=[pos], before={pos: t[4]})
        if r["harm"] or r["loop"] or r.get("unknown"):
            return "breaking the wrong block there would set something off or has unknown redstone effects"
    ok, why = _safe_to_place(ctx, layout, pos, future_pulse=False)
    if not ok:
        return why
    spot = _go_reach(ctx, pos, pl, fly_command)
    if spot is None:
        return "no spot within reach (walled in on every side)"
    if wrong:
        guard, started = {}, time.time()
        dismantle._break_many(ctx, [t], guard=guard, veto=_hopper_veto(ctx), reach=_reacher(ctx, pl, fly_command))
        dismantle._collect_drops(ctx, (pl["min"], pl["max"]), pos[1], started, fly_command, settle=0.3)
        _put_back(ctx, guard, pl, fly_command)
        if guard.get("blocked"):
            return guard["blocked"][0]["reason"]
        if guard.get("hoppers"):
            _travel_to(ctx, spot, pl, fly_command)
    try:
        base = t[3].split("[", 1)[0]
        if base in LOOK_FACING:
            err = _place_exact(ctx, t, spot[1], fly_command, fly=False)
            if err is not None and (again := _spot_for(ctx, pos, pl)) not in (None, spot):
                # breaking it can open the way from above (what stood on it was broken first)
                _travel_to(ctx, again, pl, fly_command)
                err = _place_exact(ctx, t, again[1], fly_command, fly=False)
            return _came_out(ctx, t) if err is None else f"{PLACING_FAILED[0]}{err}"
        ctx.call("lit_layer", mode="single", value=pos[1])
        _start_printer(ctx, (pos[1], pos[1]))
        end = time.time() + POWER_WAIT
        while not _placed(ctx, t) and time.time() < end:
            ctx.sleep(0.25)
        ctx.call("printer_stop")
        return _came_out(ctx, t) if _placed(ctx, t) else PLACING_FAILED[1]
    finally:
        if wrong:
            _put_back(ctx, guard, pl, fly_command, key="riders")


CAME_OUT = "came out as"
PLACING_FAILED = ("placing failed: ", "the printer did not place it")   # placing itself, not a reason to wait
SETTLE_S = 1.0       # the server's answer can turn a placed block's state round (singleplayer facings, rails)
SETTLE_FIRST = 0.5   # before the first read: an earlier one sees only the client's prediction


def _came_out(ctx: JobCtx, t) -> str | None:
    """After a placement: None once the block stands as the schematic wants, else what it came out as. The
    client's own prediction is not enough, so give the server's answer time to arrive before the first
    read."""
    ctx.sleep(SETTLE_FIRST)
    end = time.time() + SETTLE_S
    while True:
        if _stands(ctx, t):
            return None
        if time.time() >= end:
            r = ctx.call("blocks", x1=t[0], y1=t[1], z1=t[2], x2=t[0], y2=t[1], z2=t[2])
            return f"{CAME_OUT} {r['palette'][r['data'][0]]}"
        ctx.sleep(0.25)


REACH_SPOT = 4.2         # eye to block centre for a spot to place or break from
SPOT_OFF_TICKS = 3.0     # flight ticks a spot one block further from the block is worth


def _spots_for(ctx: JobCtx, pos, pl) -> list:
    """Every spot _spot_for would consider, as goals for the planner: right above the block if nothing stands
    over it up to the build's top, and beside the footprint on each side, at, below or above the block's height,
    one or two blocks out and a block either way along the side, all within reach. The planner drops those the
    body does not fit in and flies to the quickest of the rest (_spot_for took the first free one in a fixed
    order and found out on the way whether it could get there)."""
    (ax, _, az), (bx, by, bz) = pl["min"], pl["max"]
    x, y, z = pos
    out = []
    col = ctx.call("blocks", x1=x, y1=y + 1, z1=z, x2=x, y2=by + 3, z2=z)
    if all(st.startswith("minecraft:air") for st in col["palette"]):
        out.append([x + 0.5, y + 1.5, z + 0.5])
    sides = [[ax - 0.5 - d, z + 0.5 + a] for d in (0, 1) for a in (0, -1, 1)]         + [[bx + 1.5 + d, z + 0.5 + a] for d in (0, 1) for a in (0, -1, 1)]         + [[x + 0.5 + a, az - 0.5 - d] for d in (0, 1) for a in (0, -1, 1)]         + [[x + 0.5 + a, bz + 1.5 + d] for d in (0, 1) for a in (0, -1, 1)]
    for sx, sz in sides:
        for dy in (0, -1, 1):
            feet = y + 0.05 + dy
            if math.dist((sx, feet + 1.62, sz), (x + 0.5, y + 0.5, z + 0.5)) <= REACH_SPOT:
                out.append([sx, feet, sz])
    return out + _spots_inside(ctx, pos, pl, column=not (out and out[0] == [x + 0.5, y + 1.5, z + 0.5]))


INSIDE_REACH = 3       # how far round the block to look for air inside the build


def _spots_inside(ctx: JobCtx, pos, pl, column: bool = True) -> list:
    """Find reachable two-block-high spaces around the target within the footprint. Set column=False to
    exclude the target column."""
    (ax, ay, az), (bx, by, bz) = pl["min"], pl["max"]
    x, y, z = pos
    r = INSIDE_REACH
    box = dict(x1=max(ax, x - r), y1=max(ay, y - 2), z1=max(az, z - r), x2=min(bx, x + r), y2=min(by, y + 2),
               z2=min(bz, z + r))
    g = ctx.call("blocks", **box)
    nx, nz = box["x2"] - box["x1"] + 1, box["z2"] - box["z1"] + 1

    def air(cx, cy, cz):
        if not (box["x1"] <= cx <= box["x2"] and box["y1"] <= cy <= box["y2"] and box["z1"] <= cz <= box["z2"]):
            return False
        i = ((cy - box["y1"]) * nz + (cz - box["z1"])) * nx + (cx - box["x1"])
        return g["palette"][g["data"][i]].split("[", 1)[0] in ("minecraft:air", "minecraft:cave_air")

    centre = (x + 0.5, y + 0.5, z + 0.5)
    out = []
    for cy in range(box["y1"], box["y2"]):
        for cz in range(box["z1"], box["z2"] + 1):
            for cx in range(box["x1"], box["x2"] + 1):
                if (cx, cz) == (x, z) and (cy in (y - 1, y) or not column):
                    continue                        # the body would stand in the block's own cell
                if air(cx, cy, cz) and air(cx, cy + 1, cz) and \
                        math.dist((cx + 0.5, cy + 0.05 + 1.62, cz + 0.5), centre) <= REACH_SPOT:
                    out.append([cx + 0.5, cy + 0.05, cz + 0.5])
    out.sort(key=lambda s: math.dist(s, centre))
    return out[:INSIDE_SPOTS]


INSIDE_SPOTS = 24       # the nearest few: the planner weighs every goal it is given


def _go_reach(ctx: JobCtx, pos, pl, fly_command) -> list | None:
    """Go where pos can be placed or broken from: the quickest of _spots_for along a planned way, else (planner
    off, nothing it can get to) _spot_for's spot the old way. Returns the spot, or None if there is none."""
    spots = _spots_for(ctx, pos, pl)
    if spots:
        centre = (pos[0] + 0.5, pos[1] + 0.5, pos[2] + 0.5)
        k = fly_path_any(ctx, spots, fly_command, 0.25, top=pl["max"][1] + 2.5, inside=(pl["min"], pl["max"]),
                         extra=[math.dist(s, centre) * SPOT_OFF_TICKS for s in spots])
        if k is not None:
            return spots[k]
    spot = _spot_for(ctx, pos, pl)
    if spot is not None:
        _travel_to(ctx, spot, pl, fly_command)
    return spot


def _spot_for(ctx: JobCtx, pos, pl) -> list | None:
    """Where to stand for a block: right above it if nothing stands over it up to the build's top, else just
    outside the footprint on the nearest side at its height (within reach), with room for the body."""
    (ax, _, az), (bx, by, bz) = pl["min"], pl["max"]
    x, y, z = pos
    col = ctx.call("blocks", x1=x, y1=y + 1, z1=z, x2=x, y2=by + 3, z2=z)
    if all(st.startswith("minecraft:air") for st in col["palette"]):
        return [x + 0.5, y + 1.5, z + 0.5]
    # right next to the footprint first, then one block further out: next to the build there can be only
    # a one-block gap before the next build
    sides = sorted([(x - ax + d, [ax - 0.5 - d, z + 0.5]) for d in (0, 1)]
                   + [(bx - x + d, [bx + 1.5 + d, z + 0.5]) for d in (0, 1)]
                   + [(z - az + d, [x + 0.5, az - 0.5 - d]) for d in (0, 1)]
                   + [(bz - z + d, [x + 0.5, bz + 1.5 + d]) for d in (0, 1)])
    for _, (sx, sz) in sides:
        if math.dist((sx, sz), (x + 0.5, z + 0.5)) > 4.2:
            continue
        cell = ctx.call("blocks", x1=math.floor(sx), y1=y, z1=math.floor(sz), x2=math.floor(sx), y2=y + 1,
                        z2=math.floor(sz))
        if all(st.startswith(("minecraft:air", "minecraft:water")) for st in cell["palette"]):
            return [sx, y + 0.05, sz]
    return None


def _open_path(ctx: JobCtx, here, spot) -> bool:
    """Nothing in the way of going straight across at the higher of the two heights, then straight up or down
    to the spot: everything the body (0.6 wide, 1.8 tall) sweeps through is air. Saves the climb over the
    build's top between two blocks of one layer."""
    h = max(here[1], spot[1])
    xs = [math.floor(v) for c in (here[0], spot[0]) for v in (c - 0.3, c + 0.3)]
    zs = [math.floor(v) for c in (here[2], spot[2]) for v in (c - 0.3, c + 0.3)]
    boxes = [(min(xs), math.floor(h), min(zs), max(xs), math.floor(h + 1.8), max(zs)),
             (math.floor(spot[0] - 0.3), math.floor(min(spot[1], h)), math.floor(spot[2] - 0.3),
              math.floor(spot[0] + 0.3), math.floor(h + 1.8), math.floor(spot[2] + 0.3))]
    for x1, y1, z1, x2, y2, z2 in boxes:
        if (x2 - x1 + 1) * (y2 - y1 + 1) * (z2 - z1 + 1) > 4096:
            return False
        r = ctx.call("blocks", x1=x1, y1=y1, z1=z1, x2=x2, y2=y2, z2=z2)
        if not all(st.startswith(("minecraft:air", "minecraft:cave_air", "minecraft:water")) for st in r["palette"]):
            return False
    return True


def _travel_to(ctx: JobCtx, spot, pl, fly_command):
    """Along a planned path; without one, up over the build, across, straight down: never through it."""
    px, py, pz = ctx.call("status")["pos"]
    if math.dist((px, pz), (spot[0], spot[2])) < 1.0 and abs(py - spot[1]) < 2:
        fly_to(ctx, *spot, fly_command, tol=0.25, mode="strafe")
        return
    if fly_path(ctx, spot, fly_command, 0.25, top=pl["max"][1] + 2.5, inside=(pl["min"], pl["max"])):
        return
    if _open_path(ctx, (px, py, pz), spot):
        fly_to(ctx, spot[0], max(py, spot[1]), spot[2], fly_command, tol=0.4, mode="strafe")
        fly_to(ctx, *spot, fly_command, tol=0.25, mode="strafe")
        return
    top = pl["max"][1] + 2.5
    cx, cz = math.floor(px) + 0.5, math.floor(pz) + 0.5
    if math.dist((px, pz), (cx, cz)) > 0.2:
        # the body (0.6 wide) can reach into the next column, under the build: centre first
        fly_to(ctx, cx, py, cz, fly_command, tol=0.15, mode="strafe")
        px, pz = cx, cz
    fly_to(ctx, px, max(py, top), pz, fly_command, tol=0.8)
    fly_to(ctx, spot[0], top, spot[2], fly_command, tol=0.8)
    fly_to(ctx, *spot, fly_command, tol=0.25, mode="strafe")


def _place_power(ctx: JobCtx, name, stage, band, hover_y, pl, fly_command, incomplete: list):
    """Put in a layer's held-back power sources from right above each (the layer above is printed, the one above
    that is not yet, so the air there is free and they are in reach). Ones that do not appear are reported."""
    targets = []
    for block in stage["exclude"]:
        targets += _missing_of(ctx, name, band, block, exclude=[])
    if not targets:
        return
    # This pass enables the printer for the whole band. Check the combined sources, not just the first
    # waypoint: several individually harmless additions can complete a circuit together.
    from . import redstone
    after = redstone.WorldView(ctx.call, {tuple(t[:3]): t[3] for t in targets})
    # Share the combined world, but retain a separate event budget for each changed position. A large
    # harmless band must not trip MAX_EVENTS simply because it contains hundreds of independent sources.
    unsafe = False
    for t in targets:
        risk = redstone.simulate(after, changed=[tuple(t[:3])])
        if risk["harm"] or risk["loop"] or risk.get("unknown"):
            unsafe = True
            break
    if unsafe:
        ctx.call("printer_stop")
        ctx.log(f"layer {_label(band)}: power sources left for the user; harmful or unknown redstone effects")
        _record_incomplete(ctx, incomplete, {"y": band[0], "power_sources_left": [t[:4] for t in targets[:20]],
                           "reason": "harmful or unknown redstone effects"})
        return
    label = _label(band)
    items = {b.replace("wall_", "") for b in stage["exclude"]}
    need = {}
    for t in targets:
        item = t[3].split("[", 1)[0].replace("wall_", "")
        need[item] = need.get(item, 0) + 1
    short, _ = _shortfall(ctx, need)
    if short and _auto_restock():
        ctx.log(f"layer {label}: power sources need {short}, restocking")
        cells = _cells(pl["min"][0], pl["max"][0], pl["min"][2], pl["max"][2], ctx.progress.get("spacing") or 4, None)
        _restock_for(ctx, name, band, cells, {k: n for k, n in need.items() if k in items})
    ctx.log(f"layer {label}: placing {len(targets)} power sources")
    ctx.call("printer_stop")
    ctx.call("printer_set", values={"printSkip": "false"})
    if band[0] == band[1]:
        ctx.call("lit_layer", mode="single", value=band[0])
    else:
        ctx.call("lit_layer", mode="range", min=band[0], max=band[1])
    left = []
    layout = _layout(ctx)
    try:
        todo = list(targets)
        while todo:
            ctx.checkpoint()
            px, _, pz = ctx.call("status")["pos"]
            todo.sort(key=lambda t: (t[0] - px) ** 2 + (t[2] - pz) ** 2)
            t = todo.pop(0)
            if _placed(ctx, t):
                continue
            fly_to(ctx, t[0] + 0.5, hover_y, t[2] + 0.5, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL),
                   mode="strafe")
            _start_printer(ctx, (t[1], t[1]))
            end = time.time() + POWER_WAIT
            while not _placed(ctx, t) and time.time() < end:
                ctx.sleep(0.25)
            ctx.call("printer_stop")
            if not _placed(ctx, t):
                left.append(t[:4])
            elif (up := _floor_waiting(ctx, layout, t)) is not None:
                # what stands on it was left without a floor and the next layer will wall it
                # in: now or never
                ctx.call("lit_layer", mode="single", value=up[1])
                _start_printer(ctx, (up[1], up[1]))
                end = time.time() + POWER_WAIT
                while not _placed(ctx, up) and time.time() < end:
                    ctx.sleep(0.25)
                ctx.call("printer_stop")
                if not _placed(ctx, up):
                    left.append(up[:4])
                if band[0] == band[1]:
                    ctx.call("lit_layer", mode="single", value=band[0])
                else:
                    ctx.call("lit_layer", mode="range", min=band[0], max=band[1])
    finally:
        ctx.call("printer_set", values={"printSkip": (stage.get("printer") or {}).get("printSkip", "false")})
    if left:
        ctx.log(f"layer {label}: {len(left)} power sources did not go in")
        _record_incomplete(ctx, incomplete, {"y": band[0], "power_sources_left": left[:20]})


def _floor_waiting(ctx: JobCtx, layout, t) -> list | None:
    """The block right over a power source just placed, when it needs a floor, is still missing and placing it
    now sets nothing off: [x, y, z, wanted]. Else None."""
    up = (t[0], t[1] + 1, t[2])
    want = layout(up)
    if not want or not any(n in want.split("[", 1)[0] for n in NEEDS_FLOOR):
        return None
    if storage._block_at(ctx, up).split("[", 1)[0].removeprefix("minecraft:") not in NO_FLOOR:
        return None
    safe, _ = _safe_to_place(ctx, layout, up)
    return [*up, want] if safe else None


def _placed(ctx: JobCtx, t: list) -> bool:
    r = ctx.call("blocks", x1=t[0], y1=t[1], z1=t[2], x2=t[0], y2=t[1], z2=t[2])
    return r["palette"][r["data"][0]].split("[", 1)[0] == t[3].split("[", 1)[0]


def _parse_state(state: str) -> tuple[str, dict]:
    name, _, rest = state.partition("[")
    return name, dict(kv.split("=", 1) for kv in rest.rstrip("]").split(",") if "=" in kv)


def _printer_gap(wanted: str, actual: str) -> bool:
    """True if wanted and actual differ only in what the printer cannot do: a fluid not there yet, waterlogging, or
    a composter level. Breaking and reprinting would never fix these (it would loop), so they are left alone.
    Also covers mods that do not yet defer these in lit_verify."""
    wn, wp = _parse_state(wanted)
    an, ap = _parse_state(actual)
    if wn in ("minecraft:water", "minecraft:lava", "minecraft:bubble_column"):
        return an in (wn, "air", "minecraft:air") or actual == "air"
    if _dead_coral(wn) and an == wn.replace("dead_", ""):
        return True                 # placed live, dies by itself out of water
    if wn != an:
        return False
    diff = {k for k in wp.keys() | ap.keys() if wp.get(k) != ap.get(k)}
    if any(k in wn for k in FACING_ONLY):
        return bool(diff) and "facing" not in diff
    if wn.endswith("_door"):
        return bool(diff) and not diff & {"facing", "half", "hinge"}
    if any(k in wn for k in STATE_FREE):
        return bool(diff)
    ignored = set(storage.ENV[0].volatile_props) if storage.ENV else set()
    return bool(diff) and diff - ignored <= ({"waterlogged"} | ({"level"} if wn == "minecraft:composter" else set()))


# Only the facing of these counts, like a piston's (its extended is a volatile prop): open, half and powered
# follow the circuit or a click
FACING_ONLY = ("trapdoor",)
# doors likewise, with their half and hinge (which half and which way it swings): open and powered follow
# the circuit No state of these counts: the game sets it from what is around
STATE_FREE = ("scaffolding",)


# Changing or re-placing these can fire redstone signals: report them, never touch them.
REDSTONE = ("redstone", "repeater", "comparator", "observer", "piston", "lever", "button", "pressure_plate",
            "hopper", "dropper", "dispenser", "rail", "tripwire", "daylight_detector", "target", "note_block",
            "lamp", "door", "trapdoor", "fence_gate", "bell", "crafter", "sculk", "lectern", "tnt",
            "trapped_chest", "copper_bulb", "lightning_rod", "jukebox")


def _rail_shape_only(wanted: str, actual: str) -> bool:
    wn, wp = _parse_state(wanted)
    an, ap = _parse_state(actual)
    if wn != an or "rail" not in wn:
        return False
    diff = {k for k in wp.keys() | ap.keys() if wp.get(k) != ap.get(k)}
    # a powered rail still flat because its uphill rail is a layer up differs in powered too and a
    # waterlogged one still dry, the buckets come later
    ignored = (set(storage.ENV[0].volatile_props) if storage.ENV else set()) | {"waterlogged"}
    return "shape" in diff and diff - ignored == {"shape"}


def _is_redstone(state: str) -> bool:
    return any(r in state.split("[", 1)[0] for r in REDSTONE)


def _wrong_positions(ctx: JobCtx, name: str, band: tuple[int, int]) -> list:
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=4096, count_extra=False)
    return v["samples"]["wrong"]          # [x, y, z, wanted, actual]


def _baseline_key(ctx, band):
    key = f"{band[0]}:{band[1]}"
    if region := _build_region(ctx):
        key = f"{region['region_id']}/{key}"
    return key


def _remember_repair_baseline(ctx: JobCtx, band, verification: dict) -> set:
    """Persist initial conflicts before touching a band; never redefine ownership on resume.

    A truncated/unloaded initial view cannot prove a later wrong block was placed by this build. Printing
    missing blocks may continue, but automatic destructive repairs in that band stay disabled.
    """
    key = _baseline_key(ctx, band)
    saved = dict(ctx.progress.get("repair_baselines") or {})
    wrong = verification["samples"]["wrong"]
    complete = not verification["unloaded"] and verification["wrong_state"] + verification["wrong_block"] <= len(wrong)
    # A full view replaces one that was not: everything wrong in it counts as not ours, which only ever
    # repairs less.
    if key not in saved or (complete and not saved[key]["complete"]):
        saved[key] = {"band": list(band), "wrong": [w[:3] for w in wrong], "complete": complete}
        if region := _build_region(ctx):
            saved[key]["footprint"] = _region_clip(region)
        ctx.update(repair_baselines=saved)
    return {tuple(p) for p in saved[key]["wrong"]}


def _repair_reason(ctx: JobCtx, pos) -> str | None:
    """One ownership/settings gate shared by every automatic break-and-replace path."""
    if not storage.ENV or not storage.ENV[0].fix_wrong_blocks:
        return "automatic wrong-block repair is disabled"
    if ctx.progress.get("min") and ctx.progress.get("max") and any(
            not a <= p <= b for a, p, b in zip(ctx.progress["min"], pos, ctx.progress["max"])):
        return "outside this build's bounds"
    region = _build_region(ctx)
    if region and not _in_footprint(pos, _region_clip(region)):
        return "outside the active build region"
    matching = [saved for saved in (ctx.progress.get("repair_baselines") or {}).values()
                if saved["band"][0] <= pos[1] <= saved["band"][1]
                and (not saved.get("footprint") or _in_footprint(pos, saved["footprint"]))]
    if any(list(pos[:3]) in saved["wrong"] for saved in matching):
        return "this block differed before the build; it is not ours to replace"
    if any(not saved["complete"] for saved in matching):
        return "the initial view of this layer was incomplete; block ownership is unknown"
    if any(not region or saved.get("footprint") for saved in matching):
        return None
    return "no initial repair baseline for this layer; block ownership is unknown"


def _in_footprint(pos, clip):
    return clip["x1"] <= pos[0] <= clip["x2"] and clip["z1"] <= pos[2] <= clip["z2"]


def _fix_wrong(ctx: JobCtx, name, band, baseline: set, cells, hover_y, fly_command, print_args,
               redstone: bool = False) -> tuple[dict, list]:
    """Break wrong blocks/states this build produced (not pre-existing) and let the printer redo them. Redstone
    parts are only reported, unless redstone=True: a machine layer before any power source can reach it.
    Returns (layer verify, positions that need the user)."""
    from . import dismantle                 # dismantle imports skills; import at call time
    needs_user = {}
    v = None
    for _ in range(2):
        wrong = [w for w in _wrong_positions(ctx, name, band)
                 if (w[0], w[1], w[2]) not in baseline and not _printer_gap(w[3], w[4])]
        fix = []
        for w in wrong:
            if why := _repair_reason(ctx, w[:3]):
                needs_user[tuple(w[:3])] = {"pos": w[:3], "reason": why}
                continue
            if (w[0], w[1], w[2]) in needs_user:     # e.g. over a hopper that cannot be broken first
                continue
            if _wall_fan_for_floor(w):
                # reprinting sticks it to the side again: stand it on the block below ourselves
                ctx.call("printer_stop")
                if why := _fix_floor_fan(ctx, w, fly_command):
                    needs_user[(w[0], w[1], w[2])] = {"pos": w[:3], "schematic": w[3], "world": w[4], "reason": why}
                continue
            if _rail_shape_only(w[3], w[4]):
                # a rail's slope or curve comes from rails around it, sometimes temporary ones that are not in
                # the schematic (a rail placed a layer up bends it, then is removed): reprinting cannot make it
                needs_user[(w[0], w[1], w[2])] = {"pos": w[:3], "schematic": w[3], "world": w[4],
                                                  "reason": "rail shape needs its neighbouring (maybe temporary) rails"}
            elif (_is_redstone(w[3]) or _is_redstone(w[4])) and not redstone:
                needs_user[(w[0], w[1], w[2])] = {"pos": w[:3], "schematic": w[3], "world": w[4]}
            else:
                fix.append(w)
        if not fix:
            break
        kinds = {}
        for w in fix:
            k = w[3].split("[", 1)[0].removeprefix("minecraft:")
            kinds[k] = kinds.get(k, 0) + 1
        ctx.log(f"layer {_label(band)}: fixing {len(fix)} wrong blocks (break and reprint): {kinds}")
        ctx.call("printer_stop")
        started, riders = time.time(), []
        for wx, wz, box in cells:
            here = [w for w in fix if box["x1"] <= w[0] <= box["x2"] and box["z1"] <= w[2] <= box["z2"]]
            fix = [w for w in fix if w not in here]
            if not here:
                continue
            fly_to(ctx, wx, hover_y, wz, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL), mode="strafe")
            guard = {}
            bmin, bmax = print_args["bounds"] or (None, None)
            dismantle._break_many(ctx, here, guard=guard, veto=_hopper_veto(ctx),
                                  reach=_reacher(ctx, {"min": bmin, "max": bmax}, fly_command) if bmin else None)
            dismantle._collect_drops(ctx, print_args["bounds"], band[0], started, fly_command, settle=0.3)
            if guard.get("hoppers"):
                bmin, bmax = print_args["bounds"]
                _put_back(ctx, guard, {"min": bmin, "max": bmax}, fly_command, band)
            for b in guard.get("blocked", []):
                needs_user[tuple(b["pos"])] = {"pos": b["pos"], "reason": b["reason"]}
            riders += guard.get("riders", [])
        v = _print_layer(ctx, name, band, cells, hover_y, fly_command, *print_args["passes"])
        if riders:
            # what hung on them is on another layer than the band: put it back now the band is reprinted
            bmin, bmax = print_args["bounds"] or (ctx.progress["min"], ctx.progress["max"])
            _put_back(ctx, {"riders": riders}, {"min": bmin, "max": bmax}, fly_command, band, key="riders")
            v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
    if needs_user:
        ctx.log(f"layer {_label(band)}: {len(needs_user)} redstone-related blocks differ; left for the user to decide")
    return v, list(needs_user.values())


def _cells(min_x, max_x, min_z, max_z, step, along=None) -> list[tuple[float, float, dict]]:
    """Hover points with the block box (x1..x2, z1..z2) each one is responsible for. With `along`, rows run
    along the longer side, `step` apart, with points `along` apart in each row."""
    pts = _serpentine(min_x, max_x, min_z, max_z, step, along)
    x_rows = along is None or max_x - min_x >= max_z - min_z
    hx, hz = ((along or step) / 2, step / 2) if x_rows else (step / 2, along / 2)
    return [(wx, wz, dict(x1=max(min_x, math.floor(wx - hx)), x2=min(max_x, math.ceil(wx + hx) - 1),
                          z1=max(min_z, math.floor(wz - hz)), z2=min(max_z, math.ceil(wz + hz) - 1)))
            for wx, wz in pts]


def _item_counts(ctx: JobCtx, items) -> dict:
    totals = ctx.call("inventory")["totals"]
    return {k: totals.get(k, 0) for k in items}


def _sweep(ctx: JobCtx, name, band, cells, hover_y, fly_command, stall_seconds=3.0):
    """Print while moving: fly the whole serpentine without stopping, the printer running throughout, at a
    speed matched to how many blocks the printer can place per second. Leftovers are handled by the
    stop-and-dwell pass that follows."""
    # Resume interrupted paths and count restocks separately from interruptions.
    pauses = restocks = 0
    last_missing = None
    while pauses < SWEEP_RESUMES and restocks < RESTOCK_ROUNDS:
        state, blocks, stop = _sweep_once(ctx, name, band, cells, hover_y, fly_command, stall_seconds)
        if state == "done":
            _tune_rate(ctx, name, band, blocks)
        if state not in ("interrupted", "short", "stuck"):
            return
        # Resume from the last waypoint reported by the path, even if the player moved while paused.
        at = stop or ctx.call("status")["pos"][::2]
        near = min(range(len(cells)), key=lambda i: math.dist(at, cells[i][:2]))
        start = max(0, near - 1)
        if state == "stuck":
            # Skip a timed-out leg and let the cell pass try another approach.
            pauses += 1
            start = min(near + 1, len(cells) - 1)
        elif state == "interrupted":
            pauses += 1
        else:
            restocks += 1
            v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
            if last_missing is not None and v["missing"] >= last_missing:
                return                      # the last restock round placed nothing: the cell pass takes over
            last_missing = v["missing"]
            ctx.call("printer_stop")
            try:
                _restock_for(ctx, name, band, cells, v["needed_items"])
            except SkillError as e:
                if e.code != "MISSING_MATERIALS":
                    raise
                # not in the warehouse either (the layer's restock rounds say so later).
                # What there was came along: sweep on with it rather than leave the rest of
                # the layer to stop-and-go
                loose = ctx.call("inventory")["totals"]
                if not any(loose.get(k, 0) for k in v["needed_items"]):
                    return
                ctx.log(f"layer {_label(band)}: the warehouse is short too ({e.message}); sweeping on with "
                        "what there was")
        ctx.checkpoint()                    # wait out the pause before going on
        cells = cells[start:]               # cells behind us: the dwell pass picks up what they still miss
        ctx.log(f"layer {_label(band)}: sweep "
                f"{ {'short': 'restocked', 'stuck': 'stuck on its way'}.get(state, 'interrupted')}, "
                f"resuming from cell {start + 1}")


SWEEP_RESUMES = 5
SHORT_CHECK_TICKS = 4        # inventory check every second of a sweep (4 x 0.25 s)
SWEEP_PITCH = 30.0           # looking ahead and a little down at the path The sweep speed comes from place_rate, a guess per blocks-per-tick setting. Each full sweep corrects it: nothing left behind means the printer had time to spare.
RATE_UP, RATE_DOWN, RATE_EASE = 1.15, 0.8, 0.9
# Leftovers per block swept. Every leftover costs a cell-by-cell pass, sweeping 10% slower about 3 s: aim
# for (nearly) none.
RATE_LEFT_OK, RATE_LEFT_EASE, RATE_LEFT_BAD = 0.005, 0.015, 0.06
RATE_LEFT_ODD = 0.25        # more than this: not the speed (the printer was held up), the rate stays


def loose_needed(loose: dict, v: dict) -> dict:
    return {k: loose.get(k, 0) for k in v.get("needed_items") or {}}
RATE_MAX_FACTOR = 2.0                         # at most twice the guess: 24/s at 2 per tick (sweeps settled at 17-24)


def _base_rate(bpt: int) -> float:
    # Estimate placement throughput from the per-tick budget, allowing for cooldown and round-trip
    # delays.
    return PLACE_RATE * (1 + 0.5 * (bpt - 1))


RATE_NOTE = "print_rates"     # learned place rate per blocks-per-tick setting, kept between jobs


def _saved_rate(bpt: int) -> float | None:
    """The rate earlier jobs learned for this setting (so a new job does not start slow again)."""
    try:
        rate = json.loads(storage.ENV[1].notes().get(RATE_NOTE) or "{}").get(str(bpt))
    except (ValueError, IndexError, AttributeError, TypeError):
        return None
    return min(float(rate), _base_rate(bpt) * RATE_MAX_FACTOR) if rate else None


def _save_rate(bpt: int, rate: float):
    try:
        rates = json.loads(storage.ENV[1].notes().get(RATE_NOTE) or "{}")
        rates[str(bpt)] = round(rate, 1)
        storage.ENV[1].set_note(RATE_NOTE, json.dumps(rates))
    except (ValueError, IndexError, AttributeError, TypeError):
        pass


def _tune_rate(ctx: JobCtx, name, band, blocks: int):
    """After a full sweep of `blocks` blocks: speed up next time if it left (almost) nothing, slow down if it
    left many. Leftovers for want of materials say nothing about speed, so those sweeps are skipped."""
    if blocks < 100:
        return
    ctx.sleep(1.5)                  # the last point's blocks were just coming into reach
    v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
    loose = ctx.call("inventory")["totals"]
    if any(loose.get(k, 0) < n for k, n in v.get("needed_items", {}).items()):
        return
    bpt = ctx.progress.get("rate_bpt", 1)
    base = _base_rate(bpt)
    rate = ctx.progress.get("place_rate", base)
    left = v["missing"] / blocks
    if left > RATE_LEFT_ODD:
        # Far more than any speed leaves. Something else held the printer back: say what was left
        # and keep the rate.
        hotbar = {s["slot"]: s["id"].split(":")[-1] for s in ctx.call("inventory")["slots"] if s["slot"] < 9}
        ctx.log(f"sweep left {v['missing']} of {blocks} blocks, too many to be the speed (rate kept at "
                f"{rate:.1f}/s): left {v.get('needed_items')}, carrying {loose_needed(loose, v)}, hotbar {hotbar}")
        return
    if left <= RATE_LEFT_OK:
        new = min(rate * RATE_UP, base * RATE_MAX_FACTOR)
    elif left > RATE_LEFT_EASE:
        new = max(rate * (RATE_DOWN if left > RATE_LEFT_BAD else RATE_EASE), base * 0.7)
    else:
        return
    if abs(new - rate) > 0.05:
        ctx.update(place_rate=new, learned_rate=new)
        _save_rate(bpt, new)
        ctx.log(f"sweep left {v['missing']} of {blocks} blocks: place rate {rate:.1f} -> {new:.1f}/s")


def _sweep_once(ctx: JobCtx, name, band, cells, hover_y, fly_command, stall_seconds):
    """One sweep over `cells`. Returns (state, blocks, stop): state "done" (blocks: how many it set off to
    place), "interrupted", "short" (a material ran out), "stuck" (a leg never arrived; stop is the waypoint it
    was flying to) or "ended" (failed, or nothing to sweep); otherwise stop is the (x, z) of the last waypoint
    the route had passed when it stopped, None when it never set off."""
    todo, counts = [], []
    for wx, wz, box in cells:
        cv = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=CELL_SAMPLES, count_extra=False, **box)
        if n := _cell_work(cv):
            todo.append((wx, wz, box))
            counts.append(n)
    if len(todo) < 2:
        return "ended", 0, None
    step = math.dist(cells[0][:2], cells[1][:2])     # route length each cell's blocks are printed over
    occ = _overhead(ctx, todo, hover_y)

    def lift(a, b):
        return _leg_height(occ, min(a[2]["x1"], b[2]["x1"]) - 1, max(a[2]["x2"], b[2]["x2"]) + 1,
                           min(a[2]["z1"], b[2]["z1"]) - 1, max(a[2]["z2"], b[2]["z2"]) + 1, hover_y)
    fly_to(ctx, todo[0][0], lift(todo[0], todo[0]), todo[0][1], fly_command,
           tol=ctx.progress.get("hover_tol", HOVER_TOL))
    # face the way the path goes (after a restock the view still points up at the shulker spot); the path
    # strafes, so it keeps this heading
    dx, dz = todo[1][0] - todo[0][0], todo[1][1] - todo[0][1]
    # this layer's materials in the hotbar (a layer started without a restock kept the last one's)
    if not _creative(ctx):
        _arrange_hotbar(ctx, _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0,
                                     count_extra=False).get("needed_items") or {})
    ctx.call("look", yaw=math.degrees(math.atan2(-dx, dz)), pitch=SWEEP_PITCH)
    _start_printer(ctx, band)
    # Everything in reach of the start point is due at once (the blocks behind it leave reach within a second
    # or two of setting off, and the printer needs a moment to get going): finish the first cell before moving.
    first = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False, **todo[0][2])["missing"]
    _dwell(ctx, name, band, todo[0][2], stall_seconds, SWEEP_START_MAX)
    if _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False, **todo[0][2])["missing"] >= first:
        _restart_idle_printer(ctx, name, band, todo[0][2], stall_seconds)
    missing = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)["missing"]
    length = sum(math.dist(a[:2], b[:2]) for a, b in zip(todo, todo[1:]))
    rate, slowest = ctx.progress.get("place_rate", PLACE_RATE), SWEEP_MIN_SPEED
    if (ctx.progress.get("stage") or {}).get("fluids"):
        # each water source is an ice block placed and then dug out: the digging sets the pace (by hand while
        # flying, slower than the usual slowest sweep)
        rate, slowest = 1 / (1 / rate + _ice_tool(ctx.call("inventory"))[1]), SWEEP_ICE_MIN_SPEED
    # one speed for the whole route (an older bridge mod reads only this), each leg's own on the points
    clicks = max(0, sum(counts) - missing)
    speed = max(slowest, min(SWEEP_MAX_SPEED, rate * length / max(missing + clicks, 1)))
    points, fast = _sweep_route(todo, counts, hover_y, rate, slowest, step, lift)
    slow = [p[3] for p in points if p[3] < SWEEP_TRANSIT_SPEED]
    high = [p[1] for p in points if p[1] > hover_y + 0.01]
    ctx.log(f"layer {_label(band)}: sweeping {len(todo)} cells, {missing} blocks"
            + (f" + {clicks} tuning clicks" if clicks else "") + f", {length:.0f} m at "
            f"{min(slow, default=speed):.1f}-{max(slow, default=speed):.1f} m/s"
            + (f", {fast:.0f} m with nothing to print at {SWEEP_TRANSIT_SPEED:.0f} m/s" if fast else "")
            + (f"; {len(high)} waypoints lifted over blocks above (up to y={max(high):.1f})" if high else ""))
    # a material running out halfway: stop and restock rather than fly the rest of the way placing
    # nothing of it
    carried = set()
    if _auto_restock() and not _creative(ctx):
        loose = ctx.call("inventory")["totals"]
        need = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)["needed_items"]
        carried = {k for k in need or {} if loose.get(k, 0)}
    task = ctx.call("path", points=points, tolerance=HOVER_TOL, pass_tolerance=1.0, max_speed=speed)
    ticks = 0
    stop = tuple(todo[0][:2])
    while True:
        ctx.sleep(0.25)
        t = ctx.call("task")
        if t.get("id") == task.get("id"):
            i = (t.get("progress") or {}).get("point", 0)     # the waypoint being flown to
            stop = tuple(todo[0][:2]) if i < 1 else (points[min(i, len(points)) - 1][0],
                                                     points[min(i, len(points)) - 1][2])
        if t.get("id") != task.get("id") or t["state"] == "cancelled":
            return "interrupted", missing, stop
        if t["state"] == "failed" and "left the world" in (t.get("message") or ""):
            return "interrupted", missing, stop           # disconnected: a rejoin carries on the same way
        ticks += 1
        if carried and t["state"] == "running" and ticks % SHORT_CHECK_TICKS == 0:
            loose = ctx.call("inventory")["totals"]
            out = {k for k in carried if not loose.get(k, 0)}
            if out:
                need = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False)
                out &= set(need.get("needed_items") or {})
                carried -= {k for k in carried if not loose.get(k, 0)} - out
            if out:
                ctx.call("task_cancel")
                ctx.log(f"layer {_label(band)}: ran out of {sorted(k.split(':')[-1] for k in out)} mid-sweep, "
                        "restocking before going on")
                return "short", missing, stop
        if t["state"] == "done":
            return "done", missing, stop
        if t["state"] == "failed":
            ctx.log(f"sweep stopped: {t.get('message', '')}")
            if "TIMEOUT" in (t.get("message") or ""):
                i = min((t.get("progress") or {}).get("point", 0), len(points) - 1)
                return "stuck", missing, (points[i][0], points[i][2])
            return "ended", missing, stop


PLAYER_HEIGHT = 1.8
LIFT_MAX = 4.0         # the most a sweep leg rises over blocks standing above the layer
LIFT_CLEAR = 0.5       # feet this far over the top of such a block (the usual hover leaves 0.5 over the layer)


def _passable(state: str) -> bool:
    return state.startswith(("minecraft:air", "minecraft:cave_air", "minecraft:void_air", "minecraft:torch",
                             "minecraft:soul_torch", "minecraft:wall_torch", "?"))


def _overhead(ctx: JobCtx, todo, hover_y: float) -> dict:
    """Map obstacle heights above the sweep cells and their border so the flight path can clear the player's
    body."""
    x1 = min(b["x1"] for _, _, b in todo) - 1
    x2 = max(b["x2"] for _, _, b in todo) + 1
    z1 = min(b["z1"] for _, _, b in todo) - 1
    z2 = max(b["z2"] for _, _, b in todo) + 1
    y1, y2 = math.floor(hover_y), math.floor(hover_y + LIFT_MAX + PLAYER_HEIGHT)
    ny, nz = y2 - y1 + 1, z2 - z1 + 1
    occ = {}
    span = max(1, BLOCKS_MAX // (ny * nz))
    for px1 in range(x1, x2 + 1, span):
        px2 = min(x2, px1 + span - 1)
        nx = px2 - px1 + 1
        r = ctx.call("blocks", x1=px1, y1=y1, z1=z1, x2=px2, y2=y2, z2=z2)
        pal, data = r["palette"], r["data"]
        if _build_region(ctx) and "?unloaded" in pal:
            _region_unloaded(ctx, "sweep corridor is outside loaded chunks")
        solid = {i for i, st in enumerate(pal) if not _passable(st)}
        if not solid:
            continue
        for j in range(ny):
            for zi in range(nz):
                row = (j * nz + zi) * nx
                for xi in range(nx):
                    if data[row + xi] in solid:
                        occ.setdefault((px1 + xi, z1 + zi), []).append(y1 + j)
    return occ


def _leg_height(occ: dict, x1, x2, z1, z2, hover_y: float) -> float:
    """The lowest feet height from hover_y up with no block in the body's way over columns x1..x2, z1..z2."""
    ys = sorted({y for x in range(x1, x2 + 1) for z in range(z1, z2 + 1) for y in occ.get((x, z), ())})
    feet = hover_y
    for y in ys:
        if y < math.floor(feet):
            continue                        # under the feet
        if y > math.floor(feet + PLAYER_HEIGHT):
            break                           # over the head; the rest are higher still
        feet = y + 1 + LIFT_CLEAR
    return feet


SWEEP_TRANSIT_SPEED = 10.0   # over stretches with nothing to print; plain flight without sprint is about 10.9
CELL_SAMPLES = 512           # a cell's missing and wrong blocks, to count the clicks they still take


def _clicks(state: str, now: str | None = None) -> int:
    """Right-clicks the printer makes after placing `state` (from `now`'s setting when it stands already): a note
    block goes up a note a click from 0, a repeater a tick of delay from 1, a comparator in subtract mode once."""
    want = _parse_state(state)[1]
    have = _parse_state(now)[1] if now else {}
    base = state.split("[", 1)[0]
    if base == "minecraft:note_block" and "note" in want:
        return (int(want["note"]) - int(have.get("note", 0))) % 25
    if base == "minecraft:repeater" and "delay" in want:
        return (int(want["delay"]) - int(have.get("delay", 1))) % 4
    if base == "minecraft:comparator" and want.get("mode") == "subtract":
        return 0 if have.get("mode") == "subtract" else 1
    return 0


def _cell_work(v: dict) -> int:
    """Count placements and tuning clicks still required for missing and incorrectly configured blocks in a
    cell."""
    s = v.get("samples") or {}
    clicks = sum(_clicks(t[3]) for t in s.get("missing", [])) + sum(_clicks(t[3], t[4]) for t in s.get("wrong", []))
    return v["missing"] + clicks


def _sweep_route(todo, counts, hover_y, rate, slowest, step, lift=None) -> tuple[list, float]:
    """The sweep's waypoints [x, y, z, speed] after the first cell, and the metres flown at transit speed.
    Each cell's blocks are printed over `step` metres of route, so a cell sets its own speed. A leg into
    or out of a cell goes at the slower of the two. A gap of skipped cells (nothing missing) is flown at
    transit speed, braking a whole step before the next cell (coasting from 10 m/s to 3 takes about 4 m).
    lift(a, b): the feet height for the leg from cell a to cell b (over blocks standing above the layer);
    a leg is flown level, rising or coming down at its start, so it never cuts a corner into what it rose
    over."""
    def own(n):
        return max(slowest, min(SWEEP_MAX_SPEED, rate * step / max(n, 1)))

    points, fast = [], 0.0
    y = lift(todo[0], todo[0]) if lift else hover_y        # where the sweep sets off
    for a, na, b, nb in zip(todo, counts, todo[1:], counts[1:]):
        (ax, az, _), (bx, bz, _) = a, b
        h = lift(a, b) if lift else hover_y
        if abs(h - y) > 0.01:
            points.append([ax, h, az, own(na)])
            y = h
        d = math.dist((ax, az), (bx, bz))
        if d <= 1.5 * step + SWEEP_GAP_SLACK:
            points.append([bx, h, bz, min(own(na), own(nb))])
            continue
        ux, uz = (bx - ax) / d, (bz - az) / d
        points.append([ax + ux * step / 2, h, az + uz * step / 2, own(na)])      # a's blocks behind us
        points.append([bx - ux * step, h, bz - uz * step, SWEEP_TRANSIT_SPEED])
        points.append([bx, h, bz, own(nb)])
        fast += d - 1.5 * step
    return points, fast


SWEEP_GAP_SLACK = 0.5      # metres: neighbouring cells a little farther apart than a step are not a gap


def _restart_idle_printer(ctx: JobCtx, name, band, box, stall_seconds):
    """Capture the client state when no printing occurs at the first waypoint. Close any open screen and
    retry the printer."""
    st = ctx.call("status")
    view = ctx.call("container")
    inv = ctx.call("inventory")
    hotbar = {s["slot"]: s["id"].split(":")[-1] for s in inv["slots"] if s["slot"] < 9}
    cfg = ctx.call("printer_config", names=["workingSwitch", "printerMode", "modeSwitch"])
    ctx.log(f"printer idle at the sweep start: screen {view.get('title') if view.get('open') else None}, "
            f"held {st.get('held')}, pos {st.get('pos')}, hotbar {hotbar}, printer {cfg}; restarting it")
    if view.get("open"):
        ctx.call("container_close")
    ctx.call("printer_stop")
    ctx.sleep(0.5)
    _start_printer(ctx, band)
    before = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False, **box)["missing"]
    _dwell(ctx, name, band, box, stall_seconds, SWEEP_START_MAX)
    after = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=0, count_extra=False, **box)["missing"]
    ctx.log(f"printer restart: first cell {before} -> {after} blocks missing")


HELD_SAMPLES = 64     # enough samples to tell whether all that is missing is held-back observers


def _only_held_observers(ctx: JobCtx, v: dict) -> bool:
    """All that is missing is observers, in a stage whose printer holds observers back until what they watch is
    final (printSafelyObserver): more cell passes cannot place them."""
    miss = v["samples"]["missing"]
    return (bool((ctx.progress.get("stage") or {}).get("lag")) and 0 < len(miss) == v["missing"]
            and all(t[3].startswith("minecraft:observer") for t in miss))


def _only_hopeless(ctx: JobCtx, v: dict) -> bool:
    """Everything still missing is either an observer the printer holds back (safe placement) or a block
    whose item is not on hand: another pass stopping at every cell cannot place any of it."""
    miss = v["samples"]["missing"]
    if not miss or len(miss) != v["missing"]:
        return False
    lag = bool((ctx.progress.get("stage") or {}).get("lag"))
    if _creative(ctx):
        return False
    loose = ctx.call("inventory")["totals"]
    return all((lag and t[3].startswith("minecraft:observer")) or not loose.get(_item_of(t[3]), 0)
               or _floorless(ctx, t) for t in miss)


# These only stand on a block below: over air the printer cannot place them, however often it passes
NEEDS_FLOOR = ("rail", "redstone_wire", "repeater", "comparator", "_carpet", "pressure_plate")
NO_FLOOR = ("air", "cave_air", "void_air", "water", "lava")


def _wall_fan_for_floor(t) -> bool:
    """Check whether the same coral fan item was attached to a wall when the schematic requires a floor fan."""
    w, a = t[3].split("[", 1)[0], t[4].split("[", 1)[0]
    return w.endswith("coral_fan") and "wall" not in w and a.endswith("coral_wall_fan")


# a click on these does something of its own instead of placing the fan on top
FAN_FLOOR_ACTS = ("note_block", "repeater", "comparator", "lever", "button", "_door", "trapdoor", "fence_gate",
                  "composter", "daylight_detector", "chest", "barrel", "hopper", "furnace", "dropper", "dispenser",
                  "crafting_table", "shulker_box", "redstone_wire")


def _fix_floor_fan(ctx: JobCtx, t, fly_command) -> str | None:
    """Break a wall fan and stand the fan on the block below by clicking its top. Only with the space above open:
    the click then has a clear line (none through blocks: three anti-cheat kicks). Returns None or why not."""
    if why := _repair_reason(ctx, t[:3]):
        return why
    x, y, z = t[:3]
    if any(storage._block_at(ctx, (x, y + k, z)).split("[", 1)[0].removeprefix("minecraft:") not in NO_FLOOR
           for k in (1, 2)):
        return "fan stuck to a side; the space above is built over, so it cannot be redone from above"
    below = storage._block_at(ctx, (x, y - 1, z)).split("[", 1)[0]
    if "iron_" not in below and any(k in below for k in FAN_FLOOR_ACTS):
        return f"fan stuck to a side; the {below.removeprefix('minecraft:')} under it acts on a click"
    want = t[3].split("[", 1)[0]
    slots = {s["id"]: s["slot"] for s in ctx.call("inventory")["slots"] if s["slot"] < 36}
    item = next((i for i in (want, want.replace("dead_", "")) if i in slots), None)
    if item is None:
        return f"fan stuck to a side; no {want.removeprefix('minecraft:')} on hand to redo it"
    fly_to(ctx, x + 0.5, y + 1 + HOVER, z + 0.5, fly_command, tol=0.3, mode="strafe")
    ctx.call("break_block", x=x, y=y, z=z)      # no drop without silk touch: the fan placed is a new one
    while (task := ctx.call("task"))["state"] == "running":
        ctx.sleep(0.1)
    if task["state"] != "done":
        return f"could not break the wall fan: {task.get('message', '')}"
    ctx.call("select_slot", slot=storage._to_hotbar(ctx, slots[item]))
    ctx.call("use_block", x=x, y=y - 1, z=z, face="up")
    ctx.sleep(0.5)
    now = storage._block_at(ctx, (x, y, z))
    base = now.split("[", 1)[0]
    return None if base.endswith("coral_fan") and "wall" not in base else f"came out as {now}"


def _floorless(ctx: JobCtx, t) -> bool:
    """A missing block that needs a floor and has none yet: e.g. rails over the redstone blocks a staged
    build puts in later."""
    if not any(n in t[3].split("[", 1)[0] for n in NEEDS_FLOOR):
        return False
    x, y, z = t[0], t[1] - 1, t[2]
    below = ctx.call("blocks", x1=x, y1=y, z1=z, x2=x, y2=y, z2=z)["palette"][0]
    return below.split("[", 1)[0].removeprefix("minecraft:") in NO_FLOOR


def _layer_work(ctx: JobCtx, name, band, cells) -> int:
    """_cell_work over a band, cell by cell (a layer-wide sample list stops at its first few thousand blocks)."""
    return sum(_cell_work(_verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=CELL_SAMPLES,
                                  count_extra=False, **box)) for _, _, box in cells)


def _print_layer(ctx: JobCtx, name, band, cells, hover_y, fly_command, max_passes, stall_seconds, dwell_max) -> dict:
    for attempt in range(1, max_passes + 1):
        if attempt == 1 and SWEEP:
            _sweep(ctx, name, band, cells, hover_y, fly_command, stall_seconds)
        v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=HELD_SAMPLES, count_extra=False)
        left = v["missing"]
        work = _layer_work(ctx, name, band, cells)
        if left and (_only_held_observers(ctx, v) or _only_hopeless(ctx, v)):
            # the printer holds these back on purpose (safe placement): stopping at every cell
            # does not change that; _settle_observers deals with them once the band's power
            # sources are in
            ctx.update(layer_todo=_todo(v))
            return v
        if not work:
            return v
        if left or work:
            # Report progress during the slower cell pass.
            ctx.update(layer_todo=left)
            ctx.log(f"layer {_label(band)}: placing {left} remaining blocks"
                    + (f" and {work - left} tuning clicks" if work > left else "") + f" cell by cell (pass {attempt})")
        for wx, wz, box in cells:
            local = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=CELL_SAMPLES, count_extra=False,
                            **box)
            # the printer fills missing blocks and tunes note blocks and repeaters it passes
            if local["unloaded"] == 0 and _cell_work(local) == 0:
                continue
            if local["unloaded"] == 0 and (_only_held_observers(ctx, local) or _only_hopeless(ctx, local)):
                # only observers held back for their power sources: the printer will not
                # place them now. Likewise blocks with no floor yet, or not on hand.
                continue
            loose = ctx.call("inventory")["totals"]
            if local["unloaded"] == 0 and local["missing"] and \
                    not any(loose.get(k, 0) for k in local.get("needed_items", {})) and _cell_work(local) == local["missing"]:
                continue            # none of its materials on hand (partial restock): the next restock round
            ls = local.get("samples") or {}
            targets = [t[:3] for t in ls.get("missing", []) + ls.get("wrong", [])]
            _hover_at(ctx, wx, hover_y, wz, fly_command, ctx.progress.get("hover_tol", HOVER_TOL), targets)
            _start_printer(ctx, band)   # only once in position; also re-asserts after pauses
            _dwell(ctx, name, band, box, stall_seconds, dwell_max)
        v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=HELD_SAMPLES, count_extra=False)
        ctx.update(layer_todo=_todo(v))
        after = _layer_work(ctx, name, band, cells)
        if v["complete"] or after == 0:             # only wrong blocks left: printing more cannot help
            return v
        if after >= work or _only_held_observers(ctx, v) or _only_hopeless(ctx, v):
            return v                                # a pass that did nothing: the next one would not either
        loose = ctx.call("inventory")["totals"]
        if not any(loose.get(k, 0) for k in v.get("needed_items", {})):
            return v                                # out of every material still needed: restock first
        ctx.log(f"layer {_label(band)} pass {attempt}: {_todo(v)} blocks left")
    return v


HOVER_OFF = (0.0, 1.0, -1.0, 2.0, -2.0)
HOVER_UP = (0.0, 0.5, 1.0, -0.5)
HOVER_OFF_TICKS = 4.0       # flight ticks a hover spot one block off the cell's point is worth


def _hover_at(ctx: JobCtx, wx, hy, wz, fly_command, tol, targets=()):
    """Choose a reachable hover position near the cell. When targets are supplied, prefer positions that
    place the most targets within reach."""
    lo, hi = ctx.progress.get("min"), ctx.progress.get("max")
    cands = [(wx + dx, hy + dy, wz + dz) for dy in HOVER_UP for dx in HOVER_OFF for dz in HOVER_OFF]
    if targets:
        reach = _reach_radius(ctx)
        n = [sum(math.dist((x, y + EYE_HEIGHT, z), (bx + 0.5, by + 0.5, bz + 0.5)) <= reach for bx, by, bz in targets)
             for x, y, z in cands]
        if max(n):
            cands = [c for c, k in zip(cands, n) if k == max(n)]
    k = fly_path_any(ctx, cands, fly_command, tol, top=hi[1] + 2.5 if hi else None,
                     inside=(lo, hi) if lo and hi else None,
                     extra=[math.dist(c, (wx, hy, wz)) * HOVER_OFF_TICKS for c in cands])
    if k is None:
        fly_to(ctx, wx, hy, wz, fly_command, tol=tol, mode="strafe")


GAME_DIR: str | None = None      # set by service.init; used to read other mods' configs
# Foods are safe to "click" with: not blocks, no use-on-block action, and eating needs useItem, not useItemOn.
CLICK_SAFE_FOODS = ("minecraft:golden_carrot", "minecraft:cooked_beef", "minecraft:bread", "minecraft:baked_potato",
                    "minecraft:cooked_porkchop", "minecraft:cooked_chicken", "minecraft:carrot", "minecraft:apple")


def _litematica_tool_item() -> str:
    """Litematica's tool item (default stick): right-clicking with it can move a placement, so never use it."""
    try:
        cfg = json.loads((Path(GAME_DIR) / "config" / "litematica.json").read_text(encoding="utf-8"))
        for section in cfg.values():
            if isinstance(section, dict) and "toolItem" in section:
                return section["toolItem"]
    except (OSError, ValueError, TypeError):
        pass
    return "minecraft:stick"


def _resync_hand(ctx: JobCtx) -> int | None:
    """Pick a hotbar slot whose right-click cannot interact with anything while sneaking.

    Vanilla skips the block's own action when the player sneaks and holds any item in either hand,
    so an empty main hand plus a non-empty off hand is ideal. Otherwise use a food item.
    """
    inv = ctx.call("inventory")
    slots = {s["slot"]: s["id"] for s in inv["slots"]}
    tool_item = _litematica_tool_item()
    empty = next((i for i in range(9) if i not in slots), None)
    if 40 in slots and slots[40] != tool_item and empty is not None:
        return empty
    return next((i for i in range(9) if slots.get(i) in CLICK_SAFE_FOODS and slots[i] != tool_item), None)


RESYNC_CLICK_S = 0.4     # Estimated seconds per click for choosing a layer resynchronization method.
REFRESH_LOW = 2          # the lowest render distance
REFRESH_SPEED = 8.0      # metres a second, on average, out to where the chunks drop and back
REFRESH_SETTLE = 2.0     # seconds for the server to drop the chunks


def _layer_blocks(ctx: JobCtx, band) -> int:
    """Blocks standing in the band inside the footprint (what a click resync clicks)."""
    bounds = _build_region(ctx) or ctx.progress
    (ax, _, az), (bx, _, bz) = bounds["min"], bounds["max"]
    ny = band[1] - band[0] + 1
    step, n = max(1, BLOCKS_MAX // ((bz - az + 1) * ny)), 0
    for x1 in range(ax, bx + 1, step):
        r = ctx.call("blocks", x1=x1, y1=band[0], z1=az, x2=min(bx, x1 + step - 1), y2=band[1], z2=bz)
        n += sum(1 for d in r["data"] if not r["palette"][d].startswith(("minecraft:air", "minecraft:cave_air", "?")))
    return n


def _refresh_layer(ctx: JobCtx, pl, cells, band, hover_y, fly_command, placed: int):
    """Refresh a suspected stale layer by resynchronizing a small set of blocks or reloading the surrounding
    chunks."""
    try:
        methods = ctx.call("methods") or []
    except BridgeError:
        methods = []
    low = "render_distance" in methods
    view = REFRESH_LOW if low else _render_distance(ctx)
    out = (view + 2) * 16                  # metres off the footprint's edge: its chunks are out of range there
    trip = 2 * (out + 16) / REFRESH_SPEED + REFRESH_SETTLE + 5
    blocks = _layer_blocks(ctx, band)
    if blocks * RESYNC_CLICK_S <= trip:
        _resync_layer(ctx, cells, band, hover_y, fly_command)
        return
    (ax, _, az), (bx, _, bz) = pl["min"], pl["max"]
    px, py, pz = ctx.call("status")["pos"]
    side = min([(ax - out, min(max(pz, az), bz)), (bx + 1 + out, min(max(pz, az), bz)),
                (min(max(px, ax), bx), az - out), (min(max(px, ax), bx), bz + 1 + out)],
               key=lambda s: math.dist(s, (px, pz)))
    ctx.call("printer_stop")
    ctx.log(f"layer {_label(band)}: refreshing the build's chunks from {out} m off its edge "
            f"({'render distance ' + str(REFRESH_LOW) + ' for a moment' if low else 'out of view range'}) "
            f"instead of clicking {blocks} blocks")
    ensure_flying(ctx, fly_command)
    fly_to(ctx, side[0], py, side[1], fly_command)
    before = None
    try:
        if low:
            before = ctx.call("render_distance", value=REFRESH_LOW)["before"]
        ctx.sleep(REFRESH_SETTLE)
    finally:
        if before is not None:             # the user's own setting back, whatever happens
            ctx.bridge.call("render_distance", value=before)
    fly_to(ctx, px, py, pz, fly_command)
    end = time.time() + LOAD_WAIT
    while time.time() < end:
        result = _verify(ctx, name=ctx.progress.get("placement"), y_min=band[0], y_max=band[1],
                         samples=0, count_extra=False, allow_unloaded=True)
        if not (result["unloaded"] or result.get("unloaded_margin")):
            break
        ctx.sleep(1.0)


def _render_distance(ctx: JobCtx) -> int:
    """The client's render distance from its options file (an older bridge cannot read it): an upper bound of
    the range the server sends chunks in."""
    try:
        for line in (Path(GAME_DIR) / "options.txt").read_text(encoding="utf-8").splitlines():
            if line.startswith("renderDistance:"):
                return int(line.split(":", 1)[1])
    except (OSError, TypeError, ValueError):
        pass
    return 12


def _resync_layer(ctx: JobCtx, cells, band, hover_y, fly_command):
    """Make the server resend the real state of every block we see in this layer.

    The server answers each right-click on a block with block updates for that position and its
    neighbour, which clears ghost blocks. We sneak (plus jump, so flight does not sink) with a hand
    chosen by _resync_hand, so the click never opens, toggles, places or triggers Litematica's tool.
    """
    tool = _resync_hand(ctx)
    if tool is None:
        ctx.log("resync skipped: need an empty hotbar slot plus an off-hand item, or food in the hotbar")
        return
    ctx.call("printer_stop")
    clicked = 0
    for wx, wz, box in cells:
        b = ctx.call("blocks", x1=box["x1"], y1=band[0], z1=box["z1"], x2=box["x2"], y2=band[1], z2=box["z2"])
        width, depth = box["x2"] - box["x1"] + 1, box["z2"] - box["z1"] + 1      # data order: y, z, x
        targets = [(box["x1"] + i % width, band[0] + i // (width * depth), box["z1"] + i // width % depth)
                   for i, p in enumerate(b["data"])
                   if not b["palette"][p].startswith(("minecraft:air", "minecraft:cave_air", "?"))]
        if not targets:
            continue
        fly_to(ctx, wx, hover_y, wz, fly_command, tol=ctx.progress.get("hover_tol", HOVER_TOL), mode="strafe")
        ctx.call("select_slot", slot=tool)
        ctx.call("hold_keys", keys=["sneak", "jump"], ticks=200)
        ctx.sleep(0.15)                      # let the server see us sneaking
        for x, ty, z in targets:
            try:
                ctx.call("use_block", x=x, y=ty, z=z, face="up")
                clicked += 1
            except BridgeError as e:
                if e.code != "OUT_OF_REACH":
                    raise
            ctx.sleep(0.05)
        ctx.call("task_cancel")
    ctx.sleep(1.0)                           # wait for the server's block updates
    ctx.log(f"resync: re-requested {clicked} blocks on layer {_label(band)}")


RING_STEP = 2         # exit spots this far apart along each side of the footprint
RING_FAR = 24         # and none further off than this (the snapshot to plan in stays small on a big build)


def _other_placements(ctx: JobCtx) -> list:
    """(min, max) of every other enabled placement: no exit or ground spot inside one."""
    try:
        return [(q["min"], q["max"]) for q in ctx.call("lit_placements")
                if q.get("min") and q.get("enabled", True) and q.get("name") != ctx.progress.get("placement")]
    except BridgeError:
        return []


def _ring(footprint: tuple, here, others=(), gap=2.5, step=RING_STEP, far=RING_FAR) -> list:
    """(x, z) points round the footprint (min_x, max_x, min_z, max_z), `gap` beyond its edges (one block more on
    the max sides, as the old exits), outside other placements; the nearest first, none past `far` beyond the
    nearest eight."""
    min_x, max_x, min_z, max_z = footprint
    lo_x, hi_x, lo_z, hi_z = min_x - gap, max_x + 1 + gap, min_z - gap, max_z + 1 + gap
    pts = set()
    x = lo_x
    while x <= hi_x + 1e-9:
        pts |= {(x, lo_z), (x, hi_z)}
        x += step
    z = lo_z
    while z <= hi_z + 1e-9:
        pts |= {(lo_x, z), (hi_x, z)}
        z += step
    pts = [p for p in pts if not any(a[0] - 1 <= p[0] <= b[0] + 2 and a[2] - 1 <= p[1] <= b[2] + 2
                                     for a, b in others)]
    pts.sort(key=lambda p: math.dist(p, (here[0], here[2])))
    return [p for k, p in enumerate(pts) if k < 8 or math.dist(p, (here[0], here[2])) <= far]


def _approach_from_outside(ctx: JobCtx, fly_command: str, footprint: tuple, layer_y: int, hover_y: float):
    """If we are under the layer inside the footprint, leave sideways, climb outside, then come back in."""
    min_x, max_x, min_z, max_z = footprint
    px, py, pz = ctx.call("status")["pos"]
    inside = min_x - 1 <= px <= max_x + 2 and min_z - 1 <= pz <= max_z + 2
    if not inside or py >= layer_y - 0.5:     # feet at or above the layer: nothing can be over our head
        return
    # the planner finds the way up from where we are, round whatever is in the way
    cx, cz = min(max(px, min_x + 0.5), max_x + 0.5), min(max(pz, min_z + 0.5), max_z + 0.5)
    if fly_path(ctx, (cx, hover_y, cz), fly_command, HOVER_TOL, top=hover_y + 1):
        return
    # whichever point round the footprint, at hover height, is quickest to reach: out and up round
    # whatever is in the way, never into another placement
    others = _other_placements(ctx)
    ring = _ring(footprint, (px, py, pz), others)
    k = fly_path_any(ctx, [(x, hover_y, z) for x, z in ring], fly_command, HOVER_TOL, top=hover_y + 1)
    if k is not None:
        ctx.log(f"below layer inside footprint; left via {ring[k][0]:.1f},{ring[k][1]:.1f} and climbed")
        return
    # no plan: the nearest side, 2.5 blocks beyond its edge, whose way out and up is clear
    exits = sorted([(min_x - 2.5, pz), (max_x + 3.5, pz), (px, min_z - 2.5), (px, max_z + 3.5)],
                   key=lambda e: abs(e[0] - px) + abs(e[1] - pz))
    exits = [e for e in exits if not any(a[0] - 1 <= e[0] <= b[0] + 2 and a[2] - 1 <= e[1] <= b[2] + 2
                                         for a, b in others)] or exits
    clear = [e for e in exits if _open_path(ctx, (px, py, pz), (e[0], py, e[1]))
             and _open_path(ctx, (e[0], py, e[1]), (e[0], hover_y, e[1]))]
    ex, ez = (clear or exits)[0]
    ctx.log(f"below layer inside footprint; leaving via {ex:.1f},{ez:.1f} before climbing"
            + ("" if clear else " (no side is clear; trying the nearest)"))
    fly_to(ctx, ex, py, ez, fly_command)
    fly_to(ctx, ex, hover_y, ez, fly_command)


def _dwell(ctx: JobCtx, name: str, band: tuple[int, int], box: dict, stall_seconds: float, dwell_max: float):
    start = last_change = time.monotonic()
    best = None
    while time.monotonic() - start < dwell_max:
        ctx.sleep(0.5)
        wait_until_playable(ctx)
        v = _verify(ctx, name=name, y_min=band[0], y_max=band[1], samples=CELL_SAMPLES, count_extra=False, **box)
        if _todo(v) and not ctx.call("printer_config", names=["workingSwitch"]).get("workingSwitch") == "true":
            _start_printer(ctx, band)   # a safety reflex (eating/evading) turned it off
        todo = _cell_work(v)        # tuning clicks too: a note block half tuned is not done
        if todo == 0:
            return
        if best is None or todo < best:
            best, last_change = todo, time.monotonic()
        elif time.monotonic() - last_change > stall_seconds:
            return
