"""agent/schedule.py: the gate (fuel, ore, turret coverage), attacks first, the builders' supply,
the weights and the split of the depots. A stub world, temporary files; no game, no runtime/."""
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from agent import autopilot, schedule


def world(turrets=(), coal=(), depot=None, registered=(), chests=None):
    w = schedule.World.__new__(schedule.World)
    w.ent, w.status, w.recipes, w.tech = {}, {}, {}, {}
    w.depot = Counter(depot or {})
    w.people, w.turret_ammo, w.turrets = Counter(), {}, []
    w.turret_xy = list(turrets)
    w.registered = {schedule.key(*c) for c in registered}
    w.chests = chests or {}
    w.ore_under = lambda x, y: "coal" if (int(x), int(y)) in set(coal) else None
    return w


def ents(item, n, x0=0, y0=0, step=3, **extra):
    return [dict(item=item, x=x0 + 0.5 + i * step, y=y0 + 0.5, **extra) for i in range(n)]


def plan(w, graph, name, entities, **data):
    return schedule.Plan(name, {"entities": entities, **data}, graph, w)


GRAPH = {"budget": {"growth": 1.0, "science_target": 30, "science_iron": 7.5},
         "depots": {"iron-plate": {"tap": 150, "cap": 2400}, "copper-plate": {"tap": 100, "cap": 4800}}}
INC = {"made": Counter({"iron-plate": 10 ** 6, "copper-plate": 10 ** 6}), "demand": {}, "capacity_kw": 10 ** 9}


class Files(unittest.TestCase):
    """Points the log, queue and perimeter paths at a temporary directory."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "director.log"
        self.log.write_text("")
        self.patches = [mock.patch.object(schedule, "LOG", self.log), mock.patch.object(schedule, "QUEUE", self.tmp / "q.json"),
                        mock.patch.object(schedule, "PERIMETER", self.tmp / "perimeter.json"),
                        mock.patch.object(schedule, "ROOT", self.tmp)]   # Cover reads ROOT/runtime/threat-nests.json
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def assess(self, w, graph, plans):
        return schedule.assess(w, {**GRAPH, "plans": graph}, plans, INC, pins={})


class Split(unittest.TestCase):
    def test_shares_follow_the_weights(self):
        self.assertEqual(schedule.split({"a": 1000, "b": 1000}, {"a": 3, "b": 1}, 400), {"a": 300, "b": 100})

    def test_a_plan_that_wants_less_leaves_the_rest_to_the_others(self):
        self.assertEqual(schedule.split({"a": 50, "b": 1000}, {"a": 3, "b": 1}, 400), {"a": 50, "b": 350})

    def test_a_share_too_small_to_build_anything_goes_to_the_others(self):
        out = schedule.split({"a": 1000, "b": 1000}, {"a": 9, "b": 1}, 100, unit={"b": 40})
        self.assertEqual(out, {"a": 100})

    def test_nothing_to_split(self):
        self.assertEqual(schedule.split({"a": 10}, {"a": 1}, 0), {})


class Allocate(unittest.TestCase):
    def test_depots_are_split_by_weight_and_builders_follow(self):
        w = world()
        g = {}
        plans = {"a": plan(w, g, "a", ents("iron-chest", 100)), "b": plan(w, g, "b", ents("iron-chest", 100, y0=10))}
        out = schedule.allocate(plans, {"a": 0.75, "b": 0.25}, {"iron-chest": 80}, builders=8)
        self.assertEqual(out["plans"], {"a": {"iron-chest": 60}, "b": {"iron-chest": 20}})
        self.assertEqual(out["builders"], {"a": 6, "b": 2})
        self.assertEqual(out["short"]["a"], {"iron-chest": 40})

    def test_a_plan_with_no_share_blocks_nobody(self):
        w = world()
        plans = {"a": plan(w, {}, "a", ents("iron-chest", 10)), "b": plan(w, {}, "b", ents("pipe", 10))}
        out = schedule.allocate(plans, {"a": 1.0, "b": 0.5}, {"pipe": 10})
        self.assertEqual(out["plans"], {"b": {"pipe": 10}})


class Inputs(unittest.TestCase):
    def setUp(self):
        self.w = world(coal=[(0, 0)])
        self.g = {"coal-1": {"class": "supply", "gives": {"coal": 300}}, "mine": {"class": "supply"},
                  "chain": {"class": "supply"}, "stone": {"class": "supply", "fuel": "link"}, "link": {"class": "supply"}}
        self.plans = {
            "coal-1": plan(self.w, self.g, "coal-1", ents("electric-mining-drill", 1)),
            "cell": plan(self.w, self.g, "cell", ents("electric-mining-drill", 2, y0=50) + ents("stone-furnace", 4, y0=60),
                         x={"fuel_chest": [1.5, 60.5]}),
            "chain": plan(self.w, self.g, "chain", ents("electric-mining-drill", 2, y0=50) + ents("stone-furnace", 4, y0=60),
                          x={"needs": ["coal-1"]}),
            "upgrade": plan(self.w, self.g, "upgrade", ents("steel-furnace", 4, replace=True)),
            "smelter": plan(self.w, self.g, "smelter", ents("electric-furnace", 4)),
            "stone": plan(self.w, self.g, "stone", ents("electric-mining-drill", 2, y0=20) + ents("stone-furnace", 2, y0=29)),
        }

    def missing(self, name, available=lambda n: True):
        return schedule.inputs_missing(self.plans[name], self.plans, available)

    def test_a_fuel_chest_nobody_fills_is_no_fuel(self):
        self.assertIn("fuel chest at (1.5,60.5) is filled by nobody", self.missing("cell")[0])

    def test_coal_from_a_plan_it_needs(self):
        self.assertEqual(self.missing("chain"), [])
        self.assertIn("neither stands nor is wanted", self.missing("chain", lambda n: False)[0])

    def test_drills_on_coal_fuel_themselves(self):
        self.assertTrue(schedule.makes_fuel(self.plans["coal-1"]))

    def test_an_upgrade_in_place_keeps_the_old_feed(self):
        self.assertEqual(self.missing("upgrade"), [])

    def test_furnaces_without_drills_need_an_ore_plan(self):
        self.assertIn("no ore for 4 furnaces", self.missing("smelter")[0])

    def test_fuel_named_in_the_graph(self):
        self.assertEqual(self.missing("stone"), [])
        self.assertTrue(self.missing("stone", lambda n: n != "link"))


class Gate(Files):
    def outpost(self, turrets=(), site=True, optional=False):
        w = world(turrets=turrets)
        g = {"out": {"class": "supply", "fuel": "self"}, "defense-site-out": {"class": "defence", "optional": optional},
             "keep": {"class": "supply"}}
        plans = {"out": plan(w, g, "out", ents("electric-mining-drill", 10, x0=500, y0=500)),
                 "keep": plan(w, g, "keep", [])}
        if site:
            plans["defense-site-out"] = plan(w, g, "defense-site-out", ents("gun-turret", 3, x0=500, y0=505, step=12))
        return w, g, plans

    def test_an_outpost_with_no_defence_is_held(self):
        w, g, plans = self.outpost(site=False)
        a = self.assess(w, g, plans)
        self.assertNotIn("out", a["order"])
        self.assertIn("no turret standing or planned", a["later"]["out"])

    def test_its_defence_plan_is_wanted_with_it_and_weighs_as_much(self):
        w, g, plans = self.outpost(optional=True)
        a = self.assess(w, g, plans)
        self.assertIn("defense-site-out", a["order"])
        self.assertLess(a["order"].index("defense-site-out"), a["order"].index("out"))
        self.assertGreaterEqual(a["weights"]["defense-site-out"], a["weights"]["out"])
        self.assertTrue(a["reasons"]["defense-site-out"].startswith("defends out"))

    def test_standing_turrets_cover_it(self):
        w, g, plans = self.outpost(turrets=[(500 + 3 * i, 500) for i in range(0, 10, 3)], site=False)
        a = self.assess(w, g, plans)
        self.assertIn("out", a["order"])
        self.assertNotIn("out", a["exposed"])

    def test_inside_the_base_ring_is_covered(self):
        ring = [(x, y) for x in range(-38, 39, 4) for y in (-38, 38)] + [(x, y) for y in range(-38, 39, 4) for x in (-38, 38)]
        (self.tmp / "perimeter.json").write_text(schedule.json.dumps({"rings": [{"edge": ring}]}))
        w = world()
        g = {"in": {"class": "supply", "fuel": "self"}}
        plans = {"in": plan(w, g, "in", ents("electric-mining-drill", 5, x0=-10))}
        self.assertIn("in", self.assess(w, g, plans)["order"])

    def test_a_plan_under_attack_and_its_defence_come_first(self):
        stamp = time.strftime("%H:%M:%S")
        self.log.write_text(f"{stamp} sentinel: lost 4 transport-belt, 1 small-electric-pole near 503,500 to small-biter; rebuilding from out\n")
        w, g, plans = self.outpost(turrets=[(500 + 3 * i, 500) for i in range(0, 10, 3)])
        g["out"]["needs"] = []
        plans["out"].missing = plans["out"].missing or plans["out"].ents[:1]
        plans["out"].share = 0.95
        a = self.assess(w, g, plans)
        self.assertEqual(a["order"][0], "out")
        self.assertEqual(a["urgent"], ["out"])
        self.assertEqual(a["tiers"]["out"], "urgent")
        self.assertEqual(autopilot.merge(a["order"], {"first": ["keep"]}, urgent=a["urgent"])[:2], ["out", "keep"])


class Losses(Files):
    def test_the_sentinel_lines_name_the_plans_and_places(self):
        stamp = time.strftime("%H:%M:%S")
        self.log.write_text(f"{stamp} sentinel: lost 18 transport-belt, 4 small-electric-pole near 235,298 to small-biter; rebuilding from x-chain-01, x-iron-01\n"
                            f"{stamp} sentinel: a worker died at -1416,-403 (medium-worm-turret)\n")
        out = schedule.read_losses()
        self.assertEqual(out["x-iron-01"], {"lost": 22, "at": [(235, 298)]})
        self.assertEqual(set(out), {"x-chain-01", "x-iron-01"})


class Supply(Files):
    def test_short_depots_raise_the_plans_that_fill_them(self):
        w = world(depot={"iron-plate": 0})
        g = {"tap": {"class": "supply"}, "big": {"class": "expansion"}, "mine": {"class": "supply", "gives": {"iron-plate": 100}}}
        plans = {"tap": plan(w, g, "tap", ents("iron-chest", 2), depots=[{"item": "iron-plate", "chest": [0.5, 0.5]}]),
                 "big": plan(w, g, "big", ents("gun-turret", 50, y0=40, put={"iron-plate": 1000})),
                 "mine": plan(w, g, "mine", [])}
        a = self.assess(w, g, plans)
        self.assertTrue(a["supply"]["short"])
        self.assertEqual(a["tiers"]["tap"], "supply")
        self.assertGreater(a["weights"]["tap"], a["weights"]["big"])

    def test_depot_chests_nobody_registered_are_reported(self):
        w = world(chests={schedule.key(0.5, 0.5): Counter({"iron-plate": 800})})
        g = {"mine": {"class": "supply", "gives": {"iron-plate": 100}}}
        plans = {"mine": plan(w, g, "mine", [dict(item="iron-chest", x=0.5, y=0.5)], depots=[{"item": "iron-plate", "chest": [0.5, 0.5]}])}
        plans["mine"].share = 1.0
        sup = schedule.builder_supply(w, {**GRAPH, "plans": g}, plans, [])
        self.assertEqual(sup["stranded"]["mine"]["iron"], 800)
        self.assertEqual(sup["tap"], 150)


if __name__ == "__main__":
    unittest.main()
