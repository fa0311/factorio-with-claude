"""agent/assault.py, strikes (2026-12-20): no turret holds a position, every step is a strike that
kills what it reaches within seconds and is picked up at once; withdraw only when no strike holds.
Pure arithmetic (no game): the facts are the 2.1.25 prototypes as read on 2026-12-20."""
import math
import unittest
from unittest import mock

from agent import assault as a
from tests.test_assault_creep import CF as BASE, worm

CF = dict(BASE)
CF.update({
    "hp": dict(BASE["hp"], **{"spitter-spawner": 350, "small-spitter": 10, "medium-spitter": 50}),
    "res": dict(BASE["res"], **{"small-spitter": [0, 0], "medium-spitter": [0, 0]}),
    "units": {
        "small-biter": {"cooldown": 35, "range": 0.5, "kind": "projectile", "mod": 1, "damage": [[7, "physical"]],
                        "speed": 12.0, "radius": 0.28},
        "medium-biter": {"cooldown": 35, "range": 1, "kind": "projectile", "mod": 1, "damage": [[15, "physical"]],
                         "speed": 14.4, "radius": 0.42},
        "big-biter": {"cooldown": 35, "range": 1.5, "kind": "projectile", "mod": 1, "damage": [[30, "physical"]],
                      "speed": 13.8, "radius": 0.56},
        "small-spitter": {"cooldown": 100, "range": 13, "kind": "stream", "mod": 12, "damage": {}, "speed": 11.1,
                          "radius": 0.42},
        "medium-spitter": {"cooldown": 100, "range": 14, "kind": "stream", "mod": 24, "damage": {}, "speed": 9.9,
                           "radius": 0.56},
    },
    "spawner": {"biter-spawner": {"cool": {"min": 360, "max": 150}, "owned": 7, "defensive": 7, "heal": 1.2},
                "spitter-spawner": {"cool": {"min": 360, "max": 150}, "owned": 7, "defensive": 7, "heal": 1.2}},
    "spawn": dict(BASE["spawn"], **{"spitter-spawner": {"small-spitter": [[0.0, 0.3], [0.7, 0.0]],
                                                        "medium-spitter": [[0.3, 0.0], [0.8, 0.4]]}}),
    "turret_res": {}, "mag": {"piercing-rounds-magazine": 10, "firearm-magazine": 10},
    "stack": {"piercing-rounds-magazine": 100, "firearm-magazine": 100, "gun-turret": 50},
})
P = "piercing-rounds-magazine"
TR = 18


def spawner(x, y, hp=1112, name="biter-spawner"):
    return {"name": name, "x": x, "y": y, "hp": hp}


def ring(c, r, n):
    return [(round(c[0] + r * math.cos(2 * math.pi * i / n)), round(c[1] + r * math.sin(2 * math.pi * i / n)))
            for i in range(n)]


class Numbers(unittest.TestCase):
    def test_unit_fire_from_the_prototypes(self):
        self.assertAlmostEqual(a.unit_dps(CF, "medium-biter"), 15 * 60 / 35)
        self.assertAlmostEqual(a.unit_dps(CF, "small-spitter"), 12 * 60 / 100)     # stream: modifier x STREAM_BASE
        self.assertEqual(a.unit_dps(CF, "no-such-unit"), 0.0)

    def test_spawn_cooldown_follows_evolution(self):
        self.assertAlmostEqual(a.spawn_seconds(CF, "biter-spawner", 0.0), 6.0)
        self.assertAlmostEqual(a.spawn_seconds(CF, "biter-spawner", 0.5), 4.25)
        self.assertAlmostEqual(a.spawn_seconds(CF, "biter-spawner", 1.0), 2.5)

    def test_priority_is_smiths_rule_with_spawners_last(self):
        order = a.threat_rank(CF, P, ["biter-spawner", "small-worm-turret", "medium-biter", "small-biter"])
        self.assertEqual(order[-1], "biter-spawner")
        self.assertLess(order.index("small-biter"), order.index("small-worm-turret"))

    def test_brood_keeps_the_shares_without_dice(self):
        b = a.Brood({"medium-biter": 0.75, "small-biter": 0.25})
        made = a.Counter(b.next() for _ in range(40))
        self.assertEqual(made, {"medium-biter": 30, "small-biter": 10})

    def test_refill_is_what_the_spawners_keep(self):
        sps = [spawner(0, 0), spawner(10, 0)]
        self.assertEqual(len(a.refill(sps, CF, 0.5)), 14)

    def test_melee_room_round_a_turret(self):
        self.assertEqual(a.melee_room(CF, CF["units"]["medium-biter"]), 15)


class Sim(unittest.TestCase):
    def test_nothing_in_reach_is_no_strike(self):
        self.assertIsNone(a.strike_sim([(100, 100)], [], [spawner(0, 0)], "spawner", [], CF, P, 0.5, TR))

    def test_spawners_die_before_their_brood_can_kill_a_turret(self):
        sps = [spawner(x, y) for x, y in ((0, 0), (8, 3), (-6, 5), (3, -8))]
        sites = ring((0, 0), 11, 16)
        n = a.strike_sim(sites, [], sps, "spawner", [], CF, P, 0.5, TR)
        self.assertTrue(n["done"])
        self.assertEqual(len(n["targets"]), 4)
        # 4 x 1112 HP against 16 x 102/s: ~3 s after the 1 s setup
        self.assertLess(n["kill"], a.STRIKE_SECONDS)
        # every spawner makes one unit at t=0 and one every 4.25 s while it lives
        self.assertLessEqual(n["spawned"], 4 * (math.floor(n["kill"] / 4.25) + 1))
        self.assertLess(n["brood_damage"], CF["turret_hp"])
        self.assertGreater(n["margin"], a.STRIKE_SAFETY)

    def test_more_turrets_kill_sooner_and_take_less(self):
        sps = [spawner(0, 0), spawner(6, 0)]
        few = a.strike_sim(ring((3, 0), 12, 4), [], sps, "spawner", [("medium-biter", (0, 0))] * 14, CF, P, 0.5, TR)
        many = a.strike_sim(ring((3, 0), 12, 16), [], sps, "spawner", [("medium-biter", (0, 0))] * 14, CF, P, 0.5, TR)
        self.assertLess(many["kill"], few["kill"])
        self.assertLess(many["worst"], few["worst"])

    def test_a_worm_fires_at_its_nearest_turret_only(self):
        w = worm("small-worm-turret", 0, 0)
        near, far = (15, 0), (0, 17)
        n = a.strike_sim([near, far], [w], [], "worm", [], CF, P, 0.5, TR)
        self.assertTrue(n["done"])
        # the worm's fire lands on one turret, the worst is one worm's worth, and it stops when the
        # worm dies (TURRET_LIFT counts only for worms that out-live the strike)
        dps = a.worm_dps(CF, "small-worm-turret")
        self.assertAlmostEqual(n["worm_damage"], dps * n["kill"], delta=dps / a.turret_rate(CF) + 0.1)   # one step

    def test_a_worm_out_of_turret_reach_fires_the_whole_strike(self):
        target, shooter = worm("small-worm-turret", 0, 0), worm("small-worm-turret", 40, 0)
        site = (17, 0)          # 17 from the target, 23 from the shooter (turret range 18, worm range 25)
        n = a.strike_sim([site], [target, shooter], [], "worm", [], CF, P, 0.5, TR)
        self.assertEqual(n["targets"], [(0, 0)])
        self.assertGreater(n["worm_damage"], 1.9 * a.worm_dps(CF, "small-worm-turret") * n["kill"])

    def test_magazines_are_counted_per_turret(self):
        n = a.strike_sim([(10, 0), (-10, 0)], [], [spawner(0, 0)], "spawner", [], CF, P, 0.5, TR)
        self.assertEqual(len(n["mags"]), 2)
        self.assertEqual(n["fired"], math.ceil(sum(n["bullets"]) / 10))
        self.assertGreaterEqual(a.strike_load(n), a.LOAD)
        self.assertGreaterEqual(a.strike_load(n), max(n["mags"]) * a.LOAD_SPARE)


class Plan(unittest.TestCase):
    def test_no_base_line_stage_is_left(self):
        self.assertFalse(hasattr(a, "base_stands"))
        self.assertFalse(hasattr(a.Run, "base"))

    def test_a_creep_part_fills_up_with_guards_outside_every_range(self):
        w = worm("small-worm-turret", 0, 0)
        with mock.patch.object(a, "placeable", lambda pts: [True] * len(pts)):
            p = a.worm_part(w, [w], [], (-60, 0), TR, 8)
        self.assertEqual(p["kind"], "creep")
        lens = p["sites"][:len(p["sites"]) - p["guards"]]
        self.assertGreaterEqual(len(lens), 2)
        self.assertGreater(p["guards"], 0)
        for t in lens:
            self.assertLessEqual(a.d(t, (0, 0)), TR - a.RANGE_USED)
        for t in p["sites"][len(lens):]:
            self.assertGreaterEqual(a.d(t, (0, 0)), w["range"] + a.TURRET_HALF)
        for t in p["sites"]:
            self.assertLessEqual(a.d(t, p["stand"]), a.REACH_USED)
        self.assertGreaterEqual(a.d(p["stand"], (0, 0)), w["range"] + a.WORM_MARGIN - 0.1)   # never in range

    def test_carry_holds_the_reserve_and_the_loads(self):
        n = {"mags": [3, 3, 2, 2], "fired": 10}
        strikes = [{"numbers": n, "load": 12, "parts": [{"worker": 0, "sites": [(0, 0), (2, 0)]},
                                                         {"worker": 1, "sites": [(4, 0), (6, 0)]}]},
                   {"numbers": n, "load": 12, "parts": [{"worker": 0, "sites": [(0, 0), (2, 0), (4, 0), (6, 0)]}]}]
        turrets, mags, fired, load = a.strike_carry(strikes, 2)
        self.assertEqual(turrets, 4 + a.RESERVE_TURRETS)
        # worker 0: 6 fired before the second strike + 4 turrets x 12 loaded, + reserve, + its gun
        self.assertEqual(mags, 6 + 48 + math.ceil(a.AMMO_RESERVE * 16) + a.RESERVE_TURRETS * 12 + a.OWN)
        self.assertEqual(fired[0], 16)


class Commitment(unittest.TestCase):
    def run_with(self, workers):
        plan = {"survey": {"turret": {"range": TR, "hp": 400}, "spawners": [], "worms": []}, "facts": CF,
                "ammo": P, "turrets": 6, "mags": 100}
        return a.Run(plan, list(workers))

    def state(self, workers, retreats=None, abort=False):
        return {"workers": workers, "retreats": retreats or {}, "abort": abort, "lost": {}, "turrets": []}

    def test_a_hurt_worker_steps_back_and_the_others_carry_on(self):
        r = self.run_with(["a", "b"])
        w = {"hp": 100, "ammo": 10, "gun": 1, "hold": True, "x": 0, "y": 0}
        with mock.patch.object(a, "log"):
            r.check(self.state({"a": dict(w), "b": dict(w, hp=250)}, {"a": {"tick": 5, "why": "hurt"}}))
        self.assertEqual(r.ready(), ["b"])
        with mock.patch.object(a, "log"):
            r.check(self.state({"a": dict(w, hp=240), "b": dict(w, hp=250)}, {"a": {"tick": 5, "why": "hurt"}}))
        self.assertEqual(r.ready(), ["a", "b"])                    # healed: back in the squad

    def test_a_fallen_worker_is_counted_not_a_withdrawal(self):
        r = self.run_with(["a", "b"])
        w = {"hp": 250, "ammo": 10, "gun": 1, "hold": True, "x": 0, "y": 0}
        with mock.patch.object(a, "log"):
            r.check(self.state({"b": w}))
        self.assertEqual(r.active, ["b"])
        with self.assertRaises(a.Withdraw):
            with mock.patch.object(a, "log"):
                r.check(self.state({}))

    def test_abort_still_withdraws(self):
        r = self.run_with(["a"])
        with self.assertRaises(a.Withdraw):
            r.check(self.state({"a": {"hp": 250}}, abort=True))


if __name__ == "__main__":
    unittest.main()
