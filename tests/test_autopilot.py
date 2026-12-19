"""agent/autopilot.py: the queue merge with the operator's pins, the self-heal table, the
littered-spot fix, the managed assault campaign; agent/build.py: inserters after what they feed;
agent/watchdog.py: reading the client's log. Nothing talks to the game or leaves the sandbox."""
import json
import time
import unittest
from unittest import mock

from agent import attention, autopilot, build, director, schedule, watchdog

from .fakes import FakeWorld, Sandbox
from .test_director import sandbox_autopilot


class Merge(unittest.TestCase):
    order = ["keep-a", "steel-1", "oil-east", "blue-pipe"]

    def test_no_pins_is_the_schedulers_order(self):
        self.assertEqual(autopilot.merge(self.order), self.order)

    def test_first_goes_first_in_the_operators_order(self):
        out = autopilot.merge(self.order, {"first": ["blue-pipe", "oil-east"]})
        self.assertEqual(out, ["blue-pipe", "oil-east", "keep-a", "steel-1"])

    def test_a_pinned_plan_is_queued_even_when_the_scheduler_left_it_out(self):
        out = autopilot.merge(self.order, {"first": ["ring-n"]}, known={"ring-n", *self.order})
        self.assertEqual(out[0], "ring-n")

    def test_a_pin_without_a_plan_file_is_ignored(self):
        out = autopilot.merge(self.order, {"first": ["typo"], "after": {"steel-1": ["typo-2"]}}, known=set(self.order))
        self.assertEqual(out, self.order)

    def test_hold_wins_over_everything(self):
        out = autopilot.merge(self.order, {"first": ["oil-east"], "hold": ["oil-east", "blue-pipe"]}, forced=["blue-pipe"])
        self.assertEqual(out, ["keep-a", "steel-1"])

    def test_after_places_plans_behind_their_anchor(self):
        out = autopilot.merge(self.order, {"after": {"steel-1": ["ring-n", "blue-pipe"]}})
        self.assertEqual(out, ["keep-a", "steel-1", "ring-n", "blue-pipe", "oil-east"])

    def test_after_an_anchor_that_is_not_queued_goes_last(self):
        out = autopilot.merge(self.order, {"after": {"nowhere": ["ring-n"]}})
        self.assertEqual(out, self.order + ["ring-n"])

    def test_forced_plans_follow_the_pinned_ones_and_dropped_stay_out(self):
        out = autopilot.merge(self.order, {"first": ["oil-east"]}, forced=["defense-auto-03", "oil-east"], dropped=["blue-pipe"])
        self.assertEqual(out, ["oil-east", "defense-auto-03", "keep-a", "steel-1"])

    def test_no_plan_twice(self):
        out = autopilot.merge(self.order, {"first": ["steel-1", "steel-1"], "after": {"keep-a": ["steel-1", "x", "x"]}}, forced=["steel-1"])
        self.assertEqual(len(out), len(set(out)))


class Pins(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(FakeWorld()).__enter__()
        self.patches = sandbox_autopilot(self.box.root)
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.box.__exit__(None, None, None)

    def test_no_file_no_pins(self):
        self.assertEqual(autopilot.read_pins(), {})

    def test_a_broken_file_means_hands_off(self):
        autopilot.PINS.write_text("{first: [")
        pins = autopilot.read_pins()
        self.assertTrue(pins["manual"])
        self.assertIn("_error", pins)

    def test_force_and_drop_are_remembered(self):
        autopilot.force("defense-auto-01", "5 enemies")
        autopilot.drop("defense-9")
        autopilot.drop("defense-auto-01")
        forced, dropped = autopilot._forced()
        self.assertEqual(forced, {})
        self.assertEqual(set(dropped), {"defense-9", "defense-auto-01"})

    def test_wanted_takes_pins_and_forced_plans_without_the_queue(self):
        autopilot.force("defense-auto-02", "enemies")
        autopilot.force("power2-x", "the plant has room", urgent=False)
        w = autopilot.wanted({"first": ["steel-tap", "red-science"], "after": {"a": ["robots-1"]}, "hold": ["red-science"]})
        self.assertEqual(w["urgent"], ["steel-tap", "defense-auto-02"])   # pinned first, then urgent forced; held never
        self.assertEqual(w["admit"], {"steel-tap", "red-science", "robots-1", "defense-auto-02", "power2-x"})
        self.assertEqual(w["hold"], {"red-science"})
        self.assertEqual(autopilot.wanted({}, now=10 ** 12)["admit"], set())   # forced plans run out

    def test_attention_items_come_and_go(self):
        self.assertTrue(attention.note("director", "build:x", "x cannot be placed", "bin/build check plans/x.json --partial"))
        self.assertFalse(attention.note("director", "build:x", "x cannot be placed", "bin/build check plans/x.json --partial"))
        attention.note("watchdog", "client", "down", "bin/up")
        self.assertEqual(len(attention.items()), 2)
        attention.clear("director", prefix="build:")
        self.assertEqual([i["source"] for i in attention.items()], ["watchdog"])


class HealTable(unittest.TestCase):
    def test_every_generator_command_exists(self):
        for _, command, _ in autopilot.GENERATORS:
            self.assertTrue((autopilot.ROOT / command[0]).exists(), command[0])

    def test_commands(self):
        cases = {"iron-1": "bin/plan iron-1 -q", "mine-iron-3": "bin/mining mine-iron-3 -q", "steel-2": "bin/smelting steel-2 -q",
                 "blue-engine": "bin/blue all -q", "purple-pack": "bin/late stage1 -q", "late2-labs": "bin/late stage2 -q",
                 "oil-refinery-2": "bin/oil2 oil-refinery-2 -q", "oil2-plastic": "bin/oil2 oil2-plastic -q",
                 "oil-chemistry": "bin/oil oil-refinery -q", "oil-east": "bin/oil oil-east -q", "oil-west": "bin/oil-west -q",
                 "rocket-silo": "bin/rocket stage1 -q", "rocket-pad": "bin/rocket stage2 -q", "power-4": "bin/power power-4 -q",
                 "east-iron-2": "bin/outposts east-iron-2 -q", "coal-2-rest": "bin/outposts coal-2-rest -q",
                 "defense-g-oil-west": "bin/defense guard oil-west", "defense-2-factory": "bin/defense defense-2-factory -q"}
        for name, want in cases.items():
            self.assertEqual(" ".join(autopilot.generator(name)[0]), want, name)

    def test_plans_without_a_generator(self):
        for name in ("defense-auto-07", "defense-ring-n", "radar-1", "v2-green", "something-new"):
            self.assertIsNone(autopilot.generator(name), name)

    def test_the_group_names_the_files_a_command_rewrites(self):
        import re
        group = autopilot.generator("rocket-silo")[1]
        self.assertTrue(re.fullmatch(group, "rocket-smelt"))
        self.assertFalse(re.fullmatch(group, "rocket-pad"))
        self.assertTrue(re.fullmatch(autopilot.generator("power-4")[1], "power-4"))
        self.assertFalse(re.fullmatch(autopilot.generator("power-4")[1], "power-5"))

    def test_what_regeneration_can_fix(self):
        self.assertTrue(autopilot.healable("cannot build: cannot place transport-belt at 66.5,-84.5 (small-electric-pole)"))
        self.assertTrue(autopilot.healable("cannot build: cannot place pipe at 3.5,4.5 (terrain)"))
        self.assertTrue(autopilot.healable("place: blocked at 76,-65"))
        self.assertFalse(autopilot.healable("craft: cannot craft firearm-magazine"))
        self.assertFalse(autopilot.healable("need 3 steel-plate, but its recipe is not researched"))


TURRETS = [{"item": "transport-belt", "x": 78.5, "y": -64.5, "dir": "north"},
           {"item": "inserter", "x": 77.5, "y": -62.5, "drop": "west"},
           {"item": "gun-turret", "x": 76.0, "y": -63.0},
           {"item": "inserter", "x": 77.5, "y": -64.5, "drop": "west"},
           {"item": "gun-turret", "x": 76.0, "y": -65.0},
           {"item": "inserter", "x": 79.5, "y": -64.5, "drop": "east"},
           {"item": "gun-turret", "x": 81.0, "y": -65.0}]


class Feeders(unittest.TestCase):
    def test_an_inserter_is_placed_after_the_entity_it_drops_onto(self):
        order = build.feeders_after(TURRETS, list(range(len(TURRETS))))
        for ins, turret in ((1, 2), (3, 4), (5, 6)):
            self.assertLess(order.index(turret), order.index(ins))
        self.assertEqual(sorted(order), list(range(len(TURRETS))))

    def test_an_inserter_whose_target_is_not_in_the_round_stays(self):
        self.assertEqual(build.feeders_after(TURRETS, [0, 1, 3]), [0, 1, 3])

    def test_long_handed_reach_and_missing_drop(self):
        self.assertEqual(build.drop_tile({"item": "long-handed-inserter", "x": 0.5, "y": 0.5, "drop": "south"}), (0.5, 2.5))
        self.assertIsNone(build.drop_tile({"item": "inserter", "x": 0.5, "y": 0.5}))
        self.assertIsNone(build.drop_tile({"item": "gun-turret", "x": 1, "y": 1, "drop": "south"}))

    def test_the_littered_spot_names_its_inserter(self):
        inserters, spots = autopilot.littered(TURRETS, 76, -65)
        self.assertEqual([(e["x"], e["y"]) for e in inserters], [(77.5, -64.5)])
        self.assertEqual([(e["x"], e["y"]) for e in spots], [(76.0, -65.0)])

    def test_other_missing_turrets_of_the_plan_are_cleared_in_the_same_trip(self):
        standing = {(76.0, -63.0)}   # the north turret stands; the east one is gone too
        inserters, spots = autopilot.littered(TURRETS, 76, -65, standing)
        self.assertEqual({(e["x"], e["y"]) for e in inserters}, {(77.5, -64.5), (79.5, -64.5)})
        self.assertEqual(len(spots), 2)

    def test_a_blocked_spot_nothing_drops_onto_is_not_this_case(self):
        self.assertEqual(autopilot.littered(TURRETS, 78.5, -64.5), ([], []))


class Healing(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(FakeWorld()).__enter__()
        self.patches = sandbox_autopilot(self.box.root) + [mock.patch.object(autopilot, "_standing", lambda e: None)]
        for p in self.patches:
            p.start()
        self.logged = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.box.__exit__(None, None, None)

    def test_a_littered_spot_sends_a_rescue_worker_and_retries(self):
        self.box.plan_file("defense-1-ne", TURRETS)
        state = {"skip": {"defense-1-ne": time.time() + 600}}
        autopilot.on_failure("defense-1-ne", "place: blocked at 76,-65", False, state, self.logged.append)
        self.assertEqual(len(state["unblock"]), 1)
        sentinel = mock.Mock()
        sentinel.free.return_value = ["まもり"]
        state["sentinel"] = sentinel
        autopilot.unblock({}, state, self.logged.append, set())
        name, cmds, kind = sentinel.send.call_args[0][:3]
        self.assertEqual((name, kind), ("まもり", "unblock"))
        self.assertIn({"type": "unbuild", "x": 77.5, "y": -64.5, "name": "inserter"}, cmds)
        self.assertTrue(any(c["type"] == "pickup" and (c["x"], c["y"]) == (76.0, -65.0) for c in cmds))
        self.assertLess(state["skip"]["defense-1-ne"], time.time() + 120)
        self.assertEqual(state["unblock"], [])

    def test_the_same_spot_is_not_cleared_again_at_once(self):
        self.box.plan_file("defense-1-ne", TURRETS)
        state = {}
        for _ in range(3):
            autopilot.on_failure("defense-1-ne", "place: blocked at 76,-65", False, state, self.logged.append)
        self.assertEqual(len(state["unblock"]), 1)

    def test_an_obstacle_twice_asks_for_regeneration(self):
        state = {}
        sig = "cannot build: cannot place transport-belt at 66.5,-84.5 (small-electric-pole)"
        autopilot.on_failure("defense-2-factory", sig, False, state, self.logged.append)
        self.assertNotIn("heal_wanted", state)
        autopilot.on_failure("defense-2-factory", sig, True, state, self.logged.append)
        self.assertEqual(state["heal_wanted"]["plan"], "defense-2-factory")

    def test_no_generator_goes_to_the_operator(self):
        autopilot.on_failure("radar-1", "cannot build: cannot place radar at 1,1 (tree-01)", True, {}, self.logged.append)
        items = attention.items()
        self.assertEqual(items[0]["id"], "build:radar-1")
        self.assertIn("bin/build check plans/radar-1.json", items[0]["command"])

    def test_failing_again_after_a_regeneration_goes_to_the_operator(self):
        state = {"healed": {"steel-1": time.time() - 60}}
        autopilot.on_failure("steel-1", "cannot build: cannot place pipe at 1,1 (terrain)", True, state, self.logged.append)
        self.assertNotIn("heal_wanted", state)
        self.assertIn("still cannot be placed", attention.items()[0]["text"])

    def test_a_generator_that_fails_puts_the_old_plan_back(self):
        self.box.plan_file("steel-1", [{"item": "pipe", "x": 0.5, "y": 0.5}])
        path = self.box.plans / "steel-1.json"
        before = path.read_text()
        state = {"heal_wanted": {"plan": "steel-1", "sig": "cannot place pipe at 0.5,0.5 (terrain)"}}

        class Proc:
            def __init__(self, *a, **k):
                path.write_text('{"entities": []}')   # the generator's (bad) result

            def poll(self):
                return 1
        with mock.patch("agent.world.scan"), mock.patch.object(autopilot.subprocess, "Popen", Proc):
            autopilot.heal(state, self.logged.append)
            autopilot.heal(state, self.logged.append)
        self.assertEqual(path.read_text(), before)
        self.assertIsNone(state["heal"])
        self.assertIn("regenerating did not help", attention.items()[0]["text"])

    def test_a_good_regeneration_puts_the_plan_back_in_the_rotation(self):
        self.box.plan_file("steel-1", [{"item": "pipe", "x": 0.5, "y": 0.5}, {"item": "pipe", "x": 1.5, "y": 0.5}])
        state = {"heal_wanted": {"plan": "steel-1", "sig": "cannot place pipe at 0.5,0.5 (terrain)"}, "skip": {"steel-1": time.time() + 600}}
        attention.note("director", "build:steel-1", "old")

        class Proc:
            def __init__(self, *a, **k):
                pass

            def poll(self):
                return 0
        with mock.patch("agent.world.scan"), mock.patch.object(autopilot.subprocess, "Popen", Proc), \
                mock.patch.object(build, "prepare", mock.Mock(return_value=({}, {}, [], 0))):
            autopilot.heal(state, self.logged.append)
            autopilot.heal(state, self.logged.append)
        self.assertNotIn("steel-1", state["skip"])
        self.assertEqual(attention.items(), [])
        self.assertTrue(list((self.box.root / "runtime" / "heal").glob("steel-1.*.json")))


class Assault(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(FakeWorld()).__enter__()
        self.patches = sandbox_autopilot(self.box.root) + [mock.patch.object(schedule, "BUDGET", self.box.root / "runtime" / "budget.json")]
        for p in self.patches:
            p.start()
        self.logged = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.box.__exit__(None, None, None)

    def budget(self, go, mode="normal"):
        schedule.BUDGET.write_text(json.dumps({"time": time.time(), "valid_s": 300, "mode": mode,
                                               "allow": {"assault": {"go": go, "why": "test"}}}))

    def nests(self, gap):
        autopilot.NESTS.write_text(json.dumps([{"x": 1, "y": 2, "cloud_gap": gap}]))

    def run_once(self, state, start):
        state.setdefault("assault", {})["check"] = 0
        autopilot.assault(state, self.logged.append, start=start)

    def test_starts_only_with_budget_and_a_nest_in_reach(self):
        start, state = mock.Mock(), {}
        self.budget(True)
        self.nests(5)
        self.run_once(state, start)
        self.budget(False)
        self.nests(1)
        self.run_once(state, start)
        start.assert_not_called()
        self.assertIn("waiting", state["assault"]["state"])
        self.budget(True)
        self.run_once(state, start)
        start.assert_called_once()

    def test_one_at_a_time_and_a_rest_after_it_ends(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        start, state = mock.Mock(return_value=proc), {}
        self.budget(True)
        self.nests(0)
        self.run_once(state, start)
        self.run_once(state, start)
        self.assertEqual(start.call_count, 1)
        autopilot.ASSAULT_LOG.write_text("21:00:00 === NEST (1, 2) IS DEAD (1 cleared in this campaign) ===\n")
        proc.poll.return_value = 0
        self.run_once(state, start)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(state["assault"]["cleared"], 1)
        self.assertIn("resting", state["assault"]["state"])
        self.assertEqual(attention.items(), [])

    def test_a_campaign_that_clears_nothing_is_reported(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        start, state = mock.Mock(return_value=proc), {}
        self.budget(True)
        self.nests(0)
        self.run_once(state, start)
        proc.poll.return_value = 1
        self.run_once(state, start)
        self.assertEqual(attention.items()[0]["id"], "assault")


class Foreman(unittest.TestCase):
    """Several plans at a time (director.foreman)."""

    def setUp(self):
        self.box = Sandbox(FakeWorld()).__enter__()
        self.queue = self.box.root / "config" / "build-queue.json"
        self.patches = sandbox_autopilot(self.box.root) + [
            mock.patch.object(director, "QUEUE", self.queue, create=True), mock.patch.object(director, "ROOT", self.box.root),
            mock.patch.object(director, "LOG", self.box.root / "runtime" / "logs" / "director.log"),
            mock.patch.object(director, "PINS", self.box.root / "config" / "queue-pins.json"),
            mock.patch.object(director, "print", lambda *a, **k: None, create=True),
            mock.patch.object(director, "health", lambda *a, **k: 60.0),
            mock.patch.object(director, "FOREMAN", self.box.root / "runtime" / "foreman.json"),
            mock.patch.object(director, "depot_floor", lambda: {"iron-plate": 300}),
            mock.patch.object(director, "allocation", lambda state, now, room: self.alloc(room)),   # runtime/world.db stays out
            mock.patch("agent.perf.ups_ok", lambda *a, **k: True)]
        for p in self.patches:
            p.start()
        director.cache.pop("pipeline_at", None)
        director.cache.pop("pipeline", None)
        for n in ("a", "b", "c", "d", "e"):
            self.box.plan_file(n, [{"item": "wooden-chest", "x": 0.5, "y": 0.5}])
        self.queue.write_text(json.dumps(["a", "b", "c", "d", "e"]))
        self.names = iter(build.NAMES)
        self.calls = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.box.__exit__(None, None, None)

    def alloc(self, room):
        """schedule.allocation as the foreman gets it: the plans of the list, in its order by weight."""
        names = json.loads(self.queue.read_text())
        return {"builders": {n: room for n in names}, "weights": {n: len(names) - i for i, n in enumerate(names)},
                "urgent": [], "short": {}}

    def prepare(self, path, workers, partial, taken=None, floor=None):
        kit = mock.Mock()
        kit.takes = {(0, "iron-plate"): 100}
        self.calls.append((path.stem, workers, dict(taken or {})))
        return {}, {}, [(list(range(12)), kit, [])] * min(workers, 2), 0

    def start(self, jobs):
        return [next(self.names) for _ in jobs]

    def rounds(self, n, state, status):
        for _ in range(n):
            state["next"] = 0
            with mock.patch.object(build, "prepare", self.prepare), mock.patch.object(build, "start", self.start):
                director.foreman(status, state)
            for name in state["out"]:
                status.setdefault(name, {"doing": "place", "queued": 3})

    def test_every_plan_gets_its_team_in_one_pass(self):
        state, status = {}, {}
        self.rounds(1, state, status)
        self.assertEqual([c[0] for c in self.calls], ["a", "b", "c", "d", "e"])
        self.assertEqual({v["plan"] for v in state["out"].values()}, {"a", "b", "c", "d", "e"})

    def test_the_free_builders_are_shared_between_the_plans(self):
        state, status = {}, {}
        self.rounds(1, state, status)
        self.assertEqual(self.calls[0][1], director.crew_max())   # nothing known: every free builder is offered, arrange takes what it can use

    def test_never_more_builders_than_the_crew(self):
        state, status = {}, {}
        with mock.patch.object(director, "crew_max", lambda: 3):
            self.rounds(4, state, status)
        self.assertLessEqual(len(state["out"]), 3)

    def test_the_second_plan_is_planned_without_what_the_first_team_takes(self):
        state, status = {}, {}
        self.rounds(1, state, status)
        self.assertEqual(self.calls[0][2], {})
        self.assertEqual(self.calls[1][2], {(0, "iron-plate"): 200})

    def test_a_starved_plan_holds_nobody_up_and_is_not_asked_about_every_pass(self):
        def prepare(path, workers, partial, taken=None, floor=None):
            self.calls.append(path.stem)
            if path.stem == "a":
                return {}, {}, [([0], mock.Mock(takes={}), [])], 40   # one entity affordable, 40 wait
            return {}, {}, [(list(range(12)), mock.Mock(takes={}), [])], 0
        state = {}
        with mock.patch.object(build, "prepare", prepare), mock.patch.object(build, "start", self.start):
            director.foreman({}, state)
            state["next"] = 0
            director.foreman({n: {"doing": "place", "queued": 1} for n in state["out"]}, state)
        self.assertEqual(self.calls, ["a", "b", "c", "d", "e"])
        self.assertEqual({v["plan"] for v in state["out"].values()}, {"b", "c", "d", "e"})
        self.assertIn("depot stock", state["build_limit"])

    def test_defence_plans_may_pay_from_the_floor(self):
        floors = {}

        def prepare(path, workers, partial, taken=None, floor=None):
            floors[path.stem] = floor
            return {}, {}, [], 0
        self.box.plan_file("defense-x", [{"item": "wooden-chest", "x": 0.5, "y": 0.5}])
        self.queue.write_text(json.dumps(["a", "defense-x"]))
        with mock.patch.object(build, "prepare", prepare):
            director.foreman({}, {})
        self.assertEqual(floors, {"a": {"iron-plate": 300}, "defense-x": None})

    def test_taken_stock_is_not_planned_twice(self):
        stock = build.Stock({"stock": [{"iron-plate": 100}], "recipes": {}})
        with mock.patch.object(build, "load_plan", lambda p: {"entities": []}), \
                mock.patch.object(build, "survey", lambda plan: {"entities": [], "stock": [{"iron-plate": 100}], "recipes": {}}), \
                mock.patch.object(build, "later_recipes", lambda p: set()), \
                mock.patch.object(build, "arrange", lambda plan, info, s, w, p: (s.chests[0]["iron-plate"], 0)):
            self.assertEqual(build.prepare("x", taken={(0, "iron-plate"): 70, (5, "coal"): 3})[2], 30)
        self.assertEqual(stock.chests[0]["iron-plate"], 100)


class ClientLog(unittest.TestCase):
    def test_states(self):
        joined = "11.4 Info ClientMultiplayerManager.cpp:610: UpdateTick(388183) changing state from(X) to(InGame)\n"
        dropped = '5450.3 Error ClientMultiplayerManager.cpp:86: MultiplayerManager failed: "You have been disconnected"\n'
        self.assertEqual(watchdog.client_log_state(joined), "live")
        self.assertEqual(watchdog.client_log_state(joined + dropped), "dead")
        self.assertEqual(watchdog.client_log_state(dropped + joined), "live")
        self.assertIsNone(watchdog.client_log_state("Loading mods\n"))
        self.assertEqual(watchdog.client_log_state(joined + "9.1 Info: Disconnect notification for peer (5)\n"), "live")

    def test_the_watchdog_knows_no_way_to_touch_the_server_or_obs(self):
        text = " ".join(pattern + " " + command for pattern, command in watchdog.SERVICES.values())
        for word in ("start-server", "bin/server", "obs", "voicevox"):
            self.assertNotIn(word, text)
        self.assertEqual(set(watchdog.SERVICES), {"director", "narrator", "chatter", "client"})


if __name__ == "__main__":
    unittest.main()
