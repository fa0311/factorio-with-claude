"""agent/robots.py stray: which ghosts belong to no plan, and the guards (no game)."""
import json
import tempfile
import unittest
from pathlib import Path

from agent import robots as r


class Stray(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.plans = d / "plans"
        self.plans.mkdir()
        (self.plans / "guard.json").write_text(json.dumps({"entities": [
            {"item": "gun-turret", "x": -430.0, "y": -329.0},
            {"item": "rail", "name": "straight-rail", "x": 10, "y": 10}]}))
        self.queue = d / "queue.json"
        self.queue.write_text(json.dumps(["guard"]))
        self.graph = d / "graph.json"
        self.graph.write_text(json.dumps({"plans": {"guard": {}, "later": {}}}))

    def tearDown(self):
        self.tmp.cleanup()

    def index(self):
        q, g = r.protected_plans(self.queue, self.graph)
        return r.plan_index(q, g, self.plans)

    def test_ghost_of_a_queued_plan_is_kept(self):
        ghosts = [["gun-turret", -430, -329, "gun-turret"], ["gun-turret", -431, -328, "gun-turret"],
                  ["gun-turret", -400, -329, "gun-turret"], ["straight-rail", 11, 10, "rail"]]
        stray, owned = r.split_stray(ghosts, self.index())
        self.assertEqual([g[1] for g in stray], [-400])
        self.assertEqual(len(owned), 3)

    def test_other_name_at_the_spot_is_stray(self):
        stray, _ = r.split_stray([["radar", -430, -329, "radar"]], self.index())
        self.assertEqual(len(stray), 1)

    def test_match_is_one_and_a_half_tiles(self):
        idx = {"gun-turret": [(0.0, 0.0)]}
        self.assertEqual(len(r.split_stray([["gun-turret", 1.5, -1.5, ""]], idx)[1]), 1)
        self.assertEqual(len(r.split_stray([["gun-turret", 1.6, 0, ""]], idx)[0]), 1)
        # across a bucket edge
        self.assertEqual(len(r.split_stray([["gun-turret", 3.9, 0, ""]], {"gun-turret": [(4.2, 0.0)]})[1]), 1)

    def test_empty_or_unreadable_queue_cancels_nothing(self):
        self.queue.write_text("[]")
        with self.assertRaises(SystemExit):
            r.protected_plans(self.queue, self.graph)
        self.queue.write_text("{bad")
        with self.assertRaises(SystemExit):
            r.protected_plans(self.queue, self.graph)

    def test_queued_plan_without_file_cancels_nothing(self):
        with self.assertRaises(SystemExit):
            r.plan_index(["guard", "gone"], [], self.plans)
        r.plan_index(["guard"], ["later"], self.plans)   # a graph-only plan without file is fine

    def test_dry_run_cancels_nothing_and_live_run_only_the_stray(self):
        calls = []

        def call(lua, arg):
            calls.append((lua, arg))
            if lua is r.STRAY_READ_LUA:
                return {"ports": 1, "ghosts": [["gun-turret", -430, -329, "gun-turret"], ["gun-turret", 5, 5, "gun-turret"]]}
            return str(len(arg))

        rep = r.stray(dry=True, call=call, sites=[(0, 0)], index=self.index())
        self.assertEqual((rep["stray"], rep["owned"], rep["cancelled"]), ({"gun-turret": 1}, 1, 0))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["names"], ["gun-turret"])
        rep = r.stray(dry=False, call=call, sites=[(0, 0)], index=self.index())
        self.assertEqual(rep["cancelled"], 1)
        self.assertEqual(calls[-1][1], [["gun-turret", 5, 5]])

    def test_tick_runs_once_an_hour(self):
        state, seen = {}, []
        orig, orig_unsafe = r.stray, r.unsafe_ghosts
        r.stray = lambda names, dry: seen.append(dry) or {"cancelled": 0, "stray": {}, "owned": 0}
        # without this the test cancelled ghosts in the running game over RCON (2026-12-21)
        r.unsafe_ghosts = lambda dry=True, **kw: {"read": 0, "unsafe": {}, "cancelled": 0}
        try:
            r.stray_tick(state, print, now=1000)
            r.stray_tick(state, print, now=1000 + r.STRAY_EVERY - 1)
            r.stray_tick(state, print, now=1000 + r.STRAY_EVERY)
        finally:
            r.stray, r.unsafe_ghosts = orig, orig_unsafe
        self.assertEqual(seen, [False, False])


if __name__ == "__main__":
    unittest.main()
