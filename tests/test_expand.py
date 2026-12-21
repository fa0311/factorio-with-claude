"""agent.expand units on a synthetic map (no game, no world.db, nothing written outside a temp dir)."""
import json
import unittest
from unittest import mock

from agent import expand
from agent.layout import Plan
from tests.fakes import FakeWorld, Sandbox


class FakeGame:
    """The rates expand.Game reads from the game, as plain numbers for the geometry tests."""
    mining_bonus = 0

    def belt(self, item="transport-belt"):
        return 900.0

    def drill(self, ore="iron-ore", bonus=None):
        return 30.0

    def furnace(self, tier, product="iron-plate"):
        return 18.75 if tier == "stone-furnace" else 37.5

    def ore_per(self, product="iron-plate"):
        return 1.0

    def coal(self, tier):
        return 0.0 if tier == "electric-furnace" else 1.35

    def inserter(self, item):
        return 144.0


def ore_world(x1, y1, x2, y2, name="iron-ore"):
    return FakeWorld(ore={(x, y): (name, 1000) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)})


PATCH = {"id": 1, "name": "iron-ore", "x1": 100, "y1": 100, "x2": 137, "y2": 135}


class Units(unittest.TestCase):
    def test_strips_fit_inside_the_patch(self):
        cols = expand.strips(PATCH, 17)
        self.assertEqual(len(cols), 2)
        self.assertGreaterEqual(cols[0] - 8, PATCH["x1"])
        self.assertLessEqual(cols[-1] + 8, PATCH["x2"])

    def test_mine_fills_both_lanes_and_leaves_north(self):
        with Sandbox(ore_world(100, 100, 137, 135)):
            p = Plan("x-mine-01")
            m = expand.mine(p, FakeGame(), PATCH, expand.strips(PATCH, 17)[0])
            self.assertEqual(p.problems, [])
            self.assertEqual((m["west"], m["east"]), (16, 16))
            self.assertEqual(m["ore_per_min"], 900)          # 15 drills a lane is all a belt lane takes
            cx = m["out"][0]
            belts = {(e["x"] - .5, e["y"] - .5): e["dir"] for e in p.entities if e["item"] == "transport-belt"}
            self.assertEqual(belts[(cx, PATCH["y1"] - 2)], "north")
            for by in m["rows"]:                              # each band side-loads the collector
                self.assertEqual(belts[(cx - 1, by)], "east")
                self.assertEqual(belts[(cx + 1, by)], "west")
            self.assertEqual(m["out"], [cx, PATCH["y1"] - 3])

    def test_two_strips_do_not_collide(self):
        with Sandbox(ore_world(100, 100, 137, 135)):
            p = Plan("x-mine-01")
            for cx in expand.strips(PATCH, 17):
                expand.mine(p, FakeGame(), PATCH, cx)
            self.assertEqual(p.problems, [])

    def test_smelt_every_tier_fits_the_same_inserters(self):
        for entry in ("west", "east"):
            for rows in (1, 2):
                base = None
                for tier in expand.TIERS:
                    with Sandbox():
                        p = Plan("x-smelt-01")
                        s = expand.smelt(p, FakeGame(), 0, 0, 6, rows, tier, entry)
                        self.assertEqual(p.problems, [], (entry, rows, tier))
                        self.assertEqual(s["furnaces"], 6 * rows)
                        rest = sorted((e["item"], e["x"], e["y"], e.get("dir"), e.get("drop")) for e in p.entities
                                      if "furnace" not in e["item"])
                        base = base or rest
                        self.assertEqual(rest, base)           # only the furnaces change between tiers
                        furn = [e for e in p.entities if e["item"] == tier]
                        ins = [e for e in p.entities if e["item"].endswith("inserter")]
                        for e in ins:                          # every inserter picks from or drops into a furnace or a belt
                            self.assertIn(e["drop"], ("north", "south"))
                        size = 3 if tier == "electric-furnace" else 2
                        for f in furn:                         # the output inserter's pickup tile is inside the furnace
                            top = f["y"] - size / 2
                            self.assertTrue(top <= (4 if f["y"] < 10 else 16) < top + size)

    def test_smelt_ports_are_on_the_entry_end(self):
        with Sandbox():
            p = Plan("x-smelt-01")
            s = expand.smelt(p, FakeGame(), 10, 0, 4, 2, "stone-furnace", "west")
            self.assertEqual((s["ore_in"], s["coal_in"], s["plates_out"]), ([9, 1], [9, 0], [8, 8]))
            belts = {(e["x"] - .5, e["y"] - .5): e["dir"] for e in p.entities if e["item"] == "transport-belt"}
            self.assertEqual(belts[(10, 1)], "east")
            self.assertEqual(belts[(10, 8)], "west")
            self.assertEqual(belts[(10, 19)], "west")         # the ore comes back along the second row
            # The second row's plates come up beside the first's and both enter a splitter, a row each
            # on its own lane (a side-load put both on one lane: half the column's plates).
            self.assertEqual([belts[t] for t in ((9, 12), (9, 11), (9, 10), (10, 10), (10, 9))],
                             ["north", "north", "east", "north", "west"])
            split = [e for e in p.entities if e["item"] == "splitter"]
            self.assertEqual([(e["x"], e["y"], e["dir"]) for e in split], [(9.5, 9.0, "west")])
            self.assertNotIn((8, 9), belts)                   # its second output stands blocked
            taken = {(int(e["x"]), int(e["y"])) for e in p.entities if e["item"] != "small-electric-pole"}
            self.assertFalse(any((x, yy) in taken for x in range(11, 22) for yy in (9, 10, 11)))   # the walkway
            self.assertNotIn((10, 11), taken)

    def test_two_lanes_rewrites_a_saved_side_load(self):
        with Sandbox():
            doc = {"name": "x-old-01", "description": "", "x": {"smelt": {"rows": 2, "n": 4, "entry": "west", "x": 10, "y": 0, "out_dir": "west"}},
                   "entities": [{"item": "transport-belt", "x": 9.5, "y": yy + .5, "dir": "north"} for yy in (12, 11, 10, 9)]
                   + [{"item": "transport-belt", "x": 9.5, "y": 8.5, "dir": "west"}, {"item": "transport-belt", "x": 10.5, "y": 8.5, "dir": "west"}]}
            expand.save_plan(expand.layout.PLANS / "x-old-01.json", doc)
            self.assertTrue(expand.two_lanes("x-old-01", quiet=True))
            got = json.loads((expand.layout.PLANS / "x-old-01.json").read_text())["entities"]
            at = {(e["x"], e["y"]): (e["item"], e["dir"]) for e in got}
            self.assertEqual(at[(9.5, 9.0)], ("splitter", "west"))
            self.assertEqual((at[(9.5, 10.5)], at[(10.5, 10.5)], at[(10.5, 9.5)]),
                             (("transport-belt", "east"), ("transport-belt", "north"), ("transport-belt", "west")))
            self.assertEqual(len(got), 7)
            self.assertFalse(expand.two_lanes("x-old-01", quiet=True))    # done once

    def test_smelt_rate_names_the_limit(self):
        s = {"tier": "stone-furnace", "furnaces": 48}
        self.assertEqual(expand.smelt_rate(FakeGame(), s, ore_in=840)[:2], (840, "ore"))
        self.assertEqual(expand.smelt_rate(FakeGame(), dict(s, furnaces=36), ore_in=840)[:2], (675, "furnaces"))
        rate, why, _ = expand.smelt_rate(FakeGame(), s, ore_in=900, coal_in=27)
        self.assertEqual((round(rate), why), (375, "coal"))

    def test_supply_chests_have_known_coordinates(self):
        with Sandbox():
            p = Plan("x-supply-01")
            d = expand.supply(p, FakeGame(), (0, 0), "west", 6)
            self.assertEqual(p.problems, [])
            self.assertEqual(len(d["depots"]), 6)
            chests = {(e["x"], e["y"]) for e in p.entities if e["item"] == "iron-chest"}
            self.assertEqual(chests, {tuple(x["chest"]) for x in d["depots"]})
            self.assertEqual(d["intake"], 6 * 144)

    def test_trunk_turns_and_dives(self):
        world = FakeWorld(solid={(5, 0): "stone-wall", (6, 0): "stone-wall"})
        with Sandbox(world):
            p = Plan("x-trunk-01")
            path = expand.trunk(p, [(0, 0), (12, 0), (12, 6)])
            self.assertEqual(p.problems, [])
            self.assertEqual(path[-1], (12, 6))
            self.assertEqual(sum(1 for e in p.entities if e["item"] == "underground-belt"), 2)

    def test_names_count_up(self):
        with Sandbox() as box:
            self.assertEqual(expand.next_name("chain"), "x-chain-01")
            (box.plans / "x-chain-01.json").write_text('{"name": "x-chain-01", "entities": []}')
            self.assertEqual(expand.next_name("chain"), "x-chain-02")


class Tick(unittest.TestCase):
    """The director's call: keeps `keep` units waiting, at most once in ten minutes, never raises the count."""

    def run_tick(self, state, waiting, keep=3):
        calls, logged = [], []

        def fake_next(k, save=False, only=None, quiet=False):
            calls.append((k, save))
            return [(f"x-iron-{i:02d}", {"entities": 10, "iron": 100, "copper": 0, "kw": 0, "gives": {"iron-plate": 50}})
                    for i in range(1, k + 1)]

        state["expand_waiting"] = lambda: waiting
        with mock.patch.object(expand, "next_units", fake_next):
            made = expand.tick(state, keep=keep, log=logged.append)
        return made, calls, logged

    def test_tops_up_to_keep(self):
        state = {}
        made, calls, logged = self.run_tick(state, ["x-copper-01"])
        self.assertEqual(calls, [(2, True)])
        self.assertEqual(made, ["x-iron-01", "x-iron-02"])
        self.assertEqual(len(logged), 2)
        self.assertGreater(state["expand_next"], 0)

    def test_waits_ten_minutes(self):
        state = {}
        self.run_tick(state, [])
        made, calls, _ = self.run_tick(state, [])
        self.assertEqual((made, calls), ([], []))

    def test_nothing_when_enough_wait(self):
        made, calls, _ = self.run_tick({}, ["a", "b", "c"])
        self.assertEqual((made, calls), ([], []))


class Solar(unittest.TestCase):
    def test_field_has_walkways_and_every_panel_touches_a_pole(self):
        with Sandbox():
            p = Plan("x-solar-01")
            f = expand.solar(p, 0, 0, 20, radar=True)
            self.assertEqual(p.problems, [])
            self.assertEqual(sum(1 for e in p.entities if e["item"] == "solar-panel"), 20)
            self.assertEqual(sum(1 for e in p.entities if e["item"] == "radar"), 1)
            self.assertEqual(expand.islands(p.entities), {(e["x"], e["y"]) for e in p.entities if e["item"] == "small-electric-pole"})
            poles = [(e["x"], e["y"]) for e in p.entities if e["item"] == "small-electric-pole"]
            for e in p.entities:
                if e["item"] in ("solar-panel", "radar"):
                    self.assertTrue(any(abs(e["x"] - x) < 4 and abs(e["y"] - y) < 4 for x, y in poles))
            ys = {int(e["y"] - 1.5) + j for e in p.entities if e["item"] != "small-electric-pole" for j in range(3)}
            self.assertTrue({6, 7, 8}.isdisjoint(ys))     # three free rows after two rows of panels


if __name__ == "__main__":
    unittest.main()


class Splice(unittest.TestCase):
    def column(self):
        return [{"item": "fast-transport-belt", "x": 400.5, "y": y + 0.5, "dir": "north"} for y in range(-26, -18)]

    def test_a_belt_becomes_a_splitter_in_place(self):
        ents = self.column()
        out, problems = expand.splice(ents, (399, -22), "north", "right")
        self.assertEqual(problems, [])
        self.assertEqual(len(out), len(ents))
        s = out[[e["y"] for e in ents].index(-21.5)]
        self.assertEqual(s, {"item": "fast-splitter", "x": 400.0, "y": -21.5, "dir": "north", "priority": "right"})
        again, problems = expand.splice(out, (399, -22), "north", "right")
        self.assertIs(again, out)                         # there already: no change
        self.assertEqual(problems, [])

    def test_left_tile_first(self):
        self.assertEqual(expand.splitter_tiles((399, -22), "north"), [(399, -22), (400, -22)])
        self.assertEqual(expand.splitter_tiles((195, 277), "west"), [(195, 278), (195, 277)])
        self.assertEqual(expand.splitter_tiles((5, 5), "south"), [(6, 5), (5, 5)])

    def test_the_other_tile_must_be_free(self):
        ents = self.column() + [{"item": "small-electric-pole", "x": 399.5, "y": -21.5}]
        out, problems = expand.splice(ents, (399, -22), "north")
        self.assertIs(out, ents)
        self.assertTrue(problems)


class Share(unittest.TestCase):
    def test_the_depot_row_is_one_output_of_a_splitter(self):
        with Sandbox():
            p = Plan("x-iron-99")
            dep = expand.supply(p, FakeGame(), (195, 278), "west", 16)
            p.depots = dep["depots"]
            p.save(x={"smelt": {"plates_out": [195, 278], "out_dir": "west"}, "plates_next": dep["next"]},
                   depots=dep["depots"])
            with mock.patch.object(expand, "Game", FakeGame):
                ents, info, problems = expand.share("x-iron-99", quiet=True)
                self.assertEqual(problems, [])
                again = expand.share("x-iron-99", quiet=True)
            self.assertEqual(again[2], [])
            self.assertEqual(info["plates_next"], [194, 275])
            self.assertEqual(info["share"]["chests"], 14)
            at = {(int(e["x"] - .5), int(e["y"] - .5)): e for e in ents if e["item"] != "splitter"}
            sp = [e for e in ents if e["item"] == "splitter"]
            self.assertEqual(sp, [{"item": "splitter", "x": 195.5, "y": 278.0, "dir": "west"}])
            self.assertEqual(at[(194, 277)]["dir"], "north")    # the free output leaves the row
            self.assertEqual(at[(194, 276)]["dir"], "north")
            self.assertEqual(at[(194, 278)]["dir"], "west")     # the other runs on past the chests
            self.assertNotIn((195, 277), at)
            self.assertNotIn((195, 276), at)
            chests = [e for e in ents if e["item"] == "iron-chest"]
            self.assertEqual(len(chests), 14)
