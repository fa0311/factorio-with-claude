"""Military science packs for the survival research (turret damage and fire rate, lasers).

  bin/military                 the plans, the target rate and the machines it takes
  bin/military all [-q]        generate military-coal, -labs, -cell, -ammo and -pack-2 (in that order)
  bin/military coal|labs|cell|ammo  only that plan (labs and cell keep their saved layout;
                               --fresh lays them out again)
  bin/military pack2           military-pack-2, the second block (36 packs/min), west of the first
  bin/military pack            military-pack too (by name only: a fresh layout re-lays ~90 standing
                               belt pieces of its taps, see generate())
  bin/military rates [N]       machines and raw materials for N packs a minute (default TARGET)
  bin/military check           overlaps, power (agent.oil.check) of all six plans

2026-12-20: blue-pack (whose pack belt at y=-190 took the packs) was retired, so the packs now
leave on military-labs' own belt to the labs of `factory`; military-coal takes the north-west
coal from coal-nw-export's trunk (the home-patch drills mined copper too and are gone) and has
an electric furnace at the belt's end for ore of other kinds; military-ammo adds 45 piercing
rounds a minute into chests. The site notes below are those of military-pack.

The rate is a share of research demand, not a number of machines: `bin/techplan military`
gives the packs a minute that meet every survival deadline (6.8 on 2026-12-19); TARGET is
MARGIN times that. The machine counts follow from the recipes in runtime/world.db; the block
below holds them (it says so when the target needs a second block).

Site: between the blue trunk (x = -45) and the west end of the blue rows, under blue-pack's
pack belt (y = -190, flowing west to the labs). The packs go straight onto that belt's free
north lane (blue packs ride the south lane): a long-handed inserter per pack machine reaches
over our coal belt. Nothing waits on a lane the blue packs need: when the labs take no
military packs the north lane fills and the pack machines stop.

  y -190  blue-pack's pack belt (west, to the labs)   <- packs, long-handed from the machines
  y -189  N1 coal (east), from military-coal
  y -188  inserters (coal in, packs out)
  -187..-185  R1  [grenade > PACK < wall > PACK < grenade]
  y -184  inserters (iron, piercing rounds, bricks)
  y -183  S1 iron (south lane, put on by a fast inserter) | piercing rounds (north lane)
  y -182  S2 bricks
  y -181  inserters (iron to the magazines, rounds out onto S1)
  -180..-178  R2  [magazine > PIERCING]
  y -177  inserters (steel, copper)
  y -176  steel, y -175 copper

Iron (lane 59), bricks (lane 44) come west in the free rows -188/-187 between blue-pack and
blue-circuit, steel (lane 41) and copper (lane 11) in -176/-175 between blue-circuit and
blue-engine: a splitter on each lane, the branch under the other lanes. Coal has no lane on
the bus: military-coal branches it off coal-nw-export's trunk where it crosses x = -47.
"""
import json
import math
import sqlite3
import sys

from .layout import OPPOSITE, PLANS, STEP, Plan
from .paths import ROOT

PACK, PIERCING, MAG, GRENADE, WALL = ("military-science-pack", "piercing-rounds-magazine", "firearm-magazine",
                                      "grenade", "stone-wall")
FE, CU, STEEL, BRICK, COAL = "iron-plate", "copper-plate", "steel-plate", "stone-brick", "coal"
AM2, INS, FAST, LONG, POLE = "assembling-machine-2", "inserter", "fast-inserter", "long-handed-inserter", "small-electric-pole"
AM2_SPEED = 0.75

# 6.8 packs/min meet every survival deadline (bin/techplan military, evolution forecast of
# 2026-12-19); the block is sized for MARGIN times that.
DEADLINE_RATE = 6.8
MARGIN = 2.2
TARGET = round(DEADLINE_RATE * MARGIN, 1)

# --- geometry (see the docstring)
PACK_ROW = -190              # blue-pack's pack belt (west)
N1, R1_TOP, S1, S2, R2_TOP, S3, S4 = -189, -187, -183, -182, -180, -176, -175
WEST = -44                   # first tile east of the blue trunk (x = -45)
TRUNK_X = -45
EAST_COL = -21               # iron: the end of its branch and the fast inserter onto S1
BRICK_COL = -20              # bricks: south from the corridor to S2
LANE = {FE: 59, BRICK: 44, STEEL: 41, CU: 11}
TAP_ROW = {FE: -188, BRICK: -187, STEEL: S3, CU: S4}
GRID_POLE = (-17, -191)      # a blue-pack pole that stands
# R1 west to east: grenade, pack, wall, pack, grenade (3 wide, one gap column between)
R1 = [(GRENADE, WEST), (PACK, WEST + 4), (WALL, WEST + 8), (PACK, WEST + 12), (GRENADE, WEST + 16)]
R2 = [(MAG, -30), (PIERCING, -26)]
# Piercing rounds for the gun turrets (bin/quartermaster): a second piercing machine west of the
# magazine machine, into a depot chest for the ammo haulers. Sized from the turrets' use:
# 1,068 yellow magazines an hour (bin/quartermaster status, 2026-12-19) = 668 piercing an hour
# at 8 against 5 damage a round = 11.1/min; one machine makes 15.
TURRET_YELLOW_PER_HOUR = 1068
TURRET_PIERCING = -34                      # the machine's west tile; its output west into the chest
DEPOT_CHEST, DEPOT_STAND, DEPOT_BAR = (-36, -179), (-37, -179), 2   # bar: 2 stacks = 400 magazines

# --- the coal: a tap on coal-nw-export's trunk, where it passes under our belt at x = -47
# 2026-12-20: the grenade machines stood without coal for good. The 3 drills on the home patch
# included one over copper ore ((51.5,-46.5) mined copper, not coal); the ore reached the belt's
# end, the sink's stone furnace had no fuel, and an inserter does not fill an unfuelled furnace,
# so the last tile held only copper ore and the whole belt stood behind it (both grenade
# inserters faced copper). The home patch is nearly mined out anyway. The north-west coal
# (coal-nw-export, ~870/min, backed up with 25 drills output-blocked) runs east along y = -157
# and dives under our belt at x = -47: a splitter in its trunk (spliced into coal-nw-export by
# agent/pyfeed.SPLICES["military-coal"]), even like the oil blocks' coal taps: our (north) output
# is a dead end that backs up and so takes only what the grenades use; the trunk keeps the rest,
# and when the trunk runs short we still get half.
COAL_SOURCE = "coal-nw-export"
COAL_TAP = {"plan": COAL_SOURCE, "tl": (-52, -158), "dir": "east", "priority": None, "start": (-51, -158)}
COAL_JOIN = (-47, -160)      # the branch turns north into the old belt's line here
# north out of the splitter, round power2-line-north's big pole (-50..-49, -159..-158), then
# the old belt's line north (x = -47, all plain belt from y = -160) to COAL_END
NEST_CLEAR = 64                   # no route within 2 chunks of a known nest (runtime/threat-nests.json)
COAL_END = (-47, N1)         # the coal belt's last tile (east); military-pack dives under the trunk from here
COAL_PATH = [COAL_TAP["start"], (COAL_TAP["start"][0], COAL_JOIN[1]), COAL_JOIN, COAL_END]
# What the last version (home-patch drills) laid and this one does not: scrapped by the operator
# (`bin/military coal` prints the commands). The cut tile first, so no more copper comes north.
OLD_SCRAP = [(-47.0, -159.0, -46.0, -157.0),     # the old belt below the join (cut it here first)
             (-47.0, -157.0, -46.0, -66.0),      # x = -47 south to the bend
             (-46.0, -67.0, 47.0, -66.0),        # y = -67 east to the home patch
             (34.0, -66.0, 54.0, -40.0)]         # the home patch: 3 drills, feeders, poles

DOC = {
    "military-pack": (
        "Military science packs, %(packs).0f/min at most (2 pack machines; the target is %(target)s/min = "
        "%(margin)s x the %(deadline)s/min that meet every survival deadline, bin/techplan military): "
        "[grenade > pack < wall > pack < grenade] over [magazine > piercing rounds], between the blue trunk "
        "and the blue rows (x -44..-20, y -189..-175). Packs onto the free north lane of blue-pack's pack belt "
        "(y = -190) to the labs. Iron from lane 59 (row -188), bricks from lane 44 (row -187), steel lane 41 "
        "(row -176), copper lane 11 (row -175); coal from military-coal at (-47,-189). A second piercing "
        "machine fills a depot chest at (-35.5,-178.5) for the turret ammo haulers (bin/quartermaster). agent/military.py"),
    "military-coal": (
        "Coal for military-pack's grenades (%(coal).0f/min used at full rate) from the north-west coal: a "
        "splitter in coal-nw-export's trunk at (-51.5,-157) (even; our dead-end side backs up), a belt "
        "north round power2-line-north's pole and up x=-47 to (-47,-189), where military-pack takes it under "
        "the blue trunk. At the far end an electric furnace takes any ore that is not coal. A splitter at "
        "(-48.5,-160.5) (even) sends military-pack-2's coal north into its N1 (y=-162). agent/military.py"),
}


# ---------------------------------------------------------------- rates

def recipes():
    db = sqlite3.connect(f"file:{ROOT / 'runtime' / 'world.db'}?mode=ro", uri=True)
    out = {}
    for name in (PACK, PIERCING, MAG, GRENADE, WALL):
        secs = db.execute("select seconds from recipe where name=?", (name,)).fetchone()[0]
        ings = dict(db.execute("select item, amount from ingredient where recipe=?", (name,)).fetchall())
        made = db.execute("select amount from product where recipe=? and item=?", (name, name)).fetchone()[0]
        out[name] = (secs, ings, made)
    return out


def rates(target=TARGET):
    """Machines (and what one machine makes a minute) and raw materials a minute for `target`
    packs a minute, from the recipes in the game's table."""
    rec = recipes()
    need = {PACK: target}
    raw = {}
    order = [PACK, PIERCING, MAG, GRENADE, WALL]
    for item in order:
        secs, ings, made = rec[item]
        crafts = need.get(item, 0) / made
        for ing, a in ings.items():
            if ing in rec:
                need[ing] = need.get(ing, 0) + crafts * a
            else:
                raw[ing] = raw.get(ing, 0) + crafts * a
    per = {item: rec[item][2] * 60 * AM2_SPEED / rec[item][0] for item in order}
    machines = {item: math.ceil(need[item] / per[item] - 1e-9) for item in order}
    return {"need": need, "raw": raw, "per": per, "machines": machines}


def block_rate():
    """Packs a minute the laid-out block makes at most (its slowest machine group)."""
    r = rates(1.0)
    have = {}
    for item, _ in R1 + R2:
        have[item] = have.get(item, 0) + 1
    return min(have[item] * r["per"][item] / r["need"][item] for item in have)


def turret_piercing():
    rec = recipes()
    need = TURRET_YELLOW_PER_HOUR * 5 / 8 / 60
    secs, ings, made = rec[PIERCING]
    per = made * 60 * AM2_SPEED / secs
    crafts = need / made
    mags = crafts * ings[MAG]
    return {"need": need, "per": per, "machines": math.ceil(need / per),
            "iron": mags * rec[MAG][1][FE] / rec[MAG][2], "steel": crafts * ings[STEEL], "copper": crafts * ings[CU]}


# ---------------------------------------------------------------- helpers

def machine(p, item, x, recipe):
    p.add(AM2, x, R1_TOP if item in dict(R1) else R2_TOP, recipe=recipe)


def ins(p, kind, x, y, drop):
    p.add(kind, x, y, drop=drop)


def lane_below(x, row):
    """The lane pieces at column x from `row` south that only the late plans (purple-*,
    yellow-*) lay, down to the first piece another plan lays or that stands: those plans wait
    for research we do not, so we lay the same pieces the same way (two plans, one belt)."""
    from .world import World
    world = World()
    late, other = {}, set()
    for q in sorted(PLANS.glob("*.json")):
        if q.stem.startswith("military-"):
            continue
        for e in json.loads(q.read_text(encoding="utf-8"))["entities"]:
            if e["item"] not in ("transport-belt", "underground-belt", "splitter"):
                continue
            xs = [round(e["x"] - 1), round(e["x"])] if e["item"] == "splitter" else [round(e["x"] - 0.5)]
            if x not in xs:
                continue
            y = round(e["y"] - 0.5)
            if q.stem.startswith(LATE_PLANS) and e["item"] != "splitter":
                late.setdefault(y, e)
            else:
                other.add(y)
    out, y, under = [], row, False
    while True:
        y += 1
        if y in other or (world.solid.get((x, y)) in ("transport-belt", "underground-belt", "splitter") and not under):
            return out
        e = late.get(y)
        if e is None:
            if not under:
                return out
            continue
        if e.get("dir", "north") != "north":
            return out
        out.append(e)
        if e["item"] == "underground-belt":
            under = e.get("ug") == "output"


LATE_PLANS = ("purple-", "yellow-", "late2-")


def tap(p, item, x_end):
    """A splitter on bus lane `item` (laid by another plan: the splitter stands over its belt)
    and the branch west along TAP_ROW[item] to x_end, under the other lanes. The lane up to
    the splitter is laid too where only a late plan lays it."""
    x, row = LANE[item], TAP_ROW[item]
    for e in lane_below(x, row + 1):
        p.add(e["item"], x, round(e["y"] - 0.5), dir="north", **({"ug": e["ug"]} if e.get("ug") else {}))
    p.add("splitter", x - 1, row + 1, dir="north", replace=True)
    p.route((x - 1, row), (x_end, row), last="west", straight=True)


def place_poles(p, box, grid):
    """Small poles on free tiles of `box` (x1, y1, x2, y2, inclusive) until every powered
    entity of the plan in the box is supplied, wired to each other and to `grid`."""
    from .oil import PROTOS
    x1, y1, x2, y2 = box
    need = []
    for e in p.entities:
        proto = PROTOS.entity(e["item"])
        if not proto or not proto["electric"] or proto["type"] == "electric-pole":
            continue
        if x1 <= e["x"] <= x2 + 1 and y1 <= e["y"] <= y2 + 1:
            need.append((e["x"] + proto["box"][0], e["y"] + proto["box"][1], e["x"] + proto["box"][2], e["y"] + proto["box"][3]))
    spots = [(x, y) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1) if p._can(x, y)]
    covers = lambda s, b: b[0] < s[0] + 3 and b[2] > s[0] - 2 and b[1] < s[1] + 3 and b[3] > s[1] - 2
    placed = []
    while need:
        best = max(spots, key=lambda s: (sum(covers(s, b) for b in need), -abs(s[1] - (y1 + y2) / 2), s[0]), default=None)
        if best is None or not any(covers(best, b) for b in need):
            p.problems.append(f"no pole spot for the entity at {need[0][:2]}")
            break
        p.add(POLE, *best)
        placed.append(best)
        spots.remove(best)
        need = [b for b in need if not covers(best, b)]
    # one tree of wires: each pole to the nearest one already joined, the first to the grid
    joined = [grid]
    for s in sorted(placed, key=lambda s: math.dist(s, grid)):
        near = min(joined, key=lambda t: math.dist(s, t))
        if math.dist(s, near) > 7.5:
            p.wire(near, s)
        joined.append(s)
    return placed


def nearest_pole(p, x, y):
    cands = [t for t, item in p.world.solid.items() if item == POLE and abs(t[0] - x) + abs(t[1] - y) < 60]
    return min(cands, key=lambda t: abs(t[0] - x) + abs(t[1] - y)) if cands else None


# ---------------------------------------------------------------- the plans

def pack_plan():
    r = rates()
    built = block_rate()
    if built + 1e-6 < TARGET:
        raise SystemExit(f"military-pack: the block makes {built:.1f} packs/min, the target is {TARGET}: "
                         "lay a second block (R1/R2 again further south)")
    p = Plan("military-pack", DOC["military-pack"] % {"packs": built, "target": TARGET, "margin": MARGIN,
                                                      "deadline": DEADLINE_RATE})
    # --- R1: grenade > pack < wall > pack < grenade
    for item, x in R1:
        machine(p, item, x, item)
    for item, x in R1:
        if item == GRENADE:
            ins(p, FAST, x + 1, N1 + 1, "south")              # coal from N1 (56/min a machine)
            ins(p, INS, x + 1, S1 - 1, "north")               # iron from S1 (28/min)
            ins(p, INS, x + 3 if x == WEST else x - 1, R1_TOP + 1, "east" if x == WEST else "west")
        elif item == PACK:
            ins(p, LONG, x + 1, N1 + 1, "north")              # packs onto the pack belt's north lane
            ins(p, INS, x + 1, S1 - 1, "north")               # piercing rounds from S1
        else:  # wall: bricks from S2 (90/min at full rate: two long-handed), walls to both packs
            ins(p, LONG, x, S1 - 1, "north")
            ins(p, LONG, x + 2, S1 - 1, "north")
            ins(p, INS, x - 1, R1_TOP + 1, "west")
            ins(p, INS, x + 3, R1_TOP + 1, "east")
    # --- R2: magazine > piercing rounds
    (_, mx), (_, px) = R2
    machine(p, MAG, mx, MAG)
    machine(p, PIERCING, px, PIERCING)
    ins(p, LONG, mx + 1, S2 + 1, "south")                     # iron from S1 (over S2): two long-handed,
    ins(p, LONG, mx + 2, S2 + 1, "south")                     # 80 iron/min for both piercing machines
    ins(p, INS, mx + 3, R2_TOP + 1, "east")                   # magazines into the piercing machine
    ins(p, LONG, px + 2, S2 + 1, "north")                     # rounds onto S1's north lane
    ins(p, INS, px + 1, S3 - 1, "north")                      # steel from S3
    ins(p, LONG, px, S3 - 1, "north")                         # copper from S4
    # turret piercing: [PIERCING < magazine], into the depot chest on its west side
    tx = TURRET_PIERCING
    machine(p, PIERCING, tx, PIERCING)
    ins(p, INS, mx - 1, R2_TOP + 1, "west")
    ins(p, INS, tx + 1, S3 - 1, "north")                      # steel
    ins(p, LONG, tx, S3 - 1, "north")                         # copper
    ins(p, INS, tx - 1, R2_TOP + 1, "west")
    p.add("iron-chest", *DEPOT_CHEST, bar=DEPOT_BAR)
    p.held.add(DEPOT_STAND)
    # --- N1: coal from military-coal, under the blue trunk, east to the last grenade machine
    p.add("underground-belt", TRUNK_X - 1, N1, dir="east", ug="input")
    p.add("underground-belt", TRUNK_X + 1, N1, dir="east", ug="output")
    p.belt([(TRUNK_X + 2, N1), (R1[-1][1] + 1, N1)])
    # --- iron: lane 59, row -188, south at x = -21 to a fast inserter onto S1 (south lane)
    tap(p, FE, EAST_COL + 1)
    p.belt([(EAST_COL, TAP_ROW[FE]), (EAST_COL, S1 - 2), (EAST_COL - 1, S1 - 2)])
    ins(p, FAST, EAST_COL, S1 - 1, "south")                   # two fast inserters: 136 iron/min at full rate
    ins(p, FAST, EAST_COL - 1, S1 - 1, "south")
    p.belt([(EAST_COL, S1), (WEST + 1, S1)])
    # --- bricks: lane 44, row -187, south at x = -20 to S2, west to the wall machine
    tap(p, BRICK, BRICK_COL + 1)
    p.belt([(BRICK_COL, TAP_ROW[BRICK]), (BRICK_COL, S2), (R1[2][1], S2)])
    # --- steel and copper: lanes 41 and 11, rows -176 / -175, west to the piercing machine
    tap(p, STEEL, TURRET_PIERCING + 1)
    tap(p, CU, TURRET_PIERCING)
    # --- poles
    place_poles(p, (WEST, N1 + 1, EAST_COL, S3 - 1), GRID_POLE)
    p.depots = {PIERCING: {"chest": [DEPOT_CHEST[0] + 0.5, DEPOT_CHEST[1] + 0.5],
                           "stand": [DEPOT_STAND[0] + 0.5, DEPOT_STAND[1] + 0.5]}}
    return p, r, built


def nest_tiles():
    """Known nests (runtime/threat-nests.json, written by bin/threat): no route of ours comes
    within NEST_CLEAR tiles of one. Builders walk the whole route; on 2026-12-20 two died to
    medium biters on a belt that passed 30 tiles from (-412,-198)."""
    path = ROOT / "runtime" / "threat-nests.json"
    return [(n["x"], n["y"]) for n in json.loads(path.read_text(encoding="utf-8"))] if path.exists() else []


def near_nest(t, nests):
    return any(math.dist(t, n) < NEST_CLEAR for n in nests)


def nest_avoid(a, b, nests):
    """Tiles of the route search box (agent/layout.Plan.route: the ends' box + 40) near a nest."""
    lo = (min(a[0], b[0]) - 40, min(a[1], b[1]) - 40)
    hi = (max(a[0], b[0]) + 40, max(a[1], b[1]) + 40)
    out = set()
    for nx, ny in nests:
        for x in range(max(lo[0], math.floor(nx - NEST_CLEAR)), min(hi[0], math.ceil(nx + NEST_CLEAR)) + 1):
            for y in range(max(lo[1], math.floor(ny - NEST_CLEAR)), min(hi[1], math.ceil(ny + NEST_CLEAR)) + 1):
                if math.dist((x, y), (nx, ny)) < NEST_CLEAR:
                    out.add((x, y))
    return out


def safe_route(p, a, b, nests, **kw):
    if near_nest(a, nests) or near_nest(b, nests):
        p.problems.append(f"route {a} -> {b}: an end is within {NEST_CLEAR} tiles of a nest")
        return
    p.route(a, b, avoid=nest_avoid(a, b, nests), **kw)


def tap_in_source():
    """True when coal-nw-export's plan holds the tap splitter (agent/pyfeed.SPLICES puts it in:
    `bin/expand splice coal-nw-export -52 -158 east`). Without it the branch stays empty."""
    from .expand import splitter_tiles
    from .layout import base
    tl, d = COAL_TAP["tl"], COAL_TAP["dir"]
    w = 2 if d in ("north", "south") else 1
    centre = (tl[0] + w / 2, tl[1] + (3 - w) / 2)
    ents = json.loads((PLANS / f"{COAL_SOURCE}.json").read_text(encoding="utf-8"))["entities"]
    left = splitter_tiles(tl, d)[0]                  # the free output is the left (north) one
    assert COAL_TAP["start"] == (left[0] + STEP[d][0], left[1] + STEP[d][1])
    return any(base(e["item"]) == "splitter" and (e["x"], e["y"]) == centre and e.get("dir") == d for e in ents)


def coal_plan(coal_need):
    """The branch from the tap splitter in coal-nw-export's trunk to COAL_END (COAL_PATH), and
    the sink at the far end. No drills: the coal is the north-west field's."""
    p = Plan("military-coal", "")
    nests = nest_tiles()
    for a, b in zip(COAL_PATH, COAL_PATH[1:]):
        for t in (a, b):
            if near_nest(t, nests):
                p.problems.append(f"coal branch: {t} is within {NEST_CLEAR} tiles of a nest")
    p.belt(COAL_PATH, last="east")
    from .expand import splice
    p.entities, probs = splice(p.entities, B_COAL_SPLIT, "east", tiles=p.tiles)   # military-pack-2's coal
    p.problems += probs
    sink(p)
    if not tap_in_source():
        print(f"military-coal: the tap splitter is not in {COAL_SOURCE} yet: "
              f"bin/expand splice {COAL_SOURCE} {COAL_TAP['tl'][0]} {COAL_TAP['tl'][1]} {COAL_TAP['dir']}"
              + (f" {COAL_TAP['priority']}" if COAL_TAP["priority"] else ""), file=sys.stderr)
    p.description = DOC["military-coal"] % {"coal": coal_need}
    return p


def old_scrap_commands():
    return [f"bin/build scrap {x1:g} {y1:g} {x2:g} {y2:g}" for x1, y1, x2, y2 in OLD_SCRAP]


# --- the sink at the coal belt's end (east of the last grenade machine's coal inserter)
# Ore of another kind on the coal belt piles up at its end in front of the last grenade
# inserter and stops the whole belt (2026-12-20). An inserter at the end feeds an electric
# furnace: it needs no fuel and takes only what it can smelt (copper or iron ore, stone),
# never coal; the plates go into a chest. The first sink was a stone furnace: it took coal only
# for its fuel, and once its fuel ran out with ore on the last tile no inserter filled it.
SINK_FROM = (-27, N1)                 # the coal belt's last tile (military-pack's N1)
SINK_INS, SINK_FURNACE, SINK_OUT, SINK_CHEST = (-26, N1), (-25, N1), (-22, N1), (-21, N1)


OLD_SINK = ("stone-furnace", "iron-chest", "inserter")   # the first sink's pieces (2x2 furnace at -25,-189)


def sink(p):
    def over_old(x, y, w, h):
        """{"replace": True} where the first sink still stands (the worker takes it down first)."""
        cells = [(x + i, y + j) for i in range(w) for j in range(h)]
        stand = {p.world.solid.get(c) for c in cells} - {None}
        return {"replace": True} if stand and stand <= set(OLD_SINK) and not any(c in p.reserved for c in cells) else {}
    p.add(INS, *SINK_INS, drop="east")
    p.add("electric-furnace", *SINK_FURNACE, **over_old(*SINK_FURNACE, 3, 3))   # 3x3: x -25..-23, y -189..-187
    p.add(INS, *SINK_OUT, drop="east", **over_old(*SINK_OUT, 1, 1))
    p.add("iron-chest", *SINK_CHEST)
    place_poles(p, (SINK_INS[0], N1, SINK_CHEST[0], N1 + 2), nearest_pole(p, *SINK_OUT))


# ---------------------------------------------------------------- military-labs
# blue-pack was retired (2026-12-20), and with it the pack belt at y=-190 that military-pack's
# two long-handed inserters drop onto: they held a pack each over bare ground and the block
# stopped after 16 packs. This plan lays the pack's own belt: east along y=-190, then south to
# the 32 labs of `factory` (rows at y=-132 and y=-120, fed by two west-flowing belts each). Of
# their four lanes only the north belt's lane 2 (logistic) and the south belt's lane 2
# (automation) carry packs; the north belt's south lane is free. An inserter at the head of
# each row (x=6, just past the bus) drops military packs onto that lane (an inserter drops on
# the far lane), and every lab's long-handed inserter takes them with the logistic packs. The
# south belt's free lane stays for chemical packs. The two survival techs that need only red,
# green and military (physical-projectile-damage-3/4, weapon-shooting-speed-3/4: 1,400 of the
# 2,550 packs) run on these labs.
LAB_ROWS = [(-137, (6, -139), (6, -138)), (-125, (4, -127), (4, -126))]   # belt A row, belt end, inserter
PACK_DROPS = [x + 1 for item, x in R1 if item == PACK]   # where military-pack's long-handed drop (y = -190)
PACK_TURN = -18              # the pack belt leaves row -190 here, east of the block's taps


DIRS16 = {0: "north", 4: "east", 8: "south", 12: "west"}


def belt_mouths(p, box):
    """Free tiles a belt of another plan or a standing belt points into, in box (x1, y1, x2,
    y2): a belt of ours there would take what that belt carries (2026-12-20: blue-engine's
    rows end pointing west at x=-16; the first pack route ran down x=-17 and got their pipes,
    gears and steel)."""
    x1, y1, x2, y2 = box
    ends = {}
    for name, x, y, d in p.world.db.execute(
            "select name, x, y, dir from entity where type = 'transport-belt' and x between ? and ? and y between ? and ?",
            (x1, x2 + 1, y1, y2 + 1)):
        ends[(math.floor(x), math.floor(y))] = DIRS16.get(d)
    for t, (d, ug) in p.reserved_dir.items():
        if x1 <= t[0] <= x2 and y1 <= t[1] <= y2 and not ug and p.reserved[t][1] == "transport-belt":
            ends.setdefault(t, d)
    out = set()
    for (x, y), d in ends.items():
        if d is None:
            continue
        dx, dy = STEP[d]
        front = (x + dx, y + dy)
        if front not in ends and p._can(*front):
            out.add(front)
    return out


def keep_saved(p):
    """Lay the plan's last saved version again, piece for piece, when every piece still fits
    (standing, or free and on no other plan's ground). True if it did; else p is left with
    partial entities and the caller lays the plan out afresh on a new Plan.
    The route search is not stable against a changed world: on 2026-12-20 a fresh layout of
    military-labs moved 54 of its standing belt pieces to a parallel line for nothing."""
    path = PLANS / f"{p.name}.json"
    if not path.exists():
        return False
    from .layout import BELTS, base
    before = len(p.problems)
    for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
        w, h = p.size(e["item"], e.get("dir", "north"))
        if base(e["item"]) in BELTS:
            # a belt piece of ours stands where the plan now has another belt kind (the splitter
            # before the builder swaps it in): the builder replaces it, it is not in the way
            p.ignore.update(c for c in p.footprint(e) if base(p.world.solid.get(c)) in BELTS)
        extra = {k: v for k, v in e.items() if k not in ("item", "x", "y")}
        p.add(e["item"], round(e["x"] - w / 2), round(e["y"] - h / 2), **extra)
    if len(p.problems) > before:
        return False
    return True


def labs_layout(p):
    west = min(PACK_DROPS)
    p.belt([(west, PACK_ROW), (PACK_TURN - 1, PACK_ROW)], last="east")
    (row1, end1, ins1), (row2, end2, ins2) = LAB_ROWS
    mouths = belt_mouths(p, (PACK_TURN - 41, PACK_ROW - 41, end2[0] + 41, end2[1] + 41))
    # to the first row's head: an underground under the inserter and the row's two belts
    p.route((PACK_TURN, PACK_ROW), (end1[0], end1[1] - 1), last="south", avoid=mouths)
    p.add("underground-belt", *end1, dir="south", ug="input")
    exit1 = (end1[0], end1[1] + 5)
    p.add("underground-belt", *exit1, dir="south", ug="output")
    p.add(INS, *ins1, drop="south")                    # picks off the underground's entrance
    p.route((exit1[0], exit1[1] + 1), end2, last="south", avoid=mouths)
    p.add(INS, *ins2, drop="south")
    place_poles(p, (ins2[0] - 2, ins2[1] - 2, ins2[0] + 2, ins2[1]), nearest_pole(p, *ins2))
    place_poles(p, (ins1[0] - 2, ins1[1] - 1, ins1[0] + 2, ins1[1] + 1), nearest_pole(p, *ins1))


def labs_plan(fresh=False):
    """The pack belt to factory's labs, laid as saved unless `fresh` (or it no longer fits),
    with the splitter that sends half (all, once factory's labs are full) to the science cell
    (military-cell)."""
    from .expand import splice
    p = Plan("military-labs", "")
    if fresh or not keep_saved(p):
        p = Plan("military-labs", "")
        labs_layout(p)
    other = SPLIT_OUT[0], SPLIT_OUT[1] - 1
    if other not in p.tiles and not p._can(*other):
        p.problems.append(f"the cell splitter's west tile {other} is taken")
    else:
        p.entities, probs = splice(p.entities, SPLIT_TL, "south", tiles=p.tiles)
        p.problems += probs
    p.description = (
        "Military packs from military-pack to the 32 labs of factory: a belt from the pack machines' "
        "long-handed inserters (y=-190) east and south to the head of both lab rows, an inserter each onto "
        "the free south lane of the rows' north belt (y=-137 and -125). A splitter at (6,-132.5) between "
        "the rows sends the other half (all of it once factory's labs are full) out of its west side to military-cell, "
        "the science cell's labs. Up to 32 packs/min used here "
        "(32 labs, 60 s units); military-pack makes at most %.0f/min onto it; military-pack-2's %.0f/min side-load "
        "onto its west lane at (-18,-161). agent/military.py" % (block_rate(), b_rate()))
    return p


# ---------------------------------------------------------------- military-cell
# 2026-12-20: no lab held all four of red, green, blue and military packs: factory's 32 labs
# get red, green, military; the science cell v2-cell-1a's 70 labs red, green, blue (and later
# purple|yellow on S2). military-3, laser damage and fire rate, physical damage 5+, weapon speed
# 5+ need all four and could never be researched. The cell's labs are where every pack ends
# up (the roadmap wants purple, yellow and military together), so the military packs go there.
# The cell's lab rows take red on the north lane of N1 and green on the north lane of N2 (bus
# lanes x=137 and x=146 carry their pack on the east lane only; read from the game). The free
# west lane of the green bus lane takes the military packs: an inserter east of the lane at
# CELL_INJECT drops onto its far (west) lane, south of the first lab-row tap (splitter
# (146,106.5)), so the three taps split military with green and every lab row's N2 belt carries
# green | military; each lab's long-handed inserter takes both. Packs the labs do not use fill
# that lane and stop at the inserter; green keeps its own lane.
# The belt branches off military-labs between factory's two lab rows (SPLIT_TL, the splitter's
# west output) and runs ~350 tiles round the factory to the cell's east side.
CELL_PLAN = "v2-cell-1a"
CELL_GREEN_X = 146            # the cell's logistic-pack bus lane (north), green on its east lane
CELL_INJECT = (147, 108)      # inserter tile (drops west onto the lane); the belt ends east of it
CELL_TAP_Y = 106              # the first lab-row tap (splitter) on the green lane: inject south of it
SPLIT_TL = (5, -133)          # military-labs' splitter (facing south) on its belt at x=6
SPLIT_OUT = (5, -132)         # its west output: the branch's first tile


def cell_lane_ok():
    """Problems if the cell's green lane is not where CELL_INJECT expects it."""
    path = PLANS / f"{CELL_PLAN}.json"
    if not path.exists():
        return [f"{CELL_PLAN} has no plan"]
    at = {(math.floor(e["x"]), math.floor(e["y"])): e for e in json.loads(path.read_text(encoding="utf-8"))["entities"]
          if e["item"] == "transport-belt"}
    x, y = CELL_INJECT
    lane = at.get((CELL_GREEN_X, y))
    if x != CELL_GREEN_X + 1 or not lane or lane.get("dir") != "north" or y <= CELL_TAP_Y:
        return [f"{CELL_PLAN}: no north belt of the green lane at ({CELL_GREEN_X},{y}) south of its first lab tap"]
    return []


def pole_covers(p, x, y):
    """A small pole (standing or in any plan) whose 5x5 supply area covers tile (x, y)."""
    for dx in range(-2, 3):
        for dy in range(-2, 3):
            t = (x + dx, y + dy)
            if p.world.solid.get(t) == POLE or p.reserved.get(t, ("", ""))[1] == POLE or (
                    t in p.tiles and p.entities[p.tiles[t]]["item"] == POLE):
                return True
    return False


def cell_plan(fresh=False):
    p = Plan("military-cell", "")
    p.problems += cell_lane_ok()
    end = (CELL_INJECT[0] + 1, CELL_INJECT[1])
    if fresh or not keep_saved(p):
        p = Plan("military-cell", "")
        p.problems += cell_lane_ok()
        nests = nest_tiles()
        a, b = SPLIT_OUT, end
        box = (min(a[0], b[0]) - 41, min(a[1], b[1]) - 41, max(a[0], b[0]) + 41, max(a[1], b[1]) + 41)
        if near_nest(a, nests) or near_nest(b, nests):
            p.problems.append(f"route {a} -> {b}: an end is within {NEST_CLEAR} tiles of a nest")
        else:
            p.route(a, b, last="west", avoid=nest_avoid(a, b, nests) | belt_mouths(p, box))
        p.add(INS, *CELL_INJECT, drop="west")           # picks off the belt's end, drops on the far lane
    if not pole_covers(p, *CELL_INJECT):
        place_poles(p, (CELL_INJECT[0] - 2, CELL_INJECT[1] - 2, CELL_INJECT[0] + 2, CELL_INJECT[1] + 2),
                    nearest_pole(p, *CELL_INJECT))
    n = sum(1 for e in p.entities if e["item"] in ("transport-belt", "underground-belt"))
    p.description = (
        f"Military packs to the science cell {CELL_PLAN}'s 70 labs, so one group of labs holds every pack "
        f"(red, green, blue, military; purple|yellow later): from military-labs' splitter ({SPLIT_TL[0] + 1},"
        f"{SPLIT_TL[1] + 0.5}) a belt of {n} pieces round the factory to ({end[0]},{end[1]}), an inserter at "
        f"{CELL_INJECT} onto the free west lane of the cell's green bus lane (x={CELL_GREEN_X}) south of its "
        "lab taps. agent/military.py (bin/military cell)")
    return p


# ---------------------------------------------------------------- military-ammo
# Piercing rounds for the turrets and assaults, sized to 60/min with ammo-piercing (30/min)
# and military-pack's turret machine (15/min): 3 more machines 2 = 45/min, with two magazine
# machines (45/min each, they feed 2 and 1). A row under military-pack's steel (y=-176) and
# copper (y=-175) belts, which run on west to the trunk; iron from bus lane 59 by a branch of
# its own (lane 59 ends at military-pack and is backed up there).
#   y -176 steel, -175 copper    (military-pack's taps, lengthened west to x=-44)
#   y -174 inserters: long-handed for steel, inserter for copper, one pair a piercing machine
#   y -173..-171  [PIERCING < MAG > PIERCING][PIERCING < MAG]
#   y -170 inserters: fast for iron into the magazine machines, long-handed out to the chests
#   y -169 iron (west), from lane 59
#   y -168 chests (iron, bar AMMO_BAR), stand on y -167
AMMO_ROW = -173
AMMO_PIERCING = [-44, -36, -33]
AMMO_MAG = [(-40, (-44, -36)), (-29, (-33,))]      # magazine machine, the piercing machines it feeds
AMMO_IRON = -169
AMMO_EAST = -25                    # the iron branch arrives here (a gun turret stands at -24..-23)
IRON_TAP_ROW = -171                # the splitter on lane 59 stands on the row below
AMMO_BAR = 16                      # stacks of 100 per chest: 1,600 rounds, ~1 h of one machine


def ammo_rates():
    rec = recipes()
    per_p = rec[PIERCING][2] * 60 * AM2_SPEED / rec[PIERCING][0]
    n = len(AMMO_PIERCING)
    mags = n * per_p * rec[PIERCING][1][MAG] / rec[PIERCING][2]
    return {"piercing": n * per_p, "iron": mags * rec[MAG][1][FE] / rec[MAG][2],
            "steel": n * per_p * rec[PIERCING][1][STEEL] / rec[PIERCING][2],
            "copper": n * per_p * rec[PIERCING][1][CU] / rec[PIERCING][2]}


def ammo_plan():
    p = Plan("military-ammo", "")
    top, ins_up, ins_down = AMMO_ROW, AMMO_ROW - 1, AMMO_ROW + 3
    depots = []
    for x in AMMO_PIERCING:
        p.add(AM2, x, top, recipe=PIERCING)
        p.add(LONG, x, ins_up, drop="south")            # steel from y=-176 (over the copper)
        p.add(INS, x + 1, ins_up, drop="south")         # copper from y=-175
        p.add(LONG, x + 1, ins_down, drop="south")      # rounds over the iron belt into the chest
        chest, stand = (x + 1, AMMO_IRON + 1), (x + 1, AMMO_IRON + 2)
        p.add("iron-chest", *chest, bar=AMMO_BAR)
        p.held.add(stand)
        depots.append({"item": PIERCING, "chest": [chest[0] + 0.5, chest[1] + 0.5],
                       "stand": [stand[0] + 0.5, stand[1] + 0.5]})
    for mx, fed in AMMO_MAG:
        p.add(AM2, mx, top, recipe=MAG)
        p.add(FAST, mx + 1, ins_down, drop="north")     # iron from y=-169
        for px in fed:
            if px < mx:
                p.add(INS, mx - 1, top + 1, drop="west")
            else:
                p.add(INS, mx + 3, top + 1, drop="east")
    # steel and copper: military-pack's branches run on west to the block's west end
    p.belt([(TURRET_PIERCING, S3), (WEST, S3)], last="west")
    p.belt([(TURRET_PIERCING - 1, S4), (WEST, S4)], last="west")
    # iron: a splitter on lane 59, the branch west under the bus to the row
    x59 = LANE[FE]
    p.add("splitter", x59 - 1, IRON_TAP_ROW + 1, dir="north", replace=True)
    a, b = (x59 - 1, IRON_TAP_ROW), (AMMO_EAST, AMMO_IRON)
    mouths = belt_mouths(p, (min(a[0], b[0]) - 40, min(a[1], b[1]) - 40, max(a[0], b[0]) + 40, max(a[1], b[1]) + 40))
    p.route(a, b, last="west", avoid=mouths - {a, b})
    last_mag = min(mx for mx, _ in AMMO_MAG) + 1
    p.belt([(AMMO_EAST - 1, AMMO_IRON), (last_mag, AMMO_IRON)], last="west")
    place_poles(p, (WEST, ins_up, AMMO_EAST, ins_down), nearest_pole(p, -30, S3 - 2))
    r = ammo_rates()
    p.description = (
        "Piercing rounds for the turrets, assaults and robots: %d assembling machines 2 (%.0f/min at most) fed by "
        "%d magazine machines, under military-pack's steel and copper belts (x -44..-25, y -174..-168), iron by a "
        "branch of bus lane 59 (%.0f iron, %.0f steel, %.0f copper a minute at full rate). One iron chest per "
        "machine (bar %d = %d rounds) on y=-168, the depots for bin/assault, bin/quartermaster and the "
        "robots. agent/military.py" % (len(AMMO_PIERCING), r["piercing"], len(AMMO_MAG), r["iron"], r["steel"],
                                       r["copper"], AMMO_BAR, AMMO_BAR * 100))
    p.depots = depots
    return p


# ---------------------------------------------------------------- military-pack-2
# 2026-12-20: military-pack makes at most 18 packs a minute (2 pack machines); the survival techs
# (military-3, laser damage and speed, physical damage 5+, weapon speed 5+: 100-500 units each)
# took hours. A second block, two of military-pack's units side by side, in the free ground west
# of it (between the coal belt x=-47 and coal-nw-export's trunk x=-95, south of robots-ring-04's
# poles and power2-line-north's pole at (-72,-178)). It is military-pack turned upside down, so
# that every input arrives on its own row and the coal and the packs leave at the south:
#   y -182  bricks: military-pack's S2 (dead end at x=-36) on west, under the coal belt, south at B_BRICK_X
#   y -176  S4 steel  \  military-pack's steel and copper taps, which military-ammo lengthened to
#   y -175  S3 copper /  x=-44, on west under the coal belt to the piercing machines
#   y -174  inserters (copper, steel into the piercing machines)
#   -173..-171  R2  [PIERCING < MAG > PIERCING]   (at the east end: S1 flows west, so every pack
#                                                  machine is downstream of a piercing machine)
#   y -170  inserters (iron to the magazines, rounds out onto S1's south lane)
#   y -169  S2 bricks (west); east of its head military-ammo's iron (lengthened west) turns south
#   y -168  S1 iron (north lane: side-loaded from the north at its head) | piercing (south lane)
#   y -167  inserters (iron, rounds, bricks into R1)
#   -166..-164  R1  [G > P < W > P < G][G > P < W > P < G]
#   y -163  inserters (coal in, packs out long-handed over N1)
#   y -162  N1 coal (west), from a splitter in military-coal's belt at (-49,-160.5); sink at its west end
#   y -161  pack belt (east), under the coal belt, side-loads onto military-labs' belt at (-18,-161)
# One unit makes 18 packs a minute; the grenades (5.6 a machine) bind next.
B_UNITS = 2
B_X0 = -89                     # the first grenade machine's west tile
B_PB, B_N1, B_R1, B_S1, B_S2, B_R2, B_S3, B_S4 = -161, -162, -166, -168, -169, -173, -175, -176
B_BRICK_ROW = S2               # military-pack's brick belt (y=-182), dead end at x = R1[2][1]
B_UNIT = [GRENADE, PACK, WALL, PACK, GRENADE]
B_COAL_SPLIT = (-49, -161)     # splitter (facing east) on military-coal's y=-160 leg: north output feeds N1
B_PB_END = (-19, -161)         # the pack belt's last tile, east into military-labs' south-going belt (x=-18)
B_UNDER_COAL = (-46, -48)      # every west-going input dives under the coal belt (x=-47) here
AMMO_IRON_END = (-39, AMMO_IRON)   # military-ammo's iron belt ends here (facing west)
B_JUNK = 2                     # steel and copper run on past the last pickup: a stray plate (an iron
                               # plate rode the steel belt, 2026-12-20) stops on a tile nobody picks from


def b_r1():
    return [(item, B_X0 + 20 * u + 4 * i) for u in range(B_UNITS) for i, item in enumerate(B_UNIT)]


def b_r2():
    """[PIERCING < MAG > PIERCING] under the east end of R1: the east piercing machine drops
    east of the last pack machine's piercing inserter, so the rounds reach every pack machine."""
    last_pack = max(x for item, x in b_r1() if item == PACK)
    px2 = last_pack + 2                       # drops at px2 + 2, east (upstream) of last_pack + 1
    return [(PIERCING, px2 - 8), (MAG, px2 - 4), (PIERCING, px2)]


def b_cols():
    """East-end columns: the bricks come down at brick_x into S2's head, the iron at iron_x into
    S1 (whose head is one tile further east, so the iron side-loads onto S1's north lane)."""
    east = max(max(x for _, x in b_r1()), max(x for _, x in b_r2())) + 2
    return {"brick_x": east + 1, "iron_x": east + 2, "s1_head": east + 3}


def b_rate():
    r = rates(1.0)
    have = {}
    for item, _ in b_r1() + b_r2():
        have[item] = have.get(item, 0) + 1
    return min(have[item] * r["per"][item] / r["need"][item] for item in have)


def pack2_plan():
    p = Plan("military-pack-2", "")
    r1, r2, cols = b_r1(), b_r2(), b_cols()
    mid1, mid2 = B_R1 + 1, B_R2 + 1
    for item, x in r1:
        p.add(AM2, x, B_R1, recipe=item)
    for item, x in r2:
        p.add(AM2, x, B_R2, recipe=item)
    units = [r1[i:i + len(B_UNIT)] for i in range(0, len(r1), len(B_UNIT))]
    for unit in units:
        for k, (item, x) in enumerate(unit):
            if item == GRENADE:
                ins(p, FAST, x + 1, B_N1 - 1, "north")          # coal from N1
                ins(p, INS, x + 1, B_S1 + 1, "south")           # iron from S1
                ins(p, INS, x + 3 if k == 0 else x - 1, mid1, "east" if k == 0 else "west")
            elif item == PACK:
                ins(p, LONG, x + 1, B_N1 - 1, "south")          # packs over N1 onto the pack belt
                ins(p, INS, x + 1, B_S1 + 1, "south")           # piercing rounds from S1
            else:
                ins(p, LONG, x, B_S1 + 1, "south")              # bricks from S2 (over S1)
                ins(p, LONG, x + 2, B_S1 + 1, "south")
                ins(p, INS, x - 1, mid1, "west")
                ins(p, INS, x + 3, mid1, "east")
    (_, pa), (_, mx), (_, pb) = r2
    ins(p, LONG, mx + 1, B_S2 - 1, "north")                     # iron from S1 (over S2)
    ins(p, LONG, mx + 2, B_S2 - 1, "north")
    ins(p, INS, mx - 1, mid2, "west")                           # magazines into both piercing machines
    ins(p, INS, mx + 3, mid2, "east")
    for px in (pa, pb):
        ins(p, LONG, px + 2, B_S2 - 1, "south")                 # rounds onto S1's south lane
        ins(p, INS, px + 1, B_S3 + 1, "south")                  # copper from S3
        ins(p, LONG, px, B_S3 + 1, "south")                     # steel from S4
    first = min(x for _, x in r1)
    packs = [x for item, x in r1 if item == PACK]
    # --- the pack belt: east, under the coal splitter, the N1 riser and the coal belt, onto military-labs
    sx = B_COAL_SPLIT[0]
    p.belt([(min(packs) + 1, B_PB), (sx - 2, B_PB)], last="east")
    p.add("underground-belt", sx - 1, B_PB, dir="east", ug="input")
    p.add("underground-belt", B_UNDER_COAL[0], B_PB, dir="east", ug="output")
    p.belt([(B_UNDER_COAL[0] + 1, B_PB), B_PB_END], last="east")
    # --- N1: coal from the splitter's north output, north one tile and west to the first grenade
    riser = (sx + 1, B_PB)
    p.belt([riser, (riser[0], B_N1), (first + 1, B_N1)], last="west")
    b_sink(p, first)
    # --- S1: iron side-loaded at its head; S2: bricks from the north
    p.belt([(cols["s1_head"], B_S1), (first + 1, B_S1)], last="west")
    wall_x = min(x for item, x in r1 if item == WALL)
    bx = cols["brick_x"]
    p.belt([(bx, B_S2), (wall_x, B_S2)], last="west")
    # bricks: military-pack's S2 on west from its end, under the coal belt, south to S2's head,
    # under S4/S3
    brick_end = R1[2][1]
    p.belt([(brick_end - 1, B_BRICK_ROW), (B_UNDER_COAL[0] + 1, B_BRICK_ROW)], last="west")
    p.add("underground-belt", B_UNDER_COAL[0], B_BRICK_ROW, dir="west", ug="input")
    p.add("underground-belt", B_UNDER_COAL[1], B_BRICK_ROW, dir="west", ug="output")
    p.belt([(B_UNDER_COAL[1] - 1, B_BRICK_ROW), (bx, B_BRICK_ROW), (bx, B_S4 - 2)], last="south")
    p.add("underground-belt", bx, B_S4 - 1, dir="south", ug="input")
    p.add("underground-belt", bx, B_S3 + 1, dir="south", ug="output")
    p.belt([(bx, B_S3 + 2), (bx, B_S2 - 1)], last="south")
    # iron: military-ammo's iron belt on west, under the coal belt, along y=-169 to iron_x, south
    ix = cols["iron_x"]
    p.belt([(AMMO_IRON_END[0] - 1, AMMO_IRON), (B_UNDER_COAL[0] + 1, AMMO_IRON)], last="west")
    p.add("underground-belt", B_UNDER_COAL[0], AMMO_IRON, dir="west", ug="input")
    p.add("underground-belt", B_UNDER_COAL[1], AMMO_IRON, dir="west", ug="output")
    if B_UNDER_COAL[1] - 1 == ix:
        p.add("transport-belt", ix, AMMO_IRON, dir="south")
    else:
        p.belt([(B_UNDER_COAL[1] - 1, AMMO_IRON), (ix, AMMO_IRON)], last="south")
    # steel (S4) and copper (S3): the ammo row's ends (x=WEST) on west to the west piercing machine
    for row in (B_S4, B_S3):
        p.belt([(WEST - 1, row), (B_UNDER_COAL[0] + 1, row)], last="west")
        p.add("underground-belt", B_UNDER_COAL[0], row, dir="west", ug="input")
        p.add("underground-belt", B_UNDER_COAL[1], row, dir="west", ug="output")
        p.belt([(B_UNDER_COAL[1] - 1, row), (pa - B_JUNK, row)], last="west")
    nests = nest_tiles()
    for t in ((first - 6, B_S4), (B_PB_END[0], B_PB)):
        if near_nest(t, nests):
            p.problems.append(f"military-pack-2: {t} is within {NEST_CLEAR} tiles of a nest")
    place_poles(p, (first - 6, B_S3 + 1, cols["s1_head"], B_N1), nearest_pole(p, WEST, S3 - 2))
    rate = b_rate()
    rr = rates(rate)["raw"]
    p.description = (
        "Military science packs, second block: %.0f/min at most (%d pack machines; with military-pack %.0f/min). "
        "military-pack's two units upside down west of it (x %d..%d, y %d..%d): [grenade > pack < wall > pack < "
        "grenade] x %d over N1 coal (from a splitter in military-coal at (-48.5,-160.5)) and the pack belt (y=-161, "
        "east under the coal belt onto military-labs' belt at x=-18); [piercing < magazine > piercing] at the east "
        "end. Inputs on west from the dead ends of military-pack's bricks (y=-182), steel (-176) and copper (-175) "
        "and military-ammo's iron (-169): %s a minute at full rate. Electric-furnace sink at N1's west end. "
        "agent/military.py (bin/military pack2)" % (
            rate, len(packs), rate + block_rate(), first - 5, cols["s1_head"], B_BRICK_ROW, B_PB, B_UNITS,
            ", ".join(f"{k.replace('-plate', '').replace('stone-', '')} {v:.0f}" for k, v in sorted(rr.items()))))
    return p


def b_sink(p, first):
    """military-coal's sink (inserter > electric furnace > inserter > chest) at N1's west end."""
    p.add(INS, first, B_N1, drop="west")
    p.add("electric-furnace", first - 3, B_N1 - 2)
    p.add(INS, first - 4, B_N1, drop="west")
    p.add("iron-chest", first - 5, B_N1)


ALL = ("military-coal", "military-labs", "military-cell", "military-ammo", "military-pack-2")


def generate(which=ALL, save=True, fresh=False):
    """military-pack is laid out only when asked by name: its taps were routed under bus lanes
    that are gone since, and a fresh layout swaps ~90 standing belt pieces for nothing."""
    plans = []
    pack, r, built = pack_plan()
    if "military-pack" in which:
        if pack.problems:
            print(pack.draw())
            raise SystemExit("military-pack: cannot lay this out:\n  " + "\n  ".join(pack.problems))
        if save:
            pack.save(depots=pack.depots)
        plans.append(pack)
    makers = {"military-coal": lambda: coal_plan(rates(built + b_rate())["raw"].get(COAL, 0)),
              "military-labs": lambda: labs_plan(fresh), "military-cell": lambda: cell_plan(fresh),
              "military-ammo": ammo_plan, "military-pack-2": pack2_plan}
    for name in ALL:                     # in this order: ammo routes around the labs belt
        if name not in which:
            continue
        p = makers[name]()
        if p.problems:
            print(p.draw())
            raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        if save:
            p.save(**({"depots": p.depots} if getattr(p, "depots", None) else {}))
        plans.append(p)
    return plans


def print_rates(target):
    r = rates(target)
    print(f"target {target:g} packs/min ({target / DEADLINE_RATE:.1f} x the {DEADLINE_RATE}/min that meets every "
          f"survival deadline; bin/techplan military)")
    for item, n in r["machines"].items():
        print(f"  {item:26s} {r['need'][item]:6.1f}/min  {r['per'][item]:5.2f}/min a machine  -> {n} x {AM2}")
    print("  raw a minute:", ", ".join(f"{k} {v:.1f}" for k, v in sorted(r["raw"].items())))
    print(f"military-pack makes at most {block_rate():.1f} packs/min, military-pack-2 {b_rate():.1f}: "
          f"{block_rate() + b_rate():.1f} together")
    t = turret_piercing()
    print(f"turret piercing: {t['need']:.1f}/min ({TURRET_YELLOW_PER_HOUR} yellow/h at 5 against 8 damage) "
          f"-> {t['machines']} machine ({t['per']:.0f}/min); raw: iron {t['iron']:.0f}, steel {t['steel']:.1f}, "
          f"copper {t['copper']:.0f} a minute at that rate")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__.split("\n\n")[0])
        print_rates(TARGET)
        return
    cmd = args[0]
    if cmd == "rates":
        return print_rates(float(args[1]) if len(args) > 1 else TARGET)
    if cmd == "check":
        from . import oil
        sys.exit(1 if oil.check(["military-pack", *ALL]) else 0)
    which = {"all": ALL, "pack": ("military-pack",), "coal": ("military-coal",), "labs": ("military-labs",),
             "cell": ("military-cell",), "ammo": ("military-ammo",), "pack2": ("military-pack-2",)}[cmd]
    for p in generate(which, fresh="--fresh" in args):
        if "-q" not in args and p.name in ("military-pack", "military-ammo", "military-pack-2"):
            print(p.draw())
        print(PLANS / f"{p.name}.json", len(p.entities), "entities:", p.bill())
        if p.name == "military-coal":
            print("what the home-patch version left (on no plan's spot once this plan is saved; --dry first):")
            for line in old_scrap_commands():
                print("  " + line)


if __name__ == "__main__":
    main()
