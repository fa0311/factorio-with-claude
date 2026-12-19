"""agent/cellfeed.py: furnace blocks keep the lane rule, gate pairs end on the gates, nests are kept off."""
import math
import unittest

from agent import cellfeed
from agent.layout import Plan


class FakeWorld:
    def __init__(self, ore=None):
        self.ore = ore or {}
        self.solid, self.wild, self.water = {}, set(), set()

    def buildable(self, x, y):
        return (x, y) not in self.water and (x, y) not in self.solid


def plan(ore=None):
    return Plan("test-cellfeed-none", world=FakeWorld(ore), reserve=[])


class FurnaceBlock(unittest.TestCase):
    def test_each_row_on_its_own_lane(self):
        for out in ("east", "west"):
            p = plan()
            blk = cellfeed.furnace_block(p, 0, 0, 12, out=out)
            cellfeed.tiered(p)
            self.assertEqual(p.problems, [])
            loads = cellfeed.lane_loads(p.entities)
            self.assertEqual(sorted(n for _, _, n, _ in loads), [12, 12], out)
            self.assertEqual(len({lane for _, lane, _, _ in loads}), 2, out)       # two lanes, not one
            # row 1 runs to its side-load onto belt B's empty lane, row 2 to B's last tile
            ex = blk["plates_out"][0] - cellfeed.STEP[out][0]
            self.assertEqual({t for t, _, _, _ in loads}, {(ex, 11), (ex, 12)}, out)
            self.assertEqual(cellfeed.lane_problems("t", p.entities), [])

    def test_ore_does_not_run_into_the_plates(self):
        for out in ("east", "west"):
            p = plan()
            blk = cellfeed.furnace_block(p, 0, 0, 5, out=out)
            belts = {(math.floor(e["x"]), math.floor(e["y"])): e["dir"] for e in p.entities if "belt" in e["item"]}
            t = (blk["ore_in"][0] + cellfeed.STEP[blk["ore_dir"]][0], 6)
            seen = set()
            while t in belts and t not in seen:
                seen.add(t)
                d = belts[t]
                t = (t[0] + cellfeed.STEP[d][0], t[1] + cellfeed.STEP[d][1])
            self.assertNotIn(t, belts, out)

    def test_too_many_furnaces_on_a_lane_is_flagged(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 25, out="west")
        cellfeed.tiered(p)
        self.assertEqual(len(cellfeed.lane_problems("t", p.entities)), 2)

    def test_yellow_lane_takes_twelve(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 13, out="west")
        for e in p.entities:                                 # the same block on yellow belts: 450 a lane
            if e["item"] == cellfeed.BELT:
                e["item"] = "transport-belt"
        self.assertEqual(len(cellfeed.lane_problems("t", p.entities)), 2)

    def test_every_powered_entity_near_a_pole(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 7, out="east")
        poles = [(e["x"], e["y"]) for e in p.entities if e["item"] == cellfeed.POLE]
        for e in p.entities:
            if e["item"] in (cellfeed.FURNACE, cellfeed.INSERTER):
                half = 1.5 if e["item"] == cellfeed.FURNACE else 0.5
                self.assertTrue(any(abs(e["x"] - px) < 3.5 + half and abs(e["y"] - py) < 3.5 + half for px, py in poles), e)


class GatePair(unittest.TestCase):
    def test_lines_end_below_the_gates(self):
        p = plan()
        inlet = cellfeed.gate_pair(p, (95, 276), (98, 276), 283)
        self.assertEqual(p.problems, [])
        self.assertEqual(inlet, (95, 284))
        at = {(math.floor(e["x"]), math.floor(e["y"])): e for e in p.entities if "belt" in e["item"]}
        self.assertEqual(at[(95, 277)]["dir"], "north")
        self.assertEqual(at[(98, 277)]["dir"], "north")
        self.assertTrue(any(e["item"] == "fast-splitter" and e["dir"] == "north" for e in p.entities))


class Drills(unittest.TestCase):
    def test_strip_takes_free_ore_only(self):
        ore = {(x, y): ("copper-ore", 1000) for x in range(0, 9) for y in range(0, 21)}
        p = plan(ore)
        n, top, mined = cellfeed.drill_strip(p, "copper-ore", 4, 0, 21, taken=set())
        self.assertGreater(n, 0)
        self.assertEqual(top, (4, 0))
        p2 = plan(ore)
        n2, _, _ = cellfeed.drill_strip(p2, "copper-ore", 4, 0, 21, taken=set(ore))
        self.assertEqual(n2, 0)


class Nests(unittest.TestCase):
    def test_clearance(self):
        ns = [(100, 100)]
        self.assertTrue(cellfeed.near_nest((150, 100), ns))
        self.assertFalse(cellfeed.near_nest((165, 100), ns))
        tiles = cellfeed.nest_tiles((0, 0, 300, 300), ns)
        self.assertIn((140, 100), tiles)
        self.assertNotIn((170, 100), tiles)


if __name__ == "__main__":
    unittest.main()
