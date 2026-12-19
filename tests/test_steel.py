"""agent.steel on a synthetic map: sizes from proportions, the steel lane after an expand array,
the demand share. No game, no world.db, no runtime/ or config/ (everything patched)."""
import json
import unittest
from unittest import mock

from agent import expand, steel
from agent.layout import Plan
from tests.fakes import FakeWorld, Sandbox


class FakeGame:
    """Factorio 2.1 base rates as plain numbers."""
    mining_bonus = 0

    def __init__(self):
        self.recipes = {
            "steel-plate": {"seconds": 16, "in": {"iron-plate": 5}, "out": {"steel-plate": 1}},
            "iron-plate": {"seconds": 3.2, "in": {"iron-ore": 1}, "out": {"iron-plate": 1}},
            "iron-gear-wheel": {"seconds": 0.5, "in": {"iron-plate": 2}, "out": {"iron-gear-wheel": 1}},
            "steel-furnace": {"seconds": 3, "in": {"steel-plate": 6, "stone-brick": 10}, "out": {"steel-furnace": 1}},
        }

    def belt(self, item="transport-belt"):
        return 1800.0 if item == "fast-transport-belt" else 900.0

    def furnace(self, tier, product="iron-plate"):
        base = 3.75 if product == "steel-plate" else 18.75
        return base if tier == "stone-furnace" else 2 * base

    def ore_per(self, product="iron-plate"):
        return 5.0 if product == "steel-plate" else 1.0

    def coal(self, tier):
        return 0.0 if tier == "electric-furnace" else 1.35

    def inserter(self, item):
        return {"fast-inserter": 144.0, "long-handed-inserter": 72.0}.get(item, 50.4)

    def researched(self, tech):
        return tech == "advanced-material-processing"


class Sizes(unittest.TestCase):
    def test_furnaces_follow_the_plates(self):
        g = FakeGame()
        self.assertEqual(steel.furnaces_for(g, 675, "stone-furnace"), 36)    # x-chain-01's 675 plates
        self.assertEqual(steel.furnaces_for(g, 900, "steel-furnace"), 24)    # a full yellow belt
        self.assertEqual(steel.furnaces_for(g, 100, "stone-furnace"), 6)     # 5.3 -> 6: pairs

    def test_steel_lanes_keep_their_share(self):
        # a quarter of the iron lanes: 4 iron lanes so far, a new 4-lane array -> 2 steel lanes due
        self.assertEqual(steel.lanes_due(0.25, 4, 4, 0), 2)
        self.assertEqual(steel.lanes_due(0.25, 4, 4, 2), 0)
        self.assertEqual(steel.lanes_due(0.9, 2, 0, 0), 2)                   # never more than the array has
        self.assertEqual(steel.lanes_due(0.0, 3, 9, 1), 0)

    def test_depot_chests_hold_the_bill(self):
        g = FakeGame()
        with mock.patch.object(expand, "config", lambda: {"supply": {"margin": 1.5, "chests_max": 16}}):
            self.assertEqual(steel.depot_chests(g, 52, 5020, 16), 4)          # 5,020 steel / 1,600 a chest
            self.assertEqual(steel.depot_chests(g, 400, 0, 16), 5)            # 600/min through 144/min inserters
            self.assertEqual(steel.depot_chests(g, 10, 10 ** 6, 16), 16)      # capped


class Demand(unittest.TestCase):
    def test_share_and_target_scale_with_income(self):
        g = FakeGame()
        w = FakeWorld()
        with Sandbox(w) as box, mock.patch.object(steel, "PLANS", box.plans), \
                mock.patch.object(steel, "graph", lambda: {"budget": {"growth": 2.0}, "plans": {}}):
            # unbuilt: 10 steel furnaces (60 steel = 300 plates) and 100 gears (200 plates)
            ents = [{"item": "steel-furnace", "x": 2 * i + 1, "y": 1} for i in range(10)]
            box.plan_file("a", ents)
            with mock.patch.object(steel, "unbuilt_bill", lambda world=None: {"steel-furnace": 10, "iron-gear-wheel": 100}):
                d = steel.demand(g, w, income={"iron-plate": 1000}, used={})
                self.assertAlmostEqual(d["bill_share"], 300 / 500, places=3)
                self.assertEqual(d["target"], round(0.6 * 1000 * 2.0 / 5))
                d10 = steel.demand(g, w, income={"iron-plate": 10000}, used={})
                self.assertEqual(d10["target"], 10 * d["target"])              # no fixed number: scales with iron

    def test_unbuilt_bill_skips_what_stands(self):
        w = FakeWorld(solid={(0, 0): "iron-chest"})
        with Sandbox(w) as box, mock.patch.object(steel, "PLANS", box.plans):
            box.plan_file("a", [{"item": "iron-chest", "x": 0.5, "y": 0.5}, {"item": "iron-chest", "x": 3.5, "y": 0.5}])
            self.assertEqual(steel.unbuilt_bill(w), {"iron-chest": 1})


class Block(unittest.TestCase):
    def test_steel_lane_continues_an_array_lane(self):
        g = FakeGame()
        with Sandbox(FakeWorld()) as box, mock.patch.object(steel, "PLANS", box.plans):
            p = Plan("arr")
            a = expand.array(p, g, 0, 0, 2, belt="transport-belt", furnace="steel-furnace", feeders=2,
                             coal_feeders=2, depot=2, bar=8)
            self.assertEqual(p.problems, [])
            own = len(p.entities)
            lanes = [steel.steel_lane(p, g, lane, "steel-furnace") for lane in a["lanes"]]
            self.assertEqual(p.problems, [])
            for lane, s in zip(a["lanes"], lanes):
                self.assertEqual(s["furnaces"], steel.furnaces_for(g, lane["plates_per_min"], "steel-furnace"))
                r = lane["coal_in"][1]
                # the coal belt runs on without a gap from the array into the steel lane
                xs = sorted(round(e["x"] - 0.5) for e in p.entities if e["item"] == "transport-belt" and round(e["y"] - 0.5) == r)
                self.assertEqual(xs, list(range(xs[0], xs[-1] + 1)))
                # the plates turn up into the steel lane's input row
                px, py = lane["plates_next"]
                jog = {(round(e["x"] - 0.5), round(e["y"] - 0.5)): e.get("dir") for e in p.entities[own:]}
                self.assertEqual(jog[(px + 1, py)], "north")
                self.assertEqual(jog[(px + 1, r + 1)], "east")
            furn = [e for e in p.entities[own:] if e["item"] == "steel-furnace"]
            self.assertEqual(len(furn), sum(s["furnaces"] for s in lanes))


if __name__ == "__main__":
    unittest.main()
