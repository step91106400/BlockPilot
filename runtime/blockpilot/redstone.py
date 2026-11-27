"""What a block change can set off in a machine that is being built.

Observers make placement order matter: one fires when the block it watches changes, and its pulse can change
other blocks that further observers watch. The printer's safe placement waits for an observer's watched block to
reach its schematic state, but that state often appears only once a later layer is built (a note block or rail
powered from dust above), so some observers would wait forever. Whether placing one anyway is harmless depends on
everything its pulse can reach, so the reach is followed through the machine's final layout (from the schematic,
the worst case): solid blocks powering their neighbours, dust spreading, repeater and comparator outputs, and
observers watching any block whose state changes on the way.

While a machine is built its containers are empty and its rails carry no carts, so droppers, dispensers,
crafters, note blocks, rails and hoppers can take a pulse without effect. Pistons move blocks, TNT explodes and a
copper bulb keeps its toggled state: those count as harm (a piston only if it moves a block: one in front of it,
or for a sticky piston one it pulls back from beyond an empty front), and so does a loop (it would start a clock).
"""

DIRS = {"north": (0, 0, -1), "south": (0, 0, 1), "east": (1, 0, 0), "west": (-1, 0, 0), "up": (0, 1, 0),
        "down": (0, -1, 0)}
HARMFUL = ("piston", "tnt", "copper_bulb")
# Blocks that change state when powered (so an observer watching them fires) or pass power on.
COMPONENTS = ("piston", "tnt", "copper_bulb", "dropper", "dispenser", "crafter", "note_block", "rail", "hopper",
              "lamp", "door", "trapdoor", "fence_gate", "bell", "redstone_wire", "repeater", "comparator")
# Not conductors: power does not pass through these to their neighbours.
NON_CONDUCTORS = ("air", "glass", "slime_block", "honey_block", "slab", "stairs", "leaves", "ice", "glowstone",
                  "sea_lantern", "observer", "piston", "hopper", "redstone_block", "target", "water", "lava")
MAX_EVENTS = 400
# Direct supply from a redstone block is modelled below. Other power sources beside a harmful component need
# rules this observer-oriented model does not implement; an unexamined supply must not count as safe.
OTHER_POWER = ("redstone_torch", "redstone_wall_torch", "redstone_wire", "repeater", "comparator", "lever",
               "button", "pressure_plate", "daylight_detector", "sculk_sensor", "lightning_rod", "target")
# What a piston head meets: nothing to move (it extends into the space)...
EMPTY = ("air", "cave_air", "void_air", "water", "lava", "bubble_column", "piston_head", "moving_piston")
# ...or something that does not move (obsidian and the like, and blocks holding items).
IMMOVABLE = ("obsidian", "bedrock", "reinforced_deepslate", "end_portal_frame", "respawn_anchor", "chest", "barrel",
             "furnace", "smoker", "hopper", "dropper", "dispenser", "crafter", "beacon", "brewing_stand",
             "enchanting_table", "spawner", "jukebox", "lectern", "barrier", "command_block", "structure_block")


def _empty(state) -> bool:
    return _name(state) in EMPTY


def _moves(state) -> bool:
    """A piston would push (or break) this block."""
    n = _name(state)
    if n in EMPTY or any(k in n for k in IMMOVABLE):
        return False
    return not (n in ("piston", "sticky_piston") and _prop(state, "extended") == "true")


def _name(state: str | None) -> str:
    return (state or "air").split("[", 1)[0].removeprefix("minecraft:")


def _prop(state: str | None, key: str) -> str | None:
    for kv in (state or "").partition("[")[2].rstrip("]").split(","):
        k, _, v = kv.partition("=")
        if k == key:
            return v
    return None


def _add(p, d):
    return p[0] + d[0], p[1] + d[1], p[2] + d[2]


def _sub(p, d):
    return p[0] - d[0], p[1] - d[1], p[2] - d[2]


def _is(state, kinds) -> bool:
    n = _name(state)
    if n in ("piston_head", "moving_piston"):   # parts of a piston, not the piston that reacts
        return False
    return any(k in n for k in kinds)


class Layout:
    """Schematic states by world position, fetched from Litematica in boxes and cached."""
    BOX = 16

    def __init__(self, call):
        self._call, self._boxes = call, {}

    def __call__(self, p) -> str:
        key = tuple(c // self.BOX for c in p)
        if key not in self._boxes:
            x1, y1, z1 = (k * self.BOX for k in key)
            n = self.BOX - 1
            r = self._call("lit_expected", x1=x1, y1=y1, z1=z1, x2=x1 + n, y2=y1 + n, z2=z1 + n)
            self._boxes[key] = (r["palette"], r["data"], (x1, y1, z1))
        pal, data, (x1, y1, z1) = self._boxes[key]
        x, y, z = p
        return pal[data[((y - y1) * self.BOX + (z - z1)) * self.BOX + (x - x1)]]


class WorldView(Layout):
    """The world as it is now (Minecraft's blocks, cached), with some positions overridden: what a placement
    right now sets off depends on what stands now, not on the finished machine (an observer firing into a spot
    that is still air sets off nothing)."""

    def __init__(self, call, overrides: dict | None = None):
        super().__init__(lambda method, **box: call("blocks", **box))
        self._over = dict(overrides or {})

    def __call__(self, p) -> str:
        return self._over[p] if p in self._over else super().__call__(p)


def _observers_watching(want, p):
    """Observers (in the layout) whose face looks at p."""
    for f, d in DIRS.items():
        q = _sub(p, d)
        s = want(q)
        if _name(s) == "observer" and _prop(s, "facing") == f:
            yield q, f


def _direct_updates(want, changed, before):
    """Known redstone-block supply on placement/neighbour updates, plus explicit unsupported local cases.

    Redstone blocks weakly power neighbouring mechanisms/dust; they do not make an adjacent ordinary solid
    block conduct. This is deliberately not a general circuit or tick-order simulator.
    """
    events, unknown = [], []
    for pos in changed:
        state = want(pos)
        neighbours = [_add(pos, d) for d in DIRS.values()]
        if state.startswith("?"):
            unknown.append(("unloaded block", pos))
        if _name(state) == "redstone_block":
            events.extend(("power", (p, pos, False), False) for p in neighbours)
            unknown.extend(("unloaded neighbour", p) for p in neighbours if want(p).startswith("?"))
        if _name(before.get(pos)) == "redstone_block" and _name(state) != "redstone_block" \
                and any(_is(want(p), COMPONENTS) for p in neighbours):
            unknown.append(("removing an existing power source", pos))
        # A newly placed piston/TNT can start immediately next to an existing source. An adjacent changed
        # block can also cause a mechanism to re-evaluate its input; no observer is required in either case.
        for p in [pos, *neighbours]:
            if not _is(want(p), COMPONENTS):
                continue
            for d in DIRS.values():
                source = _add(p, d)
                supply = want(source)
                if _name(supply) == "redstone_block":
                    events.append(("power", (p, source, False), False))
                elif _is(want(p), HARMFUL) and (supply.startswith("?") or
                                                (_is(supply, OTHER_POWER) and _live(supply, source in changed))):
                    unknown.append(("unmodelled power beside a harmful component", p))
    return events, list(dict.fromkeys(unknown))


def _live(state: str, placed: bool) -> bool:
    """Determine whether a source supplies power, accounting for the initial state of newly placed dust,
    repeaters and comparators."""
    n = _name(state)
    if "torch" in n:
        return placed or _prop(state, "lit") != "false"
    if placed and any(k in n for k in ("redstone_wire", "repeater", "comparator")):
        return False
    for key in ("powered", "power", "lit"):
        if (v := _prop(state, key)) is not None:
            return v not in ("false", "0")
    return True


def simulate(want, changed=(), pulses=(), present=None, before=None) -> dict:
    """Follow what the given block changes and observer pulses set off.

    want(p) -> schematic state at p. changed: positions whose block changes now. pulses: (observer pos, facing)
    of observers that fire. present(p) -> True if an observer at p already stands (only those fire on a change
    that happens now; None = assume all do, the worst case). Returns {"harm": [(what, pos)], "loop": bool,
    "reached": [(what, pos)], "unknown": [(reason, pos)]}. before optionally supplies the replaced states;
    power removal is not silently treated as a harmless placement of air."""
    changed = [tuple(p) for p in changed]
    harm, reached, seen = [], [], set()
    queue = [("changed", p, True) for p in changed] + [("pulse", (q, f), False) for q, f in pulses]
    direct, unknown = _direct_updates(want, changed, before or {})
    queue.extend(direct)
    loop = False
    while queue and len(seen) < MAX_EVENTS:
        kind, arg, now = queue.pop(0)
        if (kind, arg) in seen:
            if kind == "pulse":
                loop = True       # an observer fires a second time from the same chain: a clock
            continue
        seen.add((kind, arg))
        if kind == "changed":
            for q, f in _observers_watching(want, arg):
                if now and present is not None and not present(q):
                    continue
                queue.append(("pulse", (q, f), False))
        elif kind == "pulse":
            q, f = arg
            queue.append(("power", (_sub(q, DIRS[f]), q, True), False))   # out of its back, strong power
            queue.append(("changed", q, False))     # firing flips its own state: observers watching it fire
        elif kind == "power":
            p, source, strong = arg
            s = want(p)
            if _is(s, COMPONENTS):
                # The front of a piston is the one side from which it does not accept direct power.
                facing = _prop(s, "facing")
                if _name(s) not in ("piston", "sticky_piston") or facing not in DIRS \
                        or source != _add(p, DIRS[facing]):
                    queue.append(("activate", p, False))
            elif strong and not _is(s, NON_CONDUCTORS):
                for d in DIRS.values():             # a strongly powered block powers what touches it
                    n = _add(p, d)
                    if n != source and _is(want(n), COMPONENTS):
                        queue.append(("activate", n, False))
        elif kind == "activate":
            s = want(arg)
            what = _name(s)
            reached.append((what, arg))
            if what in ("piston", "sticky_piston"):
                d = DIRS[_prop(s, "facing") or "up"]
                front, beyond = _add(arg, d), _add(_add(arg, d), d)
                # pushes what is in front; a sticky one pulling back also takes what the head reached
                if _moves(want(front)) or (what == "sticky_piston" and _empty(want(front)) and _moves(want(beyond))):
                    harm.append((what, arg))
                queue.append(("changed", front, False))   # the head appears there: observers watching it fire
            elif _is(s, HARMFUL):
                harm.append((what, arg))
            queue.append(("changed", arg, False))  # its state changes: observers watching it fire
            if what == "redstone_wire":             # dust powers the dust and blocks around it (weakly)
                for d in DIRS.values():
                    for dy in (0, 1, -1):
                        n = _add(_add(arg, d), (0, dy, 0))
                        if n != arg:
                            queue.append(("power", (n, arg, False), False))
            elif what in ("repeater", "comparator"):
                out = _sub(arg, DIRS[_prop(s, "facing") or "north"])   # facing points at the input side
                queue.append(("power", (out, arg, True), False))
    return {"harm": harm, "loop": loop or len(seen) >= MAX_EVENTS, "reached": reached, "unknown": unknown}


def placing_is_safe(want, pos, present=None, now=None, future_pulse: bool = True) -> tuple[bool, dict]:
    """Can this block be placed now? Placing it is a change at pos: already-standing observers watching it fire
    (placing an observer does not make that observer fire). now: the world as it stands (a WorldView with the
    block placed); that chain runs through it. future_pulse: an observer also fires later if its watched block
    still changes (mid-build); that chain runs through the finished layout (want)."""
    r = simulate(now or want, changed=[pos], present=None if now else present)
    s = want(pos)
    if future_pulse and _name(s) == "observer":
        later = simulate(want, pulses=[(pos, _prop(s, "facing"))])
        r = {"harm": r["harm"] + later["harm"], "loop": r["loop"] or later["loop"],
             "reached": r["reached"] + later["reached"], "unknown": r["unknown"] + later["unknown"]}
    return not r["harm"] and not r["loop"] and not r["unknown"], r
