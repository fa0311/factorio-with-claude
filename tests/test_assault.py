"""agent/assault.py, the standing horde: pure arithmetic only (no game, no runtime/ files)."""
import math
import unittest

from agent import assault as a


class Names(unittest.TestCase):
    def test_horde_names_are_many_unique_and_nobody_elses(self):
        from agent import build, explore, gang, garrison, quartermaster, sentinel
        self.assertEqual(len(set(a.HORDE_NAMES)), len(a.HORDE_NAMES))
        self.assertGreaterEqual(len(a.HORDE_NAMES), len(a.REGIONS) * a.WAVE_MIN)
        others = set(build.NAMES) | set(build.HELPERS) | set(quartermaster.HAULERS) | set(sentinel.RESCUE) \
            | {x + y for x in gang.A for y in gang.B} | set(explore.pool()) | {x + y for x in garrison.A for y in garrison.B} \
            | set(a.NAMES) | set(a.WAVE_NAMES[:20])
        self.assertEqual(set(a.HORDE_NAMES) & others, set())
        self.assertTrue(set(a.HORDE_NAMES) <= set(a.WAVE_NAMES))   # garrison and build avoid WAVE_NAMES


class Arithmetic(unittest.TestCase):
    def test_regions_by_bearing(self):
        c = (0, 0)
        self.assertEqual(a.region_of((0, -100), c), "N")
        self.assertEqual(a.region_of((0, 100), c), "S")
        self.assertEqual(a.region_of((-100, -100), c), "NW")
        self.assertEqual(a.region_of((-100, 60), c), "SW")
        self.assertEqual(a.region_of((100, 50), c), "SE")
        self.assertEqual(a.region_of((100, -50), c), "E")

    def test_cluster_joins_close_spawners(self):
        nests = a.cluster([(0, 0), (10, 5), (30, 10), (200, 200), (205, 190)])
        self.assertEqual(sorted(n["spawners"] for n in nests), [2, 3])

    def test_wave_never_under_the_minimum_and_grows_with_the_nest_and_deaths(self):
        self.assertEqual(a.wave_size(1, 0, 0), a.WAVE_MIN)
        big = a.wave_size(15, 10, 100)
        self.assertGreater(big, a.WAVE_MIN)
        self.assertGreater(a.wave_size(15, 10, 100, measured=(10, 10)), big)   # one death per structure: more guns
        self.assertLessEqual(a.wave_size(200, 200, 1000), a.WAVE_MAX)

    def test_magazines_follow_armour_and_bonus(self):
        f = {"damage": 5, "bonus": 0.2, "spawner_phys": [2, 0.15], "phys": {"medium-biter": [4, 0.1]}, "medium_share": 0.0}
        sv = {"spawners": [{"hp": 350}] * 20, "worms": [{"name": "small-worm-turret", "hp": 200}] * 10, "units": {"small-biter": 100}}
        m = a.magazines_for(sv, 100, f)
        self.assertGreaterEqual(m, a.MAGS_MIN)
        f2 = dict(f, medium_share=1.0)
        self.assertGreater(a.magazines_for(sv, 100, f2), m)
        self.assertLessEqual(a.magazines_for(sv, 1, f2), a.MAGS_MAX)
        self.assertAlmostEqual(a.per_bullet(5, 0.2, [2, 0.15]), 3.4, places=3)

    def test_own_share_accrues_from_income(self):
        t = a.tokens_step({"iron-plate": 0.0}, {"iron-plate": 1000.0, "copper-plate": 100.0}, 60)
        self.assertAlmostEqual(t["iron-plate"], a.SHARE * 1000)
        self.assertAlmostEqual(t["copper-plate"], a.SHARE * 100)
        self.assertEqual(a.tokens_step({"iron-plate": a.TOKEN_CAP}, {"iron-plate": 1000.0}, 60)["iron-plate"], a.TOKEN_CAP)

    def test_long_walks_are_cut_into_legs(self):
        cmds = a.legs((0, 0), (500, 0))
        self.assertEqual(len(cmds), math.ceil(500 / a.LEG))
        self.assertEqual((cmds[-1]["x"], cmds[-1]["y"]), (500, 0))
        self.assertTrue(all(c2["x"] - c1["x"] <= a.LEG + 0.1 for c1, c2 in zip(cmds, cmds[1:])))

    def test_slots_put_worms_first_and_stay_in_firing_range(self):
        structs = [{"x": 0, "y": 0}, {"x": 10, "y": 0, "worm": True}]
        out = a.slots(structs, [f"w{i}" for i in range(30)], (60, 0))
        self.assertEqual(len(out), 30)
        for p in out.values():
            self.assertLessEqual(min(math.dist(p, (s["x"], s["y"])) for s in structs), 16)
        one = a.slots(structs, ["w0"], (60, 0))["w0"]
        self.assertLess(math.dist(one, (10, 0)), math.dist(one, (0, 0)))   # a lone fighter goes for the worm

    def test_rally_point_faces_the_assets(self):
        r = a.rally_for((100, 0), (0, 0))
        self.assertAlmostEqual(r[0], 100 - a.RALLY_GAP)

    def test_kit_orders_pay_craft_arm_and_hold(self):
        iron = [({"chest": [1.5, 1.5], "stand": [1.5, 3.5]}, 60), ({"chest": [9.5, 1.5], "stand": [9.5, 3.5]}, 50)]
        site = {"iron": iron, "copper": [({"chest": [5.5, 1.5], "stand": [5.5, 3.5]}, 5)]}
        cmds = a.kit_cmds(site, 20, (300, 0), (5.5, 3.5))
        takes = [(c["item"], c["count"], c["need"]) for c in cmds if c["type"] == "take"]
        # the last take of an item checks the whole amount is carried
        self.assertEqual(takes, [("copper-plate", 5, True), ("iron-plate", 60, False), ("iron-plate", 110, True)])
        kinds = [c["type"] for c in cmds]
        self.assertLess(kinds.index("arm"), kinds.index("walk", kinds.index("arm")))
        self.assertIn("brave", kinds)
        self.assertTrue(cmds[-1].get("hold"))

    def test_medium_share_from_spawn_points(self):
        spawn = {"small-biter": [[0.0, 0.3], [0.6, 0.0]], "medium-biter": [[0.2, 0.0], [0.6, 0.3]]}
        self.assertEqual(a.medium_share(spawn, 0.1), 0.0)
        self.assertAlmostEqual(a.medium_share(spawn, 0.6), 1.0)


if __name__ == "__main__":
    unittest.main()
