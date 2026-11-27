"""Partitioned build regressions. Game calls are simulated; no runtime or server is contacted."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from blockpilot import litematic, skills, storage
from blockpilot.bridge import BridgeError
from blockpilot.jobs import SkillError


PLACEMENT = {
    "name": "PartitionFixture", "file": "partition_fixture.litematic", "regions": 1,
    "origin": [64, 80, 128], "min": [64, 80, 128], "max": [494, 81, 220],
    "rotation": "none", "mirror": "none",
}
WORLD = {"server": "test", "dimension": "minecraft:overworld"}


def tiles(pl=PLACEMENT, edge=7):
    return [{**pl, "min": lo, "max": hi, "region_id": i}
            for i, (lo, hi) in enumerate(skills._region_boxes(pl, edge), 1)]


def reply(*, missing=0, wrong=0, extra=0, unknown=0, border=0, expected=None):
    return {
        "complete": missing + wrong + extra + unknown + border == 0,
        "missing": missing, "wrong_state": 0, "wrong_block": wrong, "extra": extra,
        "unloaded": unknown, "unloaded_margin": border, "expected_by_y": expected or {},
        "needed_items": {"minecraft:stone": missing} if missing else {},
        "samples": {"missing": [], "wrong": []},
    }


class Game:
    def __init__(self, folder=None, progress=None):
        self.folder = folder
        self.progress = progress or {}
        self.bridge = self
        self.calls = []
        self.pos = [68, 85, 150]
        self.placement = PLACEMENT
        self.supported = True
        self.counts = reply()
        self.on_verify = None
        self.items = {"minecraft:comparator": 64, "minecraft:stone": 40}

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "status":
            return {**WORLD, "pos": self.pos, "gamemode": "survival"}
        if method == "lit_placements":
            return [self.placement]
        if method == "lit_schematics":
            return {"base_dir": self.folder}
        if method == "render_distance":
            return {"effective": 10, "value": 32}
        if method == "printer_scope":
            return {"supported": self.supported}
        if method == "lit_verify":
            return self.counts if self.on_verify is None else self.on_verify(params)
        if method == "inventory":
            return {"totals": self.items, "in_shulkers": {}, "empty_main_slots": 16}
        if method in ("printer_stop", "printer_start", "printer_set", "lit_layer", "task_cancel"):
            return {}
        raise AssertionError((method, params))

    def update(self, **values):
        self.progress.update(values)

    def checkpoint(self):
        pass

    def sleep(self, seconds):
        pass

    def log(self, message):
        pass


def region_progress(expected_by_y=None):
    saved = {"placement": skills._placement_identity(PLACEMENT), "world": WORLD}
    if expected_by_y is not None:
        saved["expected_by_y"] = expected_by_y
    return {"build_regions": saved, "placement": PLACEMENT["name"],
            "min": PLACEMENT["min"], "max": PLACEMENT["max"], "layer_y": 80,
            "stage_index": 0, "layers_per_pass": 1}


class PartitionTests(unittest.TestCase):
    def test_rectangles_cover_negative_x_and_z_exactly_once(self):
        pl = {**PLACEMENT, "min": [-53, 80, -15], "max": [57, 81, 32]}
        counts = {}
        for region in tiles(pl, edge=2):
            ax, bx, az, bz = skills._footprint(region)
            self.assertLessEqual(bx // 16 - ax // 16, 1)
            self.assertLessEqual(bz // 16 - az // 16, 1)
            for x in range(ax, bx + 1):
                for z in range(az, bz + 1):
                    counts[x, z] = counts.get((x, z), 0) + 1
        self.assertEqual(counts, {(x, z): 1 for x in range(-53, 58) for z in range(-15, 33)})

    def test_partition_fixture_tiles_have_headroom_at_effective_distance_ten(self):
        regions = tiles()
        self.assertEqual(len(regions), 4)
        for region in regions:
            ax, bx, az, bz = skills._footprint(region)
            self.assertLessEqual(((bx + 1) // 16 - ax // 16) ** 2 + ((bz + 1) // 16 - az // 16) ** 2, 100)
        self.assertEqual(regions[0]["min"], PLACEMENT["min"])
        self.assertEqual(regions[-1]["max"], PLACEMENT["max"])

    def test_missing_bound_hook_blocks_before_any_player_action(self):
        game = Game()
        game.supported = False
        with self.assertRaises(SkillError) as caught:
            skills.build(game, "fly", name=PLACEMENT["name"], redstone_safety=False)
        self.assertEqual(caught.exception.code, "BRIDGE_UPGRADE_REQUIRED")
        self.assertEqual([m for m, _ in game.calls], ["lit_placements", "render_distance", "printer_scope"])

    def test_scoped_verify_intersects_cells_and_refuses_unloaded_or_missing_projection(self):
        game = Game(progress=region_progress({"1": {"80": 2}}))
        game.build_region = tiles()[0]
        ax, bx, az, bz = skills._footprint(game.build_region)
        game.counts = reply(border=1)
        with self.assertRaises(SkillError) as caught:
            skills._verify(game, name="PartitionFixture", y_min=80, y_max=80)
        self.assertEqual(caught.exception.code, "REGION_UNLOADED")
        self.assertTrue(skills._verify(game, name="PartitionFixture", allow_unloaded=True)["unloaded_margin"])
        game.counts = reply()
        with self.assertRaises(SkillError) as caught:
            skills._verify(game, name="PartitionFixture", y_min=80, y_max=80)
        self.assertEqual(caught.exception.code, "PROJECTION_INCOMPLETE")
        skills._verify(game, name="PartitionFixture", x1=bx - 1, x2=bx + 3, z1=az - 1, z2=az + 1)
        self.assertEqual(game.calls[-1][1]["x2"], bx)
        self.assertEqual(game.calls[-1][1]["z1"], az)
        self.assertFalse(game.calls[-1][1]["check_margin"])

    def test_relocation_keeps_verify_options_and_waits_for_border(self):
        game = Game(progress=region_progress())
        game.build_region = tiles()[2]
        game.on_verify = lambda params: reply(border=0 if game.pos[0] >= game.build_region["min"][0] else 1)

        def move(ctx, x, y, z, command, **kwargs):
            ctx.pos = [x, y, z]

        with patch.object(skills, "ensure_flying"), patch.object(skills, "fly_to", side_effect=move) as fly:
            result = skills._region_verification(game, game.build_region, (80, 81), "fly", samples=0,
                                                 count_extra=True, exclude=[], fluids=False)
        self.assertTrue(result["complete"])
        self.assertGreater(fly.call_count, 1)
        ax, bx, az, bz = skills._footprint(game.build_region)
        self.assertEqual(tuple(game.pos[::2]), ((ax + bx) / 2 + 0.5, (az + bz) / 2 + 0.5))
        reads = [params for method, params in game.calls if method == "lit_verify"]
        self.assertEqual(len(reads), 2)
        self.assertEqual(reads[0], reads[1])

    def test_persistent_unload_blocks_and_releases_the_range(self):
        game = Game(progress=region_progress())
        region = tiles()[0]
        game.counts = reply(unknown=30, border=1)
        with patch.object(skills, "LOAD_WAIT", 0), patch.object(skills, "ensure_flying"), \
                patch.object(skills, "fly_to"), self.assertRaises(SkillError) as caught:
            with skills._in_build_region(game, region):
                skills._region_verification(game, region, (80, 80), "fly", samples=0)
        self.assertEqual(caught.exception.code, "REGION_UNLOADED")
        self.assertTrue(caught.exception.blocked)
        self.assertEqual(caught.exception.data["region"], 1)
        self.assertEqual(game.calls[-1][0], "printer_stop")
        self.assertIsNone(game.build_region)

    def test_preverified_empty_band_never_starts_the_printer(self):
        game = Game(progress=region_progress())
        region = tiles()[0]
        finish = {"pl": region, "name": PLACEMENT["name"], "geometry": (6, 6), "hover": 1.5,
                  "fly_command": "fly", "passes": (3, 3.0, 25.0), "incomplete": [], "stage": {}}
        with skills._in_build_region(game, region), patch.object(skills, "wait_until_playable"):
            skills._build_band(game, (80, 80), finish, 4.5, None, verification=reply())
        self.assertEqual(set(m for m, _ in game.calls), {"status", "printer_stop"})
        self.assertTrue(game.progress["repair_baselines"]["1/80:80"]["complete"])

    def test_initial_projection_count_mismatch_never_saves_checkpoint(self):
        game = Game(progress=region_progress())
        game.progress["build_regions"]["expected"] = 3
        game.counts = reply(expected={"80": 1})
        with self.assertRaises(SkillError) as caught:
            skills._check_region_projection(game, PLACEMENT, tiles()[:2], "fly")
        self.assertEqual(caught.exception.code, "PROJECTION_INCOMPLETE")
        self.assertNotIn("expected_by_y", game.progress["build_regions"])
        self.assertNotIn("printer_start", [method for method, _ in game.calls])
        self.assertIsNone(game.build_region)

    def test_start_passes_exact_bounds_and_translates_client_unload(self):
        game = Game(progress=region_progress())
        game.build_region = tiles()[1]
        skills._start_printer(game, (81, 81))
        sent = game.calls[-1][1]["scope"]
        self.assertEqual(sent, {**skills._region_clip(game.build_region), "y_min": 81, "y_max": 81,
                                "placement": skills._placement_identity(PLACEMENT)})
        with patch.object(game, "call", side_effect=[WORLD, BridgeError("REGION_UNLOADED", "border")]), \
                self.assertRaises(SkillError) as caught:
            skills._start_printer(game, (81, 81))
        self.assertEqual(caught.exception.code, "REGION_UNLOADED")

    def test_complete_baseline_in_one_region_cannot_authorize_repair_in_another(self):
        west, east, *_ = tiles()
        game = Game(progress=region_progress())
        target = [east["min"][0], 80, east["min"][2]]
        game.build_region = west
        skills._remember_repair_baseline(game, (80, 80), reply())
        game.build_region = east
        with patch.object(storage, "ENV", (SimpleNamespace(fix_wrong_blocks=True),)):
            self.assertIn("no initial", skills._repair_reason(game, target))
            wrong = reply(wrong=1)
            wrong["samples"]["wrong"] = [[*target, "minecraft:stone", "minecraft:dirt"]]
            skills._remember_repair_baseline(game, (80, 80), wrong)
            game.progress = json.loads(json.dumps(game.progress))
            self.assertIn("before the build", skills._repair_reason(game, target))
            self.assertIsNone(skills._repair_reason(game, (target[0] + 1, *target[1:])))
            self.assertIn("outside", skills._repair_reason(game, (target[0] - 1, *target[1:])))

    def test_final_verification_sums_errors_and_materials_without_overlap(self):
        game = Game(progress=region_progress())
        first, second, *_ = tiles()
        game.on_verify = lambda p: reply(missing=2 if p["x1"] == first["min"][0] else 3, extra=1)
        result = skills._verify_built_regions(game, PLACEMENT, [first, second], "fly")
        self.assertEqual((result["missing"], result["extra"], result["unloaded"]), (5, 2, 0))
        self.assertEqual(result["needed_items"], {"minecraft:stone": 5})
        self.assertFalse(result["complete"])
        self.assertEqual(result["regions"][0]["x2"] + 1, result["regions"][1]["x1"])

    def test_build_resume_preserves_fast_mode_material_baseline_and_last_complete_band(self):
        progress = {"placement": "PartitionFixture", "min": PLACEMENT["min"], "max": PLACEMENT["max"],
                    "materials_before": {"minecraft:stone": 5}, "layer_y": 80,
                    "error": {"code": "UNLOADED"}}
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, PLACEMENT["file"]).write_bytes(b"test placement identity")
            game = Game(folder, progress)
            game.counts = reply()
            visits = []

            def work(ctx, band, finish, radius, spacing, verification=None):
                area = finish["pl"]["region_id"]
                visits.append((band[0], area))
                self.assertTrue(verification["complete"])
                if visits == [(80, 1), (80, 2), (80, 3), (80, 4), (81, 4)]:
                    raise SkillError("MISSING_MATERIALS", "test interruption", blocked=True)
                if visits.count((81, 3)) == 1 and (band[0], area) == (81, 3):
                    skills._region_unloaded(ctx, "test mid-pass unload")
                skills._start_printer(ctx, band)

            with patch.object(litematic, "block_counts", return_value={}), \
                    patch.object(litematic, "item_counts", return_value=dict(game.items)), \
                    patch.object(skills, "_check_printer_rate", return_value=1), \
                    patch.object(skills, "_saved_rate", return_value=None), \
                    patch.object(skills, "_reach_radius", return_value=4.5), \
                    patch.object(skills, "_layers_per_pass", return_value=1), \
                    patch.object(skills, "_apply_stage") as stage, \
                    patch.object(skills, "_build_band", side_effect=work), \
                    patch.object(skills, "_fetched_note", return_value={}), \
                    patch.object(skills, "_note_fetched"):
                args = {"name": "PartitionFixture", "redstone_safety": False, "stages": "off", "deposit": False}
                with self.assertRaises(SkillError) as interrupted:
                    skills.build(game, "fly", **args)
                self.assertEqual(interrupted.exception.code, "MISSING_MATERIALS")
                self.assertEqual(game.progress["region_stage"]["next_band"], 1)
                self.assertEqual(game.progress["materials_before"]["minecraft:stone"], 5)
                self.assertEqual(game.progress["materials_before"]["minecraft:comparator"], 64)
                game.progress = json.loads(json.dumps(game.progress))
                game.items["minecraft:comparator"] = 16
                result = skills.build(game, "fly", **args)
            self.assertTrue(result["complete"])
            self.assertFalse(game.progress["redstone_checks"])
            self.assertEqual(game.progress["materials_before"]["minecraft:comparator"], 64)
            self.assertEqual(visits[5:], [(81, 4), (81, 3), (81, 3), (81, 2), (81, 1)])
            self.assertTrue(any(method == "task_cancel" for method, _ in game.calls))
            self.assertTrue(all(s.args[1]["printer"] == {"printSafelyObserver": "false"}
                                for s in stage.call_args_list))
            self.assertTrue(all("scope" in p for m, p in game.calls if m == "printer_start"))

    def test_changed_projection_file_blocks_a_saved_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            schematic = Path(folder, PLACEMENT["file"])
            schematic.write_bytes(b"before")
            game = Game(folder)
            with patch.object(litematic, "block_counts", return_value={"minecraft:stone": 1}):
                skills._plan_build_regions(game, PLACEMENT)
            schematic.write_bytes(b"after")
            game.progress = json.loads(json.dumps(game.progress))
            with self.assertRaises(SkillError) as caught:
                skills._plan_build_regions(game, PLACEMENT)
        self.assertEqual(caught.exception.code, "BUILD_CHANGED")
        self.assertNotIn("printer_start", [method for method, _ in game.calls])


if __name__ == "__main__":
    unittest.main()
