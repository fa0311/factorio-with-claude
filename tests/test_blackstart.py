"""The NW plant's black start: the power switch, its wiring in a plan, and the sentinel's steps."""
import math
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from agent import build, outposts, sentinel


GATE = {"switch": (-362, -411), "island": (-365.5, -407.5), "base": (-358.5, -414.5), "site": (-440, -430, -340, -325)}


def boilers(fuel, n=10):
    return [{"x": -384, "y": -410 + 4 * i, "fuel": fuel, "burning": 0} for i in range(n)]


class Gate(unittest.TestCase):
    def test_geometry(self):
        g = outposts.nw_gate()
        # the two poles never wire by themselves (small 7.5, medium 9) ...
        self.assertGreater(math.dist(g["island"], g["base"]), 9)
        # ... and the switch reaches both (a small pole wires 7.5)
        for end in ("island", "base"):
            self.assertLessEqual(math.dist(g[end], g["switch"]), 7)
        self.assertTrue(outposts.on_base_side(outposts.NW_GATE["base"]))
        self.assertFalse(outposts.on_base_side(outposts.NW_GATE["island"]))
        self.assertEqual(outposts.NW_LINE[0], outposts.NW_GATE["base"])


class Wires(unittest.TestCase):
    def test_place_carries_the_wires_and_kit_the_cables(self):
        ent = {"item": "power-switch", "x": -362, "y": -411, "wires": [[-365.5, -407.5], [-358.5, -414.5]]}
        plan = {"entities": [ent]}
        info = {"entities": [{}]}
        cmds = build.orders(plan, info, mock.Mock(takes={}, ordered_crafts=lambda: []), [0], [(-362, -409)])
        place = [c for c in cmds if c["type"] == "place"][0]
        self.assertEqual(place["wires"], ent["wires"])
        stock = mock.Mock()
        kit = build.Kit(stock)
        got = []
        kit._obtain = lambda item, n, top: got.append((item, n))
        stock.copy.return_value = stock
        self.assertIsNone(kit.add(ent))
        self.assertEqual(kit.need, Counter({"power-switch": 1, "copper-cable": 2}))

    def test_rewire_a_standing_switch(self):
        ent = {"item": "power-switch", "x": -362, "y": -411, "wires": [[-365.5, -407.5], [-358.5, -414.5]], "_adjust": True}
        cmds = build.orders({"entities": [ent]}, {"entities": [{"exists": True, "rotate": True}]},
                            mock.Mock(takes={}, ordered_crafts=lambda: []), [0], [(-362, -409)])
        rot = [c for c in cmds if c["type"] == "rotate"][0]
        self.assertEqual(rot["wires"], ent["wires"])
        self.assertNotIn("dir", rot)


class Steps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = sentinel.Sentinel(log=lambda *a: None, alerts=Path(self.tmp.name) / "alerts.json")
        self.sent = []
        self.s.send = lambda name, cmds, kind, status, leaving: (self.sent.append((name, cmds, kind)),
                                                                 self.s.tasked.__setitem__(name, kind))
        self.live = {"on": True, "wired": 2, "island": 1, "base": 1}

    def tearDown(self):
        self.tmp.cleanup()

    def step(self, now, fuel):
        self.s.next_switch = 0
        free = [n for n in sentinel.RESCUE if n not in self.s.tasked]
        with mock.patch.object(sentinel, "fuel_run", return_value=([{"type": "refuel"}], "coal")):
            return self.s.blackstart({}, set(), now, {"boiler_list": boilers(fuel)}, free, gate=GATE,
                                     read=lambda g: dict(self.live))

    def test_open_fuel_close(self):
        self.assertTrue(self.step(1000, 0))
        name, cmds, kind = self.sent[-1]
        self.assertEqual(kind, "coal")
        toggle = [c for c in cmds if c["type"] == "toggle"][0]
        self.assertIs(toggle["state"], False)
        self.assertLess(cmds.index(toggle), cmds.index({"type": "refuel"}))   # open first, then fuel
        self.assertEqual(self.s.gate["phase"], "opening")
        self.live["on"] = False
        self.live["island"] = 2
        self.step(1010, 0)
        self.assertEqual(self.s.gate["phase"], "open")
        self.s.tasked.clear()   # the run is over
        self.step(1100, 10)
        self.step(1100 + sentinel.CLOSE_HOLD - 1, 10)
        self.assertEqual(self.s.gate["phase"], "open")   # not yet: the plant has to hold
        self.step(1100 + sentinel.CLOSE_HOLD + 1, 10)
        self.assertEqual(self.s.gate["phase"], "closing")
        name, cmds, kind = self.sent[-1]
        self.assertEqual(kind, "switch")
        self.assertIs([c for c in cmds if c["type"] == "toggle"][0]["state"], True)
        self.live["on"] = True
        self.assertFalse(self.step(1300, 10))
        self.assertEqual(self.s.gate["phase"], "closed")
        # persisted
        again = sentinel.Sentinel(log=lambda *a: None, alerts=Path(self.tmp.name) / "alerts.json")
        self.assertEqual(again.gate["phase"], "closed")

    def test_stays_open_while_the_base_is_dark(self):
        self.s.gate.update(phase="open", since=0)
        self.live["on"] = False
        self.s.tasked["まもり"] = "coal"
        home = [{"x": 40, "y": -30 + 4 * i, "fuel": 0, "burning": 0} for i in range(6)]
        run = lambda now: self.s.blackstart({}, set(), now, {"boiler_list": boilers(10) + home}, [], gate=GATE,
                                            read=lambda g: dict(self.live))
        self.s.next_switch = 0
        run(100)
        self.s.next_switch = 0
        run(100 + sentinel.CLOSE_HOLD + 5)
        self.assertEqual(self.s.gate["phase"], "open")   # the plant would carry the dark base alone
        for b in home[:3]:
            b["fuel"] = 5
        self.s.tasked.clear()
        self.s.next_switch = 0
        free = [n for n in sentinel.RESCUE]
        self.s.blackstart({}, set(), 400, {"boiler_list": boilers(10) + home}, free, gate=GATE,
                          read=lambda g: dict(self.live))
        self.assertEqual(self.s.gate["phase"], "closing")

    def test_a_dip_restarts_the_hold(self):
        self.s.gate.update(phase="open", since=0)
        self.live["on"] = False
        self.s.tasked["まもり"] = "coal"   # a fuel run is under way: no second one
        self.step(100, 10)
        self.step(150, 0)
        self.step(100 + sentinel.CLOSE_HOLD + 5, 10)
        self.assertEqual(self.s.gate["phase"], "open")

    def test_closed_when_nothing_is_wrong(self):
        self.assertFalse(self.step(1000, 10))
        self.assertEqual(self.sent, [])
        self.live["on"] = False   # open with no black start running: close it
        self.step(1020, 10)
        self.assertEqual(self.sent[-1][2], "switch")
        self.assertIs(self.sent[-1][1][-1]["state"], True)

    def test_no_switch_no_black_start(self):
        self.live = {}
        self.assertFalse(self.step(1000, 0))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
