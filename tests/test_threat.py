"""agent/threat.py `escalate`: which defence plan and research the director queues."""
import json
import unittest
from unittest import mock

from agent import defense, layout, threat

from .fakes import FakeWorld, Sandbox

NEST = (100.0, -100.0)


def nest(x=NEST[0], y=NEST[1], pollution=0.0, gap=99, distance=300):
    return {"x": x, "y": y, "pollution": pollution, "cloud_gap": gap, "distance": distance,
            "spawners": 3, "worms": 1, "units": 5}


def turret(x, y):
    return {"item": "gun-turret", "x": x + 1.0, "y": y + 1.0}


class Escalate(unittest.TestCase):
    def setUp(self):
        self.world = FakeWorld()
        self.box = Sandbox(self.world).__enter__()
        self.queue = self.box.root / "config" / "build-queue.json"
        self.queue.write_text("[]")
        self.meta = {
            "defense-a": {"order": 1, "kind": "line", "facing": [NEST], "after": []},
            "defense-b": {"order": 2, "kind": "line", "facing": [NEST], "after": ["defense-a"]},
            "defense-c": {"order": 3, "kind": "guard", "facing": [(-500.0, 0.0)], "after": [],
                          "needs": {"firearm-magazine": 100}},
        }
        self.patches = [
            mock.patch.object(threat, "_db", lambda: self.world),
            mock.patch.object(threat, "QUEUE", self.queue),
            mock.patch.object(defense, "PLAN_DIR", self.box.plans),
            mock.patch.object(defense, "META", self.meta),
            mock.patch.dict(layout.SIZE, {"oil-refinery": (5, 5), "gun-turret": (2, 2)}),
        ]
        for p in self.patches:
            p.start()
        for name in self.meta:
            self.box.plan_file(name, [turret(0, 0), turret(4, 0)] if name == "defense-a" else [turret(10, 10)])
        self.add_tech("physical-projectile-damage-1", 0, "-")
        self.add_tech("weapon-shooting-speed-1", 0, "-")
        self.add_tech("physical-projectile-damage-2", 0, "physical-projectile-damage-1")
        self.add_tech("weapon-shooting-speed-2", 0, "weapon-shooting-speed-1")

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.box.__exit__(None, None, None)

    def add_tech(self, name, researched, requires):
        self.world.db.execute("insert into tech values (?, ?, 1, 1, 'a', ?, '-')", (name, researched, requires))

    def run_escalate(self, nests, evo=0.05, hours_02=10.0, hours_05=40.0, killed=None):
        obs = {"nests": nests, "killed": killed or {}}
        a = {"evo": evo, "steps": [{"at": 0.2, "hours": hours_02}, {"at": 0.5, "hours": hours_05}]}
        return threat.escalate(obs, a)

    def test_polluted_nest_queues_the_plan_facing_it(self):
        step = self.run_escalate([nest(pollution=5.0)])
        self.assertEqual(step["plan"], "defense-a")
        self.assertIn("polluted", step["why"])

    def test_quiet_nest_queues_nothing(self):
        step = self.run_escalate([nest()])
        self.assertIsNone(step["plan"])

    def test_already_queued_is_left_alone(self):
        self.queue.write_text(json.dumps(["defense-a"]))
        step = self.run_escalate([nest(pollution=5.0)])
        # a is queued, so it is not asked for again; b's "after" counts a queued plan as done,
        # so b is next (the director then puts b in FRONT of a: see test_director).
        self.assertEqual(step["plan"], "defense-b")

    def test_built_plan_is_skipped_and_the_next_follows(self):
        for x in (0, 1, 4, 5):
            for y in (0, 1):
                self.world.solid[(x, y)] = "gun-turret"
        step = self.run_escalate([nest(pollution=5.0)])
        self.assertEqual(step["plan"], "defense-b")

    def test_dependency_note(self):
        self.box.plans.joinpath("defense-a.json").unlink()   # a cannot be built (no file)
        step = self.run_escalate([nest(pollution=5.0)])
        self.assertIsNone(step["plan"])
        self.assertTrue(any("defense-b waits for defense-a" in n for n in step["notes"]))

    def test_short_of_stock(self):
        step = self.run_escalate([nest(x=-500.0, y=0.0, pollution=1.0)])
        self.assertIsNone(step["plan"])
        self.assertTrue(any("defense-c: short of 100 firearm-magazine" in n for n in step["notes"]))
        self.world.db.execute("insert into stock values (0, 0, 'iron-chest', 'firearm-magazine', 150)")
        self.assertEqual(self.run_escalate([nest(x=-500.0, y=0.0, pollution=1.0)])["plan"], "defense-c")

    def test_drops_queued_defence_plans_whose_file_is_gone(self):
        self.queue.write_text(json.dumps(["iron-1", "defense-gone", "defense-a"]))
        step = self.run_escalate([nest()])
        self.assertEqual(step["drop"], ["defense-gone"])

    def test_close_nest_early_is_an_assault(self):
        step = self.run_escalate([nest(distance=60)], evo=0.1)
        self.assertEqual(step["assault"], "100,-100")
        self.assertIsNone(self.run_escalate([nest(distance=60)], evo=0.3)["assault"])

    def test_research_follows_the_threat(self):
        step = self.run_escalate([nest()], evo=0.01)
        self.assertEqual(step["research"], [])
        step = self.run_escalate([nest()], evo=0.06)
        self.assertEqual(step["research"], ["physical-projectile-damage-1", "weapon-shooting-speed-1"])
        step = self.run_escalate([nest()], evo=0.13)
        self.assertEqual(step["research"], ["physical-projectile-damage-1", "weapon-shooting-speed-1",
                                            "physical-projectile-damage-2", "weapon-shooting-speed-2"])

    def test_research_skips_what_is_done(self):
        self.world.db.execute("update tech set researched = 1 where name like '%-1'")
        step = self.run_escalate([nest()], evo=0.13)
        self.assertEqual(step["research"], ["physical-projectile-damage-2", "weapon-shooting-speed-2"])


class Analyse(unittest.TestCase):
    def test_steps_in_hours(self):
        obs = {"tick": 3600 * 60, "evolution": {"total": 0.1}, "settings": {"time_factor": 0.000004,
               "pollution_factor": 0.0000009}, "pollution": {"per_minute": 100, "absorbed_by_spawners": 0},
               "base": {"box": [0, 0, 10, 10]}, "nests": []}
        with mock.patch.object(threat, "_history", lambda obs: []):
            a = threat.analyse(obs)
        self.assertTrue(a["verdict"].startswith("quiet"))
        self.assertEqual([s["at"] for s in a["steps"]], [0.2, 0.25, 0.4, 0.5])
        self.assertTrue(all(s["hours"] > 0 for s in a["steps"]))


if __name__ == "__main__":
    unittest.main()
