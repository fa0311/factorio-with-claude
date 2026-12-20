"""agent/power2.py: the capacity rule, the v2 corridor test and the big-pole search, on stubs
(no game, no runtime/, no plans/)."""
import math
import sqlite3
import unittest

from agent import power2


class Rule(unittest.TestCase):
    waves = [(1, [("power2-line-north", 0.0), ("power2-steam-north-1", 0.0)]),
             (2, [("power2-line-west", None), ("power2-steam-west-2", 0.0)])]

    def test_holds(self):
        self.assertEqual(power2.capacity_rule(200e6, 100e6, self.waves, []), (None, ""))

    def test_pins_first_unbuilt_plan_of_the_next_wave(self):
        pick, why = power2.capacity_rule(44e6, 100e6, self.waves, [])
        self.assertEqual(pick, "power2-line-north")
        self.assertIn("2 x", why)

    def test_skips_built_missing_and_gated(self):
        waves = [(1, [("power2-line-north", 1.0), ("power2-steam-north-1", 0.99)]),
                 (2, [("power2-line-west", None), ("power2-steam-west-2", 0.2)])]
        pick, _ = power2.capacity_rule(44e6, 100e6, waves, [])
        self.assertEqual(pick, "power2-steam-west-2")
        pick, why = power2.capacity_rule(44e6, 100e6, waves, [], gated=lambda n: n == "power2-steam-west-2")
        self.assertIsNone(pick)
        self.assertIn("no steam wave plan left", why)


class Corridor(unittest.TestCase):
    def test_rail_rows_blocked_middle_free(self):
        line = power2.V2_GRID_Y                       # y = -33: rails on -36..-35 and -32..-31
        self.assertFalse(power2.in_corridor(150, line - 1))     # the two middle rows
        self.assertTrue(power2.in_corridor(150, line - 3))
        self.assertTrue(power2.in_corridor(150, line + 1))
        self.assertFalse(power2.in_corridor(150, line - 12))
        self.assertFalse(power2.in_corridor(50, line - 3))      # west of the grid: no corridor
        x = power2.V2_SPINE_X + 1                     # x = 255: the vertical corridor
        self.assertFalse(power2.in_corridor(x - 1, -100))
        self.assertTrue(power2.in_corridor(x + 1, -100))


class StubWorld:
    def __init__(self, charted):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("create table charted (cx int, cy int, at int)")
        self.db.executemany("insert into charted values (?, ?, 0)", charted)
        self.db.execute("create table water (x int, y int)")
        self.db.execute("create table entity (name text, type text, x real, y real)")


class StubPlan:
    def __init__(self, blocked, charted):
        self.blocked = blocked
        self.world = StubWorld(charted)

    def _can(self, x, y):
        return (x, y) not in self.blocked


class BigPath(unittest.TestCase):
    def test_hops_within_reach_around_a_lake(self):
        lake = {(x, y) for x in range(40, 90) for y in range(-60, 61)}     # 50 wide: no hop crosses it
        lake -= {(x, y) for x in range(40, 90) for y in range(50, 61)}     # a land bridge at y 50..60
        charted = [(cx, cy) for cx in range(-2, 8) for cy in range(-4, 4)]
        p = StubPlan(lake, charted)
        goal = ((180.0, 0.0), 32.0)
        path = power2.big_path(p, (0, 0), [goal], goal[0], reach=31.5)
        self.assertIsNotNone(path)
        pts = [(1, 1)] + [(x + 1, y + 1) for x, y in path]
        for a, b in zip(pts, pts[1:]):
            self.assertLessEqual(math.dist(a, b), 31.5)
        for x, y in path:
            self.assertFalse({(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)} & lake)
        self.assertLessEqual(math.dist(pts[-1], goal[0]), 31.5)

    def test_uncharted_ground_is_not_used(self):
        charted = [(0, 0), (1, 0)]                    # x 0..63 only
        p = StubPlan(set(), charted)
        self.assertIsNone(power2.big_path(p, (0, 0), [((150.0, 10.0), 32.0)], (150, 10), reach=31.5, limit=2000))


if __name__ == "__main__":
    unittest.main()


class FakeBeltPlan:
    """Records what feed_band lays."""

    def __init__(self):
        self.adds, self.belts = [], []

    def add(self, item, x, y, **extra):
        self.adds.append((item, x, y, extra.get("dir")))
        return True

    def belt(self, points, item="transport-belt", last=None):
        self.belts.append(list(points))


class Feed(unittest.TestCase):
    band = {"by": 10, "drills": [(0, 7, "south"), (3, 11, "north")], "poles": [(-1, 9)], "belt": (0, 5)}

    def test_name(self):
        self.assertEqual(power2.feed_name("power2-steam-north-1"), "power2-feed-north-1")

    def test_band_flows_toward_the_feed(self):
        p = FakeBeltPlan()
        end, out = power2.feed_band(p, dict(self.band), (-40, 50))
        self.assertEqual(p.belts, [[(5, 10), (0, 10)]])
        self.assertEqual((end, out), ((0, 10), (-1, 10)))
        p = FakeBeltPlan()
        end, out = power2.feed_band(p, dict(self.band), (40, 50))
        self.assertEqual(p.belts, [[(0, 10), (5, 10)]])
        self.assertEqual((end, out), ((5, 10), (6, 10)))
        self.assertEqual(sum(1 for a in p.adds if a[0] == "electric-mining-drill"), 2)

    def test_wave_lists_the_feed_after_its_site(self):
        names = [n for n, _ in power2.wave_status(1)]
        self.assertEqual(names, ["power2-line-north", "power2-steam-north-1", "power2-feed-north-1"])
