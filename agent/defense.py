"""Defence plans: turret clusters on a belt of magazines, chest-fed turret clusters for any
site, piercing rounds. Killing nests is bin/assault's job (armed workers, agent/assault.py).

  bin/defense                  list the plans
  bin/defense NAME [-q]        generate plans/NAME.json, print a picture and the bill
  bin/defense all              generate every fixed defence plan (not defense-1-ne, being built)
  bin/defense guard PLAN...    a chest-fed turret group for each exposed side of those plans'
                               sites: plans/defense-g-*.json
  bin/defense guards           the same for every plan that is not a defence plan, plus the
                               bus bands up to y=-300 (defense-5-nw)
  bin/defense site [PLAN...] [--save]
                               defence v2: a belt-fed ring of 4-turret clusters around every
                               outpost (or the outposts of those plans), its own magazine
                               assembler on the outpost's iron chest: plans/defense-site-*.json
  bin/defense --walls ...      also wall the clusters (needs stone bricks; docs/defense.md says
                               why this run does without)

The threat (bin/threat, docs/defense.md): attacks come from the nests that the
pollution cloud reaches, toward the polluting buildings nearest them. So the clusters sit on
the side of each exposed asset that faces its nest, a few tiles out.

Ammunition is automatic and needs no worker near the base: one assembler makes firearm
magazines from the iron plate belt south of the furnaces (one inserter takes plates, so at most
~0.8 plate/s); an output inserter on each side puts them onto a one-lane "ammo line", a plain
belt that runs past the clusters and ends. Every turret has an inserter from the line; the
line fills up and stops, and refills whatever the turrets use. Turrets are placed with 10
magazines each so they work before the line arrives. Only the inserters need power.

Sites away from the lines (outposts, the oil field, the rocket block, the north bands) get a
"pinwheel": four turrets around one iron chest of 100 magazines, an inserter from the chest
into each turret, one pole. The chest holds 1,000 bullets (330 small biters); `bin/defense
refill-job` lists a hauler loop that tops the chests up.
Where no pole is within 50 tiles the group is four turrets placed with 50 magazines each.

Piercing rounds: an assembler on each ammo line takes magazines off the line, adds copper and
steel from a chest beside it and puts piercing rounds back on the line downstream
(defense-5-piercing for the east line, part of defense-3-west for the west line).

Every fixed defence plan carries a "defense" record (the nests it faces, what must stand
first, the stock it needs) for the reader. What is built when is the scheduler's (its defence
gate, config/plan-graph.json); the ring on the factory's outline is agent/perimeter.py's.
"""
import json
import math
import sys
import time

from . import layout
from .layout import OPPOSITE, STEP, Plan
from .layout import PLANS as PLAN_DIR
from .paths import RUNTIME

layout.SIZE.update({"gun-turret": (2, 2), "laser-turret": (2, 2), "radar": (3, 3), "stone-wall": (1, 1)})

AMMO = "firearm-magazine"
PIERCING = "piercing-rounds-magazine"
FILL = 10            # magazines put into each turret when it is built
CHEST = "iron-chest"
CHEST_AMMO = 100     # magazines in a pinwheel's chest (1 of its 32 slots; 400 iron)
FAR_FILL = 50        # magazines per turret where there is no power for inserters
POLE = "small-electric-pole"
WALLS = "--walls" in sys.argv
NEED_FILE = RUNTIME / "quartermaster-need.json"   # bin/quartermaster need (the director's tick, every 10 min)
PIERCING_STOCK = 200  # piercing rounds in the depots before turrets are placed with them


def turret_ammo():
    """What a new turret (and a pinwheel's chest) is placed with: piercing rounds once the
    factory makes more of them than the turrets use (bin/quartermaster need: piercing made over
    the last 10 minutes against the last hour's use counted in piercing rounds) and the depot
    chests hold PIERCING_STOCK; yellow magazines before that, or when the reading is over an
    hour old. Builders take `put` items from the depots: a plan never asks for what is not there."""
    if not hasattr(turret_ammo, "item"):
        turret_ammo.item = AMMO
        try:
            n = json.loads(NEED_FILE.read_text(encoding="utf-8"))
            fresh = time.time() - n.get("time", 0) < 3600
            if fresh and n["made_per_min"] * 60 >= n["piercing_per_hour"] and n.get("stock", 0) >= PIERCING_STOCK:
                turret_ammo.item = PIERCING
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return turret_ammo.item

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
                p.add("gun-turret", tx, ty, put={turret_ammo(): FILL})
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
    try:
        other = nearest_pole(p, pole, exclude={pole} | {t for t, i in p.tiles.items() if p.entities[i]["item"] == POLE})
    except ValueError:
        p.problems.append(f"no pole to wire {pole} to")
        return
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


# --- piercing rounds ---------------------------------------------------------------------

PIERCING_CHEST = {"copper-plate": 200, "steel-plate": 100}  # 100 rounds' worth; refill: docs/defense.md


def station_free(p, tiles, side):
    """Whether a piercing station fits on `side` of the belt tiles (and the tiles are a line)."""
    return all(p._can(*move(t, side, k)) for t in tiles for k in range(1, 7)) and \
        all(p.reserved.get(t, ("", ""))[1] == "transport-belt" or p.world.solid.get(t) == "transport-belt" for t in tiles)


def piercing_station(p, tiles, side, chest=PIERCING_CHEST):
    """An assembler turning the magazines of an ammo line into piercing rounds (2 magazines +
    2 copper + 1 steel, 6 s). `tiles` are three straight belt tiles of the line in flow order;
    the machine stands on `side` of them:

        side+0   inserter in (beside the first tile), pole, inserter out (beside the last)
        side+1..3 the assembler
        side+4   inserter from the chest, pole
        side+5   chest (copper and steel; the inserter takes only what the recipe uses)

    The in-inserter takes magazines only (an inserter feeding a machine takes ingredients), so
    piercing rounds and any magazines the machine has no room for pass on to the turrets.
    Assembling machine 1: 12 s a round, 10 magazines a minute in, 5 rounds out."""
    a, m, b = tiles
    p.add("inserter", *move(a, side), drop=side)
    p.add(POLE, *move(m, side))
    p.add("inserter", *move(b, side), drop=OPPOSITE[side])
    cells = [move(t, side, k) for t in tiles for k in (2, 3, 4)]
    p.add("assembling-machine-1", min(c[0] for c in cells), min(c[1] for c in cells), recipe=PIERCING)
    p.add("inserter", *move(a, side, 5), drop=OPPOSITE[side])
    p.add(POLE, *move(b, side, 5))
    p.add(CHEST, *move(a, side, 6), put=dict(chest))
    p.wire(move(m, side), move(b, side, 5))
    power(p, move(m, side))


def defense_5_piercing():
    """Piercing rounds for the west ammo line: an assembler beside the line just past the
    magazine assembler (along y=-18), copper and steel from a chest. The east line's station
    gave way to ammo-piercing (belt-fed, two machines 2) on 2026-12-20."""
    p = Plan("defense-5-piercing", defense_5_piercing.__doc__)
    # The west line (defense-3-west) flows west along y=-18 from x=0: a station south of it.
    piercing_station(p, [(-6, -18), (-7, -18), (-8, -18)], "south")
    return p


# The piercing plant (2026-12-20). Iron is the factory's limit (1,800 plates/min, none left on the
# bus north of y=-50), so the plant makes no magazines of its own: it takes them off the east
# ammo line where the line starts (the magazine assembler sits on the plate belt, upstream of
# every row), and gets steel and copper, which back up on their belts, by belt:
#   steel   a splitter on steel-1's steel row (y=-43, east of the bus lanes), the branch down
#           the gap between lanes 8 and 11 (x=9..10) under the coal belt and the furnace rows
#   copper  a splitter on bus lane 11 at y=-32 (east half), the same gap
# Sizing (bin/quartermaster need, 02:40): turrets used 1,770 magazines/h; at this kill mix one
# piercing magazine does the work of 2.1 yellow ones, so 860 piercing/h; 1.5 x that = 21.5/min.
# An assembling machine 2 makes 15/min (6 s for 2) -> 2 machines, 30/min at most. At 30/min
# they take 30 magazines (120 iron), 15 steel and 30 copper a minute; a second plate inserter
# into the magazine assembler (ammo-depot) pays for the magazines. Inserters move ~50/min
# (long-handed ~70): 15 magazines, 7.5 steel, 15 copper a machine; no lane or inserter binds.
PLANT_MACHINES = [(11, -12), (17, -12)]       # top-left of the two machines (3x3), under the line (y=-14)
PLANT_CHEST, PLANT_STAND = (15, -11), (15, -10)
PLANT_BAR = 8                                 # 8 stacks: 1,600 rounds, about an hour of turret use
PLANT_GROUND = (11, -13, 17, -6)              # the old east piercing station stood here (scrapped)
STEEL_TAP, STEEL_FROM = (16, -43), (17, -42)  # splitter on the steel row, the branch's first tile
COPPER_TAP, COPPER_FROM = (11, -32), (12, -33)
STEEL_ROW, COPPER_ROW = -8, -7                # the plant's input belts (east), under the machines
# Where builders appear (build.SPAWN) and stand at the depot chests by the magazine assembler.
BUILDER_GROUND = {(x, y) for x in range(3, 8) for y in range(-18, -13)} | {(7, -18), (11, -20), (5, -20)}


def ammo_piercing():
    """Piercing rounds for the turret haulers: two assembling machines 2 (30 rounds/min at
    most) under the east ammo line's first tiles, taking its magazines; steel from steel-1's
    row and copper from bus lane 11 by belt; rounds into a depot chest at (15.5,-10.5) that
    bin/quartermaster's haulers take from."""
    p = Plan("ammo-piercing", ammo_piercing.__doc__, adopt=[PLANT_GROUND])
    (x1, y1), (x2, _) = PLANT_MACHINES
    for x, y in PLANT_MACHINES:
        p.add("assembling-machine-2", x, y, recipe=PIERCING)
        p.add("inserter", x + 1, y - 1, drop="south")                       # magazines off the line
    p.add("inserter", x1, STEEL_ROW - 1, drop="north")                      # steel from y=-8
    p.add("long-handed-inserter", x1 + 1, STEEL_ROW - 1, drop="north")      # copper from y=-7
    p.add("inserter", x2 + 2, STEEL_ROW - 1, drop="north")
    p.add("long-handed-inserter", x2 + 1, STEEL_ROW - 1, drop="north")
    p.add("inserter", x1 + 3, y1 + 1, drop="east")                          # rounds into the chest
    p.add("inserter", x2 - 1, y1 + 1, drop="west")
    p.add(CHEST, *PLANT_CHEST, bar=PLANT_BAR)
    p.held.add(PLANT_STAND)
    for pole in ((x1 + 3, y1 - 1), (x2 + 3, y1 - 1), (x1 + 2, STEEL_ROW - 1), (x2 + 3, STEEL_ROW - 1)):
        p.add(POLE, *pole)
    p.add("splitter", *COPPER_TAP, dir="north", replace=True)
    p.add("splitter", *STEEL_TAP, dir="east", replace=True)
    # Copper first: its tap is east of lane 11 and its way down crosses the steel's.
    p.route(COPPER_FROM, (x1 - 2, COPPER_ROW), last="east", avoid=BUILDER_GROUND)
    p.belt([(x1 - 1, COPPER_ROW), (x2 + 1, COPPER_ROW)], last="east")
    p.route(STEEL_FROM, (x1 - 1, STEEL_ROW), last="east", avoid=BUILDER_GROUND)
    p.belt([(x1, STEEL_ROW), (x2 + 2, STEEL_ROW)], last="east")
    p.depots = {PIERCING: {"chest": [PLANT_CHEST[0] + 0.5, PLANT_CHEST[1] + 0.5],
                           "stand": [PLANT_STAND[0] + 0.5, PLANT_STAND[1] + 0.5]}}
    return p


# --- the enemy, as last seen -------------------------------------------------------------

NESTS = RUNTIME / "threat-nests.json"  # written by every `bin/threat` run
# The nests within 700 tiles as read at 1.8 h (bin/threat), used until a fresher list exists.
KNOWN_NESTS = [(108.5, -147.5, 3, 1), (-104.2, -271.8, 3, 2), (75, 239.5, 2, 1), (-249.8, -55.3, 4, 1),
               (-243.5, 91.2, 3, 6), (-82.8, -442.6, 7, 4), (-311.3, -272.5, 4, 0), (487.5, -309.6, 8, 5),
               (327.6, 456.6, 8, 6), (542, 231.3, 4, 3), (260.5, -618, 2, 5), (251, -626.8, 11, 5)]


def nests():
    """[(x, y, spawners, worms)] of the nests seen by the last `bin/threat`."""
    try:
        return [(n["x"], n["y"], n["spawners"], n["worms"]) for n in json.loads(NESTS.read_text())]
    except (OSError, ValueError, KeyError):
        return list(KNOWN_NESTS)


# --- turret groups for any site ----------------------------------------------------------

# Machines that pollute (biters go for these; pipes, belts and poles are only hit in passing).
POLLUTERS = {"electric-mining-drill", "burner-mining-drill", "stone-furnace", "steel-furnace", "electric-furnace",
             "boiler", "assembling-machine-1", "assembling-machine-2", "assembling-machine-3", "oil-refinery",
             "chemical-plant", "pumpjack", "rocket-silo", "centrifuge"}
FOOT = {"oil-refinery": 5, "rocket-silo": 9, "stone-furnace": 2, "steel-furnace": 2}
# The bus bands as they will be: rows west of the bus up to y=-300, lanes east to x=57.
BANDS = (-26, -300, 57, -137)
THREAT_R = 300    # a nest further than this from a site does not attack it this run
SLACK = 15        # ...nor one that has polluters of ours this much nearer than the site
CREEP_R = 50      # a nest this close to a site is killed (bin/assault), not held off
STANDOFF = 9      # group centre this far out from the site's edge, toward the nest
COVER = 22        # a site side with a turret this close to the group's spot is covered
POWER_REACH = 50  # farther from any pole than this, the group is turrets with 50 magazines


def turret_spots(skip=()):
    """Centres of turrets that stand (local map) or are planned in plans other than `skip`."""
    from .world import World
    out = []
    for path in sorted(PLAN_DIR.glob("*.json")):
        if path.stem in skip:
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] in ("gun-turret", "laser-turret"):
                out.append((e["x"], e["y"]))
    for x, y in World().db.execute("select x, y from entity where type in ('ammo-turret', 'electric-turret') and force = 'player'"):
        out.append((x, y))
    return out


def polluters(entities):
    """Boxes (x1, y1, x2, y2) of the polluting machines among plan entities."""
    out = []
    for e in entities:
        if e["item"] in POLLUTERS:
            r = FOOT.get(e["item"], 3) / 2
            out.append((e["x"] - r, e["y"] - r, e["x"] + r, e["y"] + r))
    return out


def merge(boxes, link=24):
    """Group boxes whose gap is under `link` tiles; one bounding box per group."""
    groups = []
    for b in boxes:
        hit = [g for g in groups if gap(g, b) < link]
        for g in hit:
            groups.remove(g)
            b = (min(b[0], g[0]), min(b[1], g[1]), max(b[2], g[2]), max(b[3], g[3]))
        groups.append(b)
    return groups


def gap(a, b):
    dx = max(0, a[0] - b[2], b[0] - a[2])
    dy = max(0, a[1] - b[3], b[1] - a[3])
    return math.hypot(dx, dy)


def nearest_point(box, pt):
    return (min(max(pt[0], box[0]), box[2]), min(max(pt[1], box[1]), box[3]))


def bearing(a, b):
    return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))


def threats(box, all_polluters, nest_list=None):
    """The nests that attack `box`: near enough, and with no polluter of ours much nearer to
    them than the box. Nearest first: [(nest, distance)]."""
    out = []
    for n in nest_list or nests():
        d = gap(box, (n[0], n[1], n[0], n[1]))
        if d > THREAT_R:
            continue
        nearest = min((gap(b, (n[0], n[1], n[0], n[1])) for b in all_polluters), default=d)
        if d <= nearest + SLACK:
            out.append((n, d))
    return sorted(out, key=lambda t: t[1])


def fits(p, x, y, w, h, margin=1):
    return all(p._can(x + i, y + j) for i in range(-margin, w + margin) for j in range(-margin, h + margin))


def find_spot(p, centre, w, h, maxr=12, margin=1):
    """Top-left of the free w x h box nearest to `centre` (its middle), or None."""
    x0, y0 = round(centre[0] - w / 2), round(centre[1] - h / 2)
    for r in range(0, maxr + 1):
        ring = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1) if max(abs(dx), abs(dy)) == r]
        ring.sort(key=lambda d: math.hypot(*d))
        for dx, dy in ring:
            if fits(p, x0 + dx, y0 + dy, w, h, margin):
                return (x0 + dx, y0 + dy)
    return None


def pinwheel(p, cx, cy, ammo=CHEST_AMMO, chest=True):
    """Four turrets around a chest at (cx, cy), an inserter from the chest into each, one pole
    for the four inserters. 7 x 7 tiles. Turrets first, with ammunition: they shoot as soon as
    they stand. Returns the pole."""
    for x, y in ((cx, cy - 3), (cx + 2, cy), (cx - 1, cy + 2), (cx - 3, cy - 1)):
        p.add("gun-turret", x, y, put={turret_ammo(): FILL})
    for x, y, d in ((cx, cy - 1, "north"), (cx + 1, cy, "east"), (cx, cy + 1, "south"), (cx - 1, cy, "west")):
        p.add("inserter", x, y, drop=d)
    p.add(POLE, cx + 1, cy - 1)
    # Last: its magazines are the dearest part, and a partial build stops at what it cannot pay.
    if chest:
        p.add(CHEST, cx, cy, put={turret_ammo(): ammo})
    return (cx + 1, cy - 1)


def block(p, x, y, fill=FAR_FILL, cols=2, rows=2):
    """Turrets side by side with `fill` magazines each and nothing else."""
    for j in range(rows):
        for i in range(cols):
            p.add("gun-turret", x + 2 * i, y + 2 * j, put={turret_ammo(): fill})


def pole_distance(p, at):
    try:
        return math.dist(nearest_pole(p, at), at)
    except ValueError:
        return 1e9


def guard_group(p, spot_centre, notes):
    """A pinwheel (or, far from power, a block of 4 turrets) on the free spot nearest to
    `spot_centre`. Returns the group's centre or None."""
    tl = find_spot(p, spot_centre, 7, 7)
    if tl is None:
        p.problems.append(f"no free 9x9 ground within 12 tiles of {spot_centre}")
        return None
    cx, cy = tl[0] + 3, tl[1] + 3
    if pole_distance(p, (cx + 1, cy - 1)) <= POWER_REACH:
        power(p, pinwheel(p, cx, cy, chest=False))
        p.add(CHEST, cx, cy, put={turret_ammo(): CHEST_AMMO})  # after the wiring: see pinwheel
    else:
        block(p, cx - 2, cy - 2)
        notes.append(f"group at ({cx},{cy}) has no pole within {POWER_REACH}: 4 turrets x {FAR_FILL} magazines")
    return (cx, cy)


def guard(name, boxes, all_polluters, known_turrets, reserve=None, taken=(), description=""):
    """A guard plan for the site `boxes`: for each direction from which nests threaten a box,
    one group STANDOFF tiles out from the box edge facing the nearest nest of that direction,
    unless a turret already stands or is planned within COVER tiles of that spot. Returns
    (plan, meta) with the nests faced."""
    p = Plan(name, description, reserve=reserve)
    for t in taken:
        p.reserved.setdefault(t, ("this run", "?"))
    facing, notes = [], []
    for box in boxes:
        centre = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        sides = []
        for n, d in threats(box, all_polluters):
            if d < CREEP_R:
                notes.append(f"nest at ({n[0]:.0f},{n[1]:.0f}) is {d:.0f} tiles from the site: kill it (bin/assault)")
                continue
            b = bearing(centre, n)
            if any(abs((b - s + 180) % 360 - 180) < 40 for s, _ in sides):
                continue
            sides.append((b, n))
        for _, n in sides[:3]:
            pt = nearest_point(box, n)
            k = math.dist(pt, n[:2]) or 1
            spot = (pt[0] + (n[0] - pt[0]) / k * STANDOFF, pt[1] + (n[1] - pt[1]) / k * STANDOFF)
            near = [t for t in known_turrets if math.dist(t, spot) < COVER]
            if near:
                notes.append(f"side toward ({n[0]:.0f},{n[1]:.0f}) covered by the turret at {near[0]}")
                continue
            at = guard_group(p, spot, notes)
            if at:
                facing.append([round(n[0], 1), round(n[1], 1)])
                known_turrets.append(at)
    p.description = (description + " " if description else "") + (
        f"Faces the nests at {', '.join(f'({x:.0f},{y:.0f})' for x, y in facing)}." if facing else "Nothing to face.") + \
        ("".join(" " + s + "." for s in notes) if notes else "")
    return p, {"kind": "guard", "facing": facing, "notes": notes}


def all_polluter_boxes(skip_prefix="defense-"):
    """Polluters of every plan and of what stands (machine table)."""
    from .world import World
    out = []
    for path in sorted(PLAN_DIR.glob("*.json")):
        if not path.stem.startswith(skip_prefix):
            out += polluters(json.loads(path.read_text(encoding="utf-8"))["entities"])
    for name, x, y in World().db.execute("select name, x, y from machine"):
        if name in POLLUTERS:
            out.append((x - 1.5, y - 1.5, x + 1.5, y + 1.5))
    return out


def inside(box, outer):
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]


def guard_sites(names):
    """Sites of the named plans: each plan's polluter groups. Polluters inside the bands box
    (the bus and its rows, up to y=-300) make one "bands" site: the box around them. {site: ([boxes], [plans])}. Plans that
    share a block (the oil stages) are deduplicated by the cover test, not merged."""
    groups = []  # (box, {plans})
    bands, band_boxes = set(), []
    for n in names:
        if n == "bands":
            bands.add("bands")
            continue
        ents = json.loads((PLAN_DIR / f"{n}.json").read_text(encoding="utf-8"))["entities"]
        for b in merge(polluters(ents)):  # pipes, belts, poles alone are no target
            if inside(b, BANDS):
                bands.add(n)
                band_boxes.append(b)
            else:
                groups.append((b, {n}))
    merged = {}
    for box, plans in groups:  # one site per plan, all its polluter groups
        n = min(plans)
        merged.setdefault(n, ([], {n}))[0].append(box)
    out = {}
    if bands:
        # The bands as far as they are planned; regenerate as they grow north.
        box = merge(band_boxes, link=1e9)[0] if band_boxes else BANDS
        box = (min(box[0], BANDS[0]), box[1], max(box[2], BANDS[2]), box[3])  # rows may widen to the box's sides
        out["bands"] = ([box], sorted(bands))
    for key, (boxes, plans) in merged.items():
        out[key] = (boxes, sorted(plans))
    return out


def guard_plans(names):
    """Generate a guard plan for each site of the named plans. Returns [(plan, meta)]."""
    sites = guard_sites(names)
    every = all_polluter_boxes()
    built = {f"defense-g-{k}" if k != "bands" else "defense-5-nw" for k in sites}
    others = {q.stem for q in PLAN_DIR.glob("*.json")} - built
    reserve = {s for s in others if not s.startswith("defense-g-")}
    known = turret_spots(skip={q.stem for q in PLAN_DIR.glob("defense-g-*.json")} | built)
    taken, out = set(), []
    for key, (boxes, plans) in sorted(sites.items()):
        name = "defense-5-nw" if key == "bands" else f"defense-g-{key}"
        what = ("The bus bands (rows and lanes west and east of the bus) as far north as they are planned" if key == "bands"
                else f"Guard for {', '.join(plans)}")
        p, meta = guard(name, boxes, every, known, reserve=reserve, taken=taken, description=what + ":")
        meta.update({"site": [n for n in plans if n != "bands"], "order": 20 if key != "bands" else 6})
        taken |= set(p.tiles)
        out.append((p, meta))
    return out


# --- defence v2: a belt-fed turret ring around an outpost -------------------------------
#
# The outline of every outpost comes from agent/perimeter.py (the factory as it stands and is
# queued, grown by 8 tiles). Clusters of 4 turrets (Line.cluster: 4 belt tiles, a turret and an
# inserter on each side of every second tile) sit on that outline every SITE_SPACING tiles,
# SITE_SPACING_HOT on the stretch that faces a nest the pollution cloud reaches. One belt
# visits them all in order around the outline. It starts at a magazine assembler that takes
# iron plates from the nearest iron depot chest (an expansion cell's own plate chests): the
# outpost arms itself from its own plates, nobody carries ammunition.

SITE = "defense-site-"
SITE_SPACING, SITE_SPACING_HOT = 26, 18   # outline tiles between two clusters
SITE_MIN_CLUSTERS = 3                    # fewer clusters than this: no belt, the ring posts hold the outpost
SOURCE_REACH = 160                       # an iron depot chest further than this from the outline is no source
SITE_TRIES = [(0, 0), (3, 0), (-3, 0), (6, 0), (-6, 0), (0, 5), (0, -5), (3, 5), (3, -5)]  # (out, along)


def iron_chests():
    """[(chest tile, [stand tiles])] of every iron plate depot: the `depots` records of plans
    (expansion cells) and config/depots.json (not the old ones)."""
    out, seen = [], set()
    recs = []
    for path in sorted(PLAN_DIR.glob("*.json")):
        try:
            recs += json.loads(path.read_text(encoding="utf-8")).get("depots") or []
        except (OSError, ValueError):
            continue
    try:
        recs += [d for d in json.loads((PLAN_DIR.parent / "config" / "depots.json").read_text()) if not d.get("old")]
    except (OSError, ValueError):
        pass
    for d in recs:
        if not isinstance(d, dict) or d.get("item") != "iron-plate" or "chest" not in d:
            continue
        c = (math.floor(d["chest"][0]), math.floor(d["chest"][1]))
        if c in seen:
            continue
        seen.add(c)
        stand = d.get("stand")
        out.append((c, [(math.floor(stand[0]), math.floor(stand[1]))] if stand else []))
    return out


class Snapshot:
    """Undo for a Plan: what was laid after the snapshot goes away again."""

    def __init__(self, p, line=None):
        self.p, self.line = p, line
        self.n, self.tiles, self.problems = len(p.entities), dict(p.tiles), len(p.problems)
        self.head = line and (line.head, line.length)

    def failed(self):
        return len(self.p.problems) > self.problems

    def undo(self):
        p = self.p
        del p.entities[self.n:]
        del p.order[self.n:]
        del p.problems[self.problems:]
        p.tiles = self.tiles
        if self.line:
            self.line.head, self.line.length = self.head


def magazine_source(p, chests, near):
    """A magazine assembler beside the iron chest nearest to `near` (a point): inserter from
    the chest, the assembler, an output inserter, and the tile where the ammo belt starts.
    Returns (start tile, heading, chest, pole) or None."""
    for c, stands in sorted(chests, key=lambda cs: math.dist(cs[0], near)):
        if math.dist(c, near) > SOURCE_REACH:
            break
        for d in sorted(STEP, key=lambda d: math.dist(move(c, d, 6), near)):
            side = LEFT[d]
            s = Snapshot(p)
            held = set(p.held)
            p.held.update(stands)
            m = move(c, d, 3)
            p.add("inserter", *move(c, d), drop=d)
            p.add("assembling-machine-1", m[0] - 1, m[1] - 1, recipe=AMMO)
            p.add("inserter", *move(c, d, 5), drop=d)
            a, b = move(move(c, d), side), move(move(c, d, 5), side)
            p.add(POLE, *a)
            p.add(POLE, *b)
            start = move(c, d, 6)
            if not s.failed() and p._can(*start):
                p.wire(a, b)
                if not s.failed():
                    power(p, a)
                if not s.failed():
                    return start, d, c, b
            s.undo()
            p.held = held
    return None


def site_spots(d, k):
    """Cluster spots on outline ring k, in order around it: [(x, y, normal, hot)]."""
    from . import perimeter as per
    ring = d["outline"]["rings"][k]
    pts = [q for q in d["points"] if q["ring"] == k]
    if not pts:
        return []
    cx, cy = ring["centre"]
    pts.sort(key=lambda q: math.atan2(q["y"] - cy, q["x"] - cx))
    chosen = []
    for q in pts:
        gap = SITE_SPACING_HOT if q["hot"] else SITE_SPACING
        if all(math.dist((q["x"], q["y"]), (c[0], c[1])) >= gap for c in chosen):
            cell = (math.floor(q["x"] / per.CELL), math.floor(q["y"] / per.CELL))
            chosen.append((q["x"], q["y"], per.normal(ring, cell), q["hot"]))
    return chosen


def axis(v):
    """The compass direction nearest to vector v."""
    return ("east" if v[0] > 0 else "west") if abs(v[0]) >= abs(v[1]) else ("south" if v[1] > 0 else "north")


def site_plan(name, d, k, sites=(), chests=None):
    """Defence v2 for outline ring k of the perimeter design d. Returns (plan, meta, notes)."""
    from . import perimeter as per
    reserve = {q.stem for q in PLAN_DIR.glob("*.json") if not q.stem.startswith(per.PREFIX)}
    p = Plan(name, "", world=d["site"].world, reserve=reserve)
    spots = site_spots(d, k)
    notes = []
    if not spots:
        p.problems.append(f"ring {k} has no outline points to hold")
        return p, {}, notes
    centre = d["outline"]["rings"][k]["centre"]
    chests = iron_chests() if chests is None else chests
    near = min(((s[0], s[1]) for s in spots), key=lambda s: min((math.dist(s, c) for c, _ in chests), default=1e9))
    src = magazine_source(p, chests, near)
    if not src:
        p.problems.append(f"no iron depot chest within {SOURCE_REACH} tiles of the outline with room for a magazine assembler")
        return p, {}, notes
    start, _, chest, src_pole = src
    line = Line(p, start)
    # Visit the spots around the ring starting with the one nearest the source.
    first = min(range(len(spots)), key=lambda i: math.dist(spots[i][:2], start))
    order = spots[first:] + spots[:first]
    # Go round the way whose second spot is nearer (the shorter first leg).
    if len(order) > 2 and math.dist(order[-1][:2], start) < math.dist(order[1][:2], start):
        order = [order[0]] + order[1:][::-1]
    placed, prev_pole, skipped, held = 0, src_pole, [], 0
    standing = d["standing"]
    for i, (x, y, n, hot) in enumerate(order):
        if sum(1 for t in standing if math.dist(t, (x, y)) <= 16) >= (3 if hot else 2):
            held += 1
            continue   # turrets that stand hold this stretch already; the belt does not detour to them
        nxt = order[i + 1] if i + 1 < len(order) else None
        tangent = (-n[1], n[0])
        heading = axis(tangent)
        if nxt and math.dist(move((x, y), heading, 8), nxt[:2]) > math.dist(move((x, y), OPPOSITE[heading], 8), nxt[:2]):
            heading = OPPOSITE[heading]
        done = False
        for out, along in SITE_TRIES:
            tx = round(x + n[0] * out + STEP[heading][0] * along)
            ty = round(y + n[1] * out + STEP[heading][1] * along)
            to = move((tx, ty), OPPOSITE[heading], 1)
            s = Snapshot(p, line)
            line.go(to, last=heading, clear=4)
            if s.failed():
                s.undo()
                continue
            _, pole = line.cluster(heading, pairs=2, walls=WALLS)
            if s.failed():
                s.undo()
                continue
            w = Snapshot(p)
            if prev_pole and math.dist(prev_pole, pole) < 60:
                p.wire(prev_pole, pole)
            if not prev_pole or w.failed() or math.dist(prev_pole, pole) >= 60:
                w.undo()
                power(p, pole)
            if w.failed():
                s.undo()
                continue
            prev_pole, done = pole, True
            placed += 1
            break
        if not done:
            skipped.append((round(x), round(y)))
    if held:
        notes.append(f"{held} stretches of the outline are held by standing turrets already")
    if skipped:
        notes.append(f"no room for a cluster near {', '.join(f'({a},{b})' for a, b in skipped)} (the ring posts cover those)")
    end = line.head
    if any(b in ("transport-belt", "underground-belt", "splitter") for b in
           (p.world.solid.get(end), p.reserved.get(end, ("", ""))[1],
            p.entities[p.tiles[end]]["item"] if end in p.tiles else "")):
        p.problems.append(f"the ammo belt would run on into the belt at {end}: magazines on another line")
    if placed < SITE_MIN_CLUSTERS:
        p.problems.append(f"only {placed} clusters fit ({held} stretches held already): not worth an ammo belt; "
                          "the ring posts hold this outpost")
    turrets = sum(1 for e in p.entities if e["item"] == "gun-turret")
    hot_nests = [n for n in d["site"].hot if math.dist((n["x"], n["y"]), centre) < 450]
    facing = [[round(n["x"], 1), round(n["y"], 1)] for n in hot_nests]
    # Build order: the turrets first (they shoot with the magazines they are placed with),
    # those nearest a polluted nest before the others; then poles, inserters, the belt and the
    # assembler. A partial build stops where the depots run dry: that is the right place.
    toward = [(n["x"], n["y"]) for n in (hot_nests or d["site"].nests)] or [centre]
    rank = {"gun-turret": 0, POLE: 2, "inserter": 3, "transport-belt": 4, "underground-belt": 4}
    for i, e in enumerate(p.entities):
        r = rank.get(e["item"], 5)
        p.order[i] = r * 10000 + (min(math.dist((e["x"], e["y"]), t) for t in toward) if r == 0 else i)
    p.line_length = line.length
    p.description = (f"Defence v2 for the outpost around ({centre[0]:.0f},{centre[1]:.0f})"
                     + (f" ({', '.join(sites)})" if sites else "") +
                     f": {placed} clusters of 4 gun turrets ({turrets}) on its outline, every {SITE_SPACING} tiles "
                     f"({SITE_SPACING_HOT} toward polluted nests), one ammo belt of {line.length} tiles from a magazine "
                     f"assembler on the iron chest at ({chest[0]},{chest[1]}). Generated by bin/defense site; regenerate, do not edit.")
    meta = {"order": 2, "kind": "site", "facing": facing, "after": [], "site": list(sites)}
    return p, meta, notes


def ring_sites(d, k):
    """The plans that make up outline ring k (most entities inside it first)."""
    from . import perimeter as per
    ring = d["outline"]["rings"][k]["cells"]
    count = {}
    for name, plan in d["site"].files.items():
        if name.startswith(per.NOT_FACTORY_PLANS):
            continue
        n = sum(1 for e in plan["entities"] if (math.floor(e["x"] / per.CELL), math.floor(e["y"] / per.CELL)) in ring)
        if n >= 20:
            count[name] = n
    return sorted(count, key=lambda n: -count[n])


def site_name(sites, d, k):
    if sites:
        return SITE + sites[0]
    cx, cy = d["outline"]["rings"][k]["centre"]
    return SITE + f"{round(cx)}-{round(cy)}".replace("-", "m")


def site_plans(d=None, only=None):
    """[(plan, meta, notes)] for every outpost ring of the perimeter design (ring 0 is the
    base) or for the rings whose sites include a plan in `only`."""
    from . import perimeter as per
    d = d or per.design()
    chests = iron_chests()
    out = []
    for k in range(1, len(d["outline"]["rings"])):
        sites = ring_sites(d, k)
        if only and not set(only) & set(sites):
            continue
        name = site_name(sites, d, k)
        out.append((name, *site_plan(name, d, k, sites, chests)))
    return out


# What each fixed plan is for (written into its file as the "defense" record):
# faces = nests whose pollution or nearness calls for it; after = plans that must stand first;
# needs = stock in the depots before it can be built.
NE, NW, N, W, SW, S = [108.5, -147.5], [-104.2, -271.8], [-82.8, -442.6], [-249.8, -55.3], [-243.5, 91.2], [75, 239.5]
META = {
    "defense-1-ne": {"order": 1, "kind": "line", "facing": [NE], "after": []},
    "defense-5-piercing": {"order": 4, "kind": "piercing", "facing": [], "after": ["defense-1-ne"],
                           "needs": {"steel-plate": 200, "copper-plate": 400}},
    "ammo-piercing": {"order": 4, "kind": "piercing", "facing": [], "after": ["defense-1-ne"]},
    "defense-5-nw": {"order": 6, "kind": "guard", "facing": [NW, N], "after": []},
    "defense-3-west": {"order": 7, "kind": "line", "facing": [W, SW], "after": ["defense-1-ne"]},
    "defense-4-south": {"order": 8, "kind": "line", "facing": [S, SW], "after": ["defense-3-west"]},
}

FIXED = {"defense-1-ne": defense_1_ne, "defense-5-piercing": defense_5_piercing, "ammo-piercing": ammo_piercing,
         "defense-3-west": defense_3_west,
         "defense-4-south": defense_4_south}
BEING_BUILT = {"defense-1-ne"}  # never regenerated by `all`


def save(p, meta):
    """Save the plan with its "defense" record (and its depot chests, if any) after the description."""
    extra = {"depots": p.depots} if getattr(p, "depots", None) else {}
    return p.save(defense=meta, **extra)   # one atomic write


def refill_job():
    """Roster commands that top up every defence chest from the depots (for a hauler's loop)."""
    chests = []
    for path in sorted(PLAN_DIR.glob("defense-*.json")):
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] == CHEST:
                chests.append((path.stem, e))
    depots = {d["item"]: d for d in json.loads((PLAN_DIR.parent / "config" / "depots.json").read_text()) if "item" in d}
    cmds = []
    wants = {}
    for _, e in chests:
        for item, n in (e.get("put") or {}).items():
            wants[item] = wants.get(item, 0) + n
    for item, n in wants.items():
        d = depots.get(item)
        if d:
            cmds.append({"type": "walk", "x": d["stand"][0], "y": d["stand"][1], "radius": 1})
            cmds.append({"type": "take", "x": d["chest"][0], "y": d["chest"][1], "item": item, "count": min(n, 400)})
        elif item == AMMO:
            iron = depots["iron-plate"]
            cmds.append({"type": "walk", "x": iron["stand"][0], "y": iron["stand"][1], "radius": 1})
            cmds.append({"type": "take", "x": iron["chest"][0], "y": iron["chest"][1], "item": "iron-plate", "count": 400})
            cmds.append({"type": "craft", "recipe": AMMO, "count": 100})
    for _, e in chests:
        cmds.append({"type": "walk", "x": e["x"], "y": e["y"] + 2, "radius": 2})
        for item, n in (e.get("put") or {}).items():
            cmds.append({"type": "feed", "x": e["x"], "y": e["y"], "radius": 2, "entity": CHEST, "item": item,
                         "give": n // 2, "max": n // 2})
    return cmds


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


def register_sizes():
    """Footprints of everything in the plan files (a refinery is 5x5, not 1x1), from the
    prototype cache that agent/oil.py keeps, so other plans' ground is reserved right."""
    from .oil import register_sizes as register
    items = set()
    for path in PLAN_DIR.glob("*.json"):
        items |= {e["item"] for e in json.loads(path.read_text(encoding="utf-8"))["entities"]}
    register(items)


def show(p, meta, quiet=False):
    if p.problems or not quiet:
        print(draw(p) if p.tiles else "(empty)")
    if p.problems:
        print(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        return None
    if not p.entities:
        print(f"{p.name}: nothing to build ({p.description})")
        return None
    path = save(p, meta)
    (fe, cu, wood, stone), held = cost(p)
    print(path, len(p.entities), "entities:", p.bill())
    print(f"  raw: {fe:.0f} iron, {cu:.0f} copper, {wood:.0f} wood" + (f", {stone:.0f} stone" if stone else "")
          + (f"; the line holds {held} magazines ({held * 4} iron) once full" if held else ""))
    print("  " + p.description)
    return path


def main():
    register_sizes()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    quiet = "-q" in args
    args = [a for a in args if a != "-q"]
    if not args:
        for name, fn in FIXED.items():
            print(f"{name:22} {fn.__doc__.split(chr(10))[0]}")
        print(f"{'defense-5-nw':22} the bus bands up to y=-300 (bin/defense guards)")
        print(f"{'defense-g-*':22} guards for other plans' sites (bin/defense guard PLAN...)")
        return
    if args[0] in ("guard", "guards"):
        if args[0] == "guards":
            names = ["bands"] + sorted(q.stem for q in PLAN_DIR.glob("*.json") if not q.stem.startswith("defense-"))
        else:
            names = [a[:-5] if a.endswith(".json") else a for a in (x.split("/")[-1] for x in args[1:])]
        made = set()
        for p, meta in guard_plans(names):
            if show(p, meta, quiet):
                made.add(p.name)
            elif not p.problems and (PLAN_DIR / f"{p.name}.json").exists():
                (PLAN_DIR / f"{p.name}.json").unlink()  # an older version that faced something
                print(f"  removed the old {p.name}.json")
        if args[0] == "guards":  # guard plans of sites that are gone or now need nothing
            for q in PLAN_DIR.glob("defense-g-*.json"):
                if q.stem not in made:
                    print(f"{q.stem}: no longer needed (left in place; delete it if it is not queued)")
        return
    if args[0] == "site":
        only = [a[:-5] if a.endswith(".json") else a for a in (x.split("/")[-1] for x in args[1:])]
        for name, p, meta, notes in site_plans(only=only or None):
            for n in notes:
                print(f"  {name}: {n}")
            if "--save" in sys.argv:
                show(p, meta, quiet)
            else:
                print(draw(p) if p.tiles and not quiet else "", end="")
                if p.problems:
                    print(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
                    continue
                (fe, cu, wood, stone), held = cost(p)
                print(f"{name}: {len(p.entities)} entities {p.bill()}\n  raw {fe:.0f} iron, {cu:.0f} copper; "
                      f"the line holds {held} magazines once full\n  {p.description}\n  (--save writes it)")
        return
    if args[0] == "refill-job":
        print(json.dumps(refill_job(), ensure_ascii=False))
        return
    if args[0] == "defense-5-nw" or args[0].startswith("defense-g-"):
        site = "bands" if args[0] == "defense-5-nw" else args[0][len("defense-g-"):]
        every = sorted(q.stem for q in PLAN_DIR.glob("*.json") if not q.stem.startswith("defense-"))
        for p, meta in guard_plans(["bands"] + every if site == "bands" else [site]):
            if p.name == args[0]:
                show(p, meta, quiet)
        return
    names = [n for n in FIXED if n not in BEING_BUILT] if args[0] == "all" else [args[0]]
    for name in names:
        if name in BEING_BUILT and "--force" not in sys.argv:
            sys.exit(f"{name} is being built; not regenerated (use --force)")
        p = FIXED[name]()
        meta = {**META.get(name, {}), **getattr(p, "meta", {})}
        show(p, meta, quiet or args[0] == "all")
