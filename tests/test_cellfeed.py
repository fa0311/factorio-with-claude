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
            cellfeed.tiered(p, lane=450, swing=0)
            self.assertEqual(p.tiering["belt"], "yellow")
            self.assertEqual(p.problems, [])
            loads = cellfeed.lane_loads(p.entities)
            self.assertEqual(sorted(n for _, _, n, _ in loads), [12, 12], out)
            self.assertEqual(len({lane for _, lane, _, _ in loads}), 2, out)       # two lanes, not one
            # row 1 runs to its side-load onto belt B's empty lane, row 2 to B's last tile
            ex = blk["plates_out"][0] - cellfeed.STEP[out][0]
            self.assertEqual({t for t, _, _, _ in loads}, {(ex, 14), (ex, 15)}, out)
            self.assertEqual(cellfeed.lane_problems("t", p.entities), [])

    def test_ore_does_not_run_into_the_plates(self):
        for out in ("east", "west"):
            p = plan()
            blk = cellfeed.furnace_block(p, 0, 0, 5, out=out)
            belts = {(math.floor(e["x"]), math.floor(e["y"])): e["dir"] for e in p.entities if e["item"] == "transport-belt"}
            for t in ((blk["far"], 6), (blk["far"], 7)):        # the splitter's two outputs
                seen = set()
                while t in belts and t not in seen:
                    seen.add(t)
                    d = belts[t]
                    t = (t[0] + cellfeed.STEP[d][0], t[1] + cellfeed.STEP[d][1])
                self.assertNotIn(t, belts, out)
                self.assertIn(len(seen), (3 * 5, 3 * 5 + 2), out)   # the whole row was fed

    def test_walkway_reaches_everything(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 6, out="west")
        for e in p.entities:
            d = min(math.dist((e["x"], e["y"]), (x + 0.5, 8.0)) for x in range(-2, 22))
            self.assertLessEqual(d, 7.5, e)

    def test_too_many_furnaces_on_a_lane_is_flagged(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 25, out="west")
        cellfeed.tiered(p, lane=25 * 37.5, swing=0)
        self.assertEqual(p.tiering["belt"], "fast")
        self.assertEqual(len(cellfeed.lane_problems("t", p.entities)), 2)

    def test_yellow_lane_takes_twelve(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 13, out="west")      # laid yellow (tiered() raises by need)
        self.assertEqual(len(cellfeed.lane_problems("t", p.entities)), 2)

    def test_every_powered_entity_near_a_pole(self):
        for n, out in ((7, "east"), (12, "west"), (12, "east")):
            p = plan()
            cellfeed.furnace_block(p, 0, 0, n, out=out)
            self.assertEqual(p.problems, [])
            poles = [(e["x"], e["y"]) for e in p.entities if e["item"] == cellfeed.POLE]
            for e in p.entities:
                if e["item"] in (cellfeed.FURNACE, cellfeed.INSERTER):
                    half = 1.5 if e["item"] == cellfeed.FURNACE else 0.5
                    self.assertTrue(any(abs(e["x"] - px) < 3.5 + half and abs(e["y"] - py) < 3.5 + half
                                        for px, py in poles), (n, out, e))


class Tiering(unittest.TestCase):
    def test_only_by_need(self):
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 4, out="west")
        cellfeed.tiered(p, lane=300, swing=0)
        items = {e["item"] for e in p.entities}
        self.assertIn("transport-belt", items)
        self.assertNotIn("fast-transport-belt", items)
        self.assertIn("inserter", items)
        p = plan()
        cellfeed.furnace_block(p, 0, 0, 4, out="west")
        cellfeed.tiered(p, lane=600, swing=0)
        self.assertNotIn("transport-belt", {e["item"] for e in p.entities})


class GatePair(unittest.TestCase):
    def test_lines_end_below_the_gates(self):
        p = plan()
        inlet = cellfeed.gate_pair(p, (95, 276), (98, 276), 283)
        self.assertEqual(p.problems, [])
        self.assertEqual(inlet, (95, 284))
        at = {(math.floor(e["x"]), math.floor(e["y"])): e for e in p.entities if "belt" in e["item"]}
        self.assertEqual(at[(95, 277)]["dir"], "north")
        self.assertEqual(at[(98, 277)]["dir"], "north")
        self.assertTrue(any(e["item"] == "splitter" and e["dir"] == "north" for e in p.entities))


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


class StandingLine(unittest.TestCase):
    def test_a_built_line_of_ours_is_kept(self):
        p = plan()
        line = [(10, 0), (17, 0), (24, 0)]
        for t in line:
            p.world.solid[t] = "medium-electric-pole"
            p.ignore.add(t)                             # ours: the last version of this plan, built
        p.world.solid[(30, 0)] = "small-electric-pole"  # another plan's pole: the grid
        self.assertEqual(cellfeed.standing_line(p, (3, 0)), line)
        self.assertEqual(cellfeed.power(p, (3, 0)), (24, 0))
        self.assertEqual(sorted(t for t in p.tiles), line)

    def test_our_own_poles_are_not_the_grid(self):
        p = plan()
        p.world.solid[(10, 0)] = "medium-electric-pole"
        p.ignore.add((10, 0))
        self.assertIsNone(cellfeed.standing_line(p, (3, 0)))
        self.assertIsNone(cellfeed.nearest_pole(p, (3, 0)))


class Balance(unittest.TestCase):
    def test_what_one_feed_takes_from_another_counts_as_need(self):
        import unittest.mock as m
        g = {"iron-plate@a": (0, 0, "iron-plate", 892.5), "iron-plate@b": (3, 0, "iron-plate", 630.0),
             "steel-plate": (12, 0, "steel-plate", 105.0)}
        feeds = [{"cell": "c", "gives": {"iron-plate": 840}},
                 {"cell": "c", "gives": {"steel-plate": 105.0}, "takes": {"iron-plate": 525.0}},
                 {"cell": "other", "gives": {"iron-plate": 9999}}]
        with m.patch.object(cellfeed, "gates", lambda cell: g):
            b = cellfeed.balance("c", feeds)
        self.assertEqual(b["iron-plate"]["need"], 1522.5 + 525)
        self.assertEqual(b["iron-plate"]["short"], 1522.5 + 525 - 840)
        self.assertEqual(b["steel-plate"]["short"], 0)
