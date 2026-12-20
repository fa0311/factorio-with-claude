"""Research order and queue of agent/techplan.py on a made-up tech tree (no game, no files)."""
import unittest

from agent import techplan
from agent.techplan import Plan, plan_queue, forecast, military_needs

RED, GREEN, BLUE, MIL = ("automation-science-pack", "logistic-science-pack", "chemical-science-pack",
                         "military-science-pack")


def tech(count=100, packs=(RED,), pre=(), done=False, unlocks=(), seconds=30):
    return {"researched": done, "enabled": True, "hidden": False, "prerequisites": list(pre),
            "ingredients": {p: 1 for p in packs}, "count": count, "seconds": seconds,
            "unlocks": list(unlocks), "modifiers": [], "trigger": None}


def tree(current=None, queue=(), progress=0.0, **extra):
    techs = {
        "automation-science-pack": tech(done=True, unlocks=[RED]),
        "logistic-science-pack": tech(done=True, unlocks=[GREEN]),
        "chemical-science-pack": tech(done=True, unlocks=[BLUE]),
        "military-science-pack": tech(done=True, unlocks=[MIL]),
        "rocket-silo": tech(1000, (RED, GREEN, BLUE), ["chemical-science-pack"], unlocks=["rocket-silo", "rocket-part"]),
        "physical-projectile-damage-3": tech(300, (RED, GREEN, MIL), ["military-science-pack"]),
        "weapon-shooting-speed-3": tech(300, (RED, GREEN, MIL), ["military-science-pack"]),
        "physical-projectile-damage-4": tech(400, (RED, GREEN, MIL), ["physical-projectile-damage-3"]),
        "laser": tech(100, (RED, GREEN, BLUE), ["chemical-science-pack"]),
        "laser-turret": tech(150, (RED, GREEN, MIL, BLUE), ["laser", "military-science-pack"]),
        "bulk-inserter": tech(150, (RED, GREEN)),
        "worker-robots-speed-2": tech(100, (RED, GREEN, BLUE)),
        "mining-productivity-2": tech(500, (RED, GREEN, BLUE)),
        "nuclear-power": tech(800, (RED, GREEN, BLUE)),
    }
    techs.update(extra)
    q = list(queue)
    return {"techs": techs, "queue": q, "current": current or (q[0] if q else None), "progress": progress,
            "win": {"rocket_part_recipe": "rocket-part"}}


class Order(unittest.TestCase):
    def test_tiers_in_the_users_priority(self):
        order = Plan(tree()).order
        pos = order.index
        self.assertLess(pos("physical-projectile-damage-3"), pos("mining-productivity-2"))  # survival first (gated)
        self.assertLess(pos("mining-productivity-2"), pos("bulk-inserter"))             # growth: ore first
        self.assertLess(pos("bulk-inserter"), pos("worker-robots-speed-2"))             # then inserters, robots
        self.assertLess(pos("worker-robots-speed-2"), pos("rocket-silo"))               # growth before the rocket
        self.assertLess(pos("rocket-silo"), pos("nuclear-power"))                       # nuclear after the rocket

    def test_a_prerequisite_takes_the_tier_of_what_needs_it(self):
        plan = Plan(tree())
        self.assertEqual(plan.tier["laser"], "survival")
        self.assertLess(plan.order.index("laser"), plan.order.index("laser-turret"))


class Queue(unittest.TestCase):
    def test_no_military_tech_without_its_packs(self):
        plan = Plan(tree(queue=["mining-productivity-2"]))
        q, _ = plan_queue(plan, ["mining-productivity-2"], stock=299)
        self.assertFalse([n for n in q if plan.military_cost(n)])
        self.assertEqual(q[0], "mining-productivity-2")      # the current research stays first

    def test_covered_military_tech_goes_to_the_head(self):
        plan = Plan(tree(queue=["mining-productivity-2"]))
        q, added = plan_queue(plan, ["mining-productivity-2"], stock=300)
        self.assertEqual(q[:2], ["physical-projectile-damage-3", "mining-productivity-2"])
        self.assertIn("physical-projectile-damage-3", added)

    def test_stock_is_spent_in_order_and_never_skipped_ahead(self):
        plan = Plan(tree())
        q, _ = plan_queue(plan, [], stock=700)   # damage first (wiki タレット 研究の指針): 300 + 400 fit, speed-3 (300) does not
        mil = [n for n in q if plan.military_cost(n)]
        self.assertEqual(mil, ["physical-projectile-damage-3", "physical-projectile-damage-4"])

    def test_prerequisite_goes_before_the_military_tech(self):
        plan = Plan(tree(**{"physical-projectile-damage-3": tech(300, (RED, GREEN, MIL), done=True),
                            "weapon-shooting-speed-3": tech(300, (RED, GREEN, MIL), done=True),
                            "physical-projectile-damage-4": tech(400, (RED, GREEN, MIL), done=True)}))
        q, _ = plan_queue(plan, [], stock=150)
        self.assertEqual(q[:2], ["laser", "laser-turret"])

    def test_military_research_without_packs_moves_behind_the_next(self):
        live = ["physical-projectile-damage-3", "mining-productivity-2"]
        plan = Plan(tree(queue=live, progress=0.4))
        q, _ = plan_queue(plan, live, stock=0, progress=0.4)
        self.assertNotEqual(q[0], "physical-projectile-damage-3")
        self.assertEqual(q[1], "physical-projectile-damage-3")

    def test_military_research_under_way_is_finished_with_what_comes(self):
        live = ["physical-projectile-damage-3"]
        plan = Plan(tree(queue=live, progress=0.5))
        q, _ = plan_queue(plan, live, stock=10, progress=0.5)
        self.assertEqual(q[0], "physical-projectile-damage-3")

    def test_unknown_techs_keep_their_place_and_the_queue_is_bounded(self):
        extra = {"toolbelt-x": tech(10)}
        plan = Plan(tree(**extra))
        q, _ = plan_queue(plan, ["toolbelt-x"], stock=10_000)
        self.assertIn("toolbelt-x", q)
        self.assertLessEqual(len(q), techplan.QUEUE_SIZE)

    def test_same_state_same_queue(self):
        plan = Plan(tree(queue=["mining-productivity-2"]))
        q, _ = plan_queue(plan, ["mining-productivity-2"], stock=0)
        q2, added = plan_queue(plan, q, stock=0)
        self.assertEqual(q, q2)
        self.assertEqual(added, [])

    def test_a_tech_whose_packs_are_not_made_is_left_out(self):
        purple = "production-science-pack"
        plan = Plan(tree(current="worker-robots-storage-2", queue=["worker-robots-storage-2", "laser"],
                         **{"worker-robots-storage-2": tech(300, (RED, GREEN, BLUE, purple), ["chemical-science-pack"])}))
        q, _ = plan_queue(plan, ["worker-robots-storage-2", "laser"], stock=0, packs={RED, GREEN, BLUE})
        self.assertNotIn("worker-robots-storage-2", q)
        self.assertTrue(q)   # research goes on with what is made


class Forecast(unittest.TestCase):
    def test_hours_to_an_evolution_value(self):
        hour = 216000
        # evolution 0.2 -> 0.28 in one hour: k = ln(0.8/0.72)
        evo, hours_to = forecast([[0, 0.2], [hour, 0.28]])
        self.assertAlmostEqual(evo, 0.28)
        self.assertEqual(hours_to(0.2), 0.0)
        self.assertAlmostEqual(hours_to(0.352), 1.0, places=6)   # one more hour at the same k

    def test_packs_per_minute_meets_every_deadline(self):
        plan = Plan(tree())
        rows = military_needs(plan, 0.2, lambda at: {0.4: 2.0, 0.5: 5.0}[at])
        by = {r[0]: r for r in rows}
        # damage-3, damage-4 due at 0.4 in 2 h: 700 units / 120 min
        self.assertAlmostEqual(by["physical-projectile-damage-4"][5], 700 / 120)


if __name__ == "__main__":
    unittest.main()
