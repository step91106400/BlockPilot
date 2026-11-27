"""Offline regressions for fluid containment and dropped-item landing checks.

The fake bridge supplies physical facts independently of block names, as the Java
bridge does from FluidState and collision shapes. No game or runtime server is used.
"""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from blockpilot import dismantle, fluids, skills
from blockpilot.jobs import SkillError


AIR = "minecraft:air"
STONE = "minecraft:stone"
WET_SLAB = "minecraft:oak_slab[type=bottom,waterlogged=true]"


def facts(*, fluid="none", collision=False, support=False, hazard=False, loaded=True):
    return dict(loaded=loaded, fluid=fluid, collision=collision, supports_drops=support, hazard=hazard)


class World:
    def __init__(self):
        self.cells = {}
        self.progress = {}
        self.requests = []
        self.with_physics = True

    def put(self, pos, state, **physical):
        self.cells[pos] = (state, facts(**physical))

    def floor(self, y, state=STONE, **physical):
        for x in (-1, 0, 1):
            for z in (-1, 0, 1):
                self.put((x, y, z), state, **physical)

    def call(self, method, **params):
        self.requests.append((method, params))
        if method == "printer_stop":
            return {}
        if method == "inventory":
            return {"totals": {}, "empty_main_slots": 36}
        if method not in ("blocks", "lit_expected"):
            raise AssertionError((method, params))
        palette, data, physics_palette, physics_data = [], [], [], []
        for y in range(params["y1"], params["y2"] + 1):
            for z in range(params["z1"], params["z2"] + 1):
                for x in range(params["x1"], params["x2"] + 1):
                    state, physical = self.cells.get((x, y, z), (AIR, facts()))
                    if state not in palette:
                        palette.append(state)
                    data.append(palette.index(state))
                    if physical not in physics_palette:
                        physics_palette.append(physical)
                    physics_data.append(physics_palette.index(physical))
        out = {"palette": palette, "data": data}
        if params.get("physics") and self.with_physics:
            out["physics"] = {"palette": physics_palette, "data": physics_data}
        return out

    def log(self, *args):
        pass

    def update(self, **values):
        self.progress.update(values)

    def checkpoint(self):
        pass


class DropLandingTests(unittest.TestCase):
    def mode(self, world):
        world.put((0, 5, 0), STONE, collision=True, support=True)
        targets, mismatches = dismantle._layer_targets(world, ((0, 0, 0), (0, 5, 0)), 5)
        self.assertEqual(mismatches, [])
        self.assertEqual(len(targets), 1)
        return targets[0][4]

    def test_lava_is_not_a_landing_surface(self):
        world = World()
        world.floor(0, "minecraft:lava[level=0]", fluid="lava")
        self.assertEqual(self.mode(world), "catch")

    def test_hazard_before_floor_must_not_be_ignored(self):
        for state, physical in (
            ("minecraft:lava[level=0]", {"fluid": "lava"}),
            ("minecraft:water[level=0]", {"fluid": "water"}),
            ("minecraft:fire[age=0]", {"hazard": True}),
        ):
            with self.subTest(state=state):
                world = World()
                world.floor(0, collision=True, support=True)
                world.put((0, 2, 0), state, **physical)
                self.assertEqual(self.mode(world), "catch")

    def test_noncolliding_blocks_do_not_stop_a_drop_over_void(self):
        for state in ("minecraft:rail[shape=north_south]", "minecraft:torch", "minecraft:stone_button"):
            with self.subTest(state=state):
                world = World()
                world.floor(0, state)
                self.assertEqual(self.mode(world), "catch")

    def test_solid_glass_and_slab_floors_keep_normal_batch_mining(self):
        for state in (STONE, "minecraft:glass", "minecraft:oak_slab[type=bottom,waterlogged=false]"):
            with self.subTest(state=state):
                world = World()
                world.floor(0, state, collision=True, support=True)
                self.assertEqual(self.mode(world), "normal")

    def test_harmless_noncolliding_block_above_floor_can_be_passed(self):
        world = World()
        world.floor(0, collision=True, support=True)
        world.put((0, 2, 0), "minecraft:rail[shape=north_south]")
        self.assertEqual(self.mode(world), "normal")

    def test_partial_collision_does_not_prove_a_safe_floor(self):
        world = World()
        world.floor(0, "minecraft:oak_fence", collision=True)
        self.assertEqual(self.mode(world), "catch")

    def test_one_unsafe_adjacent_column_keeps_edge_handling(self):
        world = World()
        world.floor(0, collision=True, support=True)
        world.put((1, 2, 0), "minecraft:lava[level=0]", fluid="lava")
        self.assertEqual(self.mode(world), "edge")

    def test_unloaded_or_missing_physics_cannot_prove_safety(self):
        world = World()
        world.floor(0, collision=True, support=True)
        world.put((0, 2, 0), "?unloaded", loaded=False)
        self.assertEqual(self.mode(world), "catch")
        world.with_physics = False
        with self.assertRaises(SkillError) as caught:
            self.mode(world)
        self.assertEqual(caught.exception.code, "BRIDGE_UPGRADE_REQUIRED")


class FloodGuardTests(unittest.TestCase):
    def test_target_waterlogging_cannot_be_broken(self):
        world = World()
        world.put((0, 5, 0), WET_SLAB, fluid="water", collision=True, support=True)
        with patch.object(dismantle, "_break_list") as breaking:
            result = dismantle._break_many(world, [(0, 5, 0)], dismantling=True)
        self.assertEqual(result, 0)
        breaking.assert_not_called()

    def test_adjacent_and_overhead_waterlogging_is_a_flood_source(self):
        for wet_pos in ((1, 5, 0), (0, 6, 0)):
            with self.subTest(pos=wet_pos):
                world = World()
                world.put((0, 5, 0), STONE, collision=True, support=True)
                world.put(wet_pos, WET_SLAB, fluid="water", collision=True, support=True)
                self.assertIn("water", dismantle.flood(world, (0, 5, 0)))

    def test_dry_target_still_reaches_the_breaker(self):
        world = World()
        world.put((0, 5, 0), STONE, collision=True, support=True)
        with patch.object(dismantle, "_break_list", return_value=1) as breaking:
            result = dismantle._break_many(world, [(0, 5, 0)], dismantling=True)
        self.assertEqual(result, 1)
        breaking.assert_called_once_with(world, [[0, 5, 0]], False)

    def test_unloaded_neighbour_blocks_breaking(self):
        world = World()
        world.put((1, 5, 0), "?unloaded", loaded=False)
        self.assertIn("unknown", dismantle.flood(world, (0, 5, 0)))

    def test_drain_residual_is_held_even_if_later_snapshot_looks_dry(self):
        world = World()
        pl = {"name": "test", "min": [0, 5, 0], "max": [0, 5, 0]}
        target = (0, 5, 0, WET_SLAB, "normal", (0, 0))
        with ExitStack() as stack:
            stack.enter_context(patch.object(skills, "_find_placement", return_value=pl))
            stack.enter_context(patch.object(skills, "ensure_flying"))
            stack.enter_context(patch.object(fluids, "_scan", side_effect=[{(0, 5, 0): WET_SLAB}, {}]))
            draining = stack.enter_context(patch.object(fluids, "drain", return_value=[[0, 5, 0]]))
            stack.enter_context(patch.object(dismantle, "_layer_targets", return_value=([target], [])))
            stack.enter_context(patch.object(dismantle, "_collect_drops"))
            breaking = stack.enter_context(patch.object(dismantle, "_break_many"))
            result = dismantle.dismantle(world, "fly", name="test", max_passes=1)
        draining.assert_called_once()
        breaking.assert_not_called()
        self.assertEqual(result["left_beside_water"]["count"], 1)
        self.assertEqual(result["left_beside_water"]["blocks"][0]["pos"], [0, 5, 0])


if __name__ == "__main__":
    unittest.main()
