"""Offline tests for defence v3 (agent/defense3.py): arithmetic, groups, bastion positions and layout."""
import math
import unittest

from agent import defense3 as D


class Arithmetic(unittest.TestCase):
    def test_below_flat_armour(self):
        # yellow rounds after damage-2: 5 * 1.2 * 1.2 = 7.2 against 8 flat: 1 / (2 + 0.8), less 10 %
        self.assertAlmostEqual(D.hit(7.2, 8, 0.1), 0.9 / 2.8, places=6)
        self.assertAlmostEqual(D.hit(11.52, 8, 0.1), 3.168, places=3)

    def test_now_and_after_research(self):
        self.assertAlmostEqual(D.turret_dps("big-biter"), 41.2, delta=0.1)
        rows = D.research()
        dps = [r[1] for r in rows]
        self.assertEqual(dps, sorted(dps))
        self.assertLess(rows[-1][3], 5.0)     # 12 turrets, damage-4 + speed-4: 30 big biters under 5 s
        self.assertGreater(rows[0][3], 20.0)  # today: over 20 s
        self.assertAlmostEqual(D.magazines_per_kill("big-biter"), 11.8, delta=0.1)

    def test_bites(self):
        self.assertAlmostEqual(D.bite_dps("big-biter"), 30 * 60 / 35, places=6)
        self.assertAlmostEqual(D.bite_dps("big-biter", on_wall=True), 27 * 0.8 * 60 / 35, places=6)


class Groups(unittest.TestCase):
    def test_chain_and_split(self):
        pts = [(0, 0), (10, 0), (20, 0), (100, 0), (110, 5)]
        g = D.groups(pts, link=18)
        self.assertEqual([len(x) for x in g], [3, 2])
        self.assertEqual(sorted(g[0]), [0, 1, 2])


class Fronts(unittest.TestCase):
    def test_bastion_between_site_and_nest(self):
        polluters = [(x, 0) for x in range(0, 30, 3)]
        nests = [{"x": 15, "y": 200, "cloud_gap": 1}]
        b = D.fronts(nests, polluters)
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0]["facing"], "south")
        self.assertGreater(b[0]["y"], 0)
        self.assertLess(b[0]["y"], 200)

    def test_wide_front_takes_more(self):
        polluters = [(x, 0) for x in range(-50, 51, 5)]
        b = D.fronts([{"x": 0, "y": 300, "cloud_gap": 0}], polluters)
        self.assertEqual(len(b), 3)    # 100 tiles of front, 45 a bastion
        self.assertTrue(all(x["facing"] == "south" for x in b))

    def test_quiet_far_nest_and_doorstep(self):
        polluters = [(0, 0), (5, 0)]
        self.assertEqual(D.fronts([{"x": 0, "y": 500, "cloud_gap": 9}], polluters), [])
        # a nest 40 tiles out: the bastion would stand inside worm range: none (bin/assault)
        self.assertEqual(D.fronts([{"x": 0, "y": 40, "cloud_gap": 0}], polluters), [])

    def test_two_nests_one_bastion(self):
        polluters = [(0, 0), (4, 0)]
        b = D.fronts([{"x": 0, "y": 200, "cloud_gap": 1}, {"x": 20, "y": 210, "cloud_gap": 2}], polluters)
        self.assertEqual(len(b), 1)
        self.assertEqual(len(b[0]["nests"]), 2)

    def test_ground_moves_or_reports(self):
        polluters = [(0, 0)]
        nest = [{"x": 0, "y": 200, "cloud_gap": 0}]
        moved = D.fronts(nest, polluters, ground=lambda x, y, f: x >= 6)
        self.assertGreaterEqual(moved[0]["x"], 6)
        self.assertFalse(moved[0].get("no_ground"))
        none = D.fronts(nest, polluters, ground=lambda x, y, f: False)
        self.assertTrue(none[0]["no_ground"])


class Layout(unittest.TestCase):
    def cells(self, ents):
        out = set()
        for e in ents:
            for i in range(e["w"]):
                for j in range(e["h"]):
                    out.add((e["x"] + i, e["y"] + j))
        return out

    def test_every_facing(self):
        for facing in D.DIRS:
            for belt in (False, True):
                ents = D.bastion_layout(100, -50, facing, 12, belt=belt)   # overlaps raise
                bill = D.bill(ents)
                self.assertEqual(bill["gun-turret"], 12)
                self.assertEqual(bill["roboport"], 1)
                # two closed rings round a 12 x 7 block: (18+13-2)*2 + (20+15-2)*2 walls
                self.assertEqual(bill["stone-wall"], 2 * (18 + 13) - 4 + 2 * (20 + 15) - 4 - 4)   # two-tile door in each ring
                if belt:
                    self.assertEqual(bill["inserter"], 12)
                    self.assertEqual(bill["underground-belt"], 2)

    def test_roboport_behind_and_walls_in_range(self):
        for facing, (vx, vy) in D.DIRS.items():
            ents = D.bastion_layout(0, 0, facing)
            turrets = [(e["x"] + 1, e["y"] + 1) for e in ents if e["item"] == "gun-turret"]
            port = next(e for e in ents if e["item"] == "roboport")
            tx = sum(t[0] for t in turrets) / len(turrets)
            ty = sum(t[1] for t in turrets) / len(turrets)
            self.assertLess((port["x"] + 2 - tx) * vx + (port["y"] + 2 - ty) * vy, 0, facing)
            for w in (e for e in ents if e["item"] == "stone-wall"):
                self.assertTrue(any(math.dist((w["x"] + 0.5, w["y"] + 0.5), t) <= D.GUN_RANGE for t in turrets))
            # the roboport's construction square covers every wall
            for w in (e for e in ents if e["item"] == "stone-wall"):
                self.assertLessEqual(max(abs(w["x"] - port["x"] - 2), abs(w["y"] - port["y"] - 2)), 55)

    def test_belt_feed_passes_under_both_rings(self):
        for facing in ("south", "east"):
            ents = D.bastion_layout(0, 0, facing, belt=True)
            U, _ = D._frame(facing)
            ug = sorted((e for e in ents if e["item"] == "underground-belt"), key=lambda e: e["x"] * U[0] + e["y"] * U[1])
            self.assertEqual([e["ug"] for e in ug], ["input", "output"])
            gap = abs(ug[1]["x"] - ug[0]["x"]) + abs(ug[1]["y"] - ug[0]["y"]) - 1
            self.assertLessEqual(gap, 4)   # yellow underground: 4 tiles between
            walls = {(e["x"], e["y"]) for e in ents if e["item"] == "stone-wall"}
            between = {(ug[0]["x"] + U[0] * i, ug[0]["y"] + U[1] * i) for i in range(1, gap + 1)}
            self.assertEqual(len(between & walls), 2)   # both rings, nothing else in the way


class Ammo(unittest.TestCase):
    def test_bounded_and_dry_by_default(self):
        lua = D.ammo_request_lua([(0, 0, 100, 100)])
        self.assertIn("item-request-proxy", lua)
        self.assertIn('"real": false', lua)
        with self.assertRaises(ValueError):
            D.ammo_request_lua([(0, 0, 500, 100)])


class Retire(unittest.TestCase):
    def test_whole_trim_keep(self):
        bastions = [{"x": 0, "y": 0}]
        pts = {"defense-ring-n": [(100, 100), (120, 100)], "defense-ring-e": [(5, 5), (200, 0)],
               "defense-1-ne": [(300, 300)], "mall-1": [(400, 400)]}
        whole, trim = D.retire_list(pts, bastions)
        self.assertEqual(whole, ["defense-ring-n"])
        self.assertEqual(trim, {"defense-ring-e": [(200, 0)]})


class Lattice(unittest.TestCase):
    def test_one_chunk(self):
        nodes = D.lattice_nodes([(0, 0)], margin=32)
        self.assertGreaterEqual(len(nodes), 4)
        for n in nodes:
            cx, cy = D.node_centre(n)
            self.assertTrue(-32 - D.SPACING <= cx <= 64 + D.SPACING and -32 - D.SPACING <= cy <= 64 + D.SPACING)


if __name__ == "__main__":
    unittest.main()


class PlanFromLayout(unittest.TestCase):
    def test_bastion_plan_on_a_fake_map(self):
        from tests.fakes import FakeWorld, Sandbox
        # a pole 30 tiles north of the spot, old turret ghosts and a turret where the block goes
        solid = {(0, -40): "small-electric-pole", (2, 2): "entity-ghost", (-4, 3): "gun-turret", (-4, 4): "gun-turret",
                 (-3, 3): "gun-turret", (-3, 4): "gun-turret"}
        world = FakeWorld(solid=solid)
        with Sandbox(world):
            p, at = D.bastion_plan("defense-bastion-t", {"x": 0, "y": 0, "facing": "south", "nests": []}, world=world)
        self.assertIsNotNone(p, at)
        items = [e["item"] for e in p.entities]
        self.assertEqual(items.count("gun-turret"), 12)
        self.assertEqual(items.count("roboport"), 1)
        self.assertIn((2, 2), p.clear)
        js = D.plan_json(p, {"facing": "south"})
        self.assertEqual(js["defense"]["facing"], "south")
        self.assertEqual(len(js["entities"]), len(p.entities))

    def test_water_moves_it(self):
        from tests.fakes import FakeWorld, Sandbox
        water = {(x, y) for x in range(-30, 30) for y in range(-30, 2)}   # a lake over the spot's north half
        world = FakeWorld(solid={(0, 60): "small-electric-pole"}, water=water)
        with Sandbox(world):
            p, at = D.bastion_plan("defense-bastion-w", {"x": 0, "y": 0, "facing": "north", "nests": []}, world=world)
        self.assertIsNotNone(p, at)
        self.assertGreaterEqual(at[1], 8)
