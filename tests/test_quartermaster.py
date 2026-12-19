"""Offline tests for agent/quartermaster.py: a hauler stuck in a restart loop leaves."""
import tempfile
import time
import unittest
from pathlib import Path

from agent import quartermaster as Q


def loop(name, *spots):
    return {"name": name, "route": [((x, y), [{"x": x, "y": y}]) for x, y in spots]}


class Bench(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = Q.UNSERVED
        Q.UNSERVED = Path(self.tmp.name) / "unserved.json"

    def tearDown(self):
        Q.UNSERVED = self.old
        self.tmp.cleanup()

    def now(self, hh, mm, ss):
        t = time.localtime()
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hh, mm, ss, 0, 0, -1))

    def test_failures_count_the_same_error(self):
        text = ("22:41:17 すみれ stopped (walk: no path to -1,-17); restarting the job\n"
                "22:41:50 すみれ stopped (walk: no path to -1,-17); restarting the job\n"
                "22:41:55 たろう stopped (x); restarting the job\n")
        f = Q.failures(text, 22 * 3600 + 42 * 60)
        self.assertEqual(f, {"すみれ": ("walk: no path to -1,-17", 2)})

    def test_old_lines_do_not_count(self):
        text = "21:00:00 すみれ stopped (a); restarting the job\n22:41:50 すみれ stopped (a); restarting the job\n"
        self.assertEqual(Q.failures(text, 22 * 3600 + 42 * 60)["すみれ"][1], 1)

    def test_twice_the_same_way_leaves_the_roster(self):
        text = ("22:41:17 すみれ stopped (walk: no path); restarting the job\n"
                "22:41:50 すみれ stopped (walk: no path); restarting the job\n")
        state = {}
        loops = [loop("あやめ", (0, 0)), loop("すみれ", (-317, -347), (-320, -350))]
        keep, notes = Q.bench(state, loops, now=self.now(22, 42, 0), text=text)
        self.assertEqual([lp["name"] for lp in keep], ["あやめ"])
        self.assertIn("すみれ", state["qm_benched"])
        self.assertIn("2 turrets", notes[0])
        self.assertIn("-317", Q.UNSERVED.read_text())
        # still benched on the next tick, even when the log is quiet
        keep, _ = Q.bench(state, loops, now=self.now(22, 43, 0), text="")
        self.assertEqual([lp["name"] for lp in keep], ["あやめ"])

    def test_bench_expires(self):
        state = {"qm_benched": {"すみれ": {"error": "x", "since": 0}}}
        keep, _ = Q.bench(state, [loop("すみれ", (1, 1))], now=Q.BENCH_FOR + 10, text="")
        self.assertEqual(len(keep), 1)

    def test_different_errors_do_not_bench(self):
        text = ("22:41:17 すみれ stopped (a); restarting the job\n"
                "22:41:50 すみれ stopped (b); restarting the job\n")
        keep, _ = Q.bench({}, [loop("すみれ", (1, 1))], now=self.now(22, 42, 0), text=text)
        self.assertEqual(len(keep), 1)


if __name__ == "__main__":
    unittest.main()
