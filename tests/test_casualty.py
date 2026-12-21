"""agent/casualty.py: deaths from the log, where they lie for a plan, the breaker. No game, no files
outside a temporary directory."""
import json
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from unittest import mock

from agent import build, casualty as C, director
from .test_director import QueueTest


def stamp(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


class Reach(unittest.TestCase):
    def test_walkers_are_not_sent_within_a_worms_reach(self):
        from agent import robots
        grid = {}
        grid.setdefault((850 // robots.ENEMY_REACH, 830 // robots.ENEMY_REACH), []).append((850, 830))
        plan = {"entities": [{"item": "transport-belt", "x": 600.5, "y": 800.5}, {"item": "electric-mining-drill", "x": 838.5, "y": 829.5},
                             {"item": "transport-belt", "x": 601.5, "y": 800.5}]}
        jobs = [([0, 2], None, ["walk"]), ([1], None, ["walk"]), ([1], None, [])]      # the last is a robot's ghost
        keep, cut, at = C.out_of_reach(plan, jobs, grid)
        self.assertEqual((keep, cut, at), ([jobs[0], jobs[2]], 1, (838, 830)))
        self.assertEqual(C.out_of_reach(plan, jobs, {}), (jobs, 0, None))


class Parse(unittest.TestCase):
    def test_death_lines_with_their_age(self):
        now = time.mktime((2026, 12, 20, 15, 0, 0, 0, 0, -1))
        lines = [f"{stamp(now - 120)} sentinel: a worker died at -384,-404 (big-spitter)",
                 f"{stamp(now - 60)} sentinel: lost 1 boiler near -383,-402 to big-spitter; rebuilding from coal-nw-1",
                 f"{stamp(now)} sentinel: a worker died at 10,-20 (?)"]
        got = C.parse(lines, now)
        self.assertEqual(got, [(now - 120, -384, -404, "big-spitter"), (now, 10, -20, "?")])

    def test_midnight_wraps(self):
        now = time.mktime((2026, 12, 21, 0, 0, 30, 0, 0, -1))
        got = C.parse(["23:59:50 sentinel: a worker died at 1,2 (small-biter)"], now)
        self.assertEqual(got[0][0], now - 40)


class Where(unittest.TestCase):
    def setUp(self):
        C.cache.clear()
        # a plan 600 tiles north of a depot at (0, 0): the walk goes straight up the y axis
        self.s = C.shape([(0.0, -600.0), (10.0, -610.0)], [(0.0, 0.0)])

    def test_at_the_site(self):
        self.assertEqual(C.where((20, -620), self.s), "site")

    def test_on_the_way(self):
        self.assertEqual(C.where((15, -300), self.s), "walk")

    def test_round_the_depot_is_nobodys(self):
        self.assertIsNone(C.where((5, -30), self.s))

    def test_far_off_the_way(self):
        self.assertIsNone(C.where((200, -300), self.s))

    def test_the_lane_follows_the_detour_round_a_nest(self):
        s = C.shape([(0.0, -600.0)], [(0.0, 0.0)], nests=[(0.0, -300.0, 80)])
        self.assertGreater(len(s["lane"]), 2)
        side = max(abs(p[0]) for p in s["lane"])
        self.assertGreater(side, 80)
        self.assertEqual(C.where((s["lane"][1][0], s["lane"][1][1]), s), "walk")

    def test_attribute_counts_a_death_for_every_plan_there(self):
        other = C.shape([(30.0, -600.0)], [(0.0, 0.0)])
        hits = C.attribute([(1.0, 20, -605, "big-biter"), (2.0, 500, 500, "x")], {"a": self.s, "b": other})
        self.assertEqual(sorted(hits), ["a", "b"])
        self.assertEqual(hits["a"][0][4], "site")


class Breaker(unittest.TestCase):
    def deaths(self, now, n, kind="walk", start=0):
        return [(now - 100 + start + i, 0, -300, "medium-biter", kind) for i in range(n)]

    def test_trips_at_TRIP_deaths_and_bars_walkers(self):
        now = 10_000.0
        state = {"plans": {}}
        tripped, _ = C.update(state, {"power2-feed-north-1": self.deaths(now, C.TRIP - 1)}, now)
        self.assertEqual(tripped, [])
        tripped, _ = C.update(state, {"power2-feed-north-1": self.deaths(now, C.TRIP)}, now)
        self.assertEqual(tripped, ["power2-feed-north-1"])
        rec = state["plans"]["power2-feed-north-1"]
        self.assertEqual((rec["walk"], rec["site"], rec["until"]), (C.TRIP, 0, now + C.BAR))
        # not the live game's power-critical list: the test's plan is an ordinary one
        with unittest.mock.patch.object(C, "power_exempt", lambda name: False):
            why = C.barred("power2-feed-north-1", now + 60, state)
        self.assertIn("on the way", why)
        self.assertIsNone(C.barred("power2-feed-north-1", now + C.BAR + 1, state))

    def test_fighting_plans_pause_only_while_overrun(self):
        state = {"plans": {}}
        tripped, _ = C.update(state, {"bastion-nw2": self.deaths(1000.0, 10, "walk")}, 1000.0)
        self.assertEqual(tripped, [])                          # the walk there never bars a bastion
        tripped, _ = C.update(state, {"bastion-nw2": self.deaths(1000.0, C.FIGHT_TRIP, "site")}, 1000.0)
        self.assertEqual(tripped, ["bastion-nw2"])
        self.assertEqual(state["plans"]["bastion-nw2"]["until"], 1000.0 + C.FIGHT_BAR)

    def test_old_deaths_do_not_trip_again_and_the_bar_doubles(self):
        now = 10_000.0
        state = {"plans": {}}
        first = self.deaths(now, 5)
        C.update(state, {"p": first}, now)
        later = now + C.BAR + 1
        tripped, released = C.update(state, {"p": first}, later)
        self.assertEqual((tripped, released), ([], ["p"]))     # the same deaths: released, not tripped
        again = first + [(later + i, 0, -300, "big-biter", "site") for i in range(C.TRIP)]
        tripped, _ = C.update(state, {"p": again}, later + 10)
        self.assertEqual(tripped, ["p"])
        self.assertEqual(state["plans"]["p"]["until"] - (later + 10), 2 * C.BAR)
        self.assertEqual(state["plans"]["p"]["deaths"], C.TRIP)

    def test_bar_is_capped_and_forgotten(self):
        self.assertEqual(C.bar_seconds(1), C.BAR)
        self.assertEqual(C.bar_seconds(20), C.BAR_MAX)
        state = {"plans": {"p": {"trips": 3, "tripped": 0.0, "until": 0}}}
        C.update(state, {}, C.FORGET + 1)
        self.assertEqual(state["plans"], {})

    def test_deaths_outside_the_window_do_not_count(self):
        now = 100_000.0
        old = [(now - C.WINDOW - 10 - i, 0, -300, "x", "walk") for i in range(10)]
        self.assertEqual(C.update({"plans": {}}, {"p": old}, now)[0], [])


class Jobs(unittest.TestCase):
    def test_only_robot_ghosts_stay(self):
        walk = ([1, 2], object(), [{"type": "walk", "x": 0, "y": 0}])
        ghosts = ([3, 4, 5], None, [])
        self.assertEqual(C.no_walkers([walk, ghosts]), [ghosts])
        self.assertEqual(C.no_walkers([walk]), [])


class Files(unittest.TestCase):
    def test_shapes_and_state_round_trip(self):
        C.cache.clear()
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "far.json").write_text(json.dumps({"entities": [{"x": 0, "y": -600, "item": "boiler"}]}))
            (d / "empty.json").write_text(json.dumps({"entities": []}))
            got = C.shapes(C.every_plan(d), folder=d, depots=[(0.0, 0.0)], nests=[])
            self.assertEqual(sorted(got), ["far"])
            state = {"plans": {"far": {"trips": 1, "tripped": 1.0, "until": 9e9, "deaths": 3, "walk": 3,
                                       "site": 0, "by": {"big-biter": 3}, "at": [0, -300]}}}
            C.save(state, d / "casualty.json")
            self.assertEqual(C.load(d / "casualty.json"), state)
            self.assertIn("3 workers died", C.barred("far", 2.0, C.load(d / "casualty.json")))


class Configure(unittest.TestCase):
    def test_budget_casualty_sets_the_numbers(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(C, "TRIP", 3), mock.patch.object(C, "EXEMPT", ("bastion-",)):
            path = Path(d) / "plan-graph.json"
            path.write_text(json.dumps({"budget": {"casualty": {"trip": 5, "exempt": ["bastion-", "coal-nw-"], "nonsense": 1}}}))
            self.assertEqual(C.configure(path), {"TRIP": 5.0, "EXEMPT": ("bastion-", "coal-nw-")})
            self.assertEqual(C.TRIP, 5)
            self.assertEqual(C.configure(path), {})


class Foreman(QueueTest):
    """The director's foreman with a barred plan: no walkers go, robot ghosts still do."""

    def bar(self, name):
        C.save({"plans": {name: {"trips": 1, "tripped": time.time() - 10, "until": time.time() + 600, "deaths": 4,
                                 "walk": 3, "site": 1, "by": {"big-biter": 4}, "at": [0, -300]}}})
        C.cache["next"] = time.time() + 999   # tick does not read the (empty) log over it
        C.cache["state"] = C.load()

    def run_foreman(self, jobs_of):
        def prepare(path, workers, partial, **kw):
            return ({}, {}, jobs_of(path.stem), 0)
        with mock.patch.object(build, "prepare", prepare), \
                mock.patch.object(build, "start", mock.Mock(side_effect=lambda jobs: ["w%d" % i for i in range(len(jobs))])) as start:
            director.foreman({}, self.state)
        return start

    def test_a_barred_plan_sends_no_walkers(self):
        for n in ("north", "home"):
            self.box.plan_file(n, [{"item": "wooden-chest", "x": 0.5, "y": 0.5}])
        self.set_queue(["north", "home"])
        self.bar("north")
        walking = ([0, 1, 2] * 5, None, [{"type": "walk", "x": 0, "y": 0}])
        start = self.run_foreman(lambda name: [walking])
        self.assertEqual(start.call_count, 1)                       # home only
        self.assertEqual({o["plan"] for o in self.state["out"].values()}, {"home"})

    def test_robot_ghosts_of_a_barred_plan_still_go(self):
        self.box.plan_file("north", [{"item": "wooden-chest", "x": 0.5, "y": 0.5}])
        self.set_queue(["north"])
        self.bar("north")
        walking = ([0, 1, 2] * 5, None, [{"type": "walk", "x": 0, "y": 0}])
        ghosts = ([3, 4, 5] * 5, None, [])
        with mock.patch.object(director, "pipeline", lambda: "robots"), \
                mock.patch.object(director, "team_prepare", lambda path, *a, **k: ({}, {}, [walking, ghosts], 0)), \
                mock.patch.object(director, "team_start", mock.Mock(return_value=[])) as start:
            director.foreman({}, self.state)
        self.assertEqual(start.call_args[0][1], [ghosts])


if __name__ == "__main__":
    unittest.main()
