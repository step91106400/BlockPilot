"""Storage skills: carried shulker boxes, the server's portable warehouse, restock and deposit.

Sources for restock, in order: loose inventory -> shulkers carried in the inventory -> loose stacks in the
warehouse -> shulkers in the warehouse. Shulkers are opened on a nearby safe surface (or right above the
player's head when there is none, so the dropped box falls onto the player), emptied/filled, broken and
picked up again with items_nearby, then returned to where they came from.
"""
import json
import math
import time

from . import skills
from .bridge import BridgeError
from .jobs import JobCancelled, JobCtx, SkillError

ENV = None   # (settings, store), set by service.init

AIR = ("minecraft:air", "minecraft:cave_air", "minecraft:void_air")
# Anything that could destroy, carry away or swallow a dropped item, or burn the player.
HAZARDS = ("lava", "water", "fire", "hopper", "cactus", "magma", "campfire", "powder_snow", "bubble_column")
# Blocks a shulker cannot be placed on top of.
NOT_SOLID = ("torch", "flower", "grass", "sapling", "button", "lever", "rail", "carpet", "sign", "banner",
             "pressure_plate", "redstone_wire", "vine", "ladder", "fern", "bush", "seagrass", "kelp", "web",
             "repeater", "comparator", "candle", "?")
TALL = ("fence", "_wall", "pane", "iron_bars", "chain")
# Blocks with a right-click action: clicking one to place on top would open/toggle it instead. Never use
# them as the support.
INTERACTIVE = ("fence_gate", "door", "trapdoor", "chest", "barrel", "shulker", "furnace", "smoker", "crafting",
               "anvil", "_bed", "lectern", "enchanting", "brewing", "grindstone", "loom", "stonecutter",
               "cartography", "smithing", "bell", "note_block", "dispenser", "dropper", "jukebox", "cake",
               "flower_pot", "decorated_pot", "beacon", "respawn_anchor", "composter", "cauldron", "crafter",
               "command_block", "structure_block", "daylight_detector")


def _bare(state: str) -> str:
    return state.split("[", 1)[0]


def is_shulker(item_id: str) -> bool:
    return item_id.endswith("shulker_box")


# Items that stack to 16 instead of 64 (anything that does not stack is not a building material).
STACK_16 = ("ender_pearl", "snowball", "egg", "_sign", "banner", "bucket", "honey_bottle", "armor_stand")
SHULKER_SLOTS = 27


def _shulker_full(contents: dict) -> bool:
    """True when a shulker box has no room left (27 full stacks)."""
    cap = sum(16 if any(s in k for s in STACK_16) else 64 for k in contents) or 64
    return sum(contents.values()) >= SHULKER_SLOTS * cap / max(len(contents), 1)


def _restock_order(contents: dict, need) -> tuple:
    """Take from partly filled shulkers first, emptiest first, so they get used up instead of leaving
    many half-empty boxes behind; full boxes are opened only when the partial ones are not enough."""
    return (_shulker_full(contents), sum(contents.values()), -sum(contents.get(k, 0) for k in need))


# ------------------------------------------------------------------ containers

def _view(ctx: JobCtx) -> dict:
    return ctx.call("container")


def _wait_title(ctx: JobCtx, pred, timeout=4.0) -> dict | None:
    """Wait until an open container's title satisfies pred on two polls in a row (menus reopen themselves)."""
    deadline, last = time.monotonic() + timeout, None
    while time.monotonic() < deadline:
        v = _view(ctx)
        title = v.get("title") if v.get("open") else None
        if title and pred(title) and title == last:
            return v
        last = title
        ctx.sleep(0.25)
    return None


def _click_until(ctx: JobCtx, slot: int, title: str, tries=4) -> dict:
    for _ in range(tries):
        ctx.sleep(0.5)
        ctx.call("container_click", slot=slot)
        if v := _wait_title(ctx, lambda t: t == title, 2.5):
            return v
    raise SkillError("MENU_NAVIGATION", f"clicking slot {slot} did not open '{title}'")


def _close(ctx: JobCtx):
    # a sub-warehouse page still open: record what it holds now, whatever was moved (or failed) while open
    if (n := getattr(ctx, "wh_sub", None)) is not None:
        ctx.wh_sub = None
        v = _view(ctx)
        if v.get("open") and v.get("title") == _wh()["sub_title"].format(n=n):
            _record_sub(n, v)
    ctx.call("container_close")
    ctx.sleep(0.15)


def _player_slots(v: dict) -> tuple[dict[int, dict], list[int]]:
    """Player-inventory part of an open container: {menu_slot: item} and the empty menu slots (main first)."""
    cs, total = v["container_slots"], v["total_slots"]
    used = {it["slot"]: it for it in v.get("items", []) if it.get("player_inv")}
    empty = [s for s in range(cs, total) if s not in used]
    return used, empty


def _menu_slot_of(inv_slot: int, cs: int) -> int:
    return cs + inv_slot - 9 if inv_slot >= 9 else cs + 27 + inv_slot


def _move(ctx: JobCtx, src: int, dst: int):
    """Pick up a whole stack and put it down elsewhere (plain clicks; safe in plugin GUIs)."""
    ctx.call("container_click", slot=src)
    ctx.sleep(0.15)
    ctx.call("container_click", slot=dst)
    ctx.sleep(0.15)


# ------------------------------------------------------------------ warehouse

def _wh() -> dict:
    return ENV[0].warehouse


def open_menu(ctx: JobCtx) -> dict:
    s = ENV[0]
    v = _view(ctx)
    if v.get("open") and _wh()["menu_title_contains"] in v.get("title", ""):
        return v
    if v.get("open"):
        _close(ctx)
    if s.menu_command:
        ctx.call("send_command", command=s.menu_command)
        if v := _wait_title(ctx, lambda t: _wh()["menu_title_contains"] in t, 3.0):
            return v
    ctx.call("open_server_menu")
    if v := _wait_title(ctx, lambda t: _wh()["menu_title_contains"] in t, 4.0):
        return v
    raise SkillError("MENU_NOT_OPENED", "server menu did not open (no warehouse here?)")


def open_sub(ctx: JobCtx, n: int) -> dict:
    wh = _wh()
    open_menu(ctx)
    _click_until(ctx, wh["menu_slot"], wh["index_title"])
    v = _click_until(ctx, wh["sub_slots"][n - 1], wh["sub_title"].format(n=n))
    # every visit refreshes this page of the index (the user rearranges the warehouse by hand); _close
    # records it again with whatever this visit moved
    _record_sub(n, v)
    ctx.wh_sub = n
    return v


def _record_sub(n: int, v: dict):
    items = [it for it in v.get("items", []) if not it.get("player_inv")]
    ENV[1].replace_warehouse_sub(n, v["container_slots"], items)


def scan_warehouse(ctx: JobCtx) -> dict:
    summary = {}
    for n in range(1, len(_wh()["sub_slots"]) + 1):
        ctx.checkpoint()
        v = open_sub(ctx, n)
        summary[n] = sum(1 for it in v.get("items", []) if not it.get("player_inv"))
        _close(ctx)
    ctx.log(f"warehouse scanned: used slots per sub-warehouse {summary}")
    return {"used_slots": summary}


def find_in_warehouse(item: str) -> list[dict]:
    """Index rows holding `item`, loose or inside a shulker: [{sub, slot, loose, count, shulker_contents}]."""
    out = []
    for r in ENV[1].warehouse_rows():
        if r["item"] == item and is_shulker(item) and r.get("contents"):
            # A shulker box required as a building material must be empty.
            continue
        if r["item"] == item:
            out.append({"sub": r["sub"], "slot": r["slot"], "loose": True, "count": r["count"]})
        elif is_shulker(r["item"]) and item in r["contents"]:
            out.append({"sub": r["sub"], "slot": r["slot"], "loose": False, "count": r["contents"][item],
                        "shulker_contents": r["contents"]})
    return out


def _ensure_index(ctx: JobCtx):
    if not ENV[1].warehouse_subs():
        scan_warehouse(ctx)


# ------------------------------------------------------------------ inventory helpers

def _inventory(ctx: JobCtx) -> dict:
    return ctx.call("inventory")


def _loose(inv: dict, item: str) -> int:
    return inv["totals"].get(item, 0)


def _empty_main_slots(inv: dict) -> int:
    return inv["empty_main_slots"]


KEEP_IN_HOTBAR = ("_pickaxe", "golden_carrot", "golden_apple", "shulker_box")


def _hotbar_target(ctx: JobCtx) -> int:
    """An empty hotbar slot, else one whose item can be swapped out (never a pickaxe, food or shulker).
    Swapping only exchanges two slots, so nothing is lost."""
    for attempt in range(2):
        inv = _inventory(ctx)
        used = {s["slot"]: s["id"] for s in inv["slots"]}
        for i in range(9):
            if i not in used:
                return i
        for i in range(8, -1, -1):
            if not used[i].endswith(KEEP_IN_HOTBAR):
                return i
        # a shulker box can wait in the main inventory
        free = next((m for m in range(9, 36) if m not in used), None)
        box = next((i for i in range(8, -1, -1) if used[i].endswith("shulker_box")), None)
        if free is not None and box is not None:
            ctx.call("inventory_swap", slot=free, hotbar=box)
            return box
        ctx.sleep(0.5)          # boxes just put back may not have left the inventory view yet
    raise SkillError("INVENTORY_FULL", "every hotbar slot holds a tool, food or shulker box", blocked=True)


def _to_hotbar(ctx: JobCtx, inv_slot: int) -> int:
    if inv_slot < 9:
        return inv_slot
    h = _hotbar_target(ctx)
    ctx.call("inventory_swap", slot=inv_slot, hotbar=h)
    ctx.sleep(0.15)
    return h


def arrange_hotbar(ctx: JobCtx, materials, first: dict | None = None) -> int:
    """Make build materials available on the hotbar. Use remaining counts and available inventory slots to
    avoid redundant swaps."""
    # a screen left open stops every swap
    if ctx.call("container").get("open"):
        ctx.call("container_close")
        ctx.sleep(0.3)
    inv = _inventory(ctx)
    hot = {s["slot"]: s["id"] for s in inv["slots"] if s["slot"] < 9}
    main = [s for s in inv["slots"] if 9 <= s["slot"] < 36]
    wanted = set(materials) | set(first or {})
    now = {m for m, n in (first or {}).items() if n > 0}
    todo = [m for m in (now or wanted) if m not in hot.values() and any(s["id"] == m for s in main)]

    def spare():
        free = [i for i in range(9) if i not in hot]
        dupes = [i for i in range(8, -1, -1) if i in hot and list(hot.values()).count(hot[i]) > 1]
        # a shulker box may go: _to_hotbar brings one back when it is needed (borrowed boxes taken out
        # hotbar first would otherwise hold the printer's slots for the whole task)
        other = [i for i in range(8, -1, -1) if i in hot and hot[i] not in wanted
                 and (is_shulker(hot[i]) or not hot[i].endswith(KEEP_IN_HOTBAR))]
        later = [i for i in range(8, -1, -1) if now and i in hot and hot[i] in wanted and hot[i] not in now
                 and not hot[i].endswith(KEEP_IN_HOTBAR)]
        return (free + dupes + other + later or [None])[0]

    def need(m):
        return (first or {}).get(m) or sum(s["count"] for s in main if s["id"] == m)

    moved = 0
    for m in sorted(todo, key=lambda m: -need(m)):
        h = spare()
        if h is None:
            break
        src = max((s for s in main if s["id"] == m), key=lambda s: s["count"])
        ctx.call("inventory_swap", slot=src["slot"], hotbar=h)
        ctx.sleep(0.1)
        main.remove(src)
        if h in hot:
            main.append({"slot": src["slot"], "id": hot[h], "count": 1})
        hot[h] = m
        moved += 1
    return moved


def _find_tool(ctx: JobCtx, suffix: str) -> int | None:
    inv = _inventory(ctx)
    for s in inv["slots"]:
        if s["slot"] < 36 and s["id"].endswith(suffix):
            return _to_hotbar(ctx, s["slot"])
    return None


# ------------------------------------------------------------------ placing / breaking shulkers

def _find_spot(ctx: JobCtx, radius: int = 4, collect: bool = False):
    """Return (position, face). face None: on a surface, clicked from its top. Otherwise the box goes above the
    player's head (no safe surface), placed in the air against that face of its own block. collect=True: every
    safe surface spot within `radius` across, out of reach or not (goals for flying somewhere a box can go)."""
    st = ctx.call("status")
    px, py, pz = st["pos"]
    bx, by, bz = math.floor(px), math.floor(py), math.floor(pz)
    # one block higher than the surfaces searched: the room over an overhead box (by + 4) must be seen too
    box = dict(x1=bx - radius, y1=by - 3, z1=bz - radius, x2=bx + radius, y2=by + 4, z2=bz + radius)
    world = ctx.call("blocks", **box)
    try:
        expect = ctx.call("lit_expected", **box)
    except BridgeError:
        expect = None
    nx, nz = 2 * radius + 1, 2 * radius + 1

    def at(grid, x, y, z):
        if not (box["x1"] <= x <= box["x2"] and box["y1"] <= y <= box["y2"] and box["z1"] <= z <= box["z2"]):
            return "?"
        i = ((y - box["y1"]) * nz + (z - box["z1"])) * nx + (x - box["x1"])
        return grid["palette"][grid["data"][i]]

    def free_in_schematic(x, y, z):
        return expect is None or _bare(at(expect, x, y, z)) in AIR or at(expect, x, y, z) == "?unloaded"

    progress = getattr(ctx, "progress", {}) or {}
    outside = (progress["min"], progress["max"]) if progress.get("restock_outside") and progress.get("min") else None
    # other builds (every placement but the one this job works on), and a block around them: a box
    # opened inside a finished machine sits next to its observers and pistons
    try:
        others = [(q["min"], q["max"]) for q in ctx.call("lit_placements")
                  if q.get("min") and q.get("enabled", True) and q.get("name") != progress.get("placement")]
    except (BridgeError, TypeError):
        others = []

    def in_other(x, y, z):
        return any(a[0] - 1 <= x <= b[0] + 1 and a[1] - 1 <= y <= b[1] + 1 and a[2] - 1 <= z <= b[2] + 1
                   for a, b in others)
    eye = (px, py + 1.62, pz)
    best, found = None, []
    for y in range(box["y1"] + 1, by + 3):
        for z in range(box["z1"] + 1, box["z2"]):
            for x in range(box["x1"] + 1, box["x2"]):
                if (math.floor(px - 0.3) <= x <= math.floor(px + 0.3) and math.floor(pz - 0.3) <= z <= math.floor(pz + 0.3)
                        and math.floor(py) <= y <= math.floor(py + 1.8)):
                    continue                                   # overlaps the player's 0.6 x 1.8 hitbox
                here, above, below = at(world, x, y, z), at(world, x, y + 1, z), at(world, x, y - 1, z)
                if _bare(here) not in AIR or _bare(above) not in AIR:
                    continue
                if _bare(below) in AIR or any(h in _bare(below) for h in HAZARDS + NOT_SOLID + INTERACTIVE):
                    continue
                around = [at(world, x + dx, y + dy, z + dz) for dx, dy, dz in
                          ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1), (0, 1, 0), (0, -1, 0))]
                # block ids only: a state like "quartz_slab[waterlogged=false]" must not read as water
                if any(h in _bare(a) for a in around for h in HAZARDS):
                    continue
                # 1.5-high collision (fences, gates, walls) beside the spot makes a narrow
                # slot the drop falls into and we cannot fly into
                if any(t in _bare(a) for a in around[:4] for t in TALL):
                    continue
                # a broken shulker's drop bounces up to a block sideways: with floor all
                # around it lands there, at an edge it falls off
                floor = [at(world, x + dx, y - 1, z + dz) for dx in (-1, 0, 1) for dz in (-1, 0, 1)]
                if any(_bare(f) in AIR or f.startswith("?") for f in floor):
                    continue
                # nor onto a hopper or into water beside it: a hopper takes the box in, and
                # water carries it off, over a hopper further on
                if any(h in _bare(f) for f in floor for h in HAZARDS):
                    continue
                if not (free_in_schematic(x, y, z) and free_in_schematic(x, y + 1, z)):
                    continue
                # Keep the return path open when choosing a box location.
                if outside and outside[0][0] - 1 <= x <= outside[1][0] + 1 and outside[0][2] - 1 <= z <= outside[1][2] + 1:
                    continue
                if in_other(x, y, z):
                    continue
                if collect:
                    found.append((x, y, z))
                    continue
                d = math.dist(eye, (x + 0.5, y + 0.5, z + 0.5))
                if d > 4.0 or d < 1.5:
                    continue
                score = abs(d - 2.5) + (0.5 if y > by + 1 else 0)
                if best is None or score < best[0]:
                    best = (score, (x, y, z))
    if collect:
        return found
    if best:
        return best[1], None

    def free(p):
        return _bare(at(world, *p)) in AIR and free_in_schematic(*p) and not in_other(*p)

    # A shulker box faces the face it was placed against and opens that way. Never downward: right above
    # the head its lid pushes us down a block per box. Upward into an empty block, else sideways.
    over = (bx, math.floor(py + 1.81) + 1, bz)    # first block fully above the player's head (height 1.8)
    if free(over):
        if free((bx, over[1] + 1, bz)):
            return over, "up"
        for face, (dx, dz) in (("north", (0, -1)), ("south", (0, 1)), ("west", (-1, 0)), ("east", (1, 0))):
            if free((bx + dx, over[1], bz + dz)):
                return over, face
    raise SkillError("NO_SHULKER_SPOT", "no safe place to open a shulker box within reach; move to open ground",
                     blocked=True)


def _block_at(ctx: JobCtx, pos) -> str:
    x, y, z = pos
    return ctx.call("blocks", x1=x, y1=y, z1=z, x2=x, y2=y, z2=z)["palette"][0]


CENTRE_TOL = 0.1     # how far off the block's centre an overhead box may be placed from


BOX_SEARCH = 8          # how far across the spots a box could go are looked for when none is in reach here
BOX_STAND = 2.5         # stand this far from such a spot (the box is placed 1.5 to 4 from the eye)


def _go_to_box_spot(ctx: JobCtx) -> bool:
    """No spot for a box within reach here: fly (planned) to beside the quickest one to get to within BOX_SEARCH
    of us, each spot judged as _find_spot judges them (before: NO_SHULKER_SPOT and the caller moved off the build
    or gave up). False when there is none or the planner cannot get to any."""
    cells = _find_spot(ctx, radius=BOX_SEARCH, collect=True)
    goals = []
    for x, y, z in cells:
        for dx, dz in ((BOX_STAND, 0), (-BOX_STAND, 0), (0, BOX_STAND), (0, -BOX_STAND)):
            for dy in (0.05, 1.0):
                goals.append((x + 0.5 + dx, y + dy, z + 0.5 + dz))
    if not goals:
        return False
    ctx.log(f"no spot for a shulker box within reach; flying to one of {len(cells)} spots nearby")
    return skills.fly_path_any(ctx, goals, ENV[0].fly_command, 0.25) is not None


def _place_shulker(ctx: JobCtx, hotbar: int) -> tuple[int, int, int]:
    try:
        pos, face = _find_spot(ctx)
    except SkillError as e:
        if e.code != "NO_SHULKER_SPOT" or not _go_to_box_spot(ctx):
            raise
        pos, face = _find_spot(ctx)
    if face:
        # Over the block's centre first. The drop spawns up to 0.25 off the box's centre and drifts up to about a
        # block before it can be picked up; standing 0.4 off centre as well, it can miss the pickup reach (1.3
        # around the body's centre) and fall onto the build below (the 160 server rounds all stood centred).
        px, py, pz = ctx.call("status")["pos"]
        if max(abs(px - pos[0] - 0.5), abs(pz - pos[2] - 0.5)) > CENTRE_TOL:
            skills.fly_to(ctx, pos[0] + 0.5, py, pos[2] + 0.5, ENV[0].fly_command, tol=CENTRE_TOL, mode="strafe")
            pos, face = _find_spot(ctx)
    ctx.call("printer_stop")
    ctx.call("select_slot", slot=hotbar)
    x, y, z = pos
    # on a surface: its top face; above the head: in the air, against the face it should open towards
    click = dict(x=x, y=y, z=z, face=face) if face else dict(x=x, y=y - 1, z=z, face="up")
    # Sneak while clicking: vanilla then skips the clicked block's own action and always places. Only on
    # the ground: while flying, sneak sinks and sneak+jump climbs, and _find_spot never picks an
    # interactive block as the support anyway.
    sneak = not ctx.call("status").get("flying")
    if sneak:
        ctx.call("hold_keys", keys=["sneak"], ticks=40)
        ctx.sleep(0.15)
    pending = _pending_shulker(ctx)
    if pending:
        _save_shulker(ctx, phase="placing", pos=list(pos), stand=ctx.call("status")["pos"])
    try:
        ctx.call("use_block", **click)
    finally:
        if sneak:
            ctx.call("task_cancel")
    for attempt in range(2):                   # poll instead of a fixed wait: usually there in 1-3 ticks
        deadline = time.monotonic() + 1.5
        while not is_shulker(_bare(_block_at(ctx, pos))) and time.monotonic() < deadline:
            ctx.sleep(0.1)
        if is_shulker(_bare(_block_at(ctx, pos))):
            break
        held = any(is_shulker(s["id"]) and s["slot"] == hotbar for s in _inventory(ctx)["slots"])
        if attempt == 1 or not held:
            raise SkillError("SHULKER_PLACE_FAILED", f"shulker box did not appear at {pos}")
        ctx.log(f"shulker did not appear at {pos}; clicking once more")   # Retry once if the placed box has not appeared.
        ctx.call("use_block", **click)
    ctx.log(f"shulker placed at {pos}{f' (overhead, opens {face})' if face else ''}")
    if pending:
        _save_shulker(ctx, phase="placed")
    return pos


def _open_placed(ctx: JobCtx, pos) -> dict:
    x, y, z = pos
    for _ in range(3):
        ctx.call("use_block", x=x, y=y, z=z, face="up")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            v = _view(ctx)
            if v.get("open") and v.get("container_slots") == 27:
                return v
            ctx.sleep(0.2)
    raise SkillError("SHULKER_OPEN_FAILED", f"could not open the shulker box at {pos} (ghost block?)")


def _shulker_slots(ctx: JobCtx) -> set[int]:
    return {s["slot"] for s in _inventory(ctx)["slots"] if s["slot"] < 36 and is_shulker(s["id"])}


def _break_and_collect(ctx: JobCtx, pos) -> int:
    """Break the placed shulker and pick it up. Returns the inventory slot it landed in."""
    pick = _find_tool(ctx, "_pickaxe")
    if pick is not None:
        ctx.call("select_slot", slot=pick)
    x, y, z = pos   # overhead boxes sit right above our head, so the drop falls onto us
    before = _shulker_slots(ctx)
    start = ctx.call("status")["pos"]
    pending = _pending_shulker(ctx)
    if pending:
        if _bare(_block_at(ctx, pos)) != pending["box"]["id"]:
            _recovery_error(pending, "the block at the recorded position is no longer this shulker")
        _save_shulker(ctx, phase="collecting", before_pickup=_inventory(ctx)["slots"])
    ctx.call("break_block", x=x, y=y, z=z)
    while (t := ctx.call("task"))["state"] == "running":
        ctx.sleep(0.1)
    if t["state"] != "done":
        raise SkillError("SHULKER_BREAK_FAILED", t.get("message", ""))
    # usually the drop lands on us within a second: watch the inventory before going after it
    deadline = time.monotonic() + 1.5
    def picked():
        if pending:
            slot = _recovered_slot(ctx, _pending_shulker(ctx))
            return set() if slot is None else {slot}
        return _shulker_slots(ctx) - before

    while not (new := picked()) and time.monotonic() < deadline:
        ctx.sleep(0.1)
    if not new:
        try:
            collect_items(ctx, is_shulker, (x + 0.5, y, z + 0.5), radius=6)
        except SkillError as e:
            if e.code != "PICKUP_TIMEOUT":
                raise
        new = picked()
    if not new:
        # it may have bounced off an edge and dropped far below: look wider and lower
        ctx.log(f"shulker drop not picked up near {pos}; searching wider")
        collect_items(ctx, is_shulker, (x + 0.5, y - 8, z + 0.5), radius=20, timeout=60)
        new = picked()
    if not new:
        raise SkillError("SHULKER_LOST", f"broke the shulker box at {pos} but could not pick it up; check items_nearby",
                         blocked=True)
    if pending:
        _save_shulker(ctx, phase="recovered", inv=min(new))
    # going down after a drop that fell past us costs a block each time: back up, or the next overhead
    # box sits lower and we end up inside the build
    if ctx.call("status")["pos"][1] < start[1] - 0.5:
        try:
            skills.fly_to(ctx, *start, ENV[0].fly_command, tol=0.5, mode="strafe")
        except SkillError:
            pass
    return min(new)


def collect_items(ctx: JobCtx, pred, around, radius=8.0, timeout=30.0):
    """Fly to every matching dropped item near `around` until none are left (or timeout)."""
    deadline = time.monotonic() + timeout
    hard = set()          # drop cells a plain flight already failed to reach
    while time.monotonic() < deadline:
        ctx.sleep(0.4)
        items = [i for i in ctx.call("items_nearby", radius=32)["items"]
                 if pred(i["id"]) and math.dist(i["pos"], around) <= radius]
        if not items:
            return
        ix, iy, iz = items[0]["pos"]
        px, py, pz = ctx.call("status")["pos"]
        # Already inside the pickup range (about 1 block around the 0.6 x 1.8 hitbox): just wait.
        # Flying to a drop above our head would lift us 2 blocks every time.
        if abs(ix - px) <= 1.2 and abs(iz - pz) <= 1.2 and iy >= py - 0.8:
            continue          # in range, or right above us and falling onto us: never fly up after it
        cell = (math.floor(ix), math.floor(iy), math.floor(iz))
        if cell in hard or (abs(ix - px) <= 2.5 and abs(iz - pz) <= 2.5 and iy < py):
            if not _drop_onto(ctx, ix, iy, iz):
                ctx.log(f"cannot get down onto the drop at {ix:.1f},{iy:.1f},{iz:.1f}")
            continue
        try:
            skills.fly_to(ctx, ix, iy, iz, ENV[0].fly_command, tol=0.5)
        except SkillError as e:
            if e.code != "MOVE_FAILED":
                raise
            # wedged somewhere we cannot fly into: from now on only straight down onto it from above
            ctx.log(f"cannot reach the drop at {ix:.1f},{iy:.1f},{iz:.1f}; trying from above")
            hard.add(cell)
    raise SkillError("PICKUP_TIMEOUT", f"items still on the ground after {timeout:.0f} s", blocked=True)


DROP_TOL = 0.08


def _drop_onto(ctx: JobCtx, ix, iy, iz) -> bool:
    """Descend above the centre of the drop's block so adjacent collision surfaces do not prevent pickup.
    Return whether the descent succeeded."""
    cx, cz = math.floor(ix) + 0.5, math.floor(iz) + 0.5
    skills.ensure_flying(ctx, ENV[0].fly_command)
    py = ctx.call("status")["pos"][1]
    hover = max(py, math.floor(iy) + 1.05)
    if not skills._run_goto(ctx, cx, hover, cz, DROP_TOL, "strafe")[0]:
        # the way across at our height is blocked: over it from higher up
        top = hover + 2
        if not (skills._run_goto(ctx, cx, top, cz, 0.5, "strafe")[0]
                and skills._run_goto(ctx, cx, hover, cz, DROP_TOL, "strafe")[0]):
            return False
    return skills._run_goto(ctx, cx, iy + 0.05, cz, DROP_TOL, "strafe")[0]


# ------------------------------------------------------------------ shulker sessions

PENDING_SHULKER_NOTE = "pending_shulker"


def _pending_shulker(ctx: JobCtx) -> dict | None:
    raw = ctx.store.notes().get(PENDING_SHULKER_NOTE)
    if not raw:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or not value.get("box"):
            raise ValueError("missing box identity")
        return value
    except (ValueError, TypeError) as e:
        raise SkillError("SHULKER_RECOVERY", f"invalid pending shulker record: {e}; inspect the note",
                         blocked=True) from e


def _save_shulker(ctx: JobCtx, **changes):
    pending = _pending_shulker(ctx) or {}
    pending.update(changes)
    ctx.store.set_note(PENDING_SHULKER_NOTE, json.dumps(pending))


def _box_identity(item: dict) -> dict:
    return {"id": item["id"], "name": item.get("name"), "contents": item.get("contents") or {},
            "enchants": item.get("enchants") or {}}


def _recovery_error(pending, message):
    raise SkillError("SHULKER_RECOVERY", message + "; inspect the recorded box before resuming",
                     {"pending_shulker": pending}, blocked=True)


def _remember_shulker_view(ctx: JobCtx, view: dict):
    """Save only a confirmed view of our box; an interrupted click must not guess its contents."""
    pending = _pending_shulker(ctx)
    if not pending or pending.get("phase") not in ("placed", "open"):
        return
    if (not view.get("open") or view.get("container_slots") != SHULKER_SLOTS
            or not isinstance(view.get("title"), str) or view.get("carried")
            or (pending.get("phase") == "open" and
                (view.get("container_id") != pending.get("container_id")
                 or view.get("title") != pending.get("container_title")))):
        _recovery_error(pending, "the open container cannot be identified as the placed box")
    contents = {}
    for item in view.get("items", []):
        if not item.get("player_inv"):
            contents[item["id"]] = contents.get(item["id"], 0) + item["count"]
    # An unnamed dyed box has an item name such as "White Shulker Box", but its screen is simply
    # "Shulker Box". Bind the actual title only after checking the known position and original contents;
    # thereafter both this title (including custom names) and the menu id must stay the same.
    if pending["phase"] == "placed" and (
            _bare(_block_at(ctx, pending["pos"])) != pending["box"]["id"]
            or contents != pending["box"]["contents"]):
        _recovery_error(pending, "the first opened box differs from the recorded position/contents")
    _save_shulker(ctx, phase="open", container_id=view.get("container_id"),
                  container_title=view["title"],
                  box=dict(pending["box"], contents=contents))


def _recovered_slot(ctx: JobCtx, pending: dict) -> int | None:
    """A matching box must have been added since mining; a different dropped box is not a receipt."""
    identity = pending["box"]
    before = [s for s in pending.get("before_pickup", []) if s["slot"] < 36 and _box_identity(s) == identity]
    now = [s for s in _inventory(ctx)["slots"] if s["slot"] < 36 and _box_identity(s) == identity]
    if len(now) <= len(before):
        return None
    old_slots = {s["slot"] for s in before}
    return next((s["slot"] for s in now if s["slot"] not in old_slots), now[0]["slot"])


def _return_recovered_shulker(ctx: JobCtx, pending: dict, inv_slot: int):
    source = pending.get("source")
    if not source:
        return
    # Return empty boxes to the reserved sub-warehouse and route filled boxes by their contents.
    sub, empty = source["sub"], _empty_sub()
    if empty and not pending["box"].get("contents"):
        sub = empty
    elif empty and sub == empty:
        sub = _dest_sub(empty)
        if sub is None:
            ctx.log("the recovered box holds items and no sub-warehouse but the empty-box one has room; "
                    "it stays in the inventory")
            return
    v = open_sub(ctx, sub)
    cs = v["container_slots"]
    src = _menu_slot_of(inv_slot, cs)
    used, _ = _player_slots(v)
    if src not in used or _box_identity(used[src]) != pending["box"]:
        _recovery_error(pending, "the recovered box moved before it could be returned")
    taken = {it["slot"] for it in v.get("items", []) if not it.get("player_inv")}
    pref = source.get("slot") if sub == source["sub"] else None
    target = pref if pref is not None and pref not in taken else next((s for s in range(cs) if s not in taken), None)
    if target is None or v.get("carried"):
        _recovery_error(pending, "no empty warehouse slot/cursor is available to return the recovered box")
    _save_shulker(ctx, phase="returning", return_sub=sub, return_slot=target, return_src=src)
    _move(ctx, src, target)
    after = _view(ctx)
    row = next((it for it in after.get("items", []) if not it.get("player_inv") and it["slot"] == target), None)
    if after.get("carried") or row is None or _box_identity(row) != pending["box"]:
        _recovery_error(pending, "the warehouse has not confirmed the returned box")
    _close(ctx)


def recover_pending_shulker(ctx: JobCtx):
    """Called before a job starts/resumes. Reconcile the previous session before any new work.

    Cancellation still stops every action normally. Uncertain identity or a changed world blocks recovery;
    the durable record is kept so neither another box nor an unrelated block is mined as compensation.
    """
    pending = _pending_shulker(ctx)
    if not pending:
        return
    ctx.checkpoint()
    status = ctx.call("status")
    if any(status.get(k) != v for k, v in pending["world"].items()):
        _recovery_error(pending, "the player/server/dimension differs from the interrupted box session")
    view = _view(ctx)
    if view.get("carried"):
        # The cursor is not safe to close blindly: a full inventory can drop it into the world.
        _recovery_error(pending, "an interrupted transfer still holds an item on the cursor")
    if pending["phase"] == "returning":
        v = open_sub(ctx, pending.get("return_sub", pending["source"]["sub"]))
        row = next((it for it in v.get("items", []) if not it.get("player_inv")
                    and it["slot"] == pending["return_slot"]), None)
        if row is not None and _box_identity(row) == pending["box"]:
            _close(ctx)
            ctx.store.set_note(PENDING_SHULKER_NOTE, None)
            return
        _close(ctx)
        # The move may not have happened. Continue only if the very same box is still carried.
    elif view.get("open"):
        _close(ctx)
    inv = _inventory(ctx)
    matching = [s for s in inv["slots"] if s["slot"] < 36 and _box_identity(s) == pending["box"]]
    slot = None
    phase = pending["phase"]
    if phase in ("carried", "recovered", "returning"):
        preferred = pending.get("inv")
        slot = next((s["slot"] for s in matching if s["slot"] == preferred), None)
        if slot is None and len(matching) == 1:
            slot = matching[0]["slot"]
        if slot is None:
            _recovery_error(pending, "cannot uniquely identify the interrupted box in the inventory")
    else:
        pos = pending["pos"]
        if math.dist(status["pos"], pending["stand"]) > 1.0:
            skills.fly_to(ctx, *pending["stand"], ENV[0].fly_command, tol=0.4)
        block = _bare(_block_at(ctx, pos))
        if block == pending["box"]["id"]:
            v = _open_placed(ctx, pos)
            contents = {k: n for k, n in v.get("container_totals", {}).items() if n}
            title = pending.get("container_title")
            if ((title is not None and v.get("title") != title) or v.get("carried")
                    or contents != pending["box"]["contents"]):
                _recovery_error(pending, "the placed box's title/contents differ from the last confirmed snapshot")
            # A cancellation before the first open has no screen title yet. The block id at the saved
            # position and unchanged contents have just been checked; retain the actual title for retries.
            _save_shulker(ctx, container_title=v.get("title"), container_id=v.get("container_id"))
            _close(ctx)
            slot = _break_and_collect(ctx, pos)
        elif block in AIR and phase == "placing" and len(matching) == pending.get("carried_count"):
            slot = next((s["slot"] for s in matching if s["slot"] == pending.get("inv")), None)
            if slot is None and len(matching) == 1:
                slot = matching[0]["slot"]
            if slot is None:
                _recovery_error(pending, "placement was interrupted and its box is ambiguous")
        elif block in AIR and phase == "collecting":
            slot = _recovered_slot(ctx, pending)
            if slot is None:
                collect_items(ctx, lambda item: item == pending["box"]["id"],
                              (pos[0] + 0.5, pos[1], pos[2] + 0.5), radius=20, timeout=60)
                slot = _recovered_slot(ctx, pending)
            if slot is None:
                _recovery_error(pending, "the mined box has not been identified in the inventory")
        else:
            _recovery_error(pending, "the recorded box is missing or another block occupies its position")
        _save_shulker(ctx, phase="recovered", inv=slot)
    _return_recovered_shulker(ctx, _pending_shulker(ctx), slot)
    ctx.store.set_note(PENDING_SHULKER_NOTE, None)
    ctx.log("recovered the interrupted shulker session")


def _with_open_shulker(ctx: JobCtx, inv_slot: int, action, source: dict | None = None) -> tuple[object, int]:
    """Place the shulker at inventory slot, open it, run action(view), close, break and pick it up again.
    Returns (action result, inventory slot the shulker is back in)."""
    if pending := _pending_shulker(ctx):
        # Recovering can return this very box to its warehouse and invalidate inv_slot. Public storage
        # entry points reconcile before planning slots; never recover midway through an already chosen move.
        _recovery_error(pending, "recover the previous shulker session and replan inventory slots first")
    inventory = _inventory(ctx)
    item = next((s for s in inventory["slots"] if s["slot"] == inv_slot), None)
    if item is None or not is_shulker(item["id"]):
        raise SkillError("SHULKER_LOST", f"inventory slot {inv_slot} no longer holds the intended box", blocked=True)
    status = ctx.call("status")
    identity = _box_identity(item)
    ctx.store.set_note(PENDING_SHULKER_NOTE, json.dumps({
        "box": identity, "phase": "carried", "inv": inv_slot, "source": source,
        "world": {k: status.get(k) for k in ("player_name", "server", "dimension")},
        "carried_count": sum(s["slot"] < 36 and _box_identity(s) == identity for s in inventory["slots"])}))
    hotbar = _to_hotbar(ctx, inv_slot)
    _save_shulker(ctx, inv=hotbar)
    pos = _place_shulker(ctx, hotbar)
    cleanup = True
    try:
        v = _open_placed(ctx, pos)
        _remember_shulker_view(ctx, v)
        result = action(v)
    except (JobCancelled, BridgeError):
        # A cancelled or unconfirmed RPC is not permission for more clicks/mining. Keep the last known
        # identity; the next job reconciles it instead of adopting whatever screen happens to be open.
        cleanup = False
        raise
    except SkillError as e:
        if e.code in ("CONTAINER_CHANGED", "CURSOR_BUSY", "SHULKER_RECOVERY", "ACTION_UNCONFIRMED"):
            cleanup = False
        raise
    finally:
        if cleanup:
            view = _view(ctx)
            if view.get("open"):
                _remember_shulker_view(ctx, view)
                _close(ctx)
            back_in = _break_and_collect(ctx, pos)
            ctx.store.set_note(PENDING_SHULKER_NOTE, None)
    return result, back_in


# ------------------------------------------------------------------ box cache for long tasks
# While a long task runs (ctx.progress["keep_boxes"]), shulkers fetched from the warehouse stay in the
# inventory instead of going straight back, so the next segments restock from them. The list lives in the
# notes (so get_briefing shows it after a crash) and every box goes back to its old slot at the end.
MAX_BORROWED = 6     # a 6-material road segment needs about 13 loose slots: 6 boxes still leave room
# Below this many empty inventory slots, borrowed boxes go straight back. A kept box needs no spare slot of
# its own (it is broken back into the slot it was placed from), and _take_from always leaves one free.
MIN_FREE_SLOTS = 1
BORROWED_NOTE = "borrowed_boxes"


def _keep_boxes(ctx: JobCtx) -> bool:
    return bool(ctx.progress.get("keep_boxes"))


def _borrowed() -> list[dict]:
    try:
        return json.loads(ENV[1].notes().get(BORROWED_NOTE) or "[]")
    except ValueError:
        return []


def _set_borrowed(boxes: list[dict]):
    ENV[1].set_note(BORROWED_NOTE, json.dumps(boxes) if boxes else None)


def _box_score(ctx: JobCtx, item: str | None) -> float:
    """How much carrying a box of `item` saves: the inventory slots that item fills per unit of a long task
    (per segment: quartz slabs 6.3, fence gates 1.6, ice and mud 0.8, sea lanterns 0.3, froglights 0.06).
    0 for items the rest of the task needs only a stack or two of: carried loose, no box needed."""
    ahead = getattr(ctx, "progress", {}).get("lookahead")
    if not ahead:
        return 1.0                  # usage unknown (not an extend): every box counts the same, as before
    per = (ahead.get("per_unit") or {}).get(item, 0) if item else 0
    if not per:
        return 0.0
    if per * (ahead.get("left", 0) + 1) <= KEEP_BOX_MIN_STACKS * _stack_max(item):
        return 0.0
    score = per / _stack_max(item)
    return score if score >= KEEP_BOX_MIN_SCORE else 0.0


KEEP_BOX_MIN_STACKS = 2     # rest of the task needs no more than this many stacks: loose is enough
KEEP_BOX_MIN_SCORE = 0.25   # under a stack every 4 segments: a warehouse trip now and then costs less than a slot


def _locate_borrowed(ctx: JobCtx, b: dict, skip=()) -> int | None:
    """Inventory slot of a borrowed box: its recorded slot if that still holds it, else a box with its item."""
    shulkers = {s["slot"]: s.get("contents") or {} for s in _inventory(ctx)["slots"]
                if s["slot"] < 36 and is_shulker(s["id"]) and s["slot"] not in skip}
    if b["inv"] in shulkers and (b.get("item") is None or not shulkers[b["inv"]] or b["item"] in shulkers[b["inv"]]):
        return b["inv"]
    return next((k for k, c in shulkers.items() if b.get("item") and b["item"] in c), None)


def _keep_or_swap(ctx: JobCtx, item: str | None, back: dict, skip=()) -> bool:
    """Whether a box of `item` just unpacked should stay (long task). It must be worth carrying; when every
    borrowed place is taken, it replaces the least useful borrowed box if it beats it, and that one is
    added to `back` to go home in this same visit."""
    score = _box_score(ctx, item)
    if score <= 0:
        return False
    boxes = _borrowed()
    if len(boxes) < MAX_BORROWED:
        return True
    worst = min(boxes, key=lambda b: _box_score(ctx, b.get("item")))
    if _box_score(ctx, worst.get("item")) >= score:
        return False
    slot = _locate_borrowed(ctx, worst, skip)
    if slot is None:
        return False
    _set_borrowed([b for b in boxes if b is not worst and b != worst])
    empty = not next((s.get("contents") for s in _inventory(ctx)["slots"] if s["slot"] == slot), None)
    dest, pref = (_empty_sub(), None) if empty and _empty_sub() else (worst["sub"], worst["slot"])
    back.setdefault(dest, []).append((pref, slot, {"sub": worst["sub"], "slot": worst["slot"]}))
    what = f"{worst['item'].split(':')[-1]} box" if worst.get("item") else "box"
    ctx.log(f"returning the {what} (warehouse #{worst['sub']} slot {worst['slot']}) to keep a "
            f"{item.split(':')[-1]} box instead: more of it is used per segment")
    return True


def _open_carried(ctx: JobCtx, inv_slot: int, action) -> tuple[object, int]:
    """_with_open_shulker for a carried box; keeps a borrowed box's recorded slot up to date."""
    result, back_in = _with_open_shulker(ctx, inv_slot, action)
    boxes = _borrowed()
    if any(b["inv"] == inv_slot for b in boxes):
        _set_borrowed([dict(b, inv=back_in) if b["inv"] == inv_slot else b for b in boxes])
    return result, back_in


def _empty_sub() -> int | None:
    return ENV[0].empty_box_sub if ENV and getattr(ENV[0], "empty_box_sub", None) else None


def return_borrowed(ctx: JobCtx) -> dict:
    """Put every borrowed shulker back into its warehouse slot (or the first free one of that sub-warehouse);
    one that ended up empty goes to the empty-box sub-warehouse instead. A box is found by its recorded
    inventory slot, or, if things moved, by the material it held."""
    returned, left = 0, []
    shulkers = {s["slot"]: s for s in _inventory(ctx)["slots"] if s["slot"] < 36 and is_shulker(s["id"])}
    claimed, by_sub = set(), {}
    for b in _borrowed():
        def holds(slot):
            c = shulkers[slot].get("contents") or {}
            return not c or b.get("item") is None or b["item"] in c

        slot = b["inv"] if b["inv"] in shulkers and b["inv"] not in claimed and holds(b["inv"]) else None
        if slot is None and b.get("item"):
            slot = next((k for k, sh in shulkers.items()
                         if k not in claimed and b["item"] in (sh.get("contents") or {})), None)
        if slot is None:
            ctx.log(f"cannot find the box borrowed from warehouse #{b['sub']} slot {b['slot']} in the inventory")
            left.append(b)
            continue
        claimed.add(slot)
        empty = not (shulkers[slot].get("contents") or {})
        dest, pref = (_empty_sub(), None) if empty and _empty_sub() else (b["sub"], b["slot"])
        by_sub.setdefault(dest, []).append((pref, slot, b))
    pending = [b for moves in by_sub.values() for _, _, b in moves]
    for n, moves in by_sub.items():                 # one visit per sub-warehouse
        for b, err in _return_many(ctx, n, moves):
            pending.remove(b)
            if err:
                ctx.log(f"could not return the box borrowed from warehouse #{b['sub']} slot {b['slot']}: {err}")
                left.append(b)
            else:
                returned += 1
            _set_borrowed(left + pending)          # saved after every box, so a crash loses nothing
    if returned and not left:
        ctx.log(f"returned {returned} borrowed shulker boxes to the warehouse")
    if left:
        raise SkillError("BOXES_NOT_RETURNED", f"{len(left)} borrowed shulker boxes are still in the inventory",
                         {"boxes": left}, blocked=True)
    return {"returned": returned}


def store_empty_boxes(ctx: JobCtx) -> int:
    """Put every empty shulker box in the inventory into the empty-box sub-warehouse."""
    sub = _empty_sub()
    if not sub:
        return 0
    empty = [s["slot"] for s in sorted(_inventory(ctx)["slots"], key=lambda s: -s["slot"])
             if s["slot"] < 36 and is_shulker(s["id"]) and not (s.get("contents") or {})]
    stored = 0
    if empty:                               # all of them in one visit
        for slot, err in _return_many(ctx, sub, [(None, slot, slot) for slot in empty]):
            if err:
                ctx.log(f"could not store an empty shulker box in warehouse #{sub}: {err}")
                continue
            stored += 1
            _set_borrowed([b for b in _borrowed() if b["inv"] != slot])
    # A borrowed box that was emptied and stored here is done with, even if it had moved slot since it
    # was recorded.
    if stored:
        carried = [sh.get("contents") or {} for sh in _inventory(ctx)["slots"] if sh["slot"] < 36 and is_shulker(sh["id"])]
        left = [b for b in _borrowed() if b.get("item") is None or any(b["item"] in c for c in carried)]
        for b in _borrowed():
            if b not in left:
                ctx.log(f"the box borrowed from warehouse #{b['sub']} slot {b['slot']} was emptied and stored in #{sub}")
        _set_borrowed(left)
    return stored


def _stack_max(item_id: str) -> int:
    # Leave a free slot to recover the shulker even when filled buckets require separate slots.
    if item_id.endswith("_bucket") or item_id.endswith("potion"):
        return 1
    return 16 if any(k in item_id for k in STACK_16) else 64


def free_budget(inv: dict) -> int:
    """Inventory slots a restock may fill: the empty ones plus what merging partial stacks frees, minus the
    one that stays free for the shulker box."""
    stacks = {}
    for s in inv["slots"]:
        if s["slot"] < 36 and not is_shulker(s["id"]):
            stacks.setdefault(s["id"], []).append(s["count"])
    merge_gain = sum(len(c) - math.ceil(sum(c) / _stack_max(k)) for k, c in stacks.items() if max(c) > 1)
    return inv["empty_main_slots"] + merge_gain - 1


def fill_ahead(target: dict, have: dict, budget: int, per_unit: dict, units_left: int) -> dict:
    """Long repeating task (`units_left` more units, e.g. segments, each needing `per_unit`): top up the items
    this restock fetches anyway, one stack at a time to whichever would run out soonest, until `budget` slots
    are used. Opening a box costs the same for one segment's worth as for three, so each box then comes out
    every few segments instead of every one, and the items tend to run out together."""
    def slots(t):
        return sum(max(0, math.ceil(n / _stack_max(k)) - math.ceil(have.get(k, 0) / _stack_max(k))) for k, n in t.items())

    # Distribute the inventory budget across required materials before fetching additional stacks.
    held = sum(math.ceil(have.get(k, 0) / _stack_max(k)) for k in per_unit)
    per_slot = sum(n / _stack_max(k) for k, n in per_unit.items())
    units = min(units_left + 1, (budget + held) / per_slot) if per_slot else units_left + 1
    out = dict(target)
    cap = {k: math.ceil(per_unit[k] * units) for k, n in target.items() if n > have.get(k, 0) and per_unit.get(k)}
    for k in cap:                          # fill each started stack: costs no extra slot
        mx = _stack_max(k)
        out[k] = max(out[k], min(cap[k], math.ceil(out[k] / mx) * mx))
    while open_ := [k for k in cap if out[k] < cap[k]]:
        k = min(open_, key=lambda k: out[k] / per_unit[k])
        nxt = dict(out, **{k: min(cap[k], out[k] + _stack_max(k))})
        if slots(nxt) > budget:
            break                          # every further stack costs a slot as well
        out = nxt
    return out


def plan_restock(total: dict, have: dict, budget: int, cell_needs) -> dict:
    """Loose amounts to hold ({item: count}) when restocking for `total`. If it all fits in `budget` slots,
    that is `total`. Otherwise one stack of every needed item (if that fits), then what the route needs cell
    by cell (`cell_needs`, an iterable of {item: count} in route order, only consumed here), then the rest of
    the slots shared out a stack at a time to whatever still lacks the most, so no one item fills them all."""
    def base(k):
        return have.get(k, 0)

    def slots(target):
        return sum(max(0, math.ceil(n / _stack_max(k)) - math.ceil(base(k) / _stack_max(k))) for k, n in target.items())

    full = {k: max(n, base(k)) for k, n in total.items()}
    if slots(full) <= budget:
        return full
    target = {k: max(base(k), min(n, _stack_max(k))) for k, n in total.items() if n > base(k)}
    if slots(target) > budget:
        target = {}
    cum = {}
    for need in cell_needs:
        for k, n in need.items():
            cum[k] = cum.get(k, 0) + n
        nxt = dict(target)
        for k, n in cum.items():
            if k in total:
                nxt[k] = max(nxt.get(k, 0), base(k), min(n, total[k]))
        if slots(nxt) > budget:
            break
        target = nxt
    for k, n in target.items():            # fill each started stack: costs no extra slot
        mx = _stack_max(k)
        target[k] = min(total[k], max(n, -(-n // mx) * mx)) if n > base(k) else n
    while True:
        rest ={k: n - max(target.get(k, 0), base(k)) for k, n in total.items() if n > max(target.get(k, 0), base(k))}
        if not rest:
            break
        k = max(rest, key=rest.get)
        nxt = dict(target, **{k: min(total[k], max(target.get(k, 0), base(k)) + _stack_max(k))})
        if slots(nxt) > budget:
            break
        target = nxt
    return target


def _compact(ctx: JobCtx, v: dict) -> dict:
    """Merge partial stacks of the same item in the player part of an open shulker view (frees slots).
    Returns the fresh view."""
    tried = set()
    for _ in range(24):
        used, _ = _player_slots(v)
        groups = {}
        for slot, it in used.items():
            if not is_shulker(it["id"]) and it["count"] < _stack_max(it["id"]):
                groups.setdefault(it["id"], []).append(slot)
        pair = None
        for slots in groups.values():
            slots.sort(key=lambda s: used[s]["count"])
            if len(slots) >= 2 and used[slots[-1]]["count"] > 1 and (slots[0], slots[-1]) not in tried:
                pair = (slots[0], slots[-1])
                break
        if pair is None:
            return v
        tried.add(pair)
        donor, target = pair
        # pick the small stack up, drop it on the big one, put any remainder back where it came from
        for s in (donor, target, donor):
            ctx.call("container_click", slot=s)
            ctx.sleep(0.15)
        v = _view(ctx)
    return v


def _take_from(ctx: JobCtx, v: dict, wants: dict, shulker: bool = False) -> dict:
    """Move stacks of wanted items from the open container into the player inventory. Returns {item: moved}.
    In a shulker box, partial stacks are merged first and a stack that fits onto partial stacks is
    shift-clicked there (no empty slot used); plugin GUIs only get plain clicks into empty slots."""
    if shulker:
        v = _compact(ctx, v)
    cs = v["container_slots"]
    moved = {}
    for it in [i for i in v.get("items", []) if not i.get("player_inv") and i["slot"] < cs]:
        if is_shulker(it["id"]) and it.get("contents"):
            continue                    # a box requested as a building block must be empty
        need = wants.get(it["id"], 0) - moved.get(it["id"], 0)
        if need <= 0:
            continue
        used, empty = _player_slots(v)
        room = sum(_stack_max(it["id"]) - u["count"] for u in used.values() if u["id"] == it["id"])
        # keep one slot free: the shulker box itself has to fit back into the inventory when it is
        # broken
        if shulker and (it["count"] <= room or len(empty) > 1):
            # shift-click: tops up partial stacks, then uses at most one empty slot; one click, not two
            ctx.call("container_click", slot=it["slot"], mode="QUICK_MOVE")
            ctx.sleep(0.1)
        elif len(empty) > 1:
            _move(ctx, it["slot"], empty[0])
        else:
            ctx.no_room = True
            break
        moved[it["id"]] = moved.get(it["id"], 0) + it["count"]
        v = _view(ctx)
        _remember_shulker_view(ctx, v)
    return moved


def _put_into(ctx: JobCtx, v: dict, items: dict) -> dict:
    """Store whole stacks within the requested amount, counting only observed transfers.

    Like _deposit_loose, never move a stack larger than the remaining surplus: the rest may be the
    player's own materials. A full box can reject or partly accept QUICK_MOVE, so its click is not a receipt.
    """
    used, _ = _player_slots(v)
    moved = {}
    for slot, it in sorted(used.items()):
        want = items.get(it["id"])
        if want is None or (want != "all" and moved.get(it["id"], 0) >= want):
            continue
        current = next((s for s in v.get("items", []) if s["slot"] == slot and s.get("player_inv")), None)
        if current is None or current["id"] != it["id"]:
            continue
        if want != "all" and current["count"] > want - moved.get(it["id"], 0):
            continue
        if v.get("carried"):
            raise SkillError("CURSOR_BUSY", "put away the item on the cursor before storing materials", blocked=True)
        def count(view, player):
            return sum(s["count"] for s in view.get("items", [])
                       if bool(s.get("player_inv")) == player and s["id"] == it["id"])
        before_player, before_box = count(v, True), count(v, False)
        ctx.call("container_click", slot=slot, mode="QUICK_MOVE")
        ctx.sleep(0.15)
        after = _view(ctx)
        if (not after.get("open") or after.get("container_id") != v.get("container_id")
                or after.get("title") != v.get("title") or after.get("carried")):
            raise SkillError("CONTAINER_CHANGED", "container changed while storing materials; check the inventory",
                             blocked=True)
        actual = min(max(0, before_player - count(after, True)), max(0, count(after, False) - before_box))
        if actual:
            moved[it["id"]] = moved.get(it["id"], 0) + actual
        v = after
        _remember_shulker_view(ctx, v)
    return moved


# ------------------------------------------------------------------ restock / deposit

def restock(ctx: JobCtx, items: dict, use_warehouse: bool = True) -> dict:
    """Make sure the inventory holds at least `items` ({item: count}) loose."""
    recover_pending_shulker(ctx)
    report = {"from_carried_shulkers": {}, "from_warehouse": {}}

    def missing() -> dict:
        inv = _inventory(ctx)
        return {k: n - _loose(inv, k) for k, n in items.items() if n > _loose(inv, k)}

    need = missing()
    if not need:
        return {"already_had": items, **report}
    ctx.log(f"restock needs {need}")
    ctx.no_room = False
    if _inventory(ctx)["empty_main_slots"] < 2:
        store_empty_boxes(ctx)

    # 1. shulkers carried in the inventory. Re-read the inventory before every box: opening one swaps it
    # into the hotbar and it comes back into any free slot, so slots listed up front point at other
    # boxes
    for _ in range(40):
        need = missing()
        if not need:
            break
        boxes = [s for s in _inventory(ctx)["slots"] if s["slot"] < 36 and is_shulker(s["id"])
                 and any(k in (s.get("contents") or {}) for k in need)]
        if not boxes:
            break
        s = min(boxes, key=lambda s: _restock_order(s.get("contents") or {}, need))
        moved, _ = _open_carried(ctx, s["slot"], lambda v, want=dict(need): _take_from(ctx, v, want, True))
        for k, n in moved.items():
            report["from_carried_shulkers"][k] = report["from_carried_shulkers"].get(k, 0) + n
        if ctx.no_room or not moved:
            break           # every further box would be placed, opened and broken for nothing

    # 2. the warehouse: plan which slots to use from the index, then one visit per sub-warehouse for all of
    # them (one box per visit cost three menu rounds each: check, take out, put back)
    need = missing()
    if need and use_warehouse and not ctx.no_room:
        _ensure_index(ctx)
        # two rounds: a stale index entry refreshes that warehouse page, and the second round uses it
        for _round in range(3):
            if _round == 2:
                # still short by the index: the user may have stocked a page this task never
                # opened. Scan every page once, then a last round.
                ctx.log(f"warehouse index has too few {sorted(missing())}; rescanning the whole warehouse")
                scan_warehouse(ctx)
            picks = _warehouse_picks(missing())
            for n in sorted({p["sub"] for p in picks}, key=lambda n: -sum(p["sub"] == n for p in picks)):
                if not missing() or ctx.no_room:
                    break
                got = _fetch_from_sub(ctx, n, [p for p in picks if p["sub"] == n], missing)
                for k, c in got.items():
                    report["from_warehouse"][k] = report["from_warehouse"].get(k, 0) + c
            if not missing() or ctx.no_room:
                break

    need = missing()
    if need and ctx.no_room:
        raise SkillError("INVENTORY_FULL", f"found {sorted(need)} but the inventory has no room left to take them "
                         "(one slot stays free for the shulker box)", {"short": need, **report}, blocked=True)
    if need:
        raise SkillError("MISSING_MATERIALS", f"could not find enough in shulkers or the warehouse: {need}",
                         {"short": need, **report}, blocked=True)
    if stored := store_empty_boxes(ctx):
        report["empty_boxes_stored"] = stored
    ctx.log(f"restock done: {report}")
    return report


def _warehouse_picks(need: dict) -> list[dict]:
    """Index rows to fetch `need` from: per item, loose stacks first, then partly used boxes, until the
    index says there is enough."""
    picks = []
    for item, n in need.items():
        got = 0
        for src in sorted(find_in_warehouse(item), key=lambda r: (
                not r["loose"], *_restock_order(r.get("shulker_contents") or {}, [item]))):
            if got >= n:
                break
            if not any((p["sub"], p["slot"]) == (src["sub"], src["slot"]) for p in picks):
                picks.append(src)
            got += src["count"]
    return picks


def _fetch_from_sub(ctx: JobCtx, n: int, srcs: list[dict], missing) -> dict:
    """One visit to sub-warehouse n: take its loose stacks and take out its boxes in `srcs` (as many as leave
    room to unpack them), unpack the boxes, then put them back with one visit per destination. `missing()`
    gives what is still needed. Returns {item: moved}."""
    moved = {}

    def add(got):
        for k, c in got.items():
            moved[k] = moved.get(k, 0) + c

    out = []                                # (index row, inventory slot, warehouse row)
    v = open_sub(ctx, n)
    cs = v["container_slots"]
    try:
        for src in srcs:
            coming = {}
            for _, _, row in out:
                for k, c in (row.get("contents") or {}).items():
                    coming[k] = coming.get(k, 0) + c
            still = {k: c - coming.get(k, 0) for k, c in missing().items() if c > coming.get(k, 0)}
            if not still:
                break
            v = _view(ctx)
            row = next((it for it in v.get("items", []) if it["slot"] == src["slot"] and not it.get("player_inv")), None)
            # The index can be stale (the user rearranges the warehouse by hand): check the slot really holds
            # what we came for before touching it; closing records this page, and the next round re-plans.
            if row is None or not (row["id"] in still if src["loose"] else
                                   is_shulker(row["id"]) and any(k in (row.get("contents") or {}) for k in still)):
                ctx.log(f"warehouse #{n} slot {src['slot']} no longer holds {sorted(still)} (index was stale); refreshed it")
                continue
            if src["loose"]:
                add(_take_from(ctx, v, still))
                if ctx.no_room:
                    break
                continue
            _, empty = _player_slots(v)
            # boxes out at once each take a slot: leave room for what they will unpack, plus the free one
            if out and len(empty) <= sum(math.ceil(c / _stack_max(k)) for k, c in still.items()) + 1:
                break
            hotbar = [s for s in empty if s >= cs + 27]
            dst = hotbar[0] if hotbar else (empty[0] if empty else None)
            if dst is None:
                ctx.no_room = True
                break
            _move(ctx, src["slot"], dst)
            out.append((src, dst - (cs + 27) if dst >= cs + 27 else dst - cs + 9, row))
    finally:
        _close(ctx)

    back = {}                               # destination sub -> [(preferred slot, inventory slot, tag)]
    for i, (src, inv_slot, row) in enumerate(out):
        try:
            got, back_in = _with_open_shulker(ctx, inv_slot, lambda sv: _take_from(ctx, sv, missing(), True),
                                             source={"sub": n, "slot": src["slot"]})
        except SkillError:
            if _pending_shulker(ctx):
                raise              # resolve the interrupted box/cursor before opening other containers could not place/open it here: put back this box and the ones still waiting before giving up. Found by what they hold: moving one into the hotbar to place it swaps slots with whatever was there
            taken = {m[1] for ms in back.values() for m in ms}
            for s2, slot2, row2 in out[i:]:
                at = _box_slot(ctx, row2.get("contents") or {}, prefer=slot2, skip=taken)
                if at is not None:
                    taken.add(at)
                    back.setdefault(n, []).append((s2["slot"], at, s2))
            _put_back(ctx, back)
            raise
        add(got)
        box = next((s for s in _inventory(ctx)["slots"] if s["slot"] == back_in), None)
        emptied = box is not None and not (box.get("contents") or {})
        # Keep it (long task) only while there is room: a kept box takes a slot, so only if the
        # materials this restock still has to fetch fit beside it. The boxes still waiting to be
        # unpacked hold their slots already. And only the boxes most used per segment
        # (_keep_or_swap).
        contents = row.get("contents") or {}
        main = max(contents, key=contents.get) if contents else None
        # boxes still to unpack or already headed home are not borrowed ones to swap out
        busy = {slot2 for _, slot2, _ in out[i + 1:]} | {back_in} | {m[1] for ms in back.values() for m in ms}
        room = _inventory(ctx)["empty_main_slots"] >= MIN_FREE_SLOTS + len(missing())
        if not emptied and _keep_boxes(ctx) and room and _keep_or_swap(ctx, main, back, skip=busy):
            _set_borrowed(_borrowed() + [{"sub": n, "slot": src["slot"], "inv": back_in, "item": main}])
            ctx.log(f"keeping the shulker from warehouse #{n} slot {src['slot']} until the task ends")
        elif emptied and _empty_sub():
            back.setdefault(_empty_sub(), []).append((None, back_in, src))  # emptied: the empty-box warehouse
        else:
            back.setdefault(n, []).append((src["slot"], back_in, src))
    _put_back(ctx, back)
    return moved


def _box_slot(ctx: JobCtx, contents: dict, prefer: int | None = None, skip=()) -> int | None:
    """Inventory slot of a shulker box holding exactly `contents`: `prefer` if that one does, else any."""
    boxes = {s["slot"]: s.get("contents") or {} for s in _inventory(ctx)["slots"]
             if s["slot"] < 36 and is_shulker(s["id"]) and s["slot"] not in skip}
    if boxes.get(prefer) == contents:
        return prefer
    return next((k for k, c in boxes.items() if c == contents), None)


def store_boxes(ctx: JobCtx, materials) -> dict:
    """End of a build: every shulker box in the inventory that holds this build's materials, or nothing, goes
    into the warehouse: next to boxes of the same material if the index knows any, else the first sub-warehouse
    with room; an empty one to the empty-box sub-warehouse. Returns {stored, left}."""
    mats = None if materials is None else set(materials)        # None: every box carried
    boxes = [s for s in _inventory(ctx)["slots"] if s["slot"] < 36 and is_shulker(s["id"])
             and (not s.get("contents") or mats is None or mats & set(s["contents"]))]
    if not boxes:
        return {}
    plan = {}                                    # sub -> [(None, inventory slot, box)]
    subs = sorted(ENV[1].warehouse_subs()) if ENV else []
    for b in boxes:
        contents = b.get("contents") or {}
        if not contents and _empty_sub():
            dest = [_empty_sub()]
        else:
            main = max(contents, key=contents.get) if contents else None
            near = [r["sub"] for r in find_in_warehouse(main) if not r["loose"]] if main else []
            dest = list(dict.fromkeys(near + [x for x in subs if x != _empty_sub()]))
        if dest:
            plan.setdefault(dest[0], []).append((None, b["slot"], dict(b, dest=dest)))
    stored, left = 0, []
    while plan:
        sub, moves = next(iter(plan.items()))
        del plan[sub]
        for b, err in _return_many(ctx, sub, moves):
            if not err:
                stored += 1
            elif len(b["dest"]) > 1:            # that one is full: the next sub-warehouse
                rest = b["dest"][1:]
                plan.setdefault(rest[0], []).append((None, b["slot"], dict(b, dest=rest)))
            else:
                left.append({"slot": b["slot"], "contents": b.get("contents"), "error": err})
    if stored or left:
        ctx.log(f"stored {stored} shulker boxes in the warehouse" + (f", could not: {left}" if left else ""))
    # a borrowed box stored here is home too (only those still carried stay on the list)
    carried = [sh.get("contents") or {} for sh in _inventory(ctx)["slots"] if sh["slot"] < 36 and is_shulker(sh["id"])]
    _set_borrowed([b for b in _borrowed() if b.get("item") and any(b["item"] in c for c in carried)])
    return {"stored": stored, "left": left}


def _put_back(ctx: JobCtx, back: dict):
    """Return fetched boxes, one visit per sub-warehouse. One that cannot go back is recorded as borrowed, so
    the end of the task (or return_borrowed) tries again instead of it being forgotten in the inventory."""
    for dest, moves in back.items():
        for src, err in _return_many(ctx, dest, moves):
            if err:
                ctx.log(f"could not return the shulker from warehouse #{src['sub']} slot {src['slot']}: {err}")
                inv_slot = next(m[1] for m in moves if m[2] is src)
                _set_borrowed(_borrowed() + [{"sub": src["sub"], "slot": src["slot"], "inv": inv_slot, "item": None}])


def _take_shulker_out(ctx: JobCtx, n: int, slot: int, expect: str | None = None) -> int | None:
    """Move the shulker at warehouse slot into the player inventory (hotbar first). Returns its inventory slot.
    With `expect`, first checks the slot really holds a shulker containing that item; if the index was stale,
    refreshes this page of it and returns None without touching anything."""
    v = open_sub(ctx, n)
    cs = v["container_slots"]
    if expect is not None:
        row = next((it for it in v.get("items", []) if it["slot"] == slot and not it.get("player_inv")), None)
        if row is None or not is_shulker(row["id"]) or expect not in (row.get("contents") or {}):
            _close(ctx)
            ctx.log(f"warehouse #{n} slot {slot} no longer holds a shulker with {expect} (index was stale); refreshed it")
            return None
    _, empty = _player_slots(v)
    hotbar = [s for s in empty if s >= cs + 27]
    dst = hotbar[0] if hotbar else (empty[0] if empty else None)
    if dst is None:
        _close(ctx)
        raise SkillError("INVENTORY_FULL", "no free inventory slot to take a shulker box out", blocked=True)
    _move(ctx, slot, dst)
    _close(ctx)
    return dst - (cs + 27) if dst >= cs + 27 else dst - cs + 9


def _return_many(ctx: JobCtx, n: int, moves: list) -> list:
    """Put several shulkers back into sub-warehouse n in one visit. moves: [(preferred slot | None, inventory
    slot, tag)]. Returns [(tag, error message or None)] per box, in order."""
    v = open_sub(ctx, n)
    cs = v["container_slots"]
    out = []
    try:
        for pref, inv_slot, tag in moves:
            v = _view(ctx)
            used, _ = _player_slots(v)
            src = _menu_slot_of(inv_slot, cs)
            if src not in used or not is_shulker(used[src]["id"]):
                out.append((tag, f"expected the shulker box in inventory slot {inv_slot}"))
                continue
            taken = {it["slot"] for it in v.get("items", []) if not it.get("player_inv")}
            target = pref if pref is not None and pref not in taken else next((s for s in range(cs) if s not in taken), None)
            if target is None:
                out.append((tag, f"sub-warehouse #{n} is full"))
                continue
            _move(ctx, src, target)
            ctx.log(f"shulker returned to warehouse #{n} slot {target}")
            out.append((tag, None))
    finally:
        _close(ctx)
    return out


BORROW_KEEP_FREE = 10    # empty slots left for materials after borrowing boxes up front


def borrow_for_task(ctx: JobCtx, need: dict) -> int:
    """Start of a long task: take out the warehouse shulkers holding what the whole task needs beyond what is
    carried, one visit per sub-warehouse, so the segments restock from carried boxes only (each warehouse
    trip costs a menu round on top of the box itself). Returns how many boxes were borrowed."""
    if not _keep_boxes(ctx):
        return 0
    inv = _inventory(ctx)
    short = {k: n - inv["totals"].get(k, 0) - inv["in_shulkers"].get(k, 0) for k, n in need.items()}
    # only items worth a box, most used per segment first (_box_score)
    short = {k: n for k, n in short.items() if n > 0 and _box_score(ctx, k) > 0}
    room = min(MAX_BORROWED - len(_borrowed()), inv["empty_main_slots"] - BORROW_KEEP_FREE)
    if not short or room <= 0:
        return 0
    _ensure_index(ctx)
    # First one box of every item not carried in a box yet, then more of the most used ones. By
    # shortfall alone the biggest item takes every place.
    srcs = {item: sorted((r for r in find_in_warehouse(item) if not r["loose"]),
                         key=lambda r: _restock_order(r.get("shulker_contents") or {}, [item])) for item in short}
    got = {item: 0 for item in short}
    picks = []
    for first in (True, False):
        for item in sorted(short, key=lambda k: (inv["in_shulkers"].get(k, 0) > 0, -_box_score(ctx, k))):
            if first and inv["in_shulkers"].get(item, 0) > 0:
                continue
            for src in srcs[item]:
                if got[item] >= short[item] or len(picks) >= room:
                    break
                if any((p["sub"], p["slot"]) == (src["sub"], src["slot"]) for p in picks):
                    continue
                picks.append({"sub": src["sub"], "slot": src["slot"], "item": item})
                got[item] += src["count"]
                if first:
                    break
    borrowed = 0
    for n in sorted({p["sub"] for p in picks}):
        v = open_sub(ctx, n)
        cs = v["container_slots"]
        try:
            for p in (p for p in picks if p["sub"] == n):
                v = _view(ctx)
                row = next((it for it in v.get("items", []) if it["slot"] == p["slot"] and not it.get("player_inv")), None)
                _, empty = _player_slots(v)
                if row is None or not is_shulker(row["id"]) or p["item"] not in (row.get("contents") or {}):
                    continue                                   # stale index: restock will find another
                if len(empty) <= BORROW_KEEP_FREE:
                    break
                dst = empty[0]
                _move(ctx, p["slot"], dst)
                inv_slot = dst - (cs + 27) if dst >= cs + 27 else dst - cs + 9
                _set_borrowed(_borrowed() + [{"sub": n, "slot": p["slot"], "inv": inv_slot, "item": p["item"]}])
                borrowed += 1
        finally:
            _close(ctx)
    if borrowed:
        ctx.log(f"borrowed {borrowed} shulker boxes for the whole task: {[(p['sub'], p['slot'], p['item']) for p in picks]}")
    return borrowed


def _return_shulker(ctx: JobCtx, n: int, preferred_slot: int | None, inv_slot: int):
    """Put the shulker at inventory slot back into sub-warehouse n, at its old slot if still free."""
    v = open_sub(ctx, n)
    cs = v["container_slots"]
    used, _ = _player_slots(v)
    src = _menu_slot_of(inv_slot, cs)
    if src not in used or not is_shulker(used[src]["id"]):
        _close(ctx)
        raise SkillError("SHULKER_LOST", f"expected the shulker box in inventory slot {inv_slot}", blocked=True)
    taken = {it["slot"] for it in v.get("items", []) if not it.get("player_inv")}
    target = preferred_slot if preferred_slot is not None and preferred_slot not in taken else \
        next((s for s in range(cs) if s not in taken), None)
    if target is None:
        _close(ctx)
        raise SkillError("WAREHOUSE_FULL", f"sub-warehouse #{n} is full", blocked=True)
    _move(ctx, src, target)
    _close(ctx)
    ctx.log(f"shulker returned to warehouse #{n} slot {target}")


def _storable(inv: dict, item: str, amount) -> int:
    """How much of `amount` whole stacks can store: stacks go in whole and never beyond the amount (see
    _put_into), so a part of a single stack stores nothing."""
    if amount == "all":
        return _loose(inv, item)
    stacks = sorted((s["count"] for s in inv["slots"] if s["slot"] < 36 and s["id"] == item), reverse=True)
    left = amount
    for c in stacks:
        if c <= left:
            left -= c
    return amount - left


def deposit(ctx: JobCtx, items: dict) -> dict:
    """Store loose items ({item: count | "all"}): back into a shulker that already holds that item (carried
    first, then warehouse), otherwise into free warehouse slots. An amount whole stacks cannot make up is
    cut to what they can; one they cannot store at all is left out before any box is fetched."""
    recover_pending_shulker(ctx)
    report = {"into_carried_shulkers": {}, "into_warehouse_shulkers": {}, "into_warehouse": {}}

    def have(item):
        return _loose(_inventory(ctx), item)

    def storable(item, amount):
        return _storable(_inventory(ctx), item, amount)

    inv = _inventory(ctx)
    cut = {k: _storable(inv, k, n) for k, n in items.items() if n != "all"}
    if left_out := sorted(k for k, n in cut.items() if n == 0 and _loose(inv, k)):
        ctx.log(f"not storing {left_out}: no whole stack fits within the amount asked")
    items = {k: (n if n == "all" else cut[k]) for k, n in items.items() if n == "all" or cut[k] > 0}

    # 1. a carried shulker that already holds the item
    rest = {}
    for item, amount in items.items():
        if storable(item, amount) == 0:
            continue
        inv = _inventory(ctx)
        carried = next((s for s in inv["slots"] if s["slot"] < 36 and is_shulker(s["id"])
                        and item in (s.get("contents") or {})), None)
        if carried:
            moved, _ = _open_carried(ctx, carried["slot"], lambda v: _put_into(ctx, v, {item: amount}))
            report["into_carried_shulkers"][item] = moved.get(item, 0)
            if amount == "all":
                if have(item):
                    rest[item] = "all"
            elif moved.get(item, 0) < amount:
                rest[item] = amount - moved.get(item, 0)
        else:
            rest[item] = amount
    # 2. a warehouse shulker that holds it: all the boxes of one sub-warehouse out in one visit and back
    # in one visit
    if rest:
        _ensure_index(ctx)
        for _round in range(2):          # a stale index entry refreshes that page; the second round uses it
            homes = {}
            for item in rest:
                if storable(item, rest[item]) == 0:
                    continue
                home = next((r for r in find_in_warehouse(item)
                             if not r["loose"] and not _shulker_full(r.get("shulker_contents") or {})), None)
                if home:
                    homes.setdefault(home["sub"], []).append((item, home))
            for n, plan in homes.items():
                for item, c in _deposit_into_sub(ctx, n, plan, rest).items():
                    report["into_warehouse_shulkers"][item] = report["into_warehouse_shulkers"].get(item, 0) + c
                    if rest[item] != "all":
                        rest[item] = max(0, rest[item] - c)
            if not homes:
                break
    # 3. loose into free warehouse slots
    for item, amount in rest.items():
        if storable(item, amount) == 0:
            continue
        report["into_warehouse"][item] = _deposit_loose(ctx, item, amount)
    ctx.log(f"deposit done: {report}")
    return report


def _deposit_into_sub(ctx: JobCtx, n: int, plan: list, amounts: dict) -> dict:
    """One visit to sub-warehouse n to take out the boxes in plan ([(item, index row)]), fill each with its
    item, then one visit to put them all back. Returns {item: moved}."""
    out = []                                # (item, row, inventory slot)
    v = open_sub(ctx, n)
    cs = v["container_slots"]
    try:
        for item, row in plan:
            v = _view(ctx)
            it = next((i for i in v.get("items", []) if i["slot"] == row["slot"] and not i.get("player_inv")), None)
            if it is None or not is_shulker(it["id"]) or item not in (it.get("contents") or {}):
                ctx.log(f"warehouse #{n} slot {row['slot']} no longer holds a shulker with {item} (index was stale); refreshed it")
                continue
            _, empty = _player_slots(v)
            if not empty or (out and len(empty) < 2):
                break                       # the rest go on the next round
            hotbar = [s for s in empty if s >= cs + 27]
            dst = hotbar[0] if hotbar else empty[0]
            _move(ctx, row["slot"], dst)
            out.append((item, row, dst - (cs + 27) if dst >= cs + 27 else dst - cs + 9))
    finally:
        _close(ctx)
    moved, back = {}, []
    for i, (item, row, inv_slot) in enumerate(out):
        try:
            got, back_in = _with_open_shulker(ctx, inv_slot, lambda sv: _put_into(ctx, sv, {item: amounts[item]}),
                                             source={"sub": n, "slot": row["slot"]})
        except SkillError:
            if _pending_shulker(ctx):
                raise
            # could not place/open it here: put back this box and the ones still waiting before giving up
            inv = {s["slot"] for s in _inventory(ctx)["slots"] if is_shulker(s["id"])}
            back += [(r["slot"], slot, r) for _, r, slot in out[i:] if slot in inv]
            _put_back(ctx, {n: back})
            raise
        moved[item] = moved.get(item, 0) + got.get(item, 0)
        back.append((row["slot"], back_in, row))
    _put_back(ctx, {n: back})
    return moved


def _deposit_loose(ctx: JobCtx, item: str, amount) -> int:
    subs = ENV[1].warehouse_subs()
    rows = ENV[1].warehouse_rows()
    used = {}
    for r in rows:
        used.setdefault(r["sub"], set()).add(r["slot"])
    # the empty-box sub-warehouse is for empty shulkers: loose items go there only last
    order = sorted(subs, key=lambda n: (n == _empty_sub(), -sum(1 for r in rows if r["sub"] == n and r["item"] == item),
                                        len(used.get(n, ())) - subs[n]["slots"]))
    moved = 0
    for n in order:
        if amount != "all" and moved >= amount:
            break
        if len(used.get(n, ())) >= subs[n]["slots"]:
            continue
        v = open_sub(ctx, n)
        cs = v["container_slots"]
        taken = {it["slot"] for it in v.get("items", []) if not it.get("player_inv")}
        free = [s for s in range(cs) if s not in taken]
        stacks = [(s, it) for s, it in sorted(_player_slots(v)[0].items()) if it["id"] == item]
        # whole stacks only, never more than asked: a surplus of 8 must not carry off a stack of 62
        # that was the player's own
        if amount != "all":
            stacks = [(s, it) for s, it in stacks if it["count"] <= amount - moved]
        for (s, it), dst in zip(stacks, free):
            if amount != "all" and moved + it["count"] > amount:
                continue
            _move(ctx, s, dst)
            moved += it["count"]
        _close(ctx)
        if _loose(_inventory(ctx), item) == 0 or (amount != "all" and len(stacks) <= len(free)):
            break           # stored all it may, or what is left is bigger than the surplus
    return moved


# ------------------------------------------------------------------ packing loose stacks into boxes
PACK_ROOM = 8           # free inventory slots wanted while packing (the box, the stacks it carries, one spare)
PARKED_NOTE = "parked_boxes"


def _parked() -> list[dict]:
    try:
        return json.loads(ENV[1].notes().get(PARKED_NOTE) or "[]")
    except ValueError:
        return []


def _set_parked(boxes: list[dict]):
    ENV[1].set_note(PARKED_NOTE, json.dumps(boxes) if boxes else None)


def _rows(n: int) -> list[dict]:
    return [r for r in ENV[1].warehouse_rows() if r["sub"] == n]


def _park_boxes(ctx: JobCtx, sub: int):
    """Free inventory slots for packing: the carried boxes wait in sub-warehouse `sub` meanwhile (noted, so they
    come out again even after a crash)."""
    inv = _inventory(ctx)
    if inv["empty_main_slots"] >= PACK_ROOM:
        return
    boxes = sorted((s for s in inv["slots"] if s["slot"] < 36 and is_shulker(s["id"]) and s.get("contents")),
                   key=lambda s: -s["slot"])
    need = PACK_ROOM - inv["empty_main_slots"]
    moves = [(None, b["slot"], b) for b in boxes[:need]]
    if not moves:
        return
    for b, err in _return_many(ctx, sub, moves):
        if err:
            ctx.log(f"could not park the box in inventory slot {b['slot']}: {err}")
            continue
        _set_parked(_parked() + [{"sub": sub, "contents": b["contents"]}])
    ctx.log(f"parked {len(moves)} carried boxes in warehouse #{sub} while packing")


def _unpark_boxes(ctx: JobCtx):
    """Take the parked boxes out again (they go home with return_borrowed or store_boxes)."""
    for p in list(_parked()):
        ctx.checkpoint()
        v = open_sub(ctx, p["sub"])
        row = next((it for it in v.get("items", []) if not it.get("player_inv") and is_shulker(it["id"])
                    and (it.get("contents") or {}) == p["contents"]), None)
        _close(ctx)
        if row is None:
            ctx.log(f"parked box {sorted(p['contents'])[:3]} not found in warehouse #{p['sub']}")
        else:
            _take_shulker_out(ctx, p["sub"], row["slot"])
        _set_parked([q for q in _parked() if q is not p and q != p])


def _stack_key(it: dict) -> tuple:
    """What tells a carried stack apart from the player's own: item, count, name and enchantments."""
    return it["id"], it["count"], it.get("name"), json.dumps(it.get("enchants") or {}, sort_keys=True)


def _dest_sub(empty_sub: int, skip=()) -> int | None:
    """The sub-warehouse with the most room, the empty-box one aside."""
    subs = ENV[1].warehouse_subs()
    free = {k: v["slots"] - len(_rows(k)) for k, v in subs.items() if k != empty_sub and k not in skip}
    best = max(free, key=free.get, default=None)
    return best if best is not None and free[best] > 0 else None


def _tidy_empty_sub(ctx: JobCtx, empty_sub: int) -> int:
    """The empty-box sub-warehouse holds empty boxes only: boxes with something in them go to the
    sub-warehouse with the most room. Returns how many moved."""
    moved = 0
    full = [r for r in _rows(empty_sub) if is_shulker(r["item"]) and r["contents"]]
    for r in full:
        ctx.checkpoint()
        dest = _dest_sub(empty_sub)
        if dest is None:
            ctx.log("no room elsewhere for the filled boxes in the empty-box sub-warehouse")
            break
        slot = _take_shulker_out(ctx, empty_sub, r["slot"])
        if slot is None:
            continue
        for _, err in _return_many(ctx, dest, [(None, slot, r)]):
            if err:
                _return_many(ctx, empty_sub, [(r["slot"], slot, r)])
            else:
                moved += 1
    if moved:
        ctx.log(f"moved {moved} filled boxes out of warehouse #{empty_sub}")
    return moved


def _pack_one(ctx: JobCtx, n: int, empty_sub: int) -> int:
    """One box: take an empty box out, then, until it is full or n has no loose stacks left, carry the next ones
    out of sub-warehouse n and put them into the box (placed and opened beside us, as many trips as the free
    inventory slots need), and the box back into n where they came from. Returns how many stacks went in (0:
    nothing left to pack, or no empty box; -1: the index was stale, refreshed)."""
    if not any(not is_shulker(r["item"]) for r in _rows(n)):
        return 0
    box = next((r for r in _rows(empty_sub) if is_shulker(r["item"]) and not r["contents"]), None)
    if box is None:
        ctx.log(f"no empty shulker box left in warehouse #{empty_sub}")
        return 0
    if _inventory(ctx)["empty_main_slots"] < 3:
        raise SkillError("INVENTORY_FULL", "no inventory room to carry loose stacks to a box", blocked=True)
    box_slot = _take_shulker_out(ctx, empty_sub, box["slot"])
    if box_slot is None:
        return -1
    in_box, left = 0, []                        # stacks put in so far (merged ones count too: an upper bound)
    while in_box < 27:
        ctx.checkpoint()
        loose = sorted((r for r in _rows(n) if not is_shulker(r["item"])), key=lambda r: (r["item"], r["slot"]))
        k = min(27 - in_box, len(loose), _inventory(ctx)["empty_main_slots"] - 1)
        if k < 1:
            break
        v = open_sub(ctx, n)
        cs = v["container_slots"]
        carried = []                            # (id, count) of the stacks taken
        try:
            rows = {it["slot"]: it for it in v.get("items", []) if not it.get("player_inv")}
            for r in loose[:k]:
                it = rows.get(r["slot"])
                if it is None or is_shulker(it["id"]) or it["id"] != r["item"]:
                    ctx.log(f"warehouse #{n} slot {r['slot']}: expected {r['item']}, found "
                            f"{it and it['id']}; skipped")
                    continue                    # moved since the index was taken: _close records the page
                _, empty = _player_slots(_view(ctx))
                if len(empty) < 2:              # one stays free for the box when it is broken
                    break
                _move(ctx, r["slot"], empty[0])
                carried.append(_stack_key(it))
        finally:
            _close(ctx)
        if not carried:
            break

        def fill(sv, carried=carried):
            want = list(carried)
            used, _ = _player_slots(sv)
            for slot, it in sorted(used.items()):
                if _stack_key(it) in want and not is_shulker(it["id"]):
                    want.remove(_stack_key(it))
                    ctx.call("container_click", slot=slot, mode="QUICK_MOVE")
                    ctx.sleep(0.15)
                    _remember_shulker_view(ctx, _view(ctx))
            return want

        left, box_slot = _with_open_shulker(ctx, box_slot, fill, source={"sub": n, "slot": None})
        in_box += len(carried) - len(left)
        if left:
            break                               # the box is full
    home = (n if n != empty_sub else _dest_sub(empty_sub) or n) if in_box else empty_sub
    for b, err in _return_many(ctx, home, [(None, box_slot, box)]):
        if err:
            raise SkillError("WAREHOUSE_FULL", f"could not put the packed box back into warehouse #{n}: {err}",
                             blocked=True)
    if left:
        # what did not fit goes back where it was, loose (whole stacks of exactly that size only)
        ctx.log(f"{len(left)} stacks did not fit into the box: {left[:3]}; back into #{n}")
        for item, count, *_ in left:
            _deposit_loose(ctx, item, count)
    if in_box:
        ctx.log(f"warehouse #{n}: packed {in_box} loose stacks into a box")
    return in_box


def pack_loose(ctx: JobCtx, subs=None) -> dict:
    """Tidy the warehouse: loose stacks go into empty shulker boxes from the empty-box sub-warehouse, each
    filled box back into the sub-warehouse its stacks came from (27 stacks give 26 slots back). The empty-box
    sub-warehouse's own loose stacks and filled boxes go to the sub-warehouse with the most room (it holds empty
    boxes only). Carried boxes are parked in that sub-warehouse with the most room meanwhile to have room for the
    stacks (never the empty-box one: a crash would leave them there), and taken out again at the end."""
    recover_pending_shulker(ctx)
    empty_sub = _empty_sub()
    if not empty_sub:
        raise SkillError("NO_EMPTY_BOX_SUB", "no empty-box sub-warehouse is configured (settings.empty_box_sub)")
    scan_warehouse(ctx)
    if (park := _dest_sub(empty_sub)) is not None:
        _park_boxes(ctx, park)
    packed = {}
    # the empty-box sub-warehouse's own loose stacks last, into boxes that go elsewhere
    order = [n for n in (subs or sorted(ENV[1].warehouse_subs())) if n != empty_sub]
    if not subs:
        order.append(empty_sub)
    try:
        for n in order:
            for _ in range(40):
                ctx.checkpoint()
                got = _pack_one(ctx, n, empty_sub)
                if got == 0:
                    break
                if got > 0:
                    packed[n] = packed.get(n, 0) + got
    finally:
        _unpark_boxes(ctx)
    if not subs:
        _tidy_empty_sub(ctx, empty_sub)
    used = {n: len(_rows(n)) for n in sorted(ENV[1].warehouse_subs())}
    ctx.log(f"warehouse packed: {packed} stacks per sub-warehouse; slots used now {used}")
    return {"packed": packed, "used_slots": used}
