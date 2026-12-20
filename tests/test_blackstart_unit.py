"""The NW plant's black-start unit (agent/outposts.py nw_unit_layout): burner drills that put coal
on the collector's head with no power, each fed from the unit's own belt."""
import math
import unittest

from agent import layout, outposts
from tests.fakes import FakeWorld, Sandbox, tile_map

STEP = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
HEAD = (outposts.NW_COLLECT_X, outposts.NW_BANDS["coal-nw-2"] + 2)   # the collector's first tile


def coal_world(amount=5000):
    x1, y1, x2, y2 = outposts.NW_PATCH
    return FakeWorld(ore={(x, y): ("coal", amount) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)})


def tile(e):
    return (math.floor(e["x"]), math.floor(e["y"]))


def drill_output(e):
    """The tile a north-facing 2 x 2 burner drill drops on (vector_to_place_result -0.35, -1.3)."""
    assert e["dir"] == "north"
    cx, cy = e["x"], e["y"]
    return (math.floor(cx - 0.35), math.floor(cy - 1.3))


def burner_ends(e):
    dx, dy = STEP[e["drop"]]
    x, y = tile(e)
    return (x - dx, y - dy), (x + dx, y + dy)


class Unit(unittest.TestCase):
    def lay(self, world=None):
        with Sandbox(world or coal_world()) as box:
            p = layout.Plan(outposts.NW_UNIT, world=box.world)
            n = outposts.nw_unit_layout(p)
        self.assertEqual(p.problems, [])
        return p, n

    def belts(self, p):
        return {tile(e): e["dir"] for e in p.entities if e["item"] == "transport-belt"}

    def follow(self, belts, start):
        """Tiles a coal on `start` passes until it leaves the plan's belts."""
        seen, t = [], start
        while t in belts:
            self.assertNotIn(t, seen, f"the belt loops at {t}")
            seen.append(t)
            dx, dy = STEP[belts[t]]
            t = (t[0] + dx, t[1] + dy)
        return seen, t

    def test_coal_reaches_the_collector_head(self):
        p, n = self.lay()
        self.assertEqual(n, 2 * outposts.NW_UNIT_PER_ROW)
        belts = self.belts(p)
        drills = [e for e in p.entities if e["item"] == "burner-mining-drill"]
        self.assertEqual(len(drills), n)
        for d in drills:
            out = drill_output(d)
            self.assertIn(out, belts, f"drill at {d['x']},{d['y']} drops on {out}, no belt there")
            _, end = self.follow(belts, out)
            self.assertEqual(end, HEAD, f"coal from {out} leaves at {end}, not on the collector's head")

    def test_every_drill_is_fed_from_its_own_belt(self):
        p, _ = self.lay()
        belts, tiles = self.belts(p), tile_map(p)
        feeds = [e for e in p.entities if e["item"] == "burner-inserter" and tile(e) != outposts.NW_UNIT_TAP]
        fed = set()
        for i in feeds:
            pick, drop = burner_ends(i)
            self.assertIn(pick, belts, f"inserter at {tile(i)} picks from {pick}: no belt")
            self.assertEqual(tiles[drop]["item"], "burner-mining-drill")
            fed.add(id(tiles[drop]))
            # the coal it takes is the unit's own: some drill's output passes that belt tile
            passed = set()
            for d in (e for e in p.entities if e["item"] == "burner-mining-drill"):
                passed.update(self.follow(belts, drill_output(d))[0])
            self.assertIn(pick, passed)
        self.assertEqual(len(fed), len([e for e in p.entities if e["item"] == "burner-mining-drill"]))

    def test_no_power_needed(self):
        p, _ = self.lay()
        self.assertEqual({e["item"] for e in p.entities}, {"burner-mining-drill", "burner-inserter", "transport-belt"})

    def test_first_coal_from_the_band(self):
        p, _ = self.lay()
        tap = next(e for e in p.entities if tile(e) == outposts.NW_UNIT_TAP)
        pick, drop = burner_ends(tap)
        self.assertEqual(pick, (outposts.NW_COLLECT_X - 1, outposts.NW_BANDS["coal-nw-2"]))   # band y=-371's last tile
        _, end = self.follow(self.belts(p), drop)
        self.assertEqual(end, HEAD)

    def test_aisle_and_thin_coal_kept_free(self):
        with Sandbox(coal_world(amount=2000)) as box:   # 8,000 under a drill: below NW_UNIT_MIN_COAL
            p = layout.Plan(outposts.NW_UNIT, world=box.world)
            self.assertEqual(outposts.nw_unit_layout(p), 0)
        self.assertTrue(p.problems)
        p, _ = self.lay()
        tiles = tile_map(p)
        lo, hi = outposts.NW_UNIT_AISLE
        y1 = outposts.NW_UNIT_LEG1
        for x in range(lo, hi + 1):
            for y in (y1 + 1, y1 + 2, y1 + 3, y1 + 5, y1 + 6, y1 + 7):
                self.assertNotIn((x, y), tiles, f"the aisle tile {(x, y)} is taken")

    def test_numbers(self):
        num = outposts.nw_unit_numbers(12, 31, other_mw=2.05)   # a roboport at its 2.05 MW peak
        self.assertAlmostEqual(num["net"], 153.0)
        self.assertAlmostEqual(num["mw"], 10.2)
        self.assertAlmostEqual(num["boilers"], 153 / 27)
        self.assertAlmostEqual(num["load"], 31 * 0.09 + 2.05)
        self.assertGreater(num["margin"], 2.0)


if __name__ == "__main__":
    unittest.main()
