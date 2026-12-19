"""Offline tests for the dry-drill rule of agent/mining.py (bin/mining relocate) and the brick
sizing of agent/bricks.py. No game, no files outside memory."""
import json
import unittest
from unittest import mock

from agent import mining as M


def drill(x, y, left, planned=True, empty=None):
    return {"x": x, "y": y, "ore": "iron-ore" if left else None, "left": left, "planned": planned,
            "empty": (left == 0) if empty is None else empty}


class Dry(unittest.TestCase):
    def test_empty_and_far_below_fair_share(self):
        ds = [drill(0.5, 0.5, 10000), drill(3.5, 0.5, 9000), drill(6.5, 0.5, 0), drill(9.5, 0.5, 400)]
        total = 19400
        gone = {(d["x"], d["y"]) for d in M.dry(ds, total)}
        # fair share 4850: 400 is below a tenth of it, 9000 is not
        self.assertEqual(gone, {(6.5, 0.5), (9.5, 0.5)})

    def test_share_scales_with_the_patch(self):
        small = [drill(0.5, 0.5, 100), drill(3.5, 0.5, 100), drill(6.5, 0.5, 5)]
        big = [drill(0.5, 0.5, 100000), drill(3.5, 0.5, 100000), drill(6.5, 0.5, 5000)]
        self.assertEqual(len(M.dry(small, 205)), 1)
        self.assertEqual(len(M.dry(big, 205000)), 1)

    def test_strays_count_only_when_on_no_plan(self):
        ds = [drill(0.5, 0.5, 5000), drill(3.5, 0.5, 0, planned=False), drill(6.5, 0.5, 0, planned=False)]
        # (6.5, 0.5) is another plan's drill: not ours to take
        gone = M.dry(ds, 5000, spots={(13, 1)})
        self.assertEqual([(d["x"], d["y"]) for d in gone], [(3.5, 0.5)])

    def test_nothing_planned_nothing_dry(self):
        self.assertEqual(M.dry([drill(0.5, 0.5, 0, planned=False)], 0), [])


class Plan(unittest.TestCase):
    TEXT = ('{\n "name": "mine-x",\n "description": "d \\u00e9",\n "replaces": ["a"],\n "entities": [\n'
            '  {"item": "electric-mining-drill", "x": 0.5, "y": 0.5, "dir": "south"},\n'
            '  {"item": "transport-belt", "x": 0.5, "y": 2.5, "dir": "east"},\n'
            '  {"item": "electric-mining-drill", "x": 3.5, "y": 0.5, "dir": "south"}\n ]\n}\n')

    def test_round_trip_keeps_the_file(self):
        text, n = M.drop_from_plan(self.TEXT, [])
        self.assertEqual(n, 0)
        self.assertEqual(json.loads(text), json.loads(self.TEXT))

    def test_only_the_named_drills_go(self):
        text, n = M.drop_from_plan(self.TEXT, [(3.5, 0.5), (0.5, 2.5)])
        self.assertEqual(n, 1)
        items = [(e["item"], e["x"]) for e in json.loads(text)["entities"]]
        self.assertEqual(items, [("electric-mining-drill", 0.5), ("transport-belt", 0.5)])
        self.assertEqual(json.loads(text)["replaces"], ["a"])


class Clusters(unittest.TestCase):
    def test_boxes_are_bounded(self):
        spots = [(x + 0.5, 0.5) for x in range(0, 300, 3)]
        boxes = M.clusters(spots)
        for x1, y1, x2, y2 in boxes:
            self.assertLessEqual(x2 - x1, M.CLUSTER + 2)
        covered = all(any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes) for x, y in spots)
        self.assertTrue(covered)


class Tick(unittest.TestCase):
    def census(self, empty, t):
        return json.dumps({"time": t, "drills": [{"region": "r", "ore": "?", "no_minable_resources": empty}]})

    def run_tick(self, state, text):
        with mock.patch.object(M, "relocate", return_value={"mine-iron-3": [{}]}) as rel, \
                mock.patch("agent.census.OUT") as out:
            out.read_text.return_value = text
            n = M.tick(state, log=lambda *_: None)
        return n, rel.called

    def test_runs_after_a_census_with_an_empty_drill(self):
        state = {}
        self.assertEqual(self.run_tick(state, self.census(3, 100)), (1, True))
        # the same census again: nothing new to look at
        self.assertEqual(self.run_tick(state, self.census(3, 100)), (0, False))

    def test_waits_when_nothing_is_empty(self):
        state = {"relocate_last": 10 ** 12}
        self.assertEqual(self.run_tick(state, self.census(0, 200)), (0, False))


if __name__ == "__main__":
    unittest.main()


class Bricks(unittest.TestCase):
    BOOK = {"stone-wall": (0.5, {"stone-brick": 5}, {"stone-wall": 1}),
            "military-science-pack": (10, {"stone-wall": 2, "piercing-rounds-magazine": 1}, {"military-science-pack": 2}),
            "rail": (0.5, {"stone": 1, "steel-plate": 1}, {"rail": 2}),
            "production-science-pack": (21, {"rail": 30, "electric-furnace": 1}, {"production-science-pack": 3}),
            "electric-furnace": (5, {"stone-brick": 10, "steel-plate": 10}, {"electric-furnace": 1}),
            "rocket-silo": (30, {"concrete": 1000}, {"rocket-silo": 1}),
            "concrete": (10, {"stone-brick": 5, "iron-ore": 1}, {"concrete": 10})}
    GRAPH = {"depots": {"stone-brick": {"tap": 50}, "stone": {"tap": 50}}, "budget": {"growth": 3.0}}

    def test_end_of_chain_machines_count_their_bricks(self):
        from agent import bricks as B
        planned = [("m", "assembling-machine-2", "military-science-pack")] * 4 + \
                  [("m", "assembling-machine-2", "stone-wall")] * 4 + \
                  [("p", "assembling-machine-2", "production-science-pack")] * 3 + \
                  [("p", "assembling-machine-2", "electric-furnace")] * 3 + \
                  [("p", "assembling-machine-2", "rail")] * 2 + \
                  [("k", "assembling-machine-2", "rocket-silo"), ("k", "assembling-machine-2", "concrete")]
        d = B.demand(self.BOOK, planned, self.GRAPH)
        # military: 4 x 0.75/10 s x 60 x 10 bricks = 180; purple: 3 x 0.75/21 x 60 x 10 = 64.3
        self.assertAlmostEqual(d["rate"]["stone-brick"], 180 + 64.2857, places=2)
        self.assertAlmostEqual(d["rate"]["stone"], 3 * 0.75 / 21 * 60 * 15, places=2)   # 30 rails = 15 stone
        self.assertAlmostEqual(d["stock"]["stone-brick"], 500)                         # the silo: once
        self.assertAlmostEqual(d["want"]["stone-brick"], (180 + 64.2857 + 50) * 3, places=1)
