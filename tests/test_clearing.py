"""Offline tests for the land-clearing supervisor (agent/clearing.py). No game, no RCON, no
files outside a temporary directory."""
import json
import math
import tempfile
import unittest
from pathlib import Path

from agent import clearing as C

INFO = {"reach": 10, "slots": 80, "yields": {"tree-01": {"wood": 4}, "big-rock": {"stone": 20},
                                             "huge-rock": {"stone": 50, "coal": 50}},
        "stack": {"wood": 100, "stone": 50, "coal": 50}}


def tree(x, y, name="tree-01", kind="tree"):
    return {"name": name, "type": kind, "x": x, "y": y, "box": (x - 0.4, y - 0.4, x + 0.4, y + 0.4)}


def hand_in_ok(pos, items):
    return [{"type": "walk", "x": 0, "y": 0, "radius": 2.5}, {"type": "store", "x": 0, "y": 1, "skip": True}], {}


class Governor(unittest.TestCase):
    def test_grows_by_headroom_share(self):
        self.assertEqual(C.governor(60, 10, 10, 100, ups_min=57), 20)     # full headroom: doubles
        self.assertEqual(C.governor(57.6, 10, 10, 100, ups_min=57), 12)   # a fifth of the headroom
        self.assertEqual(C.governor(57.6, 0, 0, 100, ups_min=57), 1)      # starts with one

    def test_never_above_the_work(self):
        self.assertEqual(C.governor(60, 10, 10, 12, ups_min=57), 12)
        self.assertEqual(C.governor(60, 0, 0, 0, ups_min=57), 0)

    def test_shrinks_by_deficit_share(self):
        self.assertEqual(C.governor(55, 30, 30, 100, ups_min=57), 10)     # 2/3 of the scale short
        self.assertEqual(C.governor(56.9, 30, 30, 100, ups_min=57), 29)   # at least one goes
        self.assertEqual(C.governor(40, 30, 30, 100, ups_min=57), 0)

    def test_builders_first(self):
        self.assertEqual(C.governor(59, 10, 10, 100, throttled=True, ups_min=57), 10)

    def test_no_measurement_holds(self):
        self.assertEqual(C.governor(None, 4, 6, 100, ups_min=57), 6)


class Ground(unittest.TestCase):
    def setUp(self):
        self.plans = {"a": [{"item": "stone-furnace", "x": 100.0, "y": 0.0}]}
        self.boxes = {"stone-furnace": [-0.9, -0.9, 0.9, 0.9]}
        self.depots = [{"chest": [60.5, 0.5], "stand": [60.5, 1.5]}]   # nearer the plan than home

    def test_bands(self):
        obs = [tree(100, 0.5), tree(102.5, 0), tree(110, 0), tree(80, 1), tree(80, 9),
               tree(104, 4, "big-rock", "simple-entity")]
        got = C.work([(0, "a")], self.plans, obs, self.boxes, self.depots, None, (2.0, 6.0))
        bands = {(t["x"], t["y"]): t["band"] for t in got.values()}
        self.assertEqual(bands[(100, 0.5)], 0)        # on the furnace
        self.assertEqual(bands[(102.5, 0)], 1)        # within the walkway
        self.assertEqual(bands[(104, 4)], 1)          # a rock within the rock distance
        self.assertNotIn((110, 0), bands)             # out of the way
        self.assertEqual(bands[(80, 1)], 2)           # on the corridor from the depot
        self.assertNotIn((80, 9), bands)

    def test_nests_are_avoided(self):
        danger = C.Danger([(200, 0)], 116.0)
        obs = [tree(100, 0.5), tree(70, 1)]
        got = C.work([(0, "a")], self.plans, obs, self.boxes, self.depots, danger, (2.0, 6.0))
        self.assertEqual([(t["x"], t["y"]) for t in got.values()], [(70, 1)])

    def test_way_past_a_nest(self):
        danger = C.Danger([(100, 0)], 116.0)
        self.assertTrue(danger.crosses((-300, 0), (300, 0)))
        self.assertFalse(danger.crosses((-300, 200), (300, 200)))

    def test_nest_radius_from_explore(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "explore.json"
            p.write_text(json.dumps({"nest_r": 140.0}))
            self.assertEqual(C.nest_radius(p), 140.0)
            p.write_text(json.dumps({"nest_r": 10.0}))     # never below the explore agent's minimum
            from agent import explore
            self.assertEqual(C.nest_radius(p), explore.NEST_R_MIN)

    def test_lower_rank_wins(self):
        plans = dict(self.plans, b=[{"item": "stone-furnace", "x": 101.0, "y": 0.0}])
        got = C.work([(0, "a"), (1, "b")], plans, [tree(100.5, 0)], self.boxes, self.depots, None, (2.0, 6.0))
        self.assertEqual(next(iter(got.values()))["rank"], 0)

    def test_ranked(self):
        plans = {"q1": [{"item": "x", "x": 1, "y": 1}], "q2": [{"item": "x", "x": 2, "y": 2}],
                 "free": [{"item": "x", "x": 3, "y": 3}], "old": [{"item": "x", "x": 4, "y": 4}]}
        ours = {(2, 2), (8, 8)}           # q1 and old stand
        order = [n for _, n in C.ranked(["q1", "q2"], plans, ours)]
        self.assertEqual(order, ["q2", "free", "q1"])   # unbuilt queued, unbuilt unqueued, built queued

    def test_chunks_most_urgent_first(self):
        ts = {"a": dict(tree(5, 5), rank=3, band=0), "b": dict(tree(40, 5), rank=1, band=2),
              "c": dict(tree(70, 5), rank=1, band=0)}
        got = C.chunks(ts)
        self.assertEqual([c for _, c, _ in got], [(2, 0), (1, 0), (0, 0)])
        self.assertEqual([c for _, c, _ in C.chunks(ts, skip={(2, 0)})], [(1, 0), (0, 0)])

    def test_small_chunks_join_their_neighbours(self):
        ts = {}
        for i, (x, n) in enumerate(((5, 10), (40, 10), (70, 1), (100, 1), (300, 1))):
            for k in range(n):
                ts[f"{i}-{k}"] = dict(tree(x, 5 + k), rank=0, band=0)
        got = C.group(C.chunks(ts))
        self.assertEqual(sorted(len(t) for _, _, t in got), [1, 2, 10, 10])   # 70 and 100 go together
        self.assertEqual(sum(len(cs) for _, cs, _ in got), 5)


class Jobs(unittest.TestCase):
    def test_stops_within_reach(self):
        ts = [tree(x, y) for x in range(0, 30, 3) for y in range(0, 30, 3)]
        for x, y, members in C.stops(ts, (0, 0), 10):
            for t in members:
                # the worker ends within WALK_R of the stop: everything must be in reach from there
                self.assertLessEqual(math.dist((x, y), (t["x"], t["y"])) + C.WALK_R, 10)
        self.assertEqual(sum(len(m) for _, _, m in C.stops(ts, (0, 0), 10)), len(ts))

    def test_job_ends_with_hand_in_and_leave(self):
        ts = [tree(x, 0) for x in range(10)]
        cmds, inside = C.job(ts, (0, 0), INFO, hand_in_ok)
        self.assertEqual(len(inside), 10)
        self.assertEqual(cmds[-1], {"type": "leave"})
        self.assertEqual(sum(1 for c in cmds if c["type"] == "fell"), 10)
        self.assertEqual(sum(1 for c in cmds if c["type"] == "store"), 1)
        self.assertTrue(any(c["type"] == "pickup" for c in cmds))

    def test_hands_in_before_the_inventory_overflows(self):
        ts = [tree(x * 20, 0, "huge-rock", "simple-entity") for x in range(60)]   # 2 stacks each
        loads = []

        def hand_in(pos, items):
            loads.append(dict(items))
            return hand_in_ok(pos, items)
        cmds, inside = C.job(ts, (0, 0), INFO, hand_in)
        self.assertEqual(len(inside), 60)
        self.assertGreater(len(loads), 1)
        for items in loads:
            self.assertLessEqual(C.stacks(items, INFO["stack"]), INFO["slots"])
        self.assertEqual(sum(1 for c in cmds if c["type"] == "leave"), 1)

    def test_no_room_no_job(self):
        cmds, inside = C.job([tree(0, 0)], (0, 0), INFO, lambda p, i: ([], dict(i)))
        self.assertEqual((cmds, inside), ([], []))

    def test_settle(self):
        s = {"jobs": {"ことは": {"keys": ["a", "b"], "tiles": 300}}, "felled": {}, "tries": {},
             "felled_count": 0, "cleared_tiles": 0}
        self.assertEqual(C.settle(s, "ことは", {"a": False, "b": True}, 1.0), (1, 1))
        self.assertEqual((s["felled_count"], s["cleared_tiles"], s["tries"]), (1, 0, {"b": 1}))
        s["jobs"]["ことね"] = {"keys": ["b"], "tiles": 300}
        C.settle(s, "ことね", {"b": False}, 2.0)
        self.assertEqual((s["felled_count"], s["cleared_tiles"], s["tries"]), (2, 300, {}))

    def test_called_off_is_no_failure(self):
        s = {"jobs": {"ことは": {"keys": ["a"], "tiles": 9, "called_off": True}}, "felled": {}, "tries": {},
             "felled_count": 0, "cleared_tiles": 0}
        C.settle(s, "ことは", {"a": True}, 1.0)
        self.assertEqual(s["tries"], {})

    def test_rate(self):
        s = {"history": [[0, 0, 0], [300, 1500, 100], [600, 3000, 200]]}
        self.assertEqual(C.rate(s, now=600), (300.0, 20.0))


class Names(unittest.TestCase):
    def test_no_name_of_another_pool(self):
        taken = C.taken_names()
        self.assertIsNotNone(taken)
        pool = C.name_pool(taken)
        self.assertFalse(set(pool) & taken)
        self.assertGreaterEqual(len(pool), 60)        # dozens at once
        self.assertEqual(len(set(C.NAMES)), len(C.NAMES))
        for n in pool:
            self.assertTrue(all("ぁ" <= ch <= "ゟ" for ch in n), n)   # given names in hiragana


if __name__ == "__main__":
    unittest.main()
