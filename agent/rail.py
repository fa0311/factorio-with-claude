"""Railways: rails, signals, stations and trains as plan entities, and the generators that lay them.

  bin/rail numbers [TILES [WAGONS]]  train sizes, loading times, trips and items a minute
  bin/rail plans [-q]              generate the example plans (plans/rail/rail-test-*) on empty ground
  bin/rail line east-iron [-q] [--dry]   generate plans/rail-east-iron.json (the first real line)
  bin/rail line NAME [-q] [--save] [--refield]  an ore line of LINES (iron-e): drills, loading loop, trunk,
                                   unloading loop, trains (a saved line keeps its drill field; --refield lays it anew)
  bin/rail size ORE_PER_MIN LAP_TILES   trains, lap time and fuel of a two-station circuit
  bin/rail check PLAN [N]          bin/build check with rail support (read-only): geometry, then the game
  bin/rail run PLAN [N]            bin/build run with rail support (--partial, --detach as there)
  bin/rail verify PLAN             which entities stand; signals and stops report their rail
  bin/rail trains PLAN             the trains that call at the plan's stations (read-only)
  bin/rail fuel [--dry]            every locomotive's fuel; a helper brings coal to the dry ones (the director does it every 5 min)
  bin/rail load                    (re)load lua/modules/rail.lua into the running game

Plan entities (docs/rail.md has the details):

  {"item": "rail", "entity": "curved-rail-a", "x": 13, "y": -8, "dir": "northeast"}
  {"item": "rail-chain-signal", "x": 10.5, "y": 3.5, "dir": "west"}
  {"item": "train-stop", "x": 91, "y": 3, "dir": "east", "station": "east-iron load"}
  {"item": "locomotive", "x": 88, "y": 1, "dir": "east", "home": "east-iron load", "put": {"coal": 20},
   "schedule": [{"station": ..., "wait_conditions": [{"type": "full"}]}, ...]}

Positions are entity centres as the game stores them; `dir` is one of the game's 16 direction
names. The geometry tables below were read from the running game (Factorio 2.1.25) with
LuaRailEnd.get_rail_extensions, so every piece a Track lays connects to the one before.

`install(build)` teaches agent/build.py these entities (survey, orders, verify, material count);
build.py calls it when it is imported, so the director, bin/build and bin/rail all build rail
plans. lua/modules/rail.lua does the work in the game; its jobs ride in crew `wait` commands,
so crew.lua needs no change. A train's schedule job also hands the game the plan's rail tiles:
from then on the line is guarded (the level-crossing rule, docs/rail.md).
"""
import json
import math
import sys

from . import crew
from . import layout
from .layout import Plan
from .paths import ROOT


D16 = ["north", "northnortheast", "northeast", "eastnortheast", "east", "eastsoutheast", "southeast",
       "southsoutheast", "south", "southsouthwest", "southwest", "westsouthwest", "west", "westnorthwest",
       "northwest", "northnorthwest"]
NAME = {"S": "straight-rail", "A": "curved-rail-a", "B": "curved-rail-b", "H": "half-diagonal-rail"}
RAIL_PIECES = set(NAME.values())
ROLLING_STOCK = {"locomotive", "cargo-wagon", "fluid-wagon", "artillery-wagon"}
SHORT = {v: k for k, v in NAME.items()}
COST = {"S": 1, "A": 3, "B": 3, "H": 2}                    # rails each piece costs (items_to_place_this)
LENGTH = {"S": 2.0, "A": 5.13, "B": 5.08, "H": 4.47}       # tiles of track (diagonal straight: 2.83)
SIGNALS = {"rail-signal", "rail-chain-signal"}
ROLLING = {"locomotive": (0.6, 2.6), "cargo-wagon": (0.6, 2.4), "fluid-wagon": (0.6, 2.4)}  # half width, half length
ITEMS = {"rail", "train-stop"} | SIGNALS | set(ROLLING)
PITCH = 7                    # tiles from one carriage centre to the next (joint 4 + connection 3)
STOP_TO_FRONT = 3            # a stopped train's first carriage centre is this far behind the stop's centre
VEC = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}
RIGHT = {"north": "east", "east": "south", "south": "west", "west": "north"}
BACK = {"north": "south", "south": "north", "east": "west", "west": "east"}

# layout.Plan asks this module for the footprints of rail entities (layout.RAIL_ITEMS), so real
# lines are saved in plans/ like every other plan. The example plans (bin/rail plans) stand on
# ground nobody means to use: they are kept one directory down, where no tool looks.
TEST_DIR = "rail"

# (direction of the rail end, move) -> (piece, piece direction, piece x, y, new end x, y), offsets from the
# end's position. Moves: S straight on, L and R one sixteenth of a turn to the left and right.
EXT = {
    (0, 'S'): ('S', 0, 0, -1, 0, -2), (0, 'L'): ('A', 0, 0, -2, -1, -5), (0, 'R'): ('A', 2, 0, -2, 1, -5),
    (1, 'S'): ('H', 2, 1, -2, 2, -4), (1, 'L'): ('A', 10, 1, -3, 1, -5), (1, 'R'): ('B', 2, 1, -2, 3, -4),
    (2, 'S'): ('S', 2, 1, -1, 2, -2), (2, 'L'): ('B', 10, 2, -2, 3, -4), (2, 'R'): ('B', 12, 2, -2, 4, -3),
    (3, 'S'): ('H', 4, 2, -1, 4, -2), (3, 'L'): ('B', 4, 2, -1, 4, -3), (3, 'R'): ('A', 12, 3, -1, 5, -1),
    (4, 'S'): ('S', 4, 1, 0, 2, 0), (4, 'L'): ('A', 4, 2, 0, 5, -1), (4, 'R'): ('A', 6, 2, 0, 5, 1),
    (5, 'S'): ('H', 6, 2, 1, 4, 2), (5, 'L'): ('A', 14, 3, 1, 5, 1), (5, 'R'): ('B', 6, 2, 1, 4, 3),
    (6, 'S'): ('S', 6, 1, 1, 2, 2), (6, 'L'): ('B', 14, 2, 2, 4, 3), (6, 'R'): ('B', 0, 2, 2, 3, 4),
    (7, 'S'): ('H', 0, 1, 2, 2, 4), (7, 'L'): ('B', 8, 1, 2, 3, 4), (7, 'R'): ('A', 0, 1, 3, 1, 5),
    (8, 'S'): ('S', 0, 0, 1, 0, 2), (8, 'L'): ('A', 8, 0, 2, 1, 5), (8, 'R'): ('A', 10, 0, 2, -1, 5),
    (9, 'S'): ('H', 2, -1, 2, -2, 4), (9, 'L'): ('A', 2, -1, 3, -1, 5), (9, 'R'): ('B', 10, -1, 2, -3, 4),
    (10, 'S'): ('S', 2, -1, 1, -2, 2), (10, 'L'): ('B', 2, -2, 2, -3, 4), (10, 'R'): ('B', 4, -2, 2, -4, 3),
    (11, 'S'): ('H', 4, -2, 1, -4, 2), (11, 'L'): ('B', 12, -2, 1, -4, 3), (11, 'R'): ('A', 4, -3, 1, -5, 1),
    (12, 'S'): ('S', 4, -1, 0, -2, 0), (12, 'L'): ('A', 12, -2, 0, -5, 1), (12, 'R'): ('A', 14, -2, 0, -5, -1),
    (13, 'S'): ('H', 6, -2, -1, -4, -2), (13, 'L'): ('A', 6, -3, -1, -5, -1), (13, 'R'): ('B', 14, -2, -1, -4, -3),
    (14, 'S'): ('S', 6, -1, -1, -2, -2), (14, 'L'): ('B', 6, -2, -2, -4, -3), (14, 'R'): ('B', 8, -2, -2, -3, -4),
    (15, 'S'): ('H', 0, -1, -2, -2, -4), (15, 'L'): ('B', 0, -1, -2, -3, -4), (15, 'R'): ('A', 8, -1, -3, -1, -5),
}
# Parity (x % 2, y % 2) of a rail end's position, by its direction.
PARITY = [(1, 0), (0, 1), (1, 1), (1, 0), (0, 1), (1, 0), (1, 1), (0, 1), (1, 0), (0, 1), (1, 1), (1, 0), (0, 1), (1, 0), (1, 1), (0, 1)]
# (piece, direction) -> (box, ends). box = (x1, y1, x2, y2, turn): the collision box around the piece's
# position, turned by `turn` (a fraction of a full turn) about its own centre. Each end is
# (x, y, d, out, in): the rail end's location, then the signal spot (x, y, direction) for trains
# leaving through this end (on their right) and the one for trains entering through it.
PIECES = {
    ('A', 0): ((-1.047, -3.043, 0.352, 1.988, 0.9686), [(0, 2, 8, (-1.5, 1.5, 0), (1.5, 1.5, 8)), (-1, -3, 15, (0.5, -2.5, 7), (-1.5, -1.5, 15))]),
    ('A', 2): ((-0.352, -3.043, 1.047, 1.988, 0.0314), [(0, 2, 8, (-1.5, 1.5, 0), (1.5, 1.5, 8)), (1, -3, 1, (1.5, -1.5, 9), (-0.5, -2.5, 1))]),
    ('A', 4): ((-0.172, -2.863, 1.227, 2.168, 0.2186), [(-2, 0, 12, (-1.5, -1.5, 4), (-1.5, 1.5, 12)), (3, -1, 3, (2.5, 0.5, 11), (1.5, -1.5, 3))]),
    ('A', 6): ((-0.172, -2.168, 1.227, 2.863, 0.2814), [(-2, 0, 12, (-1.5, -1.5, 4), (-1.5, 1.5, 12)), (3, 1, 5, (1.5, 1.5, 13), (2.5, -0.5, 5))]),
    ('A', 8): ((-0.352, -1.988, 1.047, 3.043, 0.4686), [(0, -2, 0, (1.5, -1.5, 8), (-1.5, -1.5, 0)), (1, 3, 7, (-0.5, 2.5, 15), (1.5, 1.5, 7))]),
    ('A', 10): ((-1.047, -1.988, 0.352, 3.043, 0.5314), [(0, -2, 0, (1.5, -1.5, 8), (-1.5, -1.5, 0)), (-1, 3, 9, (-1.5, 1.5, 1), (0.5, 2.5, 9))]),
    ('A', 12): ((-1.227, -2.168, 0.172, 2.863, 0.7186), [(2, 0, 4, (1.5, 1.5, 12), (1.5, -1.5, 4)), (-3, 1, 11, (-2.5, -0.5, 3), (-1.5, 1.5, 11))]),
    ('A', 14): ((-1.227, -2.863, 0.172, 2.168, 0.7814), [(2, 0, 4, (1.5, 1.5, 12), (1.5, -1.5, 4)), (-3, -1, 13, (-1.5, -1.5, 5), (-2.5, 0.5, 13))]),
    ('B', 0): ((-1.145, -2.504, 0.254, 2.371, 0.8981), [(1, 2, 7, (-0.5, 1.5, 15), (1.5, 0.5, 7)), (-2, -2, 14, (-0.5, -2.5, 6), (-2.5, -0.5, 14))]),
    ('B', 2): ((-0.254, -2.504, 1.145, 2.371, 0.1019), [(-1, 2, 9, (-1.5, 0.5, 1), (0.5, 1.5, 9)), (2, -2, 2, (2.5, -0.5, 10), (0.5, -2.5, 2))]),
    ('B', 4): ((-0.633, -2.883, 0.766, 1.992, 0.1481), [(-2, 1, 11, (-1.5, -0.5, 3), (-0.5, 1.5, 11)), (2, -2, 2, (2.5, -0.5, 10), (0.5, -2.5, 2))]),
    ('B', 6): ((-0.633, -1.992, 0.766, 2.883, 0.3519), [(-2, -1, 13, (-0.5, -1.5, 5), (-1.5, 0.5, 13)), (2, 2, 6, (0.5, 2.5, 14), (2.5, 0.5, 6))]),
    ('B', 8): ((-0.254, -2.371, 1.145, 2.504, 0.3981), [(-1, -2, 15, (0.5, -1.5, 7), (-1.5, -0.5, 15)), (2, 2, 6, (0.5, 2.5, 14), (2.5, 0.5, 6))]),
    ('B', 10): ((-1.145, -2.371, 0.254, 2.504, 0.6019), [(1, -2, 1, (1.5, -0.5, 9), (-0.5, -1.5, 1)), (-2, 2, 10, (-2.5, 0.5, 2), (-0.5, 2.5, 10))]),
    ('B', 12): ((-0.766, -1.992, 0.633, 2.883, 0.6481), [(2, -1, 3, (1.5, 0.5, 11), (0.5, -1.5, 3)), (-2, 2, 10, (-2.5, 0.5, 2), (-0.5, 2.5, 10))]),
    ('B', 14): ((-0.766, -2.883, 0.633, 1.992, 0.8519), [(2, 1, 5, (0.5, 1.5, 13), (1.5, -0.5, 5)), (-2, -2, 14, (-0.5, -2.5, 6), (-2.5, -0.5, 14))]),
    ('H', 0): ((-0.75, -1.898, 0.75, 1.898, 0.9262), [(1, 2, 7, (-0.5, 1.5, 15), (1.5, 0.5, 7)), (-1, -2, 15, (0.5, -1.5, 7), (-1.5, -0.5, 15))]),
    ('H', 2): ((-0.75, -1.898, 0.75, 1.898, 0.0738), [(-1, 2, 9, (-1.5, 0.5, 1), (0.5, 1.5, 9)), (1, -2, 1, (1.5, -0.5, 9), (-0.5, -1.5, 1))]),
    ('H', 4): ((-0.75, -1.898, 0.75, 1.898, 0.1762), [(-2, 1, 11, (-1.5, -0.5, 3), (-0.5, 1.5, 11)), (2, -1, 3, (1.5, 0.5, 11), (0.5, -1.5, 3))]),
    ('H', 6): ((-0.75, -1.898, 0.75, 1.898, 0.3238), [(-2, -1, 13, (-0.5, -1.5, 5), (-1.5, 0.5, 13)), (2, 1, 5, (0.5, 1.5, 13), (1.5, -0.5, 5))]),
    ('S', 0): ((-0.699, -0.988, 0.699, 0.988, 0), [(0, -1, 0, (1.5, -0.5, 8), (-1.5, -0.5, 0)), (0, 1, 8, (-1.5, 0.5, 0), (1.5, 0.5, 8))]),
    ('S', 2): ((-0.699, -1.348, 0.699, 1.348, 0.125), [(-1, 1, 10, (-1.5, -0.5, 2), (0.5, 1.5, 10)), (1, -1, 2, (1.5, 0.5, 10), (-0.5, -1.5, 2))]),
    ('S', 4): ((-0.699, -0.988, 0.699, 0.988, 0.25), [(1, 0, 4, (0.5, 1.5, 12), (0.5, -1.5, 4)), (-1, 0, 12, (-0.5, -1.5, 4), (-0.5, 1.5, 12))]),
    ('S', 6): ((-0.699, -1.348, 0.699, 1.348, 0.375), [(-1, -1, 14, (0.5, -1.5, 6), (-1.5, 0.5, 14)), (1, 1, 6, (-0.5, 1.5, 14), (1.5, -0.5, 6))]),
}


# --- geometry -----------------------------------------------------------------------------

def number(d):
    return D16.index(d) if isinstance(d, str) else d % 16


def piece_of(ent):
    """(kind, direction number) of a rail entity of a plan."""
    return SHORT[ent.get("entity", "straight-rail")], number(ent.get("dir", "north"))


def _box_cells(cx, cy, hw, hh, turn):
    """Tiles touched by a box of half width hw and half height hh around cx,cy, turned clockwise
    by `turn` of a full turn (the game's oriented bounding boxes)."""
    a = turn * 2 * math.pi
    ux, uy = math.sin(a), -math.cos(a)        # the box's long axis
    vx, vy = math.cos(a), math.sin(a)         # and its short one
    hw, hh = hw - 0.02, hh - 0.02             # touching an edge is not standing on the tile
    rx, ry = abs(vx) * hw + abs(ux) * hh, abs(vy) * hw + abs(uy) * hh
    out = []
    for tx in range(math.floor(cx - rx), math.ceil(cx + rx)):
        for ty in range(math.floor(cy - ry), math.ceil(cy + ry)):
            mx, my = tx + 0.5 - cx, ty + 0.5 - cy
            if (abs(mx * vx + my * vy) < hw + 0.5 * (abs(vx) + abs(vy))
                    and abs(mx * ux + my * uy) < hh + 0.5 * (abs(ux) + abs(uy))):
                out.append((tx, ty))
    return out


def cells(ent):
    """The tiles a rail-family plan entity stands on (layout.py's hook calls this)."""
    item, x, y = ent["item"], ent["x"], ent["y"]
    if item == "rail":
        x1, y1, x2, y2, turn = PIECES[piece_of(ent)][0]
        return _box_cells(x + (x1 + x2) / 2, y + (y1 + y2) / 2, (x2 - x1) / 2, (y2 - y1) / 2, turn)
    if item in ROLLING:
        hw, hl = ROLLING[item]
        return _box_cells(x, y, hw, hl, 0.25 if ent.get("dir") in ("east", "west") else 0)
    if item == "train-stop":
        return [(round(x) - 1 + i, round(y) - 1 + j) for i in (0, 1) for j in (0, 1)]
    return [(math.floor(x), math.floor(y))]


def shares(a, b):
    """May these two plan entities stand on the same tile? Rails cross and join rails; a
    signal's tile is shared with the curve beside it; rolling stock stands on its rails."""
    items = {a["item"], b["item"]}
    return "rail" in items and items <= ITEMS and "train-stop" not in items


def track_boxes(entities):
    """The rail tiles of a plan as boxes [x1, y1, x2, y2] (inclusive), runs along x merged: what
    lua/modules/rail.lua's guard takes as a line's `track` (the level-crossing rule)."""
    tiles = sorted({(y, x) for e in entities if e["item"] == "rail" for x, y in cells(e)})
    boxes = []
    for y, x in tiles:
        if boxes and boxes[-1][1] == y and boxes[-1][2] == x - 1:
            boxes[-1][2] = x
        else:
            boxes.append([x, y, x, y])
    return boxes


def cost(ent):
    """How many of its item an entity takes (a curve is three rails)."""
    return COST[piece_of(ent)[0]] if ent["item"] == "rail" else 1


class Track:
    """A run of rail laid piece by piece from a rail end, the way the game's rail planner does.

    A rail end is a position and one of 16 directions (north = 0, clockwise): where the next
    piece joins and which way the track leaves. Ends of straight north-south track have odd x
    and even y, of east-west track even x and odd y (PARITY): straight rails are 2x2 with odd
    centres. `go` takes moves: S straight on, L and R a sixteenth of a turn; four in a row are a
    quarter turn, which moves the end 13 tiles forward and 13 sideways.
    """

    def __init__(self, x, y, d):
        self.x, self.y, self.d = x, y, number(d)
        if (x % 2, y % 2) != PARITY[self.d]:
            raise ValueError(f"a rail end heading {D16[self.d]} cannot be at {x},{y}: "
                             f"x % 2, y % 2 must be {PARITY[self.d]}")
        self.pieces = []      # (kind, direction, x, y, index of the end the track leaves by)
        self.length = 0.0

    def go(self, moves):
        for m in moves:
            kind, pdir, ox, oy, gx, gy = EXT[(self.d, m)]
            px, py = self.x + ox, self.y + oy
            self.x, self.y = self.x + gx, self.y + gy
            self.d = (self.d + {"S": 0, "L": -1, "R": 1}[m]) % 16
            ends = PIECES[(kind, pdir)][1]
            leave = next(i for i, e in enumerate(ends) if (px + e[0], py + e[1], e[2]) == (self.x, self.y, self.d))
            self.pieces.append((kind, pdir, px, py, leave))
            self.length += 2.83 if kind == "S" and pdir % 4 else LENGTH[kind]
        return self

    def straight(self, pieces):
        return self.go("S" * pieces)

    def until(self, x=None, y=None):
        """Straight on until the end reaches that x (or y)."""
        for _ in range(5000):
            if (x is not None and self.x == x) or (y is not None and self.y == y):
                return self
            self.go("S")
        raise ValueError(f"the track never reaches x={x} y={y}")

    def right(self):
        return self.go("RRRR")

    def left(self):
        return self.go("LLLL")

    def fork(self):
        """A second track from the same end: lay different moves on each for a switch."""
        return Track(self.x, self.y, self.d)

    def signal(self, item="rail-signal", piece=-1, against=False, entry=False):
        """A signal at the far end of a piece (default: the last), for trains running the way
        the track was laid; `against`: for trains coming the other way; `entry`: at the piece's
        near end instead."""
        kind, pdir, px, py, leave = self.pieces[piece]
        end = PIECES[(kind, pdir)][1][1 - leave if entry else leave]
        sx, sy, sd = end[4 if against != entry else 3]
        return {"item": item, "x": px + sx, "y": py + sy, "dir": D16[sd]}

    def entities(self):
        return [{"item": "rail", "entity": NAME[kind], "x": px, "y": py, "dir": D16[pdir]}
                for kind, pdir, px, py, _ in self.pieces]


def rail_ends(entities):
    """Every end of the plan's rails as {(x, y, d): number of pieces ending there}."""
    ends = {}
    for e in entities:
        if e["item"] == "rail":
            for ex, ey, ed, _, _ in PIECES[piece_of(e)][1]:
                key = (e["x"] + ex, e["y"] + ey, ed)
                ends[key] = ends.get(key, 0) + 1
    return ends


def open_ends(entities):
    """Rail ends that no other piece continues: a line has two, a loop none."""
    ends = rail_ends(entities)
    return sorted(k for k in ends if (k[0], k[1], (k[2] + 8) % 16) not in ends)


def validate(entities):
    """What the game cannot be asked before the rails lie: every signal sits on a signal spot
    of a rail of the plan, every stop beside a straight rail on the right of its heading, all
    rolling stock on straight track, and rails come before what depends on them. Returns
    problems (strings)."""
    problems, spots, straight, covered, seen = [], {}, {}, {}, set()
    for i, e in enumerate(entities):
        if e["item"] != "rail":
            continue
        kind, pdir = piece_of(e)
        if (kind, pdir) not in PIECES:
            problems.append(f"no rail piece {e.get('entity')} facing {e.get('dir')}")
            continue
        if (e["x"] % 2, e["y"] % 2) != _CENTRE[(kind, pdir)]:
            problems.append(f"{NAME[kind]} facing {D16[pdir]} cannot be centred at {e['x']},{e['y']}")
        for ex, ey, ed, out, inn in PIECES[(kind, pdir)][1]:
            for sx, sy, sd in (out, inn):
                spots.setdefault((e["x"] + sx, e["y"] + sy, sd), i)
        if kind == "S" and pdir in (0, 4):
            straight.setdefault((e["x"], e["y"], pdir), i)
            for c in cells(e):
                covered.setdefault(c, i)
    for i, e in enumerate(entities):
        item, x, y = e["item"], e["x"], e["y"]
        where = f"{item} at {x},{y}"
        if item in SIGNALS:
            at = spots.get((x, y, number(e.get("dir", "north"))))
            if at is None:
                problems.append(f"{where} facing {e.get('dir')} is on no signal spot of the plan's rails")
            elif at > i:
                problems.append(f"{where} comes before its rail in the plan")
        elif item == "train-stop":
            h = e.get("dir", "north")
            if h not in VEC:
                problems.append(f"{where}: a stop faces north, east, south or west")
                continue
            rx, ry = VEC[RIGHT[h]]
            at = straight.get((x - 2 * rx, y - 2 * ry, 0 if h in ("north", "south") else 4))
            if at is None:
                problems.append(f"{where} heading {h} has no straight rail at {x - 2 * rx},{y - 2 * ry} on its left")
            elif at > i:
                problems.append(f"{where} comes before its rail in the plan")
            if not e.get("station"):
                problems.append(f"{where} has no station name")
        elif item in ROLLING:
            if e.get("dir", "north") not in VEC:
                problems.append(f"{where}: rolling stock is placed heading north, east, south or west")
                continue
            under = [covered.get(c) for c in cells(e)]
            if None in under:
                problems.append(f"{where} is not on straight track of the plan")
            elif max(under) > i:
                problems.append(f"{where} comes before its rails in the plan")
            if (x, y) in seen:
                problems.append(f"{where}: two carriages on one spot")
            seen.add((x, y))
    return problems


# Parity of each piece's centre, from where a Track puts it.
_CENTRE = {}
for (_d, _m), (_k, _pd, _ox, _oy, _gx, _gy) in EXT.items():
    _CENTRE[(_k, _pd)] = ((PARITY[_d][0] + _ox) % 2, (PARITY[_d][1] + _oy) % 2)


# --- plans --------------------------------------------------------------------------------

GLYPH = {"rail": "#", "rail-signal": "s", "rail-chain-signal": "k", "train-stop": "T", "locomotive": "L",
         "cargo-wagon": "W", "fluid-wagon": "F", "inserter": "i", "fast-inserter": "i", "bulk-inserter": "i",
         "long-handed-inserter": "l", "iron-chest": "c", "wooden-chest": "c", "steel-chest": "c",
         "medium-electric-pole": "+", "small-electric-pole": "+", "big-electric-pole": "+", "pump": "p",
         "transport-belt": {"north": "^", "south": "v", "east": ">", "west": "<"}}
RAILS_STANDING = set(NAME.values())


class RailPlan(Plan):
    """A Plan that also takes rail-family entities (`lay`). Rails may lie over rails (switches,
    crossings); everything else keeps its tiles to itself, as in Plan."""

    def __init__(self, name, description="", **kw):
        super().__init__(name, description, **kw)
        self.laid = set()
        # Plan.__init__ lets this plan's standing pieces stand in its way no more, by name; a rail
        # stands as straight-rail, curved-rail-a, ... where the plan says "rail".
        # Rolling stock is no obstacle: it moves on (the map scan records where a train stood).
        self.ignore.update(c for c, n in self.world.solid.items() if n in ROLLING_STOCK)
        mine = layout.PLANS / f"{name}.json"
        if mine.exists():
            for e in json.loads(mine.read_text(encoding="utf-8"))["entities"]:
                if e["item"] == "rail":
                    self.ignore.update(c for c in cells(e) if self.world.solid.get(c) in RAIL_PIECES)

    def _plain(self, e):
        w, h = self.size(e["item"], e.get("dir", "north"))
        x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
        return [(x + i, y + j) for i in range(w) for j in range(h)]

    def lay(self, what, optional=False):
        """Add rail-family entities: one dict, a list of them, or a Track. Laying the same piece
        twice (two routes sharing a stretch) keeps one."""
        if isinstance(what, (Track, dict)):
            what = [what]
        what = [e for w in what for e in (w.entities() if isinstance(w, Track) else [w])]
        ok = True
        for ent in what:
            key = (ent["item"], ent.get("entity"), ent["x"], ent["y"], ent.get("dir"))
            if key in self.laid:
                continue
            rail, rolls = ent["item"] == "rail", ent["item"] in ROLLING
            where = f"{ent.get('entity', ent['item'])} at {ent['x']},{ent['y']}"
            problem = None
            for c in cells(ent):
                if c in self.tiles:
                    other = self.entities[self.tiles[c]]
                    # Rails cross rails, carriages stand on them, and a signal's tile is shared
                    # with the curve beside it (the game checks the real boxes).
                    if not ((rail or rolls or ent["item"] in SIGNALS) and other["item"] == "rail"
                            or rail and other["item"] in SIGNALS):
                        problem = f"{where} overlaps {other['item']} in the plan"
                elif c in self.held:
                    problem = f"{where} is on a tile kept for a belt"
                elif not self.world.buildable(*c) and c not in self.ignore:
                    standing = self.world.solid.get(c, "water")
                    if not (rail and standing in RAILS_STANDING):
                        problem = f"{where} is blocked by {standing}"
                elif c in self.reserved:
                    plan, other = self.reserved[c]
                    if not (rail and other == "rail"):
                        problem = f"{where} is on the {other} of plan {plan}"
                if problem:
                    break
            if problem:
                ok = False
                if not optional:
                    self.problems.append(problem)
                continue
            self.laid.add(key)
            for c in cells(ent):
                self.tiles.setdefault(c, len(self.entities))
            self.entities.append(dict(ent))
            self.order.append(self.phase)
        return ok

    def save(self, folder=None, **meta):
        """Check the rail geometry, then write the plan into plans/ (or `folder`)."""
        self.problems += validate([self.entities[i] for i in sorted(range(len(self.entities)), key=lambda i: self.order[i])])
        if self.tiers and not self.problems:
            self.apply_tiers()            # the best researched belts, inserters, poles (layout.TIER_CHAINS)
        if self.problems:
            raise SystemExit(f"{self.name}: cannot lay this out:\n  " + "\n  ".join(self.problems))
        from .paths import write_atomic
        folder = folder or layout.PLANS        # read at call time: the tests point it elsewhere
        folder.mkdir(exist_ok=True)
        ranked = sorted(range(len(self.entities)), key=lambda i: self.order[i])
        lines = ",\n".join("  " + json.dumps(self.entities[i], ensure_ascii=False) for i in ranked)
        extra = "".join(' %s: %s,\n' % (json.dumps(k), json.dumps(v, ensure_ascii=False)) for k, v in meta.items())
        return write_atomic(folder / f"{self.name}.json", '{\n "name": %s,\n "description": %s,\n%s "entities": [\n%s\n ]\n}\n' % (
            json.dumps(self.name), json.dumps(self.description, ensure_ascii=False), extra, lines))

    def draw(self, margin=2):
        marks = {}
        for i, e in enumerate(self.entities):
            g = GLYPH.get(e["item"], "?")
            g = g[e.get("dir", "north")] if isinstance(g, dict) else g
            for c in (cells(e) if e["item"] in ITEMS else self._plain(e)):
                if e["item"] != "rail" or c not in marks:
                    marks[c] = g
        xs, ys = [c[0] for c in marks], [c[1] for c in marks]
        return self.world.draw(min(xs) - margin, min(ys) - margin, max(xs) + margin + 1, max(ys) + margin + 1, marks)

    def bill(self):
        out = {}
        for e in self.entities:
            out[e["item"]] = out.get(e["item"], 0) + (cost(e) if e["item"] == "rail" else 1)
            for item, n in (e.get("put") or {}).items():
                out[item] = out.get(item, 0) + n
        return out


# --- stations and trains ------------------------------------------------------------------

CARRIAGE = {"L": "locomotive", "l": "locomotive", "C": "cargo-wagon", "F": "fluid-wagon"}


class Line:
    """Coordinates along and across one straight, level track: a = along the track (x for an
    east-west track), c = across. `heading` is the way a train runs into the station."""

    def __init__(self, heading, centre):
        self.heading, self.centre = heading, centre
        self.horizontal = heading in ("east", "west")
        self.sign = sum(VEC[heading])                 # +1: a grows the way the train runs
        self.right = sum(VEC[RIGHT[heading]])         # +1: the train's right is the growing side of c

    def tile(self, a, row, side):
        """Tile `row` rows off the track (1 = touching the rails) on `side` (+1 or -1), at a."""
        c = self.centre + row if side > 0 else self.centre - 1 - row
        return (a, c) if self.horizontal else (c, a)

    def point(self, a, c):
        return (a, c) if self.horizontal else (c, a)

    def toward(self, side):
        """The compass name of the direction from `side` toward the track."""
        if self.horizontal:
            return "north" if side > 0 else "south"
        return "west" if side > 0 else "east"

    def carriages(self, stop, consist):
        """Centres (along the track) of a train's carriages when it stands at the stop."""
        return [stop - self.sign * (STOP_TO_FRONT + PITCH * k) for k in range(len(consist))]

    def gap(self, a):
        """The tile just behind the carriage centred at a (between it and the next one)."""
        return a - 4 if self.sign > 0 else a + 3


def platform(p, line, stop, consist, station, mode="load", sides=(1, -1), inserter="inserter",
             chest="iron-chest", pole="medium-electric-pole", flow=None, fuel=None, bar=None,
             belt="transport-belt"):
    """A station on a straight track that already lies: the train stop (centre `stop` along the
    track, on the train's right) and, for every cargo wagon of `consist` (a string of L, l, C, F:
    locomotive, locomotive facing back, cargo wagon, fluid wagon, front first), six inserters a
    side working through six chests, with a belt along the outside:

        row 4  belt            mode "load":   belt -> inserter -> chest -> inserter -> wagon
        row 3  inserter        mode "unload": the other way round
        row 2  chest
        row 1  inserter, and a pole in the gap between carriages (medium: reaches all four rows)
        rails  (two rows)
        ...the same again on the other side: ten rows in all

    `flow` is the compass direction the belts run (default: with the train when loading, against
    it when unloading). `fuel` = {"coal": 40}: a chest and an inserter per locomotive on the side
    away from the stop, the chest filled once by the builder. `bar`: stacks each buffer chest
    takes (default: all 32; 7 chests-rows of 100 plates = one train load a side). Returns {"belts": {side: (first
    tile, last tile) in flow order}, "poles": [...], "carriages": [...]}.
    """
    centres = line.carriages(stop, consist)
    p.lay({"item": "train-stop", "x": line.point(stop, line.centre + 2 * line.right)[0],
           "y": line.point(stop, line.centre + 2 * line.right)[1], "dir": line.heading, "station": station})
    flow = flow or (line.heading if mode == "load" else BACK[line.heading])
    out = {"belts": {}, "poles": [], "carriages": centres}
    inward = {side: line.toward(side) for side in sides}
    for side in sides:
        drop = inward[side] if mode == "load" else BACK[inward[side]]
        tiles = []
        for a, kind in zip(centres, consist):
            if kind != "C":
                continue
            for t in range(a - 3, a + 3):
                tiles.append(t)
                p.add(inserter, *line.tile(t, 1, side), drop=drop)
                p.add(chest, *line.tile(t, 2, side), **({"bar": bar} if bar else {}))
                p.add(inserter, *line.tile(t, 3, side), drop=drop)
        if tiles:
            first, last = (min(tiles), max(tiles)) if sum(VEC[flow]) > 0 else (max(tiles), min(tiles))
            p.belt([line.tile(first, 4, side), line.tile(last, 4, side)], item=belt)
            out["belts"][side] = (line.tile(first, 4, side), line.tile(last, 4, side))
    for k, a in enumerate(centres):
        g = line.gap(a)
        for side in set(sides) | ({-line.right} if fuel else set()):
            if _shared_ok(p, pole, *line.tile(g, 1, side)) and p.add(pole, *line.tile(g, 1, side)):
                out["poles"].append(line.tile(g, 1, side))
        if fuel and consist[k] in "Ll":
            side = -line.right
            t = g + line.sign
            p.add(inserter, *line.tile(t, 1, side), drop=line.toward(side))
            p.add(chest, *line.tile(t, 2, side), put=dict(fuel))
    return out


def _shared_ok(p, item, x, y):
    """An optional 1x1 piece (a pole) may go on (x, y): the tile is free, or another plan lays
    the same piece there (Plan.add accepts that; its `optional` test does not)."""
    other = p.reserved.get((x, y), ("", ""))[1]
    return p._can(x, y) or ((x, y) not in p.tiles and layout.same_family(other, item)
                            and (p.world.buildable(x, y) or (x, y) in p.ignore))


def load_bar(chests=6):
    """Stacks a loading platform's buffer chest may hold: the six chests beside a wagon hold
    one wagon load, no more. Unlimited chests (32 stacks, 9,600 ore a wagon) soaked up the
    belt: the ore filled the chests of the wagons nearest the belt's head for half an hour
    before any reached the last wagon, which stood empty while the train waited to be full."""
    return math.ceil(WAGON_SLOTS / chests)


def train(p, line, stop, consist, home, schedule, fuel=None):
    """The rolling stock of one train standing at the stop, front first, coupled as it is placed.
    The last carriage carries the schedule: when it is placed the train is complete, gets its
    schedule and leaves. `home` (a station of the schedule) lets a later survey find the train
    wherever it is."""
    centres = line.carriages(stop, consist)
    for k, (a, kind) in enumerate(zip(centres, consist)):
        x, y = line.point(a, line.centre)
        ent = {"item": CARRIAGE[kind], "x": x, "y": y, "dir": BACK[line.heading] if kind == "l" else line.heading,
               "home": home}
        if kind in "Ll" and fuel:
            ent["put"] = dict(fuel)
        if k == len(consist) - 1:
            ent["schedule"] = schedule
        p.lay(ent)


def record(station, *conditions):
    """One stop of a schedule. Conditions are the game's WaitCondition tables, or the short
    forms "full", "empty", ("time", seconds), ("inactivity", seconds); the train leaves when
    any one holds."""
    waits = []
    for c in conditions:
        if isinstance(c, str):
            c = {"type": c}
        elif isinstance(c, tuple):
            c = {"type": c[0], "ticks": int(c[1] * 60)}
        waits.append({"compare_type": "or", **c})
    return {"station": station, "wait_conditions": waits}


# --- generators ---------------------------------------------------------------------------

def shuttle(p, a1, a2, c, axis="h", wagons=4, load_end="high", stations=None, inserter="inserter",
            chest="iron-chest", fuel=None, sides=(1, -1)):
    """(a) The shuttle line: one straight single track from a1 to a2 (even numbers; c, the
    track's centre across, is odd), a station at each end and one double-headed train
    (locomotive, `wagons` cargo wagons, locomotive facing back) that never turns round, so the
    line needs no signal, no curve and no second track. axis "h": a = x, the track runs
    east-west; "v": a = y. The train loads at the `load_end` ("high": the a2 end) until full and
    unloads at the other until empty; it is placed at the unloading station, where the fuel
    chests are. Returns the two platforms' ends (see platform)."""
    fuel = fuel or {"coal": 40}
    high, low = ("east", "west") if axis == "h" else ("south", "north")
    track = Track(*((a1, c) if axis == "h" else (c, a1)), high)
    track.until(**{"x" if axis == "h" else "y": a2})
    p.lay(track)
    consist = "L" + "C" * wagons + "l"
    ends = {"high": (Line(high, c), a2 - 1), "low": (Line(low, c), a1 + 1)}
    load, unload = ends[load_end], ends["low" if load_end == "high" else "high"]
    names = stations or (f"{p.name} load", f"{p.name} unload")
    p.phase += 1
    out = {"load": platform(p, *load, consist, names[0], "load", sides, inserter, chest),
           "unload": platform(p, *unload, consist, names[1], "unload", sides, inserter, chest, fuel=fuel),
           "track": track, "consist": consist, "stations": names}
    p.phase += 1
    train(p, *unload, consist, names[1], [record(names[0], "full"), record(names[1], "empty")], fuel)
    return out


def main_line(p, a1, a2, c, axis="h", block=48):
    """(b) A stretch of the two-track main line, right-hand running: track centres c - 2 and
    c + 2 (c odd: the grid line; a1, a2 even), a rail signal every `block` tiles on each track.
    With right-hand running the signals stand on the outer side of each track (rows c - 4 and
    c + 3), never between the tracks. Returns (the track toward a2, the track toward a1)."""
    if axis == "h":
        there = Track(a1, c + 2, "east").until(x=a2)      # eastbound runs on the south track
        back = Track(a2, c - 2, "west").until(x=a1)
    else:
        there = Track(c - 2, a1, "south").until(y=a2)     # southbound runs on the west track
        back = Track(c + 2, a2, "north").until(y=a1)
    p.lay(there)
    p.lay(back)
    for t in (there, back):
        for i in range(block // 2 - 1, len(t.pieces) - 1, block // 2):
            p.lay(t.signal(piece=i))
    return there, back


ARRIVING = {"w": "east", "e": "west", "n": "south", "s": "north"}   # heading of the traffic an arm brings
LEAVING = {v: k for k, v in {"e": "east", "w": "west", "s": "south", "n": "north"}.items()}
JUNCTION = 17      # a junction's tracks reach this far from its centre along every arm


def junction(p, cx, cy, arms="nesw", extent=JUNCTION):
    """A level junction of two-track lines at the grid node cx,cy (both odd): "nesw" is a
    crossing, three letters a T. Every arriving track gets a right turn (leaves the straight
    15 tiles before the centre), a left turn (11 before) and the way straight on, as far as
    those arms exist. Signals: a chain signal on each arriving track before its first switch,
    a rail signal on each leaving track after its last merge, nothing inside: the junction is
    one block, a train enters only when its exit is free. The turns cut the corners of the four
    cells: keep 15 tiles from both grid lines free there. Returns {arm: {"in": (x, y), "out":
    (x, y)}}: the rail ends where the lines join (in: where the arriving track starts)."""
    lead = (extent - 15) // 2
    if extent % 2 == 0 or lead < 1:
        raise ValueError("a junction's extent is odd and at least 17")
    routes, chains, ends = [], [], {}
    for arm in arms:
        h = ARRIVING[arm]
        (fx, fy), (rx, ry) = VEC[h], VEC[RIGHT[h]]
        t = Track(cx - extent * fx + 2 * rx, cy - extent * fy + 2 * ry, h)
        ends.setdefault(arm, {})["in"] = (t.x, t.y)
        t.straight(lead)
        targets = [LEAVING[RIGHT[h]] in arms, LEAVING[BACK[RIGHT[h]]] in arms, LEAVING[h] in arms]
        if any(targets):
            chains.append(t.signal("rail-chain-signal"))
        if targets[0]:
            routes.append((LEAVING[RIGHT[h]], t.fork().right().straight(lead)))
        if targets[1] or targets[2]:
            t.straight(2)
        if targets[1]:
            routes.append((LEAVING[BACK[RIGHT[h]]], t.fork().left().straight(lead + 2)))
        if targets[2]:
            t.until(**({"x": cx + extent * fx} if fx else {"y": cy + extent * fy}))
            routes.append((LEAVING[h], t))
        else:
            routes.append((None, t))
    for _, t in routes:
        p.lay(t)
    p.phase += 1
    p.lay(chains)
    for out, t in routes:
        if out:
            p.lay(t.signal())
            ends.setdefault(out, {})["out"] = (t.x, t.y)
    p.phase -= 1
    return ends


FIRST_TRACK = 32   # a cell's first station track lies this far north of its south grid line (centre to centre)


def station_block(p, west, east, c, station, consist="LCCCC", mode="unload", inserter="inserter",
                  chest="iron-chest", limit=1, sides=(1, -1)):
    """(b) The standard station of a grid cell: a through track that leaves the northbound
    track of the cell's west corridor (centre x = west) by a right turn, runs east along row c
    (the track's centre, odd), holds one platform and joins the southbound track of the east
    corridor (centre x = east) by another right turn. Right turns only: no track is crossed.
    The switch on the west line is at y = c + 13 and the merge on the east line at y = c + 13,
    so c must be at least FIRST_TRACK north of the cell's south grid line to stay clear of the
    junction there. Lays its own stubs of the two main tracks (the main line plan lays the same
    rails; the builder skips what stands). Signals: chain before the switch, rail after it on
    both branches, chain at the platform's end, rail on the main track before and after the
    merge. `limit` is the stop's train limit. Returns the platform (see platform) with
    "in"/"out": where the stubs join the main tracks."""
    main_w = Track(west, c + 15, "north")            # one piece, then the switch at y = c + 13
    main_w.straight(1)
    side = main_w.fork().right()                     # now heading east on row c, at x = west + 13
    main_w.straight(7)                               # 14 tiles on: clear of the curve
    side.straight(1)
    side.until(x=east - 13)
    leave = side.fork().right().straight(1)          # heading south on the east line, at y = c + 13
    main_e = Track(east, c - 1, "south").until(y=leave.y)
    p.lay([main_w, side, leave, main_e])
    line = Line("east", c)
    stop = east - 16
    if line.carriages(stop, consist)[-1] - 3 < west + 15:
        raise ValueError("the cell is too narrow for this train")
    p.phase += 1
    p.lay(main_w.signal("rail-chain-signal", piece=0))
    p.lay(main_w.signal())
    p.lay(side.signal(piece=4))                      # after the curve, before the platform
    p.lay(side.signal("rail-chain-signal"))
    p.lay(main_e.signal(piece=0))
    p.lay(leave.signal())
    out = platform(p, line, stop, consist, station, mode, sides, inserter, chest)
    for e in p.entities:
        if e["item"] == "train-stop" and e.get("station") == station and limit:
            e["limit"] = limit
    p.phase -= 1
    out.update({"in": (west, c + 15), "out": (leave.x, leave.y), "main_w": (main_w.x, main_w.y), "main_e": (east, c - 1)})
    return out


def free_site(p, width, height, far=160, step=16, danger=150):
    """Top-left corner (a multiple of `step`) of charted ground with nothing on it, no water, no
    ore and no plan, at least `far` tiles from every building and `danger` from every enemy
    building the map knows, nearest first; ground with trees
    is taken only when there is no bare ground. For test plans."""
    w = p.world
    charted = {(cx, cy) for cx, cy in w.db.execute("select cx, cy from charted")}
    ours = {(int(x) // 32, int(y) // 32) for x, y in w.db.execute("select x, y from entity where force = 'player'")}
    nests = [(x, y) for x, y in w.db.execute("select x, y from entity where force = 'enemy'")]
    for trees in (False, True):
        busy = set()
        for src in (w.solid, w.water, w.ore, p.reserved):
            for t in src:
                if not (trees and src is w.solid and t in w.wild):
                    busy.add((t[0] // step, t[1] // step))
        best = None
        for cx, cy in charted:
            for x in range(cx * 32, cx * 32 + 32, step):
                for y in range(cy * 32, cy * 32 + 32, step):
                    near = min((math.hypot((x + width / 2) / 32 - ox - 0.5, (y + height / 2) / 32 - oy - 0.5) * 32
                                for ox, oy in ours), default=1e9)
                    if near < far + max(width, height) / 2 or (best and near >= best[0]):
                        continue
                    if any((i, j) not in charted for i in range(x // 32, (x + width - 1) // 32 + 1)
                           for j in range(y // 32, (y + height - 1) // 32 + 1)):
                        continue
                    if any((i, j) in busy for i in range(x // step, (x + width - 1) // step + 1)
                           for j in range(y // step, (y + height - 1) // step + 1)):
                        continue
                    if any(x - danger < nx < x + width + danger and y - danger < ny < y + height + danger for nx, ny in nests):
                        continue
                    best = (near, x, y)
        if best:
            return best[1], best[2]
    raise SystemExit(f"no free charted ground of {width}x{height} at least {far} tiles from the base")


def test_plans(quiet=False, at=None):
    """The example plans, each on its own empty ground: a shuttle with a 1-2-1 train, a stretch
    of main line with a T junction, and a station block between two main-line stubs with a
    single-headed 1-4 train going round."""
    made = []

    def done(p, note):
        path = p.save(folder=layout.PLANS / TEST_DIR)
        made.append(path)
        bill = ", ".join(f"{n} {item}" for item, n in sorted(p.bill().items()))
        print(f"{p.name}: {len(p.entities)} entities at {note} -> {path.relative_to(ROOT)}\n  {bill}")
        if not quiet:
            print(p.draw())

    p = RailPlan("rail-test-shuttle", "線路の試験: まっすぐの単線 96 タイル、両端に駅、1-2-1 の往復列車")
    x, y = at[0] if at else free_site(p, 112, 16)
    shuttle(p, x + 8, x + 104, y + 7, wagons=2, stations=("試験 積み", "試験 降ろし"))
    done(p, f"x {x}..{x + 112}, y {y}..{y + 16}")

    p = RailPlan("rail-test-junction", "線路の試験: 複線(右側通行)の幹線 64 タイルと T 字の分岐、信号つき")
    x, y = at[1] if at else free_site(p, 112, 48)
    cx, cy = x + 91, y + 25
    ends = junction(p, cx, cy, "wns")
    main_line(p, cx - JUNCTION - 64, cx - JUNCTION, cy, block=32)
    done(p, f"x {x}..{x + 112}, y {y}..{y + 48}; node {cx},{cy}; arms end at {ends}")

    p = RailPlan("rail-test-block", "線路の試験: 格子のセルの駅(西の線から右折で入り、東の線へ右折で出る)と 1-4 の列車")
    x, y = at[2] if at else free_site(p, 144, 56)
    west, east, c = x + 9, x + 9 + 124, y + 11
    names = ("試験 セル駅", "試験 折り返し")
    station_block(p, west, east, c, names[0], inserter="inserter")
    # A loop to make the block a railway of its own: the two main stubs joined round the south.
    loop = Track(east, c + 15, "south").straight(4).right().until(x=west + 13).right().until(y=c + 15)
    p.lay(loop)
    p.phase += 1
    p.lay({"item": "train-stop", "x": west + 13 + 41, "y": c + 36 - 2, "dir": "west", "station": names[1]})
    p.phase += 1
    train(p, Line("east", c), east - 16, "LCCCC", names[0],
          [record(names[0], ("time", 10)), record(names[1], ("time", 5))], {"coal": 40})
    done(p, f"x {x}..{x + 144}, y {y}..{y + 56}; station row {c}")
    return made


# --- the first real line: east iron -> the v2 seed district ---------------------------------

EAST_IRON = {
    "name": "rail-east-iron",
    "west": 184, "east": 408,          # rail ends (even); the track is the corridor's eastbound track
    "stations": ("東の鉄 積み", "東の鉄 降ろし"),
    "gate": (222, -37),                 # v2-red's iron lane starts here (scale.SITE["A"], scale.GATE_Y)
    "plates": 363,                      # column of east-iron-1's plate belt (north-flowing, rows -25..-20)
    "tap": (-25, -24, -23),             # rows where a fast inserter lifts plates off that belt
    "coal": (369, -27, -25),            # east-iron-1's coal: the column x=369 (rows -28..-25), the row y=-25 east of it
    "bar": 7,                           # stacks a buffer chest takes: 24 chests x 700 = one train load a station
    "wait": 300,                        # seconds a train stands at most (it also leaves when full / empty)
}


def east_iron(quiet=False, save=True):
    """plans/rail-east-iron.json: one 1-4-1 shuttle on the eastbound track of the corridor
    (rail centre y = scale.GRID y0 + 2 = -31, rows -32..-31) between the east iron smelter and
    the gates of the v2 seed district.

      west  x 184..228  "東の鉄 降ろし": the platform on the NORTH side (rows -33..-36: fast inserter,
            chest, fast inserter, belt). The belt runs east along row -36 to (222,-36) and north
            into the iron gate (222,-37), v2-red's first lane tile. No belt crosses a track.
      east  x 364..408  "東の鉄 積み": the platform on the SOUTH side (rows -30..-27). Its belt
            starts at three fast inserters that lift plates off east-iron-1's plate belt
            (column 363, rows -25..-23), runs north along x = 365, east along row -27 and under
            the coal column x = 369.
      fuel  at the east station, from east-iron-1's coal belts: a long-handed inserter at
            (369,-29) straight from the coal column into the locomotive standing at x = 369,
            and inserter -> chest (403,-27) -> long-handed inserter (403,-29) for the one at
            x = 404. Each locomotive is also placed with 50 coal (about 20 runs).

    The train is placed at the west station. It needs v2-red (the gate) and east-iron-1 (plates,
    coal, the pole rows it is wired to). Chests are barred to one train load a station, so a
    line that is not emptied hands the plates back to east-iron-1's trunk within the hour."""
    from . import scale
    cfg = EAST_IRON
    c = scale.GRID["y0"] + scale.GRID["track_centres"][1]
    a1, a2 = cfg["west"], cfg["east"]
    load_name, unload_name = cfg["stations"]
    # Ring posts are placed around every other plan's ground (bin/perimeter update moves a post
    # that a new plan claims), so the unbuilt ones do not hold ground against a rail line.
    others = [q.stem for q in layout.PLANS.glob("*.json") if not q.stem.startswith("defense-ring-")]
    p = RailPlan(cfg["name"], "東の鉄の往復線: 1-4-1 の列車 1 本が、東の鉄の製錬所 (x 364..408) で鉄板を積み、"
                 "v2 種の区画の鉄の門 (222,-37) の前 (x 184..228) で降ろす。線路は通路の東行きの線 (y -32..-31)。"
                 "高速インサータ 6 本/両、チェストは 7 スタックまで。燃料は東の駅で石炭のベルトから。"
                 " Generated by bin/rail line east-iron; regenerate, do not edit.", reserve=others)
    track = Track(a1, c, "east").until(x=a2)
    p.lay(track)
    consist = "LCCCCl"
    west, east = (Line("west", c), a1 + 1), (Line("east", c), a2 - 1)
    p.phase += 1
    un = platform(p, *west, consist, unload_name, "unload", sides=(-1,), inserter="fast-inserter", bar=cfg["bar"])
    lo = platform(p, *east, consist, load_name, "load", sides=(1,), inserter="fast-inserter", bar=cfg["bar"])
    # West: the platform belt on to the gate.
    gx, gy = cfg["gate"]
    end = un["belts"][-1][1]
    p.belt([(end[0] + 1, end[1]), (gx, end[1])], last="north")
    if gy != end[1] - 1:
        raise SystemExit(f"{p.name}: the gate {gx},{gy} is not the tile north of the platform belt row {end[1]}")
    # East: plates off east-iron-1's belt, round to the platform belt.
    px, rows = cfg["plates"], cfg["tap"]
    start = lo["belts"][1][0]                                   # first tile of the platform belt
    for y in rows:
        p.add("fast-inserter", px + 1, y, drop="east")
    cx = cfg["coal"][0]
    p.belt([(px + 2, max(rows)), (px + 2, start[1]), (cx - 2, start[1])])
    p.add("underground-belt", cx - 1, start[1], dir="east", ug="input")
    p.add("underground-belt", cx + 1, start[1], dir="east", ug="output")
    if start[0] > cx + 2:
        p.belt([(cx + 2, start[1]), (start[0] - 1, start[1])])
    # Fuel: both locomotives at the east station, from the coal belts beside it.
    back, front = lo["carriages"][-1], lo["carriages"][0]
    if back != cx:
        raise SystemExit(f"{p.name}: the rear locomotive stands at x={back}, the coal column is x={cx}")
    p.add("long-handed-inserter", cx, c + 2, drop="north")       # coal column (cx, c+4) -> the locomotive
    fx = front - 1
    p.add("medium-electric-pole", fx - 1, cfg["coal"][1], optional=True)
    p.add("inserter", fx, cfg["coal"][2] - 1, drop="north")      # coal row -> chest
    p.add("iron-chest", fx, cfg["coal"][1], bar=1)
    p.add("long-handed-inserter", fx, c + 2, drop="north")       # chest -> the locomotive
    p.phase += 1
    wait = cfg["wait"]
    train(p, *west, consist, unload_name,
          [record(load_name, "full", ("time", wait)), record(unload_name, "empty", ("time", wait))], {"coal": 50})
    if not quiet:
        print(p.draw())
    bill = p.bill()
    print(f"{p.name}: {len(p.entities)} entities, track {a2 - a1} tiles: "
          + ", ".join(f"{n} {item}" for item, n in sorted(bill.items(), key=lambda kv: -kv[1])))
    if save:
        print(f"  -> plans/{p.save().name}")
    return p


# --- ore lines: a racetrack from a patch to an ore terminal (bin/rail line NAME) ------------
#
# One line = one closed double-track circuit on a grid corridor (right-hand running): the
# eastbound track runs to the patch, a loop of left turns (it crosses nothing) carries the
# loading platform beside the patch and comes back as the westbound track; at the west end
# a second loop of left turns carries the unloading platform and joins the eastbound track
# again. Single-headed trains (1-4) run round it; there is no switch anywhere, so the only
# signals are plain rail signals one train-length apart. More trains = more ore, up to what
# the platforms take. Lines are named; everything else (where the loops go, how many trains,
# the block length, the fuel) is derived from the patch, the ground and the rates.

LINES = {
    "iron-e": {"ore": "iron-ore", "seed": (743, -64), "names": ("東の鉄鉱 積み", "東の鉄鉱 降ろし"),
               "note": "the nearest iron of 1M+ clear of nests that no other plan mines (two parts split by "
                       "a water channel, 3.6M); the ore terminal is the first free ground east of the "
                       "east-iron outpost on the corridor y = -33"},
}
CONSIST = "LCCCC"                   # single-headed: the loops turn the train round
ORE_STACK = 50                      # items a stack of any ore (game data)
FUEL_MJ = {"coal": 4.0, "solid-fuel": 12.0}
LOCO_MJ_PER_TICK = 0.01             # 600 kW while a forward locomotive pulls (game data)
BAND_SPAN = 7                       # rows of one drill band of expand.field (drills, belt, drills)


def _quarter():
    """Tiles a quarter turn moves the rail end forward (and sideways): read from EXT."""
    return Track(0, 1, "east").go("LLLL").x


Q = _quarter()


def platform_length(consist=CONSIST):
    """Straight track a platform needs: the train standing with its front 3 tiles behind the
    stop, plus a carriage end on each side; even."""
    need = STOP_TO_FRONT + PITCH * (len(consist) - 1) + ROLLING["locomotive"][1] + 3
    return int(math.ceil(need / 2) * 2)


def block_length(consist=CONSIST):
    """Tiles between two signals: one train and one carriage of slack."""
    return PITCH * (len(consist) + 1)


def piece_length(kind, pdir):
    return 2.83 if kind == "S" and pdir % 4 else LENGTH[kind]


def racetrack(w, e, c, length):
    """The closed circuit of an ore line on the east-west grid line c (odd): eastbound on
    c + 2 from the west loop to x = e, the loading loop north of the corridor (platform
    heading west on row yn), westbound on c - 2 back to x = w, the unloading loop south of the
    corridor (platform heading east on row ys). Left turns only, apart from the one right
    turn into each main track, and nothing crosses: the westbound track starts west of the
    loading loop and the eastbound east of the unloading loop. Returns (track, info)."""
    ce, cw = c + 2, c - 2
    yn, ys = cw - 2 * Q, ce + 2 * Q          # the least a loop can be: legs of no straight length
    a0 = w + length + 2 * Q
    if e - a0 < block_length():
        raise ValueError(f"the line from x={w} to x={e} is too short for a trunk")
    t = Track(a0, ce, "east")
    spans = {}
    t.until(x=e).go("LLLL").until(y=yn + Q).go("LLLL")
    first = len(t.pieces)
    t.until(x=e - length)
    spans["load"] = (first, len(t.pieces))
    t.go("LLLL").until(y=cw - Q).go("RRRR").until(x=w).go("LLLL").until(y=ys - Q).go("LLLL")
    first = len(t.pieces)
    t.until(x=w + length)
    spans["unload"] = (first, len(t.pieces))
    t.go("LLLL").until(y=ce + Q).go("RRRR")
    if (t.x, t.y, t.d) != (a0, ce, 4):
        raise AssertionError(f"the circuit does not close: ends at {t.x},{t.y} {D16[t.d]}")
    box = (w - Q - 2, yn - 6, e + Q + 2, ys + 6)
    return t, {"yn": yn, "ys": ys, "a0": a0, "spans": spans, "box": box, "east": ce, "west": cw}


def signals(p, t, spans, block):
    """Rail signals on the circuit: one where each platform starts and ends, then one every
    `block` tiles of track (a spot taken by a cliff or the platform's equipment moves on to the
    next piece). Returns the number laid."""
    n, since, fixed = 0, 0.0, set()
    for a, z in spans.values():
        for i in (a - 1, z):
            for k in range(i, i + 4):           # the first spot that is free
                if p.lay(t.signal(piece=k % len(t.pieces)), optional=True):
                    fixed.add(k % len(t.pieces))
                    n += 1
                    break
    inside = {i for a, z in spans.values() for i in range(a, z)}
    for i, (kind, pdir, *_r) in enumerate(t.pieces):
        since += piece_length(kind, pdir)
        if i in fixed:
            since = 0.0
        elif i not in inside and since >= block and p.lay(t.signal(piece=i), optional=True):
            since, n = 0.0, n + 1
    return n


def trip(tiles, consist=CONSIST):
    """(seconds, MJ of fuel) for `tiles` of level track from standstill to standstill: the
    train physics of trip_seconds, counting the ticks the locomotives pull."""
    weight = sum(PHYSICS[c][0] for c in consist)
    braking = sum(PHYSICS[c][1] for c in consist)
    friction = sum(PHYSICS[c][2] for c in consist)
    locos = max(consist.count("L"), 1)
    pull = 10 * locos
    slow = (braking + friction) / weight
    v = x = 0.0
    pulling = 0
    for tick in range(1, 10 ** 6):
        if v * v / (2 * slow) >= tiles - x:
            v -= slow
            if v <= 0:
                return tick / 60 + 0.1, pulling * LOCO_MJ_PER_TICK * locos
        else:
            nv = min(TOP_SPEED, (max(0.0, v - friction / weight) + pull / weight) * (1 - 0.0075 / (weight / 1000)))
            if nv >= v - 1e-9 and v < TOP_SPEED:
                pulling += 1
            v = nv
        x += v


def fleet(rate, lap, consist=CONSIST, inserter="fast-inserter", sides=1, stack=ORE_STACK, fuel="coal"):
    """How many trains carry `rate` items a minute round a circuit of `lap` tiles with two
    stations: each run is half the lap, each platform loads or unloads every wagon through six
    inserters a side. Returns a dict (all derived: nothing here is a chosen number)."""
    wagons = consist.count("C")
    load = wagons * WAGON_SLOTS * stack
    stand = WAGON_SLOTS * stack / (INSERTER_RATE[inserter] * 6 * sides)
    run, mj = trip(lap / 2, consist)
    turn = 2 * run + 2 * stand                     # one train's lap
    platform_max = load * 60 / (stand + run)       # a platform is free again once the train has left
    trains_per_hour = rate * 60 / load
    n = max(1, math.ceil(rate * turn / 60 / load)) + 1        # +1: one always standing at the loading platform
    coal = 2 * mj / FUEL_MJ[fuel]
    # A train at the loading platform also leaves when nothing has gone in for as long as the
    # supply takes to bring one wagon's ore: a stalled field sends a part load on, it never
    # holds the line for ever.
    idle = max(round(stand) // 4, math.ceil(WAGON_SLOTS * stack * 60 / max(rate, 1)))
    return {"train_load": load, "stand_s": round(stand), "run_s": round(run), "lap_s": round(turn), "trains": n,
            "load_idle_s": idle,
            "trains_per_hour": round(trains_per_hour, 1), "platform_max_per_min": round(platform_max),
            "fuel_per_lap": round(coal, 1), "fuel_per_hour": math.ceil(coal * trains_per_hour)}


def materials(g, bill, stop=("iron-plate", "copper-plate", "steel-plate", "stone", "stone-brick", "coal",
                             "plastic-bar", "iron-ore", "copper-ore")):
    """A bill in plates, steel and stone (the recipes walked down to those)."""
    out = {}

    def walk(item, n, depth=0):
        r = g.recipes.get(item)
        if item in stop or not r or item not in r["out"] or depth > 8:
            out[item] = out.get(item, 0) + n
            return
        for i, a in r["in"].items():
            walk(i, a * n / r["out"][item], depth + 1)

    for item, n in bill.items():
        walk(item, n)
    return {k: round(v) for k, v in out.items()}


def _group(ore, seed):
    """The ore patches of the atlas that make the deposit around `seed`: the one whose box is
    nearest, and every patch of the same ore whose box touches its box grown by a band."""
    from . import expand
    same = [q for q in expand.patches() if q["name"] == ore]
    if not same:
        raise SystemExit(f"no {ore} patch in the atlas (bin/atlas build)")
    gap = lambda q, x, y: math.hypot(max(q["x1"] - x, 0, x - q["x2"]), max(q["y1"] - y, 0, y - q["y2"]))
    core = min(same, key=lambda q: gap(q, *seed))
    near = lambda q: (q["x1"] <= core["x2"] + BAND_SPAN and core["x1"] <= q["x2"] + BAND_SPAN
                      and q["y1"] <= core["y2"] + BAND_SPAN and core["y1"] <= q["y2"] + BAND_SPAN)
    return sorted((q for q in same if near(q)), key=lambda q: q["y1"])


def _free_column(p, x, y1, y2):
    return all(p._can(x, y) for y in range(min(y1, y2), max(y1, y2) + 1))


def _nearest_pole(p, x, y):
    names = ("small-electric-pole", "medium-electric-pole", "big-electric-pole")
    best = min(((math.dist(t, (x, y)), t) for t, nme in p.world.solid.items() if nme in names), default=None)
    return best[1] if best else None


def _laid_terminal(name, e, length, block):
    """The west end of the trunk of the saved version of plans/NAME.json, when the line still
    ends at x = e (else None: the line moved and its terminal is chosen again)."""
    path = layout.PLANS / f"{name}.json"
    if not path.exists():
        return None
    trunk = json.loads(path.read_text(encoding="utf-8")).get("line", {}).get("trunk")
    if not trunk or trunk[1] != e or e - trunk[0] < length + 2 * Q + block:
        return None
    return trunk[0]


def collectors(p, col, row, head, low=None, high=None, level=False, item="fast-transport-belt"):
    """The belts that bring the bands to the loading platform's belt on `row`, which runs west
    from (col - 1, row) (from (col, row) when a band lies on the row itself) to x = head. The
    bands below the row reach column col (it flows north from y = low), the ones above reach
    column col - 1 (it flows south from y = high). The south column turns west one row short
    of the belt row and north again under col - 1, so the two columns side-load the belt's first
    tile from either side: the south bands' ore goes on the south lane, the north bands' on the
    north lane, and each lane carries half the belt."""
    if low is not None and low > row:
        p.belt([(col, low), (col, row + 1), (col - 1, row + 1)], item=item, last="north")
    p.belt([(col if level else col - 1, row), (head, row)], item=item)
    if high is not None and high < row:
        p.belt([(col - 1, high), (col - 1, row - 1)], item=item)


def _saved_field(name, drop=()):
    """The drill bands of the saved plans/NAME.json: [{"y", "drills": [(x, y, dir)], "belt",
    "lo", "hi", "poles": [(item, x, y)]}] (top-left tiles), or None when it has none. A band
    whose row is in `drop` is left out."""
    path = layout.PLANS / f"{name}.json"
    if not path.exists():
        return None
    plan = json.loads(path.read_text(encoding="utf-8"))
    rows = plan.get("line", {}).get("bands") or []
    ents = plan["entities"]
    out = []
    for by in rows:
        if by in drop:
            continue
        ds = [(round(e["x"] - 1.5), round(e["y"] - 1.5), e.get("dir", "north")) for e in ents
              if e["item"] == "electric-mining-drill" and round(e["y"] - 1.5) in (by - 3, by + 1)]
        if not ds:
            continue
        lo, hi = min(d[0] for d in ds), max(d[0] for d in ds) + 2
        belt = next((e["item"] for e in ents if e["item"] in ("transport-belt", "fast-transport-belt")
                     and (math.floor(e["x"]), math.floor(e["y"])) == (hi, by)), "transport-belt")
        poles = sorted((e["item"], math.floor(e["x"]), math.floor(e["y"])) for e in ents
                 if e["item"] in ("small-electric-pole", "medium-electric-pole")
                 and math.floor(e["y"]) == by - 1 and lo - 4 <= math.floor(e["x"]) <= hi + 4)
        poles.sort(key=lambda q: q[1])          # west first: the band's power comes from the west
        out.append({"y": by, "drills": ds, "belt": belt, "lo": lo, "hi": hi, "poles": poles})
    return out or None


def _lay_field(p, g, saved, ore):
    """Lay the bands of _saved_field again, piece for piece; returns them as expand.field
    returns its bands (y, end, belt, poles, drills, ore)."""
    per = None
    bands = []
    for b in saved:
        for x, y, facing in b["drills"]:
            p.add("electric-mining-drill", x, y, dir=facing)
        p.belt([(b["hi"], b["y"]), (b["lo"] - 1, b["y"])], item=b["belt"])
        poles = [(x, y) for _item, x, y in b["poles"]]      # laid by ore_line after the feeders
        per = per or g.drill(ore)
        n = len(b["drills"])
        side = max(sum(1 for d in b["drills"] if d[2] == f) for f in ("south", "north")) * per
        cap = g.belt(b["belt"])
        bands.append({"y": b["y"], "end": (b["lo"] - 1, b["y"]), "belt": b["belt"], "poles": poles, "drills": n,
                      "ore": min(n * per, cap, 2 * min(side, cap / 2) if side * 2 > n * per else 1e9)})
    return bands


def ore_line(name, quiet=False, save=True, drop=(), refield=False):
    """plans/rail-NAME.json: drills on the patch, the loading loop beside it, the trunk on the
    corridor, the unloading loop at the first free ground to the west, poles from the grid,
    signals, and the trains the ore needs (docs/rail.md, "Ore lines")."""
    from . import expand, scale
    cfg = LINES[name]
    g = expand.Game()
    c = scale.GRID["y0"]
    others = [q.stem for q in layout.PLANS.glob("*.json")
              if not q.stem.startswith("defense-ring-") and q.stem != f"rail-{name}"]
    load_name, unload_name = cfg["names"]
    p = RailPlan(f"rail-{name}", "", reserve=others)
    length, block = platform_length(), block_length()
    fast = "fast-transport-belt"
    # 1. Drills: the whole deposit, every band flowing west (expand.field, the plant's rules).
    pc = {**expand.PLANT, **expand.config().get("plant", {})}
    yn = c - 2 - 2 * Q
    main_row = yn - 5                               # the loading platform's belt row
    cap = g.belt(fast)                              # one platform belt: the line's ceiling
    # Drills: lay the field on a scratch plan, keep the bands nearest the platform belt until
    # they fill it, then lay only those (same rows) - no drill stands idle behind a full belt.
    # A line laid before keeps its drill field as it stands (expand.field's rules change; laid
    # anew, every drill would move and the standing ones would be in the way): --refield lays it
    # again from the patch.
    saved = None if refield else _saved_field(p.name, drop)
    parts, keep, have = ([], {}, 0.0) if saved else (_group(cfg["ore"], cfg["seed"]), {}, 0.0)
    trial = RailPlan("scratch", reserve=others)
    found = [(abs(b["y"] - main_row), b["y"], k, b["ore"]) for k, part in enumerate(parts)
             for b in expand.field(trial, g, part, "west", pc)]
    # Each lane of the platform belt has its own side: the bands below the belt row reach its
    # south lane, the ones above its north lane (step 2), so each side fills half the belt.
    have = {-1: 0.0, 1: 0.0}
    for _, y, k, ore in sorted(found):
        sides = (-1, 1) if y == main_row else ((1,) if y > main_row else (-1,))
        if y not in drop and all(have[sd] < cap / 2 for sd in sides):
            keep.setdefault(k, set()).add(y)
            for sd in sides:
                have[sd] += ore / len(sides)
    p.phase = 3
    bands = _lay_field(p, g, saved, cfg["ore"]) if saved else []
    for k, part in enumerate(parts):
        rows = keep.get(k)
        if rows:
            drop = [y for _, y, kk, _ in found if kk == k and y not in rows]
            bands += expand.field(p, g, part, "west", pc, row=min(rows), skip=drop)
    if not bands:
        raise SystemExit(f"{p.name}: no drill fits on the {cfg['ore']} at {cfg['seed']}")
    lower = [b for b in bands if b["y"] > main_row]
    upper = [b for b in bands if b["y"] < main_row]
    level = [b for b in bands if b["y"] == main_row]
    # 2. Collectors: the lower bands side-load into a column `col` flowing north, the upper ones
    #    into the column west of it (col - 1) flowing south. Both columns side-load onto the
    #    platform belt's first tile (col - 1, main_row), one from each side, so the lower ore
    #    runs on the south lane and the upper ore on the north lane: the lower column turns west
    #    one row short of the belt row and north again under col - 1. (Turning it straight into
    #    the belt row put every band on the north lane: half the belt idle, the upper bands
    #    blocked.)
    x = min(b["end"][0] for b in bands) - 1
    span_lo = (main_row + 1, max((b["y"] for b in lower), default=main_row))
    span_up = (min((b["y"] for b in upper), default=main_row), main_row - 1)
    while x > 0 and not (_free_column(p, x, *span_lo) and _free_column(p, x - 1, *span_up)
                         and (not lower or p._can(x - 1, main_row + 1))
                         and not any(b["y"] == main_row + 1 for b in lower)
                         and all(_free_column(p, xx, b["y"], b["y"]) for b in bands for xx in range(x + 1, b["end"][0]))):
        x -= 1
    col = x
    e = (col - 1 - Q - 3) // 2 * 2                  # the loading loop's east curve stays clear of the collectors
    # 3. The ore terminal: the first ground east of the grid's first line where the unloading
    #    loop fits (its box, the trunk rows, and the rows of its platform's equipment).
    cw, ce = c - 2, c + 2
    ys = ce + 2 * Q
    # A line regenerated keeps the terminal it was laid at (what stands of it, and the plans
    # that took the ore from its handover since, would rule that ground out); anything that
    # really overlaps shows up as a problem of the plan.
    w = _laid_terminal(p.name, e, length, block)
    for wx in ([] if w is not None else range(scale.GRID["x0"] + Q + 3 + (scale.GRID["x0"] + Q + 3) % 2, e - length - 2 * Q - block, 2)):
        box = [(xx, yy) for xx in range(wx - Q - 1, wx + length + 2 * Q + 1) for yy in range(cw - 1, ys + 5)]
        if all(p._can(*t) for t in box[::7]) and all(p._can(*t) for t in box):
            w = wx
            break
    if w is None:
        raise SystemExit(f"{p.name}: no free ground for the unloading loop between x={scale.GRID['x0']} and {e}")
    t, info = racetrack(w, e, c, length)
    p.phase = 0
    p.lay(t)
    p.phase = 1
    lo = platform(p, Line("west", yn), e - length + 1, CONSIST, load_name, "load", sides=(-1,), inserter="fast-inserter",
                  belt=fast, bar=load_bar())
    un_line, un_stop = Line("east", ys), w + length - 1
    un = platform(p, un_line, un_stop, CONSIST, unload_name, "unload", sides=(1,), inserter="fast-inserter", belt=fast)
    # fuel: a chest and an inserter into the locomotive standing at the unloading platform
    loco = un_line.carriages(un_stop, CONSIST)[0]
    fa = loco - 2
    # 4. Belts from the collectors to the loading platform's belt (it starts at its east end).
    start = lo["belts"][-1][0]
    collectors(p, col, main_row, start[0] + 1, span_lo[1] if lower else None, span_up[0] if upper else None,
               level=bool(level), item=fast)
    for b in bands:
        ex, ey = b["end"]
        to = col + 1 if b in lower or b in level else col
        if ex - 1 >= to:
            p.belt([(ex - 1, ey), (to, ey)], item=b["belt"] if b["belt"] == fast else fast)
    # 5. Rates and the fleet.
    ore_rate = min(sum(b["ore"] for b in bands), cap)
    f = fleet(ore_rate, t.length)
    p.add("inserter", fa, ys + 1, drop="north")
    p.add("iron-chest", fa, ys + 2, put={"coal": max(f["fuel_per_hour"], ORE_STACK)})
    nsig = signals(p, t, info["spans"], block)
    # 6. Power: the grid's nearest pole -> the unloading platform -> the loading platform ->
    #    the first pole of every band (medium poles; links to small poles stay within 7).
    home = _nearest_pole(p, *un["poles"][0])
    if home is None:
        p.problems.append("no standing pole to take power from")
    else:
        p.wire(home, un["poles"][0], reach=7, item="medium-electric-pole")
    p.wire(un["poles"][0], lo["poles"][0], reach=9, item="medium-electric-pole")
    for b in bands:
        if b["poles"]:
            p.wire(lo["poles"][-1], b["poles"][0], reach=7, item="medium-electric-pole")
    # A kept field's own poles go in after the feeders: where a feeder took a pole's tile, the
    # feeder's pole (the better kind) stands for both.
    for b in saved or ():
        for item, x, y in b["poles"]:
            p.add(item, x, y, optional=True)
    # 7. Trains on the eastbound trunk, one block apart, front first toward the patch.
    p.phase = 4
    east = Line("east", ce)
    placed = 0
    for k in range(f["trains"]):
        stop = e - 2 - k * block
        if east.carriages(stop, CONSIST)[-1] - 3 < info["a0"]:
            break
        train(p, east, stop, CONSIST, unload_name,
              [record(load_name, "full", ("inactivity", f["load_idle_s"])),
               record(unload_name, "empty", ("inactivity", f["stand_s"] // 4))],
              {"coal": ORE_STACK})
        placed += 1
    hand = (un["belts"][1][1][0] - 1, un["belts"][1][1][1])
    bill = p.bill()
    mats = materials(g, bill)
    p.description = (f"鉄道の鉱石線 {name}: {cfg['ore']} {sum(b['drills'] for b in bands)} 基の採掘機 → 積み駅 "
                     f"「{load_name}」(x {e - length}..{e}, y {yn}) → 複線 {e - w} タイル (y {cw} 西行き / {ce} 東行き) → "
                     f"降ろし駅「{unload_name}」(x {w}..{w + length}, y {ys})、鉱石は ({hand[0]},{hand[1]}) から西へ "
                     f"(精錬の列へ渡す)。1-4 の列車 {placed} 本、一周 {t.length:.0f} タイル、信号 {nsig}。"
                     f" {cfg['note']}. Generated by bin/rail line {name}; regenerate, do not edit.")
    meta = {"line": {"ore": cfg["ore"], "ore_per_min": round(ore_rate), "drills": sum(b["drills"] for b in bands),
                     "trains": placed, "fleet": f, "lap_tiles": round(t.length), "trunk": [w, e, c],
                     "loading": [e - length, yn], "unloading": [w, ys], "handover": {"at": list(hand), "dir": "west",
                                                                                      "item": cfg["ore"], "rate": round(ore_rate)},
                     "signals": nsig, "block": block, "materials": mats, "bands": sorted(b["y"] for b in bands),
                     "dropped_bands": sorted(drop)}}
    if not quiet:
        print(p.draw())
    print(f"{p.name}: {len(p.entities)} entities; " + ", ".join(f"{n} {i}" for i, n in sorted(bill.items(), key=lambda kv: -kv[1])))
    print(f"  ore {round(ore_rate)}/min from {sum(b['drills'] for b in bands)} drills in {len(bands)} bands; lap {t.length:.0f} tiles, "
          f"{f['run_s']} s a run, {f['stand_s']} s to load or unload, {f['lap_s']} s a lap; trains {placed} "
          f"(needed {f['trains']}); a platform takes up to {f['platform_max_per_min']}/min; fuel {f['fuel_per_lap']} coal a lap, "
          f"{f['fuel_per_hour']}/h for the fleet")
    print(f"  trunk x {w}..{e} on y {c}; loading loop x {e - length - 2 * Q}..{e + Q}; unloading loop x {w - Q}..{w + length + 2 * Q}; "
          f"ore leaves at {hand} heading west; signals {nsig} (block {block})")
    print("  materials: " + ", ".join(f"{n} {i}" for i, n in sorted(mats.items(), key=lambda kv: -kv[1])))
    if p.problems:
        raise SystemExit(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems[:20]))
    if save:
        print(f"  -> plans/{p.save(**meta).name}")
    return p, meta


def line_numbers(tiles, wagons=4, inserter="fast-inserter", sides=1, wait=300, supply=None, belt=900):
    """What a one-belt-a-station shuttle delivers a minute: the least of the train (loading
    and unloading through `sides` rows of six inserters a wagon), the station belt and the
    supply. Returns a dict."""
    load, stand, run, rate = cycle(tiles, wagons, inserter, sides=sides)
    out = {"train_load": load, "stand_s": stand, "run_s": run, "train_per_min": rate, "belt_per_min": belt,
           "per_min": min(rate, belt, supply if supply is not None else 1e9)}
    out["round_trip_s"] = 2 * min(stand, wait) + 2 * run
    return out


# --- the game -----------------------------------------------------------------------------

def game(fn, payload):
    """Call a function of lua/modules/rail.lua with one JSON argument and decode its reply."""
    out = crew.call(fn, payload, module="rail")
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        hint = " (is the module loaded? bin/rail load)" if "nil" in out or "rail" in out else ""
        raise RuntimeError(f"rail.{fn}: unexpected reply from the game{hint}: {out[:300]}")


def job(op, **fields):
    """A rail job as a crew command: a wait that lua/modules/rail.lua ends when the job is done.
    Without that module in the game the worker waits ten seconds and goes on."""
    return {"type": "wait", "ticks": 600, "rail": {"op": op, **fields}}


def install(build):
    """Teach agent.build the rail family: survey and verify ask lua/modules/rail.lua about
    those entities (the rest goes the usual way), orders turns their place/put commands into
    rail jobs, and a curve is counted as the three rails it costs. Safe to call twice."""
    if getattr(build, "_rail_installed", False):
        return
    base_survey, base_orders, base_verify, base_add = build.survey, build.orders, build.verify, build.Kit.add

    def parts(entities):
        mine = [i for i, e in enumerate(entities) if e["item"] in ITEMS]
        taken = set(mine)
        return mine, [i for i in range(len(entities)) if i not in taken]

    def survey(plan, extra=()):
        ents = plan["entities"]
        mine, rest = parts(ents)
        if not mine:
            return base_survey(plan, extra)
        more = {ents[i]["item"] for i in mine} | {item for i in mine for item in ents[i].get("put") or {}}
        info = base_survey({**plan, "entities": [ents[i] for i in rest]}, extra=list(extra) + sorted(more))
        got = game("survey", {"entities": [ents[i] for i in mine]})
        if got.get("error"):
            raise SystemExit(f"cannot build: {got['error']}")
        merged = [None] * len(ents)
        for i, r in zip(rest, info["entities"] if isinstance(info["entities"], list) else []):
            merged[i] = r
        for i, r in zip(mine, got["entities"]):
            merged[i] = r
        info["entities"] = merged
        info["obstacles"] = ((info["obstacles"] if isinstance(info["obstacles"], list) else [])
                             + (got["obstacles"] if isinstance(got["obstacles"], list) else []))
        return info

    def orders(plan, info, kit, todo, spots):
        cmds = base_orders(plan, info, kit, todo, spots)
        if not any(plan["entities"][i]["item"] in ITEMS for i in todo):
            return cmds
        out, k, ent, after = [], 0, None, None
        track = track_boxes(plan["entities"])       # the guard's ground (the level-crossing rule)
        for cmd in cmds:
            if cmd["type"] in ("place", "rotate"):     # one per entity of todo, in order
                if after:
                    out.append(after)
                ent, after, k = plan["entities"][todo[k]], None, k + 1
                if ent["item"] not in ITEMS:
                    ent = None
                elif cmd["type"] == "rotate":          # it stands: set its name or its schedule right
                    if ent.get("station"):
                        out.append(job("name", x=ent["x"], y=ent["y"], station=ent["station"]))
                    if ent.get("schedule"):
                        out.append(job("schedule", x=ent["x"], y=ent["y"], home=ent.get("home"), records=ent["schedule"],
                                       track=track))
                    continue
                else:
                    out.append(job("place", **{f: ent[f] for f in ("item", "entity", "x", "y", "dir", "station", "limit") if f in ent}))
                    if ent.get("schedule"):            # after the fuel is in
                        after = job("schedule", x=ent["x"], y=ent["y"], home=ent.get("home"), records=ent["schedule"],
                                    track=track)
                    continue
            elif cmd["type"] == "put" and ent is not None and (cmd["x"], cmd["y"]) == (ent["x"], ent["y"]):
                # crew's put looks for "the entity at x,y" and would find the rail under the carriage
                out.append(job("put", x=cmd["x"], y=cmd["y"], item=cmd["item"], count=cmd["count"]))
                continue
            elif after:
                out.append(after)
                after = None
            out.append(cmd)
        if after:
            out.append(after)
        return out

    def verify(plan):
        ents = plan["entities"]
        mine, rest = parts(ents)
        if not mine:
            return base_verify(plan)
        merged = [None] * len(ents)
        if rest:
            for i, r in zip(rest, base_verify({**plan, "entities": [ents[i] for i in rest]})):
                merged[i] = r
        for i, r in zip(mine, game("verify", [ents[i] for i in mine])):
            merged[i] = r
        return merged

    def add(self, ent):
        more = cost(ent) - 1 if ent["item"] == "rail" and not ent.get("_adjust") else 0
        if more:
            ent = {**ent, "put": {**(ent.get("put") or {}), "rail": more}}
        return base_add(self, ent)

    build.survey, build.orders, build.verify, build.Kit.add = survey, orders, verify, add
    build._rail_installed = True


def load_plan(name):
    """A plan by path or by name (looked for in plans/ and plans/rail/)."""
    from pathlib import Path
    for path in (Path(name), layout.PLANS / f"{name}.json", layout.PLANS / TEST_DIR / f"{name}.json"):
        if path.is_file():
            return path
    raise SystemExit(f"no such plan: {name}")


# --- numbers ------------------------------------------------------------------------------

# Items a second one inserter moves between a chest and a cargo wagon with a hand of one item,
# measured in a sandbox game (2.1.25): the same both ways. The hand grows with research:
# bulk-inserter gives the bulk inserter 2, inserter-capacity-bonus 1..7 more (docs/rail.md).
INSERTER_RATE = {"inserter": 0.86, "long-handed-inserter": 1.25, "fast-inserter": 2.51, "bulk-inserter": 2.51}
WAGON_SLOTS = 40
# Rolling stock from the game's prototypes: weight, braking force, friction force; a locomotive
# pushes 10 a tick (600 kW) when it faces the way the train runs, air resistance 0.0075.
PHYSICS = {"L": (2000, 10, 0.5), "l": (2000, 10, 0.5), "C": (1000, 3, 0.5), "F": (1000, 3, 0.5)}
TOP_SPEED = 1.2   # tiles a tick, with coal


def trip_seconds(tiles, consist="LCCCCl"):
    """Seconds from leaving one stop to standing at the next, `tiles` of level track on, with
    coal and no braking research: the game's train physics tick by tick (cargo weighs nothing).
    Checked against a 1-4-1 in the sandbox: 101 tiles 9.4 s, 251 15.4 s, 481 22.2 s."""
    weight = sum(PHYSICS[c][0] for c in consist)
    braking = sum(PHYSICS[c][1] for c in consist)
    friction = sum(PHYSICS[c][2] for c in consist)
    pull = 10 * max(consist.count("L"), 1)       # the locomotives facing forward
    slow = (braking + friction) / weight
    v = x = 0.0
    for tick in range(1, 10 ** 6):
        if v * v / (2 * slow) >= tiles - x:
            v -= slow
            if v <= 0:
                return tick / 60 + 0.1
        else:
            v = min(TOP_SPEED, (max(0.0, v - friction / weight) + pull / weight) * (1 - 0.0075 / (weight / 1000)))
        x += v


def cycle(tiles, wagons=4, inserter="inserter", hand=1, stack=100, sides=2):
    """One shuttle's round trip: (items a trip, seconds standing at each station, seconds
    running each way, items a minute)."""
    load = wagons * WAGON_SLOTS * stack
    stand = WAGON_SLOTS * stack / (INSERTER_RATE[inserter] * hand * 6 * sides)
    run = trip_seconds(tiles, "L" + "C" * wagons + "l")
    return load, stand, run, load * 60 / (2 * stand + 2 * run)


def numbers(tiles=266, wagons=4, stack=100):
    """Print what one shuttle carries over `tiles` (default: the east iron line)."""
    load, _, run, _ = cycle(tiles, wagons, stack=stack)
    print(f"train 1-{wagons}-1: {wagons} wagons x {WAGON_SLOTS} stacks x {stack} = {load} items; "
          f"platform {PITCH * (wagons + 2) + 2} tiles of straight track; station 10 rows (both sides), 6 (one side)")
    print(f"run of {tiles} tiles: {run:.0f} s each way")
    print(f"{'inserters (12 a wagon)':34} {'items/s a wagon':>15} {'stand s':>8} {'round trip s':>12} {'trips/h':>8} {'items/min':>10}")
    for label, name, hand in (("inserter", "inserter", 1), ("long-handed", "long-handed-inserter", 1),
                              ("fast-inserter", "fast-inserter", 1), ("bulk-inserter, hand 2", "bulk-inserter", 2),
                              ("bulk-inserter, hand 4", "bulk-inserter", 4), ("bulk-inserter, hand 12", "bulk-inserter", 12)):
        load, stand, run, rate = cycle(tiles, wagons, name, hand, stack)
        print(f"{label:34} {INSERTER_RATE[name] * hand * 12:15.1f} {stand:8.0f} {2 * stand + 2 * run:12.0f} "
              f"{3600 / (2 * stand + 2 * run):8.1f} {rate:10.0f}")
    print("the two belts of a station (one a side) carry 2 x 900/min (yellow) or 2 x 1,800 (red): past that the belts limit, not the train")


FUEL_LOW = 10        # fuel items in a locomotive below which a helper brings coal
FUEL_GIVE = 50       # coal a locomotive gets
FUEL_LUA = r'''local o = {}
for _, t in pairs(game.train_manager.get_trains{surface = game.surfaces[1], force = "player"}) do
  for _, l in pairs(t.locomotives.front_movers) do o[#o + 1] = l end
  for _, l in pairs(t.locomotives.back_movers) do o[#o + 1] = l end
end
local r = {}
for _, l in pairs(o) do
  local inv = l.get_fuel_inventory()
  r[#r + 1] = {x = l.position.x, y = l.position.y, fuel = inv and inv.get_item_count() or 0, moving = l.train.speed ~= 0}
end
rcon.print(helpers.table_to_json(r))'''


def locomotives():
    """Every locomotive of ours: [{x, y, fuel, moving}] (one cheap read of the train manager)."""
    from . import rcon
    out = json.loads(rcon.lua(FUEL_LUA) or "[]")
    return out if isinstance(out, list) else []


def refuel(dry=False, locos=None, sources=None, log=print):
    """One helper carries coal to the locomotives that stand with fewer than FUEL_LOW fuel items
    (crew.lua `refuel`). A line's fuel chest is filled once when it is built and by nobody after:
    both trains of rail-iron-e stood dry on the trunk with 8,000 ore each and every steel furnace
    behind them starved (2026-12-21). Returns the helper's name(s)."""
    from . import autopilot, build, robots, sentinel
    locos = locomotives() if locos is None else locos
    grid, pins = robots.enemy_grid(), autopilot.read_pins()
    dry_ones = [l for l in locos if l["fuel"] < FUEL_LOW and not l["moving"]
                and not robots.unsafe((l["x"], l["y"]), grid) and not autopilot.held_at(l["x"], l["y"], pins)]
    if not dry_ones:
        return []
    cx, cy = sum(l["x"] for l in dry_ones) / len(dry_ones), sum(l["y"] for l in dry_ones) / len(dry_ones)
    chests = (sentinel.fuel_sources(None) if sources is None else sources)[0]
    want = FUEL_GIVE * len(dry_ones)
    coal = sorted(((x, y, n) for x, y, it, n in chests if it == "coal" and n >= want),
                  key=lambda c: math.dist((c[0], c[1]), (cx, cy)))
    if not coal:
        log(f"rail fuel: {len(dry_ones)} locomotives stand dry and no chest holds {want} coal")
        return []
    x, y, _ = coal[0]
    cmds = [{"type": "walk", "x": x, "y": y, "radius": 3}, {"type": "take", "x": x, "y": y, "item": "coal", "count": want}]
    for l in sorted(dry_ones, key=lambda l: math.dist((l["x"], l["y"]), (x, y))):
        cmds += [{"type": "walk", "x": l["x"], "y": l["y"] + 3, "radius": 2},
                 {"type": "refuel", "x": l["x"], "y": l["y"], "radius": 6, "item": "coal", "min": FUEL_LOW, "give": FUEL_GIVE}]
    log(f"rail fuel: {len(dry_ones)} locomotives dry (" + ", ".join(f"{l['x']:.0f},{l['y']:.0f}" for l in dry_ones)
        + f"); a helper brings {want} coal from ({x:g},{y:g})")
    if dry:
        return []
    if build.helpers_free() <= 0:
        return []
    return build.start([(None, None, cmds)], build.HELPERS)


def main():
    from . import build
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("-") and not a[1:].isdigit()}
    args = [a for a in args if a not in flags]
    cmd = args[0] if args else ""
    if cmd == "numbers":
        numbers(*(int(a) for a in args[1:3]))
    elif cmd == "plans":
        test_plans(quiet="-q" in flags)
    elif cmd == "line" and len(args) == 2 and args[1] in LINES:
        drop = set()
        for _ in range(4):
            p, meta = ore_line(args[1], quiet="-q" in flags, save="--save" in flags, drop=drop,
                               refield="--refield" in flags)
            if "--save" not in flags:
                break
            # A band whose drills no builder can walk to is dropped and the plan laid again.
            from . import tidy
            stuck, _traps = tidy.plan_walk(p.name)
            rows = {min(meta["line"]["bands"], key=lambda y: abs(y - e["y"])) for e in stuck
                    if e["item"] in ("electric-mining-drill", "transport-belt", "small-electric-pole")}
            if not rows - drop:
                if stuck:
                    print(f"  {len(stuck)} entities no builder can reach: " + ", ".join(
                        f"{e['item']} {e['x']},{e['y']}" for e in stuck[:5]))
                break
            drop |= rows
            print(f"  bands {sorted(rows)} cannot be reached on foot: laying the plan again without them")
    elif cmd == "size" and len(args) >= 3:
        print(json.dumps(fleet(float(args[1]), float(args[2])), ensure_ascii=False))
    elif cmd == "line" and args[1:] == ["east-iron"]:
        east_iron(quiet="-q" in flags, save="--dry" not in flags)
        n = line_numbers(EAST_IRON["east"] - EAST_IRON["west"])
        print(f"  train {n['train_load']} plates; {n['stand_s']:.0f} s to load or unload (one side, fast inserters), "
              f"{n['run_s']:.0f} s a run; the train could carry {n['train_per_min']:.0f}/min, the station belt "
              f"{n['belt_per_min']}/min; the plates come from east-iron-1 (188/min, 375 with east-iron-2)")
    elif cmd == "load":
        crew.load("rail")
        print("loaded")
    elif cmd == "fuel":
        for l in locomotives():
            print(f"  locomotive ({l['x']:.0f},{l['y']:.0f}) fuel {l['fuel']}" + (" moving" if l["moving"] else " standing"))
        print(refuel(dry="--dry" in sys.argv))
    elif cmd in ("check", "run", "verify", "trains") and len(args) > 1:
        install(build)
        path = load_plan(args[1])
        plan = build.load_plan(path)
        workers = int(args[2]) if len(args) > 2 else 1
        if cmd == "check":
            problems = validate(plan["entities"])
            if problems:
                raise SystemExit("geometry:\n  " + "\n  ".join(problems))
            ends = open_ends(plan["entities"])
            print(f"geometry ok: {sum(1 for e in plan['entities'] if e['item'] == 'rail')} rail pieces, "
                  f"{len(ends)} open ends" + (": " + ", ".join(f"{x},{y} {D16[d]}" for x, y, d in ends[:8]) if ends else ""))
            plan, info, jobs, left = build.prepare(path, workers, "--partial" in flags)
            later = sum(1 for r in info["entities"] if r.get("later"))
            build.describe(plan, jobs, left)
            if later:
                print(f"  {later} entities (signals, stops, rolling stock) can only be checked by the game once their rails lie")
            if "-v" in flags:
                for _, _, cmds in jobs:
                    print(json.dumps(cmds, ensure_ascii=False))
        elif cmd == "run":
            sys.exit(0 if build.run(path, workers, "--partial" in flags, follow="--detach" not in flags) else 1)
        elif cmd == "verify":
            result = build.verify(plan)
            for ent, r in zip(plan["entities"], result):
                if "-v" in flags or not r["ok"] or r.get("rail") is False:
                    print(f"{ent.get('entity', ent['item']):24} {ent['x']:7} {ent['y']:7}  " + json.dumps(r, ensure_ascii=False))
            print(f"{sum(1 for r in result if r['ok'])} of {len(result)} entities stand")
        else:
            stations = sorted({e["station"] for e in plan["entities"] if e.get("station")})
            for t in game("trains", {"stations": stations}):
                print(json.dumps(t, ensure_ascii=False))
            try:
                for line in json.loads(crew.call("lines", module="rail") or "[]") or []:
                    print("guarded line " + json.dumps(line, ensure_ascii=False))
            except Exception:   # an older rail.lua in the game: no guard to report
                pass
    else:
        sys.exit(__doc__)
