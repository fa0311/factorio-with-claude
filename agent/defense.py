"""Defence plans: turret clusters on a belt of magazines, chest-fed turret clusters for any
site, turret creep on nests, piercing rounds.

  bin/defense                  list the plans
  bin/defense NAME [-q]        generate plans/NAME.json, print a picture and the bill
  bin/defense all              generate every fixed defence plan (not defense-1-ne, being built)
  bin/defense guard PLAN...    a chest-fed turret group for each exposed side of those plans'
                               sites: plans/defense-g-*.json
  bin/defense guards           the same for every plan that is not a defence plan, plus the
                               bus bands up to y=-300 (defense-5-nw)
  bin/defense --walls ...      also wall the clusters (needs stone bricks; docs/defense.md says
                               why this run does without)

The threat (see agent/threat.py, docs/defense.md): attacks come from the nests that the
pollution cloud reaches, toward the polluting buildings nearest them. So the clusters sit on
the side of each exposed asset that faces its nest, a few tiles out.

Ammunition is automatic and needs no worker near the base: one assembler makes firearm
magazines from the iron plate belt south of the furnaces (one inserter takes plates, so at most
~0.8 plate/s); an output inserter on each side puts them onto a one-lane "ammo line", a plain
belt that runs past the clusters and ends. Every turret has an inserter from the line; the
line fills up and stops, and refills whatever the turrets use. Turrets are placed with 10
magazines each so they work before the line arrives. Only the inserters need power.

Sites away from the lines (outposts, the oil field, the rocket block, the north bands) get a
"pinwheel": four turrets around one iron chest of 200 magazines, an inserter from the chest
into each turret, one pole. The chest lasts for about 8,000 bullets; nobody has to come by.
Where no pole is within 50 tiles the group is four turrets placed with 50 magazines each.

Piercing rounds: an assembler on each ammo line takes magazines off the line, adds copper and
steel from a chest beside it and puts piercing rounds back on the line downstream
(defense-5-piercing for the east line, part of defense-3-west for the west line).

Every defence plan carries a "defense" record (order, the nests it faces, what must stand
first, the stock it needs); agent/threat.py `escalate` uses it to say what to queue next.
"""
import json
import math
import sys

from . import layout
from .layout import OPPOSITE, PLANS, STEP, Plan
from .paths import RUNTIME

layout.SIZE.update({"gun-turret": (2, 2), "laser-turret": (2, 2), "radar": (3, 3), "stone-wall": (1, 1)})

AMMO = "firearm-magazine"
PIERCING = "piercing-rounds-magazine"
FILL = 10            # magazines put into each turret when it is built
CHEST = "iron-chest"
CHEST_AMMO = 200     # magazines in a pinwheel's chest (2 of its 32 slots)
FAR_FILL = 50        # magazines per turret where there is no power for inserters
POLE = "small-electric-pole"
WALLS = "--walls" in sys.argv

# The magazine assembler under the iron plate belt (tile row -24, moving east, powered by the
# furnace-row pole at (1,-25)). Its two output inserters start the two ammo lines.
SOURCE = (0, -22)                     # top-left of the assembler
SOURCE_IN = (1, -23)                  # takes plates from the belt at (1,-24)
SOURCE_POLE = (1, -19)
EAST_OUT, EAST_START = (2, -19), (2, -18)
WEST_OUT, WEST_START = (0, -19), (0, -18)
# Where a line of one plan goes on in a later plan: the tile after the earlier plan's last belt.
NE_JUNCTION = (78, -67)
W_JUNCTION = (-73, 3)
# Builders stand here to use the depot chests and spawn at (5,-16): keep belts off.
KEEP_OFF = {(x, y) for x in range(3, 13) for y in range(-23, -14)} | \
           {(x, y) for x in range(-36, -30) for y in range(-19, -14)}

LEFT = {"north": "west", "south": "east", "east": "north", "west": "south"}
RIGHT = {"north": "east", "south": "west", "east": "south", "west": "north"}


def move(t, d, n=1):
    dx, dy = STEP[d]
    return (t[0] + dx * n, t[1] + dy * n)


class Line:
    """A belt of ammunition being laid tile by tile: `go` routes it on, `cluster` lays a
    straight stretch with turrets on its sides. `head` is the next tile to lay."""

    def __init__(self, plan, start, avoid=()):
        self.p, self.head, self.avoid = plan, tuple(start), set(avoid)
        self.length = 0

    def go(self, to, last=None, clear=0):
        """Route the line to tile `to`, its belt there pointing `last`. `clear` keeps that
        many tiles on from `to` (and three to each side) free for a cluster that follows,
        so the route cannot arrive from that side."""
        keep = set()
        if clear:
            side = LEFT[last]
            for i in range(1, clear + 1):
                for j in range(-3, 4):
                    keep.add(move(move(to, last, i), side, j))
        before = len(self.p.entities)
        self.p.route(self.head, to, last=last, avoid=self.avoid | keep)
        self.length += sum(1 for e in self.p.entities[before:] if "belt" in e["item"])
        # the next tile is one step on from the last belt laid
        d = last or self.p.entities[-1].get("dir", "north")
        self.head = move(to, d)

    def cluster(self, heading, pairs=2, sides=("left", "right"), walls=WALLS):
        """A straight stretch of 2*pairs belts from the head toward `heading`, a turret and
        an inserter on each chosen side every second tile, and one pole that powers all
        the inserters of a 2-pair block. Returns (turret tiles, the first pole)."""
        p = self.p
        start = self.head
        tiles = [move(start, heading, i) for i in range(2 * pairs)]
        for t in tiles:
            p.add("transport-belt", *t, dir=heading)
        self.length += len(tiles)
        self.head = move(tiles[-1], heading)
        placed = []
        for side_name in sides:
            side = (LEFT if side_name == "left" else RIGHT)[heading]
            for i in range(0, 2 * pairs, 2):
                belt = tiles[i]
                ins = move(belt, side)
                # the turret's 2x2 top-left: one step past the inserter, aligned with the pair
                tx, ty = move(belt, side, 2)
                if side == "west":
                    tx -= 1
                if side == "north":
                    ty -= 1
                if heading in ("north",):
                    ty -= 1          # pair runs upward: (belt i, belt i+1) are y and y-1
                if heading in ("west",):
                    tx -= 1
                p.add("inserter", *ins, drop=side)
                p.add("gun-turret", tx, ty, put={AMMO: FILL})
                placed.append((tx, ty))
        # poles: between the two inserters of each 2-pair block, on the first side used
        side = (LEFT if sides[0] == "left" else RIGHT)[heading]
        poles = []
        for i in range(1, 2 * pairs, 4):
            at = move(tiles[i], side)
            p.add(POLE, *at)
            poles.append(at)
        for a, b in zip(poles, poles[1:]):
            p.wire(a, b)
        if walls:
            wall_ring(p, placed, margin=3)
        return placed, poles[0]


def laser_row(p, x, y, n, heading="east"):
    """Laser turrets (once researched): n turrets in a row from tile x,y with a pole between
    each pair, no belt. Wire the first pole to the base with power(). 2.1: 1000 hp, range 24,
    20 damage per shot every 40 ticks, 24 kW idle and up to 1.2 MW while firing."""
    poles = []
    for i in range(n):
        tx, ty = move((x, y), heading, 3 * i)
        p.add("laser-turret", tx, ty)
        if i % 2 == 0:
            at = move((tx, ty), heading, 2)
            p.add(POLE, *at)
            poles.append(at)
    for a, b in zip(poles, poles[1:]):
        p.wire(a, b)
    return poles


def wall_ring(p, turrets, margin=3):
    """Stone walls on the ring `margin` tiles outside the turrets' box; tiles that are taken
    (the belt, poles) stay open."""
    xs = [t[0] for t in turrets] + [t[0] + 1 for t in turrets]
    ys = [t[1] for t in turrets] + [t[1] + 1 for t in turrets]
    x1, y1, x2, y2 = min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin
    for x in range(x1, x2 + 1):
        for y in range(y1, y2 + 1):
            if x in (x1, x2) or y in (y1, y2):
                p.add("stone-wall", x, y, optional=True)


def nearest_pole(p, near, exclude=()):
    """The closest pole that stands or is planned (in another plan or this one)."""
    poles = [t for t, n in p.world.solid.items() if n == POLE]
    poles += [t for t, (plan, item) in p.reserved.items() if item == POLE]
    poles += [t for t, i in p.tiles.items() if p.entities[i]["item"] == POLE]
    poles = [t for t in poles if t not in exclude]
    return min(poles, key=lambda t: math.dist(t, near))


def power(p, pole):
    """Wire a pole of this plan to the base's network."""
    other = nearest_pole(p, pole, exclude={pole} | {t for t, i in p.tiles.items() if p.entities[i]["item"] == POLE})
    p.wire(pole, other)


def radar(p, near, pole_from):
    """A radar on the first free 3x3 spot around `near`, powered from `pole_from`."""
    x0, y0 = near
    for r in range(0, 12):
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                if max(abs(dx), abs(dy)) != r:
                    continue
                x, y = x0 + dx, y0 + dy
                ring = [(x + i, y + j) for i in range(-1, 4) for j in range(-1, 4)]  # keep a walkway
                if all(p._can(*c) for c in ring):
                    p.add("radar", x, y)
                    p.add(POLE, x + 3, y + 1)
                    p.wire((x + 3, y + 1), pole_from)
                    return (x, y)
    p.problems.append(f"no room for a radar near {near}")


# --- the plans ---------------------------------------------------------------------------

def source(p):
    """The magazine assembler and the east output (plan 1); the west output comes with the
    west line."""
    p.add("assembling-machine-1", *SOURCE, recipe=AMMO)
    p.add("inserter", *SOURCE_IN, drop="south")
    p.add(POLE, *SOURCE_POLE)
    p.add("inserter", *EAST_OUT, drop="south")


def defense_1_ne():
    """Magazine assembler at the furnaces, ammo line east and north, 4 turrets + radar at the
    copper field's north-east corner (the NE nest at (108,-148) already absorbs pollution)."""
    p = Plan("defense-1-ne", defense_1_ne.__doc__)
    source(p)
    line = Line(p, EAST_START, avoid=KEEP_OFF | {WEST_START, WEST_OUT})
    line.go((78, -16), last="north")
    line.go((78, -62), last="north", clear=4)
    turrets, pole = line.cluster("north", pairs=2)
    power(p, pole)
    radar(p, (82, -76), pole)
    assert line.head == NE_JUNCTION, line.head
    p.line_length = line.length
    return p


def defense_2_factory():
    """The ammo line on north: 4 turrets east of the factory's middle rows and 4 at the
    north-east corner of the planned refinery block, the side facing the NE nest (the
    refinery would stand 25 tiles from it: kill that nest first, see defense-nest-ne).
    Kept east of x=60 so the bus can still grow lanes eastward."""
    p = Plan("defense-2-factory", defense_2_factory.__doc__)
    line = Line(p, NE_JUNCTION)
    line.go((78, -72), last="north")
    line.go((66, -104), last="north", clear=4)
    _, pole1 = line.cluster("north", pairs=2)
    power(p, pole1)
    line.go((90, -125), last="north", clear=4)
    _, pole2 = line.cluster("north", pairs=2)
    power(p, pole2)
    p.line_length = line.length
    return p


def defense_3_west():
    """The west output of the magazine assembler and a line to the iron field's west edge:
    two clusters of 4 facing the W and SW nests, a radar toward the west oil field."""
    p = Plan("defense-3-west", defense_3_west.__doc__)
    p.add("inserter", *WEST_OUT, drop="south")
    line = Line(p, WEST_START, avoid=KEEP_OFF)
    # Round the north of the iron patch, not across it: the rest of the patch is for drills.
    line.go((-28, -18), last="north")
    line.go((-28, -32), last="west")
    line.go((-73, -32), last="south")
    line.go((-73, -22), last="south", clear=4)
    _, pole1 = line.cluster("south", pairs=2)
    line.go((-73, -2), last="south", clear=4)
    _, pole2 = line.cluster("south", pairs=2)
    power(p, pole2)
    p.wire(pole1, pole2)  # along the line, not across the ore
    radar(p, (-80, -40), pole1)
    assert line.head == W_JUNCTION, line.head
    p.line_length = line.length
    return p


def defense_4_south():
    """The west line on to the power plants by the lake (losing the boilers stops
    everything): 4 turrets west of the old plant against the SW nest, 4 south-east of the
    new plant over the coal belt against the S nest."""
    p = Plan("defense-4-south", defense_4_south.__doc__)
    line = Line(p, W_JUNCTION)
    line.go((-24, 30), last="south", clear=4)
    _, pole1 = line.cluster("south", pairs=2)
    power(p, pole1)
    line.go((34, 43), last="east", clear=4)
    _, pole2 = line.cluster("east", pairs=2)
    power(p, pole2)
    p.line_length = line.length
    return p


def nest_creep(name, nest, toward, turrets=6, standoff=13, fill=20):
    """Turret creep: a block of gun turrets `standoff` tiles from a nest's centre on the
    side facing `toward` (our base), each placed with `fill` magazines and no line. At
    evolution < 0.2 (small biters, small worms) the block kills the spawners and the
    defenders; then the turrets are taken back (bin/build scrap). Turrets kill the nest
    in game; nothing is removed by script."""
    p = Plan(name, f"Turret creep on the nest at {nest}: {turrets} gun turrets, {fill} magazines each.")
    dx, dy = toward[0] - nest[0], toward[1] - nest[1]
    k = standoff / math.hypot(dx, dy)
    cx, cy = round(nest[0] + dx * k), round(nest[1] + dy * k)
    cols = (turrets + 1) // 2
    w, h = cols * 2, 4
    for r in range(0, 8):
        for ox in range(-r, r + 1):
            for oy in range(-r, r + 1):
                if max(abs(ox), abs(oy)) != r:
                    continue
                x0, y0 = cx - w // 2 + ox, cy - h // 2 + oy
                if all(p._can(x0 + i, y0 + j) for i in range(-1, w + 1) for j in range(-1, h + 1)):
                    for n in range(turrets):
                        p.add("gun-turret", x0 + (n % cols) * 2, y0 + (n // cols) * 2, put={AMMO: fill})
                    spawners = [(x, y) for x, y in p.world.db.execute(
                        "select x, y from entity where type = 'unit-spawner' and abs(x - ?) < 30 and abs(y - ?) < 30",
                        nest)]
                    reach = [math.dist((x0 + w / 2, y0 + h / 2), s) for s in spawners]
                    p.description += f" Block centre to spawners: {', '.join(f'{d:.0f}' for d in sorted(reach))} tiles (turret range 18)."
                    return p
    p.problems.append(f"no room for {turrets} turrets near {(cx, cy)}")
    return p


def defense_nest_ne():
    """OPTIONAL: kill the NE nest (3 spawners, 1 small worm at (108,-148)) with 6 turrets
    instead of holding it off; the only nest the cloud already touches."""
    return nest_creep("defense-nest-ne", (108, -147), (40, -120))


PLANS = {"defense-1-ne": defense_1_ne, "defense-2-factory": defense_2_factory,
         "defense-3-west": defense_3_west, "defense-4-south": defense_4_south,
         "defense-nest-ne": defense_nest_ne}

# Raw cost per entity in (iron, copper, wood, stone), from the 2.1 recipes read from the game
# (gun turret 20 iron + 10 copper + 10 gears; inserter 1 circuit + 1 gear + 1 iron; ...).
RAW = {"gun-turret": (40, 10, 0, 0), "inserter": (4, 1.5, 0, 0), "transport-belt": (1.5, 0, 0, 0),
       "underground-belt": (8.75, 0, 0, 0), POLE: (0, 0.5, 0.5, 0), "assembling-machine-1": (22, 4.5, 0, 0),
       "radar": (25, 7.5, 0, 0), "stone-wall": (0, 0, 0, 10), AMMO: (4, 0, 0, 0)}
LANE = 4  # magazines per belt tile on the one lane the inserter fills


def cost(p):
    """(iron, copper, wood, stone) to build the plan including the magazines put into the
    turrets, and the magazines the full line holds once it has backed up."""
    total = [0.0] * 4
    for e in p.entities:
        for k, v in enumerate(RAW.get(e["item"], (0, 0, 0, 0))):
            total[k] += v
        for item, n in (e.get("put") or {}).items():
            for k, v in enumerate(RAW.get(item, (0, 0, 0, 0))):
                total[k] += v * n
    held = getattr(p, "line_length", 0) * LANE
    return total, held


GLYPH = {"gun-turret": "G", "laser-turret": "L", "radar": "R", "stone-wall": "W"}


def draw(p, margin=2):
    """Plan.draw with turrets (G), radars (R), walls (W) and the magazine assembler (M)."""
    marks = {}
    base = {"transport-belt": {"north": "^", "south": "v", "east": ">", "west": "<"},
            "underground-belt": "u", "inserter": "i", POLE: "+", "assembling-machine-1": "M", **GLYPH}
    for cell, i in p.tiles.items():
        e = p.entities[i]
        g = base.get(e["item"], "?")
        marks[cell] = g[e.get("dir", "north")] if isinstance(g, dict) else g
    xs, ys = [c[0] for c in marks], [c[1] for c in marks]
    return p.world.draw(min(xs) - margin, min(ys) - margin, max(xs) + margin + 1, max(ys) + margin + 1, marks)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        for name, fn in PLANS.items():
            print(f"{name:18} {fn.__doc__}")
        return
    for name in (PLANS if args[0] == "all" else [args[0]]):
        plan = PLANS[name]()
        if plan.problems or ("-q" not in args and args[0] != "all"):
            print(draw(plan))
        path = plan.save()
        (fe, cu, wood, stone), held = cost(plan)
        print(path, len(plan.entities), "entities:", plan.bill())
        print(f"  raw: {fe:.0f} iron, {cu:.0f} copper, {wood:.0f} wood" + (f", {stone:.0f} stone" if stone else "")
              + (f"; the line holds {held} magazines ({held * 4} iron) once full" if held else ""))
