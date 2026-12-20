"""agent/assault.py, turret creep with made turrets and piercing magazines: pure arithmetic only
(no game, no runtime/ files). The facts are the 2.1.25 prototypes as read on 2026-12-20."""
import math
import unittest
from unittest import mock

from agent import assault as a

CF = {
    "ammo": {"piercing-rounds-magazine": 8, "firearm-magazine": 5},
    "ammo_bonus": 0.2, "turret_bonus": 0.2, "speed": 0.3, "cooldown": 6,
    "res": {"small-worm-turret": [0, 0], "medium-worm-turret": [5, 0], "big-worm-turret": [10, 0],
            "biter-spawner": [2, 0.15], "spitter-spawner": [2, 0.15], "small-biter": [0, 0],
            "medium-biter": [4, 0.1], "big-biter": [8, 0.1]},
    "mod": {"small-worm-turret": 36, "medium-worm-turret": 48, "big-worm-turret": 72},
    "range": {"small-worm-turret": 25, "medium-worm-turret": 30, "big-worm-turret": 38},
    "hp": {"small-worm-turret": 200, "medium-worm-turret": 500, "big-worm-turret": 1500, "small-biter": 15,
           "medium-biter": 75, "big-biter": 375, "small-spitter": 10, "medium-spitter": 50, "biter-spawner": 350},
    "spawn": {"biter-spawner": {"small-biter": [[0.0, 0.3], [0.6, 0.0]], "medium-biter": [[0.2, 0.0], [0.6, 0.3], [0.7, 0.1]],
                                "big-biter": [[0.5, 0.0], [1.0, 0.4]]}},
    "turret_hp": 400, "run": 9.0, "worker_hp": 250,
}
TR = 18


def worm(name, x, y):
    return {"name": name, "x": x, "y": y, "hp": CF["hp"][name], "range": CF["range"][name]}


class Damage(unittest.TestCase):
    def test_turret_numbers_from_the_prototypes(self):
        self.assertAlmostEqual(a.turret_rate(CF), 13.0)
        # 8 x 1.4 = 11.2 a bullet; the medium worm's flat 5 leaves 6.2
        self.assertAlmostEqual(a.turret_hit(CF, "piercing-rounds-magazine", "medium-worm-turret"), 6.2, places=6)
        self.assertAlmostEqual(a.turret_dps(CF, "piercing-rounds-magazine", "medium-worm-turret"), 80.6, places=6)
        # firearm magazines hardly scratch it: 7 - 5 = 2
        self.assertAlmostEqual(a.turret_hit(CF, "firearm-magazine", "medium-worm-turret"), 2.0, places=6)
        # a big biter (flat 8, 10 %) takes 2.88 of a piercing bullet
        self.assertAlmostEqual(a.turret_hit(CF, "piercing-rounds-magazine", "big-biter"), 2.88, places=6)

    def test_worm_fire_scales_with_the_damage_modifier(self):
        self.assertAlmostEqual(a.worm_dps(CF, "small-worm-turret"), a.WORM_DPS)
        self.assertAlmostEqual(a.worm_dps(CF, "medium-worm-turret"), a.WORM_DPS * 48 / 36)

    def test_unit_mix_follows_evolution(self):
        sv = {"spawners": [{"name": "biter-spawner"}], "evolution": 0.5}
        mix = a.unit_mix(sv, CF)
        self.assertAlmostEqual(sum(mix.values()), 1.0)
        self.assertGreater(mix["medium-biter"], mix["small-biter"])
        self.assertEqual(mix["big-biter"], 0.0)


class Geometry(unittest.TestCase):
    def test_small_worms_are_crept_and_medium_ones_need_a_salvo(self):
        self.assertEqual(a.strike_depth(worm("small-worm-turret", 0, 0), TR), 0.0)
        self.assertAlmostEqual(a.strike_depth(worm("medium-worm-turret", 0, 0), TR), 30.8 - 9.8 - 17.7)

    def test_salvo_geometry_without_the_game(self):
        m = worm("medium-worm-turret", 0, 0)
        step = a.worm_step(m, [m], [], (-60, 0), TR, 4, CF, "piercing-rounds-magazine", pick=False)
        self.assertEqual(step["kind"], "salvo")
        self.assertGreaterEqual(a.d(step["pre"], (0, 0)), m["range"] + a.WORM_MARGIN - 0.1)   # waits outside
        inside = a.d(step["stand"], (0, 0))
        self.assertLess(inside, m["range"])                                               # steps in
        self.assertLessEqual(inside - a.REACH_USED, TR - a.RANGE_USED)                    # and reaches
        self.assertLess(step["pre"][0], 0)                                                # on the side it came from

    def test_salvo_stands_keep_out_of_other_worms(self):
        m = worm("medium-worm-turret", 0, 0)
        s = worm("small-worm-turret", -20, 0)      # covers the straight approach from the west
        step = a.worm_step(m, [m, s], [], (-60, 0), TR, 4, CF, "piercing-rounds-magazine", pick=False)
        for p in (step["pre"], step["stand"]):
            self.assertGreaterEqual(a.d(p, (-20, 0)), s["range"] + a.WORM_MARGIN)

    def test_salvo_picks_sites_and_counts_the_worms_that_reach_them(self):
        m = worm("medium-worm-turret", 0, 0)
        s = worm("small-worm-turret", 3, 3)
        with mock.patch.object(a, "placeable", lambda pts: [True] * len(pts)):
            step = a.worm_step(m, [m, s], [], (0, 60), TR, 4, CF, "piercing-rounds-magazine")
        self.assertEqual(len(step["sites"]), 4)
        for t in step["sites"]:
            self.assertLessEqual(a.d(t, (0, 0)), TR - a.RANGE_USED)
            self.assertLessEqual(a.d(t, step["stand"]), a.REACH_USED)
        for t in step["sites"]:
            for u in step["sites"]:
                if t != u:
                    self.assertGreaterEqual(max(abs(t[0] - u[0]), abs(t[1] - u[1])), 2)   # 2x2 turrets apart
        self.assertEqual(step["numbers"]["others"], 1)


class Walks(unittest.TestCase):
    def test_a_clear_walk_is_straight(self):
        w = [worm("small-worm-turret", 0, 0)]
        self.assertEqual(a.detour((-40, 30), (40, 30), w, (0, 0)), [(40, 30)])

    def test_a_walk_across_the_nest_goes_round_every_range(self):
        ws = [worm("small-worm-turret", 0, 0), worm("medium-worm-turret", 5, 5)]
        start, goal = (-36, 0), (36, 5)
        pts = [start] + a.detour(start, goal, ws, (2, 2))
        self.assertGreater(len(pts), 3)
        for p, q in zip(pts[1:-2], pts[2:-1]):          # the ring itself
            self.assertTrue(a.clear_line(p, q, ws))
        for p in pts[1:-1]:
            self.assertTrue(a.safe(p, ws))


class Safety(unittest.TestCase):
    def test_a_salvo_of_four_out_trades_a_lone_medium_worm(self):
        m = worm("medium-worm-turret", 0, 0)
        n = a.salvo_numbers(m, 30 - 26.0, 4, CF, "piercing-rounds-magazine")
        self.assertAlmostEqual(n["kill"], a.TURRET_SETUP + 500 / (4 * 80.6), places=3)
        self.assertLess(n["turret_damage"], CF["turret_hp"] / a.SAFETY)
        self.assertLess(n["worker_damage"], CF["worker_hp"] / a.SAFETY)   # never pulled back hurt
        self.assertTrue(a.salvo_ok(n))

    def test_firearm_magazines_against_a_medium_worm_are_not_enough(self):
        m = worm("medium-worm-turret", 0, 0)
        piercing = a.salvo_numbers(m, 4, 4, CF, "piercing-rounds-magazine")
        firearm = a.salvo_numbers(m, 4, 4, CF, "firearm-magazine")
        # 2 against 6.2 a bullet: three times as long under its fire
        self.assertGreater(firearm["kill"] - a.TURRET_SETUP, 3 * (piercing["kill"] - a.TURRET_SETUP))
        self.assertLess(firearm["turret_margin"], piercing["turret_margin"])

    def test_worms_around_it_cost_margin_and_a_pair_wins_it_back(self):
        m = worm("medium-worm-turret", 0, 0)
        others = [worm("small-worm-turret", 3, 0), worm("small-worm-turret", 0, 3), worm("small-worm-turret", -3, 0)]
        one = a.salvo_numbers(m, 4, 4, CF, "piercing-rounds-magazine", others)
        two = a.salvo_numbers(m, 4, 8, CF, "piercing-rounds-magazine", others)
        alone = a.salvo_numbers(m, 4, 4, CF, "piercing-rounds-magazine")
        self.assertLess(one["turret_margin"], alone["turret_margin"])
        self.assertGreater(two["turret_margin"], one["turret_margin"])
        self.assertEqual(one["worker_damage"], alone["worker_damage"])   # the worker stands outside the others

    def test_kill_order_takes_the_quick_kills_first(self):
        m = worm("medium-worm-turret", 0, 0)
        s = worm("small-worm-turret", 3, 0)
        names = [w["name"] for w, _ in a.kill_order([m, s], 4, CF, "piercing-rounds-magazine")]
        self.assertEqual(names, ["small-worm-turret", "medium-worm-turret"])
        self.assertEqual(a.priority(["medium-worm-turret", "small-worm-turret", "small-worm-turret"], CF),
                         ["small-worm-turret", "medium-worm-turret"])

    def test_a_creep_step_keeps_the_worker_out_of_range(self):
        s = worm("small-worm-turret", 0, 0)
        n = a.salvo_numbers(s, 0, 3, CF, "piercing-rounds-magazine")
        self.assertEqual(n["exposure"], 0.0)
        self.assertEqual(n["worker_margin"], math.inf)

    def test_choose_takes_creep_with_a_salvo_where_it_said_none(self):
        sv = {"worms": [worm("medium-worm-turret", 0, 0)] + [worm("small-worm-turret", 10, i) for i in range(3)],
              "spawners": [{"name": "biter-spawner", "x": 5, "y": 5, "hp": 1108}], "units": {},
              "turret": {"range": TR, "hp": 400}, "character": {"hp": 250, "build": 10}, "evolution": 0.5}
        with mock.patch.object(a, "creep_facts", lambda: CF):
            mode, why = a.choose(sv)
        self.assertEqual(mode, "creep")
        self.assertIn("salvo", why)


class Kit(unittest.TestCase):
    INFO = {"recipes": {
        "gun-turret": {"enabled": True, "categories": ["crafting"], "ingredients": [["iron-plate", 20]], "makes": 1, "energy": 8},
        "piercing-rounds-magazine": {"enabled": True, "categories": ["crafting"], "ingredients": [["iron-plate", 4]],
                                     "makes": 1, "energy": 6},
        "submachine-gun": {"enabled": True, "categories": ["crafting"], "ingredients": [["iron-plate", 10]], "makes": 1, "energy": 10},
        "light-armor": {"enabled": True, "categories": ["crafting"], "ingredients": [["iron-plate", 40]], "makes": 1, "energy": 3},
        "repair-pack": {"enabled": True, "categories": ["crafting"], "ingredients": [["iron-plate", 2]], "makes": 1, "energy": 0.5}}}

    def info(self, **chest):
        return dict(self.INFO, stock=[{"iron-plate": 100000}, dict(chest)])

    def test_made_things_come_from_the_chests(self):
        info = self.info(**{"gun-turret": 8, "piercing-rounds-magazine": 400, "submachine-gun": 2, "light-armor": 2,
                            "repair-pack": 2 * a.REPAIR})
        kits, _, problem = a.kit_for(2, 4 * a.LOAD + 30, "piercing-rounds-magazine", info=info, turrets=4)
        self.assertIsNone(problem)
        taken = sum((k.takes for k in kits), a.Counter())
        self.assertEqual(taken[(1, "gun-turret")], 8)
        self.assertEqual(taken[(1, "piercing-rounds-magazine")], 2 * (4 * a.LOAD + 30))
        self.assertEqual(taken[(1, "repair-pack")], 2 * a.REPAIR)
        self.assertFalse(any(k.crafts for k in kits))

    def test_no_turret_or_magazine_is_hand_crafted(self):
        info = self.info(**{"gun-turret": 3, "piercing-rounds-magazine": 400, "repair-pack": 2 * a.REPAIR})
        _, _, problem = a.kit_for(1, 30, "piercing-rounds-magazine", info=info, turrets=4)
        self.assertIn("gun-turret", problem)
        self.assertIn("lack made", problem)

    def test_ammo_choice_falls_back_to_what_the_chests_hold(self):
        sv = {"worms": [worm("small-worm-turret", 0, 0)], "spawners": [{"name": "biter-spawner", "hp": 1108}],
              "units": {"small-biter": 10}, "evolution": 0.5}
        need = a.creep_carry(sv, CF, "piercing-rounds-magazine", 2, 4)
        self.assertEqual(a.pick_ammo(sv, CF, {"piercing-rounds-magazine": need}, 2, 4), "piercing-rounds-magazine")
        self.assertEqual(a.pick_ammo(sv, CF, {"piercing-rounds-magazine": need - 1, "firearm-magazine": 99999}, 2, 4),
                         "firearm-magazine")
        self.assertIsNone(a.pick_ammo(sv, CF, {}, 2, 4))


if __name__ == "__main__":
    unittest.main()
