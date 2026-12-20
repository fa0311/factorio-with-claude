"""oil2-coal as saved: its coal comes from an even tap on coal-nw-export's trunk (the home
patch's free coal it first mined ran out), and its belt starts on that tap's free output."""
import json
import pathlib
import unittest

from agent import expand, oil2, pyfeed

PLANS = pathlib.Path(__file__).resolve().parent.parent / "plans"


def _load(name):
    return json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))


@unittest.skipUnless((PLANS / "oil2-coal.json").exists() and (PLANS / "coal-nw-export.json").exists(), "no plans")
class Oil2Coal(unittest.TestCase):
    def setUp(self):
        self.plan = _load("oil2-coal")
        self.tap = self.plan["x"]["splice"][0]

    def test_no_drills_on_the_spent_home_coal(self):
        self.assertFalse([e for e in self.plan["entities"] if e["item"] == "electric-mining-drill"])

    def test_the_tap_fits_the_trunk_and_leads_to_the_start(self):
        ents = _load(self.tap["plan"])["entities"]
        out, msgs = expand.splice(ents, tuple(self.tap["tl"]), self.tap["dir"], self.tap.get("priority"))
        self.assertEqual(msgs, [])
        tap = {**self.tap, "tl": tuple(self.tap["tl"])}
        self.assertIn(tuple(self.tap["start"]), pyfeed.feed_starts(out, tap))
        self.assertIsNone(self.tap.get("priority"))          # even: the trunk's own consumers share

    def test_the_belt_starts_on_the_free_output_and_ends_at_the_coal_inlet(self):
        at = {(round(e["x"] - 0.5), round(e["y"] - 0.5)) for e in self.plan["entities"]}
        self.assertIn(tuple(self.tap["start"]), at)
        q = _load("oil2-plastic")["entities"]
        head = min((e for e in q if e["item"] == "transport-belt" and e.get("dir") == "east"), key=lambda e: e["x"])
        inlet = (round(head["x"] - 0.5) - 1, round(head["y"] - 0.5))
        self.assertIn(inlet, at)

    def test_pinned_tap_is_used_when_pyfeed_has_one(self):
        if "oil2-coal" in pyfeed.SPLICES:
            self.assertEqual(tuple(pyfeed._taps("oil2-coal")[0]["tl"]), tuple(self.tap["tl"]))
        self.assertEqual(oil2.COAL_TAP["plan"], "coal-nw-export")


if __name__ == "__main__":
    unittest.main()
