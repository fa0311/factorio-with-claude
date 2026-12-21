"""Offline tests for forts (agent/fort.py): the arithmetic, the layout, the grid feeds, the sites, a plan on a fake map."""
import math
import unittest

from agent import fort as F


def tiles(ents, items=None):
    return {(e["x"] + i, e["y"] + j) for e in ents if items is None or e["item"] in items
            for i in range(e["w"]) for j in range(e["h"])}


class Arithmetic(unittest.TestCase):
    def test_laser_after_research(self):
        # 20 x (1 + 110 %) = 42 a shot; 1.5 x (1 + 170 %) = 4.05 shots a second; 800 kJ a shot
        self.assertAlmostEqual(F.laser_shot(), 42.0)
        self.assertAlmostEqual(F.laser_rate(), 4.05)
        self.assertAlmostEqual(F.laser_dps(), 170.1, places=1)
        self.assertAlmostEqual(F.laser_watts() / 1e6, 3.24, places=2)

    def test_group_of_sixty(self):
        n = F.numbers(16)
        self.assertEqual(n["shots_big_biter"], 9)
        self.assertEqual(n["shots_big_spitter"], 5)
        self.assertAlmostEqual(n["s_60_big"], 60 * 375 / (16 * 170.1), places=2)
        self.assertLess(n["s_60_big"], n["wall_s"])          # the group dies before three layers are bitten through
        self.assertLess(n["s_mixed"], n["s_60_big"])
        self.assertAlmostEqual(n["mw_peak"], 51.84, places=2)
        self.assertAlmostEqual(n["kw_idle"], 16 * 24 + 50)
        self.assertEqual(n["outrange_big_spitter"], 9)
        self.assertAlmostEqual(n["mj_60_big"], 60 * 9 * 0.8)

    def test_short_power_slows_the_kill(self):
        g = {"big-biter": 60}
        self.assertAlmostEqual(F.kill_seconds(g, 16, watts=F.laser_watts() * 8), 2 * F.kill_seconds(g, 16))
        self.assertAlmostEqual(F.kill_seconds(g, 16, watts=1e12), F.kill_seconds(g, 16))

    def test_wall_and_count(self):
        self.assertAlmostEqual(F.wall_seconds(3, 3), 3 * 350 / (3 * 27 * 0.8 * 60 / 35), places=3)
        self.assertEqual(F.lasers_for({"big-biter": 60}, F.wall_seconds()), 14)

    def test_raw_bill(self):
        r = F.raw({"laser-turret": 16})
        self.assertEqual(r, {"steel-plate": 320, "battery": 192, "electronic-circuit": 320})
        r = F.raw({"storage-chest": 1})
        self.assertEqual(r["steel-plate"], 8)


class Layout(unittest.TestCase):
    def test_every_facing_fits_together(self):
        for facing in F.DIRS:
            ents = F.fort_layout(100, -50, facing)      # put() raises on an overlap
            items = [e["item"] for e in ents]
            self.assertEqual(items.count("laser-turret"), 16, facing)
            self.assertEqual(items.count("roboport"), 1)
            self.assertEqual(items.count("substation"), 2)
            self.assertEqual(items.count("storage-chest"), 1)
            self.assertEqual(items.count("buffer-chest"), 1)
            self.assertEqual(items.count("stone-wall"), 240)
            self.assertNotIn("gun-turret", items)
            self.assertEqual(len(tiles(ents)), sum(e["w"] * e["h"] for e in ents))
            b = F.box(100, -50, facing)
            self.assertTrue(all(b[0] <= t[0] <= b[2] and b[1] <= t[1] <= b[3] for t in tiles(ents)))

    def test_walls_stand_toward_the_enemy_and_lasers_cover_them(self):
        ents = F.fort_layout(0, 0, "south")
        lasers = [e for e in ents if e["item"] == "laser-turret"]
        walls = [e for e in ents if e["item"] == "stone-wall"]
        front = max(e["y"] for e in walls)
        self.assertGreater(front, max(e["y"] + 1 for e in lasers))            # walls south of every turret
        self.assertEqual(sum(1 for e in walls if e["y"] >= front - 2 and e["x"] == 0), 3)   # three layers
        # a biter at the outer wall cannot bite a turret (reach 1.5), every laser reaches it (24)
        for e in lasers:
            self.assertGreaterEqual(front - (e["y"] + 1), 3)
            self.assertLessEqual(math.dist((e["x"] + 1, e["y"] + 1), (0, front + 1)), F.LASER["range"])
        # the roboport is behind the turrets
        port = next(e for e in ents if e["item"] == "roboport")
        self.assertLess(port["y"], min(e["y"] for e in lasers))

    def test_door_at_the_back_only(self):
        ents = F.fort_layout(0, 0, "north")
        walls = tiles(ents, ("stone-wall",))
        b = F.box(0, 0, "north")
        back = max(t[1] for t in walls)        # facing north: the back is south
        gaps = [x for x in range(b[0], b[2] + 1) if (x, back) not in walls]
        self.assertEqual(len(gaps), 2)
        front = min(t[1] for t in walls)
        self.assertTrue(all((x, front) in walls for x in range(b[0], b[2] + 1)))
        gated = F.fort_layout(0, 0, "north", gate=True)
        self.assertEqual(sum(1 for e in gated if e["item"] == "gate"), 6)
        self.assertEqual({(x, back) for x in gaps} - tiles(gated, ("gate",)), set())

    def test_everything_inside_is_powered_and_wired(self):
        from agent.layout import WIRE_REACH
        for lasers in (8, 12, 16, 20, 24, 32):
            ents = F.fort_layout(0, 0, "east", lasers=lasers)
            subs = [(e["x"] + 1, e["y"] + 1) for e in ents if e["item"] == "substation"]
            for e in ents:
                if e["item"] in ("laser-turret", "roboport"):
                    # a substation supplies 18 x 18: some tile of the entity within 9 of its centre
                    self.assertTrue(any(abs(e["x"] + i + 0.5 - s[0]) <= 9 and abs(e["y"] + j + 0.5 - s[1]) <= 9
                                        for s in subs for i in range(e["w"]) for j in range(e["h"])), (lasers, e))
            for a, b in zip(sorted(subs), sorted(subs)[1:]):
                self.assertLessEqual(math.dist(a, b), WIRE_REACH["substation"])
            for e in ents:
                if e["item"] == F.POLE:   # the corner poles: wired to a substation, and to the anchor outside the wall
                    c = (e["x"] + 0.5, e["y"] + 0.5)
                    self.assertLessEqual(min(math.dist(c, s) for s in subs), WIRE_REACH[F.POLE])
            for a, e in zip(F.anchors(0, 0, "east", lasers), [e for e in ents if e["item"] == F.POLE]):
                self.assertLessEqual(math.dist(a, (e["x"], e["y"])), WIRE_REACH[F.POLE])
                self.assertNotIn(a, tiles(ents))

    def test_stock_and_request(self):
        ents = F.fort_layout(0, 0, "west")
        chest = next(e for e in ents if e["item"] == "storage-chest")
        self.assertEqual(chest["put"]["repair-pack"], 100)
        self.assertIn("stone-wall", chest["put"])
        self.assertIn("laser-turret", next(e for e in ents if e["item"] == "buffer-chest")["request"])
        b = F.bill(ents)
        self.assertEqual(b["laser-turret"], 18)          # 16 placed + 2 spare
        self.assertEqual(b["stone-wall"], 340)

    def test_flamers_are_piped_under_the_walls(self):
        for facing in F.DIRS:
            ents = F.fort_layout(0, 0, facing, flamers=2, fluid="light-oil")
            fl = [e for e in ents if e["item"] == "flamethrower-turret"]
            self.assertEqual(len(fl), 2)
            self.assertTrue(all(e["dir"] == facing and e["fluid"] == "light-oil" for e in fl))
            # 2 x 3 with the long side toward the enemy
            self.assertTrue(all((e["w"], e["h"]) == ((2, 3) if facing in ("north", "south") else (3, 2)) for e in fl))
            ug = [e for e in ents if e["item"] == "pipe-to-ground"]
            self.assertEqual(len(ug), 2)
            self.assertEqual(ug[0]["dir"], F.OPPOSITE[ug[1]["dir"]])
            self.assertLessEqual(math.dist((ug[0]["x"], ug[0]["y"]), (ug[1]["x"], ug[1]["y"])), 10)
            self.assertEqual(sum(1 for e in ents if e.get("role") == "fluid-stub"), 1)
            self.assertEqual(sum(1 for e in ents if e["item"] == "stone-wall"), 240)   # no wall gives way to the pipe
        with self.assertRaises(ValueError):
            F.fort_layout(0, 0, "north", flamers=5)       # runs into the substations

    def test_odd_or_tiny(self):
        with self.assertRaises(ValueError):
            F.fort_layout(0, 0, "north", lasers=7)
        with self.assertRaises(ValueError):
            F.fort_layout(0, 0, "north", lasers=4)


class Feeds(unittest.TestCase):
    def line(self, a, b, step=8, name="medium-electric-pole"):
        n = max(abs(b[0] - a[0]), abs(b[1] - a[1])) // step
        return {(a[0] + (b[0] - a[0]) * k // n, a[1] + (b[1] - a[1]) * k // n): name for k in range(n + 1)}

    def test_one_line_is_one_route(self):
        # generators at (0, 304); one pole line south to (0, 0) and on east to (40, 0): every pole
        # in reach of the fort hangs on that line
        poles = {**self.line((0, 304), (0, 0)), **self.line((0, 0), (40, 0))}
        got = F.independent_feeds(poles, [(0, 308)], (40, -10), (50, -10))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1], (40, 0))
        # the plant itself in reach: a second line straight to it shares no pole with the first
        poles = {**self.line((0, 104), (0, 0)), **self.line((0, 0), (40, 0))}
        got = F.independent_feeds(poles, [(0, 108)], (40, -10), (50, -10))
        self.assertEqual({t for _, t in got}, {(40, 0), (0, 96)})

    def test_two_lines_two_routes(self):
        poles = {**self.line((0, 100), (0, 0)), **self.line((0, 0), (40, 0)), **self.line((8, 100), (96, 100)),
                 **self.line((96, 100), (96, 4))}
        got = F.independent_feeds(poles, [(0, 104)], (30, -10), (60, -10))
        self.assertEqual(len(got), 2)
        ends = {t for _, t in got}
        self.assertEqual(ends, {(32, 0), (96, 4)})        # the pole nearest an anchor, and the other line's end
        # each anchor takes the nearer end
        self.assertEqual(dict(got)[(30, -10)], (32, 0))

    def test_no_generator_no_feed(self):
        self.assertEqual(F.independent_feeds(self.line((0, 0), (40, 0)), [(500, 500)], (0, -10), (10, -10)), [])

    def test_fallback_by_distance(self):
        got = F.feeds([(0, 0), (5, 0), (60, 0)], (0, -10), (50, -10))
        self.assertEqual(got, [((0, -10), (0, 0)), ((50, -10), (60, 0))])
        self.assertEqual(len(F.feeds([(0, 0), (5, 0)], (0, -10), (50, -10))), 1)
        self.assertEqual(F.feeds([], (0, 0), (1, 1)), [])


class Sites(unittest.TestCase):
    def setUp(self):
        # our bitten bastion at (0, 0); a nest 35 tiles south that sends the groups; a bigger quiet one far west
        self.enemies = [(x, 35) for x in (-4, 0, 4)] + [(-300 + 3 * k, 0) for k in range(8)]
        self.losses = [{"x": k % 5, "y": k % 3, "plans": ["bastion-hit-t"], "lost": 2, "by": ["big-biter"], "age": 60}
                       for k in range(20)]
        self.offs = [(0, 40, 30), (2, 38, 25)]

    def test_source_is_the_nest_that_sends(self):
        src = F.source_of((0, 0), self.enemies, self.offs)
        self.assertAlmostEqual(src[1], 35)
        self.assertIsNone(F.source_of((0, 0), [], self.offs))

    def test_stand_off_keeps_out_of_worm_reach(self):
        site = F.stand_off((0, 0), (0, 35), self.enemies)
        self.assertGreaterEqual(min(math.dist(site, e) for e in self.enemies), F.NEST_SAFE)
        self.assertLess(site[1], 0)                        # moved north, away from the nest
        self.assertIsNone(F.stand_off((0, 0), (0, 1), [(x, y) for x in range(-200, 201, 20) for y in range(-200, 201, 20)]))

    def test_settle_leaves_the_lake(self):
        water = [(x, y) for x in range(-40, 10) for y in range(-60, 0)]
        site = F.settle((0, -20), "south", self.enemies, water)
        b = F.box(site[0], site[1], "south")
        self.assertEqual(sum(1 for t in water if F.in_box(t, b)), 0)
        self.assertGreaterEqual(min(math.dist(site, e) for e in self.enemies), F.NEST_SAFE)

    def test_propose(self):
        got = F.propose(self.losses, self.offs, self.enemies, roboports=[(10, -20)], poles=[(5, -25)], water=[],
                        bastions={"bastion-hit-t": (0, 0), "bastion-far": (900, 900)}, box_=(-100, -100, 100, 100))
        self.assertEqual(len(got), 1)                      # the far bastion is outside the box, the near one is the same site
        s = got[0]
        self.assertEqual(s["facing"], "south")
        self.assertEqual(s["lines"], 20)
        self.assertTrue(s["linked"])
        self.assertEqual(s["replaces"], ["bastion-hit-t"])
        self.assertGreaterEqual(s["nest_distance"], F.NEST_SAFE)

    def test_judge_far_from_the_network(self):
        j = F.judge((0, 0), "north", [(200, 0)], [(100, 0)], [], {})
        self.assertFalse(j["linked"])
        self.assertIn("3 more roboport(s)", j["why"][0])
        self.assertEqual(F.judge((0, 0), "north", [], [], [], {})["roboport"], None)


class PlanOnAFakeMap(unittest.TestCase):
    def world(self, **kw):
        from tests.fakes import FakeWorld
        # a grid: generators at (0, -200); a pole line to (0, -40), a second one round the east to (80, 0)
        solid = {(0, y): "medium-electric-pole" for y in range(-200, -39, 8)}
        solid.update({(x, -200): "medium-electric-pole" for x in range(8, 81, 8)})
        solid.update({(80, y): "medium-electric-pole" for y in range(-192, 1, 8)})
        solid.update(kw.pop("solid", {}))
        return FakeWorld(solid=solid, **kw)

    def test_plan(self):
        from tests.fakes import Sandbox
        world = self.world(solid={(3, 3): "character-corpse", (1, 9): "entity-ghost"})
        with Sandbox(world):
            p, info = F.fort_plan("fort-t", 0, 0, "south", world=world, generators=[(0, -204)], enemies=[],
                                  covers=["a"], retires=["bastion-hit-t"])
            self.assertIsNotNone(p, info)
            items = [e["item"] for e in p.entities]
            self.assertEqual(items.count("laser-turret"), 16)
            self.assertEqual(items.count("stone-wall"), 240)
            self.assertEqual(info["at"], (0, 0))               # a corpse and a ghost are not in the way
            self.assertIn((1, 9), p.clear)
            self.assertTrue(info["meta"]["feeds_independent"])
            self.assertEqual(sorted(t[0] for t in info["meta"]["feeds"]), [0, 80])   # one on each line
            self.assertEqual(info["meta"]["retires"], ["bastion-hit-t"])
            self.assertEqual(info["meta"]["walls_left_out"], 0)
            self.assertEqual(info["bill"]["repair-pack"], 100)
            # no pole of the feed lines on a wall's tile, and the poles reach both grid ends
            walls = {(e["x"] - 0.5, e["y"] - 0.5) for e in p.entities if e["item"] == "stone-wall"}
            poles = {(e["x"] - 0.5, e["y"] - 0.5) for e in p.entities if e["item"] == F.POLE}
            self.assertFalse(walls & poles)
            self.assertGreater(len(poles), 4)
            # saved inside first, walls last
            path = p.save(defense=info["meta"])
            import json
            saved = json.loads(path.read_text())
            order = [e["item"] for e in saved["entities"]]
            self.assertLess(order.index("laser-turret"), order.index("stone-wall"))
            self.assertLess(order.index("substation"), order.index("laser-turret"))
            self.assertEqual(saved["defense"]["kind"], "fort")
            self.assertEqual(order[-1], "stone-wall")

    def test_moves_off_a_building_and_keeps_off_a_nest(self):
        from tests.fakes import Sandbox
        world = self.world(solid={(x, y): "assembling-machine-2" for x in range(-2, 2) for y in range(-2, 2)})
        with Sandbox(world):
            p, info = F.fort_plan("fort-m", 0, 0, "south", world=world, generators=[(0, -204)], enemies=[(0, F.NEST_SAFE + 2)])
            self.assertIsNotNone(p, info)
            self.assertNotEqual(info["at"], (0, 0))
            self.assertGreaterEqual(math.dist(info["at"], (0, F.NEST_SAFE + 2)), F.NEST_SAFE)
            b = F.box(*info["at"], "south")
            self.assertFalse(any(F.in_box((x, y), b) for x in range(-2, 2) for y in range(-2, 2)))

    def test_no_grid_no_fort(self):
        from tests.fakes import FakeWorld, Sandbox
        world = FakeWorld()
        with Sandbox(world):
            p, why = F.fort_plan("fort-n", 0, 0, "north", world=world, generators=[], enemies=[])
        self.assertIsNone(p)
        self.assertIn("no grid pole", why)

    def test_unknown_generators_fall_back_to_the_nearest_poles(self):
        from tests.fakes import Sandbox
        world = self.world()
        with Sandbox(world):
            p, info = F.fort_plan("fort-f", 0, 0, "south", world=world, generators=[], enemies=[])
        self.assertIsNotNone(p, info)
        self.assertFalse(info["meta"]["feeds_independent"])
        self.assertEqual(len(info["meta"]["feeds"]), 2)


if __name__ == "__main__":
    unittest.main()
