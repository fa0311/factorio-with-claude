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
        names = ["step", "watch", "guard", "defence", "ammo", "foreman", "research", "robot_frontier", "power", "perimeter", "camera",
                 "database", "autopilot_pass", "endgame"]
        mocks = {n: mock.Mock(return_value=({}, [])) if n == "step" else mock.Mock() for n in names}
        mocks.update(parts)
        (self.box.root / "config" / "roster.json").write_text("{}")
        with mock.patch.multiple(director, **mocks), mock.patch.object(sys, "argv", ["director", "once"]):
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

        def prepare(path, workers, partial):
            return ({}, {}, [] if "done" in str(path) else jobs, 0)
        with mock.patch.object(build, "prepare", prepare), \
                mock.patch.object(build, "start", mock.Mock(return_value=["a"])) as start:
            director.foreman({}, self.state)
        start.assert_called_once_with(jobs)

    def test_a_built_plan_is_not_surveyed_again_for_a_while(self):
        self.plans("done")
        self.set_queue(["done"])
        prepare = mock.Mock(return_value=({}, {}, [], 0))
        with mock.patch.object(build, "prepare", prepare):
            director.foreman({}, self.state)
            self.state["next"] = 0
            director.foreman({}, self.state)
        self.assertEqual(prepare.call_count, 1)

    def test_waits_while_builders_are_out(self):
        self.plans("todo")
        self.set_queue(["todo"])
        with mock.patch.object(build, "prepare") as prepare:
            director.foreman({build.NAMES[0]: {"doing": "walk", "queued": 3}}, self.state)
        prepare.assert_not_called()

    def test_a_plan_that_cannot_be_built_does_not_block_the_rest(self):
        self.plans("broken", "todo")
        self.set_queue(["broken", "todo"])
        jobs = [([0] * 12, None, [])]

        def prepare(path, workers, partial):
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
