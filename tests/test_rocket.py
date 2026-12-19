"""agent/rocket.py, the endgame: stage, kit accounting, launch gating, the director's pass.
Nothing here talks to the game: the snapshot is a dictionary and the runner is a recorder."""
import unittest
from collections import Counter
from unittest import mock

from agent import build, rocket

RECIPES = {
    "rocket-silo": {"in": {"steel-plate": 1000, "processing-unit": 200, "electric-engine-unit": 200,
                           "pipe": 100, "concrete": 1000}, "out": 1},
    "concrete": {"in": {"iron-ore": 1, "stone-brick": 5}, "out": 10},
    "electric-engine-unit": {"in": {"electronic-circuit": 2, "engine-unit": 1}, "out": 1},
    "engine-unit": {"in": {"steel-plate": 1, "iron-gear-wheel": 1, "pipe": 2}, "out": 1},
    "pipe": {"in": {"iron-plate": 1}, "out": 1},
    "iron-gear-wheel": {"in": {"iron-plate": 2}, "out": 1},
}
FULL = {("iron-gear-wheel", "iron-plate"): 400, ("engine-unit", "steel-plate"): 200, ("pipe", "iron-plate"): 500,
        ("electric-engine-unit", "electronic-circuit"): 400, ("rocket-silo", "steel-plate"): 1000,
        ("rocket-silo", "processing-unit"): 200, ("concrete", "stone-brick"): 500, ("concrete", "iron-ore"): 100}
STACK = {"iron-plate": 100, "steel-plate": 100, "electronic-circuit": 200, "processing-unit": 100,
         "stone-brick": 100, "iron-ore": 50}


def snap(**over):
    """A snapshot as rocket.snapshot() returns it: nothing built, nothing researched."""
    base = {"tick": 1, "launched": 0, "finished": False, "module": rocket.ENDGAME, "slots": 80,
            "tech": {"rocket-silo": False, "productivity-module": False, "circuit-network": False},
            "buffers": {i: False for i in rocket.PARTS_ITEMS}, "feeds": [], "kit": [], "kit_out": False,
            "sat_chest": False, "pad": False, "stack": dict(STACK), "silo": None}
    base.update(over)
    return rocket.tidy(base)


def kit_machines(**items):
    """The six kit machines, each holding items[recipe] (a dict)."""
    return [{"x": i, "y": 0, "recipe": r, "crafting": False, "items": items.get(r.replace("-", "_"), {})}
            for i, r in enumerate(rocket.KIT_ORDER)]


def silo(status="building_rocket", parts=0, **over):
    s = {"status": status, "parts": parts, "need": 100, "machine": "working", "input": {}, "modules": {},
         "slots": 4, "cargo": {}, "auto": False}
    s.update(over)
    return s


class Sites(unittest.TestCase):
    def test_sites_match_the_plan_files(self):
        """The constants the endgame reads the game at are the positions in the saved plans."""
        import json
        here = rocket.sites()
        def plan(name):
            path = rocket.PLANS / f"{name}.json"
            if not path.exists():
                self.skipTest(f"{name} is not generated")
            return json.loads(path.read_text(encoding="utf-8"))["entities"]
        kit = plan("rocket-kit")
        held = {(e["x"], e["y"]): e["holds"] for e in kit if e.get("holds")}
        self.assertEqual(held, {tuple(f["chest"]): f["item"] for f in here["feeds"]})
        plain = [(e["x"], e["y"]) for e in kit if e["item"] == "iron-chest" and not e.get("holds")]
        self.assertEqual(plain, [tuple(here["kit_out"])])
        box = here["kit_box"]
        for e in kit:
            if e.get("recipe") in rocket.KIT_ORDER:
                self.assertTrue(box[0] < e["x"] < box[2] and box[1] < e["y"] < box[3], e)
        silo_plan = plan("rocket-silo")
        self.assertIn(tuple(here["silo"]), [(e["x"], e["y"]) for e in silo_plan if e["item"] == "rocket-silo"])
        chests = sorted((e["x"], e["y"]) for e in silo_plan if e["item"] == "steel-chest")
        self.assertEqual(chests, sorted(tuple(c) for c in here["buffers"].values()))
        sat = plan("rocket-satellite")
        self.assertIn(tuple(here["sat_chest"]), [(e["x"], e["y"]) for e in sat if e["item"] == "iron-chest" and not e.get("holds")])
        self.assertIn(tuple(here["sat_machine"]), [(e["x"], e["y"]) for e in sat if e.get("recipe") == "satellite"])
        pad = plan("rocket-pad")
        self.assertIn(tuple(here["pad"]), [(e["x"], e["y"]) for e in pad if e["item"] == "cargo-landing-pad"])

    def test_the_pad_is_on_the_two_tile_grid(self):
        self.assertEqual((rocket.PAD[0] % 2, rocket.PAD[1] % 2), (0, 0))

    def test_feed_amounts_are_one_silo(self):
        need = rocket.kit_needs(Counter(), {}, RECIPES)
        self.assertEqual(need, FULL)
        self.assertEqual({(f["recipe"], f["item"]): f["amount"] for f in rocket.sites()["feeds"]}, FULL)


class KitAccounting(unittest.TestCase):
    def needs(self, s):
        return rocket.kit_needs(*rocket.kit_census(s, recipes=RECIPES), RECIPES)

    def test_nothing_delivered(self):
        self.assertEqual(self.needs(snap(kit=kit_machines())), FULL)

    def test_chest_stock_is_taken_off_at_its_own_machine(self):
        feeds = [False] * 8
        feeds[0] = {"iron-plate": 150}     # the gear chest
        feeds[2] = {"iron-plate": 500}     # the pipe chest: full
        need = self.needs(snap(kit=kit_machines(), feeds=feeds))
        self.assertEqual(need[("iron-gear-wheel", "iron-plate")], 250)
        self.assertNotIn(("pipe", "iron-plate"), need)

    def test_intermediates_made_reduce_the_raw_need(self):
        # 200 electric engines and all concrete exist: no gears, engine steel, circuits, bricks.
        s = snap(kit=kit_machines(rocket_silo={"electric-engine-unit": 200, "concrete": 1000}))
        need = self.needs(s)
        self.assertEqual(need, {("pipe", "iron-plate"): 100, ("rocket-silo", "steel-plate"): 1000,
                                ("rocket-silo", "processing-unit"): 200})

    def test_half_way(self):
        # 50 engines made, 30 gears and 100 pipes waiting, 100 iron in the gear machine.
        s = snap(kit=kit_machines(electric_engine_unit={"engine-unit": 50},
                                  engine_unit={"iron-gear-wheel": 30, "pipe": 100},
                                  iron_gear_wheel={"iron-plate": 100}))
        need = self.needs(s)
        self.assertEqual(need[("engine-unit", "steel-plate")], 150)          # 150 engines to go
        self.assertEqual(need[("iron-gear-wheel", "iron-plate")], 2 * 120 - 100)
        self.assertEqual(need[("pipe", "iron-plate")], 100 + 2 * 150 - 100)
        self.assertEqual(need[("electric-engine-unit", "electronic-circuit")], 400)

    def test_a_craft_under_way_counts_as_its_product(self):
        machines = kit_machines()
        machines[1]["crafting"] = True      # concrete: one run of 10 is in the machine
        need = self.needs(snap(kit=machines))
        self.assertEqual(need[("concrete", "stone-brick")], 495)
        self.assertEqual(need[("concrete", "iron-ore")], 99)

    def test_silo_made_or_standing_needs_nothing(self):
        self.assertEqual(self.needs(snap(kit=kit_machines(), kit_out={"rocket-silo": 1})), {})
        self.assertEqual(self.needs(snap(kit=kit_machines(), silo=silo())), {})
        self.assertEqual(self.needs(snap(kit=kit_machines(rocket_silo={"rocket-silo": 1}))), {})

    def test_orders_take_from_depots_then_from_the_buffer_and_stop_at_a_full_inventory(self):
        stock = build.Stock({"stock": [{"iron-plate": 300, "steel-plate": 5000}, {"iron-plate": 2000, "stone-brick": 100}],
                             "recipes": {}})
        s = snap(kit=kit_machines(), buffers={"processing-unit": {"processing-unit": 120}}, slots=30)
        with mock.patch.object(build, "DEPOTS", [{"chest": [1.5, 1.5], "stand": [1.5, 3.5]}, {"chest": [9.5, 1.5], "stand": [9.5, 3.5]}]):
            cmds, carried, short = rocket.kit_orders(FULL, s, stock)
        self.assertEqual(carried["iron-plate"], 900)
        self.assertEqual(carried["steel-plate"], 1200)
        self.assertEqual(carried["processing-unit"], 120)          # all the buffer has
        self.assertEqual(short["processing-unit"], 80)
        self.assertEqual(short["electronic-circuit"], 400)          # none anywhere
        self.assertLessEqual(sum(-(-n // STACK[i]) for i, n in carried.items()), 25)   # 30 slots less 5 spare
        self.assertEqual(stock.chests[0]["iron-plate"], 0)          # reserved: the builders do not count on it
        takes = [c for c in cmds if c["type"] == "take"]
        self.assertEqual(sum(c["count"] for c in takes if c["item"] == "iron-plate"), 900)
        puts = {(c["x"], c["y"]): (c["item"], c["count"]) for c in cmds if c["type"] == "put"}
        feeds = rocket.sites()["feeds"]
        self.assertEqual(puts[tuple(feeds[0]["chest"])], ("iron-plate", 400))
        self.assertEqual(puts[tuple(feeds[4]["chest"])], ("steel-plate", 1000))
        self.assertTrue(all(c["type"] in ("walk", "take", "put") for c in cmds))    # only commands crew.lua knows
        order = [c["type"] for c in cmds]
        self.assertLess(max(i for i, t in enumerate(order) if t == "take"), min(i for i, t in enumerate(order) if t == "put"))

    def test_nothing_in_stock_sends_nobody(self):
        stock = build.Stock({"stock": [{}], "recipes": {}})
        cmds, carried, short = rocket.kit_orders(FULL, snap(kit=kit_machines()), stock)
        self.assertEqual((cmds, sum(carried.values())), ([], 0))
        self.assertEqual(short["steel-plate"], 1200)


class Stage(unittest.TestCase):
    def name(self, s):
        return rocket.stage(s)[0]

    def test_the_whole_sequence(self):
        done = {"rocket-silo": True}
        steps = [
            (snap(), "research"),
            (snap(tech=done), "kit-build"),
            (snap(tech=done, kit=kit_machines()[:4]), "kit-build"),
            (snap(tech=done, kit=kit_machines()), "kit"),
            (snap(tech=done, kit=kit_machines(), kit_out={"rocket-silo": 1}), "place"),
            (snap(tech=done, kit=kit_machines(), silo=silo(parts=0)), "parts"),
            (snap(tech=done, silo=silo(parts=99)), "parts"),
            (snap(tech=done, silo=silo("create_rocket", 0)), "rising"),
            (snap(tech=done, silo=silo("arms_advance", 0)), "rising"),
            (snap(tech=done, silo=silo("rocket_ready", 0)), "ready"),
            (snap(tech=done, silo=silo("launch_started", 0)), "launching"),
            (snap(tech=done, silo=silo("rocket_flying", 0)), "launching"),
            (snap(tech=done, silo=silo(parts=0), launched=1, finished=True), "won"),
            (snap(tech=done, silo=silo(parts=40), launched=1), "parts"),
            (snap(tech=done, silo=silo("rocket_ready"), launched=1), "ready"),
        ]
        for s, want in steps:
            self.assertEqual(self.name(s), want, rocket.stage(s))

    def test_every_silo_status_of_the_game_has_a_stage(self):
        for status in ("building_rocket", "create_rocket", "lights_blinking_open", "doors_opening", "doors_opened",
                       "rocket_rising", "arms_advance", "rocket_ready", "launch_starting", "engine_starting",
                       "arms_retract", "rocket_flying", "lights_blinking_close", "doors_closing", "launch_started"):
            self.assertIn(self.name(snap(silo=silo(status))), ("parts", "rising", "ready", "launching"))

    def test_status_text_never_fails(self):
        for s in (snap(), snap(kit=kit_machines(), feeds=[{"iron-plate": 5}] + [False] * 7),
                  snap(silo=silo("rocket_ready", cargo={"satellite": 1}), launched=2, pad={"space-science-pack": 1000})):
            with mock.patch.object(rocket, "kit_recipes", lambda: RECIPES):
                lines = rocket.status_text(s, {"すばる": {"x": 1, "y": 2, "queued": 0, "error": "put: too far"}})
            self.assertTrue(lines[0].startswith("stage: "))
            self.assertIn("ERROR put: too far", "\n".join(lines))
        self.assertIn("READY TO LAUNCH", "\n".join(rocket.status_text(snap(silo=silo("rocket_ready")))))
        self.assertIn("100 more parts", "\n".join(rocket.status_text(snap(
            buffers={"low-density-structure": {"low-density-structure": 1000}, "processing-unit": {"processing-unit": 1500},
                     "rocket-fuel": {"rocket-fuel": 990}}, silo=silo(input={"rocket-fuel": 10})))))


class LaunchGate(unittest.TestCase):
    def test_no_silo_or_not_ready(self):
        self.assertFalse(rocket.launch_gate(snap())[0])
        for status in ("building_rocket", "arms_advance", "launch_starting", "rocket_flying"):
            ok, why = rocket.launch_gate(snap(silo=silo(status, 100)))
            self.assertFalse(ok)
            self.assertIn(status, why)

    def test_first_launch_goes_empty(self):
        self.assertTrue(rocket.launch_gate(snap(silo=silo("rocket_ready")))[0])

    def test_later_launches_need_a_satellite(self):
        s = snap(silo=silo("rocket_ready"), launched=1, pad={})
        self.assertFalse(rocket.launch_gate(s)[0])
        self.assertTrue(rocket.launch_gate(s, empty=True)[0])
        s = snap(silo=silo("rocket_ready", cargo={"satellite": 1}), launched=1, pad={})
        self.assertTrue(rocket.launch_gate(s)[0])

    def test_a_satellite_needs_a_landing_pad(self):
        s = snap(silo=silo("rocket_ready", cargo={"satellite": 1}), launched=1, pad=False)
        ok, why = rocket.launch_gate(s)
        self.assertFalse(ok)
        self.assertIn("landing pad", why)
        self.assertTrue(rocket.launch_gate(s, force=True)[0])


class Decide(unittest.TestCase):
    def actions(self, s, workers=None, state=None, now=1000.0, hold=False):
        state = {"recipes": RECIPES} if state is None else state
        return [a for a, _ in rocket.decide(s, workers or {}, state, now, hold)]

    def test_nothing_before_the_kit_stands(self):
        self.assertEqual(self.actions(snap()), [])
        self.assertEqual(self.actions(snap(tech={"rocket-silo": True})), [])

    def test_kit_runs_are_spaced_and_need_a_free_runner(self):
        s = snap(tech={"rocket-silo": True}, kit=kit_machines())
        state = {"recipes": RECIPES}
        self.assertEqual(self.actions(s, state=state, now=1000), ["kit"])
        self.assertEqual(self.actions(s, state=state, now=1100), [])
        self.assertEqual(self.actions(s, state=state, now=1000 + rocket.KIT_EVERY), ["kit"])
        both = {n: {} for n in rocket.RUNNERS}
        self.assertEqual(self.actions(s, workers=both), [])

    def test_place_then_fit_then_launch(self):
        done = {"rocket-silo": True, "productivity-module": True}
        self.assertEqual(self.actions(snap(tech=done, kit=kit_machines(), kit_out={"rocket-silo": 1})), ["silo"])
        self.assertEqual(self.actions(snap(tech=done, silo=silo(parts=3))), ["fit"])
        self.assertEqual(self.actions(snap(tech=done, silo=silo(parts=3, modules={"productivity-module": 4}))), [])
        self.assertEqual(self.actions(snap(tech={"rocket-silo": True}, silo=silo(parts=3))), [])   # no module research
        self.assertEqual(self.actions(snap(tech=done, silo=silo("rocket_ready"))), ["launch"])

    def test_hold_stops_only_the_launch(self):
        self.assertEqual(self.actions(snap(silo=silo("rocket_ready")), hold=True), [])
        s = snap(tech={"rocket-silo": True}, kit=kit_machines())
        self.assertEqual(self.actions(s, hold=True), ["kit"])

    def test_no_empty_launch_after_the_first(self):
        self.assertEqual(self.actions(snap(silo=silo("rocket_ready"), launched=1)), [])

    def test_stage_two_satellites(self):
        sat = {"recipe": "satellite", "items": {}}
        s = snap(silo=silo("rocket_ready"), launched=1, satellite=sat, pad={}, sat_chest={"satellite": 1})
        state = {"recipes": RECIPES}
        self.assertEqual(self.actions(s, state=state, now=1000), ["auto"])           # the inserter gets its chance
        s["silo"]["auto"] = True
        self.assertEqual(self.actions(s, state=state, now=1060), [])
        self.assertEqual(self.actions(s, state=state, now=1000 + rocket.SAT_EVERY), ["satellite"])
        loaded = snap(silo=silo("rocket_ready", cargo={"satellite": 1}, auto=True), launched=1, satellite=sat, pad={})
        self.assertEqual(self.actions(loaded, state=state, now=2000), ["launch"])
        nopad = snap(silo=silo("rocket_ready", cargo={"satellite": 1}), launched=1, satellite=sat, pad=False)
        self.assertEqual(self.actions(nopad, now=3000), [])


class Fit(unittest.TestCase):
    ENTS = [{"item": "rocket-silo", "x": 118.5, "y": 37.5, "modules": {"productivity-module": 4}},
            {"item": "pump", "x": 195.5, "y": 51.0, "wire": {"to": [188.5, 53.5], "color": "red"},
             "condition": {"signal": "light-oil", "comparator": ">", "constant": 20000}}]

    def kit(self, **stock):
        recipes = {"productivity-module": {"enabled": True, "categories": ["crafting"], "makes": 1,
                                           "ingredients": [["advanced-circuit", 5], ["electronic-circuit", 5]]}}
        return build.Kit(build.Stock({"stock": [stock], "recipes": recipes}))

    def test_modules_wire_and_condition(self):
        info = {"circuits": True, "entities": [{"exists": True, "half": 4.5, "slots": 4, "modules": {"productivity-module": 1}},
                                              {"exists": True, "half": 1, "other": True, "wired": False, "condition": False}]}
        kit = self.kit(**{"productivity-module": 10})
        cmds, notes = rocket.fit_orders(self.ENTS, info, kit)
        self.assertEqual(notes, [])
        self.assertEqual(kit.takes[(0, "productivity-module")], 3)        # one is in already
        self.assertEqual([c["type"] for c in cmds], ["walk", "wait", "walk", "wait", "wait"])
        self.assertEqual(cmds[0]["radius"], 7.5)                           # outside the 9x9 silo
        does = [c["endgame"] for c in cmds if c["type"] == "wait"]
        self.assertEqual(does[0], {"do": "modules", "x": 118.5, "y": 37.5, "item": "productivity-module", "count": 4})
        self.assertEqual((does[1]["do"], does[1]["to"]), ("wire", [188.5, 53.5]))
        self.assertEqual((does[2]["do"], does[2]["signal"], does[2]["constant"]), ("condition", "light-oil", 20000))

    def test_nothing_to_do_when_fitted(self):
        info = {"circuits": True, "entities": [{"exists": True, "slots": 4, "modules": {"productivity-module": 4}},
                                              {"exists": True, "other": True, "wired": True, "condition": True}]}
        self.assertEqual(rocket.fit_orders(self.ENTS, info, self.kit()), ([], []))

    def test_what_cannot_be_done_is_said(self):
        info = {"circuits": False, "entities": [{"exists": True, "slots": 4, "modules": {}}, {"exists": True, "other": True}]}
        cmds, notes = rocket.fit_orders(self.ENTS, info, self.kit())
        self.assertEqual(cmds, [])
        self.assertEqual(len(notes), 3)
        self.assertIn("short of", notes[0])
        self.assertIn("circuit-network", notes[1])
        info = {"circuits": True, "entities": [{"exists": False}, {"exists": False}]}
        cmds, notes = rocket.fit_orders(self.ENTS, info, self.kit())
        self.assertEqual((cmds, len(notes)), ([], 2))


class Tick(unittest.TestCase):
    """The director's pass, from an empty map to the victory, against a scripted game."""

    def run_tick(self, s, state, now, workers=None, hold=False):
        calls = []
        def record(name):
            return lambda *a, **k: calls.append(name) or f"{name}: done"
        patches = [mock.patch.object(rocket, "snapshot", lambda: s),
                   mock.patch.object(rocket, "kit_recipes", lambda: RECIPES),
                   mock.patch("agent.crew.status", lambda: workers or {}),
                   mock.patch.object(rocket, "hold_file", lambda: mock.Mock(exists=lambda: hold))]
        patches += [mock.patch.object(rocket, f"do_{n}", record(n)) for n in ("kit", "silo", "fit", "auto", "satellite", "launch")]
        for p in patches:
            p.start()
        try:
            lines = rocket.tick(state, now=now)
        finally:
            for p in reversed(patches):
                p.stop()
        return calls, lines

    def test_from_nothing_to_victory(self):
        done = {"rocket-silo": True, "productivity-module": True}
        state = {}
        script = [
            (snap(), [], "research"),
            (snap(tech=done), [], "kit-build"),
            (snap(tech=done, kit=kit_machines()), ["kit"], "kit"),
            (snap(tech=done, kit=kit_machines()), [], None),                       # a minute later: too soon again
            (snap(tech=done, kit=kit_machines(), kit_out={"rocket-silo": 1}), ["silo"], "place"),
            (snap(tech=done, kit=kit_machines(), silo=silo(parts=0)), ["fit"], "parts"),
            (snap(tech=done, silo=silo(parts=60, modules={"productivity-module": 4})), [], None),
            (snap(tech=done, silo=silo("doors_opening", modules={"productivity-module": 4})), [], "rising"),
            (snap(tech=done, silo=silo("rocket_ready", modules={"productivity-module": 4})), ["launch"], "ready"),
            (snap(tech=done, silo=silo("rocket_flying")), [], "launching"),
            (snap(tech=done, silo=silo(parts=0), launched=1, finished=True), [], "won"),
            (snap(tech=done, silo=silo("rocket_ready"), launched=1, finished=True), [], "ready"),   # no second empty launch
        ]
        for minute, (s, want, logged) in enumerate(script):
            calls, lines = self.run_tick(s, state, now=1000 + 60 * minute)
            self.assertEqual(calls, want, (minute, lines))
            if logged:
                self.assertTrue(lines and lines[0].startswith(logged + ":"), (minute, lines))
            else:
                self.assertEqual([l for l in lines if not l.endswith(": done")], [], minute)

    def test_hold_keeps_the_rocket_on_the_ground(self):
        calls, _ = self.run_tick(snap(silo=silo("rocket_ready")), {}, 1000, hold=True)
        self.assertEqual(calls, [])

    def test_a_failing_action_is_logged_and_the_pass_goes_on(self):
        s = snap(tech={"rocket-silo": True}, kit=kit_machines())
        with mock.patch.object(rocket, "snapshot", lambda: s), mock.patch.object(rocket, "kit_recipes", lambda: RECIPES), \
                mock.patch("agent.crew.status", lambda: {}), \
                mock.patch.object(rocket, "do_kit", mock.Mock(side_effect=SystemExit("not enough free builder names"))):
            lines = rocket.tick({}, now=1000)
        self.assertIn("kit failed: not enough free builder names", lines)

    def test_launch_refuses_before_asking_the_game(self):
        with mock.patch("agent.crew.call", mock.Mock(side_effect=AssertionError("must not be called"))):
            with self.assertRaises(SystemExit) as stop:
                rocket.do_launch(snap(silo=silo(parts=50)))
        self.assertIn("not ready", str(stop.exception))

    def test_launch_calls_the_silo_once(self):
        s = snap(silo=silo("rocket_ready"))
        call = mock.Mock(return_value="launched")
        with mock.patch("agent.crew.call", call), mock.patch.object(rocket, "ensure_loaded", lambda *a: True):
            text = rocket.do_launch(s, wait=0)
        x, y = rocket.sites()["silo"]
        call.assert_called_once_with("launch", x, y, module="endgame")
        self.assertIn("ordered", text)
        with mock.patch("agent.crew.call", mock.Mock(return_value="refused")), mock.patch.object(rocket, "ensure_loaded", lambda *a: True):
            with self.assertRaises(SystemExit):
                rocket.do_launch(s, wait=0)


if __name__ == "__main__":
    unittest.main()
