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

    def test_halving_never_lifts_the_cap_above_max(self):
        cfg = a.merged(CFG, {"crew": {"start": 8, "max": 8}})
        self.assertEqual(a.next_cap(8, cfg, False, 5, 8), 8)
        self.assertEqual(a.next_cap(8, cfg, True, 20, 8), 8)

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


    def test_inflow_counts_refills_of_a_depot_that_is_emptied(self):
        # coal-depot: full at 400, builders take 300, the belt fills it again: no net change
        hist = [[0, {"coal": 400}, {}], [60, {"coal": 100}, {}], [120, {"coal": 400}, {}],
                [180, {"coal": 100}, {}], [240, {"coal": 400}, {}]]
        self.assertAlmostEqual(a.inflow_rates(hist)["coal"], 600 * 60 / 240)


class Spots(unittest.TestCase):
    """The block's chest spots: freed when no order needs them, blocked spots tried again."""

    def make(self, chests, orders):
        s = a.Supervisor.__new__(a.Supervisor)      # no game: only the chest bookkeeping
        s.cfg = a.merged(CFG, {"orders": orders, "suits": 0, "cols": 3, "rows": 1})
        s.state = a.new_state()
        s.state["recipes"], s.state["chests"] = R, chests
        s.block = a.block_of(s.cfg)
        return s

    def test_old_orders_and_failed_spots_make_room_for_new_orders(self):
        b = a.Block(0, 0, 3, 1)
        chests = [{"item": "spare", "x": b.chest(0)[0], "y": b.chest(0)[1], "placed": True, "contents": {}}]
        for i in range(1, 4):           # an order that is gone: unplaced and blocked spots
            chests.append({"item": "submachine-gun", "x": b.chest(i)[0], "y": b.chest(i)[1], "placed": False,
                           "bad": True, "bad_at": 0})
        chests.append({"item": "firearm-magazine", "x": b.chest(4)[0], "y": b.chest(4)[1], "placed": True,
                       "contents": {"firearm-magazine": 50}})
        chests.append({"item": "firearm-magazine", "x": b.chest(5)[0], "y": b.chest(5)[1], "placed": True,
                       "contents": {}})
        s = self.make(chests, {"firearm-magazine": {"target": 100}, "iron-gear-wheel": {"target": 10},
                               "copper-cable": {"target": 10}})
        orders = a.open_orders(s.cfg, R, {"firearm-magazine": 50}, {})
        s.ensure_chests(orders, {"iron-plate": 10 ** 6, "copper-plate": 10 ** 6}, {}, now=10 ** 9)
        by = {}
        for c in s.state["chests"]:
            by.setdefault(c["item"], []).append(c)
        self.assertEqual(len(by["firearm-magazine"]), 1)          # one chest holds 6,400; the full one stays
        self.assertTrue(by["firearm-magazine"][0]["contents"])
        self.assertNotIn("submachine-gun", by)
        self.assertEqual(len(by["iron-gear-wheel"]), 1)
        self.assertEqual(len(by["copper-cable"]), 1)
        # the standing empty chest goes to the first order short of a chest
        self.assertEqual(sum(bool(by[i][0]["placed"]) for i in ("iron-gear-wheel", "copper-cable")), 1)
        self.assertNotIn("block", s.state["notes"])
        self.assertEqual(len(s.state["chests"]), 6)                # no spot added: freed ones reused

    def test_a_spot_with_something_on_its_way_is_kept(self):
        b = a.Block(0, 0, 3, 1)
        chests = [{"item": "spare", "x": b.chest(0)[0], "y": b.chest(0)[1], "placed": True, "contents": {}},
                  {"item": "firearm-magazine", "x": b.chest(1)[0], "y": b.chest(1)[1], "placed": True, "contents": {}}]
        s = self.make(chests, {})
        s.ensure_chests([], {}, {(b.chest(1)[0], b.chest(1)[1]): 10}, now=1)
        self.assertEqual(s.state["chests"][1]["item"], "firearm-magazine")
        s.ensure_chests([], {}, {}, now=1)
        self.assertEqual(s.state["chests"][1]["item"], a.FREE)

    def test_only_the_spot_that_failed_is_blamed(self):
        b = a.Block(0, 0, 3, 1)
        spots = [b.chest(i) for i in range(3)]
        chests = [{"item": "firearm-magazine", "x": x, "y": y, "placed": False} for x, y in spots]
        s = self.make(chests, {})
        trip = {"spots": [list(p) for p in spots]}
        err = {"error": f"place: blocked at {spots[1][0]},{spots[1][1]}"}
        log, a.log = a.log, lambda text: None
        try:
            s.bad_spot(trip, err, now=100)
            s.bad_spot(trip, err, now=100)
        finally:
            a.log = log
        self.assertEqual([bool(c.get("bad")) for c in s.state["chests"]], [False, True, False])
        self.assertEqual(s.state["chests"][1]["bad_at"], 100)
        s.ensure_chests([], {}, {}, now=100 + a.BAD_RETRY)       # tried again after a while
        self.assertFalse(s.state["chests"][1].get("bad"))

    def test_failed_spot_reads_the_crew_errors(self):
        self.assertEqual(a.failed_spot("place: blocked at 33.5,13.5"), (33.5, 13.5))
        self.assertEqual(a.failed_spot("place: cannot build iron-chest at -4.5,14.5"), (-4.5, 14.5))
        self.assertIsNone(a.failed_spot("place: no iron-chest in hand"))


class Provide(unittest.TestCase):
    """The provide order: armoury stock into the logistic network, bounded."""
    P = {"items": {"gun-turret": 20, "repair-pack": 200}, "per_hour": 3.0}
    REC = {"gun-turret": {"stack": 10}, "repair-pack": {"stack": 100}}

    def test_needs_fill_the_shortfall_only(self):
        n = a.provide_needs(self.P, {"gun-turret": 5, "repair-pack": 200}, {"gun-turret": 120, "repair-pack": 1000},
                            {}, {}, self.REC)
        self.assertEqual(n, {"gun-turret": 15})

    def test_needs_bounded_by_stock_flight_and_hour(self):
        stock = {"gun-turret": 7, "repair-pack": 1000}
        n = a.provide_needs(self.P, {}, stock, {"repair-pack": 150}, {}, self.REC)
        self.assertEqual(n, {"gun-turret": 7, "repair-pack": 50})
        # a sink that ate 60 turrets this hour gets no more (3 x 20)
        n = a.provide_needs(self.P, {}, {"gun-turret": 120}, {}, {"gun-turret": 60}, self.REC)
        self.assertEqual(n, {})
        n = a.provide_needs({"items": {"gun-turret": 0}}, {}, {"gun-turret": 120}, {}, {}, self.REC)
        self.assertEqual(n, {})

    def test_dest_is_the_nearest_with_room(self):
        chests = [{"x": 1, "y": 1, "e": 1}, {"x": 30, "y": 0, "e": 48}, {"x": 50, "y": 0, "e": 48}]
        self.assertEqual(a.provide_dest(chests, "gun-turret", 20, self.REC)["x"], 30)
        self.assertEqual(a.provide_dest(chests, "gun-turret", 10, self.REC)["x"], 1)
        self.assertIsNone(a.provide_dest([], "gun-turret", 10, self.REC))

    def test_trip_takes_walks_stores_and_never_counts_as_raw_inflow(self):
        t = a.provide_trip("gun-turret", 20, [[1.5, 9.5, "gun-turret", 20, [1.5, 8.5]]], {"x": 26.5, "y": -11.5})
        kinds = [c["type"] for c in t["cmds"]]
        self.assertEqual(kinds, ["walk", "take", "walk", "store", "wait"])
        self.assertEqual(t["cmds"][3], {"type": "store", "x": 26.5, "y": -11.5, "item": "gun-turret"})
        self.assertTrue(t["taken"])
        self.assertEqual(t["take_end"], 2)

    def test_inflight_and_hourly_count(self):
        crew = {"a": {"trip": {"kind": "provide", "item": "gun-turret", "units": 20, "cmds": [1, 2]}},
                "b": {"trip": {"kind": "make", "item": "gun-turret", "units": 5, "cmds": [1]}}}
        workers = {"a": {"queued": 1, "doing": "walk"}, "b": {"queued": 1}}
        self.assertEqual(a.provide_inflight(crew, workers), {"gun-turret": 20})
        self.assertEqual(a.provided_since([[10, "gun-turret", 20], [100, "gun-turret", 5]], 50), {"gun-turret": 5})

    def test_supervisor_hands_out_one_trip_per_short_item(self):
        s = a.Supervisor.__new__(a.Supervisor)
        s.cfg = a.merged(CFG, {"suits": 0, "cols": 3, "rows": 1, "provide": dict(self.P, every=60)})
        s.state = a.new_state()
        s.state["recipes"] = self.REC
        b = a.Block(0, 0, 3, 1)
        s.block = a.block_of(s.cfg)
        s.state["chests"] = [{"item": "gun-turret", "x": b.chest(0)[0], "y": b.chest(0)[1], "placed": True,
                              "contents": {"gun-turret": 120}}]
        s.state["stock"] = {"gun-turret": 120}
        s.provide_at = 0
        looks = []

        def fake_look(centre, radius, items):
            looks.append(items)
            return {"id": 2, "net": {"gun-turret": 0, "repair-pack": 500}, "chests": [{"x": 26.5, "y": -11.5, "e": 48}]}

        trips, virtual = [], []
        orig_look, orig_log = a.provide_look, a.log
        a.provide_look, a.log = fake_look, lambda text: None
        try:
            s.provide({}, {}, {}, lambda make: trips.append(make({}, None)) or True, 1000, virtual)
            s.provide({}, {}, {}, lambda make: trips.append(make({}, None)) or True, 1010, virtual)
            # within `every`: no new look, and the 20 sent since the last look count as on their way
        finally:
            a.provide_look, a.log = orig_look, orig_log
        self.assertEqual(len(looks), 1)
        self.assertEqual([(t["item"], t["units"]) for t in trips], [("gun-turret", 20)])
        self.assertEqual(s.state["provided"][0][1:], ["gun-turret", 20])


if __name__ == "__main__":
    unittest.main()
