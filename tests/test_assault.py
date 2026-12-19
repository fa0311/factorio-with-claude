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
        self.assertGreater(a.wave_size(15, 10, 100, guns=20), big)           # tougher structures: more guns

    def test_magazines_follow_armour_and_bonus(self):
        f = {"damage": 5, "bonus": 0.2, "spawner_phys": [2, 0.15], "phys": {"medium-biter": [4, 0.1]}, "medium_share": 0.0}
        sv = {"spawners": [{"hp": 350}] * 20, "worms": [{"name": "small-worm-turret", "hp": 200}] * 10, "units": {"small-biter": 100}}
        m = a.magazines_for(sv, 100, f)
        self.assertGreaterEqual(m, math.ceil(350 / 3.4 * a.OVERKILL / 10))   # one gun's share of a spawner
        f2 = dict(f, medium_share=1.0)
        self.assertGreater(a.magazines_for(sv, 100, f2), m)
        self.assertLessEqual(a.magazines_for(sv, 1, f2), 3 * a.G["stack"])
        self.assertAlmostEqual(a.per_bullet(5, 0.2, [2, 0.15]), 3.4, places=3)

    def test_own_share_accrues_from_income(self):
        t = a.tokens_step({"iron-plate": 0.0}, {"iron-plate": 1000.0, "copper-plate": 100.0}, 60)
        self.assertAlmostEqual(t["iron-plate"], a.SHARE * 1000)
        self.assertAlmostEqual(t["copper-plate"], a.SHARE * 100)
        cap = a.SHARE * 1000 * 60   # an hour's share
        self.assertEqual(a.tokens_step({"iron-plate": cap}, {"iron-plate": 1000.0}, 60)["iron-plate"], cap)

    def test_long_walks_are_cut_into_legs(self):
        cmds = a.legs((0, 0), (500, 0), leg=96)
        self.assertEqual(len(cmds), math.ceil(500 / 96))
        self.assertEqual((cmds[-1]["x"], cmds[-1]["y"]), (500, 0))
        self.assertTrue(all(c2["x"] - c1["x"] <= 96.1 for c1, c2 in zip(cmds, cmds[1:])))
        bent = a.legs((0, 0), (500, 0), leg=96, swerve=1)
        self.assertGreater(max(abs(c["y"]) for c in bent), 10)   # after a "no path" the line bends
        self.assertEqual((bent[-1]["x"], bent[-1]["y"]), (500, 0))

    def test_guns_per_structure_from_the_game_numbers(self):
        f = {"damage": 5, "bonus": 0.2, "spawner_phys": [2, 0.15], "phys": {}}
        small = {"spawners": [{"hp": 608}], "worms": [{"name": "small-worm-turret", "hp": 200, "range": 25}]}
        sp, wo = a.guns_per_structure(small, f)
        self.assertEqual(wo, math.ceil((200 / 6) / (a.G["rate"] * max(1.0, 9 / a.G["run"]))))   # killed inside its fire
        self.assertEqual(sp, math.ceil((608 / 3.4) / (a.G["rate"] * 2 * a.G["join"] / a.G["run"])))   # while crossing
        tough = {"spawners": [{"hp": 6000}], "worms": small["worms"]}
        self.assertGreater(a.guns_per_structure(tough, f)[0], sp)

    def test_rally_point_faces_the_assets(self):
        sv = {"worms": [{"range": 25}], "spawners": []}
        self.assertEqual(a.rally_gap(sv), 50)
        r = a.rally_for((100, 0), (0, 0), a.rally_gap(sv))
        self.assertAlmostEqual(r[0], 50)

    def test_kit_orders_pay_craft_arm_and_hold(self):
        iron = [({"chest": [1.5, 1.5], "stand": [1.5, 3.5]}, 60), ({"chest": [9.5, 1.5], "stand": [9.5, 3.5]}, 50)]
        site = {"iron": iron, "copper": [({"chest": [5.5, 1.5], "stand": [5.5, 3.5]}, 5)]}
        cmds = a.kit_cmds(site, 20, (300, 0), (5.5, 3.5))
        takes = [(c["item"], c["count"], c["need"]) for c in cmds if c["type"] == "take"]
        # a take counts per chest; `need` (the carried total) is only checked by a single take
        self.assertEqual(takes, [("copper-plate", 5, True), ("iron-plate", 60, False), ("iron-plate", 50, False)])
        kinds = [c["type"] for c in cmds]
        self.assertLess(kinds.index("arm"), kinds.index("walk", kinds.index("arm")))
        self.assertIn("brave", kinds)
        self.assertTrue(cmds[-1].get("hold"))

    def test_gears_from_a_chest_save_the_gear_craft(self):
        site = {"iron": [({"chest": [1.5, 1.5], "stand": [1.5, 3.5]}, 90)], "copper": [({"chest": [5.5, 1.5], "stand": [5.5, 3.5]}, 5)],
                "gears": [({"chest": [7.5, 1.5], "stand": [7.5, 3.5]}, 10)]}
        cmds = a.kit_cmds(site, 20, (300, 0), (5.5, 3.5))
        self.assertNotIn("iron-gear-wheel", [c.get("recipe") for c in cmds if c["type"] == "craft"])
        self.assertIn(("iron-gear-wheel", 10), [(c["item"], c["count"]) for c in cmds if c["type"] == "take"])

    def test_armoury_gun_and_magazines_need_no_plates(self):
        site = {"smg": [({"chest": [0.5, 10.5], "stand": [0.5, 10.5]}, 1)], "mags": [({"chest": [1.5, 10.5], "stand": [1.5, 10.5]}, 31)]}
        cmds = a.kit_cmds(site, 31, (300, 0), (0, 10))
        self.assertEqual([c["type"] for c in cmds if c["type"] == "craft"], [])
        self.assertEqual({c["item"] for c in cmds if c["type"] == "take"}, {"submachine-gun", "firearm-magazine"})
        r = a.rearm_cmds(site["mags"], 31, (300, 0), (290, 0), "firearm-magazine")
        self.assertNotIn("craft", [c["type"] for c in r])

    def test_no_fighter_waits_for_ever(self):
        # complete, or enough for the nest's own need: go
        self.assertEqual(a.go_now(90, 100, 300, 0, 60), "attack")
        self.assertEqual(a.go_now(40, 100, 35, 0, 60), "attack")
        # short of both: wait while a march lasts, then look for a nest it can beat (or disband)
        self.assertEqual(a.go_now(40, 100, 60, 30, 60), "wait")
        self.assertEqual(a.go_now(40, 100, 60, 61, 60), "retarget")
        self.assertEqual(a.go_now(0, 100, 0, 0, 60), "wait")
        self.assertEqual(a.go_now(0, 100, 60, 999, 60), "wait")   # nobody there yet: nobody stands idle
        self.assertAlmostEqual(a.march_seconds((a.HOME[0] + 90, a.HOME[1]), 9), 10)

    def test_need_has_no_recruiting_floor(self):
        f = {"damage": 5, "bonus": 0.2, "spawner_phys": [2, 0.15], "phys": {}}
        sv = {"spawners": [{"hp": 350}], "worms": [], "units": {"small-biter": 4}}
        self.assertLess(a.wave_need(sv, (0, 0), f), a.WAVE_MIN)
        self.assertEqual(a.wave_size(1, 0, 4, guns=a.guns_per_structure(sv, f)), a.WAVE_MIN)
        self.assertTrue(a.walk_failure("walk: blocked") and a.walk_failure("walk: no path to 1,2"))
        self.assertFalse(a.walk_failure("take: not enough iron-plate"))

    def test_cloud_first_then_cloud_gap_then_distance(self):
        chunks = [(16, 16)]
        polluted = [(0, 0), (1, 0), (2, 0)]
        nests = [{"x": 600, "y": 0, "spawners": 1},     # 16 chunks from the cloud
                 {"x": 140, "y": 10, "spawners": 1},     # 2 chunks from the cloud
                 {"x": 80, "y": 10, "spawners": 1},      # in the cloud
                 {"x": 40, "y": 300, "spawners": 1, "cloud": True},   # absorbing (threat says so)
                 {"x": 170, "y": 5, "spawners": 1}]      # 3 chunks from the cloud
        got = a.rank_targets(nests, chunks, [], polluted)
        self.assertEqual([(t["x"], t["cloud_gap"]) for t in got], [(80, 0), (40, 0), (140, 2), (170, 3), (600, 16)])
        self.assertEqual(a.cloud_gap((-5, -5), [(0, 0)]), 1)

    def test_rally_point_is_two_chunks_from_every_spawner(self):
        nest, toward = (0.0, 0.0), (300.0, 0.0)
        p = a.safe_rally(nest, toward, [(0, 0), (70, 10)])
        self.assertTrue(all(math.dist(p, s) >= 64 for s in [(0, 0), (70, 10)]))
        self.assertLess(p[0], 300)                          # on the way, not at the asset
        far = a.safe_rally(nest, toward, [(0, 0)], min_gap=96)
        self.assertGreaterEqual(math.dist(far, nest), 96)   # a fall-back moves it a chunk further
        turned = a.safe_rally(nest, toward, [(0, 0)], turn=1)
        self.assertGreater(abs(turned[1]), 10)               # a failed route turns it around the nest
        third = a.safe_rally(nest, toward, [(0, 0)], turn=3)
        self.assertGreaterEqual(third[0], -1)                # never to the far side of the nest
        boxed = a.safe_rally(nest, (40, 0), [(x, y) for x in range(-400, 401, 50) for y in range(-400, 401, 50)])
        self.assertEqual(boxed, (40, 0))                    # nothing safe on the way: the asset itself

    def test_a_wave_under_fire_does_not_stand_still(self):
        self.assertTrue(a.under_fire([250, 250], 250, 1))
        self.assertTrue(a.under_fire([250, 150], 250, 0))
        self.assertFalse(a.under_fire([250, 240], 250, 0))
        self.assertTrue(a.overdue(100, 200, 60))
        self.assertFalse(a.overdue(100, 150, 60))
        self.assertFalse(a.overdue(None, 999, 60))

    def test_medium_share_from_spawn_points(self):
        spawn = {"small-biter": [[0.0, 0.3], [0.6, 0.0]], "medium-biter": [[0.2, 0.0], [0.6, 0.3]]}
        self.assertEqual(a.medium_share(spawn, 0.1), 0.0)
        self.assertAlmostEqual(a.medium_share(spawn, 0.6), 1.0)


if __name__ == "__main__":
    unittest.main()
