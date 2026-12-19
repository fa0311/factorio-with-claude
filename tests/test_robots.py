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
