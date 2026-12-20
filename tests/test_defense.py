"""Offline tests for defence v2 (agent/defense.py site_plan) and its rule in perimeter.tick."""
import json
import math
import unittest
from types import SimpleNamespace
from unittest import mock

from agent import defense as D
from agent import perimeter as P
from tests.fakes import FakeWorld, Sandbox


def square_ring(x1, y1, x2, y2):
    """A perimeter design with ring 1 the cells x1..x2, y1..y2 (ring 0 a dummy far away)."""
    cells = {(x, y) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)}
    edge = sorted(c for c in cells if any(n not in cells for n in
                                          ((c[0] + 1, c[1]), (c[0] - 1, c[1]), (c[0], c[1] + 1), (c[0], c[1] - 1))))
    cx = sum(c[0] for c in cells) / len(cells) * P.CELL + P.CELL / 2
    cy = sum(c[1] for c in cells) / len(cells) * P.CELL + P.CELL / 2
    ring = {"cells": cells, "edge": edge, "centre": (cx, cy)}
    far = {"cells": {(500, 500)}, "edge": [(500, 500)], "centre": (2002, 2002)}
    pts = [{"x": P.centre(c)[0], "y": P.centre(c)[1], "need": 2, "ring": 1, "sector": "out", "hot": False} for c in edge]
    return ring, far, pts


class Site(unittest.TestCase):
    def design(self, world, standing=()):
        ring, far, pts = square_ring(0, 0, 15, 15)   # a 64 x 64 tile outpost
        site = SimpleNamespace(world=world, hot=[], nests=[{"x": 300, "y": 300}], files={})
        return {"outline": {"rings": [far, ring]}, "points": pts, "site": site, "standing": list(standing)}

    def world(self):
        return FakeWorld(solid={(30, 30): "iron-chest", (24, 40): "small-electric-pole"})

    def test_belt_fed_clusters_around_the_outline(self):
        w = self.world()
        with Sandbox(w) as box, mock.patch.object(D, "PLAN_DIR", box.plans):
            d = self.design(w)
            p, meta, notes = D.site_plan("defense-site-t", d, 1, ["t"], chests=[((30, 30), [(30, 29)])])
            self.assertEqual(p.problems, [])
            bill = p.bill()
            self.assertEqual(bill["assembling-machine-1"], 1)
            self.assertGreaterEqual(bill["gun-turret"], 4 * D.SITE_MIN_CLUSTERS)
            self.assertEqual(bill["gun-turret"] % 4, 0)
            # one inserter per turret, plus the two of the magazine assembler
            self.assertEqual(bill["inserter"], bill["gun-turret"] + 2)
            self.assertEqual(meta["kind"], "site")
            # every turret is placed with magazines and comes first in the build order
            first = [p.entities[i]["item"] for i in sorted(range(len(p.entities)), key=lambda i: p.order[i])]
            self.assertTrue(all(i == "gun-turret" for i in first[:bill["gun-turret"]]))
            # turret_ammo() follows the live piercing supply: either kind is right
            self.assertTrue(all(e.get("put", {}).get(D.AMMO) or e.get("put", {}).get("piercing-rounds-magazine")
                                for e in p.entities if e["item"] == "gun-turret"))
            # the stand tile of the chest stays free
            self.assertNotIn((30, 29), p.tiles)

    def test_every_outline_point_near_a_cluster(self):
        w = self.world()
        with Sandbox(w) as box, mock.patch.object(D, "PLAN_DIR", box.plans):
            d = self.design(w)
            p, _, _ = D.site_plan("defense-site-t", d, 1, ["t"], chests=[((30, 30), [])])
            turrets = [(e["x"], e["y"]) for e in p.entities if e["item"] == "gun-turret"]
            reached = sum(1 for q in d["points"] if any(math.dist(t, (q["x"], q["y"])) <= P.RANGE for t in turrets))
            self.assertGreater(reached / len(d["points"]), 0.9)

    def test_no_iron_no_plan(self):
        w = self.world()
        with Sandbox(w) as box, mock.patch.object(D, "PLAN_DIR", box.plans):
            p, _, _ = D.site_plan("defense-site-t", self.design(w), 1, ["t"], chests=[((900, 900), [])])
            self.assertTrue(any("no iron depot" in m for m in p.problems))

    def test_held_outline_gives_no_plan(self):
        w = self.world()
        with Sandbox(w) as box, mock.patch.object(D, "PLAN_DIR", box.plans):
            d = self.design(w)
            standing = [(q["x"], q["y"]) for q in d["points"]] * 2
            d["standing"] = standing
            p, _, _ = D.site_plan("defense-site-t", d, 1, ["t"], chests=[((30, 30), [])])
            self.assertTrue(any("not worth an ammo belt" in m for m in p.problems))

    def test_axis(self):
        self.assertEqual(D.axis((0.9, 0.1)), "east")
        self.assertEqual(D.axis((0.1, -0.9)), "north")


class Rule(unittest.TestCase):
    def test_failed_outpost_waits_an_hour(self):
        ring, far, pts = square_ring(0, 0, 5, 5)
        site = SimpleNamespace(files={}, queue=["t"], hot=[], nests=[])
        d = {"outline": {"rings": [far, ring]}, "points": pts, "site": site, "standing": []}
        made = []
        bad = SimpleNamespace(problems=["no iron"], entities=[])
        with mock.patch.object(D, "ring_sites", lambda d, k: ["t"]), \
                mock.patch.object(D, "iron_chests", lambda: []), \
                mock.patch.object(D, "site_plan", lambda *a, **k: (made.append(1), (bad, {}, []))[1]), \
                mock.patch.object(D, "save", lambda *a: self.fail("saved a plan that could not be laid out")):
            state, notes = {}, []
            P.cover_sites(d, notes, state)
            P.cover_sites(d, notes, state)
        self.assertEqual(len(made), 1)
        self.assertIn("t", state["site_failed"])


if __name__ == "__main__":
    unittest.main()
