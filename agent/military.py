"""Military science packs for the survival research (turret damage and fire rate, lasers).

  bin/military                 the plans, the target rate and the machines it takes
  bin/military all [-q]        generate plans/military-pack.json and plans/military-coal.json, draw
  bin/military pack | coal     only that plan (coal needs the pack plan's file: its belt ends there)
  bin/military rates [N]       machines and raw materials for N packs a minute (default TARGET)
  bin/military check           overlaps, power (agent.oil.check) of both plans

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
the bus: military-coal mines its own on the north-west field (free rows south of coal-nw-2)
and brings it by one belt.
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
DRILL_RATE = 30.0            # coal a minute from one electric mining drill (0.5/s), before productivity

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

# --- the coal: one unit of mine_band (4 drills) on the free south rows of the north-west field
HOME_COAL = (30, -56, 58, -28)    # box of the home coal patch (patch 78): free coal between coal-1's drills
MIN_FREE_COAL = 8                 # coal tiles no other drill mines under a new drill's area
NEST_CLEAR = 64                   # no route within 2 chunks of a known nest (runtime/threat-nests.json)
COAL_END = (-47, N1)         # the coal belt's last tile (east); military-pack dives under the trunk from here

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
        "Coal for military-pack's grenades (%(coal).0f/min used at full rate): %(drills)d electric drills "
        "(%(made).0f/min) on the coal of the home patch that no other drill mines, and one belt inside the "
        "defence ring to (-47,-189), where military-pack takes it under the blue trunk. Interim: the free "
        "coal there (~87k) lasts until the survival research is done; no route within 2 chunks of a known nest. "
        "agent/military.py"),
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


def drill_sites(p, n):
    """Up to n electric drills on free ground of the home coal patch, best first: the coal
    under each one's 5x5 area that no other drill (standing or planned) mines, and a free
    tile in front of it (never another plan's belt: the coal would go where it does not belong)."""
    world, x1, y1, x2, y2 = p.world, *HOME_COAL
    taken = set()
    for t, (plan, item) in list(p.reserved.items()) + [(t, ("", i)) for t, i in world.solid.items()]:
        if item in ("electric-mining-drill", "burner-mining-drill"):
            taken.update((t[0] + dx, t[1] + dy) for dx in range(-2, 3) for dy in range(-2, 3))
    coal = lambda t: world.ore.get(t, ("",))[0] == COAL
    cands = []
    for x in range(x1, x2 - 2):
        for y in range(y1, y2 - 2):
            cells = [(x + i, y + j) for i in range(3) for j in range(3)]
            if not all(p._can(*c) for c in cells):
                continue
            area = {(x + i, y + j) for i in range(-1, 4) for j in range(-1, 4)}
            free = [t for t in area if coal(t) and t not in taken]
            if len(free) < MIN_FREE_COAL:
                continue
            for d, drop in (("north", (x + 1, y - 1)), ("south", (x + 1, y + 3)), ("west", (x - 1, y + 1)), ("east", (x + 3, y + 1))):
                if p._can(*drop):
                    cands.append((len(free), x, y, d, drop, area))
                    break
    chosen = []
    for score, x, y, d, drop, area in sorted(cands, reverse=True):
        if len(chosen) == n:
            break
        cells = {(x + i, y + j) for i in range(3) for j in range(3)}
        # our drills may share coal (it is free coal either way), not ground or a drop tile
        if any(cells & c[6] or drop in c[6] or c[4] in cells or c[4] == drop for c in chosen):
            continue
        chosen.append((score, x, y, d, drop, area, cells))
    return chosen


def coal_plan(coal_need):
    """Own drills on the free coal of the home patch (inside the defence ring), one belt to
    COAL_END. Nothing is branched off a coal belt that boilers or furnaces take from."""
    p = Plan("military-coal", "")
    nests = nest_tiles()
    want = max(1, math.ceil(coal_need / DRILL_RATE))
    cands = drill_sites(p, 4 * want)
    if not cands:
        raise SystemExit("military-coal: no drill fits on the home coal patch")
    for c in cands:                                   # nothing routes over a drill we may still place
        p.held |= c[6]
    # the trunk from the best drill nearest the handover; the others side-load into it
    first = min(cands[:want], key=lambda s: abs(s[4][0] - COAL_END[0]) + abs(s[4][1] - COAL_END[1]))
    sites = [first]
    p.held -= first[6]
    p.add("electric-mining-drill", first[1], first[2], dir=first[3])
    safe_route(p, first[4], COAL_END, nests, last="east")
    if p.problems:
        return p
    trunk = {(round(e["x"] - 0.5), round(e["y"] - 0.5)): e.get("dir") for e in p.entities
             if e["item"] == "transport-belt"}
    for s in cands:
        if len(sites) == want:
            break
        if s is first or any(s[6] & o[6] or s[4] in o[6] or o[4] in s[6] or o[4] == s[4] for o in sites):
            continue
        drop = s[4]
        goals = []
        for (tx, ty), d in trunk.items():
            for side, (dx, dy) in STEP.items():
                if side in (d, OPPOSITE[d]):
                    continue
                t = (tx - dx, ty - dy)          # beside the trunk, pointing into it
                if p._can(*t) or t == drop:
                    goals.append((abs(t[0] - drop[0]) + abs(t[1] - drop[1]), t, side))
        n0, done = len(p.entities), False
        for dist_, t, side in sorted(goals)[:8]:
            if dist_ > 40:
                break
            before = len(p.problems)
            if t == drop:
                p.add("transport-belt", *t, dir=side)
                done = True
                break
            safe_route(p, drop, t, nests, last=side)
            if len(p.problems) == before:
                done = True
                break
            del p.problems[before:]
        if done and len(p.entities) - n0 <= 2 * (dist_ + 4):    # a feeder about as long as the way
            p.held -= s[6]
            p.add("electric-mining-drill", s[1], s[2], dir=s[3])
            sites.append(s)
            trunk.update({(round(e["x"] - 0.5), round(e["y"] - 0.5)): e.get("dir") for e in p.entities[n0:]
                          if e["item"] == "transport-belt"})
        elif done:
            p.problems.append(f"drill at {drop}: its feeder winds ({len(p.entities) - n0} pieces)")
    if len(sites) < want:
        p.problems.append(f"only {len(sites)} of {want} drills fit with a feeder")
    for c in cands:
        p.held -= c[6]
    # power: small poles beside the drills, wired to the nearest standing pole
    grid = nearest_pole(p, *sites[0][4])
    for score, x, y, d, drop, area, cells in sites:
        ring = sorted(((x + i, y + j) for i in range(-2, 5) for j in range(-2, 5)
                       if not (0 <= i < 3 and 0 <= j < 3)), key=lambda t: math.dist(t, (x + 1, y + 1)))
        spot = next((t for t in ring if p._can(*t)), None)
        if spot is None:
            p.problems.append(f"drill at {x},{y}: no pole spot")
            continue
        p.wire(grid, spot)
    made = len(sites) * DRILL_RATE
    p.description = DOC["military-coal"] % {"coal": coal_need, "drills": len(sites), "made": made}
    return p


def generate(which=("military-pack", "military-coal"), save=True):
    plans = []
    pack, r, built = pack_plan()
    if "military-pack" in which:
        if pack.problems:
            print(pack.draw())
            raise SystemExit("military-pack: cannot lay this out:\n  " + "\n  ".join(pack.problems))
        if save:
            pack.save(depots=pack.depots)
        plans.append(pack)
    if "military-coal" in which:
        coal_need = rates(built)["raw"].get(COAL, 0)
        p = coal_plan(coal_need)
        if p.problems:
            raise SystemExit("military-coal: cannot lay this out:\n  " + "\n  ".join(p.problems))
        if save:
            p.save()
        plans.append(p)
    return plans


def print_rates(target):
    r = rates(target)
    print(f"target {target:g} packs/min ({target / DEADLINE_RATE:.1f} x the {DEADLINE_RATE}/min that meets every "
          f"survival deadline; bin/techplan military)")
    for item, n in r["machines"].items():
        print(f"  {item:26s} {r['need'][item]:6.1f}/min  {r['per'][item]:5.2f}/min a machine  -> {n} x {AM2}")
    print("  raw a minute:", ", ".join(f"{k} {v:.1f}" for k, v in sorted(r["raw"].items())))
    print(f"the block makes at most {block_rate():.1f} packs/min")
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
        sys.exit(1 if oil.check(["military-pack", "military-coal"]) else 0)
    which = {"all": ("military-pack", "military-coal"), "pack": ("military-pack",), "coal": ("military-coal",)}[cmd]
    for p in generate(which):
        if "-q" not in args and p.name == "military-pack":
            print(p.draw())
        print(PLANS / f"{p.name}.json", len(p.entities), "entities:", p.bill())


if __name__ == "__main__":
    main()
