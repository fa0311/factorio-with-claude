"""Offline tests for artillery (agent/artillery.py): the arithmetic, the cell, the home battery, concrete,
remote positions and the sites, all on a fake map (no game, no RCON, no world.db)."""
import json
import math
import unittest

from agent import artillery as A
from tests.fakes import FakeWorld, Sandbox, tile_map


def oil_block(**kw):
    """The ground the cell is laid out for: the three lanes, the water pipes, a pole of the grid."""
    solid = {(x, -130): "transport-belt" for x in range(47, 73)}          # coal, heading east
    solid.update({(57, y): "transport-belt" for y in range(-129, -124)})   # sulfur, heading south
    solid.update({(x, -125): "transport-belt" for x in range(57, 65)})     # ... then east
    solid.update({(x, -119): "transport-belt" for x in range(51, 76)})     # plastic, heading west
    solid.update({(x, -118): "transport-belt" for x in range(52, 75)})     # coal
    solid.update({(x, -131): "transport-belt" for x in range(37, 73)})
    solid.update({(x, -132): "transport-belt" for x in range(37, 73)})
    solid.update({(x, -128): "pipe" for x in range(60, 64)})
    solid.update({(49, -128): "pipe-to-ground", (50, -128): "pipe-to-ground", (58, -128): "pipe-to-ground",
                  (59, -128): "pipe-to-ground", (61, -127): "pipe-to-ground", (61, -126): "pipe-to-ground"})
    solid[(51, -133)] = "small-electric-pole"
    solid[(65, -120)] = "small-electric-pole"
    solid.update(kw.pop("solid", {}))
    return FakeWorld(solid=solid, **kw)


def at(p, item):
    return [e for e in p.entities if e["item"] == item]


class Arithmetic(unittest.TestCase):
    def test_one_shell_kills_everything_but_a_behemoth_worm(self):
        # big worm: (1000 - 10) physical + (1000 - 10) x 70 % explosion = 1683 >= 1500 hp
        self.assertAlmostEqual(A.shell_damage("big-worm-turret"), 990 + 990 * 0.7)
        for name in ("biter-spawner", "spitter-spawner", "small-worm-turret", "medium-worm-turret", "big-worm-turret"):
            self.assertEqual(A.shells_for(name), 1, name)
        self.assertEqual(A.shells_for("behemoth-worm-turret"), 2)

    def test_what_a_shell_takes(self):
        # 8 explosives + 4 cannon shells (2 steel, 2 plastic, 2 explosives each) + 1 radar; explosives 2 from coal + sulfur + 10 water
        self.assertEqual(A.raw_per_shell(), {"coal": 8, "sulfur": 8, "water": 80, "steel-plate": 8, "plastic-bar": 8, "radar": 1})

    def test_cell_rate(self):
        rate, stages = A.cell_rate(machine="assembling-machine-2")
        self.assertAlmostEqual(stages["explosives"], 30 / 16)                 # one plant: 30 explosives a minute
        self.assertAlmostEqual(stages["explosive-cannon-shell"], 60 / 8 * 0.75 / 4)
        self.assertAlmostEqual(rate, 60 / 8 * 0.75 / 4)                       # 1.4: the cannon shells limit
        self.assertGreaterEqual(rate, 1.0)                                    # the brief: a shell a minute at least
        fast, stages = A.cell_rate(machine="assembling-machine-3")
        self.assertAlmostEqual(fast, 30 / 16)                                 # then the one chemical plant limits
        self.assertAlmostEqual(A.cell_rate(chem=2, machine="assembling-machine-3")[0], 60 / 8 * 1.25 / 4)

    def test_campaign(self):
        c = A.campaign({"biter-spawner": 13, "medium-worm-turret": 17, "big-worm-turret": 2}, turrets=2, rate=1.5)
        self.assertEqual(c["shells"], 40)                                     # 32 buildings x 1.25
        self.assertAlmostEqual(c["make_minutes"], 40 / 1.5)
        self.assertAlmostEqual(c["fire_minutes"], 40 * (200 / 60) / 2 / 60)
        self.assertEqual(c["minutes"], c["make_minutes"])                     # making, not firing, takes the time
        self.assertAlmostEqual(A.campaign({"biter-spawner": 8}, rate=1.0, stock=10)["make_minutes"], 0)

    def test_evolution(self):
        self.assertAlmostEqual(A.evolution_added(13, 0.8425), 13 * 0.002 * 0.1575 ** 2)
        self.assertLess(A.evolution_added(13, 0.8425), 0.001)

    def test_raw_bill_of_a_turret(self):
        r = A.raw_bill({"artillery-turret": 2})
        self.assertEqual(r["concrete"], 120)
        self.assertEqual(r["steel-plate"], 120)
        self.assertEqual(r["iron-plate"], 160)                                # 40 gears each
        self.assertEqual(r["advanced-circuit"], 40)


class Judge(unittest.TestCase):
    def setUp(self):
        self.nest = [("biter-spawner", 0, -200), ("big-worm-turret", 10, -215), ("spitter-spawner", -5, -190)]

    def test_range_and_safety(self):
        j = A.judge((0, 0), self.nest, ports=[(10, 10)])
        self.assertEqual(j["in_range"], 3)
        self.assertEqual(j["spawners_in_range"], 2)
        self.assertTrue(j["safe"] and j["covered"])
        self.assertAlmostEqual(j["nearest"], math.dist((0, 0), (-5, -190)))
        self.assertEqual(A.judge((0, 0), [("biter-spawner", 0, -222)])["in_range"], 0)     # inside 224, outside the margin
        j = A.judge((0, -150), self.nest)
        self.assertFalse(j["safe"])                                           # 40 tiles from a spawner
        self.assertFalse(j["covered"])
        self.assertEqual(A.judge((0, -180), self.nest)["too_near"], 2)        # the minimum range is 32

    def test_nests_and_propose(self):
        far = [("biter-spawner", 600, 600)]
        ns = A.nests(self.nest + far)
        self.assertEqual(len(ns), 2)
        self.assertEqual((ns[0]["spawners"], ns[0]["worms"]), (2, 1))
        self.assertEqual(A.nest_targets(ns[0]), {"biter-spawner": 1, "big-worm-turret": 1, "spitter-spawner": 1})
        got = A.propose(ns[0], self.nest + far, ports=[(0, -60), (0, 400)])
        self.assertTrue(got)
        for s in got:
            self.assertGreaterEqual(s["nearest"], A.NEST_SAFE)
            self.assertEqual(s["nest_in_range"], 3)
            self.assertLessEqual(s["roboport"], 55)
        self.assertEqual(A.propose(ns[0], self.nest, ports=[(0, 400)]), [])   # no roboport near enough


class Cell(unittest.TestCase):
    def test_cell(self):
        world = oil_block()
        with Sandbox(world):
            p = A.cell(world=world)
            self.assertEqual(p.problems, [])
            m = tile_map(p)                                                   # raises on an overlap
            self.assertEqual(len(at(p, "chemical-plant")), 1)
            self.assertEqual(at(p, "chemical-plant")[0]["recipe"], "explosives")
            recipes = sorted(e["recipe"] for e in p.entities if e.get("recipe"))
            self.assertEqual(recipes, ["artillery-shell", "explosive-cannon-shell", "explosives"])
            # nothing of the cell on a lane, a pipe or the crude oil's pipe ends
            self.assertFalse(set(m) & set(world.solid))
            # the plant's first fluid input (facing south: under its south-east corner) is a water pipe
            self.assertEqual(at(p, "chemical-plant")[0]["dir"], "south")
            self.assertEqual(m[(55, -125)]["item"], "pipe")
            self.assertEqual(m[(60, -127)]["fluid"], "water")                 # the tap, under the standing pipe at (60,-128)
            # no pipe-to-ground of ours on the column of the standing underground water line (x 61)
            self.assertFalse([e for e in at(p, "pipe-to-ground") if int(e["x"]) == 61])
            # inserters: coal, sulfur, plastic come off the lanes
            ins = {(int(e["x"] - 0.5), int(e["y"] - 0.5)): e for e in p.entities if "inserter" in e["item"]}
            self.assertEqual(ins[(54, -129)]["drop"], "south")
            self.assertEqual(ins[(56, -127)]["drop"], "west")
            self.assertEqual(ins[(54, -121)]["item"], "long-handed-inserter")
            # the stocked chests: steel and radars for 60 shells
            put = {k: v for e in p.entities for k, v in (e.get("put") or {}).items()}
            self.assertEqual(put, {"steel-plate": 480, "radar": 60})
            # the shell belt dives under the three lanes and ends beside the magazine
            ug = at(p, "underground-belt")
            self.assertEqual(sorted(e["ug"] for e in ug), ["input", "output"])
            self.assertEqual(abs(ug[0]["y"] - ug[1]["y"]), 4)
            self.assertEqual(m[A.MAGAZINE_TILE]["item"], A.MAGAZINE)
            # saved: power first, the shell assembler last (its recipe waits for the research)
            path = p.save(depots=A.depots(A.CELL_NAME, standing=False))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["entities"][0]["item"], A.POLE)
            self.assertEqual(saved["entities"][-1].get("recipe"), "artillery-shell")
            self.assertEqual(saved["depots"][0]["item"], "artillery-shell")

    def test_every_inserter_and_machine_has_a_pole(self):
        world = oil_block()
        with Sandbox(world):
            p = A.cell(world=world)
            poles = [(int(e["x"] - 0.5), int(e["y"] - 0.5)) for e in at(p, A.POLE)]
            for e in p.entities:
                if "inserter" in e["item"] or e.get("recipe"):
                    w, h = p.size(e["item"])
                    x0, y0 = round(e["x"] - w / 2), round(e["y"] - h / 2)
                    cells = [(x0 + i, y0 + j) for i in range(w) for j in range(h)]
                    self.assertTrue(any(abs(c[0] - q[0]) <= 3 and abs(c[1] - q[1]) <= 3 for c in cells for q in poles),
                                    f"{e['item']} at {e['x']},{e['y']} is outside every pole's supply area")

    def test_cell_refuses_other_ground(self):
        world = FakeWorld()
        with Sandbox(world):
            p = A.cell(world=world)
            self.assertTrue(p.problems)
            self.assertIn("no belt of coal", p.problems[0])
            self.assertEqual(p.entities, [])

    def test_home_needs_the_cell_and_keeps_to_its_ground(self):
        world = oil_block()
        with Sandbox(world) as box:
            self.assertIn("cell --save first", A.home(world=world, enemies=[]).problems[0])
            c = A.cell(world=world)
            c.save()
            h = A.home(world=world, enemies=[("biter-spawner", -45, -300)])
            self.assertEqual(h.problems, [])
            self.assertEqual(len(at(h, "artillery-turret")), 2)
            self.assertEqual(len(at(h, "inserter")), 2)
            self.assertIn("1 enemy buildings in automatic range", h.description)
            # the inserters stand between the magazine and a turret each
            mx, my = A.MAGAZINE_TILE
            self.assertEqual(sorted((int(e["x"] - 0.5), int(e["y"] - 0.5)) for e in at(h, "inserter")), [(mx, my - 1), (mx, my + 1)])
            order = [e["item"] for e in json.loads(h.save().read_text())["entities"]]
            self.assertEqual(order[-1], "artillery-turret")
            self.assertEqual(len(at(A.home(1, world=world, enemies=[]), "artillery-turret")), 1)
            with self.assertRaises(ValueError):
                A.home(3, world=world, enemies=[])
            self.assertTrue(box.plans.joinpath("artillery-home.json").exists())

    def test_the_whole_nest_is_in_range_of_the_home_battery(self):
        # the nest of 2026-12-21: its far corner and its near edge
        for name, x, y in (("medium-worm-turret", -58, -315), ("big-worm-turret", -62, -309), ("biter-spawner", -28, -285)):
            for (tx, ty), _, _ in A.HOME_TURRETS:
                d = math.dist((tx + 1.5, ty + 1.5), (x, y))
                self.assertLessEqual(d, A.RANGE - A.RANGE_MARGIN, (name, tx, ty))
                self.assertGreaterEqual(d, A.NEST_SAFE)

    def test_concrete(self):
        world = oil_block()
        with Sandbox(world):
            c = A.cell(world=world)
            c.save()
            p = A.concrete(world=world)
            self.assertEqual(p.problems, [])
            tile_map(p)
            m = at(p, "assembling-machine-2")                                  # never the first tier: it takes no fluid
            self.assertEqual(m[0]["recipe"], "concrete")
            self.assertEqual(sorted(e["dir"] for e in at(p, "pipe-to-ground")), ["north", "south"])
            self.assertEqual({k: v for e in p.entities for k, v in (e.get("put") or {}).items()},
                             {"stone-brick": 100, "iron-ore": 20})
            p.save()
            self.assertEqual([d["item"] for d in A.depots()], ["concrete", "artillery-shell"])


class Position(unittest.TestCase):
    def test_layout(self):
        ents = A.position_layout(0, 0, turrets=2)
        items = [e["item"] for e in ents]
        self.assertEqual(items.count("artillery-turret"), 2)
        self.assertEqual(items.count("inserter"), 2)
        chest = next(e for e in ents if e["item"] == A.STOCKED)
        self.assertEqual(chest["put"], {"artillery-shell": 20})
        self.assertEqual(chest["request"], {"artillery-shell": 20})
        three = A.position_layout(0, 0, turrets=3, lasers=4)
        items = [e["item"] for e in three]
        self.assertEqual((items.count("artillery-turret"), items.count("laser-turret"), items.count("substation")), (3, 4, 1))
        self.assertEqual(items.count("long-handed-inserter"), 1)             # chest to chest
        self.assertEqual(items.count(A.STOCKED), 2)
        with self.assertRaises(ValueError):
            A.position_layout(0, 0, lasers=3)

    def test_plan_on_a_fake_map(self):
        solid = {(0, y): "medium-electric-pole" for y in range(20, 101, 8)}
        solid.update({(x, y): "assembling-machine-2" for x in range(-1, 2) for y in range(-1, 2)})
        world = FakeWorld(solid=solid)
        with Sandbox(world):
            p, info = A.position_plan("artillery-t", 0, 0, turrets=4, lasers=2, world=world,
                                      enemies=[("biter-spawner", 0, -150)], ports=[(20, 20)])
            self.assertIsNotNone(p, info)
            tile_map(p)
            self.assertNotEqual(info["at"], (0, 0))                           # moved off the machine
            self.assertEqual(len(at(p, "artillery-turret")), 4)
            self.assertEqual(len(at(p, "laser-turret")), 2)
            self.assertTrue(info["meta"]["covered"])
            self.assertEqual(info["meta"]["in_range"], 1)
            self.assertGreater(len(at(p, A.POLE)), 2)                         # wired to the grid
            saved = json.loads(p.save(defense=info["meta"]).read_text())
            self.assertEqual(saved["entities"][-1]["item"], "artillery-turret")
            self.assertEqual(saved["defense"]["kind"], "artillery")

    def test_no_position_near_a_nest_or_off_the_grid(self):
        world = FakeWorld(solid={(0, 30): "medium-electric-pole"})
        with Sandbox(world):
            p, why = A.position_plan("artillery-n", 0, 0, world=world, enemies=[("big-worm-turret", 0, -40)], ports=[])
            self.assertIsNone(p)
            self.assertIn("enemy building", why)
        world = FakeWorld()
        with Sandbox(world):
            p, why = A.position_plan("artillery-g", 0, 0, world=world, enemies=[], ports=[])
            self.assertIsNone(p)
            self.assertIn("no grid pole", why)


if __name__ == "__main__":
    unittest.main()
