"""Offline regressions for storage accounting and interrupted shulker sessions."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from blockpilot import storage
from blockpilot.bridge import BridgeError
from blockpilot.jobs import JobCancelled, JobCtx, SkillError
from blockpilot.store import Store


STONE = "minecraft:stone"
BOX = {"id": "minecraft:shulker_box", "name": "Shulker Box", "count": 1,
       "slot": 0, "contents": {STONE: 10}}
WORLD = {"player_name": "Builder", "server": "example", "dimension": "minecraft:overworld"}


def box_view(stone=10, carried=None, player_stacks=()):
    items = ([{"id": STONE, "count": stone, "slot": 0, "player_inv": False}] if stone else [])
    items += [{"id": STONE, "count": n, "slot": 27 + i, "player_inv": True}
              for i, n in enumerate(player_stacks)]
    return {"open": True, "title": "Shulker Box", "container_id": 7, "container_slots": 27,
            "total_slots": 63, "items": items, "carried": carried,
            "container_totals": {STONE: stone} if stone else {}}


class MemoryBridge:
    def __init__(self):
        self.calls = []
        self.view = {"open": False}
        self.inventory = {"slots": [copy.deepcopy(BOX)], "totals": {STONE: 64}}
        self.status = dict(WORLD, pos=[10.5, 100, 10.5], health=20, flying=True)
        self.block_id = BOX["id"]
        self.accept = 64

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "status":
            return copy.deepcopy(self.status)
        if method == "inventory":
            return copy.deepcopy(self.inventory)
        if method == "container":
            return copy.deepcopy(self.view)
        if method == "blocks":
            return {"palette": [self.block_id], "data": [0]}
        if method == "container_click" and params.get("mode") == "QUICK_MOVE":
            src = next(s for s in self.view["items"] if s["slot"] == params["slot"])
            count = min(src["count"], self.accept)
            src["count"] -= count
            if not src["count"]:
                self.view["items"].remove(src)
            dst = next((s for s in self.view["items"] if not s["player_inv"] and s["id"] == src["id"]), None)
            if count:
                if dst is None:
                    self.view["items"].append(dict(src, slot=0, player_inv=False, count=count))
                else:
                    dst["count"] += count
            return {}
        if method == "container_close":
            self.view = {"open": False}
        return {}


class FastCtx(JobCtx):
    def sleep(self, _seconds):
        self.checkpoint()


class StorageSafetyTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.bridge = MemoryBridge()
        self.ctx = FastCtx(self.store.create_job("test", {}), self.store, self.bridge)

    def tearDown(self):
        self.store._db.close()

    def pending(self, phase="placed", **changes):
        data = {"box": storage._box_identity(BOX), "phase": phase, "world": WORLD,
                "pos": [10, 103, 10], "stand": [10.5, 100, 10.5], "inv": 0,
                "source": None, "before_pickup": [], "carried_count": 1}
        if phase == "open":
            data.update(container_id=7, container_title="Shulker Box")
        data.update(changes)
        self.store.set_note(storage.PENDING_SHULKER_NOTE, json.dumps(data))
        return data

    def test_deposit_does_not_exceed_requested_surplus(self):
        self.bridge.view = box_view(player_stacks=[64, 8])
        moved = storage._put_into(self.ctx, copy.deepcopy(self.bridge.view), {STONE: 8})
        self.assertEqual(moved, {STONE: 8})
        clicks = [p["slot"] for m, p in self.bridge.calls if m == "container_click"]
        self.assertEqual(clicks, [28])

    def test_oversized_stack_is_kept_when_no_small_stack_exists(self):
        self.bridge.view = box_view(player_stacks=[64])
        self.assertEqual(storage._put_into(self.ctx, self.bridge.view, {STONE: 8}), {})
        self.assertFalse(any(m == "container_click" for m, _ in self.bridge.calls))

    def test_rejected_shift_click_is_not_reported_as_moved(self):
        self.bridge.view = box_view(stone=1728, player_stacks=[64])
        self.bridge.accept = 0
        self.assertEqual(storage._put_into(self.ctx, copy.deepcopy(self.bridge.view), {STONE: "all"}), {})

    def test_partial_shift_click_counts_only_actual_transfer(self):
        self.bridge.view = box_view(stone=1724, player_stacks=[8])
        self.bridge.accept = 4
        self.assertEqual(storage._put_into(self.ctx, copy.deepcopy(self.bridge.view), {STONE: 8}), {STONE: 4})

    def test_full_carried_box_falls_back_to_loose_warehouse(self):
        self.bridge.view = box_view(stone=1728, player_stacks=[64])
        self.bridge.accept = 0
        with patch.object(storage, "_open_carried", side_effect=lambda c, slot, action: (action(self.bridge.view), slot)), \
                patch.object(storage, "_ensure_index"), patch.object(storage, "find_in_warehouse", return_value=[]), \
                patch.object(storage, "_deposit_loose", return_value=64) as loose:
            result = storage.deposit(self.ctx, {STONE: "all"})
        self.assertEqual(result["into_carried_shulkers"], {STONE: 0})
        loose.assert_called_once_with(self.ctx, STONE, "all")

    def test_partial_carried_box_passes_only_remainder_to_fallback(self):
        self.bridge.view = box_view(stone=1724, player_stacks=[8])
        self.bridge.inventory = {"slots": [copy.deepcopy(BOX), {"id": STONE, "count": 8, "slot": 9}],
                                 "totals": {STONE: 8}}
        self.bridge.accept = 4
        def open_carried(c, slot, action):
            moved = action(self.bridge.view)
            self.bridge.inventory["slots"][1]["count"] = 4        # what the box did not take
            self.bridge.inventory["totals"] = {STONE: 4}
            return moved, slot
        with patch.object(storage, "_open_carried", side_effect=open_carried), \
                patch.object(storage, "_ensure_index"), patch.object(storage, "find_in_warehouse", return_value=[]), \
                patch.object(storage, "_deposit_loose", return_value=4) as loose:
            result = storage.deposit(self.ctx, {STONE: 8})
        self.assertEqual(result["into_carried_shulkers"], {STONE: 4})
        loose.assert_called_once_with(self.ctx, STONE, 4)

    def test_same_job_no_spot_retry_recovers_before_replanning_restock(self):
        self.bridge.inventory.update(totals={}, empty_main_slots=20)
        with patch.object(storage, "_to_hotbar", return_value=0), \
                patch.object(storage, "_place_shulker", side_effect=SkillError("NO_SHULKER_SPOT", "move outside")):
            with self.assertRaises(SkillError) as stopped:
                storage._with_open_shulker(self.ctx, 0, lambda v: {}, source={"sub": 2, "slot": 5})
        self.assertEqual(stopped.exception.code, "NO_SHULKER_SPOT")
        self.assertEqual(storage._pending_shulker(self.ctx)["phase"], "carried")
        events = []
        def return_box(ctx, pending, slot):
            events.append("returned")
            self.bridge.inventory["slots"] = []
        def picks(_need):
            events.append("replanned")
            return [{"sub": 2, "slot": 5, "loose": False}]
        def fetch(*_args):
            self.bridge.inventory["totals"] = {STONE: 64}
            return {STONE: 64}
        with patch.object(storage, "_return_recovered_shulker", side_effect=return_box), \
                patch.object(storage, "_open_carried") as open_old_slot, patch.object(storage, "_ensure_index"), \
                patch.object(storage, "_warehouse_picks", side_effect=picks), \
                patch.object(storage, "_fetch_from_sub", side_effect=fetch), \
                patch.object(storage, "store_empty_boxes", return_value=0):
            result = storage.restock(self.ctx, {STONE: 64})
        open_old_slot.assert_not_called()
        self.assertEqual(events, ["returned", "replanned"])
        self.assertEqual(result["from_warehouse"], {STONE: 64})

    def test_deposit_selects_fresh_inventory_slot_after_recovery(self):
        self.pending("carried", source={"sub": 2, "slot": 5})
        def return_box(ctx, pending, slot):
            self.bridge.inventory["slots"] = [dict(BOX, slot=9, name="Another box"),
                                              {"id": STONE, "count": 64, "slot": 10}]
        with patch.object(storage, "_return_recovered_shulker", side_effect=return_box), \
                patch.object(storage, "_open_carried", return_value=({STONE: 64}, 9)) as opening:
            storage.deposit(self.ctx, {STONE: 64})
        self.assertEqual(opening.call_args.args[1], 9)
        self.assertIsNone(storage._pending_shulker(self.ctx))

    def test_part_of_one_stack_fetches_no_box(self):
        # No carried stack fits within the requested amount.
        self.bridge.inventory = {"slots": [{"id": STONE, "count": 54, "slot": 9}], "totals": {STONE: 54}}
        with patch.object(storage, "_open_carried") as carried, patch.object(storage, "_ensure_index") as index, \
                patch.object(storage, "_deposit_into_sub") as into_sub, \
                patch.object(storage, "_deposit_loose") as loose:
            result = storage.deposit(self.ctx, {STONE: 44})
        carried.assert_not_called(); index.assert_not_called(); into_sub.assert_not_called(); loose.assert_not_called()
        self.assertEqual(result, {"into_carried_shulkers": {}, "into_warehouse_shulkers": {}, "into_warehouse": {}})

    def test_amount_is_cut_to_whole_stacks(self):
        self.assertEqual(storage._storable({"slots": [{"id": STONE, "count": 64, "slot": 1},
                                                      {"id": STONE, "count": 30, "slot": 2}]}, STONE, 80), 64)
        self.assertEqual(storage._storable({"slots": [{"id": STONE, "count": 50, "slot": 1},
                                                      {"id": STONE, "count": 30, "slot": 2}]}, STONE, 40), 30)
        row = [{"sub": 1, "slot": 3, "loose": False, "shulker_contents": {STONE: 10}}]
        self.bridge.inventory = {"slots": [{"id": STONE, "count": 64, "slot": 9}, {"id": STONE, "count": 30, "slot": 10}],
                                 "totals": {STONE: 94}}
        with patch.object(storage, "_ensure_index"), patch.object(storage, "find_in_warehouse", return_value=row), \
                patch.object(storage, "_deposit_into_sub", return_value={STONE: 64}) as into_sub, \
                patch.object(storage, "_deposit_loose") as loose:
            storage.deposit(self.ctx, {STONE: 80})
        self.assertEqual(into_sub.call_args.args[3], {STONE: 0})
        loose.assert_not_called()

    def test_low_level_open_requires_replanning_instead_of_recovering_a_chosen_slot(self):
        self.pending("carried", source={"sub": 2, "slot": 5})
        with patch.object(storage, "recover_pending_shulker") as recovery, self.assertRaises(SkillError) as stopped:
            storage._with_open_shulker(self.ctx, 0, lambda v: {})
        self.assertIn("replan", stopped.exception.message)
        recovery.assert_not_called()
        self.assertEqual(self.bridge.calls, [])

    def test_building_box_transfer_skips_filled_boxes(self):
        view = box_view(stone=0)
        view["items"] = [dict(BOX, slot=0, player_inv=False), dict(BOX, slot=1, contents={}, player_inv=False)]
        self.bridge.view = view
        with patch.object(storage, "_move") as move:
            storage._take_from(self.ctx, view, {BOX["id"]: 1})
        move.assert_called_once_with(self.ctx, 1, 27)

    def test_cancel_does_not_mine_but_leaves_durable_box_record(self):
        self.bridge.view = box_view()
        def place(ctx, _slot):
            storage._save_shulker(ctx, phase="placed", pos=[10, 103, 10], stand=[10.5, 100, 10.5])
            return (10, 103, 10)
        def cancel(_view):
            self.ctx.cancel_event.set()
        with patch.object(storage, "_to_hotbar", return_value=0), patch.object(storage, "_place_shulker", side_effect=place), \
                patch.object(storage, "_open_placed", return_value=box_view()), patch.object(storage, "_break_and_collect") as mine:
            with self.assertRaises(JobCancelled):
                storage._with_open_shulker(self.ctx, 0, cancel, source={"sub": 2, "slot": 5})
        mine.assert_not_called()
        pending = storage._pending_shulker(self.ctx)
        self.assertEqual(pending["pos"], [10, 103, 10])
        self.assertEqual(pending["source"], {"sub": 2, "slot": 5})
        self.assertEqual(pending["phase"], "open")

    def test_placement_intent_is_saved_before_use_block(self):
        self.pending("carried")
        original = self.ctx.call
        def call(method, **params):
            if method == "use_block":
                self.ctx.cancel_event.set()
                raise JobCancelled()
            return original(method, **params)
        with patch.object(storage, "_find_spot", return_value=((10, 103, 10), None)), patch.object(self.ctx, "call", side_effect=call):
            with self.assertRaises(JobCancelled):
                storage._place_shulker(self.ctx, 0)
        self.assertEqual(storage._pending_shulker(self.ctx)["phase"], "placing")
        self.assertEqual(storage._pending_shulker(self.ctx)["pos"], [10, 103, 10])

    def test_unconfirmed_transfer_does_not_rewrite_identity_or_cleanup(self):
        self.bridge.view = box_view()
        def place(ctx, _slot):
            storage._save_shulker(ctx, phase="placed", pos=[10, 103, 10], stand=[10.5, 100, 10.5])
            return (10, 103, 10)
        def uncertain(_view):
            self.bridge.view = box_view(stone=99)
            raise BridgeError("ACTION_UNCONFIRMED", "lost reply")
        with patch.object(storage, "_to_hotbar", return_value=0), patch.object(storage, "_place_shulker", side_effect=place), \
                patch.object(storage, "_open_placed", return_value=box_view()), patch.object(storage, "_break_and_collect") as mine:
            with self.assertRaises(BridgeError):
                storage._with_open_shulker(self.ctx, 0, uncertain)
        mine.assert_not_called()
        self.assertEqual(storage._pending_shulker(self.ctx)["box"]["contents"], {STONE: 10})
        self.assertFalse(any(m == "container_close" for m, _ in self.bridge.calls))

    def test_changed_container_id_cannot_rewrite_box_identity(self):
        self.pending("open", container_id=7)
        view = box_view(stone=99)
        view["container_id"] = 8
        with self.assertRaises(SkillError):
            storage._remember_shulker_view(self.ctx, view)
        self.assertEqual(storage._pending_shulker(self.ctx)["box"]["contents"], {STONE: 10})

    def test_dyed_and_custom_named_boxes_bind_the_real_screen_title(self):
        cases = (("white_shulker_box", "White Shulker Box", "Shulker Box"),
                 ("red_shulker_box", "Red Shulker Box", "Shulker Box"),
                 ("blue_shulker_box", "Workshop supplies", "Workshop supplies"))
        for block, item_name, title in cases:
            with self.subTest(block=block, title=title):
                box = dict(BOX, id="minecraft:" + block, name=item_name)
                self.bridge.inventory["slots"] = [box]
                self.bridge.block_id = box["id"]
                self.bridge.view = dict(box_view(), title=title)
                def place(ctx, _slot):
                    storage._save_shulker(ctx, phase="placed", pos=[10, 103, 10], stand=[10.5, 100, 10.5])
                    return (10, 103, 10)
                def action(_view):
                    self.assertEqual(storage._pending_shulker(self.ctx)["container_title"], title)
                    self.assertEqual(storage._pending_shulker(self.ctx)["box"]["name"], item_name)
                    return "completed"
                with patch.object(storage, "_to_hotbar", return_value=0), \
                        patch.object(storage, "_place_shulker", side_effect=place), \
                        patch.object(storage, "_open_placed", return_value=self.bridge.view), \
                        patch.object(storage, "_break_and_collect", return_value=0):
                    self.assertEqual(storage._with_open_shulker(self.ctx, 0, action), ("completed", 0))
                self.assertIsNone(storage._pending_shulker(self.ctx))

    def test_dyed_and_named_box_recovery_works_before_or_after_first_open(self):
        cases = (("white_shulker_box", "White Shulker Box", "Shulker Box"),
                 ("red_shulker_box", "Red Shulker Box", "Shulker Box"),
                 ("blue_shulker_box", "Workshop supplies", "Workshop supplies"))
        for block, item_name, title in cases:
            for phase in ("placed", "open"):
                with self.subTest(block=block, phase=phase):
                    box = dict(BOX, id="minecraft:" + block, name=item_name)
                    changes = {"box": storage._box_identity(box)}
                    if phase == "open":
                        changes["container_title"] = title
                    self.pending(phase, **changes)
                    view = dict(box_view(), title=title, container_id=11)
                    with patch.object(storage, "_block_at", return_value=box["id"]), \
                            patch.object(storage, "_open_placed", return_value=view), \
                            patch.object(storage, "_break_and_collect", return_value=0) as mine:
                        storage.recover_pending_shulker(self.ctx)
                    mine.assert_called_once()
                    self.assertIsNone(storage._pending_shulker(self.ctx))

    def test_changed_screen_title_is_rejected_without_adopting_new_identity(self):
        self.pending("open", container_title="Workshop supplies")
        with self.assertRaises(SkillError):
            storage._remember_shulker_view(self.ctx, box_view())
        self.assertEqual(storage._pending_shulker(self.ctx)["container_title"], "Workshop supplies")
        with patch.object(storage, "_block_at", return_value=BOX["id"]), \
                patch.object(storage, "_open_placed", return_value=box_view()), \
                patch.object(storage, "_break_and_collect") as mine, self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        mine.assert_not_called()

    def test_first_open_requires_original_contents_and_recorded_block(self):
        self.pending()
        with self.assertRaises(SkillError):
            storage._remember_shulker_view(self.ctx, box_view(stone=99))
        self.assertNotIn("container_title", storage._pending_shulker(self.ctx))
        self.bridge.block_id = "minecraft:chest"
        with self.assertRaises(SkillError):
            storage._remember_shulker_view(self.ctx, box_view())
        self.assertNotIn("container_title", storage._pending_shulker(self.ctx))

    def test_new_context_recovers_matching_placed_box_before_new_work(self):
        self.pending()
        resumed = FastCtx(self.store.create_job("test", {}), self.store, self.bridge)
        with patch.object(storage, "_block_at", return_value=BOX["id"]), \
                patch.object(storage, "_open_placed", return_value=box_view()), \
                patch.object(storage, "_break_and_collect", return_value=0) as mine:
            storage.recover_pending_shulker(resumed)
        mine.assert_called_once_with(resumed, [10, 103, 10])
        self.assertIsNone(storage._pending_shulker(resumed))

    def test_changed_world_never_recovers_or_mines(self):
        self.pending()
        self.bridge.status["server"] = "different"
        with patch.object(storage, "_break_and_collect") as mine, self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        mine.assert_not_called()
        self.assertIsNotNone(storage._pending_shulker(self.ctx))

    def test_replaced_block_never_gets_mined(self):
        self.pending()
        with patch.object(storage, "_block_at", return_value="minecraft:diamond_block"), \
                patch.object(storage, "_break_and_collect") as mine, self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        mine.assert_not_called()
        self.assertIsNotNone(storage._pending_shulker(self.ctx))

    def test_same_color_box_with_changed_contents_is_not_mined(self):
        self.pending()
        with patch.object(storage, "_block_at", return_value=BOX["id"]), \
                patch.object(storage, "_open_placed", return_value=box_view(stone=11)), \
                patch.object(storage, "_break_and_collect") as mine, self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        mine.assert_not_called()

    def test_busy_cursor_blocks_recovery_without_closing_it(self):
        self.pending()
        self.bridge.view = box_view(carried={"id": STONE, "count": 64})
        with self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        self.assertFalse(any(m == "container_close" for m, _ in self.bridge.calls))

    def test_already_picked_up_box_is_reconciled_without_mining_again(self):
        self.pending("collecting")
        with patch.object(storage, "_block_at", return_value="minecraft:air"), \
                patch.object(storage, "_break_and_collect") as mine, patch.object(storage, "collect_items") as collect:
            storage.recover_pending_shulker(self.ctx)
        mine.assert_not_called()
        collect.assert_not_called()
        self.assertIsNone(storage._pending_shulker(self.ctx))

    def test_mining_records_pickup_intent_before_break_and_confirms_identity(self):
        self.pending()
        self.bridge.inventory["slots"] = []
        original = self.ctx.call
        def call(method, **params):
            if method == "break_block":
                pending = storage._pending_shulker(self.ctx)
                self.assertEqual(pending["phase"], "collecting")
                self.assertEqual(pending["before_pickup"], [])
                self.bridge.inventory["slots"] = [dict(BOX, slot=5)]
                return {}
            if method == "task":
                return {"state": "done"}
            return original(method, **params)
        with patch.object(storage, "_find_tool", return_value=None), \
                patch.object(storage, "_block_at", return_value=BOX["id"]), patch.object(self.ctx, "call", side_effect=call):
            slot = storage._break_and_collect(self.ctx, [10, 103, 10])
        self.assertEqual(slot, 5)
        self.assertEqual(storage._pending_shulker(self.ctx)["phase"], "recovered")

    def test_cancelled_recovery_does_not_issue_commands(self):
        self.pending()
        self.ctx.cancel_event.set()
        with self.assertRaises(JobCancelled):
            storage.recover_pending_shulker(self.ctx)
        self.assertEqual(self.bridge.calls, [])
        self.assertIsNotNone(storage._pending_shulker(self.ctx))

    def test_wrong_picked_up_box_does_not_clear_record(self):
        self.pending("collecting")
        self.bridge.inventory["slots"][0]["contents"] = {"minecraft:tnt": 64}
        with patch.object(storage, "_block_at", return_value="minecraft:air"), \
                patch.object(storage, "collect_items"), self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        self.assertIsNotNone(storage._pending_shulker(self.ctx))

    def test_recovery_returns_box_to_recorded_source(self):
        self.pending("recovered", source={"sub": 2, "slot": 5})
        v = box_view(stone=0)
        v["items"] = [dict(BOX, slot=54, player_inv=True)]
        def moved(_ctx, src, dst):
            self.bridge.view = dict(v, items=[dict(BOX, slot=dst, player_inv=False)])
        with patch.object(storage, "open_sub", return_value=v) as open_sub, patch.object(storage, "_move", side_effect=moved) as move:
            storage.recover_pending_shulker(self.ctx)
        open_sub.assert_called_once_with(self.ctx, 2)
        move.assert_called_once_with(self.ctx, 54, 5)
        self.assertIsNone(storage._pending_shulker(self.ctx))

    def _return_to(self, source, box, sub_slots=None):
        """Recover a box whose last confirmed contents are `box`; returns the sub-warehouse it went to."""
        item = dict(BOX, contents=box)
        self.bridge.inventory["slots"] = [copy.deepcopy(item)]
        self.pending("recovered", source=source, box=storage._box_identity(item))
        v = box_view(stone=0)
        v["items"] = [dict(item, slot=54, player_inv=True)]
        def moved(_ctx, src, dst):
            self.bridge.view = dict(v, items=[dict(item, slot=dst, player_inv=False)])
        env = (type("S", (), {"empty_box_sub": 6})(),
               type("W", (), {"warehouse_subs": lambda s: {n: {"slots": 54} for n in (1, 2, 6)},
                              "warehouse_rows": lambda s: [{"sub": 2, "slot": i} for i in range(sub_slots or 0)]})())
        with patch.object(storage, "ENV", env), patch.object(storage, "open_sub", return_value=v) as open_sub, \
                patch.object(storage, "_move", side_effect=moved):
            storage.recover_pending_shulker(self.ctx)
        self.assertIsNone(storage._pending_shulker(self.ctx))
        return open_sub.call_args[0][1]

    def test_recovered_empty_box_goes_to_the_empty_box_sub_warehouse(self):
        self.assertEqual(self._return_to({"sub": 2, "slot": 5}, {}), 6)

    def test_recovered_filled_box_never_goes_to_the_empty_box_sub_warehouse(self):
        # packing #6's own loose stacks: interrupted, the half-filled box goes where packing sends it
        self.assertEqual(self._return_to({"sub": 6, "slot": None}, {STONE: 10}, sub_slots=10), 1)

    def test_unconfirmed_return_keeps_pending_record(self):
        self.pending("recovered", source={"sub": 2, "slot": 5})
        v = box_view(stone=0)
        v["items"] = [dict(BOX, slot=54, player_inv=True)]
        self.bridge.view = v
        with patch.object(storage, "open_sub", return_value=v), patch.object(storage, "_move"), self.assertRaises(SkillError):
            storage.recover_pending_shulker(self.ctx)
        self.assertEqual(storage._pending_shulker(self.ctx)["phase"], "returning")

    def test_return_already_completed_before_restart_is_not_repeated(self):
        self.pending("returning", source={"sub": 2, "slot": 5}, return_slot=5)
        v = box_view(stone=0)
        v["items"] = [dict(BOX, slot=5, player_inv=False)]
        with patch.object(storage, "open_sub", return_value=v), patch.object(storage, "_move") as move:
            storage.recover_pending_shulker(self.ctx)
        move.assert_not_called()
        self.assertIsNone(storage._pending_shulker(self.ctx))


if __name__ == "__main__":
    unittest.main()
