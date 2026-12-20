"""world.scan and world.sync_live: how much of the map each RCON call covers (no game)."""
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent import rcon, world

AREA = re.compile(r"local x1, y1, x2, y2 = (-?\d+), (-?\d+), (-?\d+), (-?\d+)")


class FakeGame:
    """Answers the Lua world.py sends: SCAN (with `entities` placed by area), CHARTED, the tick
    and LIVE. Records the area of every SCAN call."""

    def __init__(self, entities=(), charted=()):
        self.entities = list(entities)   # (name, type, x, y, force)
        self.charted = list(charted)
        self.scans, self.live = [], []

    def __call__(self, code, timeout=30):
        m = AREA.search(code)
        if m:
            x1, y1, x2, y2 = map(int, m.groups())
            self.scans.append((x1, y1, x2, y2))
            return "\n".join(f"e {n} {t} {x:.2f} {y:.2f} 0 {f} {x - .5:.2f} {y - .5:.2f} {x + .5:.2f} {y + .5:.2f}"
                             for n, t, x, y, f in self.entities if x1 <= x < x2 and y1 <= y < y2)
        if "get_chunks" in code:
            return "\n".join(f"{cx} {cy}" for cx, cy in self.charted)
        if "AREA" in code:
            self.live.append(code)
            return "t 100"
        return "100"


class Scan(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-world-"))
        self.db_patch = mock.patch.object(world, "DB", self.dir / "world.db")
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_scan(self, game, **kw):
        with mock.patch.object(rcon, "lua", game):
            world.scan(**kw).close()

    def check_blocks(self, scans):
        for x1, y1, x2, y2 in scans:
            self.assertLessEqual(x2 - x1, world.COLUMN)
            self.assertLessEqual(y2 - y1, world.BLOCK)

    def test_first_scan_is_full_and_sets_the_base_box(self):
        game = FakeGame([("pole", "electric-pole", 10.5, 10.5, "player"), ("tree", "tree", 500.5, 500.5, "neutral")],
                        charted=[(cx, cy) for cx in range(-2, 17) for cy in range(-2, 17)])
        self.run_scan(game)
        self.check_blocks(game.scans)
        db = world.connect()
        self.assertEqual(world.base_box(db), (10 - world.MARGIN, 10 - world.MARGIN, 11 + world.MARGIN, 11 + world.MARGIN))
        self.assertEqual(db.execute("select count(*) from entity").fetchone()[0], 2)
        self.assertIsNotNone(world.meta(db, "full_scanned"))
        db.close()

    def test_the_next_scans_cover_only_the_base_until_the_full_one_is_due(self):
        game = FakeGame([("pole", "electric-pole", 10.5, 10.5, "player")],
                        charted=[(cx, cy) for cx in range(-20, 20) for cy in range(-20, 20)])
        self.run_scan(game)
        game.scans.clear()
        self.run_scan(game)
        self.check_blocks(game.scans)
        x1, y1, x2, y2 = 10 - world.MARGIN, 10 - world.MARGIN, 11 + world.MARGIN, 11 + world.MARGIN
        self.assertTrue(all(x1 <= a and b <= x2 and y1 <= c and d <= y2 for a, c, b, d in game.scans), game.scans)
        self.assertEqual(sum((b - a) * (d - c) for a, c, b, d in game.scans), (x2 - x1) * (y2 - y1))
        # half an hour later the whole charted map again
        game.scans.clear()
        with mock.patch.object(time, "time", lambda: 10 ** 10):
            self.run_scan(game)
        self.assertEqual(sum((b - a) * (d - c) for a, c, b, d in game.scans), 40 * 40 * 32 * 32)
        self.check_blocks(game.scans)

    def test_full_false_never_scans_the_map_and_full_true_always_does(self):
        game = FakeGame([("pole", "electric-pole", 0.5, 0.5, "player")], charted=[(0, 0), (0, 1), (0, 5)])
        self.run_scan(game, full=True)
        self.assertEqual(game.scans, [(0, 0, 32, 64), (0, 160, 32, 192)])   # runs of charted chunks
        game.scans.clear()
        with mock.patch.object(time, "time", lambda: 10 ** 10):
            self.run_scan(game, full=False)
        self.assertNotIn((0, 160, 32, 192), game.scans)

    def test_an_area_is_cut_into_blocks(self):
        game = FakeGame()
        self.run_scan(game, area=(-100, -600, 100, 100))
        self.check_blocks(game.scans)
        self.assertEqual(sum((b - a) * (d - c) for a, c, b, d in game.scans), 200 * 700)

    def test_charted_blocks_split_long_columns(self):
        out = list(world.charted_blocks([(0, cy) for cy in range(20)]))
        self.assertEqual(out, [(0, 0, 32, 256), (0, 256, 32, 512), (0, 512, 32, 640)])

    def test_base_box_is_capped(self):
        db = world.connect()
        for x in (-5000, 5000):
            db.execute("insert into entity values ('pole', 'electric-pole', ?, 0, 0, 'player', ?, 0, ?, 1)", (x, x, x + 1))
        x1, y1, x2, y2 = world.update_base_box(db)
        self.assertLessEqual(x2 - x1, world.MAX_SIDE)
        db.close()

    def test_live_sync_searches_only_the_base_box(self):
        db = world.connect()
        db.execute("insert into meta values ('base_box', '-10 -20 30 40')")
        game = FakeGame()
        with mock.patch.object(rcon, "lua", game):
            world.sync_live(db)
        self.assertIn("local AREA = {{-10, -20}, {30, 40}}", game.live[0])
        self.assertNotIn("find_entities_filtered{force", game.live[0])
        self.assertNotIn("find_entities_filtered{type", game.live[0])
        db.close()


if __name__ == "__main__":
    unittest.main()


class Journal(unittest.TestCase):
    """world.apply_journal: the game's journal lines applied to the entity and resource tables."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-journal-"))
        self.db_patch = mock.patch.object(world, "DB", self.dir / "world.db")
        self.db_patch.start()
        self.db = world.connect()

    def tearDown(self):
        self.db.close()
        self.db_patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def rows(self):
        return self.db.execute("select name, x, y, dir from entity order by name, x, y").fetchall()

    def test_built_turned_replaced_and_removed(self):
        belt = "+ transport-belt transport-belt 10.50 -3.50 0 player 10.10 -3.90 10.90 -3.10"
        self.assertEqual(world.apply_journal(self.db, [belt, belt.replace(" 0 player", " 4 player")]), (2, 0))
        self.assertEqual(self.rows(), [("transport-belt", 10.5, -3.5, 4)])            # turned: one row
        fast = "+ fast-transport-belt transport-belt 10.50 -3.50 4 player 10.10 -3.90 10.90 -3.10"
        world.apply_journal(self.db, [fast, "- transport-belt 10.50 -3.50"])            # upgraded on the spot
        self.assertEqual(self.rows(), [("fast-transport-belt", 10.5, -3.5, 4)])
        world.apply_journal(self.db, ["- fast-transport-belt 10.50 -3.50", "- stone-furnace 1.00 1.00", "nonsense", ""])
        self.assertEqual(self.rows(), [])

    def test_ore_tile_used_up(self):
        self.db.execute("insert into resource values (5, 6, 'coal', 10)")
        self.db.commit()
        world.apply_journal(self.db, ["o 5 6"])
        self.assertEqual(self.db.execute("select count(*) from resource").fetchone()[0], 0)

    def test_drain_takes_every_waiting_line_and_reports_a_lost_journal(self):
        replies = iter(["ok\nlost 100 1 7\n+ pipe pipe 1.50 1.50 0 player 1.10 1.10 1.90 1.90",
                        "ok\nfine 101 0 7\n- pipe 1.50 1.50"])
        with mock.patch.object(rcon, "lua", lambda code, timeout=30: next(replies)):
            out = world.drain_journal(self.db)
        self.assertEqual((out["lost"], out["stood"], out["went"], out["tracked"]), (True, 1, 1, 7))
        self.assertEqual(self.rows(), [])

    def test_no_journal_in_the_loaded_module(self):
        with mock.patch.object(rcon, "lua", lambda code, timeout=30: ""):
            self.assertIsNone(world.drain_journal(self.db))
