"""Waterlogging: the printer cannot make a block waterlogged, so water buckets are poured into the blocks the
schematic wants waterlogged, and refilled at an infinite water source outside the build.

The machine's own water serves too once the water stage has made it: a source inside the build is used only if it
is infinite in the world and the schematic wants sources there as well, so a scooped bucket refills within a few
ticks and the machine ends up as designed.

A bucket ray-casts along the player's view; a full one that meets the wrong block pours water beside it and
floods the machine. The bridge mod finds spots from which the ray meets exactly the target (view_point) and
refuses to use the bucket unless it still does from where the player really stands (use_item_at).
"""
import math

from . import skills, storage
from .bridge import BridgeError
from .jobs import JobCtx, SkillError

SEARCH_MARGIN = 10      # how far around the placement to look for an infinite water source
SEARCH_DEPTH = 10       # and how far below its first layer
QUERY_MAX = 4096        # the mod's maxBlocksPerQuery
HOTBAR = 8              # hotbar slot the buckets pass through
REFILL_WAIT = 0.35      # an infinite source refills a few ticks after being scooped
TRIES = 2               # view points tried per block before it is reported as unreachable
SOURCE_CANDIDATES = 5   # infinite sources kept, in case the nearest cannot be reached


def _is_source(state: str) -> bool:
    return state == "minecraft:water[level=0]"


def _supports(state: str) -> bool:
    """Below a would-be source: water only regenerates over a solid block or another source."""
    if _is_source(state):
        return True
    name = state.split("[", 1)[0]
    return not (state.startswith("?") or name in ("air", "minecraft:air", "minecraft:cave_air", "minecraft:water",
                                                  "minecraft:lava", "minecraft:short_grass", "minecraft:snow"))


def _scan(ctx: JobCtx, box: tuple) -> dict:
    """{(x, y, z): state} for a box, in queries the mod accepts."""
    x1, y1, z1, x2, y2, z2 = box
    zlen = z2 - z1 + 1
    step = max(1, QUERY_MAX // zlen)
    out = {}
    for y in range(y1, y2 + 1):
        for xs in range(x1, x2 + 1, step):
            xe = min(x2, xs + step - 1)
            r = ctx.call("blocks", x1=xs, y1=y, z1=z1, x2=xe, y2=y, z2=z2)
            pal, i = r["palette"], 0
            for z in range(z1, z2 + 1):
                for x in range(xs, xe + 1):
                    out[(x, y, z)] = pal[r["data"][i]]
                    i += 1
    return out


def _beside(x, y, z):
    return ((x + 1, y, z), (x - 1, y, z), (x, y, z + 1), (x, y, z - 1))


def _designed(ctx: JobCtx, pos: tuple, world: dict) -> bool:
    """True if the schematic wants this source, at least two of its source neighbours, and what holds it up."""
    x, y, z = pos
    r = ctx.call("lit_expected", x1=x - 1, y1=y - 1, z1=z - 1, x2=x + 1, y2=y, z2=z + 1)
    want, i = {}, 0
    for wy in range(y - 1, y + 1):
        for wz in range(z - 1, z + 2):
            for wx in range(x - 1, x + 2):
                want[(wx, wy, wz)] = r["palette"][r["data"][i]]
                i += 1
    below = want[(x, y - 1, z)]          # air below the bottom layer: outside the schematic, the world decides
    if not _is_source(want[pos]) or (below not in ("air", "minecraft:air") and below != world.get((x, y - 1, z))):
        return False
    return sum(_is_source(want[n]) and _is_source(world.get(n, "")) for n in _beside(x, y, z)) >= 2


def find_sources(ctx: JobCtx, pl: dict) -> list[list[int]]:
    """Infinite water sources to refill at, nearest first: a source with two source neighbours beside it and
    something solid or a source below. Outside the build any such source will do; inside it only the machine's
    designed water (see _designed). settings.water_source, when set, is the only one."""
    if storage.ENV and (fixed := storage.ENV[0].water_source):
        return [list(fixed)]
    if cached := ctx.progress.get("water_sources"):
        return cached
    (ax, ay, az), (bx, by, bz) = pl["min"], pl["max"]
    # well below the base too: a sea or pool beside a build usually lies lower than its first layer
    box = (ax - SEARCH_MARGIN, ay - SEARCH_DEPTH, az - SEARCH_MARGIN, bx + SEARCH_MARGIN, by + 3, bz + SEARCH_MARGIN)
    world = _scan(ctx, box)
    px, py, pz = ctx.call("status")["pos"]
    found = []
    for (x, y, z), state in world.items():
        if not _is_source(state) or sum(_is_source(world.get(n, "")) for n in _beside(x, y, z)) < 2:
            continue
        if not _supports(world.get((x, y - 1, z), "?")):
            continue
        # open to the sky: a pocket under the ground looked reachable through its water and open
        # around it too, so the spots to scoop from (beside or over it) can be flown down to: next
        # to an overhanging bank all of them were under the overhang
        if any(not world.get((x + dx, h, z + dz), "minecraft:air").startswith(("minecraft:air", "minecraft:water"))
               for dx in (-1, 0, 1) for dz in (-1, 0, 1) for h in range(y + 1, box[4] + 1)):
            continue
        inside = ax <= x <= bx and ay <= y <= by and az <= z <= bz
        found.append(((x - px) ** 2 + (y - py) ** 2 + (z - pz) ** 2, inside, [x, y, z]))
    found.sort()
    sources = []
    for _, inside, pos in found:
        if len(sources) >= SOURCE_CANDIDATES:
            break
        if not inside or _designed(ctx, tuple(pos), world):
            sources.append(pos)
    if not sources:
        raise SkillError("NO_WATER_SOURCE", f"no infinite water source within {SEARCH_MARGIN} blocks of the build",
                         {"searched": box}, blocked=True)
    ctx.update(water_sources=sources)
    ctx.log(f"water sources for refilling buckets, nearest first: {sources}")
    return sources


def _targets(ctx: JobCtx, name: str, band=None) -> list[list]:
    """Blocks that stand right but still want water: [x, y, z, wanted, actual]; only in band when given."""
    clip = {"y_min": band[0], "y_max": band[1]} if band else {}
    v = skills._verify(ctx, name=name, samples=4096, count_extra=False, exclude=[], fluids=False, **clip)
    samples = v.get("samples") or {}
    # a rail sloping up to one a layer higher lies flat until that one stands, and then the band is
    # covered: wet it now, the water stays when it bends
    return [d for d in samples.get("deferred", []) + [w for w in samples.get("wrong", [])
                                                      if skills._rail_shape_only(w[3], w[4])]
            if "waterlogged=true" in d[3] and "waterlogged=false" in d[4]]


def _slots(ctx: JobCtx, item: str) -> list[dict]:
    return [s for s in ctx.call("inventory")["slots"] if s.get("id") == item and s["slot"] < 36]


def _held(ctx: JobCtx) -> str | None:
    return (ctx.call("status").get("held") or {}).get("id")


def _hold(ctx: JobCtx, slot: int):
    """Equip the item from the requested slot and verify the main hand. Prefer hotbar slots without buckets."""
    item = next((s["id"] for s in ctx.call("inventory")["slots"] if s["slot"] == slot), None)
    if slot < 9:
        ctx.call("select_slot", slot=slot)
        if _held(ctx) == item:
            return
    taken = {s["slot"]: s["id"] for s in ctx.call("inventory")["slots"] if s["slot"] < 9}
    order = sorted(range(9), key=lambda h: ("bucket" in taken.get(h, ""), h != HOTBAR))
    for h in order:
        ctx.call("inventory_swap", slot=slot, hotbar=h)
        ctx.call("select_slot", slot=h)
        if _held(ctx) == item:
            return
    raise SkillError("CANNOT_HOLD", f"could not get the {item} from slot {slot} into the hand", blocked=True)


CLEAR_ABOVE = 10        # a spot must be open this far above the head to be flown down to


def _clear_above(ctx: JobCtx, feet: list) -> bool:
    """Nothing solid over the spot: we arrive from above."""
    y = math.floor(feet[1])
    # every column the 0.6-wide body touches (a spot at x .5 off a bank still rubs the overhang beside it)
    xs = {math.floor(feet[0] - 0.3), math.floor(feet[0] + 0.3)}
    zs = {math.floor(feet[2] - 0.3), math.floor(feet[2] + 0.3)}
    r = ctx.call("blocks", x1=min(xs), y1=y + 2, z1=min(zs), x2=max(xs), y2=y + 2 + CLEAR_ABOVE, z2=max(zs))
    return all(st.startswith(("minecraft:air", "minecraft:water")) for st in r["palette"])


def _travel(ctx: JobCtx, x, y, z, fly_command: str):
    """To a spot that is open above (every spot used here is): straight up, across above the build, straight down.
    The direct line from the sea back to the build ran under the bank's overhang and got stuck there."""
    px, py, pz = ctx.call("status")["pos"]
    if math.dist((px, pz), (x, z)) < 1.5:
        skills.fly_to(ctx, x, y, z, fly_command, tol=0.2, mode="strafe")
        return
    lo, hi = ctx.progress.get("min"), ctx.progress.get("max")
    if skills.fly_path(ctx, (x, y, z), fly_command, 0.2, top=hi[1] + 2.5 if hi else None,
                       inside=(lo, hi) if lo and hi else None):
        return
    if skills._open_path(ctx, (px, py, pz), (x, y, z)):   # nothing in the way: no climb over the build each time
        skills.fly_to(ctx, x, max(py, y), z, fly_command, tol=0.4, mode="strafe")
        skills.fly_to(ctx, x, y, z, fly_command, tol=0.2, mode="strafe")
        return
    top = max((ctx.progress.get("max") or [0, y + 3, 0])[1] + 2.5, y, py)
    _climb(ctx, px, top, pz, fly_command)
    skills.fly_to(ctx, x, top, z, fly_command, tol=0.8)
    skills.fly_to(ctx, x, y, z, fly_command, tol=0.2, mode="strafe")


def _climb(ctx: JobCtx, px, top, pz, fly_command: str):
    """Straight up; if something overhead stops it, a short hop sideways first (out from under a bank)."""
    try:
        return skills.fly_to(ctx, px, top, pz, fly_command, tol=0.8)
    except SkillError as e:
        if e.code != "MOVE_FAILED":
            raise
    _, py, _ = ctx.call("status")["pos"]
    for dx, dz in ((2, 0), (-2, 0), (0, 2), (0, -2)):
        try:
            skills.fly_to(ctx, px + dx, py, pz + dz, fly_command, tol=0.3, mode="strafe")
            return skills.fly_to(ctx, px + dx, top, pz + dz, fly_command, tol=0.8)
        except SkillError as e:
            if e.code != "MOVE_FAILED":
                raise
    raise SkillError("MOVE_FAILED", f"cannot climb out from {px:.1f},{py:.1f},{pz:.1f}", blocked=True)


def _settled(ctx: JobCtx, pos, want: str, wait: float = 1.5) -> str:
    """The block at pos once the server's update arrives: the bridge reads it right after using the bucket,
    before the server has answered."""
    st = ""
    for _ in range(max(1, int(wait / 0.25))):
        r = ctx.call("blocks", x1=pos[0], y1=pos[1], z1=pos[2], x2=pos[0], y2=pos[1], z2=pos[2])
        st = r["palette"][r["data"][0]]
        if want in st:
            break
        ctx.sleep(0.25)
    return st


VIEW_SPOTS = 200        # every spot the bridge finds: the planner picks the quickest one to reach
PLANNED_TRIES = 3       # spots flown to (each the quickest of those left) before the block counts as unreachable


def _go_use_planned(ctx: JobCtx, pos: list, fluid: str, fly_command: str, face: str | None = None):
    """The bucket use from whichever spot the ray meets pos from (the bridge's view points, all of them) is
    quickest to fly to: no spot is picked first and found out on arrival. Returns the use's reply, {} when
    the spots were reached and missed every time, None when the planner could not plan (the caller goes
    the old way). face: the ray must meet that face of pos."""
    at = {"x": pos[0], "y": pos[1], "z": pos[2], "fluid": fluid, **({"face": face} if face else {})}
    spots = ctx.call("view_point", limit=VIEW_SPOTS, **at)["feet"]
    lo, hi = ctx.progress.get("min"), ctx.progress.get("max")
    tried = []
    for attempt in range(PLANNED_TRIES):
        left = [s for s in spots if all(math.dist(s, t) > 0.6 for t in tried)]
        if not left:
            break
        k = skills.fly_path_any(ctx, left, fly_command, 0.2, top=hi[1] + 2.5 if hi else None,
                                inside=(lo, hi) if lo and hi else None)
        if k is None:
            return None if not tried else {}
        tried.append(left[k])
        try:
            return ctx.call("use_item_at", **at)
        except BridgeError as e:
            if e.code != "MISAIM":
                raise
            ctx.log(f"bucket would miss {pos} from {[round(v, 2) for v in left[k]]}; trying another spot")
    return {} if tried else None


def _go_use(ctx: JobCtx, pos: list, fluid: str, fly_command: str, face: str | None = None) -> dict | None:
    """Use the bucket on pos from where we are if it meets pos from here (the bridge refuses a use that would
    not: MISAIM), else fly to a spot from which it does. None if no spot works. Neighbouring targets are often
    reachable from one spot: each one cost a climb over the build before (10 waterlogged blocks, 31-39 s).
    face: the ray must meet that face of pos (the bucket pours beside the face it meets)."""
    at = {"x": pos[0], "y": pos[1], "z": pos[2], "fluid": fluid, **({"face": face} if face else {})}
    try:
        return ctx.call("use_item_at", **at)
    except BridgeError as e:
        if e.code != "MISAIM":
            raise
    r = _go_use_planned(ctx, pos, fluid, fly_command, face)
    if r is not None:
        return r if r else None
    spots = [s for s in ctx.call("view_point", **at)["feet"] if _clear_above(ctx, s)]
    if not spots and fluid == "source":
        # the bridge offers the 5 spots nearest to us, and coming from the build side those were all
        # under the bank's overhang. Right over the source is open (find_sources checks): from there
        # the nearest spots are over the water.
        _travel(ctx, pos[0] + 0.5, pos[1] + 2.0, pos[2] + 0.5, fly_command)
        spots = [s for s in ctx.call("view_point", **at)["feet"] if _clear_above(ctx, s)]
    for fx, fy, fz in spots[:TRIES]:
        _travel(ctx, fx, fy, fz, fly_command)
        try:
            return ctx.call("use_item_at", **at)
        except BridgeError as e:
            if e.code != "MISAIM":
                raise
            ctx.log(f"bucket would miss {pos} from {[fx, fy, fz]}; trying another spot")
    return None


def _gather(ctx: JobCtx):
    """Empty buckets into one stack: each poured bucket stays in its own slot, one slot per bucket (they stack
    to 16). An older bridge mod cannot: they stay as they are."""
    empties = _slots(ctx, "minecraft:bucket")
    if len(empties) < 2:
        return
    try:
        ctx.call("inventory_gather", slot=empties[0]["slot"])
    except BridgeError as e:
        if e.code not in ("UNKNOWN_METHOD", "CONTAINER_OPEN", "CURSOR_BUSY"):
            raise


def _fill(ctx: JobCtx, sources: list, fly_command: str, want: int = 36) -> int:
    """Fill empty buckets that have somewhere to go, as many as `want` (a full bucket takes a slot of its own),
    at the first source that can be reached (one that cannot is dropped for the rest of the job). Returns how
    many are full now."""
    _gather(ctx)
    for _ in range(36):
        if len(_slots(ctx, "minecraft:water_bucket")) >= want:
            break
        inv = ctx.call("inventory")
        empties = [s for s in inv["slots"] if s.get("id") == "minecraft:bucket" and s["slot"] < 36]
        # a stack of empties puts each filled bucket in a free slot; with none free it would be dropped
        empties = [s for s in empties if s.get("count", 1) == 1 or inv["empty_main_slots"] > 0]
        if not empties:
            break
        _hold(ctx, empties[0]["slot"])
        while _go_use(ctx, sources[0], "source", fly_command) is None:
            ctx.log(f"cannot reach the water source at {sources[0]}; trying the next one")
            sources.pop(0)
            ctx.update(water_sources=sources)
            if not sources:
                raise SkillError("NO_WATER_SOURCE", "none of the water sources found can be reached to refill",
                                 blocked=True)
        ctx.sleep(REFILL_WAIT)
    return len(_slots(ctx, "minecraft:water_bucket"))


def waterlog(ctx: JobCtx, name: str, pl: dict, fly_command: str, band=None) -> dict:
    """Pour water into every block of the placement (or of one band) that should be waterlogged. Returns counts
    and the positions no spot could reach (left for the user)."""
    todo = _targets(ctx, name, band)
    if not todo:
        return {"waterlogged": 0}
    # in creative a water bucket stays full when poured: no source to find, no refills
    creative = ctx.call("status").get("gamemode") == "creative"
    if creative and not _slots(ctx, "minecraft:water_bucket"):
        raise SkillError("NO_BUCKET", f"{len(todo)} blocks need water: put a water bucket in the inventory "
                         "(creative pours it without emptying it)", {"blocks": len(todo)}, blocked=True)
    if not _slots(ctx, "minecraft:bucket") and not _slots(ctx, "minecraft:water_bucket"):
        raise SkillError("NO_BUCKET", f"{len(todo)} blocks need water and there is no bucket in the inventory",
                         {"blocks": len(todo)}, blocked=True)
    ctx.call("printer_stop")
    sources = [] if creative else find_sources(ctx, pl)
    done, unreachable = 0, []
    ctx.log(f"waterlogging {len(todo)} blocks with buckets")
    while todo:
        ctx.checkpoint()
        skills.wait_until_playable(ctx)
        full = _slots(ctx, "minecraft:water_bucket")
        if not full:
            if not _fill(ctx, sources, fly_command, want=len(todo)):
                raise SkillError("NO_BUCKET", "could not fill any bucket (inventory full?)",
                                 {"left": len(todo)}, blocked=True)
            continue
        px, py, pz = ctx.call("status")["pos"]
        todo.sort(key=lambda t: (t[0] - px) ** 2 + (t[1] - py) ** 2 + (t[2] - pz) ** 2)
        target = todo.pop(0)
        _hold(ctx, full[0]["slot"])
        r = _go_use(ctx, target[:3], "none", fly_command)
        if r is None:
            unreachable.append(target[:3])
        elif ("waterlogged=true" in r.get("block", "")
              or "waterlogged=true" in _settled(ctx, target, "waterlogged=true")):
            done += 1
        else:
            ctx.log(f"{target[:3]} did not take the water: now {_settled(ctx, target, 'waterlogged=true', 0)}")
            unreachable.append(target[:3])
        ctx.update(waterlog_done=done, waterlog_left=len(todo))
    if not creative:
        _gather(ctx)
    if unreachable:
        ctx.log(f"{len(unreachable)} blocks could not be waterlogged; left for the user")
    return {"waterlogged": done, "unreachable": unreachable[:20], "unreachable_count": len(unreachable)}


# ------------------------------------------------------------------ draining (dismantle)
DRAIN_BUCKETS = 16      # one stack of empties
DRAIN_SETTLE = 3.0      # seconds for the flowing water to drain away once its sources are gone


def _wet(state: str) -> bool:
    """A water source, or a block holding one (waterlogged): both feed the water around them."""
    return _is_source(state) or "waterlogged=true" in state


def _drain_order(cells: dict, world: dict, here=None) -> tuple | None:
    """The next cell to scoop (the nearest of those allowed), or None. A scooped source comes back if two sources
    (or waterlogged blocks) beside it remain and something holds it up (vanilla's infinite water), so a source
    is scooped only once fewer than two wet neighbours are left: a row from its ends inward. A waterlogged block
    never fills again by itself: always allowed. The wet neighbours are counted in the world, not only among the
    cells left: water that could not be reached, or just outside the build, feeds a source too."""
    ok = [p for p, st in cells.items() if "waterlogged=true" in st
          or sum(_wet(world.get(n, "")) for n in _beside(*p)) < 2
          or not _supports(world.get((p[0], p[1] - 1, p[2]), "?"))]
    if not ok:
        return None
    if here is None:
        return ok[0]
    return min(ok, key=lambda p: (p[0] + 0.5 - here[0]) ** 2 + (p[1] - here[1]) ** 2 + (p[2] + 0.5 - here[2]) ** 2)


def _dried(ctx: JobCtx, pos, wait: float = 1.5) -> str:
    """The block at pos once the scoop has reached the server, and a little later (a source that refills does so
    within a few ticks)."""
    st = ""
    for _ in range(max(1, int(wait / 0.25))):
        r = ctx.call("blocks", x1=pos[0], y1=pos[1], z1=pos[2], x2=pos[0], y2=pos[1], z2=pos[2])
        st = r["palette"][r["data"][0]]
        if not _wet(st):
            break
        ctx.sleep(0.25)
    ctx.sleep(REFILL_WAIT)
    r = ctx.call("blocks", x1=pos[0], y1=pos[1], z1=pos[2], x2=pos[0], y2=pos[1], z2=pos[2])
    return r["palette"][r["data"][0]]


POOL_DEPTH = 12          # how far down a pool's floor is looked for


def _dump_spot(ctx: JobCtx, pl: dict) -> list | None:
    """Where full buckets are emptied: the floor under an infinite source outside the build. A full bucket's
    ray goes through water, so it stops on the floor and the water goes into the pool's own bottom cell."""
    (ax, ay, az), (bx, by, bz) = pl["min"], pl["max"]
    try:
        sources = find_sources(ctx, pl)
    except SkillError:
        return None
    for x, y, z in sources:
        if ax <= x <= bx and ay <= y <= by and az <= z <= bz:
            continue                        # the machine's own water, the water being drained
        r = ctx.call("blocks", x1=x, y1=y - POOL_DEPTH, z1=z, x2=x, y2=y - 1, z2=z)
        col = [r["palette"][d] for d in r["data"]][::-1]          # from y - 1 down
        for i, st in enumerate(col):
            if _is_source(st):
                continue
            if not st.startswith(("minecraft:water", "minecraft:air", "minecraft:lava", "?")):
                return [x, y - 1 - i, z]
            break
    return None


def _empty_buckets(ctx: JobCtx, pl: dict, fly_command: str):
    """Pour every full bucket back into the pool (or store them, if there is none to reach)."""
    full = _slots(ctx, "minecraft:water_bucket")
    if not full:
        return
    spot = ctx.progress.get("dump_spot") or _dump_spot(ctx, pl)
    if spot is None:
        ctx.log(f"no pool outside the build to empty {len(full)} water buckets into; storing them")
        storage.deposit(ctx, {"minecraft:water_bucket": "all"})
        return
    ctx.update(dump_spot=spot)
    for _ in range(len(full)):
        ctx.checkpoint()
        full = _slots(ctx, "minecraft:water_bucket")      # holding one swaps slots: read them again
        if not full:
            break
        _hold(ctx, full[0]["slot"])
        if _go_use(ctx, spot, "none", fly_command) is None:
            ctx.update(dump_spot=None)
            ctx.log(f"cannot pour into the pool at {spot}; storing the water buckets")
            storage.deposit(ctx, {"minecraft:water_bucket": "all"})
            return
    _gather(ctx)


def _fetch_buckets(ctx: JobCtx, n: int, item: str = "minecraft:bucket"):
    """Empty buckets from the warehouse; with none there, full ones (emptied into the pool before use)."""
    try:
        storage.restock(ctx, {item: n})
    except SkillError as e:
        if e.code == "MISSING_MATERIALS" and (_slots(ctx, "minecraft:bucket") or _slots(ctx, "minecraft:water_bucket")):
            return                          # fewer than asked for: emptied into the pool more often
        if e.code == "MISSING_MATERIALS" and item == "minecraft:bucket":
            return _fetch_buckets(ctx, n, "minecraft:water_bucket")
        if e.code != "NO_SHULKER_SPOT" or skills._beside_build(ctx) is None:
            raise
        ctx.update(restock_outside=True)
        try:
            storage.restock(ctx, {item: n})
        finally:
            ctx.update(restock_outside=False)


def drain(ctx: JobCtx, pl: dict, ys, fly_command: str) -> list:
    """Scoop the water out of layers ys of the placement before they are broken: a block broken beside water lets
    it run through the gap and down the machine, washing dust and torches off (their drops with it) and out of
    the build. Sources and waterlogged blocks are scooped with buckets, in an order in which none refills
    (_drain_order); the flowing water then dries up by itself. Full buckets go back into a pool outside.
    Reached from above, so the layer over ys must be gone. Returns the wet cells left (unreachable)."""
    (ax, _, az), (bx, _, bz) = pl["min"], pl["max"]
    lo, hi = min(ys), max(ys)
    world = _scan(ctx, (ax - 1, lo - 1, az - 1, bx + 1, hi, bz + 1))     # a ring outside: water feeding in
    cells = {p: st for p, st in world.items() if p[1] >= lo and _wet(st) and ax <= p[0] <= bx and az <= p[2] <= bz}
    if not cells:
        return []
    ctx.log(f"layers {lo}..{hi}: draining {len(cells)} water sources and waterlogged blocks before breaking")
    ctx.call("printer_stop")
    if not _slots(ctx, "minecraft:bucket") and not _slots(ctx, "minecraft:water_bucket"):
        _fetch_buckets(ctx, min(DRAIN_BUCKETS, len(cells)))
    if not _slots(ctx, "minecraft:bucket") and not _slots(ctx, "minecraft:water_bucket"):
        raise SkillError("NO_BUCKET", f"{len(cells)} water sources to scoop and no bucket to be had",
                         {"cells": len(cells)}, blocked=True)
    skipped = {}
    while cells:
        ctx.checkpoint()
        skills.wait_until_playable(ctx)
        p = _drain_order(cells, world, ctx.call("status")["pos"])
        if p is None:                       # a ring of sources: each refills from the others
            skipped.update(cells)
            ctx.log(f"{len(cells)} water sources refill from each other: {list(cells)[:5]}")
            break
        inv = ctx.call("inventory")
        empties = [s for s in inv["slots"] if s.get("id") == "minecraft:bucket" and s["slot"] < 36
                   and (s.get("count", 1) == 1 or inv["empty_main_slots"] > 0)]
        if not empties:
            if not _slots(ctx, "minecraft:water_bucket"):
                raise SkillError("NO_BUCKET", "no empty bucket left and none full to empty", blocked=True)
            _empty_buckets(ctx, pl, fly_command)
            if not [s for s in _slots(ctx, "minecraft:bucket")]:
                # the water could not be poured anywhere and went into the warehouse with its buckets
                raise SkillError("NO_BUCKET", "the full buckets could not be emptied into a pool (stored); "
                                 f"{len(cells)} water sources still to scoop", {"cells": len(cells)}, blocked=True)
            continue
        _hold(ctx, empties[0]["slot"])
        try:
            used = _go_use(ctx, list(p), "source", fly_command)
        except SkillError as e:
            if e.code != "MOVE_FAILED":
                raise
            used = None                 # walled in from every spot tried: the rest first, this one reported
        if used is None:
            ctx.log(f"cannot reach the water at {list(p)} to scoop it")
            skipped[p] = cells.pop(p)
            continue
        now = _dried(ctx, p)
        if _wet(now):
            ctx.log(f"{list(p)} is still wet after scooping ({now}); leaving it")
            skipped[p] = cells.pop(p)
            continue
        world[p] = now
        cells.pop(p)
    _empty_buckets(ctx, pl, fly_command)
    ctx.sleep(DRAIN_SETTLE)
    left = [list(p) for p, st in _scan(ctx, (ax, lo, az, bx, hi, bz)).items()
            if st.startswith("minecraft:water") or "waterlogged=true" in st]
    if left:
        ctx.log(f"layers {lo}..{hi}: {len(left)} water blocks still there after draining: {left[:5]}")
    return left
