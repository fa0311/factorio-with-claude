"""Offline tests for the pure parts of agent/perimeter.py (no game, no world.db)."""
import json
import unittest

from agent import perimeter as P


class Morphology(unittest.TestCase):
    def test_fill_closes_holes(self):
        ring = {(x, y) for x in range(5) for y in range(5)} - {(2, 2)}
        self.assertIn((2, 2), P.fill(ring))
        self.assertEqual(len(P.fill(ring)), 25)

    def test_opening_removes_thin_links(self):
        block = {(x, y) for x in range(6) for y in range(6)}
        link = {(x, 2) for x in range(6, 20)}
        bulk = P.dilate(P.erode(block | link, P.OPEN), P.OPEN) & (block | link)
        self.assertEqual(bulk, block)

    def test_components_largest_first(self):
        a = {(x, y) for x in range(4) for y in range(4)}
        b = {(20, 20)}
        self.assertEqual([len(g) for g in P.components(a | b)], [16, 1])


class Cover(unittest.TestCase):
    def line(self, need=2):
        return [{"x": float(x), "y": 0.0, "need": need} for x in range(0, 200, 4)]

    def test_every_point_gets_its_need(self):
        pts = self.line()
        cands = {(float(x), 2.0): None for x in range(0, 200, 2)}
        chosen, short = P.choose(pts, [], cands)
        self.assertEqual(short, [])
        self.assertTrue(all(n >= 2 for n in P.cover(pts, chosen, P.DESIGN)))
        self.assertLess(len(chosen), 30)   # about one post per 12-16 tiles, not one per point

    def test_standing_turrets_count(self):
        pts = self.line()
        cands = {(float(x), 2.0): None for x in range(0, 200, 2)}
        alone, _ = P.choose(pts, [], dict(cands))
        have = [(float(x), -2.0) for x in range(0, 200, 10)]
        helped, _ = P.choose(pts, have, dict(cands))
        self.assertLess(len(helped), len(alone))

    def test_hot_points_get_more(self):
        cands = {(float(x), 2.0): None for x in range(0, 200, 2)}
        two, _ = P.choose(self.line(2), [], dict(cands))
        three, _ = P.choose(self.line(3), [], dict(cands))
        self.assertGreater(len(three), len(two))

    def test_no_ground_reports_short(self):
        pts = self.line()
        chosen, short = P.choose(pts, [], {})
        self.assertEqual(chosen, [])
        self.assertEqual(len(short), len(pts))


class Text(unittest.TestCase):
    def test_plan_text_round_trip(self):
        ents = [{"item": "gun-turret", "x": 1.0, "y": 2.0, "put": {"firearm-magazine": 20}}]
        plan = json.loads(P.plan_text("defense-ring-n", "d", {"ring": {"sector": "n"}}, ents))
        self.assertEqual(plan["entities"], ents)
        self.assertEqual(plan["ring"], {"sector": "n"})

    def test_sector_of(self):
        self.assertEqual(P.sector_of((0, 0), (10, 0)), "e")
        self.assertEqual(P.sector_of((0, 0), (0, -10)), "n")   # y grows southwards
        self.assertEqual(P.sector_of((0, 0), (-10, 10)), "sw")


if __name__ == "__main__":
    unittest.main()
