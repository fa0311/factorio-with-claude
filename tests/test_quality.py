"""The rules of docs/agents.md that code can break without a test noticing: world.db queries use
the indexes and are batched, the live sync covers one strip per call, every RCON call has one
deadline and slow calls are logged, Lua handlers never raise to the engine, and no Lua search
of the map goes without an area or a position (no game)."""
import json
import re
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent import rcon, sentinel, world

ROOT = Path(__file__).resolve().parent.parent


class TempDB(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-quality-"))
        self.patch = mock.patch.object(world, "DB", self.dir / "world.db")
        self.patch.start()
        self.db = world.connect()

    def tearDown(self):
        self.db.close()
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


class Indexes(TempDB):
    def plan(self, sql, params=()):
        return " ".join(r[3] for r in self.db.execute("explain query plan " + sql, params))

    def test_the_queries_of_the_director_use_an_index(self):
        for sql in ("select x, y from entity where force = 'player' and type != 'character'",
                    "select x, y from entity where type = 'unit-spawner'",
                    "select x, y from entity where name = 'radar' and force = 'player'",
                    "select max(time) from sample",
                    "select count(*) from resource where name = 'uranium-ore'",
                    "select x, y, item, count from stock where item in ('coal', 'wood')",
                    "select count(*) from machine where type = 'radar' and status = 'working'"):
            self.assertNotRegex(self.plan(sql), r"^SCAN (entity|sample|resource|stock|machine)\b", sql)

    def test_overlapping_uses_the_xy_index_and_finds_wide_entities(self):
        rows = [("silo", "rocket-silo", 10.5, 10.5, 0, "player", 6.0, 6.0, 15.0, 15.0),
                ("pole", "electric-pole", 100.5, 100.5, 0, "player", 100.0, 100.0, 101.0, 101.0)]
        self.db.executemany("insert into entity values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        found = world.overlapping(self.db, (0, 0, 7, 7), "name")
        self.assertEqual(found, [("silo",)])   # its centre lies outside the box, its body inside
        self.assertIn("entity_xy", self.plan(
            "select name from entity where x between ? and ? and y between ? and ? and x2 > ? and x1 < ? and y2 > ? and y1 < ?",
            (0,) * 8))
        self.assertEqual(world.overlapping(self.db, (0, 0, 7, 7), "name", "force = ?", ("enemy",)), [])


class Scan(TempDB):
    def test_scan_area_keeps_water_per_chunk(self):
        reply = "ok\n" + "\n".join(f"w {x} {y}" for x in range(0, 40) for y in range(0, 3))
        with mock.patch.object(world, "game_call", lambda *a, **k: reply):
            world.scan_area(self.db, 0, 0, 64, 32)
        self.assertEqual(world.water_chunks(self.db), {(0, 0): 96, (1, 0): 24})
        with mock.patch.object(world, "game_call", lambda *a, **k: "ok"):
            world.scan_area(self.db, 32, 0, 64, 32)   # the water of chunk 1 is gone
        self.assertEqual(world.water_chunks(self.db), {(0, 0): 96})


class LiveSync(TempDB):
    def reply(self, strip_rows):
        return "\n".join(["ok", *strip_rows, "k 1.0 1.0 character iron-plate 5", "r automation", "t 42"])

    def test_one_strip_per_call_in_turn(self):
        self.db.execute("insert into meta values ('base_box', '0 0 2000 100')")
        self.db.executemany("insert into machine values (?, 'm', 'furnace', ?, 1, null, 'working', 0)",
                            [(i, i % 2000) for i in range(2400)])
        calls = []

        def game(fn, module_args, header, inline_args, timeout=30):
            args = json.loads(module_args[4:-4])
            calls.append(args)
            x1 = args["area"][0][0]
            return self.reply([f"m {9000 + x1} furnace furnace {x1 + 0.5} 1.5 - working 0", f"c {x1 + 0.5} 2.5 iron-chest coal 3"])

        with mock.patch.object(world, "game_call", game):
            for k in range(5):
                world.sync_live(self.db, now=1000 + k)
        areas = [tuple(c["area"][0][:1] + c["area"][1][:1]) for c in calls]
        self.assertEqual(len(set(areas[:4])), 4)                # 2400 machines: four strips of 600
        self.assertEqual(areas[4][0], 0)                         # then a new round from the west edge
        self.assertTrue(all(b - a < 2000 for a, b in areas[:4]))
        self.assertEqual([c["sample"] for c in calls], [True, False, False, False, False])
        self.assertTrue(calls[0]["all_gens"])
        # the character's stock is replaced every call, never piled up
        self.assertEqual(self.db.execute("select count(*) from stock where holder = 'character'").fetchone()[0], 1)

    def test_capacity_is_the_main_networks(self):
        self.db.execute("insert into meta values ('base_box', '0 0 100 100')")
        rows = ["G 1 10.5 10.5 7 900.0", "G 2 20.5 10.5 7 900.0", "G 3 90.5 90.5 8 100.0", "n 7 10.5 10.5",
                "s power:used_kw 500.0"]
        with mock.patch.object(world, "game_call", lambda *a, **k: self.reply(rows)):
            world.sync_live(self.db, now=5000)
        got = dict(self.db.execute("select key, value from sample where time = 5000"))
        self.assertEqual(got["power:capacity_kw"], 1800.0)
        self.assertEqual(world.meta(self.db, "power_gen"), "7 10.5 10.5")

    def test_a_missing_module_falls_back_to_the_inline_source_once(self):
        sent = []

        def lua(code, timeout=30):
            sent.append(code)
            return "Cannot execute command. Error: attempt to index nil" if "remote.call" in code else "ok\nt 1"

        with mock.patch.object(rcon, "lua", lua), mock.patch.dict(rcon._missing, clear=True):
            world.game_call("scan", "0, 0, 32, 32", "local x1, y1, x2, y2 = 0, 0, 32, 32\n", "x1, y1, x2, y2")
            world.game_call("scan", "0, 0, 32, 32", "local x1, y1, x2, y2 = 0, 0, 32, 32\n", "x1, y1, x2, y2")
        self.assertEqual(sum("remote.call" in c for c in sent), 1)   # not asked again for MODULE_RETRY
        self.assertTrue(all("M.scan(x1, y1, x2, y2)" in c for c in sent if "remote.call" not in c))


class FakeServer:
    """An RCON server that answers the login and then sends `reply` in pieces, `delay` apart."""

    def __init__(self, reply_pieces, delay):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.pieces, self.delay = reply_pieces, delay
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        conn, _ = self.sock.accept()
        with conn:
            conn.recv(4096)
            body = struct.pack("<ii", 1, 2) + b"\x00\x00"
            conn.sendall(struct.pack("<i", len(body)) + body)
            conn.recv(4096)
            for piece in self.pieces:
                try:
                    conn.sendall(piece)
                except OSError:
                    return
                time.sleep(self.delay)


class Rcon(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-rcon-"))
        (self.dir / "rcon-password").write_text("x")
        self.patches = [mock.patch.object(rcon, "SECRETS", self.dir), mock.patch.object(rcon, "SLOW_LOG", self.dir / "slow.log")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_trickling_reply_ends_at_the_deadline(self):
        body = struct.pack("<ii", 2, 0) + b"x" * 100 + b"\x00\x00"
        packet = struct.pack("<i", len(body)) + body
        server = FakeServer([packet[i:i + 1] for i in range(len(packet))], delay=0.05)   # 5 s in all
        began = time.monotonic()
        with mock.patch.object(rcon, "PORT", server.port), self.assertRaises(TimeoutError):
            rcon.run("/sc rcon.print(1)", timeout=0.5)
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertIn("timeout", (self.dir / "slow.log").read_text())

    def test_slow_calls_are_logged_with_the_command(self):
        body = struct.pack("<ii", 2, 0) + b"7\x00\x00"
        server = FakeServer([struct.pack("<i", len(body)) + body], delay=0)
        with mock.patch.object(rcon, "PORT", server.port), mock.patch.object(rcon, "SLOW_MS", 0):
            self.assertEqual(rcon.run("/sc rcon.print(7)"), "7")
        line = (self.dir / "slow.log").read_text()
        self.assertIn("rcon.print(7)", line)
        self.assertRegex(line, r"\t\d+ ms\t")


class Lua(unittest.TestCase):
    def test_every_module_handler_is_guarded(self):
        for path in (ROOT / "lua" / "modules").glob("*.lua"):
            src = path.read_text(encoding="utf-8")
            if not re.search(r"^M\.(on_tick|events)\s*=", src, re.M):
                continue
            self.assertIn("local function crash_guard(", src, path.name)
            tail = src[src.index("local function crash_guard("):]
            self.assertIn("M.on_tick = crash_guard(", tail, path.name)
            self.assertIn("M.events[id] = crash_guard(", tail, path.name)
            self.assertRegex(src.rstrip(), r"return M$", path.name)

    def test_no_lua_search_without_area_or_position(self):
        call = re.compile(r"(find_entities_filtered|count_entities_filtered|find_tiles_filtered|count_tiles_filtered)\s*\{")
        for path in list((ROOT / "lua").rglob("*.lua")):
            src = path.read_text(encoding="utf-8")
            for m in call.finditer(src):
                depth, i = 0, m.end() - 1
                for j in range(i, len(src)):
                    depth += {"{": 1, "}": -1}.get(src[j], 0)
                    if depth == 0:
                        break
                top, d = "", 0
                for ch in src[i:j + 1]:
                    d += ch == "{"
                    if d == 1:
                        top += ch
                    d -= ch == "}"
                self.assertRegex(top, r"\b(area|position)\s*=", f"{path.name}: {src[m.start():j + 1][:120]}")


class SentinelErrors(unittest.TestCase):
    def test_errors_are_read_and_cleared_in_one_call(self):
        sent = []

        def lua(code, timeout=30):
            sent.append(code)
            return json.dumps({"errors": [{"module": "rail", "where": "on_tick", "error": "boom", "tick": 5, "n": 3}],
                               "dropped": 2})

        with mock.patch.object(rcon, "lua", lua):
            errors, dropped = sentinel.lua_errors(clear=True)
        self.assertEqual((errors[0]["module"], dropped), ("rail", 2))
        self.assertIn("local CLEAR = true", sent[0])
        logged = []
        s = sentinel.Sentinel(log=logged.append, alerts=Path(tempfile.mkdtemp()) / "alerts.json")
        with mock.patch.object(sentinel, "lua_errors", lambda clear: (errors, 0)):
            s.script_errors(100)
        self.assertIn("Lua error in rail on_tick", logged[0])
        self.assertIn("(3 times)", logged[0])


if __name__ == "__main__":
    unittest.main()
