"""Offline tests of the oil field table, trunk legs and the refinery unit's geometry
(agent/oil_fields.py, agent/oil_block.py). No game, no runtime/, no plans/."""
import unittest
from unittest import mock

from agent import oil_block, oil_fields as of

RECIPES = {   # 2.1.25 values, as the game reports them
    "basic-oil-processing": {"energy": 5, "ingredients": [["fluid", "crude-oil", 100, 0]],
                             "products": [["fluid", "petroleum-gas", 45, 0]]},
    "advanced-oil-processing": {"energy": 5, "ingredients": [["fluid", "water", 50, 0], ["fluid", "crude-oil", 100, 0]],
                                "products": [["fluid", "heavy-oil", 25, 0], ["fluid", "light-oil", 45, 0],
                                             ["fluid", "petroleum-gas", 55, 0]]},
    "heavy-oil-cracking": {"energy": 2, "ingredients": [["fluid", "water", 30, 0], ["fluid", "heavy-oil", 40, 0]],
                           "products": [["fluid", "light-oil", 30, 0]]},
    "light-oil-cracking": {"energy": 2, "ingredients": [["fluid", "water", 30, 0], ["fluid", "light-oil", 30, 0]],
                           "products": [["fluid", "petroleum-gas", 20, 0]]},
    "plastic-bar": {"energy": 1, "ingredients": [["item", "coal", 1, 0], ["fluid", "petroleum-gas", 20, 0]],
                    "products": [["item", "plastic-bar", 2, 0]]},
    "sulfur": {"energy": 1, "ingredients": [["fluid", "water", 30, 0], ["fluid", "petroleum-gas", 30, 0]],
               "products": [["item", "sulfur", 2, 0]]},
}


class Wells(unittest.TestCase):
    def test_rate_and_floor(self):
        self.assertAlmostEqual(of.rate([300000]), 10.0)
        self.assertAlmostEqual(of.rate([300000], productivity=0.1), 11.0)
        # one hour takes 36,000: 1.2/s less
        self.assertAlmostEqual(of.rate([300000], 1), 8.8)
        self.assertAlmostEqual(of.rate([300000], 1000), 2.0)        # never below 20 %
        self.assertAlmostEqual(of.hours_to_floor([96000]), 1.0)

    def test_mean_between_now_and_later(self):
        m = of.mean_rate([600000], 10)
        self.assertLess(of.rate([600000], 10), m)
        self.assertLess(m, of.rate([600000]))


class Processing(unittest.TestCase):
    def test_gas_per_crude(self):
        with mock.patch.object(of, "recipes", return_value=RECIPES):
            self.assertAlmostEqual(of.gas_per_crude(False), 0.45)
            self.assertAlmostEqual(of.gas_per_crude(True), 0.975)
            self.assertAlmostEqual(of.crude_per_blue(True), 37.5 / 0.975)

    def test_unit_sizing_covers_a_cell(self):
        with mock.patch.object(of, "recipes", return_value=RECIPES):
            sz = oil_block.sizing({"plastic-bar": 315, "sulfur": 52.5})
        for k in ("refineries", "heavy cracking", "light cracking", "plastic plants", "sulfur plants"):
            need, placed = sz[k]
            self.assertLessEqual(need, placed, k)
        self.assertAlmostEqual(sz["gas/s"], 5.25 * 10 + 52.5 / 60 * 15)


MORE_RECIPES = {   # 2.1.25 values
    "battery": {"energy": 4, "ingredients": [["item", "iron-plate", 1, 0], ["item", "copper-plate", 1, 0],
                                             ["fluid", "sulfuric-acid", 20, 0]], "products": [["item", "battery", 1, 0]]},
    "sulfuric-acid": {"energy": 1, "ingredients": [["item", "iron-plate", 1, 0], ["item", "sulfur", 5, 0],
                                                   ["fluid", "water", 100, 0]], "products": [["fluid", "sulfuric-acid", 50, 0]]},
    "lubricant": {"energy": 1, "ingredients": [["fluid", "heavy-oil", 10, 0]], "products": [["fluid", "lubricant", 10, 0]]},
}


class ScienceUnits(unittest.TestCase):
    """The purple and yellow units (docs/science-v2.md): their machines cover the cells' gates."""

    def sizing(self, rates, kind):
        with mock.patch.object(of, "recipes", return_value=RECIPES), \
                mock.patch.object(oil_block, "_recipe", side_effect=lambda n: {**RECIPES, **MORE_RECIPES}[n]):
            return oil_block.sizing(rates, kind)

    def test_purple_unit_covers_65_packs(self):
        sz = self.sizing({"plastic-bar": 433.3}, "purple")
        for k in ("refineries", "heavy cracking", "light cracking", "plastic plants"):
            need, placed = sz[k]
            self.assertLessEqual(need, placed, k)
        self.assertEqual(sz["sulfur plants"], (0, 0))

    def test_yellow_unit_covers_its_gates(self):
        sz = self.sizing({"plastic-bar": 230, "battery": 20, "steel-plate": 10, "sulfuric-acid": 100, "lubricant": 150}, "yellow")
        for k in ("refineries", "heavy cracking", "light cracking", "plastic plants", "sulfur plants",
                  "acid plants", "lubricant plants", "battery plants"):
            need, placed = sz[k]
            self.assertLessEqual(need, placed, k)
        self.assertAlmostEqual(sz["acid/s"], (100 + 20 * 20) / 60)          # the batteries' acid is made here too
        self.assertAlmostEqual(sz["sulfur/s"], sz["acid/s"] / 10)
        self.assertAlmostEqual(sz["iron/s"], sz["acid/s"] / 50 + 20 / 60)
        self.assertGreater(sz["battery plants"][0], 1)                       # one plant makes 15/min

    def test_purple_plants_fit_west_of_the_refineries(self):
        K = oil_block.KINDS["purple"]
        pl = K["plastic_plants"]
        self.assertLess(pl[-1] + 2, oil_block.REFINERIES[0] - 1)            # a free column for the pole
        self.assertTrue(all(b - a >= 4 for a, b in zip(pl, pl[1:])))
        self.assertLess(K["plastic_col"], pl[0])                             # the belt turns north west of them
        self.assertEqual(K["coal_col"], pl[0])                               # coal gate under the first plant


class UnitGeometry(unittest.TestCase):
    def test_chem_dives_miss_refinery_dives(self):
        cols = oil_block.chem_columns()
        refinery = {r + d for r in oil_block.REFINERIES for d in (0, 2)}
        sul, heavy, lights = cols[0], cols[1], cols[2:]
        for c in lights:
            self.assertNotIn(c, refinery)
        self.assertNotIn(heavy + 4, refinery)
        self.assertNotIn(sul + 4, refinery)
        for a, b in zip(cols, cols[1:]):
            self.assertGreaterEqual(b - a, oil_block.CHEM_PITCH)
            self.assertLessEqual(b - a - 3, 10)       # the water chain's underground pair reaches

    def test_unit_fits_its_apron_width(self):
        self.assertLessEqual(oil_block.unit_width(), 50)


class Trunk(unittest.TestCase):
    def test_legs_stay_under_the_extent(self):
        pts = [(16 + 32 * k, 16) for k in range(60)]             # 1,900 tiles east
        sites = of.pump_sites(pts, (0, 0, 30, 30), (1900, 0, 1950, 4))
        edges = [0] + sites + [len(pts) - 1]
        for a, b in zip(edges, edges[1:]):
            self.assertLessEqual(pts[b][0] - pts[a][0], of.LEG)
        self.assertGreaterEqual(len(sites), 1900 // of.LEG)

    def test_expand_route_fills_underground_gaps(self):
        self.assertEqual(of.expand_route([(0, 0), (3, 0), (3, 2)]), [(0, 0), (1, 0), (2, 0), (3, 0), (3, 1), (3, 2)])

    def test_heading(self):
        self.assertEqual(of.heading_of((0, 0), (5, 1)), "east")
        self.assertEqual(of.heading_of((0, 0), (1, -5)), "north")


class Clearance(unittest.TestCase):
    """A field plan keeps NEST_CLEAR from every spawner and worm, worms by their range."""

    def _clear(self, enemies, extra=()):
        import sqlite3
        con = sqlite3.connect(":memory:")
        con.execute("create table entity (name, type, force, x, y)")
        con.executemany("insert into entity values (?, ?, 'enemy', ?, ?)", enemies)
        return of.Clearance(con, extra=list(extra))

    def test_spawner_and_worm_ranges(self):
        c = self._clear([("biter-spawner", "unit-spawner", 0.0, 0.0), ("big-worm-turret", "turret", 300.0, 0.0)])
        self.assertTrue(c.ok(41, 0))
        self.assertFalse(c.ok(30, 0))
        self.assertFalse(c.ok(300 + 45, 0))                    # big worm: 38 + margin
        self.assertTrue(c.ok(300 + of.WORM_RANGE["big-worm-turret"] + of.WORM_MARGIN + 1, 0))

    def test_scout_nests_get_slack(self):
        c = self._clear([], extra=[(0.0, 0.0, 16.0)])
        self.assertFalse(c.ok(50, 0))
        self.assertTrue(c.ok(57, 0))

    def test_guard_refuses_ground_and_breaches_list_pieces(self):
        c = self._clear([("small-worm-turret", "turret", 0.0, 0.0)])

        class P:
            entities = [{"item": "pipe", "x": 10.5, "y": 0.5}, {"item": "pipe", "x": 80.5, "y": 0.5}]
            _can = staticmethod(lambda x, y: True)
            footprint = staticmethod(lambda e: [(int(e["x"]), int(e["y"]))])
        p = c.guard(P())
        self.assertFalse(p._can(10, 0))
        self.assertTrue(p._can(80, 0))
        self.assertEqual([b[1] for b in c.breaches(p)], [(10, 0)])


if __name__ == "__main__":
    unittest.main()
