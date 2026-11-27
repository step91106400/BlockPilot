"""Flight path planning: A* over the block grid on a voxel snapshot, then the path pulled straight.

A node is the block cell the feet are in, the body (0.6 wide, 1.8 tall) centred in it with the feet a little above
the cell's floor. Moves go to the 26 neighbours, never cutting a corner. Costs are in ticks of flight time, made
dearer near blocks, in water and inside the build's box. The cell path is then pulled straight where everything
the body sweeps on the way is free, giving a few waypoints for the bridge's `path` task. Nothing here changes
the world: if there is no way through, there is no path (the caller falls back to going over the top).
See docs/pathing-engine-study.md.
"""
import base64
import heapq
import math
import time
import zlib

import numpy as np

HALF = 0.3 + 0.05           # body half width with a little room: arrival and strafing are not exact
FEET = 0.1                  # feet this far above the node cell's floor
HEIGHT = 1.8
PULL_HALF = 0.3 + 0.15      # pulled-straight segments keep more room: strafing wobbles a little off the line
STEP = 0.1                  # sampling along a segment (under the room left on each side)
TICKS_H = 20 / 5.5          # ticks per block across (strafing flight)
TICKS_V = 20 / 4.0          # ticks per block up or down
NEAR_BLOCK = 0.6            # cost factor added next to a cell the body cannot be in: keep off walls
WATER = 1.5                 # added in water (slow, and the printer's water stages work there)
INSIDE = 2.0                # added inside the build's box: over or round it when that is not much longer
WEIGHT = 1.2                # heuristic weight: a little longer paths, far fewer nodes expanded
MAX_EXPANDED = 120_000
MAX_SECONDS = 4.0
MARGIN_H = 8                # snapshot around start and goal
MARGIN_DOWN, MARGIN_UP = 3, 6
MAX_VOLUME = 900_000
GOAL_HALF = 0.3 + 0.1        # a goal leaves at least this much room round the body (arrival_tol fits the flight to it)
DANGER_ROOM = 0.3           # fire and lava are kept this far from the body (an arrival is 0.25 off)

KINDS = ("air", "water", "solid", "danger", "avoid", "unloaded")


def region(a, b, top=None, *more):
    """Snapshot box for a flight from a to b (feet positions; `more`: other goals), up to `top` (e.g. the build's
    top) and some room above. None when it would be too large to plan in (a long trip: the caller does it the old
    way)."""
    pts = (a, b) + more
    hi = max(max(p[1] for p in pts), top if top is not None else -1e9)
    box = dict(x1=math.floor(min(p[0] for p in pts)) - MARGIN_H, x2=math.floor(max(p[0] for p in pts)) + MARGIN_H,
               y1=math.floor(min(p[1] for p in pts)) - MARGIN_DOWN, y2=math.floor(hi) + MARGIN_UP,
               z1=math.floor(min(p[2] for p in pts)) - MARGIN_H, z2=math.floor(max(p[2] for p in pts)) + MARGIN_H)
    vol = (box["x2"] - box["x1"] + 1) * (box["y2"] - box["y1"] + 1) * (box["z2"] - box["z1"] + 1)
    return box if vol <= MAX_VOLUME else None


class Voxels:
    """A `voxels` reply: per cell a palette index; per palette entry its kind and collision boxes."""

    def __init__(self, reply: dict):
        self.min = tuple(reply["min"])
        self.max = tuple(reply["max"])
        self.nx, self.ny, self.nz = (self.max[i] - self.min[i] + 1 for i in range(3))
        raw = zlib.decompress(base64.b64decode(reply["data"]))
        self.cells = np.frombuffer(raw, dtype=np.uint8).reshape(self.ny, self.nz, self.nx)
        self.palette = reply["palette"]
        self.kind = [KINDS.index(e["k"]) for e in self.palette]
        self.boxes = [[tuple(b) for b in e.get("b", ())] for e in self.palette]
        self._free = None

    def entry(self, x, y, z):
        """Palette index at a world cell; outside the snapshot counts as unloaded (never entered)."""
        i, j, k = x - self.min[0], y - self.min[1], z - self.min[2]
        if 0 <= i < self.nx and 0 <= j < self.ny and 0 <= k < self.nz:
            return int(self.cells[j, k, i])
        return None

    # ------------------------------------------------------------- arbitrary positions

    def body_free(self, x, y0, z, y1=None, half=HALF, room=None, skip=()):
        """A body at feet (x, y0, z) is in nothing solid and touches nothing to keep out of, and stays DANGER_ROOM
        clear of fire and lava. With y1, the body anywhere from feet y0 to feet y1 (a vertical sweep). `skip`:
        cells not counted (those the body is wedged in already, moving out of them)."""
        y1 = y0 if y1 is None else y1
        lo = (x - half, min(y0, y1), z - half)
        hi = (x + half, max(y0, y1) + HEIGHT, z + half)
        r = DANGER_ROOM if room is None else room
        ignore = r < 0                  # leaving where the body is (it may be in the fire): danger ignored
        r = max(r, 0.0)
        for cy in range(math.floor(lo[1]) - 1, math.floor(hi[1] - 1e-9) + 1):     # -1: a fence reaches up 1.5
            for cz in range(math.floor(lo[2] - r), math.floor(hi[2] + r - 1e-9) + 1):
                for cx in range(math.floor(lo[0] - r), math.floor(hi[0] + r - 1e-9) + 1):
                    if (cx, cy, cz) in skip:
                        continue
                    e = self.entry(cx, cy, cz)
                    near = not (lo[0] <= cx + 1 and cx <= hi[0] and lo[2] <= cz + 1 and cz <= hi[2])
                    if e is None:
                        if near:
                            continue
                        return False
                    k = self.kind[e]
                    if near:                    # only in the room kept round the body: danger only
                        if k == 3 and cy >= math.floor(lo[1]) and cx < hi[0] + r and cx + 1 > lo[0] - r \
                                and cz < hi[2] + r and cz + 1 > lo[2] - r:
                            return False
                        continue
                    if k == 2:
                        for b in self.boxes[e]:
                            if (cx + b[0] < hi[0] and cx + b[3] > lo[0] and cy + b[1] < hi[1] and cy + b[4] > lo[1]
                                    and cz + b[2] < hi[2] and cz + b[5] > lo[2]):
                                return False
                    elif k >= 3 and cy >= math.floor(lo[1]) and not (ignore and k == 3):
                        return False
        return True

    def danger_near(self, x, y, z, room=None) -> bool:
        """Fire or lava within `room` of a body at feet (x, y, z)."""
        r = DANGER_ROOM if room is None else room
        for cy in range(math.floor(y), math.floor(y + HEIGHT - 1e-9) + 1):
            for cz in range(math.floor(z - 0.3 - r), math.floor(z + 0.3 + r - 1e-9) + 1):
                for cx in range(math.floor(x - 0.3 - r), math.floor(x + 0.3 + r - 1e-9) + 1):
                    e = self.entry(cx, cy, cz)
                    if e is not None and self.kind[e] == 3:
                        return True
        return False

    def segment_danger(self, a, b) -> bool:
        """Flying straight from feet a to feet b passes within DANGER_ROOM of fire or lava (solid blocks aside)."""
        n = max(1, math.ceil(math.dist((a[0], a[2]), (b[0], b[2])) / STEP))
        lo, hi = min(a[1], b[1]), max(a[1], b[1])
        ys = [lo + (hi - lo) * k / max(1, math.ceil((hi - lo) / 0.5)) for k in range(math.ceil((hi - lo) / 0.5) + 1)]
        for i in range(n + 1):
            t = i / n
            x, z = a[0] + (b[0] - a[0]) * t, a[2] + (b[2] - a[2]) * t
            if any(self.danger_near(x, y, z) for y in ys):
                return True
        return False

    def touching(self, x, y, z, half=0.3) -> set:
        """Cells whose solid boxes a body at feet (x, y, z) overlaps (wedged in after an inexact arrival)."""
        out = set()
        lo, hi = (x - half, y, z - half), (x + half, y + HEIGHT, z + half)
        for cy in range(math.floor(lo[1]) - 1, math.floor(hi[1] - 1e-9) + 1):
            for cz in range(math.floor(lo[2]), math.floor(hi[2] - 1e-9) + 1):
                for cx in range(math.floor(lo[0]), math.floor(hi[0] - 1e-9) + 1):
                    e = self.entry(cx, cy, cz)
                    if e is not None and self.kind[e] == 2 and any(
                            cx + b[0] < hi[0] and cx + b[3] > lo[0] and cy + b[1] < hi[1] and cy + b[4] > lo[1]
                            and cz + b[2] < hi[2] and cz + b[5] > lo[2] for b in self.boxes[e]):
                        out.add((cx, cy, cz))
        return out

    def segment_free(self, a, b, half=PULL_HALF, room=None, skip=()):
        """The body can fly from feet a to feet b. The bridge moves across and up/down at their own speeds, so
        the body can be anywhere between the two heights along the way: each sample is checked over that range."""
        n = max(1, math.ceil(math.dist((a[0], a[2]), (b[0], b[2])) / STEP))
        for i in range(n + 1):
            t = i / n
            x, z = a[0] + (b[0] - a[0]) * t, a[2] + (b[2] - a[2]) * t
            if not self.body_free(x, a[1], z, b[1], half, room, skip):
                return False
        return True

    # ------------------------------------------------------------- the node grid

    def free_nodes(self):
        """Boolean array (y, z, x): a body centred in the cell with feet FEET above its floor fits. The border is
        never free, so neighbours of free nodes are always inside."""
        if self._free is not None:
            return self._free
        n = len(self.palette)
        # for each palette entry and each of the cells below / at / above the feet cell: does it stop the body?
        stops = np.zeros((3, n), dtype=bool)
        lo = (0.5 - HALF, FEET, 0.5 - HALF)
        hi = (0.5 + HALF, FEET + HEIGHT, 0.5 + HALF)
        for e in range(n):
            for d in (-1, 0, 1):
                k = self.kind[e]
                if k == 5:
                    stops[d + 1, e] = True
                elif k >= 3:
                    stops[d + 1, e] = d >= 0
                elif k == 2:
                    stops[d + 1, e] = any(b[0] < hi[0] and b[3] > lo[0] and d + b[1] < hi[1] and d + b[4] > lo[1]
                                          and b[2] < hi[2] and b[5] > lo[2] for b in self.boxes[e])
        c = self.cells
        free = np.zeros_like(c, dtype=bool)
        free[1:-1] = ~(stops[0][c[:-2]] | stops[1][c[1:-1]] | stops[2][c[2:]])
        free[[0, -1], :, :] = False
        free[:, [0, -1], :] = False
        free[:, :, [0, -1]] = False
        self.free_raw = free
        # a node beside fire or lava (at the feet or the head) leaves the body 0.15 off it: not a
        # node to pass through or end at. The start may be one.
        danger = np.array([k == 3 for k in self.kind])[c]
        near = np.zeros_like(danger)
        for dy in (0, 1):
            for dz in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    near |= _shift(danger, (dy, dz, dx))
        self._free = free & ~near
        return self._free

    def node_point(self, x, y, z):
        return (x + 0.5, y + FEET, z + 0.5)

    def node_of(self, p):
        return (math.floor(p[0]), math.floor(p[1] - FEET + 1e-6), math.floor(p[2]))


# 26 moves; for each, the moves of its parts that must also be free (no corner cutting)
MOVES = [(dx, dy, dz) for dy in (-1, 0, 1) for dz in (-1, 0, 1) for dx in (-1, 0, 1) if (dx, dy, dz) != (0, 0, 0)]
PARTS = [[(px, py, pz) for py in {0, m[1]} for pz in {0, m[2]} for px in {0, m[0]}
          if (px, py, pz) not in ((0, 0, 0), m)] for m in MOVES]
COSTS = [math.hypot(dx, dz) * TICKS_H + abs(dy) * TICKS_V for dx, dy, dz in MOVES]


def _shift(a, d):
    """b[i] = a[i + d] (False past the edge)."""
    out = np.zeros_like(a)
    src = tuple(slice(max(0, k), a.shape[i] + min(0, k)) for i, k in enumerate(d))
    dst = tuple(slice(max(0, -k), a.shape[i] + min(0, -k)) for i, k in enumerate(d))
    out[dst] = a[src]
    return out


def plan(vox: Voxels, start, goal, inside=None, log=None):
    """Waypoints (feet positions, ending at goal) from start to goal, or None when there is no way within the
    snapshot or the search runs too long. `inside`: the build's box ((x1, y1, z1), (x2, y2, z2)), dearer to cross."""
    r = plan_any(vox, start, [goal], inside=inside, log=log)
    return None if r is None else r[1]


def arrival_tol(vox: Voxels, goal, tol: float) -> float:
    """How exact the arrival at goal must be: tol where the body has that much room round it, else the room
    there."""
    for t in (tol, 0.15, 0.1):
        if t <= tol and vox.body_free(*goal, half=0.3 + t):
            return t
    return 0.1


def _straight(a, b) -> float:
    """Ticks to fly from a to b in a straight line."""
    return math.dist((a[0], a[2]), (b[0], b[2])) * TICKS_H + abs(a[1] - b[1]) * TICKS_V


def plan_any(vox: Voxels, start, goals, inside=None, log=None, extra=None):
    """The quickest way to any of the goals (feet positions, each a spot that does the job: phase 2 of the study,
    the search picks the spot instead of the caller picking one and finding out on arrival). `extra`: added cost in
    ticks per goal (a spot less good than another). Returns (index of the goal reached, waypoints) or None."""
    t0 = time.monotonic()
    start = tuple(start)
    goals = [tuple(g) for g in goals]
    extra = list(extra) if extra is not None else [0.0] * len(goals)
    # straight there, when no other goal could be quicker even in a straight line (a lower bound on any path)
    bound = sorted(range(len(goals)), key=lambda k: _straight(start, goals[k]) + extra[k])
    for n, k in enumerate(bound[:3]):
        cost = _straight(start, goals[k]) + extra[k]
        if any(_straight(start, goals[j]) + extra[j] < cost for j in bound[:n]):
            break
        if vox.segment_free(start, goals[k]):
            return k, [goals[k]]
    free = vox.free_nodes()
    raw = vox.free_raw          # without the room kept from fire: moves may start there (getting away from it)
    ny, nz, nx = free.shape
    # moves allowed from each node, as a bit mask over MOVES
    mask = np.zeros(free.shape, dtype=np.uint32)
    shifted = {}
    sh = lambda m: shifted.setdefault(m, _shift(free, (m[1], m[2], m[0])))
    for k, m in enumerate(MOVES):
        ok = raw & sh(m)
        for p in PARTS[k]:
            ok &= sh(p)
        mask |= ok.astype(np.uint32) << np.uint32(k)
    blocked = ~free
    near = np.zeros(free.shape, dtype=bool)
    for m in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
        near |= _shift(blocked, (m[1], m[2], m[0]))
    factor = 1.0 + NEAR_BLOCK * near
    water = np.array([k == 1 for k in vox.kind])[vox.cells]
    factor += WATER * water
    if inside is not None:
        (ax, ay, az), (bx, by, bz) = inside
        sl = tuple(slice(max(0, lo - o), max(0, hi - o + 1)) for lo, hi, o in
                   ((ay, by, vox.min[1]), (az, bz, vox.min[2]), (ax, bx, vox.min[0])))
        factor[sl] += INSIDE
    mask_l = mask.ravel().tolist()
    factor_l = factor.ravel().tolist()
    offs = [(m[1] * nz + m[2]) * nx + m[0] for m in MOVES]

    def flat(c):
        return ((c[1] - vox.min[1]) * nz + (c[2] - vox.min[2])) * nx + (c[0] - vox.min[0])

    def cell(i):
        y, r = divmod(i, nz * nx)
        z, x = divmod(r, nx)
        return (x + vox.min[0], y + vox.min[1], z + vox.min[2])

    def leg_cost(a, b):
        return math.dist((a[0], a[2]), (b[0], b[2])) * TICKS_H + abs(a[1] - b[1]) * TICKS_V

    def ends(p, half, start=False):
        """Free nodes next to a point that the body can fly to straight from it. From the start, also one beside
        fire or in it (getting away from it), the first leg ignoring fire."""
        c = vox.node_of(p)
        grid = raw if start else free
        wedged = vox.touching(*p) if start else ()
        out = []
        for dy in (0, -1, 1):
            for dz in (0, -1, 1):
                for dx in (0, -1, 1):
                    n = (c[0] + dx, c[1] + dy, c[2] + dz)
                    if vox.entry(*n) is None or not grid[n[1] - vox.min[1], n[2] - vox.min[2], n[0] - vox.min[0]]:
                        continue
                    if vox.segment_free(p, vox.node_point(*n), half, -1.0 if start else None, wedged if start else ()):
                        out.append(n)
        return out

    # the body is at the start already and the goal is a spot picked to stand in (both may touch a block):
    # no extra room for the first and last moves
    starts = ends(start, 0.3, start=True)
    goal_cost, goal_of = {}, {}         # end node -> cost of the last leg (+ the goal's extra), goal index
    for k, gp in enumerate(goals):
        if not vox.body_free(*gp, half=GOAL_HALF):
            continue                    # an arrival a little off would wedge the body in what is beside it
        for n in ends(gp, 0.3):
            c = leg_cost(vox.node_point(*n), gp) + extra[k]
            if c < goal_cost.get(flat(n), math.inf):
                goal_cost[flat(n)], goal_of[flat(n)] = c, k
    if not starts or not goal_cost:
        if log:
            log(f"path planner: no free cell next to the {'start' if not starts else 'goal'}"
                + (f" ({len(goals)} spots)" if len(goals) > 1 else ""))
        return None
    # towards the goals' bounding box: one goal is a point, several cost no more per node than one
    used = sorted(set(goal_of.values()))
    gx1, gx2 = min(goals[k][0] for k in used), max(goals[k][0] for k in used)
    gy1, gy2 = min(goals[k][1] for k in used), max(goals[k][1] for k in used)
    gz1, gz2 = min(goals[k][2] for k in used), max(goals[k][2] for k in used)

    def h(i):
        y, r = divmod(i, nz * nx)
        z, x = divmod(r, nx)
        px, py, pz = x + vox.min[0] + 0.5, y + vox.min[1] + FEET, z + vox.min[2] + 0.5
        dx = gx1 - px if px < gx1 else px - gx2 if px > gx2 else 0.0
        dz = gz1 - pz if pz < gz1 else pz - gz2 if pz > gz2 else 0.0
        dy = gy1 - py if py < gy1 else py - gy2 if py > gy2 else 0.0
        return WEIGHT * (math.hypot(dx, dz) * TICKS_H + dy * TICKS_V)

    g, came, heap = {}, {}, []
    for n in starts:
        i = flat(n)
        g[i] = leg_cost(start, vox.node_point(*n))
        came[i] = -1
        heapq.heappush(heap, (g[i] + h(i), i))
    expanded, found = 0, None
    closed = set()
    while heap:
        f, i = heapq.heappop(heap)
        if i < 0:                       # a goal's last leg, queued at its full cost: the cheapest goal comes first
            found = -1 - i
            break
        if i in closed:
            continue
        closed.add(i)
        if i in goal_cost:
            heapq.heappush(heap, (g[i] + goal_cost[i], -1 - i))
        expanded += 1
        if expanded > MAX_EXPANDED or (expanded & 1023 == 0 and time.monotonic() - t0 > MAX_SECONDS):
            if log:
                log(f"path planner: gave up after {expanded} cells, {time.monotonic() - t0:.1f} s")
            return None
        m, gi = mask_l[i], g[i]
        while m:
            low = m & -m
            k = low.bit_length() - 1
            m ^= low
            j = i + offs[k]
            nj = gi + COSTS[k] * factor_l[j]
            if nj < g.get(j, math.inf):
                g[j] = nj
                came[j] = i
                heapq.heappush(heap, (nj + h(j), j))
    if found is None:
        if log:
            log(f"path planner: no way through ({expanded} cells searched)")
        return None
    cells = []
    i = found
    while i != -1:
        cells.append(cell(i))
        i = came[i]
    k = goal_of[found]
    pts = [start] + [vox.node_point(*c) for c in reversed(cells)] + [goals[k]]
    out = pull(vox, pts)
    if log:
        log(f"path planner: {len(cells)} cells -> {len(out)} waypoints, {expanded} searched, "
            f"{(time.monotonic() - t0) * 1000:.0f} ms" + (f", spot {k + 1} of {len(goals)}" if len(goals) > 1 else ""))
    return k, out


def pull(vox: Voxels, pts):
    """Drop waypoints the body can fly past in a straight line: from each kept point, go as far along as the
    segment stays free. Returns the points after the start."""
    out, i = [], 0
    while i < len(pts) - 1:
        j = i + 1
        while j + 1 < len(pts) and vox.segment_free(pts[i], pts[j + 1]):
            j += 1
        out.append(pts[j])
        i = j
    return out


def pickup_spots(vox: Voxels, item, here=None):
    """Feet positions the body fits in from which a dropped item is picked up (the player's box grown by 1
    across and 0.5 up and down touches it), the nearest to the item first (to here on a tie). Empty: the
    item lies where no body fits next to it. Every spot keeps room for an arrival 0.25 off: the reach is
    1.3 across (half the body and 1), so at most 0.9 off the item, and the feet from 1.6 below it to its
    height."""
    ix, iy, iz = item
    out = []
    for feet in (iy - 1.0, iy - 0.5, iy, iy - 1.6):
        for dx in (0, 0.5, -0.5, 0.9, -0.9):
            for dz in (0, 0.5, -0.5, 0.9, -0.9):
                p = (ix + dx, feet, iz + dz)
                if vox.body_free(*p, half=0.3):
                    out.append(p)
    key = lambda p: (math.dist(p, item), math.dist(p, here) if here else 0)
    return sorted(out, key=key)


def length(start, pts):
    return sum(math.dist(a, b) for a, b in zip([start] + pts[:-1], pts))


def turn(a, b, c) -> float:
    """Degrees the heading turns at b on the way a -> b -> c."""
    u = [b[k] - a[k] for k in range(3)]
    v = [c[k] - b[k] for k in range(3)]
    nu, nv = math.hypot(*u), math.hypot(*v)
    if nu < 1e-6 or nv < 1e-6:
        return 0.0
    return math.degrees(math.acos(max(-1.0, min(1.0, sum(p * q for p, q in zip(u, v)) / (nu * nv)))))
