"""Offline tests for agent/watchdog.py (bin/up, the keeper, saves). Only a temporary directory is
written; no tmux, no RCON, nothing under runtime/, config/ or plans/."""
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from agent import watchdog as W


def make_save(path, name="_autosave1", mtime=None, level=True):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{name}/level-init.dat", b"init" * 100)
        if level:
            z.writestr(f"{name}/level.dat0", os.urandom(4000))
        z.writestr(f"{name}/control.lua", b"-- x")
    if mtime:
        os.utime(path, (mtime, mtime))
    return Path(path)


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        names = ("STATE", "STATE_LOCK", "HOLD", "SAVES", "HOURLY", "RUNTIME")
        self.old = {n: getattr(W, n) for n in names}
        W.STATE, W.STATE_LOCK = self.dir / "state.json", self.dir / "state.lock"
        W.HOLD = self.dir / "hold.json"
        W.SAVES, W.HOURLY, W.RUNTIME = self.dir / "saves", self.dir / "saves" / "hourly", self.dir
        W.SAVES.mkdir()

    def tearDown(self):
        for n, v in self.old.items():
            setattr(W, n, v)
        self.tmp.cleanup()


class Saves(Temp):
    def test_newest_valid_save_skips_a_truncated_one(self):
        now = time.time()
        good = make_save(W.SAVES / "_autosave1.zip", mtime=now - 300)
        cut = make_save(W.SAVES / "_autosave2.zip", "_autosave2", mtime=now)
        data = cut.read_bytes()
        cut.write_bytes(data[: len(data) // 2])
        os.utime(cut, (now, now))
        skipped = []
        self.assertEqual(W.newest_save(report=skipped), good)
        self.assertEqual([p.name for p in skipped], ["_autosave2.zip"])

    def test_a_zip_without_the_level_is_not_a_save(self):
        p = make_save(W.SAVES / "x.zip", level=False)
        self.assertFalse(W.valid_save(p))
        (W.SAVES / "junk.zip").write_bytes(b"not a zip")
        self.assertFalse(W.valid_save(W.SAVES / "junk.zip"))
        self.assertIsNone(W.newest_save())

    def test_a_corrupt_member_fails_the_crc(self):
        p = make_save(W.SAVES / "a.zip")
        data = bytearray(p.read_bytes())
        i = data.find(b"initinit")
        data[i:i + 4] = b"XXXX"
        p.write_bytes(bytes(data))
        self.assertFalse(W.valid_save(p))

    def test_hourly_copy_once_per_hour_and_pruned(self):
        make_save(W.SAVES / "_autosave1.zip")
        base = time.mktime((2026, 12, 19, 10, 5, 0, 0, 0, -1))
        made = [W.hourly_backup(base + h * 3600, keep=3) for h in range(5)]
        self.assertTrue(all(made))
        self.assertIsNone(W.hourly_backup(base + 4 * 3600 + 600, keep=3))   # same hour
        names = sorted(p.name for p in W.HOURLY.glob("*.zip"))
        self.assertEqual(names, ["20261219-12.zip", "20261219-13.zip", "20261219-14.zip"])
        self.assertTrue(W.valid_save(W.HOURLY / names[-1]))
        # the hourly folder is not where bin/server looks: it never loads a copy by surprise
        self.assertEqual([p.name for p in W.saves_by_age()], ["_autosave1.zip"])


class Holds(Temp):
    def test_hold_and_release(self):
        W.set_hold("obs", True)
        self.assertFalse(W.wanted(W.BY_NAME["obs"]))
        W.set_hold("obs", False)
        self.assertTrue(W.wanted(W.BY_NAME["obs"]))

    def test_supervisors_stopped_on_purpose_stay_down(self):
        (self.dir / "arsenal.json").write_text(json.dumps({"stop": True, "crew": {}}))
        (self.dir / "garrison.json").write_text(json.dumps({"fighters": {}, "pid": None}))
        (self.dir / "explore.json").write_text(json.dumps({"scouts": {}}))
        self.assertTrue(W.stopped("arsenal", self.dir))
        self.assertTrue(W.stopped("garrison", self.dir))
        self.assertFalse(W.stopped("explore", self.dir))
        self.assertFalse(W.stopped("census", self.dir))   # no state file: start it
        self.assertFalse(W.wanted(W.BY_NAME["arsenal"], held=set()))
        self.assertTrue(W.wanted(W.BY_NAME["explore"], held=set()))
        (self.dir / "garrison.json").write_text(json.dumps({"fighters": {}, "pid": 1234}))   # crashed, not stopped
        self.assertFalse(W.stopped("garrison", self.dir))


class Starts(Temp):
    def test_starts_are_counted_in_the_window(self):
        now = time.time()
        W.record_start("server", now - 4000)
        W.record_start("server", now - 100)
        W.record_start("server", now - 50)
        self.assertEqual(len(W.recent_starts(W.load_state(), "server", now)), 2)
        W.record_start("server", now)
        self.assertEqual(W.classify(True, W.recent_starts(W.load_state(), "server", now), False), "crash-loop")
        self.assertEqual(W.classify(True, [], False), "running")
        self.assertEqual(W.classify(False, [], False), "missing")
        self.assertEqual(W.classify(False, [], True), "held")

    def test_restart_never_touches_a_running_server_or_obs(self):
        calls = []
        with mock.patch.object(W, "alive", return_value=True), \
                mock.patch.object(W, "sh", side_effect=lambda *a, **k: calls.append(a)), \
                mock.patch.object(W, "start_window", side_effect=lambda *a: calls.append(a)):
            for name in ("server", "obs", "voicevox", "garrison"):
                self.assertFalse(W.restart(name, {}, "test"))
        self.assertEqual(calls, [])

    def test_keeper_decisions(self):
        self.assertIsNone(W.keeper_decision(True, True, 10, False, []))
        self.assertEqual(W.keeper_decision(False, False, None, False, []), "all")
        self.assertEqual(W.keeper_decision(True, False, None, False, []), "watchdog")
        self.assertEqual(W.keeper_decision(True, True, 600, False, []), "watchdog")
        self.assertIsNone(W.keeper_decision(False, False, None, True, []))   # bin/up down
        self.assertEqual(W.keeper_decision(False, False, None, False, [1, 2, 3]), "limit")


class Stream(unittest.TestCase):
    START = "info: ==== Streaming Start ===============================================\n"
    STOP = "info: ==== Streaming Stop ================================================\n"

    def test_marks(self):
        self.assertIsNone(W.stream_mark("info: ==== Startup complete ====\n"))
        self.assertEqual(W.stream_mark(self.START), "start")
        self.assertEqual(W.stream_mark(self.START + self.STOP), "stop")
        self.assertEqual(W.stream_mark(self.START + self.STOP + self.START), "start")

    def test_live_stream_lost_with_obs_is_reported_never_started(self):
        s = {}
        self.assertIsNone(W.stream_check(s, True, self.START, 100))
        self.assertTrue(s["stream"]["live"])
        self.assertIn("not running", W.stream_check(s, False, "", 200))
        self.assertIn("restarted", W.stream_check(s, True, "info: ==== Startup complete\n", 300))
        self.assertIsNone(W.stream_check(s, True, self.START, 400))   # the operator started it

    def test_a_stream_stopped_on_purpose_is_not_reported(self):
        s = {}
        W.stream_check(s, True, self.START, 100)
        self.assertIsNone(W.stream_check(s, True, self.START + self.STOP, 200))
        self.assertIsNone(W.stream_check(s, False, "", 300))

    def test_nothing_here_starts_the_stream(self):
        source = Path(W.__file__).read_text(encoding="utf-8")
        hint = '"bin/obs status   # then the operator: bin/obs start"'   # the attention item's text, never run
        self.assertEqual(source.count(hint), 1)
        source = source.replace(hint, "")
        for word in ("obs start", "start_stream", "stop_stream", "obs stop", "StartStream"):
            self.assertNotIn(word, source)
        self.assertEqual(source.count("bin/obs "), 1)   # only: bin/obs refresh


class Commands(unittest.TestCase):
    def test_marker_is_dropped(self):
        env = W.clean_env({"PATH": "/bin", W.MARKER: "x"})
        self.assertEqual(env, {"PATH": "/bin"})

    def test_window_commands(self):
        self.assertTrue(W.BY_NAME["server"].shell().endswith("bin/server 2>&1 | tee runtime/logs/server.log"))
        self.assertTrue(W.BY_NAME["director"].shell().endswith("&& bin/director"))
        self.assertNotIn("tee", W.BY_NAME["watchdog"].shell())   # it writes its own log; a tee doubled every line
        self.assertFalse(W.BY_NAME["watchdog"].restart)
        self.assertEqual({w.name for w in W.WINDOWS if w.kind == "supervisor"}, {"garrison", "arsenal", "explore", "census"})

    def test_rotate_keeps_the_previous_log(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "server.log"
            p.write_text("last lines before the crash\n")
            W.rotate(p)
            self.assertFalse(p.exists())
            self.assertEqual((Path(d) / "server.log.1").read_text(), "last lines before the crash\n")
            W.rotate(p)   # nothing to rotate: no error
            self.assertTrue((Path(d) / "server.log.1").exists())


if __name__ == "__main__":
    unittest.main()
