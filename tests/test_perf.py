"""agent/perf.py and the hot paths of the Lua it measures. No game, no RCON, no files outside a
temporary directory."""
import re
import tempfile
import unittest
from pathlib import Path

from agent import perf

ROOT = Path(__file__).resolve().parent.parent


def state(ups=60.0, at=1000.0, tick_share=0.1, workers=200, crew_ms=2.0, parts=False):
    return {
        "last": {"at": at, "ups": ups, "share": ups / perf.TICK_RATE, "workers": workers},
        "profile": {"at": at, "tick_share": tick_share, "workers": workers, "parts": parts,
                    "rows": [{"module": "crew", "handler": "on_tick", "ms_per_tick": crew_ms},
                             {"module": "camera", "handler": "on_tick", "ms_per_tick": 0.01}]},
    }


class Governor(unittest.TestCase):
    def test_full_speed_is_ok_and_has_room(self):
        s = state()
        self.assertEqual(perf.ups_share(s, now=1001), 1.0)
        self.assertTrue(perf.ups_ok(s, now=1001))
        # speed term 1.0, script term 1 - 0.1 / 0.5 = 0.8
        self.assertAlmostEqual(perf.headroom(s, now=1001), 0.8)

    def test_slow_server_has_no_room_and_roles_shrink_in_proportion(self):
        s = state(ups=54.0)
        self.assertFalse(perf.ups_ok(s, now=1001))
        self.assertEqual(perf.headroom(s, now=1001), 0.0)
        # 0.9 of full speed against the 0.95 floor: 100 workers become 94
        self.assertEqual(perf.allow("garrison", 100, s, now=1001), int(100 * 0.9 / perf.UPS_OK))

    def test_headroom_is_the_smaller_of_speed_and_script_budget(self):
        s = state(ups=58.5, tick_share=0.0)
        speed = (58.5 / 60 - perf.UPS_OK) / (1 - perf.UPS_OK)
        self.assertAlmostEqual(perf.headroom(s, now=1001), round(speed, 3))

    def test_allow_grows_by_the_role_share_of_what_fits(self):
        s = state()
        cost = perf.per_worker_share(s)
        self.assertAlmostEqual(cost, 2.0 / 200 / (1000 / 60))
        fit = perf.headroom(s, now=1001) * perf.SCRIPT_SHARE / cost
        self.assertEqual(perf.allow("explore", 10, s, now=1001), 10 + int(fit * perf.SHARES["explore"]))
        self.assertEqual(perf.allow("nobody", 10, s, now=1001), 10)

    def test_stale_or_missing_data_never_blocks(self):
        s = state(ups=30.0, at=0.0)
        self.assertIsNone(perf.ups_share(s, now=perf.FRESH + 1))
        self.assertTrue(perf.ups_ok(s, now=perf.FRESH + 1))
        self.assertEqual(perf.headroom(s, now=perf.FRESH + 1), 1.0)
        self.assertEqual(perf.allow("garrison", 7, s, now=perf.FRESH + 1), 7)
        self.assertTrue(perf.ups_ok({}, now=1))
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(perf.load_state(Path(d) / "missing.json"), {})

    def test_a_profile_with_crew_parts_does_not_price_workers(self):
        self.assertIsNone(perf.per_worker_share(state(parts=True)))
        self.assertEqual(perf.allow("garrison", 5, state(parts=True), now=1001), 5)


class Report(unittest.TestCase):
    TEXT = "\n".join([
        "tick 1300",
        "workers 180",
        "perf crew on_tick 300 Duration: 600.500000ms",
        "perf crew on_script_path_request_finished 9 Duration: 0.530000ms",
        "perf endgame on_tick 300 Duration: 52.360000ms",
        "crewpart overhead 1000 Duration: 2.000000ms",
        "crewpart cmd walk 100 Duration: 1.000000ms",
        "crewpart chart 1000 Duration: 3.000000ms",
        "crewticks 300",
    ])

    def test_parse(self):
        r = perf.parse_report(self.TEXT)
        self.assertEqual(r["tick"], 1300)
        self.assertEqual(r["workers"], 180)
        self.assertIn(("crew", "on_tick", 300, 600.5), r["rows"])
        self.assertIn(("endgame", "on_tick", 300, 52.36), r["rows"])
        self.assertIn(("cmd walk", 100, 1.0), r["parts"])

    def test_parts_pay_back_the_timing(self):
        parts = perf.correct_parts(perf.parse_report(self.TEXT)["parts"], 300)
        by = {p["section"]: p for p in parts}
        self.assertNotIn("overhead", by)
        self.assertAlmostEqual(by["chart"]["ms"], 1.0)          # 3 ms - 1000 calls x 2 us
        self.assertAlmostEqual(by["cmd walk"]["ms"], 0.8)       # 1 ms - 100 calls x 2 us
        self.assertAlmostEqual(by["cmd walk"]["us_per_call"], 8.0)
        self.assertEqual(parts[0]["section"], "chart")


class Record(unittest.TestCase):
    def test_history_is_bounded(self):
        s = {}
        for i in range(10):
            perf.record(s, {"at": i, "ups": 60, "rtt": 0.01, "workers": i, "paths": 0}, history=4)
        self.assertEqual([h["at"] for h in s["history"]], [6, 7, 8, 9])
        prof = {"at": 1, "ms_per_tick": 2.0, "rows": [{"module": "crew", "handler": "on_tick", "ms_per_tick": 2.0}]}
        perf.record(s, prof=prof)
        self.assertEqual(s["profile"], prof)
        self.assertEqual(s["profiles"][-1]["top"], [["crew", "on_tick", 2.0]])


class Roles(unittest.TestCase):
    def test_pools_in_order_players_first(self):
        pools = [("builder", {"a"}), ("garrison", {"a", "b"})]
        workers = {"a": ["walk", 0, 0, 0, 0], "b": ["wait", 1, 0, 0, 0], "c": ["", 0, 1, 0, 0],
                   "Claude": ["", 0, 0, 0, 1]}
        self.assertEqual(perf.classify(workers, pools), {"builder": 1, "garrison": 1, "other": 1, "player": 1})
        self.assertEqual(perf.summarise(workers), {"doing": {"idle": 2, "walk": 1, "wait": 1}, "armed": 1, "brave": 1})

    def test_the_real_pools_load(self):
        roles = dict(perf._pools())
        self.assertIn("builder", roles)
        self.assertIn("garrison", roles)


class Shell(unittest.TestCase):
    """The timing shell: the original source comes back unchanged (what UNWRAP does in Lua)."""

    def unwrap(self, wrapped):
        tail = perf.CLOSE + perf.FOOT
        self.assertTrue(wrapped.startswith(perf.HEAD) and wrapped.endswith(tail))
        at = wrapped.find(perf.OPEN)
        return wrapped[at + len(perf.OPEN):len(wrapped) - len(tail)]

    def test_round_trip(self):
        src = 'local M = {}\nM.on_tick = function() end\nreturn M\n'
        wrapped = perf.HEAD + 'local __name = "crew"\n' + perf.OPEN + src + perf.CLOSE + perf.FOOT
        self.assertEqual(self.unwrap(wrapped), src)

    def test_shell_makes_profilers_only_when_running(self):
        # A client that joins while a module is wrapped compiles it in on_load: no profiler there.
        top = perf.FOOT.split("local function timed")[0]
        self.assertNotIn("create_profiler", top)
        self.assertIn("sp.reset()", perf.FOOT)     # restart() would keep adding up the old time

    def test_lua_literal_never_closes_early(self):
        for text in ["plain", "a ]] b", "x ]=] y ]==]", "ends with ]", "ends with ]="]:
            lit = perf._q(text)
            m = re.match(r"\[(=*)\[\n", lit)
            close = "]" + m.group(1) + "]"
            self.assertEqual(lit[len(m.group(0)):len(lit) - len(close)], text)
            self.assertEqual(lit.find(close, len(m.group(0))), len(lit) - len(close))


def lua_function(source, header):
    """The text of one top-level Lua function, from its header to the next top-level `end`."""
    start = source.index(header)
    end = source.index("\nend\n", start)
    return source[start:end]


class CrewHotPath(unittest.TestCase):
    """What crew does for every worker on every tick stays cheap (docs/perf.md)."""

    @classmethod
    def setUpClass(cls):
        cls.src = (ROOT / "lua" / "modules" / "crew.lua").read_text(encoding="utf-8")

    def test_no_searches_in_the_per_tick_step(self):
        for header in ("local function step(", "M.on_tick = function", "local function chart("):
            body = lua_function(self.src, header)
            self.assertNotIn("find_entities", body, header)
            self.assertNotIn("count_entities", body, header)

    def test_periodic_checks_are_spread_by_worker(self):
        for header in ("local function defend(", "local function flee("):
            body = lua_function(self.src, header)
            self.assertIn("phase(w)", body, header)
            self.assertNotRegex(body, r"game\.tick\s*%", header)

    def test_flee_does_cheap_tests_before_entity_calls(self):
        body = lua_function(self.src, "local function flee(")
        self.assertLess(body.index("phase(w)"), body.index("e.player"))
        self.assertIn("nearest_turret(e)", body)

    def test_mining_time_is_read_once_per_target(self):
        for header in ("handlers.mine = ", "handlers.fell = ", "handlers.unbuild = "):
            body = lua_function(self.src, header)
            self.assertNotIn("mineable_properties", body, header)
            self.assertIn("cmd.needed", body, header)

    def test_walking_state_is_set_only_when_it_changes(self):
        body = lua_function(self.src, "handlers.walk = ")
        self.assertIn("now.direction ~= direction", body)

    def test_charting_skips_a_worker_that_stayed_in_its_chunk(self):
        body = lua_function(self.src, "local function chart(")
        self.assertIn("w.chart_chunk", body)
        self.assertIn("CHART_REFRESH", body)


class NarratorLook(unittest.TestCase):
    def test_every_search_is_bounded_outside_the_legacy_branches(self):
        src = (ROOT / "lua" / "observe" / "narrator.lua").read_text(encoding="utf-8")
        # drop the LEGACY blocks (from their `if ... not ARG.gens then` to the matching `end` at column 0)
        kept = re.sub(r"\nif (?:ARG\.heavy and )?not ARG\.gens then\n.*?\nend\n", "\n", src, flags=re.S)
        for call in re.findall(r"find_entities_filtered\{[^}]*\}", kept):
            self.assertRegex(call, r"position\s*=|area\s*=", call)


if __name__ == "__main__":
    unittest.main()
