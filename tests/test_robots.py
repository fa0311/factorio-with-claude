"""agent/robots.py: pure arithmetic only (no game, no runtime/, config/ or plans/ files)."""
import unittest
from collections import Counter

from agent import robots as r


class Stock:
    def __init__(self, chests):
        self.chests = [Counter(c) for c in chests]
        self.order = list(range(len(chests)))


class Networks(unittest.TestCase):
    def test_groups_join_within_link(self):
        a, b, c = (0, 0), (r.LINK, r.LINK), (3 * r.LINK, 0)
        groups = r.groups_of([a, b, c])
        self.assertEqual(sorted(len(g) for g in groups), [1, 2])
        self.assertIn([c], groups)

    def test_chain_is_one_group(self):
        chain = [(k * r.STEP, 0) for k in range(6)]
        self.assertEqual(len(r.groups_of(chain)), 1)
        self.assertTrue(r._connected(chain))
        self.assertLessEqual(r.STEP, r.LINK)

    def test_covered_uses_reach(self):
        self.assertTrue(r.covered(r.REACH, -r.REACH, [(0, 0)]))
        self.assertFalse(r.covered(r.REACH + 1, 0, [(0, 0)]))


class DepotStock(unittest.TestCase):
    def test_cut_like_build_prepare(self):
        s = Stock([{"iron-plate": 100}, {"iron-plate": 50}])
        r._cut_stock(s, taken={(0, "iron-plate"): 30}, floor={"iron-plate": 60}, budget=None)
        # taken comes off chest 0; the floor stays in the farthest chests first
        self.assertEqual(s.chests[0]["iron-plate"], 60)
        self.assertEqual(s.chests[1]["iron-plate"], 0)
        r._cut_stock(s, budget={"iron-plate": 20})
        self.assertEqual(sum(c["iron-plate"] for c in s.chests), 20)


class Ghosts(unittest.TestCase):
    def test_payload_turns_inserters_and_keeps_settings(self):
        plan = {"entities": [{"item": "inserter", "x": 0.5, "y": 0.5, "drop": "south"},
                             {"item": "assembling-machine-2", "x": 3.5, "y": 3.5, "recipe": "pipe"},
                             {"item": "underground-belt", "x": 6.5, "y": 0.5, "dir": "east", "ug": "input"}]}
        got = r.ghost_payload(plan, [0, 1, 2])
        self.assertEqual(got[0]["dir"], r.DROP_DIR["south"])
        self.assertEqual(got[1]["recipe"], "pipe")
        self.assertEqual((got[2]["dir"], got[2]["ug"]), ("east", "input"))


if __name__ == "__main__":
    unittest.main()


class Deconstruct(unittest.TestCase):
    """robots.deconstruct: robots only where the network has free robots; nothing dropped."""

    def setUp(self):
        self._sites = r.roboport_sites
        r.roboport_sites = lambda: [(0, 0)]

    def tearDown(self):
        r.roboport_sites = self._sites

    def fake_game(self, free):
        """A game where every covered entity stands under one network with `free` robots."""
        calls = []

        def call(payload):
            calls.append(len(payload["items"]))
            budget = dict(payload["budget"])
            budget.setdefault("2", free * payload["per_robot"])
            out = {"researched": True, "ordered": [], "declined": [], "gone": []}
            for k, _ in enumerate(payload["items"], 1):
                if budget["2"] > 0:
                    budget["2"] -= 1
                    out["ordered"].append(k)
                else:
                    out["declined"].append(k)
            out["budget"] = budget
            return out
        return call, calls

    def doomed(self, n, x=5):
        return [{"name": "transport-belt", "x": x + k // 50 + 0.5, "y": k % 50 + 0.5} for k in range(n)]

    def test_no_free_robots_all_to_walkers(self):
        call, _ = self.fake_game(0)
        items = self.doomed(30)
        self.assertEqual(r.deconstruct(items, call=call), items)

    def test_budget_sized_to_robots_and_nothing_dropped(self):
        call, calls = self.fake_game(100)
        items = self.doomed(1061)                    # the 2026-12-20 case: past 500 were dropped
        walk = r.deconstruct(items, call=call)
        self.assertEqual(len(walk), 1061 - 100 * r.DECON_PER_ROBOT)
        self.assertEqual(sum(calls), 1061)            # every entity looked at, in batches
        self.assertTrue(all(c <= r.DECON_BATCH for c in calls))

    def test_outside_cover_and_failed_calls_go_to_walkers(self):
        items = self.doomed(3) + self.doomed(2, x=500)
        walk = r.deconstruct(items, call=lambda payload: None)
        self.assertEqual(sorted(map(str, walk)), sorted(map(str, items)))

    def test_split_puts_each_entity_in_one_list(self):
        batch = self.doomed(4)
        got = {"researched": True, "ordered": [1], "declined": [2], "gone": [3]}   # 4 unanswered
        robots_, walkers, gone = r.split_deconstruct([(batch, got)])
        self.assertEqual((robots_, gone), ([batch[0]], [batch[2]]))
        self.assertEqual(walkers, [batch[1], batch[3]])


class SplitByStock(unittest.TestCase):
    """robots.split_by_stock: robots only for what the network holds; the rest walks."""

    plan = {"entities": [{"item": "fast-transport-belt"}, {"item": "fast-transport-belt"},
                         {"item": "steel-furnace", "put": {"coal": 5}}, {"item": "medium-electric-pole"},
                         {"item": "inserter"}]}

    def test_stock_limits_robots_and_ghosts_without_items_walk(self):
        r = {"stock": {"fast-transport-belt": 1, "steel-furnace": 1, "coal": 2},
             "ghost": [0, 1], "place": [2, 3], "exists": [4], "adjust": []}
        robot, waiting, walk = r_split(self.plan, r)
        self.assertEqual(waiting, {0})            # one belt in the network: the first ghost keeps it
        self.assertEqual(robot, [])               # the furnace's coal is short, no poles in the network
        self.assertEqual(walk, [1, 2, 3])         # the second ghost, the furnace and the pole walk; 4 stands

    def test_everything_in_stock_goes_to_robots(self):
        r = {"stock": {"fast-transport-belt": 5, "steel-furnace": 1, "coal": 5, "medium-electric-pole": 1},
             "ghost": [], "place": [0, 1, 2, 3], "exists": [4], "adjust": [], "clearing": []}
        robot, waiting, walk = r_split(self.plan, r)
        self.assertEqual((robot, walk), ([0, 1, 2, 3], []))


def r_split(plan, rep):
    return r.split_by_stock(plan, rep)
