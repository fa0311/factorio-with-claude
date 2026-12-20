"""agent/military.py: the coal drills' ore check and the fixed geometry of the ammo row."""
import types
import unittest

from agent import military as m


class Ore(unittest.TestCase):
    def world(self, ore):
        return types.SimpleNamespace(ore=ore)

    def test_drill_site_area_and_drop(self):
        s = m.drill_site(50, -48, "north")
        self.assertEqual(s[4], (51, -49))
        self.assertIn((49, -49), s[5])
        self.assertIn((53, -45), s[5])
        self.assertEqual(len(s[5]), 25)
        self.assertEqual(len(s[6]), 9)

    def test_one_copper_tile_under_the_corner_is_mixed(self):
        # 2026-12-20: (53,-49) copper under the drill at (51.5,-46.5) clogged the coal belt
        ore = {(x, y): ("coal", 100) for x in range(49, 54) for y in range(-49, -44)}
        ore[(53, -49)] = ("copper-ore", 302)
        self.assertTrue(m.mixed(self.world(ore), m.drill_site(50, -48, "north")))
        self.assertFalse(m.mixed(self.world(ore), m.drill_site(49, -48, "north")))


class AmmoRow(unittest.TestCase):
    def test_machines_do_not_overlap_and_stay_west_of_the_turret(self):
        cols = []
        for x in m.AMMO_PIERCING + [mx for mx, _ in m.AMMO_MAG]:
            cols += [x, x + 1, x + 2]
        self.assertEqual(len(cols), len(set(cols)))
        self.assertGreaterEqual(min(cols), m.WEST)
        self.assertLess(max(cols), m.AMMO_EAST)

    def test_every_piercing_machine_is_fed_by_a_neighbour(self):
        fed = {px for _, ps in m.AMMO_MAG for px in ps}
        self.assertEqual(fed, set(m.AMMO_PIERCING))
        for mx, ps in m.AMMO_MAG:
            for px in ps:
                self.assertIn(px, (mx - 4, mx + 4))   # one inserter column between


if __name__ == "__main__":
    unittest.main()
