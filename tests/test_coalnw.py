"""Offline tests for the densified north-west coal mine (agent/coalnw.py)."""
import json
import unittest

from agent import coalnw as C
from agent import layout
from agent.layout import Plan

from .fakes import FakeWorld, Sandbox


class Numbers(unittest.TestCase):
    def test_drill_rate(self):
        self.assertEqual(C.drill_rate(0), 30.0)
        self.assertAlmostEqual(C.drill_rate(2), 36.0)

    def test_one_lane_then_two(self):
        # 2026-12-20: 31 drills on one yellow lane = 450/min. Fast trunk, 24 new drills on the other lane.
        f = C.flow(31, 0, 33, 36.0, lane=C.LANE["transport-belt"])
        self.assertEqual(f["trunk"], 450.0)
        self.assertAlmostEqual(f["boilers_fed"], 450 / 27)
        f = C.flow(31, 24, 33, 36.0)
        self.assertEqual(f["west"], 900.0)
        self.assertEqual(f["east"], 864.0)
        self.assertEqual(f["burnt"], 891.0)
        self.assertAlmostEqual(f["mw_local"], 59.4)
        self.assertEqual(f["export"], 873.0)
        self.assertLessEqual(f["export"], 900.0)

    def test_cap_keeps_export_on_one_yellow_belt(self):
        cap = C.new_drill_cap(31, 33, 36.0)
        self.assertEqual(cap, 24)
        self.assertLessEqual(C.flow(31, cap, 33, 36.0)["surplus"], 900.0)
        self.assertGreater(C.flow(31, cap + 1, 33, 36.0)["surplus"], 900.0)
        # with a fast export the trunk's free lane is the limit
        self.assertEqual(C.new_drill_cap(31, 33, 36.0, export_belt="fast-transport-belt"), 25)

    def test_raw_cost(self):
        ings = {"fast-transport-belt": [("iron-gear-wheel", 5), ("transport-belt", 1)],
                "transport-belt": [("iron-plate", 0.5), ("iron-gear-wheel", 0.5)],
                "iron-gear-wheel": [("iron-plate", 2)]}
        self.assertEqual(C.raw_cost({"fast-transport-belt": 2}, ings), {"iron-plate": 23.0})

    def test_belt_item(self):
        self.assertEqual(C.belt_item(450), "transport-belt")
        self.assertEqual(C.belt_item(504), "fast-transport-belt")


class Trace(unittest.TestCase):
    def test_follows_belts_and_undergrounds(self):
        belts = {(0, 0): {"item": "transport-belt", "dir": "east"},
                 (1, 0): {"item": "underground-belt", "dir": "east", "ug": "input"},
                 (4, 0): {"item": "underground-belt", "dir": "east", "ug": "output"},
                 (5, 0): {"item": "transport-belt", "dir": "south"},
                 (5, 1): {"item": "transport-belt", "dir": "south"},
                 (5, 2): {"item": "transport-belt", "dir": "north"}}   # faces back: not part of the chain
        self.assertEqual([t for t, _ in C.trace(belts, (0, 0))], [(0, 0), (1, 0), (4, 0), (5, 0), (5, 1)])

    def test_patches_split(self):
        ore = {(x, y): ("coal", 1000) for x in range(0, 5) for y in range(0, 5)}
        ore.update({(x, y): ("coal", 1000) for x in range(20, 23) for y in range(0, 3)})
        ore[(10, 10)] = ("iron-ore", 5)
        got = C.coal_patches(FakeWorld(ore=ore), box=(-5, -5, 30, 30))
        self.assertEqual([len(g) for g in got], [25, 9])


def coal_box(x1, y1, x2, y2):
    return {(x, y): ("coal", 5000) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)}


class Packing(unittest.TestCase):
    def test_bands_fill_a_free_patch(self):
        world = FakeWorld(ore=coal_box(0, 0, 29, 20))
        with Sandbox(world):
            p = Plan("coal-nw-mine", "", reserve=set())
            bands = C.pack(p, (0, 0, 29, 20))
            drills = [d for b in bands for d in b["drills"]]
            self.assertGreaterEqual(len(drills), 24)    # 3 bands x 4 units x 2..4 drills
            cells = [(x + i, y + j) for x, y, _ in drills for i in range(3) for j in range(3)]
            self.assertEqual(len(cells), len(set(cells)), "drills overlap")
            for b in bands:
                belt = {(x, b["by"]) for x in range(b["belt"][0], b["belt"][1] + 1)}
                self.assertFalse(belt & set(cells))
                self.assertFalse(set(b["poles"]) & (set(cells) | belt))
                for x, y, facing in b["drills"]:     # every drill drops on its band's belt
                    out = (x + 1, y + 3) if facing == "south" else (x + 1, y - 1)
                    self.assertIn(out, belt)
                xs = sorted(t[0] for t in b["poles"])
                self.assertTrue(all(c - a <= 7 for a, c in zip(xs, xs[1:])), "pole gap")

    def test_obstacles_are_kept_off(self):
        solid = {(x, 8): "stone-wall" for x in range(0, 30)}
        world = FakeWorld(ore=coal_box(0, 0, 29, 20), solid=solid)
        with Sandbox(world):
            p = Plan("coal-nw-mine", "", reserve=set())
            for b in C.pack(p, (0, 0, 29, 20)):
                for x, y, _ in b["drills"]:
                    self.assertFalse(y <= 8 <= y + 2)

    def test_trim_keeps_the_east_end(self):
        world = FakeWorld(ore=coal_box(0, 0, 40, 6))
        with Sandbox(world):
            p = Plan("coal-nw-mine", "", reserve=set())
            b = C.try_band(p, 3, 0, 40, 2)
            self.assertGreater(len(b["drills"]), 6)
            t = C.trim(b, 5)
            self.assertEqual(len(t["drills"]), 5)
            self.assertEqual(t["belt"][1], b["belt"][1])
            self.assertGreater(t["belt"][0], b["belt"][0])
            self.assertIsNone(C.trim(b, 0))
            got = C.choose([b], (100, 3), 5)
            self.assertEqual(sum(len(x["drills"]) for x in got), 5)


class Upgrade(unittest.TestCase):
    def test_same_tiles_same_way_marked_replace(self):
        with Sandbox(FakeWorld(solid={(0, 0): "transport-belt", (1, 0): "transport-belt"})) as box:
            other = {"name": "other", "description": "", "entities": [
                {"item": "transport-belt", "x": 0.5, "y": 0.5, "dir": "east"},
                {"item": "transport-belt", "x": 1.5, "y": 0.5, "dir": "south"},
                {"item": "underground-belt", "x": 1.5, "y": 1.5, "dir": "south", "ug": "input"},
                {"item": "underground-belt", "x": 1.5, "y": 4.5, "dir": "south", "ug": "output"}]}
            (box.plans / "other.json").write_text(json.dumps(other))
            p = Plan("coal-nw-mine", "", reserve={"other"})
            chain = C.trace(C.belt_tiles(["other"], box.plans), (0, 0))
            self.assertEqual(len(chain), 4)
            self.assertEqual(C.upgrade_chain(p, chain), 4)
            self.assertEqual(p.problems, [])
            got = {(e["x"], e["y"]): e for e in p.entities}
            self.assertEqual(got[(0.5, 0.5)]["item"], "fast-transport-belt")
            self.assertEqual(got[(1.5, 0.5)]["dir"], "south")
            self.assertEqual(got[(1.5, 1.5)], {"item": "fast-underground-belt", "x": 1.5, "y": 1.5,
                                               "dir": "south", "replace": True, "ug": "input"})


class SideLoad(unittest.TestCase):
    def test_spots_beside_straight_pieces_only(self):
        with Sandbox(FakeWorld()):
            p = Plan("coal-nw-mine", "", reserve=set())
            p.belt([(0, 0), (4, 0)])
            feeder = [(x, 0) for x in range(5)]
            spots = C.side_spots(p, set(feeder))
            self.assertNotIn(((0, -1), "south"), spots)     # the first piece may turn: no side-load
            self.assertIn(((2, -1), "south"), spots)
            self.assertIn(((2, 1), "north"), spots)
            laid = C.join(p, (2, -6), feeder)
            self.assertTrue(laid)
            self.assertEqual(p.problems, [])


if __name__ == "__main__":
    unittest.main()
