"""agent/layout.py: Plan.add, the belt router, poles and wires, and the Bus geometry."""
import math
import unittest

from agent import layout
from agent.layout import Bus, Plan

from .fakes import (FakeWorld, Sandbox, footprint, inserter_ends, pole_groups, powered, tile_map, VECTOR)

BELTS = {"transport-belt", "underground-belt", "splitter"}


def belt_at(plan, x, y):
    i = plan.tiles.get((x, y))
    return None if i is None else plan.entities[i]


class PlanAdd(unittest.TestCase):
    def test_free_ground(self):
        with Sandbox():
            p = Plan("t")
            self.assertTrue(p.add("assembling-machine-1", 0, 0, recipe="iron-gear-wheel"))
            self.assertEqual(p.entities[0]["x"], 1.5)
            self.assertEqual(p.entities[0]["y"], 1.5)
            self.assertEqual(len(p.tiles), 9)
            self.assertEqual(p.problems, [])

    def test_overlap_in_plan_is_a_problem(self):
        with Sandbox():
            p = Plan("t")
            p.add("stone-furnace", 0, 0)
            self.assertFalse(p.add("inserter", 1, 1))
            self.assertEqual(len(p.problems), 1)

    def test_same_belt_twice_is_kept_once(self):
        with Sandbox():
            p = Plan("t")
            self.assertTrue(p.add("transport-belt", 0, 0, dir="east"))
            self.assertTrue(p.add("transport-belt", 0, 0, dir="east"))
            self.assertEqual(len(p.entities), 1)
            self.assertEqual(p.problems, [])

    def test_existing_same_entity_is_adopted(self):
        with Sandbox(FakeWorld(solid={(c % 2, c // 2): "stone-furnace" for c in range(4)})):
            p = Plan("t")
            self.assertTrue(p.add("stone-furnace", 0, 0))
            self.assertEqual(p.problems, [])

    def test_existing_other_entity_blocks(self):
        with Sandbox(FakeWorld(solid={(0, 0): "wooden-chest"})):
            p = Plan("t")
            self.assertFalse(p.add("inserter", 0, 0))
            self.assertIn("blocked by wooden-chest", p.problems[0])

    def test_water_blocks_and_trees_do_not(self):
        with Sandbox(FakeWorld(water={(0, 0)}, wild={(5, 5)})):
            p = Plan("t")
            self.assertFalse(p.add("inserter", 0, 0))
            self.assertTrue(p.add("inserter", 5, 5))
            self.assertIn("blocked by water", p.problems[0])

    def test_optional_never_records_a_problem(self):
        with Sandbox(FakeWorld(solid={(0, 0): "wooden-chest"})):
            p = Plan("t")
            self.assertFalse(p.add("gun-turret", 0, 0, optional=True))
            self.assertEqual(p.problems, [])

    def test_replace_builds_over_our_entity_but_not_water(self):
        with Sandbox(FakeWorld(solid={(0, 0): "transport-belt"}, water={(3, 3)})):
            p = Plan("t")
            self.assertTrue(p.add("splitter", 0, 0, dir="north", replace=True))
            self.assertFalse(p.add("pipe", 3, 3, replace=True))

    def test_reserved_by_another_plan(self):
        with Sandbox() as box:
            box.plan_file("other", [{"item": "stone-furnace", "x": 1.0, "y": 1.0}])
            p = Plan("t")
            self.assertFalse(p.add("inserter", 1, 1))
            self.assertIn("stone-furnace of plan other", p.problems[0])

    def test_reserve_list_limits_what_is_reserved(self):
        with Sandbox() as box:
            box.plan_file("other", [{"item": "stone-furnace", "x": 1.0, "y": 1.0}])
            p = Plan("t", reserve=[])
            self.assertTrue(p.add("inserter", 1, 1))

    def test_two_plans_share_a_pole(self):
        with Sandbox() as box:
            box.plan_file("other", [{"item": "small-electric-pole", "x": 0.5, "y": 0.5}])
            p = Plan("t")
            self.assertTrue(p.add("small-electric-pole", 0, 0))
            self.assertEqual(p.problems, [])

    def test_two_plans_may_not_lay_one_belt_two_ways(self):
        """docs/review.md 6: purple-circuits and purple-pack did this at (62,-214) and
        (62,-226), and the builder would turn the belt back and forth on every pass."""
        with Sandbox() as box:
            box.plan_file("other", [{"item": "transport-belt", "x": 0.5, "y": 0.5, "dir": "north"},
                                    {"item": "underground-belt", "x": 2.5, "y": 0.5, "dir": "east", "ug": "input"}])
            p = Plan("t")
            self.assertFalse(p.add("transport-belt", 0, 0, dir="east"))
            self.assertIn("plan other", p.problems[0])
            self.assertTrue(p.add("transport-belt", 0, 0))                 # north, as the other plan
            self.assertFalse(p.add("underground-belt", 2, 0, dir="east", ug="output"))
            self.assertTrue(p.add("underground-belt", 2, 0, dir="east", ug="input"))

    def test_one_plan_may_not_lay_one_belt_two_ways(self):
        with Sandbox():
            p = Plan("t")
            self.assertTrue(p.add("transport-belt", 0, 0, dir="east"))
            self.assertTrue(p.add("transport-belt", 0, 0, dir="east"))   # the same belt twice: fine
            self.assertFalse(p.add("transport-belt", 0, 0, dir="north"))
            self.assertEqual(len(p.problems), 1)

    def test_unknown_items_raise(self):
        with Sandbox():
            with self.assertRaises(ValueError):
                Plan("t").add("no-such-machine", 0, 0)

    def test_big_machines_have_their_size(self):
        with Sandbox() as box:
            box.plan_file("other", [{"item": "oil-refinery", "x": 2.5, "y": 2.5},
                                    {"item": "rocket-silo", "x": 20.5, "y": 20.5}])
            p = Plan("t")
            self.assertFalse(p.add("transport-belt", 4, 4))     # inside the refinery's 5x5
            self.assertFalse(p.add("transport-belt", 24, 24))   # inside the silo's 9x9
            self.assertEqual(p.size("pump", "east"), (2, 1))

    def test_own_last_version_is_not_in_the_way(self):
        world = FakeWorld(solid={(0, 0): "inserter"})
        with Sandbox(world) as box:
            box.plan_file("t", [{"item": "inserter", "x": 0.5, "y": 0.5, "drop": "south"}])
            p = Plan("t")
            # The new version puts a belt where the old version's inserter stands.
            self.assertTrue(p.add("transport-belt", 0, 0, dir="east"))
            self.assertEqual(p.problems, [])

    def test_adopt_box_takes_hand_built_ground(self):
        world = FakeWorld(solid={(2, 2): "wooden-chest", (20, 20): "wooden-chest"})
        with Sandbox(world):
            p = Plan("t", adopt=[(0, 0, 10, 10)])
            self.assertTrue(p.add("inserter", 2, 2))
            self.assertFalse(p.add("inserter", 20, 20))

    def test_save_refuses_a_plan_with_problems(self):
        with Sandbox(FakeWorld(water={(0, 0)})):
            p = Plan("t")
            p.add("inserter", 0, 0)
            with self.assertRaises(SystemExit):
                p.save()

    def test_save_orders_by_phase(self):
        with Sandbox() as box:
            p = Plan("t")
            p.phase = 2
            p.add("inserter", 0, 0)
            p.phase = 1
            p.add("wooden-chest", 1, 0)
            p.save()
            import json
            ents = json.loads((box.plans / "t.json").read_text())["entities"]
            self.assertEqual([e["item"] for e in ents], ["wooden-chest", "inserter"])

    def test_save_writes_meta_keys_in_one_atomic_write(self):
        import json
        import os
        from unittest import mock
        with Sandbox() as box:
            p = Plan("t")
            p.add("inserter", 0, 0)
            real, calls = os.replace, []
            with mock.patch.object(os, "replace", lambda a, b: calls.append((a, b)) or real(a, b)):
                p.save(replaces=["old"], defense={"kind": "line"})
            self.assertEqual(len(calls), 1)
            data = json.loads((box.plans / "t.json").read_text())
            self.assertEqual(data["replaces"], ["old"])
            self.assertEqual(data["defense"], {"kind": "line"})
            self.assertEqual([q.name for q in box.plans.iterdir()], ["t.json"])   # no temporary file left

    def test_fluid_plan_saves_replaces_once(self):
        import json
        from pathlib import Path as P
        from unittest import mock
        from agent import oil
        with Sandbox() as box:
            p = oil.FluidPlan("t", replaces=["old"])
            p.add("inserter", 0, 0)
            writes = []
            real = P.write_text
            with mock.patch.object(P, "write_text", lambda self, *a, **k: writes.append(self.name) or real(self, *a, **k)):
                p.save()
            self.assertEqual(len(writes), 1)
            self.assertEqual(json.loads((box.plans / "t.json").read_text())["replaces"], ["old"])


class OilCheck(unittest.TestCase):
    def test_reports_one_belt_laid_two_ways(self):
        from unittest import mock
        from agent import oil, world
        with Sandbox() as box, mock.patch.object(oil, "PLANS", box.plans), \
                mock.patch.object(world, "World", lambda: box.world):
            box.world.db.executescript(world.SCHEMA)
            box.plan_file("a", [{"item": "transport-belt", "x": 0.5, "y": 0.5, "dir": "east"},
                                {"item": "transport-belt", "x": 1.5, "y": 0.5, "dir": "east"}])
            box.plan_file("b", [{"item": "transport-belt", "x": 0.5, "y": 0.5, "dir": "north"},
                                {"item": "transport-belt", "x": 1.5, "y": 0.5, "dir": "east"}])
            problems = oil.check(["b"], verbose=False)
            self.assertEqual(problems, ["direction at (0, 0): transport-belt faces north in b, east in a"])


class Router(unittest.TestCase):
    def check_chain(self, p, a, b):
        """Follow the belt from a to b through the plan; every piece points to the next one."""
        at, seen = tuple(a), 0
        while at != tuple(b):
            e = belt_at(p, *at)
            self.assertIsNotNone(e, f"no belt at {at}")
            dx, dy = VECTOR[e["dir"]]
            if e["item"] == "underground-belt":
                self.assertEqual(e["ug"], "input", f"belt enters an underground output at {at}")
                for n in range(1, 6):
                    out = belt_at(p, at[0] + dx * n, at[1] + dy * n)
                    if out and out["item"] == "underground-belt" and out["dir"] == e["dir"]:
                        break
                else:
                    self.fail(f"underground at {at} has no exit within 5 tiles")
                self.assertEqual(out["ug"], "output")
                at = (at[0] + dx * (n + 1), at[1] + dy * (n + 1))
            else:
                at = (at[0] + dx, at[1] + dy)
            seen += 1
            self.assertLess(seen, 1000)
        self.assertEqual(belt_at(p, *b)["item"], "transport-belt", "the goal must be a plain belt")

    def test_straight_line(self):
        with Sandbox():
            p = Plan("t")
            p.route((0, 0), (10, 0))
            self.assertEqual(p.problems, [])
            self.assertEqual(len(p.entities), 11)
            self.assertTrue(all(e["dir"] == "east" and e["item"] == "transport-belt" for e in p.entities))

    def test_turn_and_last(self):
        with Sandbox():
            p = Plan("t")
            p.route((0, 0), (5, 5), last="west")
            self.assertEqual(p.problems, [])
            self.assertEqual(belt_at(p, 5, 5)["dir"], "west")
            # The chain from a reaches b (ignoring the forced last direction).
            e = belt_at(p, 5, 5)
            e["dir"], keep = "south", e["dir"]
            try:
                at = (0, 0)
                for _ in range(20):
                    if at == (5, 5):
                        break
                    d = VECTOR[belt_at(p, *at)["dir"]]
                    at = (at[0] + d[0], at[1] + d[1])
                self.assertEqual(at, (5, 5))
            finally:
                e["dir"] = keep

    def test_dives_under_a_wall(self):
        wall = {(5, y): "stone-wall" for y in range(-20, 21)}
        with Sandbox(FakeWorld(solid=wall)):
            p = Plan("t")
            p.route((0, 0), (10, 0))
            self.assertEqual(p.problems, [])
            ugs = [e for e in p.entities if e["item"] == "underground-belt"]
            self.assertEqual(len(ugs), 2)
            self.check_chain(p, (0, 0), (10, 0))
            self.assertNotIn((5, 0), p.tiles)

    def test_straight_dives_within_reach(self):
        wall = {(x, 0): "stone-furnace" for x in range(3, 7)}   # four tiles
        with Sandbox(FakeWorld(solid=wall)):
            p = Plan("t")
            p.route((0, 0), (12, 0), straight=True, reach=4)
            self.assertEqual(p.problems, [])
            self.check_chain(p, (0, 0), (12, 0))

    def test_straight_cannot_pass_a_gap_beyond_reach(self):
        wall = {(x, 0): "stone-furnace" for x in range(3, 8)}   # five tiles
        with Sandbox(FakeWorld(solid=wall)):
            p = Plan("t")
            p.route((0, 0), (12, 0), straight=True, reach=4)
            self.assertTrue(any("no belt route" in m for m in p.problems))

    def test_never_surfaces_on_the_goal(self):
        # The only way past the obstacle would surface on the goal tile itself: refused.
        with Sandbox(FakeWorld(solid={(9, 0): "wooden-chest"})):
            p = Plan("t")
            p.route((0, 0), (10, 0), straight=True)
            self.assertTrue(any("no belt route" in m for m in p.problems))
            self.assertFalse(any(e["item"] == "underground-belt" and (e["x"], e["y"]) == (10.5, 0.5)
                                 for e in p.entities))

    def test_first_tile_is_plain_unless_dive_first(self):
        with Sandbox(FakeWorld(solid={(1, 0): "wooden-chest"})):
            p = Plan("t")
            p.route((0, 0), (6, 0), straight=True, dive_first=True)
            self.assertEqual(p.problems, [])
            self.assertEqual(belt_at(p, 0, 0)["item"], "underground-belt")
        with Sandbox(FakeWorld(solid={(1, 0): "wooden-chest"})):
            p = Plan("t")
            p.route((0, 0), (6, 0), straight=True)
            self.assertTrue(p.problems)   # a plain first tile cannot dive

    def test_blocked_end(self):
        with Sandbox(FakeWorld(solid={(10, 0): "wooden-chest"})):
            p = Plan("t")
            p.route((0, 0), (10, 0))
            self.assertIn("an end is blocked", p.problems[0])

    def test_avoid(self):
        with Sandbox():
            p = Plan("t")
            p.route((0, 0), (10, 0), avoid={(5, 0)})
            self.assertEqual(p.problems, [])
            self.assertNotIn((5, 0), p.tiles)

    def test_does_not_dive_over_an_underground_of_the_same_axis(self):
        """docs/review.md 12: a dive over a standing underground belt running the same way
        would pair our entrance with that one."""
        world = FakeWorld(solid={(4, 0): "underground-belt", **{(5, y): "stone-wall" for y in range(-30, 31)}})
        with Sandbox(world):
            p = Plan("t")
            p.route((0, 0), (10, 0), straight=True)
            ugs = sorted(e["x"] for e in p.entities if e["item"] == "underground-belt")
            self.assertFalse(ugs and ugs[0] < 4 < ugs[-1])

    def test_dives_over_another_plans_crossing_underground(self):
        with Sandbox(FakeWorld(solid={(5, y): "stone-wall" for y in range(-30, 31)})) as box:
            box.plan_file("other", [{"item": "underground-belt", "x": 4.5, "y": 0.5, "dir": "north", "ug": "input"}])
            p = Plan("t")
            p.route((0, 0), (10, 0), straight=True)
            self.assertEqual(p.problems, [])
            box.plan_file("other", [{"item": "underground-belt", "x": 4.5, "y": 0.5, "dir": "east", "ug": "input"}])
            p = Plan("t")
            p.route((0, 0), (10, 0), straight=True)
            self.assertIn("no belt route", p.problems[0])

    def test_a_route_of_one_tile_has_a_direction(self):
        with Sandbox():
            p = Plan("t")
            p.route((0, 0), (0, 0), dive_first=True)
            self.assertEqual(p.entities[0]["dir"], "north")

    def assert_wired(self, p):
        poles = [e for e in p.entities if e["item"] == "small-electric-pole"]
        self.assertEqual(len(pole_groups(poles)), 1, "the poles are not one network")

    def test_poles_along_a_line(self):
        with Sandbox():
            p = Plan("t")
            p.poles([(0, 0), (30, 0), (30, 20)])
            self.assertEqual(p.problems, [])
            self.assert_wired(p)

    def test_poles_step_back_around_obstacles(self):
        with Sandbox(FakeWorld(solid={(7, 0): "wooden-chest", (14, 0): "wooden-chest"})):
            p = Plan("t")
            p.poles([(0, 0), (30, 0)])
            self.assertEqual(p.problems, [])
            self.assert_wired(p)

    def test_wire_around_a_wall(self):
        wall = {(10, y): "stone-wall" for y in range(-5, 6)}
        with Sandbox(FakeWorld(solid=wall)):
            p = Plan("t")
            p.wire((0, 0), (20, 0))
            self.assertEqual(p.problems, [])
            self.assert_wired(p)
            tiles = {(math.floor(e["x"]), math.floor(e["y"])) for e in p.entities}
            self.assertIn((0, 0), tiles)
            self.assertIn((20, 0), tiles)

    def test_wire_reuses_a_standing_pole(self):
        with Sandbox(FakeWorld(solid={(7, 0): "small-electric-pole"})):
            p = Plan("t")
            p.wire((0, 0), (14, 0))
            self.assertEqual(p.problems, [])
            self.assertEqual(len(p.entities), 3)   # the standing pole is taken into the plan


class BusGeometry(unittest.TestCase):
    """A small bus like base.factory(): the invariants every generated row must keep."""

    def build(self, depot="tail"):
        p = Plan("bus")
        bus = Bus(p, 8, top=-41, row_east=4)
        bus.lane("iron-plate", -24)
        bus.lane("copper-plate", -24)
        bus.row("iron-gear-wheel", 2, {"N1": "iron-plate"}, "iron-gear-wheel", stock=4, depot=depot)
        bus.row("copper-cable", 2, {"N1": "copper-plate"}, "copper-cable", stock=1, depot=depot)
        bus.row("electronic-circuit", 3, {"N1": "iron-plate", "N2": "copper-cable"}, "electronic-circuit",
                stock=4, depot=depot)
        bus.row("inserter", 1, {"N1": "iron-plate", "N2": "iron-gear-wheel", "S2": "electronic-circuit"},
                "inserter", stock=2, depot=depot)
        bus.row(None, 2, {"N1": "iron-gear-wheel", "N2": "inserter"}, machine="lab")
        bus.depot_late("iron-plate", inserters=2)
        bus.finish(phase=0)
        return p, bus

    def each_layout(self):
        for depot in ("start", "tail", "end"):
            with self.subTest(depot=depot), Sandbox():
                yield (depot, *self.build(depot))

    def test_no_problems_and_no_overlap(self):
        for depot, p, bus in self.each_layout():
            self.assertEqual(p.problems, [])
            tile_map(p)   # asserts that no two entities share a tile

    def test_every_machine_is_powered(self):
        for depot, p, bus in self.each_layout():
            poles = [e for e in p.entities if e["item"] == "small-electric-pole"]
            for e in p.entities:
                if e["item"] in ("assembling-machine-1", "lab") or "inserter" in e["item"]:
                    self.assertTrue(powered(p, e, poles), f"{e['item']} at {e['x']},{e['y']} has no power")

    def test_poles_form_one_network(self):
        for depot, p, bus in self.each_layout():
            poles = [e for e in p.entities if e["item"] == "small-electric-pole"]
            self.assertEqual(len(pole_groups(poles)), 1)

    def test_every_inserter_moves_between_a_belt_and_a_machine(self):
        for depot, p, bus in self.each_layout():
            tiles = tile_map(p)
            holders = {"assembling-machine-1", "lab", "iron-chest"}
            for e in p.entities:
                if "inserter" not in e["item"]:
                    continue
                pick, drop = inserter_ends(e)
                src, dst = tiles.get(pick), tiles.get(drop)
                where = f"{e['item']} at {e['x']},{e['y']} dropping {e['drop']}"
                self.assertIsNotNone(src, where + ": nothing to take from")
                self.assertIsNotNone(dst, where + ": nothing to drop into")
                kinds = {src["item"] in BELTS, dst["item"] in BELTS}
                self.assertTrue(src["item"] in BELTS | holders and dst["item"] in BELTS | holders, where)
                self.assertTrue(dst["item"] in holders or src["item"] in holders, where + ": belt to belt")
                self.assertNotEqual(kinds, {True}, where)

    def test_depots_are_reachable_and_stands_are_free(self):
        for depot, p, bus in self.each_layout():
            tiles = tile_map(p)
            self.assertTrue(bus.depots)
            for d in bus.depots:
                chest = (math.floor(d["chest"][0]), math.floor(d["chest"][1]))
                self.assertEqual(tiles[chest]["item"], "iron-chest", d)
                self.assertLessEqual(math.dist(d["chest"], d["stand"]), 10, d)
                stand = (math.floor(d["stand"][0]), math.floor(d["stand"][1]))
                self.assertNotIn(stand, tiles, f"a builder would stand on {tiles.get(stand, {}).get('item')}: {d}")
                # A chest is filled by an inserter that drops into it.
                fed = [e for e in p.entities if "inserter" in e["item"] and inserter_ends(e)[1] == chest]
                self.assertTrue(fed, f"nothing fills the depot chest {d}")

    def test_lanes_three_apart_and_rows_in_bands(self):
        for depot, p, bus in self.each_layout():
            xs = sorted(x for x, _ in bus.lanes.values())
            self.assertEqual([b - a for a, b in zip(xs, xs[1:])], [3] * (len(xs) - 1))
            machines = [e for e in p.entities if e["item"] in ("assembling-machine-1", "lab")]
            for e in machines:
                self.assertLess(e["x"], 8, "machines stay west of the bus")


if __name__ == "__main__":
    unittest.main()
