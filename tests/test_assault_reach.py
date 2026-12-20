"""agent/assault.py, the garrison's reach (2026-12-20 12:36, east nest: four workers dead in 16 s
before a turret stood). Pure arithmetic (no game, no world.db): the garrison sees a worker within
vision + spread, goes for the nearest of our turrets and workers (a turret only once it is set),
every walk goes through quiet ground round cliffs, a bait runs back round a cliff, not through it."""
import math
import unittest

from agent import assault as a
from agent import route
from tests.test_assault_lure import CF as LURE, P, TR, spawner
from tests.test_assault_creep import worm

CF = dict(LURE)
CF["units"] = dict(LURE["units"], **{
    "big-spitter": {"cooldown": 100, "range": 15, "kind": "stream", "mod": 36, "damage": {}, "speed": 9.0,
                    "radius": 0.56, "vision": 30}})
CF["units"] = {k: dict(v, vision=30) for k, v in CF["units"].items()}
CF["hp"] = dict(LURE["hp"], **{"big-spitter": 200})
CF["res"] = dict(LURE["res"], **{"big-spitter": [0, 0]})
CF.update(spread=14.0, roam=[])


def grid_ground(x1, y1, x2, y2, walls=()):
    """A Ground over open land with `walls` (boxes x1, y1, x2, y2) blocked like cliffs, no world.db."""
    g = route.Grid(x1, y1, x2, y2, route.CELL)
    g.finish()
    for wx1, wy1, wx2, wy2 in walls:
        for i, _ in g.cells_of(wx1, wy1, wx2, wy2):
            g.blocked[i] = 1
    out = a.Ground.__new__(a.Ground)
    out.route, out.g, out.base = route, g, bytes(g.blocked)
    out._masks, out._runs, out._labels = {}, {}, {}
    return out


class Reach(unittest.TestCase):
    def test_vision_and_spread_make_the_reach(self):
        self.assertEqual(a.vision(CF), 30)
        self.assertEqual(a.reach(CF), 30 + 14 + a.REACT_MARGIN)
        sps = [spawner(0, 0)]
        self.assertFalse(a.quiet((40, 0), sps, [], CF))      # 40 < 46: the garrison sees it
        self.assertTrue(a.quiet((47, 0), sps, [], CF))
        self.assertFalse(a.quiet((60, 0), sps, [], dict(CF, roam=[(80.0, 0.0)])))   # a roaming unit sees it

    def test_spread_and_roaming_units_from_the_survey(self):
        sps = [spawner(0, 0)]
        at = [["small-spitter", float(i), 0.0] for i in range(1, 11)] + [["big-spitter", 60.0, 1.0]]
        sv = {"spawners": sps, "units_at": at}
        self.assertAlmostEqual(a.spread_of(sv), 10.0)
        self.assertEqual(a.roam_of(at, sps), [(60.0, 0.0)])
        self.assertEqual(a.spread_of({"spawners": sps, "units_at": None}), a.SPREAD_DEFAULT)

    def test_a_stage_is_quiet_behind_the_stand(self):
        sps = [spawner(0, 0)]
        st = a.stage_for((30.0, 0.0), sps, [], CF)
        self.assertTrue(a.quiet(st, sps, [], CF))
        self.assertGreater(st[0], 30.0)                        # away from the nest
        self.assertLess(a.d(st, (30.0, 0.0)), a.reach(CF) - 30 + 2)
        self.assertEqual(a.stage_for((50.0, 0.0), sps, [], CF), (50.0, 0.0))   # quiet already


class Workers(unittest.TestCase):
    GARRISON = [("medium-spitter", (0, 0))] * 20 + [("big-spitter", (0, 0))] * 6 + [("small-spitter", (0, 0))] * 20

    def test_the_east_strike_of_12_36_kills_its_worker(self):
        """A worker 26 tiles from a spawner, its 12 turrets set 2.4 s after it steps in from its
        stage: the garrison (46 spitters) comes at the worker first and kills it."""
        sps = [spawner(0, 0, name="spitter-spawner")]
        stand = (26.0, 0.0)
        sites = [(15.0 + (i % 3), -3.0 + (i // 3) * 2) for i in range(12)]
        born = [1.6 + (i + 1) * a.PLACE_SECONDS for i in range(12)]
        n = a.strike_sim(sites, [], sps, "spawner", self.GARRISON, CF, P, 0.5, TR, gunners=[stand], born=born,
                         owners=[0] * 12)
        self.assertGreater(n["worker_damage"], CF["worker_hp"])
        self.assertLess(n["worker_margin"], 1.0)

    def test_without_workers_the_old_sim_saw_nothing(self):
        sps = [spawner(0, 0, name="spitter-spawner")]
        sites = [(15.0 + (i % 3), -3.0 + (i // 3) * 2) for i in range(12)]
        n = a.strike_sim(sites, [], sps, "spawner", self.GARRISON, CF, P, 0.5, TR)
        self.assertEqual(n["worker_damage"], 0.0)

    def test_a_worker_behind_standing_turrets_is_covered(self):
        """The kill box stands already (born -inf) between the nest and its worker: the garrison
        runs into the box, the worker takes nothing."""
        sps = [spawner(0, 0, name="spitter-spawner")]
        sites = [(30.0, float(y)) for y in range(-9, 10, 2)]
        n = a.strike_sim(sites, [], sps, "lure", self.GARRISON[:20], CF, P, 0.5, TR, gunners=[(40.0, 0.0)],
                         born=[-1e9] * len(sites), lure=True, limit=a.LURE_LIMIT)
        self.assertTrue(n["done"])
        self.assertEqual(n["worker_damage"], 0.0)

    def test_judge_refuses_a_strike_that_kills_its_worker(self):
        sps = [spawner(0, 0, name="spitter-spawner")]
        part = {"kind": "nest", "worker": 0, "stand": (26.0, 0.0), "pre": None, "target": None, "inside": 0.0,
                "sites": [(15.0 + (i % 3), -3.0 + (i // 3) * 2) for i in range(12)]}
        n = a.judge([part], [], sps, "spawner", self.GARRISON, CF, P, 0.5, TR)
        self.assertTrue(a.quiet(part["stage"], sps, [], CF))
        self.assertGreater(n["step_in"], 1.0)
        self.assertLess(n["worker_margin"], a.SAFETY)
        self.assertFalse(n["ok"])


class Ground(unittest.TestCase):
    def test_a_walk_goes_round_a_cliff(self):
        g = grid_ground(-100, -100, 100, 100, walls=[(-1, -60, 1, 40)])
        got = g.path((-10.0, 0.0), (10.0, 0.0), [], [], CF)
        self.assertIsNotNone(got)
        self.assertGreater(got[1], 2 * 20)                    # round the south end, not 20 straight
        self.assertTrue(all(a.d(p, q) <= a.LEG + 0.01 for p, q in zip([(-10.0, 0.0)] + got[0], got[0])))
        self.assertGreater(g.length((-10.0, 0.0), (10.0, 0.0)), 80)
        self.assertFalse(g.clear((-10.0, 0.0), (10.0, 0.0)))

    def test_a_walk_keeps_out_of_the_reach(self):
        sps = [spawner(0, 0)]
        g = grid_ground(-120, -120, 120, 120)
        got = g.path((-60.0, 0.0), (60.0, 0.0), sps, [], CF)
        self.assertIsNotNone(got)
        for p in got[0]:
            self.assertGreater(a.d(p, (0, 0)), a.reach(CF) - 2.5)
        self.assertTrue(g.reachable((-60.0, 0.0), (60.0, 0.0), sps, [], CF))

    def test_no_quiet_way_when_the_reach_meets_a_cliff(self):
        sps = [spawner(0, 0)]
        g = grid_ground(-120, -120, 120, 120, walls=[(-1, -140, 1, -30), (-1, 30, 1, 140)])
        self.assertIsNone(g.path((-60.0, 0.0), (60.0, 0.0), sps, [], CF))
        self.assertFalse(g.reachable((-60.0, 0.0), (60.0, 0.0), sps, [], CF))

    def test_a_bait_cut_off_by_a_cliff_is_caught(self):
        g = grid_ground(-100, -100, 100, 100, walls=[(-1, -60, 1, 40)])
        old = a.GROUND
        a.GROUND = g
        try:
            ok, why = a.chase((5.0, 0.0), (-5.0, 0.0), [(60.0, 0.0)], ["medium-biter"], CF, [(-8.0, 0.0)], TR)
        finally:
            a.GROUND = old
        self.assertFalse(ok)
        ok2, _ = a.chase((5.0, 0.0), (-5.0, 0.0), [(60.0, 0.0)], ["medium-biter"], CF, [(-8.0, 0.0)], TR)
        self.assertTrue(ok2)                                   # in the open the same run is short

    def test_the_bait_steps_just_inside_the_reach(self):
        sps = [spawner(0, 0)]
        b = a.bait_part([worm("small-worm-turret", 5, 0)], sps, [(55.0, 0.0), (55.0, 2.0)], (60.0, 0.0), CF)
        self.assertAlmostEqual(a.d(b["stand"], (0, 0)), a.reach(CF) - a.REACT_MARGIN - a.BAIT_IN, delta=0.2)
        self.assertTrue(a.safe(b["stand"], [worm("small-worm-turret", 5, 0)]))
        self.assertIsNone(a.bait_part([], [], [(55.0, 0.0)], (60.0, 0.0), CF))


if __name__ == "__main__":
    unittest.main()
