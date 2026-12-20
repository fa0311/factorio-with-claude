"""Offline tests of the crude tie's segment arithmetic (agent/oil_fields.py pipe_segments,
tie_facts). No game, no runtime/, no plans/."""
import unittest

from agent import oil_fields as of


def pipe(x, y):
    return {"item": "pipe", "x": x + 0.5, "y": y + 0.5, "fluid": "crude-oil"}


def ptg(x, y, d):
    return {"item": "pipe-to-ground", "x": x + 0.5, "y": y + 0.5, "fluid": "crude-oil", "dir": d}


def pump_south(x, y):
    """Tiles (x, y) and (x, y + 1); takes from (x, y - 1), gives to (x, y + 2)."""
    return {"item": "pump", "x": x + 0.5, "y": y + 1.0, "dir": "south", "fluid": "crude-oil"}


def layout(tie=()):
    """A field's pipe (x 0, y 0..3), 7 tiles west of a trunk (x 7) that runs south through a pump
    at y 4..5; the tie joins them on row 2."""
    field = [pipe(0, y) for y in range(4)]
    trunk = [pipe(7, y) for y in range(4)] + [pump_south(7, 4)] + [pipe(7, y) for y in range(6, 9)]
    return field + trunk + list(tie)


class Segments(unittest.TestCase):
    def test_pump_ends_a_segment_on_each_side(self):
        seg, boxes, pumps = of.pipe_segments(layout())
        self.assertNotEqual(seg[(7, 3)], seg[(7, 6)])
        self.assertNotEqual(seg[(0, 2)], seg[(7, 2)])
        self.assertEqual((pumps[0]["in"], pumps[0]["out"]), (seg[(7, 3)], seg[(7, 6)]))
        self.assertEqual(boxes[seg[(7, 6)]], (7, 6, 7, 8))

    def test_pipe_to_ground_joins_on_its_open_side_and_underground_only(self):
        tie = [ptg(1, 2, "west"), ptg(6, 2, "east")]
        seg, _, _ = of.pipe_segments(layout(tie) + [pipe(1, 1), pipe(3, 2)])
        self.assertEqual(seg[(0, 2)], seg[(7, 2)])
        self.assertEqual(seg[(1, 1)], seg[(0, 1)])            # joined through the field's pipe ...
        self.assertNotEqual(seg[(3, 2)], seg[(0, 2)])         # ... a pipe above the dive is not
        # a pair facing the same way is no pair
        seg, _, _ = of.pipe_segments(layout([ptg(1, 2, "west"), ptg(6, 2, "west")]))
        self.assertNotEqual(seg[(0, 2)], seg[(7, 2)])
        # nor one farther apart than the reach
        far = [pipe(0, 0), ptg(1, 0, "west"), ptg(13, 0, "east"), pipe(14, 0)]
        seg, _, _ = of.pipe_segments(far)
        self.assertNotEqual(seg[(0, 0)], seg[(14, 0)])

    def test_pump_side_does_not_take_a_pipe(self):
        # a pipe beside the pump's body is not on its input or output
        _, _, pumps = of.pipe_segments([pump_south(0, 0), pipe(1, 0), pipe(-1, 1)])
        self.assertEqual((pumps[0]["in"], pumps[0]["out"]), (None, None))


class Tie(unittest.TestCase):
    def test_tie_upstream_of_the_pump(self):
        f = of.tie_facts(layout([pipe(x, 2) for x in range(1, 7)]), (0, 2), (7, 2), toward=(7, 50))
        self.assertEqual(f["problems"], [])
        self.assertTrue(f["joined"])
        self.assertEqual(f["span"], (8, 4))
        self.assertEqual([q["dir"] for q in f["drains"]], ["south"])
        self.assertEqual(f["feeds"], [])

    def test_no_tie_no_join(self):
        f = of.tie_facts(layout(), (0, 2), (7, 2))
        self.assertFalse(f["joined"])
        self.assertTrue(f["problems"])

    def test_wrong_side_of_the_pump(self):
        # the block lies north: the only pump of the segment pushes away from it
        f = of.tie_facts(layout([pipe(x, 2) for x in range(1, 7)]), (0, 2), (7, 2), toward=(7, -50))
        self.assertTrue(any("wrong side" in q for q in f["problems"]))

    def test_extent(self):
        long = [pipe(x, 0) for x in range(of.EXTENT + 1)]
        f = of.tie_facts(long, (0, 0), (of.EXTENT, 0))
        self.assertTrue(any("extent" in q for q in f["problems"]))
        f = of.tie_facts(long[:-1], (0, 0), (of.EXTENT - 1, 0))
        self.assertEqual(f["problems"], [])

    def test_the_west_tie_is_configured(self):
        t = of.TIES["oil-tie-west-1"]
        self.assertEqual((t["a"], t["b"], t["to"]), ("oil-west", "oil-f-m166-m1380", "oil-block-1"))


if __name__ == "__main__":
    unittest.main()
