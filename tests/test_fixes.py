"""agent/fixes.py: the engine-unit depot beside the engine lane."""
import json
import unittest

from agent import fixes, layout

from .fakes import FakeWorld, Sandbox


def lane(x=53, y=-166):
    return {"name": "blue-engine", "entities": [
        {"item": "transport-belt", "x": x - 0.5, "y": y + 0.5, "dir": "east"},
        {"item": "transport-belt", "x": x + 0.5, "y": y + 0.5, "dir": "north"}]}


class EngineDepot(unittest.TestCase):
    def test_inserter_takes_from_the_corner_and_drops_into_a_barred_chest(self):
        with Sandbox(FakeWorld()):
            (layout.PLANS / "blue-engine.json").write_text(json.dumps(lane()))
            p = fixes.engine_depot()
            self.assertEqual(p.problems, [])
            by = {e["item"]: e for e in p.entities}
            self.assertEqual((by["inserter"]["x"], by["inserter"]["y"], by["inserter"]["drop"]), (54.5, -165.5, "east"))
            self.assertEqual((by["iron-chest"]["x"], by["iron-chest"]["y"]), (55.5, -165.5))
            self.assertEqual(by["iron-chest"]["bar"], fixes.ENGINE_STACKS)
            self.assertIn("small-electric-pole", by)
            self.assertEqual(fixes.engine_depot_entries()[0]["chest"], [55.5, -165.5])

    def test_without_the_lane_it_is_a_problem_not_a_plan(self):
        with Sandbox(FakeWorld()):
            p = fixes.engine_depot()
            self.assertEqual(len(p.problems), 1)

    def test_ground_of_another_plan_is_a_problem(self):
        with Sandbox(FakeWorld()):
            plan = lane()
            plan["entities"].append({"item": "small-electric-pole", "x": 55.5, "y": -165.5})
            (layout.PLANS / "blue-engine.json").write_text(json.dumps(plan))
            self.assertTrue(fixes.engine_depot().problems)

    def test_depots_lists_only_generated_fixes(self):
        with Sandbox(FakeWorld()):
            self.assertEqual(fixes.depots(), [])
