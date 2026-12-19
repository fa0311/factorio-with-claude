"""Offline tests for agent/late.py: no game, no RCON, no files outside a temporary directory."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import late


def recipes_db():
    db = sqlite3.connect(":memory:")
    db.execute("create table ingredient(recipe text, item text, amount real, fluid int)")
    db.executemany("insert into ingredient values (?, ?, ?, 0)", [
        ("electric-furnace", "advanced-circuit", 5), ("electric-furnace", "steel-plate", 10),
        ("processing-unit", "advanced-circuit", 2)])
    return db


class AcDepot(unittest.TestCase):
    def bar(self, plans):
        with tempfile.TemporaryDirectory() as tmp:
            for name, ents in plans.items():
                (Path(tmp) / f"{name}.json").write_text(json.dumps({"name": name, "entities": ents}))
            with mock.patch.object(late, "PLANS", Path(tmp)):
                return late.ac_depot_bar(recipes_db(), list(plans) + ["missing"])

    def test_sized_from_the_plans(self):
        furnaces = [{"item": "electric-furnace", "x": i, "y": 0} for i in range(72)]
        # 72 furnaces x 5 advanced circuits = 360 = two stacks of 200
        self.assertEqual(self.bar({"rocket-smelt": furnaces}), 2)

    def test_at_least_one_stack(self):
        self.assertEqual(self.bar({"rocket-silo": [{"item": "rocket-silo", "x": 0, "y": 0}]}), 1)


if __name__ == "__main__":
    unittest.main()
