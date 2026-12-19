"""agent/base.py: the copper rows' options north_out (cable on both sides of its lane) and
tap_first (the circuit row's iron tap serves the row first). Offline: a Sandbox bus."""
import unittest

from agent import base
from agent.layout import Bus, Plan

from .fakes import Sandbox, tile_map


def build():
    p = Plan("bus")
    bus = Bus(p, 8, top=-41, row_east=4)
    bus.lane("iron-plate", -24)
    bus.lane("copper-plate", -24)
    y = bus.row("copper-cable", 3, {"N1": "copper-plate"}, "copper-cable", stock=1, depot="tail",
                double=("S1",), near="fast-inserter")
    base.north_out(p, bus, "copper-cable", y, 3)
    bus.row("electronic-circuit", 3, {"N1": "iron-plate", "N2": "copper-cable"}, "electronic-circuit",
            stock=4, depot="tail")
    base.tap_first(p, bus, "iron-plate")
    bus.finish(phase=0)
    return p, bus, y


class CopperRows(unittest.TestCase):
    def test_no_problems_and_no_overlap(self):
        with Sandbox():
            p, bus, y = build()
            self.assertEqual(p.problems, [])
            tile_map(p)

    def test_north_out_side_loads_the_cable_lane(self):
        with Sandbox():
            p, bus, y = build()
            lane_x = bus.lanes["copper-cable"][0]
            longs = [e for e in p.entities if e["item"] == "long-handed-inserter" and e["y"] == y + 2.5]
            self.assertEqual(len(longs), 3)
            self.assertTrue(all(e["drop"] == "north" for e in longs))
            last = p.entities[p.tiles[(lane_x - 1, y)]]
            self.assertEqual((last["item"], last["dir"]), ("transport-belt", "east"))
            lane = p.entities[p.tiles[(lane_x, y)]]
            self.assertEqual(lane.get("dir"), "north")   # the lane runs on: N2 joins from the side

    def test_tap_first_marks_the_circuit_rows_iron_splitter(self):
        with Sandbox():
            p, bus, y = build()
            marked = [e for e in p.entities if e.get("priority")]
            self.assertEqual(len(marked), 1)
            self.assertEqual((marked[0]["item"], marked[0]["priority"]), ("splitter", "left"))
            self.assertEqual(marked[0]["x"], bus.lanes["iron-plate"][0])   # spans the lane and the tile west


if __name__ == "__main__":
    unittest.main()
