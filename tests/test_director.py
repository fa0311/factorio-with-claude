"""agent/director.py: how guard, defence, power and the foreman edit config/build-queue.json,
and how the loop survives a failing part. Everything runs on a temporary copy of the queue."""
import json
import sys
import unittest
from unittest import mock

from agent import build, director, power, rcon, threat

from .fakes import FakeWorld, Sandbox


def sandbox_autopilot(root):
    """Patches that keep agent/autopilot.py and agent/attention.py inside the temporary root."""
    from agent import attention, autopilot
    rt = root / "runtime"
    return [mock.patch.object(autopilot, name, value) for name, value in (
        ("PINS", root / "config" / "queue-pins.json"), ("QUEUE", root / "config" / "build-queue.json"),
        ("PLANS", root / "plans"), ("STATE", rt / "autopilot.json"), ("FORCED", rt / "queue-forced.json"),
        ("MILESTONES", rt / "milestones.json"), ("HEARTBEAT", rt / "director-heartbeat"),
        ("HEAL_DIR", rt / "heal"), ("HEAL_LOG", rt / "logs" / "heal.log"), ("NESTS", rt / "threat-nests.json"),
        ("ASSAULT_LOG", rt / "logs" / "assault.log"), ("ASSAULT_STATE", rt / "assault-manager.json"), ("ASSAULT_OUT", rt / "logs" / "assault-campaign.out"))] + [
        mock.patch.object(attention, "FILE", rt / "attention.json"), mock.patch.object(attention, "LOCK", rt / "attention.lock"),
        mock.patch("agent.guards.runtime", lambda *a, **k: None)]


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(FakeWorld()).__enter__()
        self.queue = self.box.root / "config" / "build-queue.json"
        self.patches = [
            mock.patch.object(director, "QUEUE", self.queue),
            mock.patch.object(director, "LOG", self.box.root / "runtime" / "logs" / "director.log"),
            mock.patch.object(director, "ROOT", self.box.root),
            mock.patch.object(director, "ROSTER", self.box.root / "config" / "roster.json"),
            mock.patch.object(director, "print", lambda *a, **k: None, create=True),
            mock.patch.object(director, "PINS", self.box.root / "config" / "queue-pins.json"),
            mock.patch("agent.perimeter.claim_posts", lambda *a, **k: []),
            mock.patch("agent.power2.watch", mock.Mock(side_effect=RuntimeError("not in tests"))),
            mock.patch.dict(director.cache, {"power2_warned": True}),
            mock.patch.object(director, "health", lambda *a, **k: 60.0),
            mock.patch.object(director, "FOREMAN", self.box.root / "runtime" / "foreman.json"),
            mock.patch.object(director, "depot_floor", lambda: {"iron-plate": 300}),
            mock.patch.object(director, "guards_max", lambda: 60),
            mock.patch.object(director, "allocation", lambda *a: None),   # the queue path; runtime/world.db stays out
            mock.patch("agent.perf.ups_ok", lambda *a, **k: True),
        ] + sandbox_autopilot(self.box.root)
        for p in self.patches:
            p.start()
        self.state = {}

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.box.__exit__(None, None, None)

    def set_queue(self, names):
        self.queue.write_text(json.dumps(names))

    def read_queue(self):
        return json.loads(self.queue.read_text())


class Power(QueueTest):
    def watch(self, queue=None, urgent=False):
        return {"queue": queue, "urgent": urgent, "why": "test", "advice": [], "line": "power line"}

    def test_queues_second(self):
        self.set_queue(["a", "b"])
        with mock.patch.object(power, "watch", lambda: self.watch("power-3")):
            director.power(self.state)
        self.assertEqual(self.read_queue(), ["a", "power-3", "b"])

    def test_urgent_goes_first(self):
        self.set_queue(["a", "b"])
        with mock.patch.object(power, "watch", lambda: self.watch("power-3", urgent=True)):
            director.power(self.state)
        self.assertEqual(self.read_queue(), ["power-3", "a", "b"])

    def test_no_duplicate_and_no_file(self):
        with mock.patch.object(power, "watch", lambda: self.watch("power-3")):
            director.power(self.state)
            self.state.clear()
            director.power(self.state)
        self.assertEqual(self.read_queue(), ["power-3"])

    def test_waits_thirty_seconds(self):
        calls = []
        with mock.patch.object(power, "watch", lambda: calls.append(1) or self.watch()):
            director.power(self.state)
            director.power(self.state)
        self.assertEqual(len(calls), 1)


class Defence(QueueTest):
    def step(self, plan=None, drop=(), research=()):
        return {"plan": plan, "why": "test", "drop": list(drop), "research": list(research), "notes": ["n"],
                "assault": None}

    def run_defence(self, step, research_added=()):
        with mock.patch.object(threat, "escalate", lambda: step), \
                mock.patch.object(threat, "queue_research", mock.Mock(return_value=list(research_added))) as q:
            director.defence(self.state)
        return q

    def test_plan_goes_first_and_dropped_leave(self):
        self.set_queue(["iron-1", "defense-gone", "factory"])
        q = self.run_defence(self.step("defense-a", drop=["defense-gone"], research=["laser"]))
        self.assertEqual(self.read_queue(), ["defense-a", "iron-1", "factory"])
        q.assert_called_once_with(["laser"], 7)

    def test_nothing_to_do_leaves_the_file_alone(self):
        self.set_queue(["iron-1"])
        before = self.queue.stat().st_mtime_ns
        self.run_defence(self.step())
        self.assertEqual(self.queue.stat().st_mtime_ns, before)

    def test_already_queued(self):
        self.set_queue(["iron-1", "defense-a"])
        self.run_defence(self.step("defense-a"))
        self.assertEqual(self.read_queue(), ["iron-1", "defense-a"])

    def test_a_plan_does_not_jump_ahead_of_the_plan_it_needs(self):
        """docs/review.md finding 11: escalate counts a queued `after` plan as done; the
        director must not put the new plan in front of the plan it hangs off."""
        self.set_queue(["defense-1-ne", "iron-1"])
        self.run_defence(self.step("defense-2-factory"))   # META: defense-2-factory after defense-1-ne
        q = self.read_queue()
        self.assertLess(q.index("defense-1-ne"), q.index("defense-2-factory"))


def lua_reply(covered="0", ours="10"):
    def reply(code, timeout=30):
        return covered if '"gun-turret"' in code else ours
    return reply


class Guard(QueueTest):
    def threats(self, x=10, y=10, count=5):
        return [{"x": x, "y": y, "count": count}]

    def test_orders_two_turrets_at_the_head(self):
        self.set_queue(["iron-1"])
        with mock.patch.object(rcon, "lua", lua_reply()):
            director.guard(self.threats(), self.state)
        self.assertEqual(self.read_queue(), ["defense-auto-01", "iron-1"])
        plan = json.loads((self.box.plans / "defense-auto-01.json").read_text())
        turrets = [e for e in plan["entities"] if e["item"] == "gun-turret"]
        self.assertEqual(len(turrets), 2)
        self.assertTrue(all(e["put"]["firearm-magazine"] > 0 for e in turrets))

    def test_covered_or_wild_spots_get_nothing(self):
        self.set_queue([])
        with mock.patch.object(rcon, "lua", lua_reply(covered="2")):
            director.guard(self.threats(), self.state)
        self.state.clear()
        with mock.patch.object(rcon, "lua", lua_reply(ours="1")):
            director.guard(self.threats(x=200), self.state)
        self.assertEqual(self.read_queue(), [])
        self.assertEqual(list(self.box.plans.glob("*.json")), [])

    def test_one_spot_once(self):
        self.set_queue([])
        with mock.patch.object(rcon, "lua", lua_reply()):
            director.guard(self.threats(), self.state)
            self.state["guard"] = 0
            director.guard(self.threats(x=14), self.state)   # within 16 tiles of the first
        self.assertEqual(self.read_queue(), ["defense-auto-01"])

    def test_turrets_avoid_what_stands(self):
        world = self.box.world
        for x in range(0, 25):
            for y in range(0, 25):
                if (x, y) != (14, 10) and (x, y) != (14, 11) and (x, y) != (15, 10) and (x, y) != (15, 11):
                    world.solid[(x, y)] = "transport-belt"
        self.set_queue([])
        with mock.patch.object(rcon, "lua", lua_reply()):
            director.guard(self.threats(), self.state)
        plan = json.loads((self.box.plans / "defense-auto-01.json").read_text())
        self.assertEqual([(e["x"], e["y"]) for e in plan["entities"]], [(15.0, 11.0)])

    def test_numbering_never_overwrites_a_guard(self):
        """A removed guard file must not make the next guard overwrite the newest one."""
        self.box.plan_file("defense-auto-02", [{"item": "gun-turret", "x": 51.0, "y": 51.0}])
        self.set_queue(["defense-auto-02"])
        with mock.patch.object(rcon, "lua", lua_reply()):
            director.guard(self.threats(), self.state)
        plan = json.loads((self.box.plans / "defense-auto-02.json").read_text())
        self.assertEqual(plan["entities"][0]["x"], 51.0)


class Loop(QueueTest):
    """director.main() with `once`: every part runs even when another fails."""

    def run_once(self, **parts):
        names = ["step", "watch", "guard", "defence", "ammo", "foreman", "returns_room", "research", "robot_frontier", "power", "perimeter", "camera",
                 "database", "autopilot_pass", "endgame"]
        mocks = {n: mock.Mock(return_value=({}, [])) if n == "step" else mock.Mock() for n in names}
        mocks.update(parts)
        (self.box.root / "config" / "roster.json").write_text("{}")
        with mock.patch.multiple(director, **mocks), mock.patch.object(sys, "argv", ["director", "once"]), \
                mock.patch.object(director.crew, "status", lambda: {}):   # never the game: a failed step asks again
            director.main()
        return mocks

    def test_all_parts_run(self):
        mocks = self.run_once()
        for name, m in mocks.items():
            self.assertTrue(m.called, name)

    def test_a_failing_part_does_not_stop_the_others(self):
        """Known bug (docs/review.md): one try around the whole pass; a part that fails every
        second (a bad roster edit, a plan with no entities for the camera) starves the rest."""
        mocks = self.run_once(step=mock.Mock(side_effect=KeyError("spawn")))
        self.assertTrue(mocks["foreman"].called)
        self.assertTrue(mocks["database"].called)

    def test_system_exit_from_a_part_does_not_end_the_director(self):
        """Known bug (docs/review.md): build.start() and power.plant_boxes() raise SystemExit,
        which `except Exception` does not catch: the director process exits."""
        self.run_once(power=mock.Mock(side_effect=SystemExit("plant area too large")))


class Foreman(QueueTest):
    def plans(self, *names):
        for n in names:
            self.box.plan_file(n, [{"item": "wooden-chest", "x": 0.5, "y": 0.5}])

    def test_skips_built_plans_and_starts_the_first_unfinished(self):
        self.plans("done", "todo", "later")
        self.set_queue(["done", "todo", "later"])
        jobs = [([0, 1, 2] * 5, None, [])]

        def prepare(path, workers, partial, **kw):
            return ({}, {}, [] if "done" in str(path) else jobs, 0)
        with mock.patch.object(build, "prepare", prepare), \
                mock.patch.object(build, "start", mock.Mock(return_value=["a"])) as start:
            director.foreman({}, self.state)
        self.assertEqual(start.call_count, 2)   # todo and later, in one pass

    def test_a_built_plan_is_not_surveyed_again_for_a_while(self):
        self.plans("done")
        self.set_queue(["done"])
        prepare = mock.Mock(return_value=({}, {}, [], 0))
        with mock.patch.object(build, "prepare", prepare):
            director.foreman({}, self.state)
            self.state["next"] = 0
            director.foreman({}, self.state)
        self.assertEqual(prepare.call_count, 1)

    def test_builders_somebody_else_sent_do_not_hold_the_foreman_up(self):
        """Before 2026-12-19 one builder stuck on its way home (or sent by bin/build) stopped
        every new team."""
        self.plans("todo")
        self.set_queue(["todo"])
        with mock.patch.object(build, "prepare", mock.Mock(return_value=({}, {}, [], 0))) as prepare:
            director.foreman({build.NAMES[0]: {"doing": "walk", "queued": 3}}, self.state)
        prepare.assert_called_once()

    def test_no_new_team_while_the_server_is_slow(self):
        self.plans("todo")
        self.set_queue(["todo"])
        with mock.patch.object(build, "prepare") as prepare, mock.patch.object(director, "health", lambda *a, **k: 50.0):
            director.foreman({}, self.state)
        prepare.assert_not_called()
        self.assertIn("server health", self.state["build_limit"])

    def test_the_limit_and_the_builders_are_written_for_bin_status(self):
        self.plans("todo")
        self.set_queue(["todo"])
        jobs = [([0] * 12, None, [])]
        with mock.patch.object(build, "prepare", lambda path, workers, partial, **kw: ({}, {}, jobs, 30)), \
                mock.patch.object(build, "start", mock.Mock(return_value=[build.NAMES[0]])):
            director.foreman({}, self.state)
            self.state["next"] = self.state["account_next"] = 0
            director.foreman({build.NAMES[0]: {"doing": "walk", "queued": 3, "spent": {"walk": 50, "place": 10}}}, self.state)
        data = json.loads((self.box.root / "runtime" / "foreman.json").read_text())
        self.assertEqual((data["walking"], data["working"], data["plans"]), (1, 0, 1))
        self.assertEqual(data["spent"], {"walk": 50, "place": 10})
        self.assertIn("depot stock", self.state["build_limit"] or "")

    def test_with_an_allocation_every_allocated_plan_is_built_with_its_builders_in_weight_order(self):
        self.plans("a", "b", "c")
        self.set_queue(["c"])   # the queue does not matter
        alloc = {"builders": {"a": 2, "b": 5}, "plans": {"a": {"iron-plate": 10}, "b": {"iron-plate": 99}},
                 "urgent": ["a"], "weights": {"a": 0.1, "b": 0.9}, "short": {"c": {"iron-plate": 5}}}
        calls = []

        def prepare(path, workers, partial, **kw):
            calls.append((path.stem, workers, kw.get("budget")))
            return ({}, {}, [([0] * 12, None, [])], 0)
        with mock.patch.object(director, "allocation", lambda *a: alloc), mock.patch.object(build, "prepare", prepare), \
                mock.patch.object(build, "start", mock.Mock(side_effect=lambda jobs: [build.NAMES[len(calls)]])):
            director.foreman({}, self.state)
        self.assertEqual(calls, [("a", 2, None), ("b", 5, None)])   # urgent first, c gets nothing; shares are no caps

    def test_builders_are_shared_by_work_and_distance(self):
        with mock.patch.object(director, "plan_centre", lambda n: {"near": (5, -16), "far": (1005, -16)}.get(n)), \
                mock.patch("agent.extent.extent", lambda: {"radius": 1000.0}):
            got = director.builder_shares(["near", "far", "small", "new", "starved"],
                                          {"near": 300, "far": 300, "small": 30, "starved": 0}, 100, 100)
        self.assertEqual(got, {"near": 33, "far": 65, "small": 4})   # 300, 600 and 30 of 930, rounded up; the rest by survey
        self.assertEqual(director.builder_shares([], {}, 100, 100), {})

    def test_crew_size_follows_the_server(self):
        n = director.crew_max()
        self.assertEqual(director.crew_size(50.0, 100), 80)
        self.assertEqual(director.crew_size(60.0, 100), min(n, 100 + -(-n // 10)))
        self.assertEqual(director.crew_size(60.0, n), n)
        self.assertEqual(director.crew_size(10.0, 1), -(-n // 30))   # never below a share of the names
        self.assertEqual(director.crew_size(None, 100), 100)

    def test_builder_names_are_many_and_nobody_elses(self):
        from agent import assault, explore, gang, garrison, quartermaster, sentinel
        mine = build.NAMES[24:] + build.HELPERS   # the first 24 are older than the other pools, which avoid them
        self.assertEqual(len(set(build.NAMES)), len(build.NAMES))
        self.assertEqual(len(set(mine)), len(mine))
        self.assertGreaterEqual(len(build.NAMES), 200)
        others = set(gang.A[i] + b for i in range(len(gang.A)) for b in gang.B) | set(explore.pool()) \
            | {a + b for a in garrison.A for b in garrison.B} | set(assault.NAMES) | set(assault.WAVE_NAMES) \
            | set(quartermaster.HAULERS) | set(sentinel.RESCUE)
        self.assertEqual(set(mine) & others, set())

    def test_a_plan_that_cannot_be_built_does_not_block_the_rest(self):
        self.plans("broken", "todo")
        self.set_queue(["broken", "todo"])
        jobs = [([0] * 12, None, [])]

        def prepare(path, workers, partial, **kw):
            if "broken" in str(path):
                raise SystemExit("cannot build: blocked")
            return ({}, {}, jobs, 0)
        with mock.patch.object(build, "prepare", prepare), \
                mock.patch.object(build, "start", mock.Mock(return_value=["a"])) as start:
            director.foreman({}, self.state)
        start.assert_called_once_with(jobs)
        log = (self.box.root / "runtime" / "logs" / "director.log").read_text()
        self.assertEqual(log.count("cannot build"), 1)

    def test_a_queued_name_without_a_plan_file_does_not_block_the_queue(self):
        self.plans("todo")
        self.set_queue(["no-such-plan", "todo"])
        jobs = [([0] * 12, None, [])]
        with mock.patch.object(build, "prepare", mock.Mock(return_value=({}, {}, jobs, 0))), \
                mock.patch.object(build, "start", mock.Mock(return_value=["a"])) as start:
            director.foreman({}, self.state)
        start.assert_called_once_with(jobs)

    def test_start_refusing_does_not_end_the_director(self):
        self.plans("todo")
        self.set_queue(["todo"])
        jobs = [([0] * 12, None, [])]
        with mock.patch.object(build, "prepare", mock.Mock(return_value=({}, {}, jobs, 0))), \
                mock.patch.object(build, "start", mock.Mock(side_effect=SystemExit("no names"))):
            director.foreman({}, self.state)


class ThreatBoxes(unittest.TestCase):
    def test_boxes_cover_every_cell_and_its_margin_without_overlap(self):
        cells = {(0, 0), (1, 0), (5, 5), (5, 6), (-3, 2)}
        boxes = director.cell_boxes(cells)
        covered = {}
        for b in boxes:
            for cx in range(b[0] // 32, b[2] // 32):
                for cy in range(b[1] // 32, b[3] // 32):
                    self.assertNotIn((cx, cy), covered, f"{b} overlaps {covered.get((cx, cy))}")
                    covered[(cx, cy)] = b
        for cx, cy in cells:
            for i in range(-2, 3):
                for j in range(-2, 3):
                    self.assertIn((cx + i, cy + j), covered)
        # No box larger than the searched ground needs: every covered cell is near a cell.
        for cx, cy in covered:
            self.assertTrue(any(abs(cx - x) <= 2 and abs(cy - y) <= 2 for x, y in cells))

    def test_no_cells_no_boxes(self):
        self.assertIsNone(director.cell_boxes(set()))   # then crew.threats searches around the workers


if __name__ == "__main__":
    unittest.main()


class HandIn(unittest.TestCase):
    """agent/handin.py: where a finished worker puts what it carries."""
    DEPOTS = [{"item": "returns", "chest": [4.5, -31.5], "stand": [3.5, -31.5], "returns": True},
              {"item": "iron-plate", "chest": [6.5, -56.5], "stand": [5.5, -56.5]},
              {"item": "iron-plate", "chest": [300.5, 0.5], "stand": [300.5, 1.5]},
              {"chest": [8.5, -19.5], "stand": [7.5, -17.5]}]

    def setUp(self):
        from agent import handin
        self.span = mock.patch.object(handin, "span", lambda: 1800.0)   # agent/extent.py would read plans/
        self.span.start()

    def tearDown(self):
        self.span.stop()

    def room(self, *pairs):
        return [{"free": f, "fit": t, "there": True} for f, t in pairs]

    OVENS = [{"key": "a", "name": "stone-furnace", "product": "iron-plate", "n": 10, "x": 400.0, "y": 0.0, "used": 0},
             {"key": "b", "name": "stone-furnace", "product": "copper-plate", "n": 10, "x": 440.0, "y": 0.0, "used": 0},
             {"key": "c", "name": "stone-furnace", "product": "iron-plate", "n": 10, "x": 0.0, "y": -40.0, "used": 0}]

    def ovens(self):
        return [dict(o) for o in self.OVENS]

    def test_plates_go_to_the_iron_depots_and_ore_into_the_furnaces_that_smelt_it(self):
        from agent import handin
        room = self.room((0, 0), (8, 800), (8, 800), (5, 0))
        cmds, left = handin.route((450, 0), {"iron-plate": 1000, "iron-ore": 100}, self.DEPOTS, room, (), self.ovens())
        self.assertEqual(left, {})
        stores = [(c["x"], c.get("item")) for c in cmds if c["type"] == "store"]
        self.assertEqual(stores, [(300.5, "iron-plate"), (6.5, "iron-plate")])
        feeds = [(c["x"], c["item"], c["recipe"]) for c in cmds if c["type"] == "feed"]
        self.assertEqual(feeds, [(400.0, "iron-ore", "iron-plate")])   # the iron furnaces, not the nearer copper ones
        self.assertEqual(cmds.index(next(c for c in cmds if c["type"] == "feed")), 1)   # on the way, before the depots
        self.assertEqual(room[1]["fit"], 0)       # reserved: the next worker is sent elsewhere
        self.assertTrue(all(c["radius"] == handin.NEAR for c in cmds if c["type"] == "walk" and "item" not in c
                            and (c["x"], c["y"]) not in {(o["x"], o["y"]) for o in self.OVENS}))   # never onto the spot itself

    def test_ore_never_goes_into_a_mixed_chest(self):
        from agent import handin
        room = self.room((9, 0), (0, 0), (0, 0), (9, 0))
        cmds, left = handin.route((0, 0), {"iron-ore": 400, "copper-ore": 50}, self.DEPOTS, room, (), [])
        self.assertEqual((cmds, left), ([], {"iron-ore": 400, "copper-ore": 50}))

    def test_a_little_ore_may_go_into_a_mixed_chest_with_much_room(self):
        from agent import handin
        room = self.room((200, 0), (0, 0), (0, 0), (0, 0))
        cmds, left = handin.route((0, 0), {"stone": 60}, self.DEPOTS, room, (), [])
        self.assertEqual(([c["x"] for c in cmds if c["type"] == "store"], left), ([4.5], {}))

    def test_furnaces_fill_up_and_the_next_worker_goes_elsewhere(self):
        from agent import handin
        ovens = self.ovens()     # 10 iron furnaces near (0,-40) take 400 ore, 10 more far away
        empty = self.room((0, 0), (0, 0), (0, 0), (0, 0))
        first, _ = handin.route((0, 0), {"iron-ore": 400}, self.DEPOTS, empty, (), ovens)
        second, left = handin.route((0, 0), {"iron-ore": 500}, self.DEPOTS, empty, (), ovens)
        self.assertEqual([c["x"] for c in first if c["type"] == "feed"], [0.0])
        self.assertEqual([c["x"] for c in second if c["type"] == "feed"], [400.0])
        self.assertEqual(left, {"iron-ore": 100})   # kept, not put into a chest

    def test_magazines_go_into_the_turrets(self):
        from agent import handin
        turrets = [{"key": "t", "name": "gun-turret", "product": "ammo", "n": 20, "x": -300.0, "y": -340.0, "used": 0}]
        cmds, left = handin.route((-317, -347), {"firearm-magazine": 274}, self.DEPOTS, self.room((0, 0), (0, 0), (0, 0), (0, 0)), (), turrets)
        self.assertEqual(left, {"firearm-magazine": 274})   # no chest with room: kept for the next try
        self.assertEqual([(c["type"], c["entity"], c["item"]) for c in cmds if c["type"] == "feed"], [("feed", "gun-turret", "firearm-magazine")])
        cmds, left = handin.route((-317, -347), {"firearm-magazine": 274}, self.DEPOTS, self.room((9, 0), (0, 0), (0, 0), (0, 0)), (), turrets)
        self.assertEqual(([c["type"] for c in cmds if c["type"] in ("feed", "store")], left), (["feed", "store"], {}))   # what the turrets do not take

    def test_stone_goes_to_its_own_depot_when_no_furnace_takes_it(self):
        from agent import handin
        depots = self.DEPOTS + [{"item": "stone", "chest": [-55.5, 16.5], "stand": [-55.5, 18.5]}]
        cmds, left = handin.route((0, 0), {"stone": 300}, depots, self.room((9, 0), (0, 0), (0, 0), (9, 0), (0, 800)), (), [])
        self.assertEqual(([c["x"] for c in cmds if c["type"] == "store"], left), ([-55.5], {}))

    def test_no_room_is_said_and_nothing_is_sent_to_a_full_chest(self):
        from agent import handin
        cmds, left = handin.route((0, 0), {"wood": 500}, self.DEPOTS, self.room((0, 0), (8, 800), (8, 800), (0, 0)))
        self.assertEqual((cmds, left), ([], {"wood": 500}))

    def test_a_spot_that_could_not_be_reached_is_avoided(self):
        from agent import handin
        cmds, left = handin.route((0, 0), {"wood": 50}, self.DEPOTS, self.room((9, 0), (0, 0), (0, 0), (9, 0)), bad=[(8, -18)])
        self.assertEqual([c["x"] for c in cmds if c["type"] == "store"], [4.5])

    def test_return_sites_reach_further_as_the_factory_grows(self):
        from agent import handin
        with mock.patch.object(handin, "span", lambda: 400.0):
            small = handin.sites()
        with mock.patch.object(handin, "span", lambda: 4000.0):
            big = handin.sites()
        self.assertEqual(small[:12], handin.FIRST_SITES)
        self.assertGreater(len(big), len(small))

    def test_floor_is_minutes_of_income(self):
        with mock.patch("agent.extent.income", lambda: {"iron-plate": 1200, "copper-plate": 0}):
            self.assertEqual(director.depot_floor(), {"iron-plate": 300})

    def test_more_chests_are_wanted_for_what_waits_but_not_for_ore(self):
        from agent import handin
        room = self.room((0, 0), (8, 800), (8, 800), (0, 0))
        low = handin.reserve(self.DEPOTS)
        self.assertEqual(low, 8)   # a quarter of two chests of 16 stacks
        self.assertEqual(handin.want({"iron-plate": 1600}, self.DEPOTS, room), low)
        self.assertEqual(handin.want({"iron-ore": 18000, "coal": 500}, self.DEPOTS, room), low)
        self.assertEqual(handin.want({"firearm-magazine": 5000}, self.DEPOTS, room), 100 + low)

    def test_way_home_logs_the_reason_once_and_waits_off_the_spots(self):
        from agent import handin
        logged = []
        r = {"since": 0, "tries": 0, "next": 0}
        worker = {"x": 6, "y": -20, "items": {"wood": 500}, "error": "leave: still carrying items", "queued": 0}
        with mock.patch.object(handin, "load", lambda: self.DEPOTS), \
                mock.patch.object(handin, "room", lambda *a, **k: self.room((0, 0), (0, 0), (0, 0), (0, 0))), \
                mock.patch.object(director, "log", logged.append):
            first = director.way_home("a", worker, r, 1000, ovens=[])
            r["next"] = 0
            director.way_home("a", worker, r, 2000, ovens=[])
        self.assertEqual(first, [{"type": "walk", "x": handin.PARK[0], "y": handin.PARK[1], "radius": 5}])   # off the standing spots
        self.assertEqual(len(logged), 1)

    def test_way_home_avoids_the_spot_it_found_no_path_to(self):
        from agent import handin
        r = {"since": 0, "tries": 1, "next": 0}
        worker = {"x": 0, "y": 0, "items": {"wood": 50}, "error": "walk: no path to 8,-18", "queued": 0}
        with mock.patch.object(handin, "load", lambda: self.DEPOTS), \
                mock.patch.object(handin, "room", lambda *a, **k: self.room((9, 0), (0, 0), (0, 0), (9, 0))), \
                mock.patch.object(director, "log", lambda m: None):
            cmds = director.way_home("a", worker, r, 1000, ovens=[])
        self.assertEqual([c["x"] for c in cmds if c["type"] == "store"], [4.5])
        self.assertEqual(cmds[-1], {"type": "leave"})
        self.assertEqual(r["next"], 1010)   # an error again: tried again sooner than a wait, later than at once

    def test_a_block_registered_without_a_plan_is_planned_again(self):
        from agent import handin
        with Sandbox(FakeWorld()) as box:
            depots = box.root / "config" / "depots.json"
            _, entries = handin.block_entries(20, -7)
            depots.write_text(json.dumps(self.DEPOTS + entries))
            wanted = []
            with mock.patch.object(handin, "DEPOTS", depots), mock.patch.object(handin, "PLANS", box.plans), \
                    mock.patch.object(handin, "ROOT", box.root):
                made = handin.adopt(lambda m: None, lambda name, why: wanted.append(name))
                again = handin.adopt(lambda m: None, lambda name, why: wanted.append(name))
            self.assertEqual((made, again), (["returns-1"], []))
            plan = json.loads((box.plans / "returns-1.json").read_text())
            self.assertEqual(len(plan["entities"]), 16)
            self.assertEqual(wanted, ["returns-1"])   # handed to the scheduler as urgent, no queue file
            self.assertTrue(all(d.get("plan") == "returns-1" for d in json.loads(depots.read_text()) if d.get("returns")
                                and d["chest"][1] in (-6.5, -4.5)))

    def test_scrap_helpers_hand_in_before_the_inventory_is_full(self):
        doomed = [{"name": "iron-chest", "x": float(i), "y": 0.0, "holds": {"iron-plate": 1200}} for i in range(5)]
        jobs = build.scrap_jobs(doomed, 1, lambda pos, items: [{"type": "store", "x": 0, "y": 0, "n": sum(items.values())}])
        kinds = [c["type"] for c in jobs[0][2] if c["type"] in ("unbuild", "store")]
        self.assertEqual(kinds, ["unbuild", "unbuild", "store", "unbuild", "unbuild", "store", "unbuild"])
