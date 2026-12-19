"""agent/threat.py: the threat picture (evolution steps, verdict). What to build or research
against it is decided by the perimeter ring, the scheduler's defence gate and agent/techplan.py."""
import unittest
from unittest import mock

from agent import threat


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

    def test_no_escalation_left(self):
        """The old escalation (fixed defence plans in order, the RESEARCH group) is gone."""
        for name in ("escalate", "queue_research", "RESEARCH", "QUEUE"):
            self.assertFalse(hasattr(threat, name), name)


if __name__ == "__main__":
    unittest.main()
