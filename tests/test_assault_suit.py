"""Assault workers' suits (2026-12-20): armour grid layout, shields from the chests, the shield in
the worker margin, the step-in intercept, the kit and bin/arsenal's suit orders. No game: the
facts are the 2.1.25 prototypes as read on 2026-12-20 (modular armour 5x5, energy shield 2x2 50
points, solar panel equipment 1x1 30 kW)."""
import unittest
from unittest import mock

from agent import arsenal as ar
from agent import assault as a
from tests.test_assault_lure import CF as LURE, P

EQ = {"energy-shield-equipment": {"w": 2, "h": 2, "shield": 50, "eps": 20000, "prod": 0, "buffer": 120000},
      "solar-panel-equipment": {"w": 1, "h": 1, "shield": 0, "eps": 0, "prod": 30000, "buffer": 0}}
CF = dict(LURE, grid={"modular-armor": [5, 5], "power-armor": [6, 8]}, equip=EQ,
          enabled=dict(LURE["enabled"], **{"modular-armor": True, "energy-shield-equipment": True,
                                           "solar-panel-equipment": True}))


class Layout(unittest.TestCase):
    def test_modular_armour_takes_four_shields_and_nine_panels(self):
        self.assertEqual(a.suit_layout([5, 5], [2, 2], [1, 1]), (4, 9))

    def test_a_full_pack_leaves_room_for_a_generator(self):
        self.assertEqual(a.suit_layout([6, 8], [2, 2], [1, 1]), (11, 4))
        self.assertEqual(a.suit_layout([2, 2], [2, 2], [1, 1]), (0, 0))   # a shield alone never charges

    def test_no_grid_no_suit(self):
        self.assertEqual(a.suit_layout(None, [2, 2], [1, 1]), (0, 0))


class Suit(unittest.TestCase):
    def test_shields_and_panels_the_chests_hold_for_everyone(self):
        have = {"energy-shield-equipment": 9, "solar-panel-equipment": 30}
        suit, shield, note = a.pick_suit("modular-armor", have, 2, CF)
        self.assertEqual(suit, {"energy-shield-equipment": 4, "solar-panel-equipment": 9})
        self.assertEqual(shield, 200)
        self.assertIsNone(note)
        suit, shield, _ = a.pick_suit("modular-armor", have, 3, CF)   # 9 // 3 shields each
        self.assertEqual((suit["energy-shield-equipment"], shield), (3, 150))

    def test_no_generator_no_shield_and_said(self):
        suit, shield, note = a.pick_suit("modular-armor", {"energy-shield-equipment": 8}, 2, CF)
        self.assertEqual((suit, shield), ({}, 0.0))
        self.assertIn("no shield", note)

    def test_armour_without_grid(self):
        self.assertEqual(a.pick_suit("heavy-armor", {"energy-shield-equipment": 8}, 2, CF), ({}, 0.0, None))

    def test_the_shield_is_in_every_worker_margin(self):
        self.assertEqual(a.worker_pool(dict(CF, shield=200.0)), 450)
        self.assertEqual(a.worker_pool(CF), 250)

    def test_the_kit_takes_the_suit(self):
        info = {"stock": [{"modular-armor": 2, "energy-shield-equipment": 8, "solar-panel-equipment": 18,
                           "gun-turret": 10, "submachine-gun": 2, "piercing-rounds-magazine": 100,
                           "repair-pack": 50}], "recipes": {}}
        with mock.patch.object(a, "SOURCES", [{"chest": [0, 0], "stand": [0, 0]}]):
            kits, _, problem = a.kit_for(2, 20, P, info=info, turrets=2, armour="modular-armor",
                                         suit={"energy-shield-equipment": 4, "solar-panel-equipment": 9})
        self.assertIsNone(problem)
        taken = a.Counter()
        for k in kits:
            for (_, item), n in k.takes.items():
                taken[item] += n
        self.assertEqual((taken["modular-armor"], taken["energy-shield-equipment"], taken["solar-panel-equipment"]),
                         (2, 8, 18))


class Intercept(unittest.TestCase):
    def test_a_unit_meets_the_worker_on_its_walk_not_at_its_stand(self):
        walk = [(0.0, 0.0), (36.0, 0.0)]     # 4 s at 9 tiles/s
        # a biter standing at the stand: it could be there at once, the worker only after 4 s;
        # they meet half way-ish (closing at 9 + 14 tiles/s over 36 - 2 tiles)
        t = a.intercept((36.0, 0.0), 14.0, 2.0, 0.0, walk, 9.0, 0.0)
        self.assertAlmostEqual(t, 34 / 23, delta=0.11)

    def test_never_later_than_both_at_the_stand(self):
        walk = [(0.0, 0.0), (9.0, 0.0)]
        t = a.intercept((200.0, 0.0), 10.0, 1.0, 0.0, walk, 9.0, 19.0)
        self.assertLessEqual(t, 19.0)
        self.assertGreaterEqual(t, 1.0)

    def test_a_worker_already_standing(self):
        # 4 tiles to run at 10 tiles/s from t0 = 2: the stand-alone answer
        self.assertAlmostEqual(a.intercept((5.0, 0.0), 10.0, 1.0, 2.0, [(0.0, 0.0)], 9.0, 2.4), 2.4, delta=0.11)


R = {
    "modular-armor": {"enabled": True, "hand": True, "seconds": 15, "yield": 1, "stack": 1, "grid": [5, 5],
                      "ingredients": {"steel-plate": 50, "advanced-circuit": 30}},
    "heavy-armor": {"enabled": True, "hand": True, "seconds": 8, "yield": 1, "stack": 1,
                    "ingredients": {"copper-plate": 100, "steel-plate": 50}},
    "power-armor": {"enabled": True, "hand": True, "seconds": 20, "yield": 1, "stack": 1, "grid": [6, 8],
                    "ingredients": {"steel-plate": 40, "processing-unit": 40}},
    "processing-unit": {"enabled": True, "hand": False, "seconds": 10, "yield": 1,
                        "ingredients": {"advanced-circuit": 2}},
    "energy-shield-equipment": {"enabled": True, "hand": True, "seconds": 10, "yield": 1, "shape": [2, 2],
                                "ingredients": {"steel-plate": 10, "advanced-circuit": 5}},
    "solar-panel-equipment": {"enabled": True, "hand": True, "seconds": 10, "yield": 1, "shape": [1, 1],
                              "ingredients": {"steel-plate": 5, "advanced-circuit": 2, "solar-panel": 1}},
    "solar-panel": {"enabled": True, "hand": True, "seconds": 10, "yield": 1,
                    "ingredients": {"steel-plate": 5, "copper-plate": 5, "electronic-circuit": 15}},
    "electronic-circuit": {"enabled": True, "hand": True, "seconds": 0.5, "yield": 1,
                           "ingredients": {"iron-plate": 1, "copper-cable": 3}},
    "copper-cable": {"enabled": True, "hand": True, "seconds": 0.5, "yield": 2, "ingredients": {"copper-plate": 1}},
}


class ArsenalSuits(unittest.TestCase):
    def test_the_best_hand_made_armour_and_its_grid(self):
        cfg = ar.merged(ar.DEFAULTS, {})
        got = ar.suit_orders(cfg, R)
        # power armour needs processing units (a fluid recipe): modular armour is the best by hand
        self.assertEqual({k: v["target"] for k, v in got.items()},
                         {"modular-armor": 4, "energy-shield-equipment": 16, "solar-panel-equipment": 36})

    def test_config_orders_win_and_zero_suits_is_none(self):
        cfg = ar.merged(ar.DEFAULTS, {"orders": {"modular-armor": {"target": 1}}})
        self.assertEqual(ar.all_orders(cfg, R)["modular-armor"]["target"], 1)
        self.assertEqual(ar.suit_orders(dict(cfg, suits=0), R), {})

    def test_advanced_circuits_are_taken_not_made(self):
        raw, _ = ar.expand(R, "modular-armor")
        self.assertEqual(raw, {"steel-plate": 50, "advanced-circuit": 30})

    def test_suit_orders_are_open_orders(self):
        cfg = ar.merged(ar.DEFAULTS, {"orders": {}})
        items = [o[0] for o in ar.open_orders(cfg, R, {}, {})]
        self.assertEqual(sorted(items), ["energy-shield-equipment", "modular-armor", "solar-panel-equipment"])


if __name__ == "__main__":
    unittest.main()
