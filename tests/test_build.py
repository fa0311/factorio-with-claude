"""agent/build.py: the shopping list (Kit), crafting order, standing spots and the orders."""
import math
import unittest
from unittest import mock

from agent import build

DEPOTS = [{"item": "iron-plate", "chest": [0.5, 0.5], "stand": [0.5, 2.5]},
          {"item": "copper-plate", "chest": [3.5, 0.5], "stand": [3.5, 2.5]},
          {"item": "electronic-circuit", "chest": [40.5, 0.5], "stand": [40.5, 2.5]}]


def recipe(ingredients, makes=1, enabled=True, categories=("crafting",)):
    return {"enabled": enabled, "categories": list(categories), "ingredients": [list(i) for i in ingredients],
            "makes": makes}


RECIPES = {
    "iron-plate": recipe([], categories=("smelting",)),
    "copper-plate": recipe([], categories=("smelting",)),
    "iron-gear-wheel": recipe([("iron-plate", 2)]),
    "copper-cable": recipe([("copper-plate", 1)], makes=2),
    "electronic-circuit": recipe([("iron-plate", 1), ("copper-cable", 3)]),
    "inserter": recipe([("electronic-circuit", 1), ("iron-gear-wheel", 1), ("iron-plate", 1)]),
    "long-handed-inserter": recipe([("inserter", 1), ("iron-gear-wheel", 1), ("iron-plate", 1)]),
    "transport-belt": recipe([("iron-gear-wheel", 1), ("iron-plate", 1)], makes=2),
    "firearm-magazine": recipe([("iron-plate", 4)]),
    "gun-turret": recipe([("iron-gear-wheel", 10), ("copper-plate", 10), ("iron-plate", 20)]),
    "fast-inserter": recipe([("inserter", 1), ("electronic-circuit", 2), ("iron-plate", 2)], enabled=False),
}


def stock(*chests):
    return build.Stock({"stock": list(chests) + [{}] * (len(DEPOTS) - len(chests)), "recipes": RECIPES})


class KitTest(unittest.TestCase):
    def test_takes_what_the_depot_holds(self):
        kit = build.Kit(stock({"iron-plate": 10}))
        self.assertIsNone(kit.add({"item": "iron-gear-wheel"}))
        self.assertEqual(kit.takes[(0, "iron-plate")], 2)
        self.assertEqual(kit.crafts["iron-gear-wheel"], 1)

    def test_prefers_finished_items(self):
        kit = build.Kit(stock({"iron-plate": 10}, {}, {"electronic-circuit": 5}))
        self.assertIsNone(kit.add({"item": "inserter"}))
        self.assertEqual(kit.takes[(2, "electronic-circuit")], 1)
        self.assertNotIn("copper-cable", kit.crafts)

    def test_two_belts_from_one_craft(self):
        kit = build.Kit(stock({"iron-plate": 10}))
        kit.add({"item": "transport-belt"})
        kit.add({"item": "transport-belt"})
        self.assertEqual(kit.crafts["transport-belt"], 1)
        self.assertEqual(kit.need["transport-belt"], 2)

    def test_shortage_reserves_nothing(self):
        s = stock({"iron-plate": 3})
        kit = build.Kit(s)
        problem = kit.add({"item": "gun-turret", "put": {"firearm-magazine": 10}})
        self.assertIn("short of", problem)
        self.assertEqual(s.chests[0]["iron-plate"], 3)
        self.assertFalse(kit.takes)
        self.assertFalse(kit.crafts)
        self.assertFalse(kit.need)

    def test_unresearched_recipe(self):
        kit = build.Kit(stock({"iron-plate": 100, }, {"copper-plate": 100}))
        self.assertIn("not researched", kit.add({"item": "fast-inserter"}))

    def test_put_items_are_paid_for(self):
        kit = build.Kit(stock({"iron-plate": 200}, {"copper-plate": 10}))
        self.assertIsNone(kit.add({"item": "gun-turret", "put": {"firearm-magazine": 10}}))
        self.assertEqual(kit.need["firearm-magazine"], 10)
        self.assertEqual(kit.takes[(0, "iron-plate")], 20 + 20 + 40)

    def test_adjusting_a_standing_entity_costs_nothing(self):
        kit = build.Kit(stock())
        self.assertIsNone(kit.add({"item": "inserter", "_adjust": True}))
        self.assertFalse(kit.takes)

    def test_crafts_come_ingredients_first(self):
        kit = build.Kit(stock({"iron-plate": 100}, {"copper-plate": 100}))
        for item in ("long-handed-inserter", "inserter", "transport-belt"):
            self.assertIsNone(kit.add({"item": item}))
        order = [r for r, _ in kit.ordered_crafts()]
        for before, after in [("copper-cable", "electronic-circuit"), ("electronic-circuit", "inserter"),
                              ("iron-gear-wheel", "inserter"), ("inserter", "long-handed-inserter"),
                              ("iron-gear-wheel", "transport-belt")]:
            self.assertLess(order.index(before), order.index(after), order)
        # Every inserter is crafted explicitly: one to place and one inside the long-handed one.
        self.assertEqual(dict(kit.ordered_crafts())["inserter"], 2)


class OrdersTest(unittest.TestCase):
    def setUp(self):
        self.depots = mock.patch.object(build, "DEPOTS", DEPOTS)
        self.depots.start()

    def tearDown(self):
        self.depots.stop()

    def job(self, ents, chests):
        plan = {"entities": ents}
        info = {"entities": [{"box": [-0.4, -0.4, 0.4, 0.4]} for _ in ents], "obstacles": [],
                "stock": chests, "recipes": RECIPES}
        jobs, left = build.arrange(plan, info, build.Stock(info), workers=1, partial=True)
        return plan, info, jobs, left

    def test_fetch_then_craft_then_place(self):
        ents = [{"item": "inserter", "x": 20.5 + i, "y": 10.5, "drop": "north"} for i in range(3)]
        plan, info, jobs, left = self.job(ents, [{"iron-plate": 50}, {"copper-plate": 50}, {}])
        self.assertEqual(left, 0)
        (part, kit, cmds), = jobs
        kinds = [c["type"] for c in cmds]
        last_take = max(i for i, k in enumerate(kinds) if k == "take")
        first_craft = kinds.index("craft")
        first_place = kinds.index("place")
        self.assertLess(last_take, first_craft)
        self.assertLess(first_craft, first_place)
        crafted = [c["recipe"] for c in cmds if c["type"] == "craft"]
        self.assertLess(crafted.index("copper-cable"), crafted.index("electronic-circuit"))
        self.assertLess(crafted.index("electronic-circuit"), crafted.index("inserter"))
        self.assertEqual(sum(1 for c in cmds if c["type"] == "place"), 3)
        # Every take is done standing next to its chest.
        at = None
        for c in cmds:
            if c["type"] == "walk":
                at = (c["x"], c["y"])
            elif c["type"] in ("take", "place"):
                self.assertLessEqual(math.dist(at, (c["x"], c["y"])), 10, c)

    def test_partial_build_stops_at_the_first_unaffordable(self):
        ents = [{"item": "wooden-chest", "x": 20.5 + i, "y": 10.5} for i in range(3)]
        RECIPES["wooden-chest"] = recipe([("wood", 2)])
        try:
            plan, info, jobs, left = self.job(ents, [{"wooden-chest": 2}, {}, {}])
        finally:
            del RECIPES["wooden-chest"]
        self.assertEqual(left, 1)
        self.assertEqual(sum(len(part) for part, _, _ in jobs), 2)

    def test_no_stand_on_a_footprint(self):
        ents = [{"item": "inserter", "x": 20.5, "y": 10.5, "drop": "north"}]
        plan, info, jobs, left = self.job(ents, [{"iron-plate": 50}, {"copper-plate": 50}, {}])
        (part, kit, cmds), = jobs
        walk = [c for c in cmds if c["type"] == "walk"][-1]
        self.assertGreaterEqual(build._gap(walk["x"], walk["y"], (20.1, 10.1, 20.9, 10.9)), build.CLEARANCE)

    def dense_block(self):
        """rocket-oil's refinery (2026-12-20): 5x5 machines in a row with one-tile alleys, belts
        on every free row around them. No spot keeps CLEARANCE from everything there."""
        ents, boxes = [], []
        for k in range(-3, 4):                       # refineries 6 tiles apart: one-tile alleys
            ents.append({"item": "oil-refinery", "x": 170.5 + 6 * k, "y": 63.5})
            boxes.append([-2.2, -2.2, 2.2, 2.2])
        for y in (60.5, 66.5):                       # pipes (solid) one tile off the machines
            for x in range(150, 192):
                ents.append({"item": "pipe", "x": x + 0.5, "y": y})
                boxes.append([-0.3, -0.3, 0.3, 0.3])
        for y in (59.5, 67.5):                       # belts (walked over) beyond the pipes
            for x in range(150, 192):
                ents.append({"item": "transport-belt", "x": x + 0.5, "y": y})
                boxes.append([-0.4, -0.4, 0.4, 0.4])
        for y in [58.5 - k for k in range(9)] + [68.5 + k for k in range(9)]:   # walls of pipes beyond
            for x in range(150, 192):
                ents.append({"item": "pipe", "x": x + 0.5, "y": y})
                boxes.append([-0.3, -0.3, 0.3, 0.3])
        plan = {"entities": ents}
        info = {"entities": [{"box": b, "solid": e["item"] != "transport-belt"} for e, b in zip(ents, boxes)],
                "obstacles": []}
        return plan, info

    def test_a_dense_block_still_has_a_stand(self):
        plan, info = self.dense_block()
        todo = [3]                                   # the middle refinery at 170.5,63.5
        spots = build.stands(plan, info, todo)
        spot, ent = spots[3], plan["entities"][3]
        self.assertLessEqual(math.dist(spot, (ent["x"], ent["y"])) + 0.7, 10)   # walk tolerance inside reach
        for e, r in zip(plan["entities"], info["entities"]):
            b = (e["x"] + r["box"][0], e["y"] + r["box"][1], e["x"] + r["box"][2], e["y"] + r["box"][3])
            if r["solid"]:
                self.assertGreaterEqual(build._gap(*spot, b), build.NARROW_CLEARANCE, e)

    def test_the_old_rule_finds_no_stand_there(self):
        # The failure itself: belts counted as walls and the roomy rule only.
        plan, info = self.dense_block()
        for r in info["entities"]:
            r["solid"] = True
        with mock.patch.object(build, "NARROW_CLEARANCE", build.CLEARANCE), mock.patch.object(build, "STRETCH", build.REACH):
            with self.assertRaises(SystemExit):
                build.stands(plan, info, [3])

    def test_belts_to_come_are_stood_on(self):
        # A belt is walked over: a spot on a planned belt is free, a spot on a planned pipe is not.
        plan = {"entities": [{"item": "transport-belt", "x": 0.5, "y": 0.5}]}
        info = {"entities": [{"box": [-0.4, -0.4, 0.4, 0.4], "solid": False}], "obstacles": []}
        self.assertEqual(build.stands(plan, info, [0])[0], (0.5, 0.5))

    def test_a_far_entity_gets_a_walk_into_reach(self):
        # coal-nw-export's splitters (2026-12-20): the walk to the stand stopped 7 tiles short
        # (crew.lua BOXED) and the place failed "too far". Each entity further than BOXED_SAFE
        # from its stand is walked into build reach first; a near one is not.
        ents = [{"item": "inserter", "x": 20.5, "y": 10.5, "drop": "north"},
                {"item": "inserter", "x": 26.5, "y": 10.5, "drop": "north"}]
        plan, info, jobs, left = self.job(ents, [{"iron-plate": 50}, {"copper-plate": 50}, {}])
        (part, kit, cmds), = jobs
        stand = None
        for k, c in enumerate(cmds):
            if c["type"] == "walk" and c["radius"] == 0.3:
                stand = (c["x"], c["y"])
            if c["type"] == "place":
                d = math.dist(stand, (c["x"], c["y"]))
                before = cmds[k - 1]
                reach_walk = before["type"] == "walk" and (before["x"], before["y"]) == (c["x"], c["y"])
                self.assertEqual(reach_walk, d > build.BOXED_SAFE, (c, stand))
                if reach_walk:
                    self.assertLessEqual(before["radius"] + 0.4, 10)

    def test_split_keeps_order_and_covers_everything(self):
        todo = list(range(20))
        parts = build.split(todo, [1] * 20, 3)
        self.assertEqual(sum(parts, []), todo)
        self.assertEqual(len(parts), 3)

    def test_tour_visits_every_stop_once(self):
        stops = [(i * 3.0, (i * 7) % 5) for i in range(10)]
        self.assertEqual(sorted(build.tour((0, 0), stops)), sorted(stops))
        self.assertEqual(sorted(build.tour((0, 0), stops[:4], (50, 0))), sorted(stops[:4]))


class DepotsTest(unittest.TestCase):
    """config/depots.json is read again when it changes, in place (assault imported the list)."""

    def setUp(self):
        import json, tempfile
        from pathlib import Path
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-depots-"))
        self.file = self.dir / "depots.json"
        self.file.write_text(json.dumps(DEPOTS[:1]))
        self.own = list(DEPOTS[:1])
        self.patches = [mock.patch.object(build, "DEPOTS_FILE", self.file),
                        mock.patch.object(build, "DEPOTS", self.own),
                        mock.patch.object(build, "_DEPOTS_LIST", self.own),
                        mock.patch.object(build, "_depots_stamp", self.file.stat().st_mtime)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def touch(self, text):
        import os
        self.file.write_text(text)
        st = self.file.stat()
        os.utime(self.file, (st.st_atime, st.st_mtime + 5))

    def test_a_changed_file_is_read_again_in_place(self):
        import json
        self.touch(json.dumps(DEPOTS))
        self.assertIs(build.refresh_depots(), self.own)
        self.assertEqual(self.own, DEPOTS)

    def test_a_half_written_file_keeps_the_old_list(self):
        self.touch("[{")
        build.refresh_depots()
        self.assertEqual(self.own, DEPOTS[:1])

    def test_survey_reloads_before_sending_the_chests(self):
        import json
        self.touch(json.dumps(DEPOTS))
        sent = []
        with mock.patch.object(build, "lua_json", lambda code: sent.append(code) or {}):
            build.survey({"entities": []})
        self.assertIn("40.5", sent[0])


class SurveyLuaTest(unittest.TestCase):
    def test_obstacles_only_around_entities_still_to_build(self):
        sent = []
        with mock.patch.object(build, "lua_json", lambda code: sent.append(code) or {}):
            build.survey({"entities": []})
        code = sent[0]
        grow = code.index("x1, y1 = math.min(x1, ent.x)")
        self.assertIn("if not r.exists or r.rotate or r.recipe then", code[grow - 200:grow])


class ScrapTest(unittest.TestCase):
    """An area scrap keeps what a plan wants on its spot (any tier) and takes what is in the way."""

    def setUp(self):
        import json, tempfile
        from pathlib import Path
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-scrap-"))
        (self.dir / "plans").mkdir()
        (self.dir / "config").mkdir()
        (self.dir / "plans" / "a.json").write_text(json.dumps({"entities": [
            {"item": "inserter", "x": 1.5, "y": 1.5},
            {"item": "transport-belt", "x": 2.5, "y": 1.5},
            {"item": "rail", "entity": "straight-rail", "x": 10, "y": 10},
            {"item": "small-electric-pole", "x": 13.5, "y": -8.5}]}))
        (self.dir / "plans" / "b.json").write_text(json.dumps({"entities": [
            {"item": "assembling-machine-1", "x": 2.5, "y": 1.5}]}))
        (self.dir / "config" / "depots.json").write_text(json.dumps([
            {"item": "iron-plate", "chest": [1.5, 1.5], "stand": [1.5, 3.5]},
            {"item": "coal", "chest": [5.5, 5.5], "stand": [5.5, 7.5]}]))
        (self.dir / "config" / "roster.json").write_text(json.dumps(
            {"w": {"job": [{"type": "take", "x": 6.5, "y": 6.5}]}}))
        self.patch = mock.patch.object(build, "ROOT", self.dir)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_other_tiers_of_the_planned_entity_stay(self):
        spots = build.protected()
        self.assertTrue(build.kept(spots, "fast-transport-belt", 2.5, 1.5))
        self.assertTrue(build.kept(spots, "assembling-machine-2", 2.5, 1.5))   # plan b
        self.assertTrue(build.kept(spots, "straight-rail", 10, 10))
        self.assertTrue(build.kept(spots, "curved-rail-a", 10, 10))

    def test_another_kind_on_a_plan_spot_goes(self):
        spots = build.protected()
        self.assertFalse(build.kept(spots, "wooden-chest", 13.5, -8.5))
        self.assertFalse(build.kept(spots, "stone-furnace", 2.5, 1.5))
        self.assertFalse(build.kept(spots, "pipe", 10, 10))
        self.assertFalse(build.kept(spots, "inserter", 30.5, 30.5))     # on no spot at all

    def test_depot_and_roster_chests_keep_anything(self):
        spots = build.protected()
        self.assertTrue(build.kept(spots, "wooden-chest", 1.5, 1.5))    # a depot over a plan's inserter spot
        self.assertTrue(build.kept(spots, "iron-chest", 5.5, 5.5))
        self.assertTrue(build.kept(spots, "assembling-machine-3", 6.5, 6.5))

    def test_scrap_lists_only_what_is_in_the_way(self):
        found = [{"name": "fast-inserter", "x": 2.5, "y": 1.5, "by": ""},
                 {"name": "wooden-chest", "x": 2.5, "y": 1.5, "by": ""},
                 {"name": "transport-belt", "x": 2.5, "y": 1.5, "by": ""}]
        out = []
        with mock.patch.object(build, "lua_json", lambda code: found), \
                mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(build.scrap(0, 0, 20, 20, dry=True), [])
        self.assertTrue(out[0].startswith("scrapping 2 of 3"))
        self.assertIn("wooden-chest", "".join(out))
        self.assertNotIn("transport-belt", "".join(out[1:]))


if __name__ == "__main__":
    unittest.main()
