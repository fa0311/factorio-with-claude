"""Offline tests for agent/audit.py: every judge on a hand-made case. Nothing here reads or
writes runtime/, config/ or plans/, and nothing talks to the game; the secrets folder and the
agent folder used by the fixed-number scan are temporary directories."""
import shutil
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import audit as A, say


def status(**over):
    d = {"power": {"used_mw": 15.0, "capacity_mw": 39.6},
         "science": {"per_min": 22.0, "labs": {"working": 20, "missing_science_packs": 14}},
         "income": {"iron-plate": 1150, "copper-plate": 350},
         "build": {"teams": {"x": 3}, "unbuilt_plans": 5, "head": ["iron-9 10/100"]},
         "gates": [], "blocked": [],
         "health": {"director_heartbeat_s": 5, "alive": {"director": True, "client": True}}}
    d.update(over)
    return d


def game(**over):
    items = {n: {"made": 22.0, "used": 22.0} for n in ("automation-science-pack", "logistic-science-pack", "chemical-science-pack")}
    items.update({"iron-plate": {"made": 1170, "used": 1200}, "copper-plate": {"made": 350, "used": 300}})
    d = {"consumed_kw": 15800, "produced_kw": 15900, "gen_cap_kw": 39600, "labs": {"working": 21, "missing_science_packs": 13},
         "items": items, "depot": {"iron-plate": 400}}
    d.update(over)
    return d


def ids(found):
    return {f["id"] for f in found}


class Compare(unittest.TestCase):
    def test_off(self):
        self.assertFalse(A.off(100, 110))
        self.assertTrue(A.off(100, 200))
        self.assertFalse(A.off(0.2, 0.9, floor=1.0))   # tiny absolute gaps are noise

    def test_power_agrees(self):
        self.assertEqual(A.judge_power(status(), game()), [])

    def test_power_status_low(self):
        # today's case: the status line read 0.2 MW while 17 MW flowed
        found = A.judge_power(status(power={"used_mw": 0.2, "capacity_mw": 39.6}), game(consumed_kw=17000))
        self.assertIn("power-used", ids(found))

    def test_power_short(self):
        found = A.judge_power(status(power={"used_mw": 38.0, "capacity_mw": 39.6}),
                              game(consumed_kw=38000, produced_kw=38500))
        self.assertEqual([f["level"] for f in found if f["id"] == "power-short"], ["serious"])

    def test_power_dead(self):
        g = game(consumed_kw=0, produced_kw=0, plant={"generator:no_input_fluid": 40, "boiler:no_fuel": 13})
        found = A.judge_power(status(power={"used_mw": 3.4, "capacity_mw": 39.6}), g)
        self.assertIn("power-dead", ids(found))
        self.assertNotIn("power-dead", ids(A.judge_power(status(), game(plant={"generator:working": 44}))))

    def test_power_fuel_bound(self):
        g = game(consumed_kw=18000, labs={"working": 5, "low_power": 9, "no_power": 8},
                 plant={"generator:working": 20, "generator:no_input_fluid": 38, "boiler:no_fuel": 19, "boiler:working": 10})
        self.assertIn("power-fuel", ids(A.judge_power(status(power={"used_mw": 18, "capacity_mw": 52}), g)))

    def test_plant_ghosts(self):
        found = A.judge_power(status(), game(ghosts={"steam-engine": 4, "pipe": 1}))
        self.assertEqual([f["level"] for f in found if f["id"] == "plant-ghosts"], ["serious"])

    def test_labs_idle(self):
        g = game(labs={"working": 5, "missing_science_packs": 29})
        found = A.judge_science(status(science={"per_min": 22.0, "labs": {"working": 5, "missing_science_packs": 29}}), g)
        self.assertIn("labs-idle", ids(found))
        self.assertNotIn("labs", ids(found))

    def test_labs_mismatch(self):
        found = A.judge_science(status(), game(labs={"working": 2, "missing_science_packs": 40}))
        self.assertIn("labs", ids(found))

    def test_iron_deficit(self):
        g = game()
        g["items"]["iron-plate"] = {"made": 1150, "used": 2600}
        self.assertIn("iron-deficit", ids(A.judge_income(status(), g)))
        self.assertNotIn("iron-deficit", ids(A.judge_income(status(), game())))

    def test_depots(self):
        self.assertEqual(A.judge_depots({"iron-plate": 400}, {"iron-plate": 420}), [])
        self.assertIn("depot-iron-plate", ids(A.judge_depots({"iron-plate": 3000}, {"iron-plate": 400})))

    def test_ups(self):
        self.assertEqual(A.judge_ups(59.8), [])
        self.assertEqual(A.judge_ups(50)[0]["level"], "serious")
        self.assertEqual(A.judge_ups(56.5)[0]["level"], "warn")


class Census(unittest.TestCase):
    CENSUS = {"time": 1000, "problems": ["a: 3 of 4 furnaces have no fuel"],
              "drills": [{"region": "south", "ore": "iron-ore", "waiting_for_space_in_destination": 28},
                         {"region": "east", "ore": "iron-ore", "working": 12}],
              "furnaces": [{"region": "south", "no_fuel": 18}, {"region": "west", "working": 40}]}

    def test_blocked_and_fuel(self):
        found = A.judge_census(self.CENSUS, 1100)
        self.assertEqual({f["id"] for f in found if f["level"] == "serious"}, {"drills-blocked", "furnaces-nofuel"})

    def test_stale(self):
        self.assertIn("census-stale", ids(A.judge_census(self.CENSUS, 1000 + 3600)))

    def test_missing(self):
        self.assertIn("census-missing", ids(A.judge_census(None, 0)))


class Attention(unittest.TestCase):
    def test_old_items_and_owner(self):
        items = [{"source": "director", "id": "build:defense-ring-n", "since": 0, "text": "cannot be placed", "command": "bin/x"},
                 {"source": "guards", "id": "idle", "since": 1900, "text": "fresh", "command": ""}]
        found = A.judge_attention(items, None, 2000)
        self.assertEqual([f["owner"] for f in found], ["defence"])

    def test_census_items_not_cleared(self):
        census = {"problems": ["now wrong"]}
        items = [{"source": "census", "id": "fuel:x", "since": 10, "text": "over long ago", "command": ""}]
        self.assertIn("census-clear", ids(A.judge_attention(items, census, 20)))
        items[0]["text"] = "now wrong"
        self.assertNotIn("census-clear", ids(A.judge_attention(items, census, 20)))


class Workers(unittest.TestCase):
    def test_idle_error_needs_a_minute(self):
        state = {}
        crew = {"つむぎ": {"error": "take: not enough iron-plate", "queued": 0, "x": 1, "y": 2},
                "すみれ": {"error": "old", "doing": "walk", "queued": 3}}
        self.assertEqual(A.judge_workers(crew, state, 100), [])
        found = A.judge_workers(crew, state, 100 + A.WORKER_ERR_S)
        self.assertEqual(ids(found), {"worker:つむぎ"})
        # error gone: forgotten
        A.judge_workers({}, state, 300)
        self.assertEqual(state["worker_errors"], {})


class Building(unittest.TestCase):
    def test_idle(self):
        state = {}
        st = status(build={"teams": {}, "unbuilt_plans": 5, "head": []})
        self.assertEqual(A.judge_building(st, state, 0), [])
        self.assertEqual(A.judge_building(st, state, A.IDLE_S + 1)[0]["level"], "warn")
        self.assertEqual(A.judge_building(st, state, A.IDLE_SERIOUS_S + 1)[0]["level"], "serious")
        A.judge_building(status(), state, A.IDLE_SERIOUS_S + 2)
        self.assertNotIn("idle_since", state)

    def test_head_stuck(self):
        state = {}
        st = status(blocked=["iron-9: waiting for materials"])
        A.judge_building(st, state, 0)
        self.assertEqual(A.judge_building(st, state, 300), [])
        found = A.judge_building(st, state, A.HEAD_STUCK_S + 1)
        self.assertEqual(ids(found), {"head:iron-9"})
        self.assertIn("waiting for materials", found[0]["evidence"])
        self.assertEqual(found[0]["owner"], "base mines")
        moved = status(build={"teams": {"x": 1}, "unbuilt_plans": 5, "head": ["iron-9 11/100"]})
        self.assertEqual(A.judge_building(moved, state, A.HEAD_STUCK_S + 2), [])


class Health(unittest.TestCase):
    def test_beat_and_services(self):
        st = status(health={"director_heartbeat_s": 400, "alive": {"director": True, "client": False}})
        self.assertEqual(ids(A.judge_health(st)), {"director-beat", "services"})


class Rollback(unittest.TestCase):
    CRASH = ("Error while running event level::on_tick (ID 0)\nclaude/crew:320: attempt to compare number with nil\n"
             "stack traceback:\n")

    def test_tick_back(self):
        state = {}
        self.assertEqual(A.judge_rollback(state, 1296000, "", [], 0), [])
        found = A.judge_rollback(state, 1228816, self.CRASH, [], 10)
        self.assertEqual(found[0]["level"], "serious")
        self.assertIn("claude/crew:320", found[0]["evidence"])
        self.assertEqual(state["tick"], 1228816)
        self.assertEqual(A.judge_rollback(state, 1229000, self.CRASH, [], 20), [])

    def test_director_hangs(self):
        now = time.mktime((2026, 12, 19, 23, 30, 0, 0, 0, -1))
        lines = ["23:06:14 restarted director: no heartbeat for 137 s", "23:20:28 restarted director: no heartbeat for 134 s",
                 "21:00:00 restarted director: no heartbeat for 130 s", "23:02:29 hourly backup"]
        found = A.judge_rollback({}, None, "", lines, now)
        self.assertEqual(ids(found), {"director-hangs"})
        self.assertIn("2 times", found[0]["what"])


class ServerRestart(unittest.TestCase):
    def test_restart_with_error(self):
        now = time.mktime((2026, 12, 19, 23, 40, 0, 0, 0, -1))
        crash = ("Error while running event level::on_script_path_request_finished (ID 136)\n"
                 "LuaEntity API call when LuaEntity was invalid.\nstack traceback:\n\t[C]: in function '__index'\n"
                 "\tclaude/crew:977: in function 'handler'\n")
        found = A.judge_rollback({}, None, crash, ["23:31:54 restarted server: no process"], now)
        self.assertEqual(found[0]["level"], "serious")
        self.assertIn("claude/crew:977", found[0]["evidence"])
        self.assertEqual(A.judge_rollback({}, None, crash, ["20:31:54 restarted server: no process"], now), [])


class Lint(unittest.TestCase):
    def test_errors_only_unique_ids(self):
        report = {"findings": [
            {"rule": "gate", "level": "E", "plan": "robots-1", "x": None, "y": None, "text": "needs battery", "fix": "a"},
            {"rule": "gate", "level": "E", "plan": "robots-1", "x": None, "y": None, "text": "needs engines", "fix": "b"},
            {"rule": "producer", "level": "W", "plan": "x-iron-01", "text": "w"}]}
        found = A.judge_lint(report)
        self.assertEqual(len(ids(found)), 2)
        self.assertEqual({f["owner"] for f in found}, {"robots"})


class Privacy(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit-secrets-"))
        (self.dir / "rcon-password").write_text("made-up-secret-77\n")
        self.patch = mock.patch.object(say, "SECRETS", self.dir)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_clean_text(self):
        self.assertEqual(A.judge_privacy({"hud": "鉄板 1193 /分"}), [])

    def test_private_text_not_copied(self):
        found = A.judge_privacy({"hud": "mail me at someone@example.com"})
        self.assertEqual(found[0]["level"], "serious")
        self.assertNotIn("example.com", str(found))

    def test_player_name(self):
        found = A.judge_privacy({"speech": "ようこそ PlayerX さんなのだ"}, ["PlayerX"])
        self.assertIn("privacy-name:speech", ids(found))
        self.assertNotIn("PlayerX", str(found))

    def test_spoken_filter(self):
        self.assertTrue(A.SPOKEN.search("のだ"))
        self.assertFalse(A.SPOKEN.search("following abc.jsonl"))


class Numbers(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit-agent-"))
        (self.dir / "director.py").write_text("CREW = 240        # builders out at once\nEVERY = 180  # seconds\n")
        (self.dir / "garrison.py").write_text("TURRET_RANGE = 18     # the game's range\nFAR = 130  # tiles from the base\nx = 99\n")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_classify(self):
        rows = {r["name"]: r for r in A.numbers(self.dir)}
        self.assertEqual(set(rows), {"CREW", "EVERY", "TURRET_RANGE", "FAR"})
        self.assertEqual(rows["CREW"]["class"], "should scale")
        self.assertEqual(rows["EVERY"]["class"], "timing")
        self.assertEqual(rows["TURRET_RANGE"]["class"], "physics")
        self.assertEqual(rows["FAR"]["class"], "should scale")
        s = A.numbers_summary(list(rows.values()))
        self.assertEqual(set(s["worst_by_owner"]), {"builders", "military"})


class Merge(unittest.TestCase):
    def test_first_seen_kept(self):
        old = [{"id": "a", "first_seen": 5}]
        found = A.merge([{"id": "a"}, {"id": "b"}], old, 100)
        self.assertEqual([(f["first_seen"], f["new"]) for f in found], [(5, False), (100, True)])

    def test_summary_japanese(self):
        line = A.summary_ja([{"level": "serious", "new": True, "what": "x"}], 59.9)
        self.assertIn("重大 1", line)


if __name__ == "__main__":
    unittest.main()
