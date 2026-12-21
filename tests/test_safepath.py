import math
import random
import unittest

from agent import safepath as S


def legs_clear(a, b, ws, nests):
    pts = [a] + list(ws) + [b]
    for p, q in zip(pts, pts[1:]):
        for n in nests:
            if math.dist(a, n[:2]) < n[2] or math.dist(b, n[:2]) < n[2]:
                continue
            c, _ = S._closest(p, q, n[:2])
            if math.dist(c, n[:2]) < n[2] - 1e-6:
                return False
    return True


class Detour(unittest.TestCase):
    def test_clear_leg_is_left_alone(self):
        self.assertEqual(S.detour((0, 0), (100, 0), [(50, 100, 64)]), [])

    def test_leg_through_a_nest_goes_round(self):
        nests = [(50, 0, 30)]
        ws = S.detour((0, 0), (100, 0), nests)
        self.assertTrue(ws)
        self.assertTrue(legs_clear((0, 0), (100, 0), ws, nests))

    def test_end_inside_is_not_walked_round(self):
        self.assertEqual(S.detour((0, 0), (50, 5), [(50, 0, 30)]), [])

    def test_overlapping_nests_merge(self):
        merged = S.merge([(0, 0, 64), (20, 0, 64)])
        self.assertEqual(len(merged), 1)
        x, y, r = merged[0]
        self.assertTrue(r >= 64 + 10 - 1e-6)
        self.assertTrue(math.dist((x, y), (0, 0)) + 64 <= r + 1e-6)

    def test_a_nest_inside_another_keeps_the_larger_circle(self):
        self.assertEqual(S.merge([(0, 0, 100), (30, 0, 40)]), [(0, 0, 100)])
        self.assertEqual(S.merge([(30, 0, 40), (0, 0, 100)]), [(0, 0, 100)])

    def test_merged_circles_stay_under_the_limit(self):
        ring = [(math.cos(k / 20 * 2 * math.pi) * 400, math.sin(k / 20 * 2 * math.pi) * 400, 80) for k in range(20)]
        merged = S.merge(ring)
        self.assertTrue(all(n[2] <= S.MERGE_MAX for n in merged))
        self.assertIsNone(S.near((0, 0), merged))                 # the base in the middle is in no circle
        for x, y, r in ring:                                      # and every nest is still in one
            self.assertTrue(any(math.dist((x, y), n[:2]) + r <= n[2] + 1e-6 for n in merged))

    def test_random_legs_stay_out(self):
        rnd = random.Random(7)
        for _ in range(300):
            nests = S.merge([(rnd.uniform(-200, 200), rnd.uniform(-200, 200), rnd.choice([40, 64])) for _ in range(3)])
            a = (rnd.uniform(-400, 400), rnd.uniform(-400, 400))
            b = (rnd.uniform(-400, 400), rnd.uniform(-400, 400))
            ws = S.detour(a, b, nests)
            self.assertTrue(legs_clear(a, b, ws, nests), (a, b, nests, ws))

    def test_walks_inserts_waypoints_before_the_walk(self):
        cmds = [{"type": "take", "x": 0, "y": 0}, {"type": "walk", "x": 100, "y": 0, "radius": 1},
                {"type": "feed", "x": 100, "y": 0}]
        out = S.walks(cmds, (0, 0), [(50, 0, 30)])
        self.assertEqual(out[0]["type"], "take")
        vias = [c for c in out if c.get("via")]
        self.assertTrue(vias)
        self.assertEqual(out[-2]["x"], 100)
        self.assertEqual(out[-1]["type"], "feed")
        self.assertEqual(S.walks(out, (0, 0), [(50, 0, 30)]), out)   # twice is once


if __name__ == "__main__":
    unittest.main()
