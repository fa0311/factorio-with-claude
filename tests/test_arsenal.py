"""agent/arsenal.py: recipes, the block, takes and floors, trips, the governor. No game, no files."""
import math
import pathlib
import unittest

from agent import arsenal as a

R = {
    "iron-gear-wheel": {"enabled": True, "hand": True, "seconds": 0.5, "ingredients": {"iron-plate": 2}, "yield": 1,
                        "stack": 100},
    "copper-cable": {"enabled": True, "hand": True, "seconds": 0.5, "ingredients": {"copper-plate": 1}, "yield": 2,
                     "stack": 200},
    "firearm-magazine": {"enabled": True, "hand": True, "seconds": 1, "ingredients": {"iron-plate": 4}, "yield": 1,
                         "stack": 200},
    "piercing-rounds-magazine": {"enabled": True, "hand": True, "seconds": 3,
                                 "ingredients": {"firearm-magazine": 1, "steel-plate": 1, "copper-plate": 5},
                                 "yield": 1, "stack": 200},
    "submachine-gun": {"enabled": True, "hand": True, "seconds": 10,
                       "ingredients": {"iron-gear-wheel": 10, "copper-plate": 5, "iron-plate": 10}, "yield": 1,
                       "stack": 5},
    "heavy-armor": {"enabled": False, "hand": True, "seconds": 8, "ingredients": {"copper-plate": 100, "steel-plate": 50},
                    "yield": 1, "stack": 1},
    "plastic-thing": {"enabled": True, "hand": False, "seconds": 1, "ingredients": {"iron-plate": 1}, "yield": 1},
    "iron-chest": {"enabled": True, "hand": True, "seconds": 0.5, "ingredients": {"iron-plate": 8}, "yield": 1,
                   "stack": 50},
}

CFG = a.merged(a.DEFAULTS, {"block": {"x": 0, "y": 0}})


class Recipes(unittest.TestCase):
    def test_expand_goes_through_intermediates(self):
        raw, sec = a.expand(R, "submachine-gun")
        self.assertEqual(raw, {"iron-plate": 30, "copper-plate": 5})
        self.assertAlmostEqual(sec, 10 + 10 * 0.5)
        raw, sec = a.expand(R, "piercing-rounds-magazine")
        self.assertEqual(raw, {"iron-plate": 4, "steel-plate": 1, "copper-plate": 5})
        self.assertAlmostEqual(sec, 4)

    def test_unresearched_or_machine_only_is_skipped(self):
        self.assertIsNone(a.expand(R, "heavy-armor"))
        self.assertIsNone(a.expand(R, "plastic-thing"))
        self.assertIsNone(a.expand(R, "unknown"))

    def test_open_orders_skip_stocked_and_unresearched(self):
        cfg = dict(CFG, orders={"submachine-gun": {"target": 10}, "firearm-magazine": {"target": 100},
                                "heavy-armor": {"target": 5}})
        got = a.open_orders(cfg, R, {"submachine-gun": 10, "firearm-magazine": 20}, {"firearm-magazine": 30})
        self.assertEqual([o[0] for o in got], ["firearm-magazine"])
        self.assertEqual(got[0][2], 50)       # stock plus in flight

    def test_carry_limit_respects_inventory(self):
        raw, _ = a.expand(R, "firearm-magazine")
        n = a.carry_limit(R, "firearm-magazine", raw)
        self.assertLessEqual(n * 4 / 100, a.SLOTS_RAW)
        self.assertGreater(n, 0)


class Geometry(unittest.TestCase):
    def test_chests_spots_and_doors_inside_and_apart(self):
        b = a.Block(10, 20, 40, 4)
        tiles = b.tiles()
        chests = [b.chest(i) for i in range(b.capacity())]
        chest_tiles = {(math.floor(x), math.floor(y)) for x, y in chests}
        self.assertEqual(len(chest_tiles), b.capacity())
        self.assertTrue(chest_tiles <= tiles)
        spots = {(math.floor(x), math.floor(y)) for x, y in b.slots()}
        self.assertTrue(spots <= tiles)
        self.assertFalse(spots & chest_tiles)
        for c in chests:
            d = b.door(c)
            self.assertNotIn((math.floor(d[0]), math.floor(d[1])), chest_tiles)
            self.assertLessEqual(math.dist(d, c), 1.01)
        # every spot reaches some chest column within reach
        for s in b.slots():
            self.assertTrue(any(math.dist(s, c) <= a.REACH + 2 for c in chests))

    def test_find_site_avoids_blocked_ground(self):
        blocked = {(x, y) for x in range(-5, 6) for y in range(-5, 6)}
        x, y = a.find_site(blocked, [0, 0], 6, 4, span=20)
        rect = {(i, j) for i in range(x, x + 6) for j in range(y, y + 4)}
        self.assertFalse(rect & blocked)

    def test_plan_json_lists_every_chest(self):
        p = a.plan_json(CFG)
        self.assertEqual(len(p["entities"]), 2 * CFG["cols"])
        self.assertEqual(p["name"], "arsenal")


class Takes(unittest.TestCase):
    SRC = [{"chest": [0.5, 0.5], "stand": [0.5, 1.5], "contents": {"iron-plate": 3500, "copper-plate": 50}},
           {"chest": [5.5, 0.5], "stand": [5.5, 1.5], "contents": {"iron-plate": 1000}}]

    def test_floor_is_kept_over_all_depots(self):
        av = a.available(self.SRC, {"iron-plate": 3000, "default": 100}, {})
        self.assertEqual(av["iron-plate"], 1500)
        self.assertEqual(av["copper-plate"], 0)
        av = a.available(self.SRC, {"iron-plate": 3000}, {(0.5, 0.5, "iron-plate"): 1000})
        self.assertEqual(av["iron-plate"], 500)

    def test_allocate_prefers_one_chest(self):
        got = a.allocate(self.SRC, {}, "iron-plate", 800, [5, 0])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][:4], [5.5, 0.5, "iron-plate", 800])
        got = a.allocate(self.SRC, {}, "iron-plate", 4000, [5, 0])
        self.assertEqual(sum(t[3] for t in got), 4000)

    def test_units_for_bounded_by_plates(self):
        raw, sec = a.expand(R, "firearm-magazine")
        n = a.units_for(CFG, R, "firearm-magazine", 60000, 0, raw, sec, {"iron-plate": 400}, {}, 10000)
        self.assertEqual(n, 100)
        n = a.units_for(CFG, R, "firearm-magazine", 60000, 0, raw, sec, {"iron-plate": 10}, {}, 10000)
        self.assertEqual(n, 0)      # not worth a walk


class Trips(unittest.TestCase):
    def test_make_trip_ends_with_store_and_wait(self):
        b = a.Block(0, 0, 40, 4)
        chest = b.chest(3)
        slot = a.pick_slot(b.slots(), set(), chest)
        t = a.make_trip(b, "firearm-magazine", 100, [[0.5, 0.5, "iron-plate", 400, [0.5, 1.5]]], chest, slot)
        kinds = [c["type"] for c in t["cmds"]]
        self.assertEqual(kinds[:2], ["walk", "take"])
        self.assertIn("craft", kinds)
        self.assertEqual(kinds[-2:], ["store", "wait"])
        self.assertEqual(t["take_end"], 2)

    def test_home_trip_leaves_empty(self):
        b = a.Block(0, 0, 40, 4)
        chests = [{"item": "firearm-magazine", "x": b.chest(1)[0], "y": b.chest(1)[1], "placed": True}]
        spare = {"item": "spare", "x": b.chest(0)[0], "y": b.chest(0)[1], "placed": True}
        t = a.home_trip(b, chests, {"firearm-magazine": 5, "iron-plate": 3}, spare)
        kinds = [c["type"] for c in t["cmds"]]
        self.assertEqual(kinds[-1], "leave")
        self.assertEqual(kinds.count("store"), 2)   # product chest, then everything else to the spare

    def test_reserved_counts_only_pending_takes(self):
        trip = {"kind": "make", "item": "x", "units": 1, "chest": [0, 0], "takes": [[1, 2, "iron-plate", 40]],
                "take_end": 2, "cmds": [{}] * 6}
        crew = {"a": {"trip": trip}}
        self.assertEqual(a.reserved(crew, {"a": {"queued": 5, "doing": "walk"}}), {(1, 2, "iron-plate"): 40})
        self.assertEqual(a.reserved(crew, {"a": {"queued": 2, "doing": "craft"}}), {})


class Governor(unittest.TestCase):
    def test_cap_doubles_and_halves(self):
        cfg = CFG
        self.assertEqual(a.next_cap(50, cfg, True, 200, 50), 100)
        self.assertEqual(a.next_cap(320, cfg, True, 900, 320), 320)
        self.assertEqual(a.next_cap(100, cfg, False, 200, 100), 50)
        self.assertEqual(a.next_cap(None, cfg, True, 0, 0), 50)

    def test_health_ups_and_sickness(self):
        h = a.Health(CFG)
        t, tick = 1000.0, 0
        for _ in range(6):               # 60 UPS
            t += 5
            tick += 300
            h.read(tick, 0.01, t)
        self.assertTrue(h.ok)
        self.assertAlmostEqual(h.ups, 60, places=3)
        for _ in range(3):               # a hiccup: no new crafters, crew kept
            t += 5
            tick += 200
            h.read(tick, 0.01, t)
        self.assertFalse(h.ok)
        self.assertFalse(h.sick)
        for _ in range(4):               # stays bad for the window: sick
            t += 5
            tick += 200
            h.read(tick, 0.01, t)
        self.assertTrue(h.sick)
        h.read(tick + 3000, 0.01, t + 5)
        self.assertFalse(h.sick)


class Names(unittest.TestCase):
    def test_enough_names_and_none_shared(self):
        root = a.ROOT
        a.ROOT = pathlib.Path("/nonexistent")      # the other tools' lists only, not config/roster.json
        try:
            taken = a.foreign_names()
        finally:
            a.ROOT = root
        self.assertGreater(len(taken), 100)
        mine = a.names(400, taken)
        self.assertEqual(len(mine), 400)
        self.assertFalse(set(mine) & taken)
        self.assertEqual(len(set(mine)), 400)
        for n in mine:
            self.assertFalse(any(ch.isdigit() for ch in n))


class Eta(unittest.TestCase):
    def test_eta_names_the_limit(self):
        m, why = a.eta(1000, 0, 1, {"iron-plate": 4}, 10, {"iron-plate": 100}, {"iron-plate": 0})
        self.assertAlmostEqual(m, 40)
        self.assertIn("iron-plate", why)
        m, why = a.eta(10, 10, 1, {}, 1, {}, {})
        self.assertEqual(why, "stocked")

    def test_inflow_adds_what_was_taken(self):
        hist = [[0, {"iron-plate": 1000}, {}], [60, {"iron-plate": 900}, {"iron-plate": 300}]]
        self.assertAlmostEqual(a.inflow_rates(hist)["iron-plate"], 200)


if __name__ == "__main__":
    unittest.main()
