"""agent/military.py: the coal branch and sink, and the fixed geometry of the ammo row."""
import unittest

from agent import military as m


class Coal(unittest.TestCase):
    def test_branch_starts_at_the_taps_free_output(self):
        from agent.expand import splitter_tiles
        from agent.layout import STEP
        t = m.COAL_TAP
        left, right = splitter_tiles(t["tl"], t["dir"])
        self.assertIsNone(t["priority"])               # even, like the oil blocks' coal taps
        self.assertEqual(m.COAL_PATH[0], (left[0] + STEP[t["dir"]][0], left[1] + STEP[t["dir"]][1]))
        self.assertEqual(m.COAL_PATH[-1], m.COAL_END)

    def test_path_is_straight_legs_and_clears_the_big_pole(self):
        pole = {(-50, -159), (-49, -159), (-50, -158), (-49, -158)}
        tiles = []
        for (ax, ay), (bx, by) in zip(m.COAL_PATH, m.COAL_PATH[1:]):
            self.assertTrue(ax == bx or ay == by)
            n = max(abs(bx - ax), abs(by - ay))
            tiles += [(ax + (bx - ax) * i // n, ay + (by - ay) * i // n) for i in range(n + 1)]
        self.assertFalse(pole & set(tiles))
        self.assertNotIn((m.COAL_JOIN[0], m.COAL_JOIN[1] + 1), tiles)   # nothing feeds the join from the south

    def test_sink_is_east_of_the_last_grenade_inserter(self):
        last = max(x for item, x in m.R1 if item == m.GRENADE) + 1
        self.assertEqual(m.SINK_FROM, (last, m.N1))
        self.assertEqual(m.SINK_INS[0], last + 1)
        furnace = {(m.SINK_FURNACE[0] + i, m.SINK_FURNACE[1] + j) for i in range(3) for j in range(3)}
        self.assertNotIn(m.SINK_OUT, furnace)
        self.assertEqual(m.SINK_OUT[0], m.SINK_FURNACE[0] + 3)
        self.assertEqual(m.SINK_CHEST[0], m.SINK_OUT[0] + 1)
        self.assertFalse(any(y < m.N1 for _, y in furnace))            # off military-labs' pack belt (y=-190)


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


class CellFeed(unittest.TestCase):
    def test_branch_starts_at_the_splitters_west_output(self):
        from agent.expand import splitter_tiles
        from agent.layout import STEP
        left, right = splitter_tiles(m.SPLIT_TL, "south")
        self.assertEqual(right, (m.SPLIT_OUT[0], m.SPLIT_OUT[1] - 1))     # facing south, right is west
        self.assertEqual(m.SPLIT_OUT, (right[0] + STEP["south"][0], right[1] + STEP["south"][1]))
        self.assertEqual(left, (6, m.SPLIT_TL[1]))                         # military-labs' belt runs down x=6

    def test_splitter_is_between_the_two_lab_rows(self):
        (row1, end1, ins1), (row2, end2, ins2) = m.LAB_ROWS
        self.assertGreater(m.SPLIT_TL[1], end1[1] + 5)     # past row 1's underground exit
        self.assertLess(m.SPLIT_TL[1], end2[1])

    def test_inserter_drops_on_the_lanes_free_west_side(self):
        # an inserter drops on the far lane: standing east of a north belt, that is the west lane
        self.assertEqual(m.CELL_INJECT[0], m.CELL_GREEN_X + 1)
        self.assertGreater(m.CELL_INJECT[1], m.CELL_TAP_Y)                 # before every lab-row tap

    def test_cell_lane_is_where_the_plan_has_it(self):
        self.assertEqual(m.cell_lane_ok(), [])


class SecondBlock(unittest.TestCase):
    def machines(self):
        return [(item, x, m.B_R1) for item, x in m.b_r1()] + [(item, x, m.B_R2) for item, x in m.b_r2()]

    def test_machines_do_not_overlap(self):
        tiles = [(x + i, y + j) for _, x, y in self.machines() for i in range(3) for j in range(3)]
        self.assertEqual(len(tiles), len(set(tiles)))

    def test_rows_are_military_pack_upside_down(self):
        # inserter rows between machines and belts, long-handed reach over one belt
        self.assertEqual(m.B_N1, m.B_PB - 1)
        self.assertEqual(m.B_R1 + 3, m.B_N1 - 1)          # coal/pack inserters on the row between
        self.assertEqual(m.B_S1, m.B_R1 - 2)
        self.assertEqual(m.B_S2, m.B_S1 - 1)
        self.assertEqual(m.B_R2 + 3, m.B_S2 - 1)
        self.assertEqual(m.B_S3, m.B_R2 - 2)
        self.assertEqual(m.B_S4, m.B_S3 - 1)
        # steel and copper arrive straight on military-pack's rows (B_S4 steel = S3, B_S3 copper = S4)
        self.assertEqual((m.B_S4, m.B_S3), (m.S3, m.S4))

    def test_every_pack_machine_is_downstream_of_a_piercing_drop(self):
        # S1 flows west: a drop at x reaches pickups west of x
        drops = [px + 2 for item, px in m.b_r2() if item == m.PIERCING]
        for item, x in m.b_r1():
            if item == m.PACK:
                self.assertTrue(any(d > x + 1 for d in drops), x)

    def test_each_pack_machine_has_a_grenade_and_a_wall_neighbour(self):
        r1 = m.b_r1()
        at = {x: item for item, x in r1}
        for item, x in r1:
            if item == m.PACK:
                self.assertEqual({at.get(x - 4), at.get(x + 4)}, {m.GRENADE, m.WALL})

    def test_east_columns_clear_the_machines_and_the_coal_belt(self):
        c = m.b_cols()
        east = max(x for _, x, _ in self.machines()) + 2
        self.assertGreater(c["brick_x"], east)
        self.assertLess(c["s1_head"], m.B_UNDER_COAL[1] + 1)            # west of the coal belt (x=-47)
        self.assertEqual(c["iron_x"], m.B_UNDER_COAL[1] - 1)             # the iron turns south at once

    def test_coal_splitter_feeds_the_riser(self):
        from agent.expand import splitter_tiles
        left, right = splitter_tiles(m.B_COAL_SPLIT, "east")
        self.assertEqual(right[1], m.COAL_JOIN[1])                       # its belt tile is military-coal's y=-160 leg
        self.assertTrue(m.COAL_PATH[1][0] < right[0] < m.COAL_JOIN[0])
        self.assertEqual(left, (m.B_COAL_SPLIT[0], m.B_PB))
        self.assertEqual(m.B_PB_END[0] + 1, m.PACK_TURN)                  # military-labs' belt runs south at x=-18

    def test_rate(self):
        self.assertAlmostEqual(m.b_rate(), 36.0)


if __name__ == "__main__":
    unittest.main()
