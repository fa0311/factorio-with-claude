"""Offline stand-ins for the game and the map, shared by the tests.

Nothing here talks to the game: `FakeWorld` is a `world.World` without the database, and
`Sandbox` points every module that reads plans/ or config/ at a temporary directory.
"""
import json
import math
import shutil
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from agent import layout
from agent.world import World


class FakeWorld(World):
    """The map as dictionaries: solid {tile: entity name}, water {tile}, ore {tile: (name, amount)},
    wild {tile} (trees and rocks), and an in-memory database for the queries some modules make."""

    def __init__(self, solid=None, water=(), ore=None, wild=()):
        self.solid = dict(solid or {})
        self.water = set(water)
        self.ore = dict(ore or {})
        self.wild = set(wild)
        for t in self.wild:
            self.solid.setdefault(t, "tree-01")
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            "create table stock(x real, y real, holder text, item text, count int);"
            "create table tech(name text primary key, researched int, units int, seconds real,"
            " packs text, requires text, trigger text);")


class Sandbox:
    """A temporary project root with plans/ and config/; patches layout (and the modules that
    copied its paths) so Plan reads and saves there, and Plan() without a world gets `world`."""

    def __init__(self, world=None):
        self.world = world or FakeWorld()

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="factorio-test-"))
        self.plans = self.root / "plans"
        self.plans.mkdir()
        (self.root / "config").mkdir()
        (self.root / "runtime" / "logs").mkdir(parents=True)
        self.patches = [mock.patch.object(layout, "PLANS", self.plans),
                        mock.patch.object(layout, "World", lambda: self.world)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()
        self.world.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def plan_file(self, name, entities, **extra):
        data = {"name": name, "description": "", **extra, "entities": entities}
        (self.plans / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


# --- reading a plan back as tiles -------------------------------------------------------------

def footprint(plan, e):
    w, h = plan.size(e["item"], e.get("dir", "north"))
    x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
    return [(x + i, y + j) for i in range(w) for j in range(h)]


def tile_map(plan):
    """{tile: entity} from the saved entity list (independent of plan.tiles)."""
    out = {}
    for e in plan.entities:
        for t in footprint(plan, e):
            assert t not in out, f"{e['item']} and {out[t]['item']} both on {t}"
            out[t] = e
    return out


VECTOR = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
REACH = {"inserter": 1, "fast-inserter": 1, "long-handed-inserter": 2}
SUPPLY = {"small-electric-pole": 2.5, "medium-electric-pole": 3.5}
WIRE = {"small-electric-pole": 7.5, "medium-electric-pole": 9}


def inserter_ends(e):
    """(pickup tile, drop tile) of a plan inserter with a `drop` side."""
    dx, dy = VECTOR[e["drop"]]
    r = REACH[e["item"]]
    x, y = math.floor(e["x"]), math.floor(e["y"])
    return (x - dx * r, y - dy * r), (x + dx * r, y + dy * r)


def powered(plan, e, poles):
    """Some pole's supply area overlaps the entity's footprint."""
    for p in poles:
        s = SUPPLY[p["item"]]
        for (tx, ty) in footprint(plan, e):
            if abs(tx + 0.5 - p["x"]) < s + 0.5 and abs(ty + 0.5 - p["y"]) < s + 0.5:
                return True
    return False


def pole_groups(poles):
    """Connected groups of poles (wire reach between centres)."""
    left, groups = list(poles), []
    while left:
        group, frontier = [left.pop()], None
        frontier = list(group)
        while frontier:
            a = frontier.pop()
            near = [b for b in left if math.dist((a["x"], a["y"]), (b["x"], b["y"])) <= min(WIRE[a["item"]], WIRE[b["item"]])]
            for b in near:
                left.remove(b)
            group += near
            frontier += near
        groups.append(group)
    return groups
