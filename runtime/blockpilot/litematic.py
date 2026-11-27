"""Read expected block and material counts directly from a .litematic file, including parts outside the
client's current view."""
import gzip
import math
import struct

_NO_ITEM = ("air", "cave_air", "void_air", "water", "lava", "fire", "soul_fire", "piston_head", "moving_piston",
            "bubble_column", "nether_portal", "end_portal", "end_gateway")
# Blocks placed with an item of another name.
_ITEM_OF = {"redstone_wire": "redstone", "tripwire": "string", "lava_cauldron": "cauldron",
            "water_cauldron": "cauldron", "powder_snow_cauldron": "cauldron", "cocoa": "cocoa_beans",
            "carrots": "carrot", "potatoes": "potato", "beetroots": "beetroot_seeds", "sweet_berry_bush": "sweet_berries",
            "bamboo_sapling": "bamboo", "tall_seagrass": "seagrass", "big_dripleaf_stem": "big_dripleaf"}


def _read(data: bytes):
    pos = 0

    def take(n):
        nonlocal pos
        pos += n
        return data[pos - n:pos]

    def payload(tag):
        if tag == 1:
            return struct.unpack(">b", take(1))[0]
        if tag == 2:
            return struct.unpack(">h", take(2))[0]
        if tag == 3:
            return struct.unpack(">i", take(4))[0]
        if tag == 4:
            return struct.unpack(">q", take(8))[0]
        if tag == 5:
            return struct.unpack(">f", take(4))[0]
        if tag == 6:
            return struct.unpack(">d", take(8))[0]
        if tag == 7:
            return take(payload(3))
        if tag == 8:
            return take(struct.unpack(">H", take(2))[0]).decode("utf-8", "replace")
        if tag == 9:
            inner, n = take(1)[0], payload(3)
            return [payload(inner) for _ in range(n)]
        if tag == 10:
            out = {}
            while (t := take(1)[0]) != 0:
                key = payload(8)    # before the value: `out[payload(8)] = payload(t)` reads the value first
                out[key] = payload(t)
            return out
        if tag == 11:
            n = payload(3)
            return list(struct.unpack(f">{n}i", take(4 * n)))
        if tag == 12:
            n = payload(3)
            return list(struct.unpack(f">{n}q", take(8 * n)))
        raise ValueError(f"bad NBT tag {tag}")

    tag = take(1)[0]
    payload(8)                      # root name
    return payload(tag)


def _items_per_block(entry: dict) -> tuple[str | None, int]:
    """(item id, count) one block of this palette entry takes to place; (None, 0) for none."""
    name = entry.get("Name", "minecraft:air")
    props = entry.get("Properties") or {}
    path = name.split(":", 1)[-1]
    if path in _NO_ITEM:
        return None, 0
    if props.get("half") == "upper" and ("door" in path or path in ("tall_grass", "large_fern", "sunflower",
                                                                     "lilac", "rose_bush", "peony", "pitcher_plant",
                                                                     "tall_seagrass")):
        return None, 0
    if props.get("part") == "head" and path.endswith("_bed"):
        return None, 0
    if "wall_" in path and any(w in path for w in ("torch", "sign", "banner", "head", "skull", "fan")):
        name = name.replace("wall_", "")
    if path in _ITEM_OF:
        name = "minecraft:" + _ITEM_OF[path]
    if path.startswith("potted_"):
        return "minecraft:flower_pot", 1   # the plant goes in afterwards
    if path.endswith("_slab") and props.get("type") == "double":
        return name, 2
    for prop in ("candles", "pickles", "eggs", "flower_amount", "segment_amount"):
        if prop in props:
            return name, int(props[prop])
    return name, 1


def _load(path: str) -> dict:
    with open(path, "rb") as f:
        return _read(gzip.decompress(f.read()))


def _palette_counts(region: dict) -> list[int]:
    """How many blocks of the region use each palette entry (BlockStates is tightly bit-packed)."""
    palette = region["BlockStatePalette"]
    size = region["Size"]
    volume = abs(size["x"] * size["y"] * size["z"])
    bits = max(2, math.ceil(math.log2(len(palette))))
    mask = (1 << bits) - 1
    longs = [v & 0xFFFFFFFFFFFFFFFF for v in region["BlockStates"]]
    per_entry = [0] * len(palette)
    for i in range(volume):
        bit = i * bits
        word, off = divmod(bit, 64)
        v = longs[word] >> off
        if off + bits > 64:
            v |= longs[word + 1] << (64 - off)
        v &= mask
        if v < len(palette):
            per_entry[v] += 1
    return per_entry


def _states(root: dict):
    """(palette entry, block count) for every used state of every region."""
    for region in (root.get("Regions") or {}).values():
        for entry, n in zip(region["BlockStatePalette"], _palette_counts(region)):
            if n:
                yield entry, n


def block_counts(path: str) -> dict:
    """{block id: count} of every non-air block; water and lava sources also as "minecraft:water#source"...,
    waterlogged blocks as "#waterlogged"."""
    counts = {}
    for entry, n in _states(_load(path)):
        name = entry.get("Name", "minecraft:air")
        if name.split(":", 1)[-1] in ("air", "cave_air", "void_air"):
            continue
        _bump(counts, name, n)
        props = entry.get("Properties") or {}
        if name in ("minecraft:water", "minecraft:lava") and props.get("level", "0") == "0":
            _bump(counts, name + "#source", n)
        if props.get("waterlogged") == "true":
            _bump(counts, "#waterlogged", n)
    return counts


def item_counts(path: str) -> dict:
    """{item id: count} to place every block of every region in the file."""
    counts = {}
    for entry, n in _states(_load(path)):
        item, k = _items_per_block(entry)
        if item:
            counts[item] = counts.get(item, 0) + n * k
    return counts


POWER_SOURCES = ("redstone_block", "redstone_torch", "redstone_wall_torch", "daylight_detector", "target",
                 "lightning_rod", "sculk_sensor", "calibrated_sculk_sensor")


def _bump(d: dict, key, n: int = 1):
    d[key] = d.get(key, 0) + n


def analyze(path: str) -> dict:
    """What building this schematic takes beyond the printer: fluids, waterlogging, fire and portals,
    composter levels, pre-filled containers, entities, and the redstone parts whose placement order matters."""
    root = _load(path)
    meta = root.get("Metadata") or {}
    total, materials = 0, {}
    water_src = water_flow = lava_src = lava_flow = portal = 0
    waterlogged, fire, composters, delays = {}, {}, {}, {}
    power, extended = {}, {}
    observers = subtract = levers_on = levers = 0
    for entry, n in _states(root):
        path_id = entry.get("Name", "minecraft:air").split(":", 1)[-1]
        props = entry.get("Properties") or {}
        if path_id in ("air", "cave_air", "void_air"):
            continue
        total += n
        item, k = _items_per_block(entry)
        if item:
            _bump(materials, item, n * k)
        if path_id in ("water", "lava"):
            src = props.get("level", "0") == "0"
            if path_id == "water":
                water_src, water_flow = water_src + n * src, water_flow + n * (not src)
            else:
                lava_src, lava_flow = lava_src + n * src, lava_flow + n * (not src)
        if props.get("waterlogged") == "true":
            _bump(waterlogged, path_id, n)
        if path_id in ("fire", "soul_fire"):
            _bump(fire, path_id, n)
        if path_id == "nether_portal":
            portal += n
        if path_id == "composter" and props.get("level", "0") != "0":
            _bump(composters, props["level"], n)
        if path_id in POWER_SOURCES and props.get("lit", "true") == "true":
            _bump(power, path_id, n)
        if path_id == "lever":
            levers += n
            levers_on += n * (props.get("powered") == "true")
        if path_id == "observer":
            observers += n
        if path_id in ("piston", "sticky_piston") and props.get("extended") == "true":
            _bump(extended, path_id, n)
        if path_id == "repeater" and props.get("delay", "1") != "1":
            _bump(delays, props["delay"], n)
        if path_id == "comparator" and props.get("mode") == "subtract":
            subtract += n
    containers, entities = {}, {}
    for region in (root.get("Regions") or {}).values():
        for e in region.get("Entities") or []:
            _bump(entities, e.get("id", "?").split(":", 1)[-1])
        for t in region.get("TileEntities") or []:
            items = t.get("Items") or []
            if not items:
                continue
            c = containers.setdefault(t.get("id", "?").split(":", 1)[-1], {"containers": 0, "items": {}})
            c["containers"] += 1
            for it in items:
                _bump(c["items"], it.get("id", "?").split(":", 1)[-1], it.get("count", it.get("Count", 1)))

    size = meta.get("EnclosingSize") or {}
    out = {"size": [size.get("x"), size.get("y"), size.get("z")], "blocks": total,
           "materials": dict(sorted(materials.items(), key=lambda kv: -kv[1]))}
    cannot = {}
    if water_src or water_flow:
        cannot["water"] = {"sources": water_src, "flowing": water_flow}
    if lava_src or lava_flow:
        cannot["lava"] = {"sources": lava_src, "flowing": lava_flow}
    if waterlogged:
        cannot["waterlogged"] = waterlogged
    if fire:
        cannot["fire"] = fire
    if portal:
        cannot["nether_portal"] = portal
    if composters:
        cannot["composter_levels"] = composters
    if containers:
        cannot["filled_containers"] = containers
    if entities:
        cannot["entities"] = entities
    out["printer_cannot"] = cannot
    redstone = {}
    if power:
        redstone["power_sources"] = power
    if observers:
        redstone["observers"] = observers
    if extended:
        redstone["pistons_extended"] = extended
    if levers:
        redstone["levers"] = {"total": levers, "on": levers_on}
    if delays:
        redstone["repeater_delays"] = delays
    if subtract:
        redstone["comparators_subtract"] = subtract
    out["redstone"] = redstone
    return out
