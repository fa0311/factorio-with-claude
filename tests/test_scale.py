"""agent/scale.py: the science cell's template, split rows that share one lane, the refinery
apron and the site geometry. Offline: no runtime/, config/, plans/ or RCON (tests.fakes.Sandbox)."""
import unittest

from agent import scale
from tests.fakes import Sandbox


class Template(unittest.TestCase):
    def order(self):
        keys = list(scale.CELL["raw"])
        for recipe, _, _ in scale.CELL["rows"]:
            if recipe != scale.LAB_ROW:
                keys.append(recipe)
        return {k: i for i, k in enumerate(keys)}

    def test_lanes_exist_before_use(self):
        at, made = self.order(), set(scale.CELL["raw"]) | set(scale.CELL.get("west_fed", []))
        for recipe, inputs, opt in scale.CELL["rows"]:
            used = list(inputs.values()) + list(opt.get("feeder", {}).get("inputs", {}).values())
            for k in used:
                self.assertIn(k, made, f"{recipe} takes {k} before a lane carries it")
            if recipe != scale.LAB_ROW:
                made.add(recipe)
        self.assertEqual(len(at), len(scale.CELL["raw"]) + len(scale.CELL["rows"]) - 1)

    def test_far_belt_lane_lies_beyond_the_near_one(self):
        # Bus rule: N1's lane west of N2's, S2's west of S1's (else the branch hits a splitter).
        at = self.order()
        for recipe, inputs, _ in scale.CELL["rows"]:
            if "N1" in inputs and "N2" in inputs:
                self.assertLess(at[inputs["N1"]], at[inputs["N2"]], recipe)
            if "S1" in inputs and "S2" in inputs and inputs["S2"] not in scale.CELL.get("west_fed", []):
                self.assertLess(at[inputs["S2"]], at[inputs["S1"]], recipe)

    def test_every_pack_reaches_the_labs(self):
        labs = dict(scale.CELL["rows"][-1][1])
        self.assertEqual(scale.CELL["rows"][-1][0], scale.LAB_ROW)
        self.assertEqual(sorted(labs.values()), sorted(scale.CELL["packs"] + scale.CELL.get("west_fed", [])))

    def test_keys(self):
        self.assertEqual(scale.item_of(scale.FE_B), "iron-plate")
        self.assertEqual(scale.item_of("sulfur"), "sulfur")


class Split(unittest.TestCase):
    def test_even_parts(self):
        self.assertEqual(scale.split(27, 23), [14, 13])
        self.assertEqual(scale.split(70, 24), [24, 23, 23])
        self.assertEqual(scale.split(5, 24), [5])
        for n in range(1, 80):
            for most in range(1, 30):
                parts = scale.split(n, most)
                self.assertEqual(sum(parts), n)
                self.assertLessEqual(max(parts), most)
                self.assertLessEqual(max(parts) - min(parts), 1)


class MergedRow(unittest.TestCase):
    def test_second_part_side_loads_onto_the_first_parts_lane(self):
        with Sandbox():
            from agent.layout import Plan
            p = Plan("t", reserve=[])
            bus = scale._cell_bus()(p, 100, top=-15, row_east=96)
            bus.lane("iron-plate", 0)
            bus.row("iron-gear-wheel", 3, {"N1": "iron-plate"}, "iron-gear-wheel", "assembling-machine-2", stock=0)
            x, _ = bus.lanes["iron-gear-wheel"]
            bus.merge = True
            bus.row("iron-gear-wheel", 2, {"N1": "iron-plate"}, "iron-gear-wheel", "assembling-machine-2", stock=0)
            self.assertEqual(p.problems, [])
            self.assertEqual(bus.lanes["iron-gear-wheel"][0], x)          # no second lane
            self.assertEqual(bus.next_x, x + 3)
            line = -15 - 12 + 7                                           # S1 of the second band
            west = p.entities[p.tiles[(x - 1, line)]]
            self.assertEqual((west["item"], west["dir"]), ("transport-belt", "east"))
            lane = p.entities[p.tiles[(x, line)]]
            self.assertEqual(lane.get("dir", "north"), "north")


class Ground(unittest.TestCase):
    def test_apron_starts_east_of_the_sulfur_gate(self):
        x1, y1, x2, y2 = scale.apron(10, 100)
        sulfur = 10 + 3 * scale.CELL["raw"].index(scale.SULFUR)
        plastic = 10 + 3 * scale.CELL["raw"].index(scale.PLASTIC)
        self.assertEqual(sulfur - plastic, 3)
        self.assertEqual((x1, y1), (sulfur + 2, 101))
        self.assertEqual((x2 - x1, y2 - y1), scale.REFINERY_APRON)

    def test_overlap(self):
        self.assertTrue(scale._overlap((0, 0, 10, 10), (9, 9, 20, 20)))
        self.assertFalse(scale._overlap((0, 0, 10, 10), (10, 0, 20, 10)))

    def test_feed_rows_one_per_gate_and_one(self):
        self.assertEqual(scale.feed_rows(), len(scale.CELL["raw"]) + 1)

    def test_cell_names(self):
        self.assertEqual(scale.cell_name(1, 0), "v2-cell-1a")
        self.assertEqual(scale.cell_name(2, 27), "v2-cell-2bb")


if __name__ == "__main__":
    unittest.main()


class BuilderDepots(unittest.TestCase):
    """A builders' chest stands at a lane's head only while its inserter takes a small share of
    the lane; else past the lane's last row (2026-12-20: the inserter and belt chests took every
    inserter and belt the cell made and the green row got none)."""

    class G:
        stack = 1
        data = {"inserters": {"inserter": {"rotation": 0.014}, "fast-inserter": {"rotation": 0.04}}}

    def test_small_share_stays_at_the_head(self):
        self.assertEqual(scale.depot_where(self.G, 892.5, "fast-inserter"), "start")    # 144 of 892
        self.assertEqual(scale.depot_where(self.G, 367.5, "inserter"), "start")         # 50 of 368

    def test_a_chest_that_could_empty_the_lane_goes_to_its_end(self):
        self.assertEqual(scale.depot_where(self.G, 105, "inserter"), "end")             # 50 of 105
        self.assertEqual(scale.depot_where(self.G, 105, "fast-inserter"), "end")        # steel: all of it

    def test_every_pack_input_lane_with_a_depot_is_checked(self):
        # the rows' products that only one pack row eats must not keep a head depot by default
        for k in (scale.INS, scale.BELT, scale.STEEL):
            self.assertIn(k, scale.CELL_DEPOTS)
