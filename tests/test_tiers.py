"""agent/layout.py tiers: a saved plan names the best researched tier, keeps what stands."""
import json
import unittest

from agent import layout
from agent.layout import Plan
from tests.fakes import FakeWorld, Sandbox

ON = {"fast-transport-belt", "fast-underground-belt", "fast-splitter", "fast-inserter", "steel-furnace",
      "assembling-machine-2", "medium-electric-pole"}


class Best(unittest.TestCase):
    def test_best_is_the_highest_enabled_tier_never_lower(self):
        self.assertEqual(layout.best("transport-belt", ON), "fast-transport-belt")
        self.assertEqual(layout.best("assembling-machine-1", ON), "assembling-machine-2")
        self.assertEqual(layout.best("assembling-machine-3", ON), "assembling-machine-3")
        self.assertEqual(layout.best("long-handed-inserter", ON), "long-handed-inserter")
        self.assertEqual(layout.best("stone-furnace", set()), "stone-furnace")

    def test_what_stands_is_kept_unless_the_plan_asks_more(self):
        self.assertEqual(layout.tier_for("transport-belt", "transport-belt", ON), "transport-belt")
        self.assertEqual(layout.tier_for("transport-belt", "fast-transport-belt", ON), "fast-transport-belt")
        self.assertEqual(layout.tier_for("fast-inserter", "inserter", ON), "fast-inserter")
        self.assertEqual(layout.tier_for("inserter", "iron-chest", ON), "fast-inserter")
        self.assertEqual(layout.tier_for("inserter", None, ON), "fast-inserter")
        # the builder cannot upgrade a small pole in place: a standing one stays, whatever is asked
        self.assertEqual(layout.tier_for("medium-electric-pole", "small-electric-pole", ON), "small-electric-pole")


class Save(unittest.TestCase):
    @staticmethod
    def world():
        world = FakeWorld(solid={(0, 0): "transport-belt", (5, 0): "underground-belt"})
        world.db.executescript("create table recipe(name text primary key, category text, seconds real, enabled int);")
        world.db.executemany("insert into recipe values (?, 'crafting', 1, 1)", [(n,) for n in ON])
        return world

    def lay(self, p):
        p.add("transport-belt", 0, 0, dir="east")        # stands
        p.add("transport-belt", 1, 0, dir="east")
        p.add("underground-belt", 2, 0, dir="east", ug="input")
        p.add("underground-belt", 4, 0, dir="east", ug="output")
        p.add("underground-belt", 5, 0, dir="east", ug="input")   # the entrance stands, its exit is new
        p.add("underground-belt", 8, 0, dir="east", ug="output")
        p.add("stone-furnace", 0, 3)                     # the generator sizes by its tier: left alone
        p.add("small-electric-pole", 3, 3)
        p.add("inserter", 4, 3, drop="east")
        p.add("assembling-machine-1", 6, 3, recipe="iron-gear-wheel")

    def test_save_upgrades_assemblers_only(self):
        """Belts, inserters and poles are chosen by need (the generator); assemblers get the best."""
        with Sandbox(self.world()) as box:
            p = Plan("tiers")
            self.lay(p)
            p.save()
            items = [e["item"] for e in json.loads((box.plans / "tiers.json").read_text())["entities"]]
        self.assertEqual(items, ["transport-belt", "transport-belt", "underground-belt", "underground-belt",
                                 "underground-belt", "underground-belt", "stone-furnace", "small-electric-pole",
                                 "inserter", "assembling-machine-2"])

    def test_forced_entities_get_the_best_tier_and_undergrounds_pair(self):
        with Sandbox(self.world()):
            p = Plan("tiers")
            self.lay(p)
            p.apply_tiers(force=lambda e: e["y"] < 1)        # the belt line: its flow needs a fast belt
        self.assertEqual([e["item"] for e in p.entities[:6]],
                         ["fast-transport-belt"] * 2 + ["fast-underground-belt"] * 4)

    def test_no_recipe_table_no_change(self):
        with Sandbox() as box:
            p = Plan("plain")
            p.add("inserter", 0, 0, drop="east")
            p.save()
            self.assertEqual(json.loads((box.plans / "plain.json").read_text())["entities"][0]["item"], "inserter")

    def test_another_tier_of_another_plan_is_the_same_pole(self):
        with Sandbox() as box:
            box.plan_file("other", [{"item": "medium-electric-pole", "x": 0.5, "y": 0.5}])
            p = Plan("mine")
            self.assertTrue(p.add("small-electric-pole", 0, 0))
            self.assertEqual(p.problems, [])


if __name__ == "__main__":
    unittest.main()
