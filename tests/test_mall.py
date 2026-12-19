"""agent/mall.py offline: sizing from the queue, unit choice, and the mall-2 band layout."""
import unittest

from agent import mall
from agent.layout import Bus, Plan
from tests.fakes import Sandbox, footprint, inserter_ends, powered, tile_map


def r(ingredients, products, seconds=0.5, categories=("crafting",), fluids=()):
    return {"ingredients": list(ingredients), "products": list(products), "seconds": seconds,
            "enabled": True, "fluids": list(fluids), "categories": list(categories)}


FE, CU, GEAR, CHIP = mall.FE, mall.CU, mall.GEAR, mall.CHIP
REC = {
    "iron-gear-wheel": r([(FE, 2)], [(GEAR, 1)]),
    "copper-cable": r([(CU, 1)], [("copper-cable", 2)]),
    "electronic-circuit": r([(FE, 1), ("copper-cable", 3)], [(CHIP, 1)]),
    "transport-belt": r([(FE, 1), (GEAR, 1)], [("transport-belt", 2)]),
    "underground-belt": r([(FE, 10), ("transport-belt", 5)], [("underground-belt", 2)], 1),
    "inserter": r([(FE, 1), (GEAR, 1), (CHIP, 1)], [("inserter", 1)]),
    "long-handed-inserter": r([(FE, 1), (GEAR, 1), ("inserter", 1)], [("long-handed-inserter", 1)]),
    "gun-turret": r([(FE, 20), (CU, 10), (GEAR, 10)], [("gun-turret", 1)], 8),
    "pipe": r([(FE, 1)], [("pipe", 1)]),
    "steel-plate": r([(FE, 5)], [("steel-plate", 1)], 16, categories=("smelting",)),
    "storage-tank": r([(FE, 20), ("steel-plate", 5)], [("storage-tank", 1)], 3),
    "small-electric-pole": r([("wood", 1), ("copper-cable", 2)], [("small-electric-pole", 2)]),
}
DATA = {"machines": {mall.AM2: {"speed": 0.75}},
        "inserters": {"inserter": {"rotation": 0.014}, "long-handed-inserter": {"rotation": 0.02}},
        "force": {"inserter_stack": 0}}


class Sizing(unittest.TestCase):
    def test_targets_are_shares_of_the_builders_rate(self):
        want, scale = mall.targets({"transport-belt": 300, "pipe": 100}, rate=10, growth=2, iron_cap=1e9, rec=REC)
        self.assertEqual(scale, 1.0)
        self.assertAlmostEqual(want["transport-belt"], 15)
        self.assertAlmostEqual(want["pipe"], 5)

    def test_targets_scale_down_to_the_iron_cap(self):
        want, scale = mall.targets({"pipe": 100}, rate=10, growth=1, iron_cap=5, rec=REC)
        self.assertAlmostEqual(scale, 0.5)
        self.assertAlmostEqual(want["pipe"], 5)

    def test_plates_follow_recipes(self):
        self.assertEqual(mall.plates(REC, "transport-belt", 2), {FE: 3})

    def test_bar_holds_an_hour_within_the_chest(self):
        self.assertEqual(mall.bar_for("transport-belt", 5), 3)     # 300 an hour / 100 a stack
        self.assertEqual(mall.bar_for("transport-belt", 0), 1)
        self.assertEqual(mall.bar_for("transport-belt", 1e6), 32)

    def test_inserter_rate_is_one_item_a_turn(self):
        self.assertAlmostEqual(mall.inserter_rate(DATA), 50.4)


class Units(unittest.TestCase):
    def test_single_pair_or_none(self):
        b = mall.MALL2_BELTS
        self.assertEqual(mall.unit_for("gun-turret", REC, b), ("gun-turret", None))
        self.assertEqual(mall.unit_for("underground-belt", REC, b), ("underground-belt", "transport-belt"))
        self.assertEqual(mall.unit_for("long-handed-inserter", REC, b), ("long-handed-inserter", "inserter"))
        self.assertIsNone(mall.unit_for("storage-tank", REC, b))          # steel is smelted, not assembled
        self.assertIsNone(mall.unit_for("small-electric-pole", REC, b))   # wood

    def test_choose_skips_what_mall1_covers_and_packs_rows(self):
        want = {"underground-belt": 1, "gun-turret": 1, "transport-belt": 10, "storage-tank": 1}
        rows, left = mall.choose(want, {"transport-belt": 50}, REC, DATA, mall.MALL2_BELTS, width=14, rows=2)
        self.assertEqual(rows, [[("underground-belt", "transport-belt"), ("gun-turret", None)], []])
        self.assertEqual([x[0] for x in left], ["storage-tank"])

    def test_choose_adds_units_for_the_rate(self):
        rate = mall.unit_rate(REC, DATA, "gun-turret", None)
        rows, _ = mall.choose({"gun-turret": 2.5 * rate}, {}, REC, DATA, mall.MALL2_BELTS, width=100, rows=1)
        self.assertEqual(len(rows[0]), 3)

    def test_keep_order_only_for_the_same_units(self):
        new = [[("a", None), ("b", "c")], []]
        self.assertEqual(mall.keep_order(new, [[["b", "c"]], [["a", None]]]), [[("b", "c")], [("a", None)]])
        self.assertEqual(mall.keep_order(new, [[["a", None]]]), new)
        self.assertEqual(mall.keep_order([[("a", None)]], [[["a", None]], []]), [[("a", None)]])  # more bands than room


class Layout(unittest.TestCase):
    def band(self, units):
        with Sandbox():
            p = Plan("mall-test")
            bus = Bus(p, 50, top=-15, row_east=46)
            for item in (FE, CU, GEAR, CHIP):
                bus.lane(item, 0)
            y, depots = mall.unit_row(bus, units, mall.MALL2_BELTS, REC, bars={"gun-turret": 2})
            return p, y, depots

    def test_every_machine_gets_its_ingredients_and_fills_a_chest(self):
        units = [("underground-belt", "transport-belt"), ("gun-turret", None)]
        p, y, depots = self.band(units)
        self.assertEqual(p.problems, [])
        tiles = tile_map(p)
        belts = {row: item for row, item in ((y, GEAR), (y + 1, FE), (y + 7, CHIP), (y + 8, CU))}
        got = {}
        for e in p.entities:
            if "drop" not in e:
                continue
            pick, drop = inserter_ends(e)
            target = tiles.get(drop)
            source = tiles.get(pick)
            if target and target["item"] == mall.AM2 and pick[1] in belts:
                got.setdefault((target["x"], target["y"]), set()).add(belts[pick[1]])
            if target and target["item"] == "iron-chest":
                self.assertEqual(source["item"], mall.AM2)
        machines = {(e["x"], e["y"]): e["recipe"] for e in p.entities if e["item"] == mall.AM2}
        for spot, recipe in machines.items():
            on_belts = {i for i, _ in REC[recipe]["ingredients"]} & set(belts.values())
            self.assertEqual(got.get(spot, set()), on_belts, recipe)
        self.assertEqual([d[0] for d in depots], ["underground-belt", "gun-turret"])
        chests = [e for e in p.entities if e["item"] == "iron-chest"]
        self.assertEqual(sorted(e["bar"] for e in chests), [2, mall.MALL_BAR])
        for item, chest, stand in depots:
            self.assertNotIn((int(stand[0] - 0.5), int(stand[1] - 0.5)), tiles)

    def test_everything_is_powered(self):
        p, _, _ = self.band([("long-handed-inserter", "inserter"), ("gun-turret", None)])
        poles = [e for e in p.entities if e["item"] == "small-electric-pole"]
        for e in p.entities:
            if e["item"] in (mall.AM2, "inserter", "long-handed-inserter"):
                self.assertTrue(powered(p, e, poles), e)

    def test_unit_widths(self):
        p, _, depots = self.band([("gun-turret", None), ("underground-belt", "transport-belt")])
        xs = [footprint(p, e)[0][0] for e in p.entities if e["item"] == "iron-chest"]
        self.assertEqual(xs[1] - xs[0], 9)


if __name__ == "__main__":
    unittest.main()
