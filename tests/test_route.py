"""agent/route.py: waypoints over the known map for crew.lua's walks (no game, an in-memory map)."""
import json
import math
import sqlite3
import unittest

from agent import route, world


def make_db(water=(), entities=()):
    db = sqlite3.connect(":memory:")
    db.executescript(world.SCHEMA)
    db.executemany("insert into water values (?, ?)", list(water))
    db.executemany("insert into entity values (?, ?, ?, ?, 0, ?, ?, ?, ?, ?)", [
        (name, kind, (x1 + x2) / 2, (y1 + y2) / 2, force, x1, y1, x2, y2)
        for name, kind, force, x1, y1, x2, y2 in entities])
    return db


def blocked_by(db, points, start, goal):
    """Does any leg of start -> points -> goal cross water (sampled every quarter tile)?"""
    water = set(db.execute("select x, y from water"))
    path = [start] + points + [goal]
    for a, b in zip(path, path[1:]):
        n = max(1, int(math.dist(a, b) * 4))
        for k in range(n + 1):
            x, y = a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n
            if (math.floor(x), math.floor(y)) in water:
                return True
    return False


class Plan(unittest.TestCase):
    def setUp(self):
        route._cache.clear()

    def test_near_goal_needs_no_waypoints(self):
        self.assertEqual(route.plan(make_db(), (0, 0), (20, 10)), [])

    def test_open_ground_is_cut_into_short_legs(self):
        points = route.plan(make_db(), (0, 0), (200, 0))
        path = [(0, 0)] + points + [(200, 0)]
        self.assertTrue(all(math.dist(a, b) <= route.SEGMENT + 0.01 for a, b in zip(path, path[1:])))
        self.assertTrue(all(abs(y) < 3 for _, y in points))   # straight across

    def test_goes_round_a_lake(self):
        # A lake from x 40..80, y -60..60 between start and goal: the way goes round an end.
        lake = [(x, y) for x in range(40, 80) for y in range(-60, 60)]
        db = make_db(water=lake)
        points = route.plan(db, (0, 0), (120, 0))
        self.assertIsNotNone(points)
        self.assertFalse(blocked_by(db, points, (0, 0), (120, 0)))
        self.assertTrue(any(abs(y) >= 60 for _, y in points))

    def test_goes_through_the_gap_in_a_cliff_band(self):
        # A wall of cliffs along x = 50 from y -200 to 200, with a gap at y 20..30.
        cliffs = [("cliff", "cliff", "neutral", 49, y, 51, y + 4) for y in range(-200, 200, 4) if not 18 <= y < 30]
        db = make_db(entities=cliffs)
        points = route.plan(db, (0, 0), (100, 0))
        path = [(0, 0)] + points + [(100, 0)]
        for a, b in zip(path, path[1:]):
            if (a[0] - 50) * (b[0] - 50) <= 0 and a[0] != b[0]:
                y = a[1] + (b[1] - a[1]) * (50 - a[0]) / (b[0] - a[0])
                self.assertTrue(18 <= y <= 30, f"crosses the band at y={y:.1f}")

    def test_no_way_on_the_known_map(self):
        # The goal stands on an island ringed by water wider than the search margin allows round.
        ring = [(x, y) for x in range(60, 141) for y in range(-40, 41) if not (90 <= x <= 110 and -10 <= y <= 10)]
        db = make_db(water=ring)
        self.assertIsNone(route.plan(db, (0, 0), (100, 0)))

    def test_avoid_blocks_a_point_the_game_found_no_way_to(self):
        db = make_db()
        first = route.plan(db, (0, 0), (100, 0))
        around = route.plan(db, (0, 0), (100, 0), avoid=[(50, 0)])
        self.assertTrue(all(math.dist(p, (50, 0)) > route.AVOID for p in around))
        self.assertNotEqual(first, around)

    def test_buildings_cost_but_belts_do_not(self):
        # A block of furnaces covering y -20..20 at x 40..60 is walked round; belts are not.
        furnaces = [("stone-furnace", "furnace", "player", x, y, x + 2, y + 2)
                    for x in range(40, 60, 2) for y in range(-20, 20, 2)]
        belts = [("transport-belt", "transport-belt", "player", x, y, x + 1, y + 1)
                 for x in range(40, 60) for y in range(-20, 20)]
        around = route.plan(make_db(entities=furnaces), (0, 0), (100, 0))
        over = route.plan(make_db(entities=belts), (0, 0), (100, 0))
        self.assertTrue(any(abs(y) >= 19 for _, y in around))
        self.assertTrue(all(abs(y) < 3 for _, y in over))

    def test_goal_inside_a_building_is_still_reached(self):
        chest = [("wooden-chest", "container", "player", 99.6, -0.4, 100.4, 0.4)]
        self.assertIsNotNone(route.plan(make_db(entities=chest), (0, 0), (100, 0)))

    def test_cache_reuses_a_route(self):
        db = make_db()
        a = route.cached_plan(db, (0, 0), (100, 0), now=1000)
        db.executemany("insert into water values (?, ?)", [(x, y) for x in (50, 51) for y in range(-100, 100)])
        self.assertEqual(route.cached_plan(db, (0.5, 0), (100, 0), now=1010), a)
        self.assertIsNone(route.cached_plan(db, (0, 0), (100, 0), now=1000 + route.CACHE_TTL + 1))


class Serve(unittest.TestCase):
    def setUp(self):
        route._cache.clear()

    def test_answers_each_waiting_walk(self):
        db = make_db()
        wants = [{"name": "a", "id": 3, "from": [0, 0], "to": [100, 0]},
                 {"name": "b", "id": 4, "from": [0, 0], "to": [10, 0]}]
        out = route.answer(db, wants)
        self.assertEqual(out["a"]["id"], 3)
        self.assertTrue(len(out["a"]["via"]) >= 3)
        self.assertEqual(out["b"], {"id": 4, "via": []})

    def test_serve_reads_and_answers_through_the_crew_module(self):
        calls = []

        def call(fn, *args):
            calls.append((fn, args))
            return "[]" if fn == "route_wanted" else "ok"
        self.assertEqual(route.serve(call), 0)
        self.assertEqual([c[0] for c in calls], ["route_wanted"])

    def test_serve_ignores_a_module_error(self):
        self.assertEqual(route.serve(lambda fn, *a: "unknown function"), 0)

    def test_serve_sends_json(self):
        sent = []

        def call(fn, *args):
            if fn == "route_wanted":
                return json.dumps([{"name": "a", "id": 1, "from": [0, 0], "to": [100, 0]}])
            sent.append(json.loads(args[0]))
            return "ok"
        db = make_db()
        import contextlib
        from unittest import mock

        @contextlib.contextmanager
        def reading():
            yield db
        with mock.patch.object(route.world, "reading", reading):
            self.assertEqual(route.serve(call), 1)
        self.assertEqual(sent[0]["a"]["id"], 1)


if __name__ == "__main__":
    unittest.main()
