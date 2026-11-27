"""Build repair ownership and extend recovery regressions; all game I/O is mocked."""
import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from blockpilot import dismantle, redstone, skills, storage
from blockpilot.jobs import SkillError


class Context:
    def __init__(self, progress=None):
        self.progress = progress or {}
        self.bridge = self
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "inventory":
            return {"totals": {"minecraft:stone": 64, "minecraft:dropper": 64}, "empty_main_slots": 20}
        if method == "status":
            return {"pos": [0, 66, 0], "gamemode": "creative"}
        raise AssertionError(f"unexpected game call: {method}")

    def checkpoint(self): pass
    def sleep(self, seconds): pass
    def log(self, message): pass
    def update(self, **values): self.progress.update(values)


def verification(wrong=(), missing=(), unloaded=0):
    return {"complete": not wrong and not missing and not unloaded,
            "missing": len(missing), "wrong_state": 0, "wrong_block": len(wrong),
            "extra": 0, "unloaded": unloaded, "needed_items": {"minecraft:stone": 1},
            "samples": {"wrong": list(wrong), "missing": list(missing)}}


class BuildRepairTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(fix_wrong_blocks=True)
        self.env = patch.object(storage, "ENV", (self.settings,))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.target = [0, 64, 0, "minecraft:stone", "minecraft:diamond_block"]

    def test_initial_conflicts_survive_serialization_and_resume(self):
        ctx = Context()
        skills._remember_repair_baseline(ctx, (64, 64), verification(wrong=[self.target]))
        resumed = Context(json.loads(json.dumps(ctx.progress)))
        skills._remember_repair_baseline(resumed, (64, 64), verification())
        self.assertIn("before the build", skills._repair_reason(resumed, self.target[:3]))
        self.assertIsNone(skills._repair_reason(resumed, (1, 64, 0)))

    def test_unloaded_or_truncated_baseline_does_not_authorize_breaking(self):
        for value in (verification(unloaded=1), {**verification(), "wrong_block": 5000}):
            with self.subTest(value=value):
                ctx = Context()
                skills._remember_repair_baseline(ctx, (64, 64), value)
                self.assertIn("incomplete", skills._repair_reason(ctx, (0, 64, 0)))

    def test_final_one_cannot_break_preexisting_conflict(self):
        ctx = Context()
        skills._remember_repair_baseline(ctx, (64, 64), verification(wrong=[self.target]))
        with patch.object(dismantle, "_break_many") as breaking:
            reason = skills._final_one(ctx, None, self.target, {}, "fly")
        self.assertIn("before the build", reason)
        breaking.assert_not_called()
        self.assertEqual(ctx.calls, [])

    def test_disabled_repairs_guard_final_and_coral_paths(self):
        self.settings.fix_wrong_blocks = False
        ctx = Context()
        with patch.object(dismantle, "_break_many") as breaking:
            self.assertIn("disabled", skills._final_one(ctx, None, self.target, {}, "fly"))
            self.assertIn("disabled", skills._fix_floor_fan(ctx, self.target, "fly"))
        breaking.assert_not_called()
        self.assertEqual(ctx.calls, [])

    def test_exact_pass_leaves_preexisting_wrong_facing_untouched(self):
        target = [0, 64, 0, "minecraft:dropper[facing=north,triggered=false]",
                  "minecraft:dropper[facing=south,triggered=false]"]
        ctx = Context()
        v = verification(wrong=[target])
        skills._remember_repair_baseline(ctx, (64, 64), v)
        with patch.object(skills, "_verify", return_value=v), patch.object(skills, "_layout"), \
                patch.object(skills, "_safe_to_place") as checking, \
                patch.object(skills, "_place_exact") as placing, \
                patch.object(dismantle, "_break_many") as breaking, \
                patch.object(ctx, "call", side_effect=lambda method, **kw:
                             {"totals": {"minecraft:dropper": 64}} if method == "inventory" else {}):
            incomplete = []
            skills._exact_pass(ctx, "test", (64, 64), 66, "fly", {}, incomplete)
        checking.assert_not_called()
        breaking.assert_not_called()
        placing.assert_not_called()
        self.assertIn("before the build", incomplete[0]["left_for_user"][0]["reason"])

    def test_known_new_conflict_still_reaches_normal_repair(self):
        ctx = Context()
        skills._remember_repair_baseline(ctx, (64, 64), verification())
        with patch.object(redstone, "WorldView"), \
                patch.object(redstone, "simulate", return_value={"harm": [], "loop": False, "unknown": []}), \
                patch.object(skills, "_safe_to_place", return_value=(True, "")), \
                patch.object(skills, "_go_reach", return_value=None) as reaching:
            self.assertIn("no spot", skills._final_one(ctx, None, self.target, {}, "fly"))
        reaching.assert_called_once()

    def test_unsafe_power_batch_never_enables_printer(self):
        ctx = Context()
        incomplete = []
        with patch.object(skills, "_missing_of", return_value=[self.target]), \
                patch.object(redstone, "WorldView"), \
                patch.object(redstone, "simulate", return_value={"harm": [("tnt", (1, 64, 0))],
                                                                "loop": False, "unknown": []}), \
                patch.object(ctx, "call", return_value={}) as call:
            skills._place_power(ctx, "test", {"exclude": ["minecraft:redstone_block"]}, (64, 64), 66,
                                {}, "fly", incomplete)
        self.assertEqual([args.args[0] for args in call.call_args_list], ["printer_stop"])
        self.assertTrue(incomplete)

    def test_normal_build_final_pass_preserves_initial_conflict(self):
        for repair_enabled, staged in ((True, False), (False, False), (True, True)):
            with self.subTest(repair_enabled=repair_enabled, staged=staged), ExitStack() as stack:
                self.settings.fix_wrong_blocks = repair_enabled
                ctx = Context()
                v = verification(wrong=[self.target])
                placement = {"name": "test", "min": [0, 64, 0], "max": [0, 64, 0]}
                stage = {"name": "blocks"}
                if staged:
                    stage["exclude"] = ["minecraft:redstone_block"]
                returns = {"_find_placement": placement, "_check_projection": placement,
                           "_check_printer_rate": 1, "_saved_rate": None, "_carried_before": {},
                           "_reach_radius": 4.5, "_layers_per_pass": 1, "_printer_geometry": (4, None),
                           "_plan_stages": [stage], "_open_above": True,
                           "_shortfall": ({}, {}), "_auto_restock": False, "_creative": True,
                           "_item_counts": {"minecraft:stone": 64}, "_print_layer": v,
                           "_stands": False, "_layout": lambda p: "minecraft:stone"}
                for name, value in returns.items():
                    stack.enter_context(patch.object(skills, name, return_value=value))
                checking = stack.enter_context(patch.object(skills, "_verify", return_value=v))
                for name in ("_apply_stage", "wait_until_playable", "ensure_flying", "_approach_from_outside",
                             "_finish_band", "_restore_printer", "_note_fetched", "_restock_final"):
                    stack.enter_context(patch.object(skills, name))
                original_call = ctx.call
                stack.enter_context(patch.object(ctx, "call", side_effect=lambda method, **kw:
                    original_call(method, **kw) if method in ("status", "inventory") else {}))
                final = stack.enter_context(patch.object(skills, "_final_pass", wraps=skills._final_pass))
                breaking = stack.enter_context(patch.object(dismantle, "_break_many"))
                result = skills.build(ctx, "fly", deposit=False)
                final.assert_called_once()
                breaking.assert_not_called()
                self.assertFalse(result["complete"])
                self.assertEqual(result["final_pass"]["left_count"], 1)
                if staged:
                    self.assertTrue(any(call.kwargs.get("exclude") == [] and call.kwargs.get("y_min") == 64
                                        for call in checking.call_args_list))

    def test_large_independent_power_batch_has_per_source_event_budget(self):
        targets = [[i * 4, 64, 0, "minecraft:redstone_block", "air"] for i in range(500)]
        ctx = Context()
        class PreflightPassed(Exception): pass
        with patch.object(skills, "_missing_of", return_value=targets), \
                patch.object(redstone, "WorldView", side_effect=lambda call, overrides:
                             lambda pos: overrides.get(pos, "minecraft:air")), \
                patch.object(skills, "_shortfall", side_effect=PreflightPassed):
            with self.assertRaises(PreflightPassed):
                skills._place_power(ctx, "test", {"exclude": ["minecraft:redstone_block"]}, (64, 64), 66,
                                    {}, "fly", [])


class ExtendRecoveryTests(unittest.TestCase):
    def test_incomplete_last_segment_is_retried_and_baseline_retained(self):
        ctx = Context()
        built = []
        baseline = {"64:64": {"band": [64, 64], "wrong": [[0, 64, 0]], "complete": True}}

        def build(context, command, **params):
            built.append(params["name"])
            if len(built) == 1:
                context.update(repair_baselines=baseline)
                return verification(wrong=[[0, 64, 0, "stone", "diamond_block"]])
            self.assertEqual(context.progress["repair_baselines"], baseline)
            return verification()

        with ExitStack() as stack:
            returns = {"_find_placement": {"origin": [0, 64, 0], "file": "test.litematic"},
                       "_verify": {"needed_items": {}}, "_segment_materials": {}, "_fetched_note": {},
                       "_deposit_leftovers": {}}
            for name, value in returns.items():
                stack.enter_context(patch.object(skills, name, return_value=value))
            stack.enter_context(patch.object(skills, "build", side_effect=build))
            stack.enter_context(patch.object(storage, "borrow_for_task"))
            stack.enter_context(patch.object(storage, "return_borrowed", return_value={}))
            stack.enter_context(patch.object(storage, "store_boxes", return_value=[]))
            stack.enter_context(patch.object(ctx, "call", return_value={}))
            with self.assertRaises(SkillError) as caught:
                skills.extend(ctx, "fly", "road", 10, segments=1)
            self.assertEqual(caught.exception.code, "SEGMENT_INCOMPLETE")
            self.assertEqual(ctx.progress["extend"]["done"], 0)
            self.assertEqual(ctx.progress["extend"]["segments"], [])
            ctx.progress = json.loads(json.dumps(ctx.progress))
            result = skills.extend(ctx, "fly", "road", 10, segments=1)
        self.assertEqual(built, ["road+1", "road+1"])
        self.assertEqual(ctx.progress["extend"]["done"], 1)
        self.assertEqual(len(result["segments"]), 1)
        self.assertNotIn("current", ctx.progress["extend"])

    def test_legacy_incomplete_done_checkpoint_is_rolled_back(self):
        ctx = Context({"extend": {"done": 1, "segments": [
            {"segment": 1, "name": "road+1", "origin": [10, 64, 0], "complete": False}]}})
        with ExitStack() as stack:
            returns = {"_find_placement": {"origin": [0, 64, 0], "file": "test.litematic"},
                       "_verify": {"needed_items": {}}, "_segment_materials": {}, "_fetched_note": {}}
            for name, value in returns.items():
                stack.enter_context(patch.object(skills, name, return_value=value))
            stack.enter_context(patch.object(storage, "borrow_for_task"))
            stack.enter_context(patch.object(ctx, "call", return_value={}))
            building = stack.enter_context(patch.object(skills, "build", return_value=verification(missing=[[]])))
            with self.assertRaises(SkillError):
                skills.extend(ctx, "fly", "road", 10, segments=1)
        self.assertEqual(building.call_args.kwargs["name"], "road+1")
        self.assertEqual(ctx.progress["extend"]["done"], 0)


if __name__ == "__main__":
    unittest.main()
