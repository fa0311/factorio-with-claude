"""The stream camera shows only live ground (agent/cameraman.py Sight, agent/look.py)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import cameraman, look


def land(cx, cy):
    """Radars over x -320..320, y -480..160; charted out to 640 x 1280; black beyond."""
    if -10 <= cx < 10 and -15 <= cy < 5:
        return 2
    return 1 if abs(cx) < 20 and abs(cy) < 40 else 0


class Sight(unittest.TestCase):
    def setUp(self):
        self.clock = [100.0]
        self.calls = []
        query = cameraman.fake_sight(land)
        self.sight = cameraman.Sight(lambda *a: self.calls.append(a) or query(*a), now=lambda: self.clock[0])

    def test_live_ground_as_asked(self):
        self.assertEqual(self.sight.frame(0, -60, 0.5), (0, -60, 0.5, ""))

    def test_one_read_per_cell_and_ttl(self):
        for x in range(-40, 40, 8):
            self.sight.frame(x, -60, 0.5)
        self.assertEqual(len(self.calls), 1)
        self.clock[0] += cameraman.SIGHT_TTL + 1
        self.sight.frame(0, -60, 0.5)
        self.assertEqual(len(self.calls), 2)

    def test_reads_are_bounded(self):
        self.sight.frame(330, -60, 0.3)
        for _, _, r in self.calls:
            self.assertLessEqual(r, 8)

    def test_edge_is_framed_onto_live_ground(self):
        for x, zoom in ((290, 0.3), (330, 0.7), (300, 0.5)):
            fx, fy, fz, note = self.sight.frame(x, -60, zoom)
            self.assertIn(note, ("zoom", "shift"))
            vis, chart = self.sight.cover(*cameraman.view(fx, fy, fz))
            self.assertGreaterEqual(vis, cameraman.VIS_MIN)
            self.assertLessEqual(abs(fx - x), 30 / fz)  # the subject stays on screen

    def test_out_of_sight_is_refused(self):
        self.assertIsNone(self.sight.frame(-243, -937, 0.7))   # charted, no radar (2026-12-20)
        self.assertIsNone(self.sight.frame(839, 872, 0.5))     # black

    def test_no_answer_lets_the_look_through(self):
        s = cameraman.Sight(lambda *a: None, now=lambda: 0)
        self.assertEqual(s.frame(5, 6, 0.5)[3], "unknown")
        s = cameraman.Sight(lambda *a: "12", now=lambda: 0)   # a garbled reply
        self.assertEqual(s.frame(5, 6, 0.5)[3], "unknown")


class SelfTest(unittest.TestCase):
    def test_cameraman_selftest(self):
        # Its own process: the self test replaces module globals.
        out = subprocess.run([sys.executable, "-m", "agent.cameraman", "test"], capture_output=True, text=True,
                             timeout=60, cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertIn("live ground only", out.stdout)


class Look(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.hold = Path(self.dir.name) / "camera.json"
        patcher = mock.patch.object(look, "HOLD", self.hold)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.dir.cleanup)
        self.sight = cameraman.Sight(cameraman.fake_sight(land), now=lambda: 0)
        self.moves, self.said = [], []

    def run_look(self, *args, **kw):
        return look.look(*args, fit=self.sight.frame, move=lambda *a: self.moves.append(a), say=self.said.append, **kw)

    def test_live_point_moves_silently(self):
        self.assertEqual(self.run_look(0, -60, 0.6), (0, -60, 0.6))
        self.assertEqual(self.moves[0][:2], (0, -60))
        self.assertEqual(self.said, [])

    def test_edge_is_moved_with_a_warning(self):
        x, y, z = self.run_look(330, -60, 0.6)
        self.assertLess(x, 330)
        self.assertTrue(self.said and "instead" in self.said[0])
        self.assertEqual(json.loads(self.hold.read_text())["x"], x)

    def test_out_of_sight_warns_and_stays(self):
        self.assertIsNone(self.run_look(-243, -937, 0.6))
        self.assertEqual(self.moves, [])
        self.assertFalse(self.hold.exists())
        self.assertIn("Not moved", self.said[0])

    def test_force_goes_anyway(self):
        self.assertEqual(self.run_look(-243, -937, 0.6, force=True), (-243, -937, 0.6))
        self.assertEqual(len(self.moves), 1)


if __name__ == "__main__":
    unittest.main()
