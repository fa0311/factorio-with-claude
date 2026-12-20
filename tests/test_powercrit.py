"""agent/powercrit.py: the boilers' fuel and pole chain from plan files; the scheduler and the
casualty breaker on power-critical repairs; power2's home coal under live drills. No game, no
files outside a temporary directory."""
import unittest
from collections import Counter
from unittest import mock

from agent import casualty, power2, powercrit as P, schedule
from .test_schedule import Files, ents, plan, world


def toy():
    """A boiler fed by a burner inserter from a belt that a coal drill fills; the drill's pole
    reaches the steam engine's pole through a middle pole of plan "mine"."""
    belts = [{"item": "transport-belt", "x": x + 0.5, "y": 2.5, "dir": "west"} for x in range(0, 7)]
    return {
        "boil": [{"item": "boiler", "x": 0.5, "y": 0.0, "dir": "north"},
                 {"item": "burner-inserter", "x": 0.5, "y": 1.5, "drop": "north"},
                 {"item": "steam-engine", "x": 0.5, "y": -5.0, "dir": "north"},
                 {"item": "small-electric-pole", "x": 2.5, "y": -3.5}],
        "feed": belts,
        "mine": [{"item": "electric-mining-drill", "x": 6.5, "y": 4.5, "dir": "north"},
                 {"item": "small-electric-pole", "x": 8.5, "y": 4.5},
                 {"item": "small-electric-pole", "x": 5.5, "y": 0.5}]
                + [{"item": "pipe", "x": 100.5 + i, "y": 50.5} for i in range(10)],
        "other": [{"item": "transport-belt", "x": 50.5 + i, "y": 50.5, "dir": "east"} for i in range(5)],
    }


def middle_gone(e):
    return not (e["item"] == "small-electric-pole" and e["x"] == 5.5)


class Chain(unittest.TestCase):
    def test_fuel_belt_drill_and_poles_are_critical(self):
        out = P.analyse(toy(), ore_at=lambda x, y: "coal")
        self.assertEqual(set(out["plans"]), {"boil", "feed", "mine"})
        self.assertIn("coal drill", out["plans"]["mine"]["roles"])
        self.assertIn("pole", out["plans"]["mine"]["roles"])
        self.assertEqual(out["plans"]["feed"]["roles"], ["fuel belt"])

    def test_a_lost_pole_on_the_way_is_a_repair(self):
        out = P.analyse(toy(), stands=middle_gone, ore_at=lambda x, y: "coal")
        self.assertEqual(out["missing"]["mine"], [["small-electric-pole", 5.5, 0.5]])
        self.assertEqual(P.repairs(out), {"mine": 1})
        self.assertEqual(out["chains"][0]["broken"], ["mine"])

    def test_a_drill_on_other_ore_does_not_count(self):
        out = P.analyse(toy(), ore_at=lambda x, y: "iron-ore")
        self.assertNotIn("mine", out["plans"])

    def test_a_planned_boiler_that_does_not_stand_is_not_the_base_s_power(self):
        out = P.analyse(toy(), stands=lambda e: e["item"] != "boiler")
        self.assertEqual(out["plans"], {})

    def test_an_unfinished_plan_is_new_work_not_a_repair(self):
        plans = toy()
        plans["mine"] = plans["mine"][:3]   # the middle pole is one of 3: share 0.67
        out = P.analyse(plans, stands=middle_gone, ore_at=lambda x, y: "coal")
        self.assertEqual(P.repairs(out), {})

    def test_a_plan_that_stood_once_stays_a_repair_below_the_line(self):
        plans = toy()
        plans["mine"] = plans["mine"][:3]
        out = P.analyse(plans, stands=middle_gone, ore_at=lambda x, y: "coal")
        self.assertEqual(P.repairs({**out, "stood": ["mine"]}), {"mine": 1})

    def test_an_unplanned_belt_from_the_game_links_plans(self):
        plans = toy()
        plans["feed"] = plans["feed"][:3] + plans["feed"][4:]    # the belt at x 3.5 stands in no plan
        cut = P.analyse(plans, ore_at=lambda x, y: "coal")
        self.assertNotIn("mine", cut["plans"])
        game = [{"item": "transport-belt", "x": 3.5, "y": 2.5, "dir": "west"}]
        out = P.analyse(plans, ore_at=lambda x, y: "coal", extra=game)
        self.assertIn("mine", out["plans"])

    def test_undergrounds_carry_the_chain(self):
        plans = toy()
        feed = [e for e in plans["feed"] if e["x"] not in (2.5, 3.5, 4.5)]
        feed += [{"item": "underground-belt", "x": 4.5, "y": 2.5, "dir": "west", "ug": "input"},
                 {"item": "underground-belt", "x": 2.5, "y": 2.5, "dir": "west", "ug": "output"}]
        plans["feed"] = feed
        out = P.analyse(plans, ore_at=lambda x, y: "coal")
        self.assertIn("mine", out["plans"])

    def test_game_undergrounds_are_paired_along_their_line(self):
        rows = [("underground-belt", "underground-belt", 4.5, 2.5, 12), ("underground-belt", "underground-belt", 2.5, 2.5, 12)]
        con = mock.Mock()
        con.execute.return_value.fetchall.return_value = rows
        got = {e["x"]: e["ug"] for e in P.world_entities(con)}
        self.assertEqual(got, {4.5: "input", 2.5: "output"})


class Alarm(unittest.TestCase):
    def fake(self, used, cap):
        w = mock.Mock(spec=["rate"])
        w.rate = lambda key, s=0: {"power:used_kw": used, "power:capacity_kw": cap}[key]
        return w

    def chains(self, no_fuel):
        return {"chains": [{"boilers": 10, "at": [0, 0], "plans": ["mine"], "missing": 1, "broken": ["mine"],
                            "lost": [["small-electric-pole", 5.5, 0.5]], "no_fuel": no_fuel, "drills": 12,
                            "dark": {"mine": 12}, "dry": {}}]}

    def test_brownout_names_the_broken_link(self):
        got = P.alarm(self.chains(8), self.fake(5000, 54000), note=False)
        self.assertIn("mine missing 1 critical entities", got["text"])
        self.assertIn("12 coal drills", got["text"])
        self.assertEqual(got["fix"], "mine")
        self.assertIn("bin/build run plans/mine.json", got["command"])

    def test_no_alarm_while_power_is_used_or_boilers_burn(self):
        self.assertIsNone(P.alarm(self.chains(8), self.fake(40000, 54000), note=False))
        self.assertIsNone(P.alarm(self.chains(1), self.fake(5000, 54000), note=False))


class Scheduler(unittest.TestCase):
    def test_urgent_plans_get_a_builder_before_the_rounding(self):
        w = world()
        plans = {f"p{i:02d}": plan(w, {}, f"p{i:02d}", ents("iron-chest", 5, y0=10 * i)) for i in range(20)}
        weights = {n: 1.0 for n in plans}
        out = schedule.allocate(plans, weights, {"iron-chest": 1000}, builders=8, first=["p19"])
        self.assertEqual(out["builders"].get("p19"), 1)
        self.assertEqual(sum(out["builders"].values()), 8)
        plain = schedule.allocate(plans, weights, {"iron-chest": 1000}, builders=8)
        self.assertNotIn("p19", plain["builders"])


class Order(Files):
    def test_a_power_critical_repair_heads_the_order(self):
        w = world()
        g = {"a": {"class": "supply"}, "b": {"class": "supply"}}
        b_ents = ents("iron-chest", 20, y0=10)
        w.ent.update({schedule.key(e["x"], e["y"]): "iron-chest" for e in b_ents[:19]})
        plans = {"a": plan(w, g, "a", ents("iron-chest", 20)), "b": plan(w, g, "b", b_ents)}
        with mock.patch.object(schedule, "power_repairs", return_value={"b": 1}):
            a = self.assess(w, g, plans)
        self.assertEqual(a["urgent"][0], "b")
        self.assertIn("power-critical", a["reasons"]["b"])
        with mock.patch.object(schedule, "power_repairs", return_value={}):
            self.assertNotIn("b", self.assess(w, g, plans)["urgent"])


class Casualty(unittest.TestCase):
    def test_a_power_critical_repair_is_not_barred(self):
        state = {"plans": {"coal-nw-mine": {"trips": 1, "tripped": 0, "until": 10 ** 12, "deaths": 9, "walk": 0,
                                            "site": 9, "by": {"big-spitter": 9}, "at": [0, 0]}}}
        with mock.patch.object(P, "broken", return_value={}):
            self.assertIn("casualty breaker", casualty.barred("coal-nw-mine", 1.0, state))
        with mock.patch.object(P, "broken", return_value={"coal-nw-mine": 3}):
            self.assertIsNone(casualty.barred("coal-nw-mine", 1.0, state))


class Wire(unittest.TestCase):
    def test_wiring_to_a_standing_pole_of_another_kind_lays_nothing_on_it(self):
        from agent.layout import Plan
        from .fakes import FakeWorld, Sandbox
        with Sandbox(FakeWorld(solid={(2, 0): "small-electric-pole"})):
            p = Plan("t")
            p.wire((0, 0), (2, 0), reach=9, item="medium-electric-pole")
            self.assertEqual(p.problems, [])
            self.assertEqual([(e["item"], e["x"]) for e in p.entities], [("medium-electric-pole", 0.5)])

    def test_a_hop_beyond_the_small_pole_s_reach_still_gets_its_pole(self):
        from agent.layout import Plan
        from .fakes import FakeWorld, Sandbox
        with Sandbox(FakeWorld(solid={(9, 0): "small-electric-pole"})):
            p = Plan("t")
            p.wire((0, 0), (9, 0), reach=9, item="medium-electric-pole")
            self.assertEqual(len(p.entities), 2)


class HomeCoal(unittest.TestCase):
    def test_only_coal_under_live_drills_counts(self):
        ore = {(x, y): 100 for x in range(0, 20) for y in range(0, 5)}
        drills = [(2.5, 2.5, "working"), (7.5, 2.5, "no_minable_resources"), (30.5, 2.5, "working")]
        coal, live, dry = power2.reach(drills, (0, 0, 40, 10), ore)
        self.assertEqual((coal, live, dry), (2500, 1, 2))


if __name__ == "__main__":
    unittest.main()
