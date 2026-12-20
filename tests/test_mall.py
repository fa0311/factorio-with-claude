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
    "fast-underground-belt": r([(GEAR, 40), ("underground-belt", 2)], [("fast-underground-belt", 2)], 2),
    "fast-transport-belt": r([(GEAR, 5), ("transport-belt", 1)], [("fast-transport-belt", 1)]),
    "iron-stick": r([(FE, 1)], [("iron-stick", 2)]),
    "medium-electric-pole": r([("steel-plate", 2), ("iron-stick", 4), ("copper-cable", 2)], [("medium-electric-pole", 1)]),
    "stone-brick": r([("stone", 2)], [("stone-brick", 1)], 3.2, categories=("smelting",)),
    "stone-wall": r([("stone-brick", 5)], [("stone-wall", 1)]),
    "stone-furnace": r([("stone", 5)], [("stone-furnace", 1)]),
    "boiler": r([("pipe", 4), ("stone-furnace", 1)], [("boiler", 1)]),
    "plastic-bar": r([("coal", 1)], [("plastic-bar", 2)], 1, categories=("chemistry",), fluids=("petroleum-gas",)),
    "advanced-circuit": r([("plastic-bar", 2), ("copper-cable", 4), (CHIP, 2)], [("advanced-circuit", 1)], 6),
    "roboport": r([("steel-plate", 45), (GEAR, 45), ("advanced-circuit", 45)], [("roboport", 1)], 5),
}
OLD = {"N1": GEAR, "N2": CHIP, "S2": FE, "S1": CU}       # gear on the near north belt
DATA = {"machines": {mall.AM2: {"speed": 0.75}, mall.FURNACE: {"speed": 2}},
        "inserters": {"inserter": {"rotation": 0.014}, "long-handed-inserter": {"rotation": 0.02},
                      "fast-inserter": {"rotation": 0.04}},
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
        self.assertEqual(mall.bar_for("roboport", 0.01, mall.CHEST), 1)           # never below one stack
        self.assertEqual(mall.bar_for("transport-belt", 1e6, mall.CHEST), 48)     # a passive provider's slots

    def test_inserter_rate_is_one_item_a_turn(self):
        self.assertAlmostEqual(mall.inserter_rate(DATA), 50.4)


class Units(unittest.TestCase):
    def test_single_chain_or_none(self):
        b = mall.MALL2_BELTS
        self.assertEqual(mall.unit_for("gun-turret", REC, b), ("gun-turret",))
        self.assertEqual(mall.unit_for("underground-belt", REC, b), ("underground-belt", "transport-belt"))
        self.assertEqual(mall.unit_for("fast-underground-belt", REC, b),
                         ("fast-underground-belt", "underground-belt", "transport-belt"))
        self.assertIsNone(mall.unit_for("fast-underground-belt", REC, b, depth=1))
        self.assertEqual(mall.unit_for("storage-tank", REC, b), ("storage-tank", "steel-plate"))   # a furnace feeder
        self.assertEqual(mall.machine_of(REC, "steel-plate"), mall.FURNACE)
        self.assertIsNone(mall.unit_for("steel-plate", REC, b))           # smelting only as a feeder
        self.assertEqual(mall.unit_for("storage-tank", REC, mall.B1_BELTS), ("storage-tank",))
        stone = {"N1": FE, "N2": "stone", "S1": "pipe", "S2": mall.STEEL}
        self.assertEqual(mall.unit_for("stone-wall", REC, stone), ("stone-wall", "stone-brick"))
        self.assertEqual(mall.unit_for("boiler", REC, stone), ("boiler", "stone-furnace"))
        self.assertIsNone(mall.unit_for("boiler", REC, b))                # pipes and a stone furnace: two off the belts
        self.assertIsNone(mall.unit_for("roboport", REC, mall.B1_BELTS))  # plastic is made with a fluid
        self.assertEqual(mall.why_not("roboport", REC), "no lane for plastic-bar")
        self.assertEqual(mall.why_not("small-electric-pole", REC), "no lane for wood")
        self.assertIsNone(mall.unit_for("small-electric-pole", REC, b))   # wood
        self.assertEqual(mall.unit_for("medium-electric-pole", REC, mall.B2_BELTS), ("medium-electric-pole", "iron-stick"))

    def test_choose_places_per_band_and_reports_the_rest(self):
        want = {"underground-belt": 1, "gun-turret": 1, "transport-belt": 10, "small-electric-pole": 1}
        bands = [(mall.MALL2_BELTS, 14), (mall.MALL2_BELTS, 5)]
        rows, left = mall.choose(want, REC, DATA, bands, made_elsewhere={"transport-belt": 50})
        self.assertEqual(sorted(u for r in rows for u in r), [("gun-turret",), ("underground-belt", "transport-belt")])
        self.assertEqual([x[0] for x in left], ["small-electric-pole"])

    def test_steel_items_go_to_the_steel_band(self):
        bands = [(mall.MALL2_BELTS, 50), (mall.B1_BELTS, 50)]
        rows, _ = mall.choose({"storage-tank": 0.1}, REC, DATA, bands)
        self.assertEqual(rows, [[], [("storage-tank",)]])

    def test_choose_adds_units_for_the_rate(self):
        rate = mall.unit_rate(REC, DATA, ("gun-turret",))
        rows, _ = mall.choose({"gun-turret": 2.5 * rate}, REC, DATA, [(mall.MALL2_BELTS, 100)])
        self.assertEqual(len(rows[0]), 3)

    def test_first_items_get_a_unit_before_bigger_ones(self):
        rows, left = mall.choose({"gun-turret": 0.01, "underground-belt": 100}, REC, DATA, [(mall.MALL2_BELTS, 9)],
                                 first=["gun-turret"])
        self.assertEqual(rows, [[("gun-turret",)]])
        self.assertEqual(left[0][0], "underground-belt")

    def test_a_free_far_slot_doubles_the_near_inserter(self):
        b = OLD                       # gear on N1, circuits on N2: a fast belt takes no circuits
        self.assertTrue(mall.doubled(REC, "fast-transport-belt", b, "N1"))
        self.assertFalse(mall.doubled(REC, "inserter", b, "N1"))
        one = mall.unit_rate(REC, DATA, ("fast-transport-belt", "transport-belt"), b)
        self.assertAlmostEqual(one, 2 * mall.inserter_rate(DATA) / 5)

    def test_belts_are_arranged_for_both_sides(self):
        for lanes in ((FE, CU, GEAR, CHIP), (mall.STEEL, mall.CABLE, FE, "stone"), (mall.PIPE, GEAR, CU, mall.STEEL)):
            b = mall.arrange(lanes)
            self.assertEqual(sorted(b.values()), sorted(lanes))
            at = mall.LANES.index
            self.assertGreater(at(b["N1"]), at(b["N2"]))      # west N2 and east N1 share a row: they run apart
            self.assertGreater(at(b["S2"]), at(b["S1"]))
        b = mall.arrange((FE, CU, GEAR, CHIP), north_only=(FE, CU))
        self.assertEqual({b["N1"], b["N2"]}, {FE, CU})
        self.assertIsNone(mall.arrange((FE, CU, GEAR, CHIP), north_only=(FE, CU, GEAR)))
        b = mall.arrange((FE, CU, GEAR, CHIP), use={GEAR: 9, FE: 5})
        self.assertEqual({b["N1"], b["S1"]}, {GEAR, FE})       # the most used lanes on the near belts

    def test_pick_belts_makes_everything_that_can_be_made(self):
        want = {i: 1 for i in ("transport-belt", "inserter", "gun-turret", "medium-electric-pole", "stone-wall",
                               "boiler", "storage-tank", "roboport", "small-electric-pole")}
        lanes = [[l for l in mall.LANES if l != "stone"], list(mall.LANES), list(mall.LANES)]
        belts = mall.pick_belts(want, REC, lanes)
        made = {i for i in want if any(mall.unit_for(i, REC, b) for b in belts)}
        self.assertEqual(made, set(want) - {"roboport", "small-electric-pole"})
        self.assertNotIn("stone", belts[0].values())
        narrow = mall.pick_belts({"boiler": 1}, REC, [list(mall.LANES)])
        self.assertEqual(mall.width_of(mall.unit_for("boiler", REC, narrow[0])), 9)

    def test_a_side_packs_from_the_bus_and_keeps_chests_in_cover(self):
        east = mall.Side(range(174, 200), range(174, 200), 1)
        self.assertTrue(east.take(9) and east.take(5))
        self.assertEqual(east.at, [174, 183])
        west = mall.Side(range(119, 147), range(138, 147), -1)        # roboports reach x >= 138
        self.assertTrue(west.take(5) and west.take(13))
        self.assertEqual(west.at, [142, 129])                         # the machines may stand outside, the chest not
        self.assertFalse(west.take(5))                                # its chest would be at 128
        gap = mall.Side([x for x in range(174, 190) if x != 180], range(174, 190), 1)
        self.assertTrue(gap.take(9))
        self.assertEqual(gap.at, [181])                               # past the pole at 180
        self.assertTrue(gap.take_at(174, 5) and not gap.take_at(176, 5))

    def test_choose_on_sides_records_columns(self):
        rooms = [mall.Side(range(174, 190), range(174, 190), 1), mall.Side(range(119, 147), range(138, 147), -1)]
        rows, left = mall.choose({"gun-turret": 0.1, "underground-belt": 0.1, "pipe": 0.1}, REC, DATA,
                                 [(OLD, rooms[0]), (OLD, rooms[1])])
        self.assertEqual(left, [])
        self.assertEqual(sum(len(r) for r in rows), 3)
        for units, room in zip(rows, rooms):
            self.assertEqual(len(units), len(room.at))

    def test_only_machines_and_magazines_are_counted_as_the_better_one(self):
        on = {"fast-transport-belt", "piercing-rounds-magazine", "medium-electric-pole", "assembling-machine-2",
              "steel-furnace", "fast-inserter"}
        self.assertEqual(mall.upgrade("assembling-machine-1", on), "assembling-machine-2")
        self.assertEqual(mall.upgrade("stone-furnace", on), "steel-furnace")
        self.assertEqual(mall.upgrade("firearm-magazine", on), "piercing-rounds-magazine")
        for item in ("transport-belt", "inserter", "small-electric-pole"):      # by need: as the plans name them
            self.assertEqual(mall.upgrade(item, on), item)

    def test_inserters_by_need(self):
        self.assertEqual(mall.inserter_for(40, 50), "inserter")
        self.assertEqual(mall.inserter_for(60, 50), "fast-inserter")
        self.assertEqual(mall.inserter_for(90, 50, times=2), "inserter")
        self.assertEqual(mall.inserter_for(60, 50, fast=None), "inserter")      # not researched
        flows = mall.chain_flows(REC, ("fast-underground-belt", "underground-belt", "transport-belt"), 2)
        self.assertEqual(flows, [2, 2.0, 5.0])

    def test_belt_by_need(self):
        data = {"belts": {"transport-belt": 0.03125, "fast-transport-belt": 0.0625}}
        self.assertEqual(mall.belt_for(800, data, {"fast-transport-belt"}), "transport-belt")
        self.assertEqual(mall.belt_for(1000, data, {"fast-transport-belt"}), "fast-transport-belt")
        self.assertEqual(mall.belt_for(1000, data, set()), "transport-belt")

    def test_hand_seconds_follow_the_recipes(self):
        self.assertAlmostEqual(mall.hand_seconds(REC, "transport-belt"), (0.5 + 0.5) / 2)
        self.assertEqual(mall.hand_seconds(REC, "steel-plate"), 0)


class Layout(unittest.TestCase):
    def band(self, units):
        with Sandbox():
            p = Plan("mall-test")
            bus = Bus(p, 50, top=-15, row_east=46)
            for item in (FE, CU, GEAR, CHIP):
                bus.lane(item, 0)
            y, depots = mall.unit_row(bus, units, mall.MALL2_BELTS, REC, bars={"gun-turret": 2})
            return p, y, depots

    def test_the_steel_band_starts_two_lanes(self):
        with Sandbox():
            p = Plan("mall-test")
            bus = Bus(p, 50, top=-15, row_east=46)
            for item in (FE, CU, GEAR, CHIP):
                bus.lane(item, 0)
            y = mall.inter_row(bus, 3, 1)
            self.assertEqual(p.problems, [])
            self.assertEqual([bus.lanes[i][0] for i in (mall.STEEL, mall.CABLE)], [62, 65])
            self.assertEqual(sum(1 for e in p.entities if e["item"] == mall.FURNACE), 3)
            self.assertEqual([e.get("recipe") for e in p.entities if e["item"] == mall.AM2], [mall.CABLE])

    def test_pipe_assemblers_share_the_gear_rows_iron_belt(self):
        with Sandbox():
            p = Plan("mall-test")
            bus = Bus(p, 50, top=-15, row_east=46)
            bus.lane(FE, 0)
            bus.lane(CU, 0)
            y = bus.row(GEAR, 2, {"N1": FE}, GEAR, mall.AM2, stock=0, double=("N1",))
            mall.pipe_row(bus, y, 2, 2)
            self.assertEqual(p.problems, [])
            self.assertEqual(mall.hands([p]), [])
            self.assertEqual([bus.lanes[i][0] for i in (GEAR, mall.PIPE)], [56, 50 + 3 * mall.LANES.index(mall.PIPE)])
            self.assertEqual(bus.next_x, 59)                    # the circuit lane is still next
            self.assertEqual([e["recipe"] for e in p.entities if e["item"] == mall.AM2], [GEAR, GEAR, mall.PIPE, mall.PIPE])

    def test_every_machine_gets_its_ingredients_and_fills_a_chest(self):
        units = [("underground-belt", "transport-belt"), ("gun-turret", None), ("fast-underground-belt", "underground-belt", "transport-belt")]
        p, y, depots = self.band(units)
        self.assertEqual(p.problems, [])
        tiles = tile_map(p)
        row_of = {"N2": y, "N1": y + 1, "S1": y + 7, "S2": y + 8}
        belts = {row_of[lane]: item for lane, item in mall.MALL2_BELTS.items()}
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
        self.assertEqual([d[0] for d in depots], ["underground-belt", "gun-turret", "fast-underground-belt"])
        chests = [e for e in p.entities if e["item"] == "iron-chest"]
        self.assertEqual(sorted(e["bar"] for e in chests), [2, mall.MALL_BAR, mall.MALL_BAR])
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


class BothSides(unittest.TestCase):
    """A unit band with units west and east of the bus on the same four lanes."""

    def lay(self, west, east, belts=None, east_dy=-1):
        with Sandbox():
            p = Plan("mall-test")
            bus = Bus(p, 50, top=-15, row_east=46)
            for item in (FE, CU, GEAR, CHIP):
                bus.lane(item, 0)
            belts = belts or mall.arrange((FE, CU, GEAR, CHIP))
            y, depots = mall.unit_band(bus, belts, REC, west=west, east=east, chest=mall.CHEST, east_dy=east_dy)
            return p, y, depots, belts

    def fed(self, p, belts, top):
        """{machine centre: items its inserters bring from this side's belts}"""
        tiles = tile_map(p)
        row_of = {top: belts["N2"], top + 1: belts["N1"], top + 7: belts["S1"], top + 8: belts["S2"]}
        got = {}
        for e in p.entities:
            if "drop" not in e:
                continue
            pick, drop = inserter_ends(e)
            target, source = tiles.get(drop), tiles.get(pick)
            if target and target["item"] == mall.AM2 and pick[1] in row_of and abs(drop[1] - top - 4) <= 1:
                self.assertEqual(source and source["item"], "transport-belt", (e, pick))   # a belt on the surface
                got.setdefault((target["x"], target["y"]), set()).add(row_of[pick[1]])
        return got

    def test_both_sides_take_from_the_same_lanes(self):
        west = [(33, ("underground-belt", "transport-belt")), (42, ("gun-turret",))]
        east = [(62, ("inserter",)), (67, ("long-handed-inserter", "inserter")), (80, ("gun-turret",))]
        p, y, depots, belts = self.lay(west, east)
        self.assertEqual(p.problems, [])
        self.assertEqual(mall.hands([p]), [])
        machines = {(e["x"], e["y"]): e["recipe"] for e in p.entities if e["item"] == mall.AM2}
        for top, xs in ((y, lambda x: x < 50), (y - 1, lambda x: x > 60)):
            got = self.fed(p, belts, top)
            for spot, recipe in machines.items():
                if xs(spot[0]):
                    on_belts = {i for i, _ in REC[recipe]["ingredients"]} & set(belts.values())
                    self.assertEqual(got.get(spot, set()), on_belts, (recipe, spot))
        self.assertEqual([d[0] for d in depots], ["underground-belt", "gun-turret", "inserter", "long-handed-inserter", "gun-turret"])
        self.assertEqual(sum(1 for e in p.entities if e["item"] == mall.CHEST), 5)

    def test_a_lane_feeds_west_then_east_by_two_splitters(self):
        p, y, _, belts = self.lay([(42, ("gun-turret",))], [(62, ("gun-turret",))])
        splitters = sorted((e["x"], e["y"]) for e in p.entities if e["item"] == "splitter")
        lanes = {FE: 50, CU: 53, GEAR: 56, CHIP: 59}
        rows = {"N2": y, "N1": y + 1, "S1": y + 7, "S2": y + 8}
        for lane, item in belts.items():
            if item == CHIP:                    # a turret takes no circuits
                continue
            x, r = lanes[item], rows[lane]
            self.assertIn((x, r + 1.5), splitters)          # west: on the lane and the tile west of it
            self.assertIn((x + 1, r + 0.5), splitters)      # east: one row north, on the lane and the tile east
        self.assertEqual(len(splitters), 6)

    def test_the_east_side_alone_on_other_rows(self):
        p, y, depots, belts = self.lay([], [(62, ("inserter",))], east_dy=5)
        self.assertEqual(p.problems, [])
        self.assertEqual(mall.hands([p]), [])
        self.assertEqual(depots[0][1], (66.5, y + 5 + 4.5))

    def test_a_gap_in_the_row_is_wired(self):
        p, y, _, _ = self.lay([], [(62, ("pipe",)), (90, ("pipe",))])
        poles = [e for e in p.entities if e["item"] == "small-electric-pole"]
        for e in p.entities:
            if e["item"] == mall.AM2:
                self.assertTrue(powered(p, e, poles), e)
        xs = sorted(e["x"] for e in poles if e["y"] == y - 1 + 2 + 0.5)
        self.assertTrue(all(b - a <= 7 for a, b in zip(xs, xs[1:])), xs)

    def test_a_furnace_feeder_stands_in_the_unit(self):
        belts = {"N1": FE, "N2": CU, "S1": GEAR, "S2": CHIP}
        p, y, _, _ = self.lay([(38, ("storage-tank", "steel-plate"))], [], belts=belts)
        self.assertEqual(p.problems, [])
        furnace = [e for e in p.entities if e["item"] == mall.FURNACE]
        self.assertEqual(len(furnace), 1)
        self.assertNotIn("recipe", furnace[0])
        self.assertEqual(mall.hands([p]), [])


if __name__ == "__main__":
    unittest.main()
