"""The narrator's progress digest and camera hints (agent/narrator_digest.py, agent/narrator.py).
Offline: no game, no RCON; files only in a temporary directory."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import look, narrator, narrator_digest as digest, streamfacts
from agent.narrator_events import MINOR, Event

CENSUS = {
    "time": 0,
    "stats": {"iron-ore": {"made": 1078.2, "used": 1217}, "iron-plate": {"made": 1220.8, "used": 1843},
              "copper-plate": {"made": 303.4, "used": 322}, "steel-plate": {"made": 82.4, "used": 29}},
    "drills": [{"region": "南西の鉄鉱山", "ore": "iron-ore", "working": 15, "waiting_for_space_in_destination": 2},
               {"region": "東の鉄鉱山", "ore": "iron-ore", "working": 12, "waiting_for_space_in_destination": 5},
               {"region": "南の鉄鉱山", "ore": "iron-ore", "waiting_for_space_in_destination": 28},
               {"region": "東の油田", "ore": "crude-oil", "working": 2}],
    "furnaces": [{"region": "南東の銅鉱山", "no_fuel": 31, "working": 17}, {"region": "弾薬庫", "working": 2}],
}
GARRISON = {"fighters": {"けんいち": {"seen": True}, "じゅんいち": {"seen": True}, "こういち": {"seen": False}},
            "summary": {"posts_manned": 6, "kills": 223}}
ASSAULT = {"waves": {"E": {"phase": "muster"}, "N": {"phase": "muster"}},
           "workers": {"いわきち": {}, "くまきち": {}, "とらきち": {}},
           "cleared": [], "history": [[1, 145, 0, None]]}
EXPLORE = {"now": {"counts": {"iron-ore": 19, "copper-ore": 21, "coal": 22, "stone": 19, "uranium-ore": 5, "crude-oil": 16}}}
ARSENAL = {"made": {"firearm-magazine": 494}, "crew": {"うめきち": {}, "まつきち": {}}}
FACTS = {"time": 1000, "flow": {"automation-science-pack": 18, "logistic-science-pack": 20, "chemical-science-pack": 22,
                                "iron-plate": 1151}, "power": {"used": 16069.7, "cap": 46740}}

NAMES = list(GARRISON["fighters"]) + list(ASSAULT["workers"]) + list(ARSENAL["crew"])


def all_facts():
    return (digest.census_facts(CENSUS) + digest.garrison_facts(GARRISON) + digest.assault_facts(ASSAULT) +
            digest.explore_facts(EXPLORE) + digest.arsenal_facts(ARSENAL) + digest.look_facts(FACTS, 1000))


class Facts(unittest.TestCase):
    def test_numbers_come_from_the_files(self):
        found = {t: (v, text) for t, v, text in all_facts()}
        self.assertIn("鉄の採掘機27台が2か所", found["mines"][1])     # working iron drills only
        self.assertIn("鉄鉱石を毎分約1100個", found["mines"][1])
        self.assertIn("62台のうち35台", found["mines_blocked"][1])
        self.assertIn("炉が19基", found["plates"][1])
        self.assertIn("鉄板が毎分約1200枚", found["plates"][1])
        self.assertIn("常備軍2人が6か所", found["garrison"][1])        # only fighters seen in the game
        self.assertIn("223体", found["garrison"][1])
        self.assertIn("攻略部隊3人が2方面", found["assault_muster"][1])
        self.assertIn("鉄19か所", found["explore"][1])
        self.assertIn("弾倉を494個", found["arsenal"][1])
        self.assertIn("毎分60個", found["science"][1])
        self.assertIn("16メガワット", found["power"][1])
        self.assertIn("34%", found["power"][1])
        self.assertNotIn("assault_cleared", found, "nothing cleared yet: nothing to say about it")

    def test_lines_are_in_character_and_private(self):
        for topic, value, text in all_facts() + [("assault_cleared",) + digest.assault_facts(
                dict(ASSAULT, cleared=[{"x": 1, "y": 2}]))[0][1:]]:
            self.assertTrue(text.rstrip("！。").endswith("のだ"), text)
            self.assertLessEqual(narrator._width(text), 3 * 76 - 12, text)
            for bad in ["/", "\\", "@", "None", "{", "_"] + NAMES:
                self.assertNotIn(bad, text, text)

    def test_missing_or_stale_sources_say_nothing(self):
        self.assertEqual(digest.census_facts(None) + digest.garrison_facts({}) + digest.assault_facts(None) +
                         digest.explore_facts({"now": {}}) + digest.arsenal_facts({}), [])
        self.assertEqual(digest.look_facts(FACTS, 1000 + digest.FRESH + 1), [])

    def test_about(self):
        self.assertEqual(digest.about(57.4), "57")
        self.assertEqual(digest.about(1078.2), "約1100")
        self.assertEqual(digest.about(1200), "1200")


class Choosing(unittest.TestCase):
    def test_news_is_relative(self):
        self.assertTrue(digest.news(5, None))
        self.assertFalse(digest.news(105, 100))
        self.assertTrue(digest.news(100 * (1 + digest.CHANGE), 100))
        self.assertTrue(digest.news(1, 0))
        self.assertTrue(digest.news(10000 * (1 - digest.CHANGE), 10000), "a drop is news too")

    def test_rotation_and_no_repeats(self):
        memory, said = {}, []
        for i in range(30):
            found = digest.pick(all_facts(), memory)
            if not found:
                break
            digest.mark(memory, *found, now=i)
            said.append(found[2])
        self.assertEqual(len(said), len(set(said)), "never the same line twice")
        self.assertEqual(len(said), len(all_facts()), "every topic once, then silence while nothing moves")
        moved = [(t, v * 2, text + "!") if t == "science" else (t, v, text) for t, v, text in all_facts()]
        self.assertEqual(digest.pick(moved, memory)[0], "science", "a topic whose number moved comes back")

    def test_oldest_topic_first(self):
        memory = {"topics": {"a": [10, 1], "b": [5, 1]}}
        self.assertEqual(digest.pick([("a", 9, "x"), ("b", 9, "y")], memory)[0], "b")


class Camera(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="narrator-test-"))
        self.patches = [mock.patch.object(look, "HOLD", self.dir / "camera.json"),
                        mock.patch.object(digest, "SUBJECT", self.dir / "camera-subject.json"),
                        mock.patch.object(streamfacts, "where", lambda x, y, *a: "拠点の南")]
        for p in self.patches:
            p.start()
        self.moves = []

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def hint(self, now, memory):
        return digest.hint(10, 20, "巣をつぶした: 拠点の南", now, memory=memory, move=lambda *a: self.moves.append(a))

    def test_hint_holds_the_camera_with_a_label(self):
        memory = {}
        self.assertTrue(self.hint(1000, memory))
        hold = json.loads(look.HOLD.read_text(encoding="utf-8"))
        self.assertEqual((hold["x"], hold["y"], hold["by"]), (10, 20, "narrator"))
        self.assertEqual(hold["until"], 1000 + digest.HINT_SECONDS)
        self.assertTrue(10 <= digest.HINT_SECONDS <= 20)
        self.assertEqual(len(self.moves), 1)
        self.assertFalse(self.hint(1000 + digest.HINT_GAP - 1, memory), "hints are spaced")
        self.assertTrue(self.hint(1000 + digest.HINT_GAP, memory))

    def test_never_over_someone_elses_hold_or_a_fight(self):
        look.HOLD.write_text(json.dumps({"x": 0, "y": 0, "until": 2000}))
        self.assertFalse(self.hint(1000, {}))
        self.assertTrue(self.hint(2001, {}), "a hold that ended is free")
        look.HOLD.unlink()
        digest.SUBJECT.write_text(json.dumps({"kind": "fight", "time": 3000}))
        self.assertFalse(self.hint(3001, {}))
        self.assertTrue(self.hint(3000 + digest.HINT_SECONDS, {}))

    def test_new_clears(self):
        memory = {}
        self.assertEqual(digest.new_clears({"cleared": [{"x": 1, "y": 1}]}, memory), [], "the first look is the baseline")
        self.assertEqual(digest.new_clears({"cleared": [{"x": 1, "y": 1}, {"x": 5, "y": 6}]}, memory), [(5, 6)])
        self.assertEqual(digest.new_clears({"cleared": [{"x": 1, "y": 1}, {"x": 5, "y": 6}]}, memory), [])

    def test_roboport_spots(self):
        plans = {"robots-1": {"roboport": [-21, -55, 18, -103], "pole": [0, 0]}, "x": None}
        self.assertEqual(digest.roboport_spots(plans), {(-21, -55), (18, -103)})


class Narrator(unittest.TestCase):
    def make(self):
        said = []
        n = narrator.Narrator(dry=True, hud=False, out=said.append)
        return n, said

    def test_digest_is_spoken_once_per_interval(self):
        n, said = self.make()
        with mock.patch.object(digest, "facts", lambda now, snap: all_facts()):
            n._digest({}, 1000)
            n.speak_one(1000)
            n._digest({}, 1000 + narrator.MIN_GAP)
            n.speak_one(1000 + narrator.MIN_GAP)
            self.assertEqual(sum("[digest]" in line for line in said), 1, said)
            t = 1000 + digest.DIGEST_EVERY
            n._digest({}, t)
            n.speak_one(t)
        lines = [line.split("] ", 1)[1] for line in said if "[digest]" in line]
        self.assertEqual(len(lines), 2)
        self.assertNotEqual(lines[0], lines[1])

    def test_other_news_goes_first(self):
        n, said = self.make()
        n.offer([Event("plan_done", "b", 1, {"plan": "iron-2", "total": 160})], 1000)
        with mock.patch.object(digest, "facts", lambda now, snap: all_facts()):
            n._digest({}, 1000)
        n.speak_one(1000)
        self.assertIn("[plan_done]", said[0])
        n.speak_one(1000 + narrator.MIN_GAP)
        self.assertIn("[digest]", said[1])

    def test_first_roboport(self):
        n, said = self.make()
        with mock.patch.object(digest, "where", lambda x, y: "拠点の真ん中"):
            self.assertEqual(n._roboport({"roboports": []}, 1000), [])
            events = n._roboport({"roboports": [(-21.0, -55.0)]}, 1000)
            self.assertEqual(n._roboport({"roboports": [(-21.0, -55.0)]}, 1001), [], "the first one only")
        n.offer(events, 1000)
        n.speak_one(1000)
        self.assertIn("ロボポート", said[0])
        self.assertTrue(said[0].endswith("のだ。"))

    def test_outage_is_a_share(self):
        self.assertFalse(narrator.outage({}))
        self.assertTrue(narrator.outage({"lab": {"no_power": 8}, "assembler": {"working": 2}}))
        self.assertFalse(narrator.outage({"lab": {"no_power": 8}, "assembler": {"working": 200}}))

    def test_notable_flow_is_relative(self):
        flow = {"iron-plate": 1000, "wood": 0.5, "pipe": 66}
        self.assertEqual(set(narrator._notable_flow(flow)), {"iron-plate", "pipe"})


class Where(unittest.TestCase):
    def test_scales_with_the_factory(self):
        self.assertEqual(streamfacts.where(5, 5, (0, 0), 100), "拠点の真ん中")
        self.assertEqual(streamfacts.where(0, 30, (0, 0), 100), "拠点の南")
        self.assertEqual(streamfacts.where(0, 300, (0, 0), 100), "拠点の南の遠く")
        self.assertEqual(streamfacts.where(0, 300, (0, 0), 1000), "拠点の南", "the same place is near in a big factory")


if __name__ == "__main__":
    unittest.main()
