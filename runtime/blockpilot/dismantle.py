"""Dismantle a placement: break only blocks that match the schematic, top-down, and pick everything up.

Safety: a position is broken only if the world holds the same block the schematic expects there, so
nothing that is not part of this build is ever touched; mismatches are skipped and reported.
Speed: mining while airborne is 5x slower in vanilla, so for ordinary blocks the player lands on the
layer (flight is kept: "landing does not exit flight" is switched on during jobs) and breaks the block
under its feet last.
Pickup: layers are removed from the top so no closed cavity can trap drops, and drops (identified by
their age: spawned since the job started) are collected after every cell. Drops get a random push, so a
block counts as safe only if all 3x3 columns under it have a dry collision surface before any hazard:
  - nothing solid right under it ("catch"): break it from directly below, the drop falls onto us;
  - open next to it ("edge"): break it from beside/below on the open side, inside pickup range.
"""
import math
import time

from . import pathing, skills, storage
from .bridge import BridgeError
from .jobs import JobCtx, SkillError

AIR = ("minecraft:air", "minecraft:cave_air", "minecraft:void_air")


def _bare(state: str) -> str:
    return state.split("[", 1)[0]


def _grid_at(grid: dict, box: dict, x: int, y: int, z: int) -> str:
    nx, nz = box["x2"] - box["x1"] + 1, box["z2"] - box["z1"] + 1
    return grid["palette"][grid["data"][((y - box["y1"]) * nz + (z - box["z1"])) * nx + (x - box["x1"])]]


def _physics_at(grid: dict, box: dict, x: int, y: int, z: int) -> dict:
    """Position-specific collision/fluid facts from an opt-in blocks query. Never guess from a block ID."""
    facts = grid.get("physics")
    if facts is None:
        raise SkillError("BRIDGE_UPGRADE_REQUIRED", "safe dismantling needs blocks physics; update the bridge mod",
                         blocked=True)
    nx, nz = box["x2"] - box["x1"] + 1, box["z2"] - box["z1"] + 1
    i = ((y - box["y1"]) * nz + (z - box["z1"])) * nx + x - box["x1"]
    return facts["palette"][facts["data"][i]]


def _drop_supported(grid: dict, box: dict, x: int, z: int, below_y: int) -> bool:
    """Follow the drop downward. A floor below lava/water is not safe; empty collision (rails, torches)
    does not catch it. Partial collision is uncertain, so use the existing edge/catch handling instead."""
    for y in range(below_y - 1, box["y1"] - 1, -1):
        facts = _physics_at(grid, box, x, y, z)
        if not facts.get("loaded") or facts.get("fluid") != "none" or facts.get("hazard"):
            return False
        if facts.get("supports_drops"):
            return True
        if facts.get("collision"):
            return False
    return False


NEIGHBOURS = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1))


def _layer_targets(ctx: JobCtx, bounds, y: int) -> tuple[list, list]:
    """(positions to break, mismatches) on layer y.
    Position = (x, y, z, block, mode, open_dir); mode is "normal", "edge" or "catch" (see module doc)."""
    (min_x, min_y, min_z), (max_x, _, max_z) = bounds
    targets, mismatches = [], []
    # A drop falls until something stops it: down to 3 under the build's base is still caught there.
    # Tile the layer so each query stays under the bridge's 4096-block limit (one ring extra).
    low = min(y - 3, min_y - 3)
    tile = max(1, min(16, int((4096 / (y - low + 1)) ** 0.5) - 2))
    for tx in range(min_x, max_x + 1, tile):
        for tz in range(min_z, max_z + 1, tile):
            ebox = dict(x1=tx, x2=min(tx + tile - 1, max_x), z1=tz, z2=min(tz + tile - 1, max_z), y1=y, y2=y)
            box = dict(x1=ebox["x1"] - 1, x2=ebox["x2"] + 1, z1=ebox["z1"] - 1, z2=ebox["z2"] + 1, y1=low, y2=y)
            world = ctx.call("blocks", physics=True, **box)
            expect = ctx.call("lit_expected", **ebox)

            def solid_below(cx, cz):
                return _drop_supported(world, box, cx, cz, y)

            for x in range(ebox["x1"], ebox["x2"] + 1):
                for z in range(ebox["z1"], ebox["z2"] + 1):
                    have, want = _grid_at(world, box, x, y, z), _grid_at(expect, ebox, x, y, z)
                    if _bare(have) in AIR or have.startswith("?"):
                        continue
                    if _bare(have) != _bare(want):
                        mismatches.append({"pos": [x, y, z], "world": have, "schematic": want})
                        continue
                    if not solid_below(x, z):
                        targets.append((x, y, z, have, "catch", (0, 0)))
                        continue
                    open_dir = next(((dx, dz) for dx, dz in NEIGHBOURS if not solid_below(x + dx, z + dz)), None)
                    targets.append((x, y, z, have, "edge" if open_dir else "normal", open_dir or (0, 0)))
    return targets, mismatches


def _stand_point(ctx: JobCtx, box: dict, y: int, here: list, bounds=None):
    """The best of _stand_points (nearest the cell's middle), or None."""
    spots = _stand_points(ctx, box, y, here, bounds)
    return spots[0][1] if spots else None


def _stand_points(ctx: JobCtx, box: dict, y: int, here: list, bounds=None) -> list:
    """Where to stand (on the ground, for full mining speed) while breaking this cell's blocks on layer y.
    Any solid top surface from y down to y-3 qualifies if the player's 2-block column above it is free and
    every block in the cell stays within reach; a block of this layer itself may be used (it is broken
    last). Outside the placement's footprint (bounds) the spot must also be open up to the probe's top:
    there it may be a pocket in a neighbouring build. Returns [(score, (x, feet_y, z,
    standing_on_target_or_None))], the best (lowest score: nearest the cell's middle, on a block of the
    cell) first; empty if nowhere fits."""
    probe = dict(x1=box["x1"] - 1, x2=box["x2"] + 1, z1=box["z1"] - 1, z2=box["z2"] + 1, y1=y - 3, y2=y + 3)
    grid = ctx.call("blocks", **probe)
    targets = {(t[0], t[1], t[2]): t for t in here}
    cx, cz = (box["x1"] + box["x2"] + 1) / 2, (box["z1"] + box["z2"] + 1) / 2
    found = []
    for x in range(probe["x1"], probe["x2"] + 1):
        for z in range(probe["z1"], probe["z2"] + 1):
            outside = bounds is not None and not (bounds[0][0] <= x <= bounds[1][0] and bounds[0][2] <= z <= bounds[1][2])
            for s in range(y, y - 4, -1):                       # highest solid surface first
                if _bare(_grid_at(grid, probe, x, s, z)) in AIR:
                    continue
                above = range(1, probe["y2"] - s + 1) if outside else (1, 2)
                if any(_bare(_grid_at(grid, probe, x, s + d, z)) not in AIR for d in above):
                    break                                        # no headroom here
                eye = (x + 0.5, s + 1 + 1.62, z + 0.5)
                if all(((t[0] + .5 - eye[0]) ** 2 + (t[1] + .5 - eye[1]) ** 2 + (t[2] + .5 - eye[2]) ** 2) ** .5 <= 4.2
                       for t in here):
                    score = abs(x + .5 - cx) + abs(z + .5 - cz) + (0 if (x, s, z) in targets else 0.5)
                    found.append((score, (x + 0.5, s + 1, z + 0.5, targets.get((x, s, z)))))
                break
    return sorted(found, key=lambda f: f[0])


STAND_SCORE_TICKS = 2.0     # flight ticks a spot one block further from the cell's middle is worth


PICKUP_OFF_TICKS = 4.0      # flight ticks a pickup spot one block further from the item is worth
PICKUP_TRIES = 2            # times an item is flown to and stays on the ground before it waits for later


def _reach_item(ctx: JobCtx, pos, fly_command: str) -> bool:
    """Get within pickup range of a dropped item, trying spots around it if the exact one is blocked.
    Direct moves only (no climb-around fallback), so a blocked spot fails fast. With the path planner: only to
    spots the body fits in, along a planned way, and at once False when there is none (blind tries at an item
    shut in between hoppers bobbed up and down for two minutes: each stuck move jumps to free itself)."""
    skills.ensure_flying(ctx, fly_command)
    ix, iy, iz = pos
    if skills._planner_on():
        here = tuple(ctx.call("status")["pos"])
        box = pathing.region(here, pos)
        try:
            vox = pathing.Voxels(ctx.call("voxels", **box)) if box else None
        except BridgeError:
            vox = None
        if vox is not None:
            spots = pathing.pickup_spots(vox, pos, here)
            if not spots:
                ctx.log(f"no room next to the dropped item at {[round(v, 2) for v in pos]}")
                return False
            # every spot it is picked up from: the planner takes the quickest one it can get to (one at a time,
            # each spot that could not be reached cost a snapshot and a search of its own)
            # the nearer the item, the more room for an inexact arrival: a little dearer the further off
            return skills.fly_path_any(ctx, spots, fly_command, 0.25,
                                       extra=[math.dist(s, pos) * PICKUP_OFF_TICKS for s in spots]) is not None
    for dx, dz in ((0, 0), (0.7, 0), (-0.7, 0), (0, 0.7), (0, -0.7), (0.6, 0.6), (-0.6, -0.6), (0.6, -0.6), (-0.6, 0.6)):
        ok, _ = skills._run_goto(ctx, ix + dx, iy, iz + dz, 0.3)
        if ok:
            return True
    return False


def _land(ctx: JobCtx) -> bool:
    """Stand on the block below with flight switched off: a flying player only counts as on the ground
    while pushing down, and mining in the air is 5x slower. Call _take_off() before removing the support."""
    ctx.call("set_flying", flying=False)
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        ctx.sleep(0.1)
        if ctx.call("status").get("on_ground"):
            return True
    _take_off(ctx)
    return False


def _take_off(ctx: JobCtx):
    ctx.call("set_flying", flying=True)


def _hover_point(ctx: JobCtx, wx: float, wz: float, y: int, box: dict) -> tuple[float, float, float]:
    """A spot above layer y in this cell where the player's 2-high column is free (skipped, non-matching
    blocks stay behind and can sit right where the cell centre would put us)."""
    probe = dict(x1=box["x1"] - 1, x2=box["x2"] + 1, z1=box["z1"] - 1, z2=box["z2"] + 1, y1=y + 1, y2=y + 4)
    grid = ctx.call("blocks", **probe)

    def free(x, z, feet):
        return all(_bare(_grid_at(grid, probe, x, yy, z)) in AIR for yy in range(feet, feet + 2))

    cx, cz = int(wx), int(wz)
    for lift in (0, 1, 2):
        for dx, dz in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
            x, z = cx + dx, cz + dz
            if probe["x1"] <= x <= probe["x2"] and probe["z1"] <= z <= probe["z2"] and free(x, z, y + 1 + lift):
                return x + 0.5, y + 1.3 + lift, z + 0.5
    return wx, y + 4.3, wz


def _get_below(ctx: JobCtx, bounds, y: int, fly_command: str):
    """From above layer y inside the footprint, go round the edge to get underneath it (the layer itself
    blocks the straight way down)."""
    (min_x, _, min_z), (max_x, _, max_z) = bounds
    px, py, pz = ctx.call("status")["pos"]
    inside = min_x - 1 <= px <= max_x + 2 and min_z - 1 <= pz <= max_z + 2
    if not inside or py < y - 1:
        return
    exits = [(min_x - 2.5, pz), (max_x + 3.5, pz), (px, min_z - 2.5), (px, max_z + 3.5)]
    ex, ez = min(exits, key=lambda e: abs(e[0] - px) + abs(e[1] - pz))
    ctx.log(f"going round the edge via {ex:.1f},{ez:.1f} to get under layer y={y}")
    skills.fly_to(ctx, ex, py, ez, fly_command)
    skills.fly_to(ctx, ex, y - 2.0, ez, fly_command)


def _outside_route(ctx: JobCtx, bounds, target, fly_command: str):
    """Fly to `target` (a spot just outside the footprint) without cutting through the build: travel on a
    ring 2.5 blocks outside the footprint (via a corner when needed), change height there, then step in."""
    (min_x, _, min_z), (max_x, _, max_z) = bounds
    lo_x, hi_x, lo_z, hi_z = min_x - 2.5, max_x + 3.5, min_z - 2.5, max_z + 3.5
    tx, ty, tz = target
    px, py, pz = ctx.call("status")["pos"]

    def to_ring(x, z):   # nearest point on the outer ring
        cands = [(lo_x, min(max(z, lo_z), hi_z)), (hi_x, min(max(z, lo_z), hi_z)),
                 (min(max(x, lo_x), hi_x), lo_z), (min(max(x, lo_x), hi_x), hi_z)]
        return min(cands, key=lambda c: abs(c[0] - x) + abs(c[1] - z))

    def crosses(a, b):   # does segment a-b pass over the footprint (expanded by 0.5)?
        for i in range(21):
            x, z = a[0] + (b[0] - a[0]) * i / 20, a[1] + (b[1] - a[1]) * i / 20
            if min_x - 0.5 <= x <= max_x + 1.5 and min_z - 0.5 <= z <= max_z + 1.5:
                return True
        return False

    start, goal = to_ring(px, pz), to_ring(tx, tz)
    path = [start]
    if crosses(start, goal):
        corners = [(lo_x, lo_z), (lo_x, hi_z), (hi_x, lo_z), (hi_x, hi_z)]
        via = next((c for c in sorted(corners, key=lambda c: abs(c[0] - start[0]) + abs(c[1] - start[1]) +
                                      abs(c[0] - goal[0]) + abs(c[1] - goal[1]))
                    if not crosses(start, c) and not crosses(c, goal)), None)
        if via:
            path.append(via)
        else:   # opposite sides: two corners
            a = min(corners, key=lambda c: abs(c[0] - start[0]) + abs(c[1] - start[1]))
            b = min(corners, key=lambda c: abs(c[0] - goal[0]) + abs(c[1] - goal[1]))
            path += [a, b]
    path.append(goal)
    for x, z in path:
        skills.fly_to(ctx, x, py, z, fly_command, tol=0.5)
    skills.fly_to(ctx, goal[0], ty, goal[1], fly_command, tol=0.5)
    skills.fly_to(ctx, tx, ty, tz, fly_command, tol=0.2)


def _leave_footprint(ctx: JobCtx, bounds, fly_command: str):
    """Step out of the footprint at the current height: whichever point round it is quickest to reach, or past
    the nearest edge when there is no plan."""
    (min_x, _, min_z), (max_x, _, max_z) = bounds
    px, py, pz = ctx.call("status")["pos"]
    if not (min_x - 1 <= px <= max_x + 2 and min_z - 1 <= pz <= max_z + 2):
        return
    ring = skills._ring((min_x, max_x, min_z, max_z), (px, py, pz), skills._other_placements(ctx))
    if skills.fly_path_any(ctx, [(x, py, z) for x, z in ring], fly_command, skills.HOVER_TOL,
                           top=bounds[1][1] + 2.5, inside=bounds) is not None:
        return
    exits = [(min_x - 2.5, pz), (max_x + 3.5, pz), (px, min_z - 2.5), (px, max_z + 3.5)]
    ex, ez = min(exits, key=lambda e: abs(e[0] - px) + abs(e[1] - pz))
    skills.fly_to(ctx, ex, py, ez, fly_command)


def _collect_drops(ctx: JobCtx, bounds, y_top: int, started: float, fly_command: str, timeout=45.0, settle=0.5,
                   final: bool = False):
    """Pick up items that spawned since the job started, within the footprint (+3) at or below y_top. One
    that cannot be reached yet is left for a later call, once the layers over it are gone; only the final
    call (final=True) stops for it."""
    (min_x, min_y, min_z), (max_x, _, max_z) = bounds
    deadline = time.monotonic() + timeout
    later, tries = set(), {}
    while time.monotonic() < deadline:
        ctx.sleep(settle)                               # let drops settle
        age_limit = (time.time() - started) * 20 + 40      # started: wall-clock job start
        items = [i for i in ctx.call("items_nearby", radius=48)["items"]
                 if i["age_ticks"] <= age_limit
                 and min_x - 3 <= i["pos"][0] <= max_x + 4 and min_z - 3 <= i["pos"][2] <= max_z + 4
                 and i["pos"][1] <= y_top + 2]
        todo = [i for i in items if tuple(round(v, 1) for v in i["pos"]) not in later]
        if not todo:
            if later:
                ctx.log(f"{len(later)} dropped items out of reach for now; picked up later: {sorted(later)[:3]}")
            return
        key = tuple(round(v, 1) for v in todo[0]["pos"])
        # reached and still lying there: not picked up from there
        tries[key] = tries.get(key, 0) + 1
        if tries[key] > PICKUP_TRIES:
            ctx.log(f"the item at {list(key)} was not picked up from beside it")
            if not final:
                later.add(key)
                continue
            raise SkillError("PICKUP_BLOCKED", f"the dropped item at {todo[0]['pos']} is not picked up from beside it",
                             {"items": [[i["pos"], i["id"], i["count"]] for i in todo[:10]]}, blocked=True)
        if not _reach_item(ctx, todo[0]["pos"], fly_command):
            if not final:
                later.add(tuple(round(v, 1) for v in todo[0]["pos"]))
                continue
            raise SkillError("PICKUP_BLOCKED", f"cannot get next to the dropped item at {todo[0]['pos']}",
                             {"items": [[i["pos"], i["id"], i["count"]] for i in todo[:10]]}, blocked=True)
    left = [i for i in ctx.call("items_nearby", radius=48)["items"] if i["age_ticks"] <= (time.time() - started) * 20 + 40]
    raise SkillError("PICKUP_TIMEOUT", "some dropped items could not be reached; check items_nearby",
                     {"items": [[i["pos"], i["id"], i["count"]] for i in left[:10]]}, blocked=True)


SLAB = 3            # layers mined from one spot in safe (all-"normal") cells
ROOM_SLOTS = 4      # fewer empty slots than this: store the gains before mining on
EDGE_GROUP = 1.4    # edge blocks within this horizontal distance of the spot are mined together


# Hoppers that can take a drop. A broken block's drop spawns up to 0.25 off the block's centre with a random push
# of up to 0.1 a tick sideways, so it can come down in any of the 3x3 columns under the block; it falls until it
# lands on something it collides with. A hopper it lands on sucks it in (and passes it on down the machine) if
# the hopper is enabled (not powered) and the block over it is not a full block or a container (with one of
# those above, a hopper pulls from it instead, or not at all).
DROP_DEPTH = 16      # how far down a drop is followed
# blocks a falling drop goes through (no collision box)
PASS_THROUGH = {"air", "cave_air", "void_air", "redstone_wire", "torch", "wall_torch", "soul_torch",
                "soul_wall_torch", "redstone_torch", "redstone_wall_torch", "lever", "tripwire", "tripwire_hook",
                "short_grass", "tall_grass", "fern", "large_fern", "dead_bush", "vine", "glow_lichen", "sculk_vein",
                "water", "lava", "fire", "soul_fire", "light", "structure_void", "sugar_cane", "kelp", "kelp_plant",
                "seagrass", "tall_seagrass", "cobweb", "nether_portal", "dandelion", "poppy", "blue_orchid",
                "allium", "azure_bluet", "oxeye_daisy", "cornflower", "lily_of_the_valley", "wither_rose",
                "torchflower", "sunflower", "lilac", "rose_bush", "peony", "pink_petals", "brown_mushroom",
                "red_mushroom", "crimson_roots", "warped_roots", "nether_sprouts", "hanging_roots", "spore_blossom"}
PASS_SUFFIX = ("rail", "_button", "_pressure_plate", "_sign", "_banner", "_sapling", "_tulip", "_coral",
               "_coral_fan", "_coral_wall_fan", "_fungus")
# not a full block over a hopper: items can still get into it from above
NOT_FULL = ("slab", "stairs", "_wall", "fence", "pane", "iron_bars", "chain", "trapdoor", "door", "lantern",
            "carpet", "repeater", "comparator", "snow", "_head", "skull", "flower_pot", "potted_", "candle",
            "end_rod", "lightning_rod", "piston_head", "_bed", "campfire", "lectern", "grindstone",
            "stonecutter", "enchanting_table", "daylight_detector", "sculk_sensor", "amethyst_cluster", "_bud",
            "dripleaf", "azalea", "bamboo", "cactus", "cake", "farmland", "dirt_path", "soul_sand", "honey_block",
            "mud", "anvil", "bell", "cauldron", "scaffolding", "conduit", "sea_pickle", "turtle_egg", "ladder")
# over a hopper these feed it (or block it) instead of letting items in
CONTAINERS = ("chest", "barrel", "shulker_box", "furnace", "smoker", "dropper", "dispenser", "brewing_stand",
              "crafter", "jukebox", "chiseled_bookshelf", "decorated_pot", "hopper", "composter")


def _passes(state: str) -> bool:
    b = _bare(state).removeprefix("minecraft:")
    return b in PASS_THROUGH or b.endswith(PASS_SUFFIX)


def _sucks_from_above(state: str, above: str) -> bool:
    """A hopper with this state takes items that land on it, given the block over it."""
    if _bare(state) != "minecraft:hopper" or "enabled=false" in state:
        return False
    a = _bare(above).removeprefix("minecraft:")
    if any(k in a for k in CONTAINERS):
        return False
    return _passes(above) or any(k in a for k in NOT_FULL)


def _hoppers_under(ctx: JobCtx, pos, gone: set) -> list:
    """Hoppers a drop from pos could fall into, with every block in `gone` (and pos) counted as broken."""
    x, y, z = pos
    box = dict(x1=x - 1, y1=y - DROP_DEPTH, z1=z - 1, x2=x + 1, y2=y + 1, z2=z + 1)
    grid = ctx.call("blocks", **box)

    def at(cx, cy, cz):
        if (cx, cy, cz) in gone or (cx, cy, cz) == tuple(pos):
            return "minecraft:air"
        return _grid_at(grid, box, cx, cy, cz)

    found = []
    for dx in (-1, 0, 1):
        for dz in (-1, 0, 1):
            cx, cz = x + dx, z + dz
            if (dx or dz) and not _passes(at(cx, y, cz)):
                continue                       # walled off: the drop cannot get into that column
            for cy in range(y - 1, y - DROP_DEPTH - 1, -1):
                st = at(cx, cy, cz)
                if _passes(st):
                    continue
                if _sucks_from_above(st, at(cx, cy + 1, cz)):
                    found.append((cx, cy, cz))
                break                          # landed
    return found


def hopper_order(ctx: JobCtx, targets: list, veto=None, dismantling: bool = False) -> tuple[list, list, list]:
    """Break order that keeps drops out of hoppers: a hopper a drop could fall into is broken before the
    block (and the same check runs for the hopper's own drop). Only hoppers that are part of the build
    (the schematic has a hopper there) are broken; a block over anyone else's hopper is not broken at all.
    veto(pos) may refuse a hopper (a reason, or None): then the block over it waits too. dismantling: the
    build's own hoppers are left alone, they come down later with what fell into them. Returns (order,
    hoppers added to it, blocked targets with the reason)."""
    expected = lambda p: _expected(ctx, p)     # no schematic there: no hopper counts as ours
    wanted = {tuple(t[:3]) for t in targets}
    order, added, blocked, gone = [], [], [], set()

    def visit(pos, chain) -> str | None:
        for h in _hoppers_under(ctx, pos, gone):
            if h in gone or h in chain:
                continue
            if h not in wanted and _bare(expected(h)) != "minecraft:hopper":
                return f"its drop could fall into the hopper at {list(h)}, which is not part of the build"
            if dismantling:
                continue
            if h not in wanted and veto and (no := veto(h)):
                return f"its drop could fall into the hopper at {list(h)}, and {no}"
            why = visit(h, chain | {h})
            if why:
                return why
            if h not in gone:
                gone.add(h)
                order.append(list(h))
                if h not in wanted:
                    added.append(list(h))
        return None

    for t in targets:
        pos = tuple(t[:3])
        if pos in gone:
            continue
        why = visit(pos, {pos})
        if why:
            blocked.append({"pos": list(pos), "reason": why})
            continue
        gone.add(pos)
        order.append(list(pos))
    return order, added, blocked


# blocks that stand on the block under them, and those that hang on the side of one (facing away from it):
# they pop off once it is broken, and a popped item flies off sideways, past the hopper check
ON_FLOOR = ("redstone_wire", "repeater", "comparator", "torch", "soul_torch", "redstone_torch", "snow", "cake",
            "bell")
ON_FLOOR_SUFFIX = ("rail", "carpet", "_pressure_plate", "_sign", "_banner", "_sapling", "_coral", "_coral_fan",
                   "candle")
ON_WALL = ("wall_torch", "soul_wall_torch", "redstone_wall_torch", "ladder", "tripwire_hook")
ON_WALL_SUFFIX = ("_wall_sign", "_wall_banner", "_coral_wall_fan")
SIDES = {"north": (0, 0, -1), "south": (0, 0, 1), "east": (1, 0, 0), "west": (-1, 0, 0)}


def _expected(ctx: JobCtx, p) -> str:
    try:
        return ctx.call("lit_expected", x1=p[0], y1=p[1], z1=p[2], x2=p[0], y2=p[1], z2=p[2])["palette"][0]
    except BridgeError:    # no schematic here
        return "minecraft:air"


def riders(ctx: JobCtx, pos) -> list[tuple[tuple, str]]:
    """Blocks that hang on the block at pos (on top, under it, or on a side), with their states."""
    x, y, z = pos
    r = ctx.call("blocks", x1=x - 1, y1=y - 1, z1=z - 1, x2=x + 1, y2=y + 1, z2=z + 1)
    at = lambda dx, dy, dz: r["palette"][r["data"][((dy + 1) * 3 + dz + 1) * 3 + dx + 1]]
    face = lambda st: (st.partition("face=")[2].split(",")[0].rstrip("]")
                       if _bare(st).removeprefix("minecraft:") == "lever" or _bare(st).endswith("_button") else None)
    out = []
    st = at(0, 1, 0)
    b = _bare(st).removeprefix("minecraft:")
    if (b in ON_FLOOR or (b.endswith(ON_FLOOR_SUFFIX) and not b.endswith(ON_WALL_SUFFIX)) or face(st) == "floor"):
        out.append(((x, y + 1, z), st))
    st = at(0, -1, 0)
    if face(st) == "ceiling" or (_bare(st) == "minecraft:lantern" and "hanging=true" in st):
        out.append(((x, y - 1, z), st))
    for name, (dx, _, dz) in SIDES.items():
        st = at(dx, 0, dz)
        b = _bare(st).removeprefix("minecraft:")
        if (b in ON_WALL or b.endswith(ON_WALL_SUFFIX) or face(st) == "wall") and f"facing={name}" in st:
            out.append(((x + dx, y, z + dz), st))
    return out


def _with_riders(ctx: JobCtx, targets: list, veto) -> tuple[list, list, list]:
    """Targets with what hangs on them put in front, to be broken first (their drops then fall straight down)
    and put back once the target stands again. A target whose riders are not the build's own, or whose rider's
    removal veto refuses, is not broken at all. Returns (targets, riders, blocked)."""
    wanted = {tuple(t[:3]) for t in targets}
    out, extra, blocked = [], [], []
    for t in targets:
        rs = [(p, st) for p, st in riders(ctx, tuple(t[:3])) if p not in wanted and list(p) not in extra]
        why = None
        for p, st in rs:
            if _bare(_expected(ctx, p)) != _bare(st):
                why = f"{_bare(st)} at {list(p)} hangs on it and is not part of the build"
            elif veto and (no := veto(p)):
                why = f"{_bare(st)} at {list(p)} hangs on it, and {no}"
            if why:
                break
        if why:
            blocked.append({"pos": list(t[:3]), "reason": why})
            continue
        extra += [list(p) for p, _ in rs]
        out += [list(p) for p, _ in rs] + [t]
    return out, extra, blocked


def flood(ctx: JobCtx, pos) -> str | None:
    """Fluid in pos, over it or beside it: once pos is broken it remains or runs into the gap and down
    through the machine. Returns the reason, or None."""
    x, y, z = pos
    box = dict(x1=x - 1, y1=y, z1=z - 1, x2=x + 1, y2=y + 1, z2=z + 1)
    r = ctx.call("blocks", physics=True, **box)
    for dx, dy, dz in ((0, 0, 0), (0, 1, 0), (1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1)):
        p = (x + dx, y + dy, z + dz)
        facts = _physics_at(r, box, *p)
        if not facts.get("loaded"):
            return f"fluid state at {list(p)} is unknown (unloaded)"
        fluid = facts.get("fluid", "unknown")
        if fluid != "none":
            return f"{fluid} at {list(p)} would remain or run into the gap"
    return None


def _break_many(ctx: JobCtx, targets: list, fly_before_last: bool = False, guard: dict | None = None,
                veto=None, reach=None, dismantling: bool = False) -> int:
    """Break blocks in order, hoppers their drops could fall into first (hopper_order). guard, when given,
    gets "hoppers" (build hoppers broken on the way, for the caller to put back) and "blocked" (targets
    left standing). reach(pos), when given, moves to where pos can be broken: used when a hopper cannot be
    broken from here. With a guard, what hangs on a target is broken first too (guard["riders"], to put
    back once the target stands). Nothing is broken that has water or lava over or beside it (flood).
    Returns blocks broken."""
    # Never anything with water or lava over or beside it, and never a hopper like that broken for a
    # target's drop: in a build and in a dismantle alike
    held, dry = [], []
    for t in targets:
        if why := flood(ctx, tuple(t[:3])):
            held.append({"pos": list(t[:3]), "reason": why})
        else:
            dry.append(t)
    targets = dry
    user_veto = veto
    veto = lambda p: flood(ctx, tuple(p)) or (user_veto(p) if user_veto else None)
    if guard is not None:
        targets, extra, more = _with_riders(ctx, targets, veto)
        held += more
        if extra:
            ctx.log(f"breaking {len(extra)} blocks that hang on it first so they do not pop off: {extra[:5]}")
        guard.setdefault("riders", []).extend(extra)
    order, added, blocked = hopper_order(ctx, targets, veto, dismantling)
    blocked += held
    if added:
        ctx.log(f"breaking {len(added)} hoppers first so drops do not fall into them: {added[:5]}")
    broken, gone, moved = 0, [], False
    for h in added:            # one at a time, in order: a hopper only once those its drop could reach are gone
        broken += _break_list(ctx, [h], False)
        if _stands_hopper(ctx, h) and reach is not None:
            reach(h)
            moved = True
            broken += _break_list(ctx, [h], False)
        if _stands_hopper(ctx, h):
            ctx.log(f"hopper {h} could not be broken; not breaking what its removal was for")
            break
        gone.append(h)
    left = [tuple(h) for h in added if h not in gone]
    if left:
        for t in [p for p in order if p not in added]:
            if any(h in left for h in _hoppers_under(ctx, tuple(t), set(map(tuple, gone)))):
                blocked.append({"pos": t, "reason": "a hopper under it could not be broken first"})
    if blocked:
        ctx.log(f"not breaking {len(blocked)} blocks: {blocked[:3]}")
    rest = [p for p in order if p not in added and not any(b["pos"] == p for b in blocked)]
    if rest and moved:
        reach(rest[0])
    broken += _break_list(ctx, rest, fly_before_last) if rest else 0
    if guard is not None:
        guard.setdefault("hoppers", []).extend(gone)
        guard.setdefault("blocked", []).extend(blocked)
    return broken


def _stands_hopper(ctx: JobCtx, h) -> bool:
    return _bare(ctx.call("blocks", x1=h[0], y1=h[1], z1=h[2], x2=h[0], y2=h[1], z2=h[2])["palette"][0]) \
        == "minecraft:hopper"


def _break_list(ctx: JobCtx, targets: list, fly_before_last: bool = False) -> int:
    """Break blocks in order with the mod's break_list task (tool choice, no round trip per block).
    Survives interruptions (safety reflex, user pause) by re-issuing the list; returns blocks broken."""
    positions = [[t[0], t[1], t[2]] for t in targets]
    broken = 0
    while positions:
        task_id = ctx.call("break_list", positions=positions, fly_before_last=fly_before_last)["id"]
        while True:
            ctx.sleep(0.15)
            t = ctx.call("task")
            if t.get("id") != task_id or t["state"] != "running":
                break
        broken += (t.get("progress") or {}).get("broken", 0) if t.get("id") == task_id else 0
        if t.get("id") == task_id and (silk := (t.get("progress") or {}).get("needs_silk_touch")):
            # left standing: without silk touch they would drop nothing or something else (sea lanterns)
            seen = ctx.progress.get("needs_silk_touch") or []
            ctx.update(needs_silk_touch=seen + [p for p in silk if p not in seen])
        if t.get("id") == task_id and t["state"] in ("done", "failed"):
            return broken
        ctx.checkpoint()                    # interrupted: wait out pauses, then retry what is left
        left = []
        for x, y, z in positions:
            b = ctx.call("blocks", x1=x, y1=y, z1=z, x2=x, y2=y, z2=z)["palette"][0]
            if _bare(b) not in AIR:
                left.append([x, y, z])
        positions = left
    return broken


def _mine_risky(ctx: JobCtx, bounds, risky: list, stats: dict, fly_command: str):
    """Blocks whose drops could fall away: from beside the open side (edge, grouped) or right below (catch)."""
    (min_x, _, min_z), (max_x, _, max_z) = bounds
    edges = [t for t in risky if t[4] == "edge"]
    catches = [t for t in risky if t[4] == "catch"]
    cx, cz = (min_x + max_x + 1) / 2, (min_z + max_z + 1) / 2
    edges.sort(key=lambda t: math.atan2(t[2] + .5 - cz, t[0] + .5 - cx))     # walk round the perimeter
    while edges:
        x, ty, z, block, _, (dx, dz) = edges[0]
        # just below the layer, 1.2 out on the open side: drops start inside pickup range
        spot = (x + 0.5 + dx * 1.2, ty - 1.8, z + 0.5 + dz * 1.2)
        group = [t for t in edges if t[1] == ty and math.hypot(t[0] + .5 - spot[0], t[2] + .5 - spot[2]) <= EDGE_GROUP]
        group = group or [edges[0]]
        edges = [t for t in edges if t not in group]
        inside = min_x <= spot[0] <= max_x + 1 and min_z <= spot[2] <= max_z + 1
        if _fly_near(ctx, spot, group, bounds, fly_command, 0.2):
            pass
        elif inside:
            skills.fly_to(ctx, *spot, fly_command, tol=0.2)
        else:
            _outside_route(ctx, bounds, spot, fly_command)
        stats["broken"] += _break_many(ctx, group, dismantling=True)
        ctx.sleep(0.3)
    if catches:
        _get_below(ctx, bounds, catches[0][1], fly_command)
    catches.sort(key=lambda t: (t[2], t[0] if (t[2] - min_z) % 2 == 0 else -t[0]))   # snake order
    for t in catches:
        spot = (t[0] + 0.5, t[1] - 2.0, t[2] + 0.5)
        if not _fly_near(ctx, spot, [t], bounds, fly_command, 0.3):
            skills.fly_to(ctx, *spot, fly_command, tol=0.3)
        stats["broken"] += _break_many(ctx, [t], dismantling=True)
        ctx.sleep(0.3)


NEAR_OFF = (0.0, 0.4, -0.4, 0.8, -0.8)     # across from the worked-out spot
NEAR_UP = (0.0, -0.5, 0.5)
NEAR_TICKS = 6.0                            # flight ticks a spot one block off the worked-out one is worth
REACH = 4.2


def _fly_near(ctx: JobCtx, spot, targets, bounds, fly_command: str, tol: float) -> bool:
    """To the worked-out spot for breaking targets (drops start in pickup range from there), or one near it
    that reaches them all, whichever the planner gets to quickest with the body clear of blocks, fire and
    lava. False when the planner could not plan: the caller goes its old way."""
    cands = []
    # and the middle of the cell it falls in (in a 1-wide gap only the middle leaves the body room)
    mid = (math.floor(spot[0]) + 0.5 - spot[0], math.floor(spot[2]) + 0.5 - spot[2])
    for oy in NEAR_UP:
        for ox, oz in [(a, b) for a in NEAR_OFF for b in NEAR_OFF] + [mid]:
            c = (spot[0] + ox, spot[1] + oy, spot[2] + oz)
            eye = (c[0], c[1] + 1.62, c[2])
            if all(math.dist(eye, (t[0] + .5, t[1] + .5, t[2] + .5)) <= REACH for t in targets):
                cands.append(c)
    if not cands:
        return False
    k = skills.fly_path_any(ctx, cands, fly_command, tol, top=bounds[1][1] + 2.5, inside=bounds,
                            extra=[math.dist(c, spot) * NEAR_TICKS for c in cands])
    return k is not None


def dismantle(ctx: JobCtx, fly_command: str, name: str | None = None, max_passes: int = 3,
              store: bool = False, spacing: int = 4, stand: bool = True) -> dict:
    pl = skills._find_placement(ctx, name)
    name = pl["name"]
    bounds = (pl["min"], pl["max"])
    (min_x, min_y, min_z), (max_x, max_y, max_z) = bounds
    # wall clock, kept across resumes, so drops from an earlier (interrupted) run still count as ours
    started = ctx.progress.get("started_at") or time.time()
    ctx.update(started_at=started)
    inv_before = ctx.progress.get("inv_before") or ctx.call("inventory")["totals"]   # job-wide baseline
    ctx.update(inv_before=inv_before)
    ctx.call("printer_stop")
    skills.ensure_flying(ctx, fly_command)
    ctx.update(placement=name, layers_total=max_y - min_y + 1, broken=0)
    ctx.log(f"dismantle {name}: {max_x-min_x+1}x{max_y-min_y+1}x{max_z-min_z+1}, top-down")
    skipped, failed = {}, []
    stats = {"broken": 0, "slab_cells": 0}
    cells = skills._cells(min_x, max_x, min_z, max_z, spacing)

    def in_box(t, box, ring=0):
        return box["x1"] - ring <= t[0] <= box["x2"] + ring and box["z1"] - ring <= t[2] <= box["z2"] + ring

    def make_room():
        """Store what this dismantle gained once the inventory is nearly full: a machine's blocks fill some forty
        stacks, and what does not fit is left on the ground for the server's cleanup."""
        if ctx.call("inventory")["empty_main_slots"] >= ROOM_SLOTS:
            return
        totals = ctx.call("inventory")["totals"]
        gained = {k: "all" for k, n in totals.items() if n > inv_before.get(k, 0) and not storage.is_shulker(k)}
        if not gained:
            return
        ctx.log(f"inventory nearly full; storing what the dismantle gained so far: {sorted(gained)}")
        _leave_footprint(ctx, bounds, fly_command)
        # boxes only outside the footprint: inside, a box was opened on the machine's floor beside
        # its observers and pistons, and broken one block off where it stood; beside the build on
        # the ground if there is no room out there within reach
        ctx.update(min=bounds[0], max=bounds[1], restock_outside=True)
        try:
            try:
                storage.deposit(ctx, gained)
            except SkillError as e:
                if e.code != "NO_SHULKER_SPOT" or skills._beside_build(ctx) is None:
                    raise
                storage.deposit(ctx, gained)
        finally:
            ctx.update(restock_outside=False)
        # what went into the warehouse is counted as stored, and the baseline drops with it
        after = ctx.call("inventory")["totals"]
        stored = ctx.progress.get("stored_midway") or {}
        for k in gained:
            stored[k] = stored.get(k, 0) + totals.get(k, 0) - after.get(k, 0)
            inv_before[k] = min(inv_before.get(k, 0), after.get(k, 0))
        ctx.update(inv_before=inv_before, stored_midway=stored)

    def mine_cell(here, box, wx, wz, y_low, y_top, allow_hover=True) -> bool:
        """Break `here` (all in one cell) from one spot, top-down; False if no spot reaches them all."""
        make_room()
        spots = _stand_points(ctx, box, y_low, here, bounds) if stand else []
        if spots:
            # every spot that reaches the whole cell is a goal: the planner flies to the
            # quickest one it can get to
            k = skills.fly_path_any(ctx, [(s[0], s[1] + 0.05, s[2]) for _, s in spots], fly_command, 0.3,
                                    top=bounds[1][1] + 2.5, inside=bounds,
                                    extra=[score * STAND_SCORE_TICKS for score, _ in spots])
            sx, feet, sz, support = spots[k or 0][1]
            if k is None:
                skills.fly_to(ctx, sx, feet + 0.05, sz, fly_command, tol=0.3)
            landed = _land(ctx)                                    # full mining speed on the ground
        elif allow_hover:
            hx, hy, hz = _hover_point(ctx, wx, wz, y_top, box)     # nowhere to stand: mine airborne
            skills.fly_to(ctx, hx, hy, hz, fly_command, tol=0.4)
            landed, support = False, None
        else:
            return False
        order = sorted(here, key=lambda t: -t[1])
        if landed and support:
            order = [t for t in order if t is not support] + [support]   # our support goes last
        stats["broken"] += _break_many(ctx, order, fly_before_last=bool(landed and support), dismantling=True)
        if landed:
            _take_off(ctx)
        _collect_drops(ctx, bounds, y_top, started, fly_command, settle=0.3)
        return True

    # Layers holding water are drained first, from above (fluids.drain), so a wet layer always starts a slab: it
    # is open above only once everything over it is gone.
    from . import fluids
    wet = {p[1] for p, st in fluids._scan(ctx, (min_x, min_y, min_z, max_x, max_y, max_z)).items()
           if fluids._wet(st)}
    slabs, y = [], max_y
    while y >= min_y:
        ys = [y]
        while len(ys) < SLAB and ys[-1] - 1 >= min_y and ys[-1] - 1 not in wet:
            ys.append(ys[-1] - 1)
        slabs.append(ys)
        y = ys[-1] - 1
    held = {}

    # Slabs of up to 3 layers, top-down. Cells whose blocks (in all slab layers, plus a 1-block ring) are all
    # "normal" are mined in one go from one spot; everything else falls back to careful layer-by-layer work.
    for ys in slabs:
        slab_top = ys[0]
        ctx.checkpoint()
        ctx.update(layer_y=slab_top, layer_index=max_y - slab_top + 1)
        if slab_top in wet:
            for p in fluids.drain(ctx, pl, [slab_top], fly_command):
                held[tuple(p)] = {"pos": list(p), "reason": "water remained here after draining"}
        # whatever water is still there (could not be reached, flowing in from outside): what touches it stays
        damp = any(st.startswith(("minecraft:water", "minecraft:lava")) or "waterlogged=true" in st
                   for st in fluids._scan(ctx, (min_x - 1, ys[-1], min_z - 1, max_x + 1, slab_top + 1,
                                                max_z + 1)).values())
        for attempt in range(max_passes):
            by_layer = {}
            for y in ys:
                targets, mismatches = _layer_targets(ctx, bounds, y)
                for m in mismatches:
                    skipped[tuple(m["pos"])] = m
                if damp:
                    for t in targets:
                        if why := flood(ctx, tuple(t[:3])):
                            held[tuple(t[:3])] = {"pos": list(t[:3]), "reason": why}
                targets = [t for t in targets if tuple(t[:3]) not in held]
                # left standing for want of silk touch once already: not flown to again
                silk = {tuple(p) for p in ctx.progress.get("needs_silk_touch") or []}
                by_layer[y] = [t for t in targets if tuple(t[:3]) not in silk]
            everything = [t for y in ys for t in by_layer[y]]
            if not everything:
                break
            done = set()
            if len(ys) > 1:
                for wx, wz, box in cells:
                    region = [t for t in everything if in_box(t, box, ring=1)]
                    here = [t for t in everything if in_box(t, box) and t not in done]
                    if not here or any(t[4] != "normal" for t in region):
                        continue
                    if mine_cell(here, box, wx, wz, min(t[1] for t in here), max(t[1] for t in here),
                                 allow_hover=False):
                        done.update(here)
                        stats["slab_cells"] += 1
            for y in ys:                                            # careful path for the rest
                rest = [t for t in by_layer[y] if t not in done]
                normal = [t for t in rest if t[4] == "normal"]
                for wx, wz, box in cells:
                    here = [t for t in normal if in_box(t, box)]
                    normal = [t for t in normal if t not in here]   # cells overlap: first cell wins
                    if here:
                        mine_cell(here, box, wx, wz, y, y)
                make_room()
                _mine_risky(ctx, bounds, [t for t in rest if t[4] != "normal"], stats, fly_command)
                _collect_drops(ctx, bounds, y, started, fly_command)
            ctx.update(broken=stats["broken"])
        for y in ys:
            left, _ = _layer_targets(ctx, bounds, y)
            silk = {tuple(p) for p in ctx.progress.get("needs_silk_touch") or []}
            left = [t for t in left if tuple(t[:3]) not in held and tuple(t[:3]) not in silk]
            if left:
                failed.extend([t[0], t[1], t[2]] for t in left)
                ctx.log(f"layer y={y}: {len(left)} blocks could not be removed")
    broken = stats["broken"]

    _collect_drops(ctx, bounds, max_y, started, fly_command, final=True)
    inv_after = ctx.call("inventory")["totals"]
    gained = {k: n - inv_before.get(k, 0) for k, n in inv_after.items() if n > inv_before.get(k, 0)}
    ctx.update(items_gained=gained)
    result = {"placement": name, "broken": broken, "slab_cells": stats["slab_cells"], "items_gained": gained,
              "skipped_not_matching": list(skipped.values())[:20], "skipped_count": len(skipped),
              "not_removed": failed[:20]}
    if ctx.progress.get("stored_midway"):
        result["stored_midway"] = ctx.progress["stored_midway"]
    if held:
        result["left_beside_water"] = {"count": len(held), "blocks": list(held.values())[:20],
                                       "hint": "water could not be drained there; breaking these would let it run"}
        ctx.log(f"{len(held)} blocks left standing beside water: {list(held.values())[:3]}")
    if silk := ctx.progress.get("needs_silk_touch"):
        result["needs_silk_touch"] = {"count": len(silk), "positions": silk[:20],
                                      "hint": "left standing: they are lost unless mined with a silk touch tool. "
                                              "Ask the user for one, then start_dismantle again"}
        ctx.log(f"{len(silk)} blocks left standing: they need a silk touch tool (none carried)")
    if store and gained:
        # Leave the footprint first: the schematic still "occupies" it, so no shulker spot is allowed there.
        _leave_footprint(ctx, bounds, fly_command)
        result["stored"] = storage.deposit(ctx, {k: "all" for k in gained})
    ctx.log(f"dismantle done: broke {broken}, gained {gained}, skipped {len(skipped)} non-matching")
    return result
