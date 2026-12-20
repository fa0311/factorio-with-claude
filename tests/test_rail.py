"""agent/rail.py and the rail grid of agent/scale.py: geometry, plan footprints, the builder
hook, the east iron line and the grid's rules. Offline: no game, nothing written outside a
temporary directory (the saved plans in plans/ are only read)."""
import json
import math
import types
import unittest

from agent import layout, oil, rail, scale
from agent.layout import Plan

from .fakes import FakeWorld, Sandbox


def rails(track):
    return track.entities()


class Geometry(unittest.TestCase):
    def test_straight_rails_have_odd_centres(self):
        t = rail.Track(0, 5, "east").straight(3)
        self.assertEqual([(e["x"], e["y"]) for e in rails(t)], [(1, 5), (3, 5), (5, 5)])
        self.assertEqual(rail.validate(rails(t)), [])
        with self.assertRaises(ValueError):
            rail.Track(0, 4, "east")            # an east-west track cannot have an even centre row

    def test_an_even_centre_is_a_problem(self):
        bad = [{"item": "rail", "entity": "straight-rail", "x": 2, "y": 4, "dir": "east"}]
        self.assertTrue(rail.validate(bad))

    def test_quarter_turn_moves_13_and_13(self):
        t = rail.Track(0, 5, "east").right()
        self.assertEqual((t.x, t.y, rail.D16[t.d]), (13, 18, "south"))
        self.assertEqual(sum(rail.COST[k] for k, *_ in t.pieces), 12)

    def test_cells_of_a_straight_rail_are_its_2x2(self):
        e = {"item": "rail", "entity": "straight-rail", "x": 1, "y": -31, "dir": "east"}
        self.assertEqual(sorted(rail.cells(e)), [(0, -32), (0, -31), (1, -32), (1, -31)])

    def test_signal_must_sit_on_a_signal_spot(self):
        t = rail.Track(0, 5, "east").straight(4)
        good = t.signal()
        self.assertEqual(rail.validate(rails(t) + [good]), [])
        self.assertTrue(rail.validate(rails(t) + [{**good, "y": good["y"] + 1}]))
        self.assertTrue(rail.validate([good] + rails(t)))        # before its rail in the plan

    def test_track_boxes_merge_runs(self):
        t = rail.Track(0, 5, "east").straight(10)
        self.assertEqual(rail.track_boxes(rails(t)), [[0, 4, 19, 4], [0, 5, 19, 5]])
        self.assertEqual(rail.track_boxes([{"item": "inserter", "x": 0.5, "y": 0.5}]), [])


class Footprints(unittest.TestCase):
    CURVE = {"item": "rail", "entity": "curved-rail-a", "x": 13, "y": -8, "dir": "northeast"}

    def test_plan_reserves_the_tiles_of_a_saved_rail_plan(self):
        with Sandbox() as box:
            ents = rails(rail.Track(0, 5, "east").straight(5)) + [self.CURVE, {
                "item": "locomotive", "x": 2, "y": 5, "dir": "east"}]
            (box.plans / "line.json").write_text(json.dumps({"name": "line", "entities": ents}))
            p = Plan("other")                                     # must not raise "unknown item"
            self.assertEqual(p.reserved[(9, 4)], ("line", "rail"))
            self.assertEqual(p.reserved[(0, 4)], ("line", "locomotive"))   # the carriage on its rails
            self.assertFalse(p.add("inserter", 9, 5))
            for c in rail.cells(self.CURVE):
                self.assertIn(c, p.reserved)

    def test_oil_footprint_and_connections_know_rails(self):
        self.assertEqual(sorted(oil.footprint(self.CURVE)), sorted(rail.cells(self.CURVE)))
        self.assertEqual(oil.connections({"item": "rail", "x": 1, "y": 5, "dir": "northeast"}), [])

    def test_rails_share_tiles_with_rails_and_carriages_only(self):
        a = {"item": "rail", "x": 1, "y": 5}
        self.assertTrue(rail.shares(a, dict(a)))
        self.assertTrue(rail.shares(a, {"item": "cargo-wagon", "x": 3, "y": 5}))
        self.assertFalse(rail.shares(a, {"item": "transport-belt", "x": 0.5, "y": 4.5}))
        self.assertFalse(rail.shares(a, {"item": "train-stop", "x": 1, "y": 5}))

    def test_every_rail_item_has_a_size(self):
        for item in layout.RAIL_ITEMS:
            self.assertIn(item, layout.SIZE)


class Builder(unittest.TestCase):
    """install(): what agent/build.py's survey / orders / Kit.add become."""

    def fake_build(self, cmds):
        class Kit:
            def __init__(self):
                self.seen = []

            def add(self, ent):
                self.seen.append(ent)

        return types.SimpleNamespace(survey=lambda plan, extra=(): {"entities": [], "obstacles": []},
                                     orders=lambda plan, info, kit, todo, spots: list(cmds),
                                     verify=lambda plan: [], Kit=Kit)

    def test_orders_turn_rail_work_into_wait_jobs(self):
        track = rail.Track(0, 5, "east").straight(4)
        loco = {"item": "locomotive", "x": 3, "y": 5, "dir": "east", "home": "A", "put": {"coal": 5},
                "schedule": [rail.record("A", "full")]}
        plan = {"entities": rails(track) + [{"item": "inserter", "x": 0.5, "y": 7.5, "drop": "north"}, loco]}
        cmds = [{"type": "walk", "x": 0, "y": 8}]
        cmds += [{"type": "place", "item": "rail", "x": e["x"], "y": e["y"]} for e in rails(track)]
        cmds += [{"type": "place", "item": "inserter", "x": 0.5, "y": 7.5, "drop": "north"},
                 {"type": "place", "item": "locomotive", "x": 3, "y": 5},
                 {"type": "put", "x": 3, "y": 5, "item": "coal", "count": 5}]
        build = self.fake_build(cmds)
        rail.install(build)
        rail.install(build)                                       # twice is harmless
        out = build.orders(plan, {}, None, list(range(len(plan["entities"]))), None)
        jobs = [c["rail"] for c in out if c["type"] == "wait"]
        self.assertEqual([j["op"] for j in jobs], ["place"] * 4 + ["place", "put", "schedule"])
        self.assertEqual([c["type"] for c in out if c["type"] != "wait"], ["walk", "place"])   # the inserter stays crew's
        self.assertEqual(jobs[-1]["track"], rail.track_boxes(plan["entities"]))   # the guard's ground
        self.assertEqual(jobs[-1]["home"], "A")

    def test_a_curve_costs_three_rails(self):
        build = self.fake_build([])
        rail.install(build)
        kit = build.Kit()
        kit.add({"item": "rail", "entity": "curved-rail-a", "x": 13, "y": -8, "dir": "northeast"})
        kit.add({"item": "rail", "x": 1, "y": 5, "dir": "east"})
        self.assertEqual(kit.seen[0]["put"], {"rail": 2})
        self.assertNotIn("put", kit.seen[1])

    def test_build_module_is_installed(self):
        from agent import build
        self.assertTrue(build._rail_installed)


class Grid(unittest.TestCase):
    def test_lines_and_rail_centres_are_odd(self):
        g = scale.GRID
        self.assertEqual((g["x0"] % 2, g["y0"] % 2), (1, 1))
        for c in g["track_centres"]:
            rail.Track(0, g["y0"] + c, "east")                    # raises on a row no rail can take
            rail.Track(g["x0"] + c, 0, "south")
        self.assertEqual([tuple(c + d for d in (-1, 0)) for c in g["track_centres"]], list(g["tracks"]))

    def test_seed_corridor_fits_what_stands(self):
        y = scale.GRID["y0"]
        rows = range(y + scale.GRID["corridor"][0], y + scale.GRID["corridor"][1] + 1)
        self.assertEqual(scale.GATE_Y, rows[0])                   # gates on the north margin row
        self.assertNotIn(scale.TRUNK_POLE_Y, rows)                # the trunk's poles stay south of it
        self.assertIn(scale.MEDIAN_Y, [y + d for d in scale.GRID["median"]])

    def test_a_crossing_never_touches_a_track_row(self):
        g = scale.GRID
        track = {d for t in g["tracks"] for d in t}
        self.assertFalse(track & set(g["crossing"]))
        steps = [abs(a - b) for a, b in zip(g["crossing"], g["crossing"][1:])]
        self.assertLessEqual(max(steps), 5)                       # a yellow underground belt reaches 5
        with Sandbox():
            p = Plan("x")
            first, last = scale.crossing(p, 300)
            self.assertEqual(p.problems, [])
            self.assertEqual(last, (300, scale.GATE_Y))
            self.assertEqual([e["ug"] for e in p.entities], ["input", "output", "input", "output"])

    def test_roboport_lattice_joins_and_keeps_clear(self):
        g = scale.GRID
        for axis in (0, 1):
            offs = sorted(o + g["pitch"] * k for k in (0, 1) for o in g["roboports"][axis])
            self.assertLessEqual(max(b - a for a, b in zip(offs, offs[1:])), 50)    # logistic areas touch
            self.assertLessEqual(offs[0], 55 - 4)                                   # construction reaches the line
        top, bottom, centres = scale.station_rows(0, -1)
        x1, y1, x2, y2 = scale.cell(0, -1)
        n = g["corner"]
        for sx, sy in scale.roboport_sites(0, -1):
            for x, y in scale.site_tiles(sx, sy):
                self.assertTrue(x1 <= x < x2 and y1 <= y < y2)
                self.assertFalse(top <= y <= bottom, f"roboport site {sx},{sy} is in the station strip")
                self.assertFalse((x < x1 + n or x >= x2 - n) and (y < y1 + n or y >= y2 - n))
        self.assertEqual(len(scale.kept_free(0, -1)), 9 * 24 + 4 * n * n)

    def test_station_tracks_are_rail_rows_clear_of_the_junction(self):
        top, bottom, centres = scale.station_rows(0, -1)
        south = scale.GRID["y0"]
        self.assertEqual(south - centres[0], rail.FIRST_TRACK)
        for c in centres:
            rail.Track(0, c, "east")
        self.assertEqual(bottom - top + 1, 30)

    def test_saved_v2_plans_keep_off_the_tracks_and_roboport_sites(self):
        self.assertEqual(scale.grid_problems(), [])


class EastIron(unittest.TestCase):
    def generate(self, box):
        with unittest.mock.patch("builtins.print"):
            return rail.east_iron(quiet=True, save=False)

    def test_generates_on_empty_ground(self):
        with Sandbox(FakeWorld()) as box:
            p = self.generate(box)
            ents = [p.entities[i] for i in sorted(range(len(p.entities)), key=lambda i: p.order[i])]
            self.assertEqual(rail.validate(ents), [])
            c = scale.GRID["y0"] + scale.GRID["track_centres"][1]
            self.assertTrue(all(e["y"] == c for e in ents if e["item"] in ("rail", "locomotive", "cargo-wagon")))
            self.assertEqual([e["item"] for e in ents if e["item"] in rail.ROLLING],
                             ["locomotive"] + ["cargo-wagon"] * 4 + ["locomotive"])
            self.assertEqual(len(rail.open_ends(ents)), 2)
            # the unloading belt ends on the tile south of the gate, heading north into it
            gx, gy = rail.EAST_IRON["gate"]
            last = p.entities[p.tiles[(gx, gy + 1)]]
            self.assertEqual((last["item"], last["dir"]), ("transport-belt", "north"))
            self.assertNotIn((gx, gy), p.tiles)                   # the gate tile is v2-red's
            # nothing but rails and rolling stock on the track rows; no rail on the other track
            g = scale.GRID
            for (x, y), i in p.tiles.items():
                if y - g["y0"] in g["tracks"][1]:
                    self.assertIn(p.entities[i]["item"], {"rail", "locomotive", "cargo-wagon"})
            stops = {e["station"]: e for e in ents if e["item"] == "train-stop"}
            self.assertEqual(set(stops), set(rail.EAST_IRON["stations"]))
            sched = [e for e in ents if e.get("schedule")]
            self.assertEqual(len(sched), 1)
            self.assertEqual([r["station"] for r in sched[0]["schedule"]], list(rail.EAST_IRON["stations"]))
            self.assertEqual(sched[0]["home"], rail.EAST_IRON["stations"][1])
            self.assertEqual(p.bill()["rail"], (rail.EAST_IRON["east"] - rail.EAST_IRON["west"]) // 2)

    def test_another_plans_ground_is_a_problem(self):
        with Sandbox(FakeWorld()) as box:
            (box.plans / "wall.json").write_text(json.dumps({"name": "wall", "entities": [
                {"item": "stone-furnace", "x": 300, "y": -31}]}))
            with self.assertRaises(SystemExit), unittest.mock.patch("builtins.print"):
                rail.east_iron(quiet=True, save=True)
            self.assertFalse((box.plans / "rail-east-iron.json").exists())

    def test_saved_plan_is_sound(self):
        path = layout.PLANS / "rail-east-iron.json"
        if not path.exists():
            self.skipTest("plans/rail-east-iron.json is not generated")
        ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        self.assertEqual(rail.validate(ents), [])
        self.assertEqual(scale.grid_problems(["rail-east-iron"]), [
            p for p in scale.grid_problems(["rail-east-iron"]) if "track of the rail grid" in p])
        order = [e["item"] in rail.ROLLING for e in ents]
        self.assertEqual(order, sorted(order))                    # rolling stock last

    def test_numbers(self):
        n = rail.line_numbers(224)
        self.assertEqual(n["train_load"], 16000)
        self.assertEqual(n["per_min"], 900)                       # the station belt limits, not the train
        self.assertLess(rail.line_numbers(224, supply=375)["per_min"], 376)
        self.assertAlmostEqual(rail.trip_seconds(251), 15.4, delta=0.3)   # measured in the sandbox


class OreLine(unittest.TestCase):
    """The racetrack of bin/rail line NAME (offline: geometry and sizing only)."""

    def test_racetrack_closes_and_crosses_nothing(self):
        t, info = rail.racetrack(488, 702, -33, rail.platform_length())
        ents = t.entities()
        self.assertEqual(rail.open_ends(ents), [])                 # a closed circuit
        self.assertEqual(rail.validate(ents), [])
        # no two pieces of the circuit share a tile except where consecutive pieces join
        owner = {}
        for i, e in enumerate(ents):
            for c in rail.cells(e):
                owner.setdefault(c, set()).add(i)
        n = len(ents)
        for c, who in owner.items():
            for a in who:
                for b in who:
                    if a < b:
                        self.assertIn(min(b - a, n - (b - a)), (1, 2, 3, 4), f"pieces {a} and {b} meet at {c}")
        # the trunk uses the grid's two tracks
        self.assertEqual((info["east"], info["west"]), (-31, -35))

    def test_platform_holds_the_train(self):
        L = rail.platform_length()
        line = rail.Line("east", -5)
        stop = 0 + L - 1
        cars = line.carriages(stop, rail.CONSIST)
        self.assertGreaterEqual(min(cars) - rail.ROLLING["locomotive"][1], 0)
        self.assertLessEqual(max(cars) + rail.ROLLING["locomotive"][1], L)
        self.assertEqual(stop % 2, 1)                                # stops have odd centres like rails

    def test_stations_and_signals_on_a_plan(self):
        with Sandbox():
            p = rail.RailPlan("ore", world=FakeWorld())
            t, info = rail.racetrack(40, 260, -33, rail.platform_length())
            p.lay(t)
            p.phase = 1
            rail.platform(p, rail.Line("west", info["yn"]), 260 - rail.platform_length() + 1, rail.CONSIST, "a", "load",
                          sides=(-1,), inserter="fast-inserter", belt="fast-transport-belt")
            rail.platform(p, rail.Line("east", info["ys"]), 40 + rail.platform_length() - 1, rail.CONSIST, "b", "unload",
                          sides=(1,), inserter="fast-inserter")
            n = rail.signals(p, t, info["spans"], rail.block_length())
        self.assertEqual(p.problems, [])
        self.assertGreaterEqual(n, t.length / rail.block_length() - 4)
        self.assertEqual(rail.validate(p.entities), [])

    def test_fleet_grows_with_the_ore(self):
        small, big = rail.fleet(600, 550), rail.fleet(1800, 550)
        self.assertLess(small["trains"], big["trains"] + 1)
        self.assertEqual(rail.fleet(1800, 550)["train_load"], 8000)  # four wagons of ore
        far = rail.fleet(1800, 2000)
        self.assertGreaterEqual(far["trains"], big["trains"])
        self.assertGreater(far["fuel_per_lap"], big["fuel_per_lap"])
        self.assertGreater(big["platform_max_per_min"], 1800)        # one platform carries a fast belt


class OreLineLoading(unittest.TestCase):
    """The loading end of an ore line (2026-12-20: rail-iron-e loaded one lane and one wagon)."""

    def test_columns_feed_both_lanes(self):
        with Sandbox():
            p = rail.RailPlan("ore", world=FakeWorld())
            rail.collectors(p, 30, -66, 10, low=-41, high=-83)
        self.assertEqual(p.problems, [])
        at = {(math.floor(e["x"]), math.floor(e["y"])): e["dir"] for e in p.entities}
        self.assertEqual(at[(29, -66)], "west")            # the belt's first tile ...
        self.assertNotIn((30, -66), at)                    # ... fed from nothing behind it,
        self.assertEqual(at[(29, -65)], "north")           # the south column from the south
        self.assertEqual(at[(29, -67)], "south")           # and the north column from the north
        self.assertEqual(at[(30, -65)], "west")            # the south column's turn under col - 1
        self.assertEqual(at[(30, -42)], "north")
        self.assertEqual(at[(10, -66)], "west")

    def test_one_column_only(self):
        with Sandbox():
            p = rail.RailPlan("ore", world=FakeWorld())
            rail.collectors(p, 30, -66, 10, high=-83)
        at = {(math.floor(e["x"]), math.floor(e["y"])) for e in p.entities}
        self.assertNotIn((29, -65), at)
        self.assertIn((29, -67), at)

    def test_buffer_chests_hold_one_wagon(self):
        a_wagon = rail.WAGON_SLOTS * rail.ORE_STACK
        held = 6 * rail.load_bar() * rail.ORE_STACK
        self.assertGreaterEqual(held, a_wagon)
        self.assertLess(held, 2 * a_wagon)

    def test_loading_never_waits_for_ever(self):
        f = rail.fleet(1512, 551)
        self.assertEqual(f["load_idle_s"], 80)               # one wagon of ore at 1,512/min
        self.assertGreaterEqual(rail.fleet(60000, 551)["load_idle_s"], f["stand_s"] // 4)
        self.assertLess(rail.fleet(0, 551)["load_idle_s"], 10 ** 7)

    def test_platform_chests_get_the_bar(self):
        with Sandbox():
            p = rail.RailPlan("ore", world=FakeWorld())
            rail.platform(p, rail.Line("west", -61), 1, rail.CONSIST, "a", "load", sides=(-1,), inserter="fast-inserter", bar=rail.load_bar())
        bars = {e.get("bar") for e in p.entities if e["item"] == "iron-chest"}
        self.assertEqual(bars, {rail.load_bar()})

    def test_saved_field_is_kept(self):
        with Sandbox() as box:
            drills = [{"item": "electric-mining-drill", "x": 726.5, "y": -59.5, "dir": "north"},
                      {"item": "electric-mining-drill", "x": 729.5, "y": -63.5, "dir": "south"}]
            belts = [{"item": "transport-belt", "x": x + 0.5, "y": -61.5, "dir": "west"} for x in range(724, 732)]
            poles = [{"item": "small-electric-pole", "x": 731.5, "y": -62.5}, {"item": "small-electric-pole", "x": 723.5, "y": -62.5}]
            (box.plans / "rail-x.json").write_text(json.dumps(
                {"name": "rail-x", "line": {"bands": [-62, -55]}, "entities": drills + belts + poles}))
            saved = rail._saved_field("rail-x")
            self.assertEqual(len(saved), 1)                   # band -55 has no drill
            b = saved[0]
            self.assertEqual((b["y"], b["lo"], b["hi"], b["belt"]), (-62, 725, 730, "transport-belt"))
            self.assertEqual([q[1] for q in b["poles"]], [723, 731])   # west first
            self.assertIsNone(rail._saved_field("rail-x", drop={-62}))
            self.assertIsNone(rail._saved_field("rail-none"))


if __name__ == "__main__":
    unittest.main()
