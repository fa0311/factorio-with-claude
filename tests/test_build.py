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

    def test_split_keeps_order_and_covers_everything(self):
        todo = list(range(20))
        parts = build.split(todo, [1] * 20, 3)
        self.assertEqual(sum(parts, []), todo)
        self.assertEqual(len(parts), 3)

    def test_tour_visits_every_stop_once(self):
        stops = [(i * 3.0, (i * 7) % 5) for i in range(10)]
        self.assertEqual(sorted(build.tour((0, 0), stops)), sorted(stops))
        self.assertEqual(sorted(build.tour((0, 0), stops[:4], (50, 0))), sorted(stops[:4]))


if __name__ == "__main__":
    unittest.main()
