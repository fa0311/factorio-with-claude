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
        from agent.expand import splice, splitter_tiles
        from agent.layout import STEP
        for feed in pyfeed.SPLICES:
            for s in pyfeed._taps(feed):
                left, right = splitter_tiles(s["tl"], s["dir"])
                dx, dy = STEP[s["dir"]]
                nxt = lambda t: (t[0] + dx, t[1] + dy)
                self.assertIn(tuple(s["start"]), (nxt(left), nxt(right)), feed)
                # an even tap: the output the source's own belt does not go on from
                ents = json.loads((PLANS / f"{s['plan']}.json").read_text(encoding="utf-8"))["entities"]
                ents, _ = splice(ents, s["tl"], s["dir"], s.get("priority"))
                self.assertIn(tuple(s["start"]), pyfeed.feed_starts(ents, s), feed)

    def test_each_saved_feed_starts_where_its_tap_leads(self):
        for feed in pyfeed.SPLICES:
            q = PLANS / f"{feed}.json"
            if feed not in pyfeed.FEEDS or not q.exists():
                continue
            x = json.loads(q.read_text(encoding="utf-8"))["x"]
            starts = ([x["start"]] if x.get("start") else []) + [t["start"] for t in x.get("splice") or ()]
            self.assertTrue(starts, feed)
            for st in starts:
                self.assertIn(tuple(st), {tuple(t["start"]) for t in pyfeed._taps(feed)}, feed)

    def test_nothing_is_left_to_splice_after_save(self):
        self.assertEqual([(f, t["tl"]) for f, t in pyfeed.pending_splices()], [])

    def test_resolving_a_spliced_plan_finds_the_standing_splitter(self):
        # the coal taps were found from `near` and saved: resolving again must not add a second one
        cases = [({"plan": "coal-nw-export", "near": (-60, -164)}, "v2-feed-p-coal-1"),
                 ({"plan": "coal-nw-export", "near": (-150, -224)}, "v2-feed-y-coal-1")]
        with m.patch.dict(pyfeed._RESOLVED, clear=True):
            for t, feed in cases:
                r = pyfeed._resolve(t, feed)
                self.assertEqual((tuple(r["tl"]), r["dir"], tuple(r["start"])),
                                 (tuple(pyfeed.SPLICES[feed]["tl"]), pyfeed.SPLICES[feed]["dir"],
                                  tuple(pyfeed.SPLICES[feed]["start"])), feed)

    def test_no_feed_lies_on_a_tap_splitter_in_another_plan(self):
        from agent.expand import _cells, splitter_tiles
        taps = {c: (f, t["plan"]) for f in pyfeed.SPLICES for t in pyfeed._taps(f)
                for c in splitter_tiles(tuple(t["tl"]), t["dir"])}
        for name in pyfeed.saved():
            for e in json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))["entities"]:
                for c in _cells(e):
                    if c in taps and taps[c][1] != name:
                        self.fail(f"{name}: {e['item']} on {c}, the tap splitter for {taps[c][0]} in {taps[c][1]}")

    def test_an_even_tap_on_a_running_belt_has_one_free_output(self):
        ents = [{"item": "transport-belt", "x": -62.5, "y": -156.5, "dir": "east"},
                {"item": "splitter", "x": -61.5, "y": -157.0, "dir": "east"},
                {"item": "transport-belt", "x": -60.5, "y": -156.5, "dir": "east"}]
        self.assertEqual(pyfeed.free_output(ents, (-62, -158), "east"), ((-62, -158), (-61, -158)))


class PreferFeed(unittest.TestCase):
    def test_a_preferred_tap_gives_its_free_output_priority_and_starts_after_it(self):
        from agent.expand import splitter_tiles
        from agent.layout import STEP
        # a south-running belt on x = 268; the free output is the east one (x = 269)
        t = {"plan": "p", "near": (268, 40), "prefer": "feed"}
        left, right = splitter_tiles((268, 39), "south")
        free = (269, 39)
        prio = pyfeed._prefer(t, (268, 39), "south", free)
        self.assertEqual(free, left if prio == "left" else right)
        self.assertIsNone(pyfeed._prefer({"plan": "p"}, (268, 39), "south", free))
        s = {"tl": (268, 39), "dir": "south", "priority": prio, "prefer": "feed"}
        dx, dy = STEP["south"]
        self.assertEqual(pyfeed.feed_starts([], s), {(free[0] + dx, free[1] + dy)})
        # without `prefer` the feed starts after the output priority does not favour
        self.assertEqual(pyfeed.feed_starts([], {**s, "prefer": None}), {(268, 40)})


class PurpleRate(unittest.TestCase):
    def test_bound_by_plates_then_by_the_steel_line(self):
        # 52.5 plates a pack (10.8 into the iron gate, 41.7 into steel)
        self.assertAlmostEqual(pyfeed.purple_rate(900), 900 / 52.5, delta=0.1)
        # the steel side's yellow belt (900 iron = 180 steel) caps it near 21.6/min
        self.assertAlmostEqual(pyfeed.purple_rate(5000), 900 / (541.7 * 5 / 65), delta=0.1)
        self.assertLessEqual(pyfeed.purple_rate(10 ** 6, steel_line=10 ** 6), 65)


class SavedFeeds(unittest.TestCase):
    def test_each_feed_names_gates_its_cell_has(self):
        for name in pyfeed.saved():
            x = json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))["x"]
            if x["cell"].startswith("oil-block-"):          # an oil block's coal or battery gate
                self.assertTrue(x["gate"] if "gate" in x else True, name)
                continue
            if x["cell"] == "home-bus":                     # ends on the bus lane's head, no gate
                self.assertEqual(x["gates"], [], name)
                continue
            self.assertIn(x["cell"], (pyfeed.PURPLE, pyfeed.YELLOW), name)
            keys = set(cellfeed.gates(x["cell"]))
            for g in x["gates"]:
                self.assertIn(g, keys, name)


class BusCopper(unittest.TestCase):
    NAME = "v2-feed-bus-copper-1"

    def test_rate_is_what_the_cell_and_the_mall_leave_of_a_yellow_belt(self):
        self.assertEqual(pyfeed.bus_copper_rate(), 849)                  # the cell's side backed up: 900 - the mall's 51
        self.assertEqual(pyfeed.bus_copper_rate(other=900), 399)         # the cell takes its half
        self.assertEqual(pyfeed.bus_copper_rate(other=200), 649)
        self.assertEqual(pyfeed.bus_copper_rate(source=300, other=900), 99)
        self.assertLessEqual(pyfeed.bus_copper_rate(source=5000, mall=0), pyfeed.BUS_COPPER_RATE)

    def test_the_tail_goes_under_the_coal_column_and_enters_the_head_from_the_south(self):
        hx, hy = pyfeed.BUS_COPPER_HEAD
        tail = pyfeed.bus_copper_tail()
        tiles = [(x, y) for _, x, y, _, _ in tail]
        self.assertEqual(len(set(tiles)), len(tiles))
        self.assertNotIn((hx + 1, hy + 1), tiles)                         # the coal column's tile: passed under
        self.assertNotIn((hx, hy + 2), tiles)                             # the pole south of the entry
        self.assertFalse([t for t in tiles if t[1] == hy], "nothing on the plate belt's own row")
        ugs = [(x, y, d, ug) for it, x, y, d, ug in tail if it == pyfeed.UG]
        self.assertEqual([u[3] for u in ugs], ["input", "output"])
        self.assertLessEqual(ugs[0][0] - ugs[1][0], 5)                    # a yellow underground's reach
        self.assertEqual(tail[-1][1:4], (hx, hy + 1, "north"))            # the head's only input: a curve
        # each surface piece after the underground's exit leads onto the next
        step = pyfeed.cf.STEPS
        for (_, x, y, d, _), (_, nx, ny, _, _) in zip(tail[1:], tail[2:]):
            self.assertEqual((x + step[d][0], y + step[d][1]), (nx, ny))

    def test_the_saved_plan_runs_from_its_tap_to_the_head_on_yellow_belts(self):
        q = PLANS / f"{self.NAME}.json"
        if not q.exists():
            self.skipTest("not generated")
        d = json.loads(q.read_text(encoding="utf-8"))
        x, ents = d["x"], d["entities"]
        hx, hy = pyfeed.BUS_COPPER_HEAD
        at = {(int(e["x"] // 1), int(e["y"] // 1)): e for e in ents}
        self.assertEqual(tuple(x["start"]), tuple(pyfeed.SPLICES[self.NAME]["start"]))
        self.assertIn(tuple(x["start"]), at)
        self.assertNotIn((hx, hy), at)                                    # copper-1's belt: not ours
        self.assertEqual(at[(hx, hy + 1)].get("dir"), "north")
        self.assertEqual({e["item"] for e in ents}, {"transport-belt", "underground-belt"})
        self.assertEqual(x["gives"], {"copper-plate": pyfeed.bus_copper_rate(other=900)})
        self.assertEqual(sum(1 for e in ents if e.get("ug") == "input"), sum(1 for e in ents if e.get("ug") == "output"))
        # the home furnaces' plate belt (copper-1, lengthened by mine-copper-2) still starts at the
        # head and runs west to the lane: nothing behind the head but this feed
        belt = {(int(e["x"] // 1), int(e["y"] // 1)): e for n in ("copper-1", "mine-copper-2")
                for e in json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"]
                if e["item"].endswith("transport-belt")}
        for bx in range(12, hx + 1):
            self.assertEqual(belt[(bx, hy)].get("dir"), "west", bx)
        self.assertEqual(belt[(11, hy)].get("dir"), "north")
        self.assertNotEqual(belt.get((hx + 1, hy), {}).get("dir"), "west")

    def test_the_tap_is_in_mall_feeds_trunk(self):
        self.assertIn(((160, -24), "west", None), pyfeed.taps_into("mall-feed"))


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
