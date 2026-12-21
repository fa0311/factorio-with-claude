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
        far = route.WIDE * route.MARGIN + 50     # a wall longer than the wide search's margin
        db.executemany("insert into water values (?, ?)", [(x, y) for x in (50, 51) for y in range(-far, far)])
        self.assertEqual(route.cached_plan(db, (0.5, 0), (100, 0), now=1010), a)
        self.assertIsNone(route.cached_plan(db, (0, 0), (100, 0), now=1000 + route.CACHE_TTL + 1))

    def test_a_wall_longer_than_the_margin_is_walked_round_in_the_wide_search(self):
        db = make_db(water=[(x, y) for x in (50, 51) for y in range(-100, 100)])
        points = route.plan(db, (0, 0), (100, 0))
        self.assertIsNotNone(points)
        self.assertFalse(blocked_by(db, points, (0, 0), (100, 0)))


class Rails(unittest.TestCase):
    def setUp(self):
        route._cache.clear()

    def track(self):
        return [("straight-rail", "straight-rail", "player", x, -1, x + 2, 1) for x in range(0, 200, 2)]

    def test_a_walk_does_not_follow_the_track(self):
        db = make_db(entities=self.track())
        points = route.plan(db, (2, 0), (198, 0))
        on = [p for p in points if abs(p[1]) < 2 and 20 < p[0] < 180]
        self.assertTrue(points)
        self.assertEqual(on, [])

    def test_a_track_is_crossed(self):
        db = make_db(entities=self.track())
        self.assertIsNotNone(route.plan(db, (100, -40), (100, 40)))


def spawner(x, y):
    return ("biter-spawner", "unit-spawner", "enemy", x - 2.5, y - 2.5, x + 2.5, y + 2.5)


def worm(x, y):
    return ("big-worm-turret", "turret", "enemy", x - 1.5, y - 1.5, x + 1.5, y + 1.5)


def nearest(points, start, goal, pieces):
    """The least distance of the walk start -> points -> goal from any of `pieces` (sampled)."""
    path = [start] + points + [goal]
    best = math.inf
    for a, b in zip(path, path[1:]):
        n = max(1, int(math.dist(a, b)))
        for k in range(n + 1):
            q = (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n)
            best = min(best, min(math.dist(q, p) for p in pieces))
    return best


class Nests(unittest.TestCase):
    """Ground within NEST_REACH of a spawner or worm (2026-12-21: 60 workers died 21-50 tiles from
    the spawner at -295,-515, on the routes round the end of the cliff band beside it)."""

    def setUp(self):
        route._cache.clear()

    def test_a_nest_on_the_way_is_walked_round_beyond_its_reach(self):
        db = make_db(entities=[spawner(100, 0), worm(104, 6)])
        found = route.survey(db, (0, 0), (200, 0))
        self.assertEqual(found["danger"], 0)
        self.assertGreaterEqual(nearest(found["via"], (0, 0), (200, 0), [(100, 0), (104, 6)]), route.NEST_REACH - 2 * route.CELL)

    def test_the_gap_beside_a_nest_is_not_taken_when_the_wall_has_an_end(self):
        # The cliff band of -242,-425 .. -281,-497: its near end lies 20 tiles from a spawner, the
        # far end 150 tiles on. Before, the way led round the near end.
        cliffs = [("cliff", "cliff", "neutral", 99, y, 101, y + 4) for y in range(-150, 0, 4)]
        db = make_db(entities=cliffs + [spawner(100, 20)])
        found = route.survey(db, (60, -40), (140, -40))
        self.assertEqual(found["danger"], 0)
        self.assertGreaterEqual(nearest(found["via"], (60, -40), (140, -40), [(100, 20)]), route.NEST_REACH - 2 * route.CELL)
        self.assertTrue(any(y < -150 for _, y in found["via"]))       # round the far end

    def test_the_only_way_through_a_nest_is_given_and_reported(self):
        # Water from far north to far south, a ford 10 tiles wide, a spawner at the ford.
        far = route.WIDE * 100 + 200
        wall = [(x, y) for x in (100, 101) for y in range(-far, far) if not -5 <= y < 5]
        db = make_db(water=wall, entities=[spawner(100, 15)])
        found = route.survey(db, (0, 0), (200, 0))
        self.assertIsNotNone(found["via"])
        self.assertGreater(found["danger"], route.NEST_REACH)
        out = route.answer(db, [{"name": "a", "id": 7, "from": [0, 0], "to": [200, 0]}])
        self.assertEqual(out["a"]["danger"], found["danger"])

    def test_a_safe_route_carries_no_danger(self):
        out = route.answer(make_db(entities=[spawner(100, 0)]), [{"name": "a", "id": 7, "from": [0, 0], "to": [200, 0]}])
        self.assertNotIn("danger", out["a"])

    def test_a_goal_inside_the_reach_is_reached_without_a_report(self):
        # A turret post that fights the nest: the way in is the walk's own business.
        db = make_db(entities=[spawner(100, 0)])
        found = route.survey(db, (0, 0), (70, 0))
        self.assertIsNotNone(found["via"])
        self.assertEqual(found["danger"], 0)

    def test_a_start_inside_the_reach_leaves_it_and_goes_round(self):
        # Straightening must not run on through the nest's ground because the path began in it.
        db = make_db(entities=[spawner(100, 0)])
        start, goal = (100 - route.NEST_REACH + 6, 0), (200, 0)
        found = route.survey(db, start, goal)
        self.assertEqual(found["danger"], 0)
        self.assertGreaterEqual(nearest(found["via"], start, goal, [(100, 0)]), route.NEST_REACH - 8)

    def test_a_nest_outside_the_box_still_reaches_into_it(self):
        # The spawner stands beyond the search box; its reach covers ground inside.
        db = make_db(entities=[spawner(100, -route.MARGIN - 30)])
        g = route.build_grid(db, (0, 0), (200, 0))
        self.assertEqual(g.nest[g.index(100, -route.MARGIN + 10)], 2)
        self.assertEqual(g.nest[g.index(100, 0)], 0)
        self.assertEqual(route.build_grid(db, (0, 0), (200, 0), nests=False).nest[g.index(100, -route.MARGIN + 10)], 0)

    def test_straightening_adds_no_nest_ground(self):
        db = make_db(entities=[spawner(100, 30)])
        g, cells = route._search(db, (0, 0), (200, 0), ())
        self.assertFalse(any(g.nest[c] == 2 for c in cells))
        kept = route.smooth(g, cells)
        self.assertLess(len(kept), len(cells))
        line = [c for a, b in zip(kept, kept[1:]) for c in route._line(g, a, b)]
        self.assertFalse(any(g.nest[c] == 2 for c in line))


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
