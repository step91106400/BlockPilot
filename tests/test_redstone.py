"""Offline checks for the supported redstone safety model (no Minecraft connection)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from blockpilot import redstone


def world(blocks):
    return lambda pos: blocks.get(tuple(pos), "minecraft:air")


class RedstoneTests(unittest.TestCase):
    def test_redstone_block_next_to_tnt_is_unsafe_without_observers(self):
        view = world({(0, 0, 0): "minecraft:redstone_block", (1, 0, 0): "minecraft:tnt"})
        safe, result = redstone.placing_is_safe(view, (0, 0, 0), now=view, future_pulse=False)
        self.assertFalse(safe)
        self.assertIn(("tnt", (1, 0, 0)), result["harm"])

    def test_piston_placed_beside_existing_source_moves_its_load(self):
        view = world({(0, 0, 0): "minecraft:redstone_block",
                      (1, 0, 0): "minecraft:piston[extended=false,facing=east]",
                      (2, 0, 0): "minecraft:stone"})
        safe, result = redstone.placing_is_safe(view, (1, 0, 0), now=view, future_pulse=False)
        self.assertFalse(safe)
        self.assertIn(("piston", (1, 0, 0)), result["harm"])

    def test_redstone_block_does_not_strongly_power_an_ordinary_block(self):
        view = world({(0, 0, 0): "minecraft:redstone_block", (1, 0, 0): "minecraft:stone",
                      (2, 0, 0): "minecraft:tnt"})
        self.assertTrue(redstone.placing_is_safe(view, (0, 0, 0), now=view)[0])

    def test_piston_does_not_take_power_through_its_front(self):
        view = world({(0, 0, 0): "minecraft:redstone_block",
                      (1, 0, 0): "minecraft:piston[extended=false,facing=west]"})
        self.assertTrue(redstone.placing_is_safe(view, (0, 0, 0), now=view)[0])

    def test_harmless_rail_supply_remains_allowed(self):
        view = world({(0, 0, 0): "minecraft:redstone_block",
                      (0, 1, 0): "minecraft:powered_rail[powered=false,shape=north_south]"})
        safe, result = redstone.placing_is_safe(view, (0, 0, 0), now=view)
        self.assertTrue(safe)
        self.assertIn(("powered_rail", (0, 1, 0)), result["reached"])

    def test_existing_observer_pulse_still_reaches_tnt(self):
        view = world({(0, 0, 0): "minecraft:stone",
                      (1, 0, 0): "minecraft:observer[facing=west,powered=false]",
                      (2, 0, 0): "minecraft:tnt"})
        safe, result = redstone.placing_is_safe(view, (0, 0, 0), now=view)
        self.assertFalse(safe)
        self.assertIn(("tnt", (2, 0, 0)), result["harm"])

    def test_observer_placement_without_a_later_pulse_is_allowed(self):
        view = world({(0, 0, 0): "minecraft:observer[facing=west,powered=false]",
                      (1, 0, 0): "minecraft:tnt"})
        self.assertTrue(redstone.placing_is_safe(view, (0, 0, 0), now=view, future_pulse=False)[0])
        self.assertFalse(redstone.placing_is_safe(view, (0, 0, 0), now=view, future_pulse=True)[0])

    def test_unmodelled_supply_beside_harmful_component_is_unknown(self):
        view = world({(0, 0, 0): "minecraft:redstone_torch[lit=true]", (1, 0, 0): "minecraft:tnt"})
        safe, result = redstone.placing_is_safe(view, (0, 0, 0), now=view)
        self.assertFalse(safe)
        self.assertTrue(result["unknown"])

    def test_dust_placed_beside_a_piston_is_allowed(self):
        # placed dust starts off; observers sending pulses through it are still followed
        view = world({(0, 0, 0): "minecraft:sticky_piston[extended=false,facing=up]",
                      (1, 0, 0): "minecraft:redstone_wire[power=0]"})
        self.assertTrue(redstone.placing_is_safe(view, (1, 0, 0), now=view)[0])

    def test_piston_beside_an_unpowered_repeater_is_allowed_but_not_a_powered_one(self):
        off = world({(0, 0, 0): "minecraft:sticky_piston[extended=false,facing=up]",
                     (1, 0, 0): "minecraft:repeater[delay=1,facing=east,locked=false,powered=false]"})
        self.assertTrue(redstone.placing_is_safe(off, (0, 0, 0), now=off)[0])
        on = world({(0, 0, 0): "minecraft:sticky_piston[extended=false,facing=up]",
                    (1, 0, 0): "minecraft:repeater[delay=1,facing=east,locked=false,powered=true]"})
        safe, result = redstone.placing_is_safe(on, (0, 0, 0), now=on)
        self.assertFalse(safe)
        self.assertTrue(result["unknown"])

    def test_removing_existing_power_is_not_assumed_safe(self):
        view = world({(1, 0, 0): "minecraft:sticky_piston[extended=true,facing=east]"})
        result = redstone.simulate(view, changed=[(0, 0, 0)],
                                   before={(0, 0, 0): "minecraft:redstone_block"})
        self.assertTrue(result["unknown"])

    def test_unloaded_neighbour_of_source_is_unknown(self):
        view = world({(0, 0, 0): "minecraft:redstone_block", (1, 0, 0): "?unloaded"})
        safe, result = redstone.placing_is_safe(view, (0, 0, 0), now=view)
        self.assertFalse(safe)
        self.assertTrue(result["unknown"])


if __name__ == "__main__":
    unittest.main()
