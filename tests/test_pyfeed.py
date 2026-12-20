"""Offline tests of agent/pyfeed.py (the purple and yellow cells' feeds) and the pieces it added to cellfeed."""
import json
import unittest
import unittest.mock as m

from agent import cellfeed, pyfeed
from agent.layout import PLANS


class EvenSplit(unittest.TestCase):
    def test_a_full_side_sends_the_rest_to_the_other(self):
        # purple: the iron gate takes 325 of 875, the steel side the rest
        self.assertEqual(pyfeed.even_split(875, 325, 1250), (325, 550))

    def test_short_supply_is_halved(self):
        self.assertEqual(pyfeed.even_split(315, 570, 400), (157.5, 157.5))

    def test_never_more_than_comes_in(self):
        for rate, a, b in ((100, 30, 30), (900, 1000, 10), (0, 5, 5)):
            x, y = pyfeed.even_split(rate, a, b)
            self.assertLessEqual(x + y, rate + 1e-9)
            self.assertLessEqual(x, a)
            self.assertLessEqual(y, b)


class Splices(unittest.TestCase):
    def test_every_tap_fits_its_source_belt_as_saved(self):
        self.assertEqual(pyfeed.splice_problems(), [])

    def test_commands_name_plan_tile_dir_and_priority(self):
        cmds = pyfeed.splice_commands()
        self.assertEqual(len(cmds), sum(len(pyfeed._taps(f)) for f in pyfeed.SPLICES))
        for c in cmds:
            parts = c.split("#")[0].split()
            self.assertEqual(parts[:2], ["bin/expand", "splice"])
            self.assertIn(parts[5], ("north", "south", "east", "west"))

    def test_the_feed_starts_on_the_splitters_free_output(self):
        from agent.expand import splitter_tiles
        from agent.layout import STEP
        for feed in pyfeed.SPLICES:
            for s in pyfeed._taps(feed):
                left, right = splitter_tiles(s["tl"], s["dir"])
                dx, dy = STEP[s["dir"]]
                nxt = lambda t: (t[0] + dx, t[1] + dy)
                if s["priority"] is None:          # an even tap: either output, not the source's own belt
                    self.assertIn(tuple(s["start"]), (nxt(left), nxt(right)), feed)
                    continue
                free = right if s["priority"] == "left" else left
                self.assertEqual(tuple(s["start"]), nxt(free), feed)


class SavedFeeds(unittest.TestCase):
    def test_each_feed_names_gates_its_cell_has(self):
        for name in pyfeed.saved():
            x = json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))["x"]
            if x["cell"].startswith("oil-block-"):          # an oil block's coal or battery gate
                self.assertTrue(x["gate"] if "gate" in x else True, name)
                continue
            self.assertIn(x["cell"], (pyfeed.PURPLE, pyfeed.YELLOW), name)
            keys = set(cellfeed.gates(x["cell"]))
            for g in x["gates"]:
                self.assertIn(g, keys, name)


class GateItems(unittest.TestCase):
    def test_a_mixed_gate_counts_each_item(self):
        g = {"a": (0, 0, "iron-plate", 10.0), "m": (3, 0, "battery|steel-plate", 30.0)}
        raw = {"x": {"gates": {"m": {"items": {"battery": 20.0, "steel-plate": 10.0}}}}}
        with m.patch.object(cellfeed, "gates", lambda cell: g), \
                m.patch("pathlib.Path.read_text", lambda self, encoding=None: json.dumps(raw)):
            self.assertEqual(sorted(cellfeed.gate_items("c")),
                             [("a", "iron-plate", 10.0), ("m", "battery", 20.0), ("m", "steel-plate", 10.0)])


class Cliffs(unittest.TestCase):
    def test_the_margin_goes_one_tile_past_the_stored_box(self):
        class DB:
            def execute(self, *_):
                return [(568.98, -115.46, 572.52, -114.04)]      # the cliff that refused (570.5,-113.5)
        with m.patch("agent.world.connect", lambda: DB()):
            t = cellfeed.cliff_tiles((560, -120, 580, -100))
        self.assertIn((570, -114), t)
        self.assertIn((567, -117), t)
        self.assertNotIn((570, -112), t)


if __name__ == "__main__":
    unittest.main()
