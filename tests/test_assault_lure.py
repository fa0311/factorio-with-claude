"""agent/assault.py, the kill box, throws, armour and the early-nest watch (2026-12-20). Pure
arithmetic (no game): the facts are the 2.1.25 prototypes as read on 2026-12-20; throw damage
from the wiki (敵 投擲武器)."""
import math
import unittest
from unittest import mock

from agent import assault as a
from tests.test_assault_creep import worm
from tests.test_assault_strike import CF as STRIKE, P, TR, spawner

CF = dict(STRIKE)
CF.update({
    "armor": {"light-armor": {"acid": [0, 0.2], "explosion": [2, 0.2], "physical": [3, 0.2]},
              "heavy-armor": {"acid": [0, 0.4], "explosion": [20, 0.3], "physical": [6, 0.3]}},
    "allres": {"small-worm-turret": {}, "medium-worm-turret": {"explosion": [5, 0.15], "physical": [5, 0]},
               "biter-spawner": {"explosion": [5, 0], "physical": [2, 0.15]}},
    "throw": {"grenade": {"range": 15, "cooldown": 30}, "poison-capsule": {"range": 25, "cooldown": 30}},
    "enabled": {"grenade": True, "poison-capsule": False, "heavy-armor": True, "light-armor": True},
    "grenade_bonus": 0, "capsule_bonus": 0, "worn": "light-armor",
})
FREE = mock.patch.object(a, "placeable", lambda pts: [True] * len(pts))


class Armour(unittest.TestCase):
    def test_the_best_armour_the_chests_hold_for_everyone(self):
        self.assertEqual(a.pick_armour({"heavy-armor": 4, "light-armor": 9}, 4, CF), ("heavy-armor", None))
        pick, note = a.pick_armour({"heavy-armor": 3, "light-armor": 9}, 4, CF)
        self.assertEqual(pick, "light-armor")
        self.assertIn("heavy-armor is researched", note)   # said, not hand-crafted
        self.assertIsNone(a.pick_armour({}, 4, dict(CF, enabled={}))[1])

    def test_resistances_in_the_damage_on_a_worker(self):
        self.assertAlmostEqual(a.worm_on_worker(CF, "small-worm-turret"), a.WORM_DPS * 0.8)
        self.assertAlmostEqual(a.worm_on_worker(dict(CF, worn="heavy-armor"), "small-worm-turret"), a.WORM_DPS * 0.6)
        # a medium biter: 15 physical - 3 flat, 20 % off, every 35 ticks
        self.assertAlmostEqual(a.unit_on_worker(CF, "medium-biter"), 12 * 0.8 * 60 / 35)
        self.assertAlmostEqual(a.unit_on_worker(dict(CF, worn="heavy-armor"), "medium-biter"), 9 * 0.7 * 60 / 35)

    def test_a_salvo_worker_counts_its_armour(self):
        m = worm("medium-worm-turret", 0, 0)
        bare = a.salvo_numbers(m, 3, 4, dict(CF, armor={}), P)
        light = a.salvo_numbers(m, 3, 4, CF, P)
        self.assertAlmostEqual(light["worker_damage"], bare["worker_damage"] * 0.8)

    def test_the_kit_takes_the_armour_it_is_given(self):
        info = {"stock": [{"heavy-armor": 2, "gun-turret": 10, "submachine-gun": 2, "piercing-rounds-magazine": 100,
                           "repair-pack": 50, "grenade": 20}],
                "recipes": {}}
        with mock.patch.object(a, "SOURCES", [{"chest": [0, 0], "stand": [0, 0]}]):
            kits, _, problem = a.kit_for(2, 20, P, info=info, turrets=2, armour="heavy-armor", throw=("grenade", 8))
        self.assertIsNone(problem)
        taken = a.Counter()
        for k in kits:
            for (_, item), n in k.takes.items():
                taken[item] += n
        self.assertEqual(taken["heavy-armor"], 2)
        self.assertEqual(taken["grenade"], 16)


class Throws(unittest.TestCase):
    def test_throw_damage_through_resistance(self):
        self.assertAlmostEqual(a.throw_hit(CF, "grenade", "small-worm-turret"), 35)
        self.assertAlmostEqual(a.throw_hit(CF, "grenade", "medium-worm-turret"), 30 * 0.85)
        self.assertAlmostEqual(a.throw_hit(CF, "poison-capsule", "small-worm-turret"), 320)

    def test_grenades_kill_a_lone_small_worm_from_just_inside_its_range(self):
        w = worm("small-worm-turret", 0, 0)
        t = a.throw_part(w, [w], [], "grenade", CF, (-60, 0))
        self.assertEqual(t["count"], 6)                       # 200 / 35 (wiki: 6-7)
        self.assertAlmostEqual(a.d(t["stand"], (0, 0)), 15 + 6.5 - a.AIM_INSIDE, delta=0.2)
        self.assertLessEqual(a.d(t["stand"], t["aim"]), 15)   # the throw's range (prototype)
        self.assertLessEqual(a.d(t["aim"], (0, 0)), 6.5)      # the worm is in the blast
        self.assertGreater(t["inside"], 0)
        self.assertGreaterEqual(t["worker_margin"], a.SAFETY)
        self.assertEqual(len(t["kills"]), 1)

    def test_poison_from_outside_every_range(self):
        w = worm("small-worm-turret", 0, 0)
        t = a.throw_part(w, [w], [], "poison-capsule", CF, (-60, 0))
        self.assertEqual(t["count"], 1)                       # wiki: one capsule for a small worm
        self.assertEqual(t["worker_damage"], 0)
        self.assertLessEqual(a.d(t["stand"], t["aim"]), 25)

    def test_only_what_is_researched_and_in_the_chests(self):
        self.assertEqual(a.throwables(CF, {"grenade": 10, "poison-capsule": 10}), ["grenade"])
        self.assertEqual(a.throwables(CF, {}), [])


class Lure(unittest.TestCase):
    def test_the_box_runs_until_the_garrison_is_dead_and_the_spawners_stay_home(self):
        sps = [spawner(0, 0), spawner(6, 0)]
        box = [(30 + i % 4 * 2, -6 + i // 4 * 2) for i in range(16)]
        n = a.lure_sim(box, [], sps, [("medium-biter", (0, 0))] * 20, CF, P, 0.5, TR)
        self.assertTrue(n["done"])
        self.assertEqual(n["spawned"], 0)
        self.assertEqual(n["units"], 20)
        self.assertGreater(n["margin"], a.LOST_SAFETY)
        few = a.lure_sim(box[:4], [], sps, [("medium-biter", (0, 0))] * 20, CF, P, 0.5, TR)
        self.assertLess(few["margin"], n["margin"])

    def test_after_a_lure_the_strike_meets_what_was_made_since(self):
        sps = [spawner(0, 0), spawner(6, 0)]
        self.assertEqual(len(a.lure_residual(sps, CF, 0.5, 9.0)), 4)     # 4.25 s a unit each
        self.assertEqual(len(a.lure_residual(sps, CF, 0.5, 999)), 14)    # never more than they keep

    def test_the_bait_outruns_or_reaches_the_box_fire(self):
        cf = dict(CF)
        ok, why = a.chase((15, 0), (25, 0), [(0, 0)], ["medium-biter"], cf, [(22, 0)], TR)
        self.assertTrue(ok)
        ok, why = a.chase((15, 0), (200, 0), [(0, 0)], ["medium-biter"], cf, [(22, 0)], TR)
        self.assertFalse(ok)
        self.assertIn("out of its fire", why)

    def test_box_turrets_stand_outside_every_worm_range(self):
        ws = [worm("small-worm-turret", 0, 0), worm("small-worm-turret", 8, 6)]
        with FREE:
            parts = a.box_parts(ws, [spawner(4, 2)], (-80, 0), [8, 8], 8)
        self.assertEqual(len(parts), 2)
        for p in parts:
            self.assertGreaterEqual(len(p["sites"]), 2)
            for t in p["sites"]:
                for w in ws:
                    self.assertGreaterEqual(a.d(t, a.xy(w)), w["range"] + a.BOX_CLEAR)
                self.assertLessEqual(a.d(t, p["stand"]), a.REACH_USED)
        # no worm can fire at the box: strike_sim counts no worm damage on it
        sites = [t for p in parts for t in p["sites"]]
        n = a.lure_sim(sites, ws, [spawner(4, 2)], [("medium-biter", (4, 2))] * 5, CF, P, 0.5, TR)
        self.assertEqual(n["worm_damage"], 0)

    def test_a_strike_the_garrison_breaks_holds_after_a_lure(self):
        sps = [spawner(0, 0), spawner(6, 4), spawner(-5, 6)]
        sv = {"evolution": 0.5, "turret": {"range": TR}, "worms": [], "spawners": sps,
              "units": {"medium-biter": 45}}
        with FREE:
            plain, prob = a.plan_strikes(sv, CF, P, 2, (-60, 0), caps=[4, 4])
            box, n = a.size_box([], sps, (-60, 0), [10, 10], [a.defenders_from(sv["units"], sps, [])], CF, P, 0.5, TR)
            lured, prob2 = a.plan_strikes(sv, CF, P, 2, (-60, 0), caps=[4, 4], box=box)
        self.assertTrue(prob)              # 45 medium biters on 8 turrets
        self.assertTrue(lured[0]["lure"])
        self.assertLess(len(lured[0]["defenders"]), 45)
        self.assertTrue(lured[0]["numbers"]["holds"])


class Watch(unittest.TestCase):
    NESTS = [{"x": 0, "y": 0, "spawners": 2, "worms": 1, "cloud_gap": 1, "distance": 50},     # early
             {"x": 30, "y": 0, "spawners": 6, "worms": 9, "cloud_gap": 1, "distance": 60},    # its big neighbour
             {"x": 300, "y": 0, "spawners": 1, "worms": 0, "cloud_gap": 2, "distance": 120},  # early, alone
             {"x": 600, "y": 0, "spawners": 2, "worms": 0, "cloud_gap": 6, "distance": 300},  # too far
             {"x": 900, "y": 0, "spawners": 5, "worms": 3, "cloud_gap": 0, "distance": 10}]   # grown

    def test_early_nests_are_small_alone_and_near(self):
        rows = a.early(self.NESTS)
        self.assertEqual([(r["x"], r["y"]) for r in rows], [(300, 0)])

    def test_new_since_the_last_look(self):
        seen = {a.nest_chunk(self.NESTS[2]): {"spawners": 1, "first": 1.0}}
        self.assertFalse(a.watch_diff(self.NESTS, seen)[0]["new"])
        grown = [dict(n, spawners=2) if n["x"] == 300 else n for n in self.NESTS]
        self.assertTrue(a.watch_diff(grown, seen)[0]["new"])
        self.assertTrue(a.watch_diff(self.NESTS, {})[0]["new"])


class Module(unittest.TestCase):
    def test_a_dry_plan_never_loads_the_module(self):
        with mock.patch.object(a, "call", return_value="ok 2"), \
                mock.patch.object(a.crew, "load", side_effect=AssertionError("loaded")), \
                mock.patch("sys.stderr"):
            self.assertEqual(a.ensure_module(reload=False), 2)
        with mock.patch.object(a, "call", side_effect=RuntimeError("no module")), \
                mock.patch.object(a.crew, "load", side_effect=AssertionError("loaded")):
            with self.assertRaises(SystemExit):
                a.ensure_module(reload=False)

    def test_a_run_loads_an_old_module(self):
        with mock.patch.object(a, "call", return_value="ok 2"), mock.patch.object(a.crew, "load") as load:
            a.ensure_module()
        load.assert_called_once_with("assault")

    def test_versions_agree(self):
        src = (a.ROOT / "lua" / "modules" / "assault.lua").read_text(encoding="utf-8")
        self.assertIn(f"local VERSION = {a.MODULE_VERSION} ", src)


if __name__ == "__main__":
    unittest.main()
