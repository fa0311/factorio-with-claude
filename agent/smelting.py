"""Steel plates and stone bricks for the main bus: one furnace row generated from code.

  bin/smelting                 list the stages
  bin/smelting all [-q]        generate every stage in order, draw, bill, check
  bin/smelting STAGE [-q]      generate one stage (steel-1, brick-1, steel-2)
  bin/smelting check           overlaps and power of all smelting plans (agent.oil.check)
  bin/smelting needs           research and electric load of each plan (small read-only query)

Where (docs/smelting.md): one row of furnaces at y = -42..-36, x = -69..-15, between the
iron furnace line (y = -30..-19, with the defence ammo belt at y = -32) and the second bus
band (y = -53..-45), west of the bands. Iron plates come off the bus iron lane (x = 8) by a
splitter at y = -41 and run west along y = -42; coal comes off the furnace line's coal belt
by one inserter at (-15, -31); stone arrives from the stone mine at (-70, -42), from the west.
Steel leaves along y = -43 and bricks along y = -44 (the gap between the first two bus bands,
where only the lanes 8, 11, 14 and power-4's coal belt at x = 29 are crossed), go north on
x = 34 / 33 east of the bus and become the bus lanes x = 41 (steel) and x = 44 (bricks),
which begin at y = -142.

The row (furnaces two tiles tall, five-column units: two furnaces and a pole column):

    y-6 = -42   input belt: iron plates (east part, flowing west) | stone (west part, flowing east)
    y-5 = -41   coal belt (flowing west through both parts)
    y-4 = -40   long-handed inserter: input from -42 | inserter: coal from -41 | poles
    -39, -38    furnaces
    -37         inserter out | poles
    -36         product belt: steel flows west, bricks flow east, both into the gap between
                the parts (x = -57 steel, -58 bricks), where they dive under the coal belt
"""
import json
import math
import sys

from .layout import PLANS, Plan

IN_Y, COAL_Y, INS_Y, FURN_Y, OUT_Y, PROD_Y = -42, -41, -40, -39, -37, -36
STEEL_EAST = -16                 # the steel part's east pole column; plates and coal enter at x = -15
STEEL_1_UNITS, STEEL_2_UNITS = 4, 4
STEEL_GAP, BRICK_GAP = -57, -58  # exit columns between the parts
BRICK_EAST = -59                 # the brick part's east pole column
BRICK_UNITS = 2
STONE_IN = (-70, IN_Y)           # first tile of our stone belt: the mining plan feeds into it
COAL_TAKE = (-15, -31)           # inserter taking coal off iron-1's coal belt at (-15, -30)
TAP = (7, -41)                   # splitter on the bus iron lane (x = 8), west half branches off
STEEL_ROW, BRICK_ROW = -43, -44  # rows the products run east on across the bus
STEEL_UP, BRICK_UP = 34, 33      # columns they run north on east of the bus
STEEL_TURN, BRICK_TURN = -59, -60  # rows they turn east on (steel first: its column is east)
STEEL_LANE, BRICK_LANE = 41, 44
LANE_START = -142                # first tile of both lanes (blue-engine lays steel from here)
DEPOT_X = 24                     # depot chests beside the product belts, east of lane 14


def part(p, east, units, furnace, flow):
    """`units` five-column units west of the pole column `east`: furnaces, inserters, poles.
    Returns the westmost pole column. `flow` is where the product belt runs (not laid here)."""
    for u in range(units):
        pc = east - 5 * u
        for fx in (pc - 2, pc - 4):
            p.add(furnace, fx, FURN_Y)
            p.add("long-handed-inserter", fx, INS_Y, drop="south")   # plates / stone from y = -42
            p.add("inserter", fx + 1, INS_Y, drop="south")           # coal from y = -41
            p.add("inserter", fx, OUT_Y, drop="south")               # product onto y = -36
        for x in (pc, pc - 5):
            p.add("small-electric-pole", x, INS_Y)
            p.add("small-electric-pole", x, OUT_Y)
    return east - 5 * units


def exit_column(p, x, turn_y):
    """From the product belt at (x, -36) north, under the coal belt, to row turn_y (turning east)."""
    p.belt([(x, PROD_Y), (x, INS_Y + 1)])
    p.add("underground-belt", x, INS_Y, dir="north", ug="input")
    p.add("underground-belt", x, IN_Y, dir="north", ug="output")
    if turn_y < IN_Y - 1:
        p.belt([(x, IN_Y - 1), (x, turn_y + 1)])


def to_lane(p, start, row, up, turn, lane, end):
    """East along `row` from `start` across the bus, north on column `up`, east on `turn`,
    north on the lane's column to row `end`. Dives under whatever is in the way."""
    p.route(start, (up, row), last="north", straight=True)
    p.route((up, row - 1), (up, turn), last="east", straight=True)
    p.route((up + 1, turn), (lane, turn), last="north", straight=True)
    p.route((lane, turn - 1), (lane, end), last="north", straight=True)


def depot(p, item, belt, side, stock):
    """An iron chest filled by an inserter from the product belt at tile `belt`, on `side`."""
    dy = -1 if side == "north" else 1
    x, y = belt
    p.add("inserter", x, y + dy, drop=side)
    p.add("iron-chest", x, y + 2 * dy, bar=stock)
    p.add("small-electric-pole", x + 1, y + dy)
    return {"item": item, "chest": [x + 0.5, y + 2 * dy + 0.5], "stand": [x + 1.5, y + 2 * dy + 0.5]}


def world_pole(p, x, y):
    cands = [t for t, item in p.world.solid.items() if item == "small-electric-pole"]
    return min(cands, key=lambda t: abs(t[0] - x) + abs(t[1] - y))


def not_upgrades():
    """Every plan but the coal-2 upgrades: they stand on our furnaces on purpose (agent/outposts.py)."""
    return {q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("coal-2")}


def steel_depot_stacks():
    """Stacks of the steel depot chest on steel-1's belt: what the unbuilt plans still need
    (agent.steel), at most an iron chest. It is filled by ONE inserter upstream of the engine
    row, so it never takes more than an inserter a minute (about 50) of the 90 that steel-1 and
    steel-2 make: the engines' 30 stay on the belt (docs/steel.md)."""
    try:
        from . import steel
        return max(2, min(steel.CHEST_SLOTS, math.ceil(steel.demand()["steel_bill"] / steel.STACK)))
    except Exception:
        return 2


def steel_1():
    """Steel, first part: 8 stone furnaces (30 steel/min from 150 iron plates/min off the bus iron lane), the coal take-off, the coal belt for the whole row, the steel belt to the bus lane x = 41, a depot chest."""
    p = Plan("steel-1", steel_1.__doc__, reserve=not_upgrades())
    p.phase = 0
    west = part(p, STEEL_EAST, STEEL_1_UNITS, "stone-furnace", "west")
    p.wire(world_pole(p, STEEL_EAST, OUT_Y), (STEEL_EAST, OUT_Y))
    p.phase = 1
    # Iron plates: a splitter on the bus iron lane, the west half along y = -42 to the row.
    p.add("splitter", *TAP, dir="north", replace=True)
    p.route((TAP[0], IN_Y), (STEEL_EAST + 2, IN_Y), straight=True)
    p.belt([(STEEL_EAST + 1, IN_Y), (west + 1, IN_Y)])
    # Coal: one inserter off iron-1's coal belt, north on x = -15, west along y = -41 through
    # the whole row (steel-2 and brick-1 burn it too).
    cx, cy = COAL_TAKE
    p.add("inserter", cx, cy, drop="north")
    p.add("small-electric-pole", cx - 1, cy - 1)
    p.belt([(cx, cy - 1), (cx, COAL_Y), (STEEL_GAP + 1, COAL_Y)])
    # Steel: west along y = -36 to the gap, north, east along y = -43 to the lane.
    p.phase = 2
    p.belt([(STEEL_EAST, PROD_Y), (STEEL_GAP + 1, PROD_Y)])
    p.add("transport-belt", STEEL_GAP, PROD_Y, dir="north")
    exit_column(p, STEEL_GAP, STEEL_ROW)
    to_lane(p, (STEEL_GAP, STEEL_ROW), STEEL_ROW, STEEL_UP, STEEL_TURN, STEEL_LANE, LANE_START + 1)
    p.phase = 3
    p.depots = [depot(p, "steel-plate", (DEPOT_X, STEEL_ROW), "south", steel_depot_stacks())]
    p.wire(world_pole(p, DEPOT_X + 1, STEEL_ROW + 1), (DEPOT_X + 1, STEEL_ROW + 1))
    return p


def brick_1():
    """Stone bricks: 4 stone furnaces (75 bricks/min from 150 stone/min, fed at (-70, -42) by the stone mine), coal from steel-1's coal belt, the brick belt to the bus lane x = 44, a depot chest."""
    p = Plan("brick-1", brick_1.__doc__)
    p.phase = 0
    west = part(p, BRICK_EAST, BRICK_UNITS, "stone-furnace", "east")
    # Power from steel-1's westmost pole: the poles of steel-2's pole columns (same tiles, so
    # the bricks do not wait for steel-2), then three tiles across the gap.
    for u in range(STEEL_2_UNITS):
        p.add("small-electric-pole", STEEL_EAST - 5 * (STEEL_1_UNITS + u + 1), OUT_Y)
    p.phase = 1
    p.belt([STONE_IN, (BRICK_EAST - 1, IN_Y)])
    p.belt([(STEEL_GAP, COAL_Y), (west, COAL_Y)])        # steel-1's coal belt goes on west
    p.phase = 2
    p.belt([(west + 1, PROD_Y), (BRICK_EAST, PROD_Y)])
    p.add("transport-belt", BRICK_GAP, PROD_Y, dir="north")
    exit_column(p, BRICK_GAP, BRICK_ROW)
    to_lane(p, (BRICK_GAP, BRICK_ROW), BRICK_ROW, BRICK_UP, BRICK_TURN, BRICK_LANE, LANE_START)
    p.phase = 3
    p.depots = [depot(p, "stone-brick", (DEPOT_X, BRICK_ROW), "north", 2)]
    p.wire((DEPOT_X + 1, STEEL_ROW + 1), (DEPOT_X + 1, BRICK_ROW - 1))
    return p


def steel_2():
    """Steel, second part: 8 steel furnaces west of steel-1 on the same belts (+60 steel/min, +300 iron plates/min: 90 steel/min and 450 plates/min with steel-1, all one belt lane carries). Needs advanced-material-processing and the doubled iron lane (mine-iron-3)."""
    p = Plan("steel-2", steel_2.__doc__)
    p.phase = 0
    east = STEEL_EAST - 5 * STEEL_1_UNITS
    west = part(p, east, STEEL_2_UNITS, "steel-furnace", "west")
    p.belt([(east, IN_Y), (west + 1, IN_Y)])             # the plate belt goes on west
    p.depots = []
    return p


STAGES = {"steel-1": steel_1, "brick-1": brick_1, "steel-2": steel_2}


def depots():
    """The smelting depot chests for config/depots.json, read from the plan files."""
    out = []
    for name, item in (("steel-1", "steel-plate"), ("brick-1", "stone-brick")):
        path = PLANS / f"{name}.json"
        if path.exists():
            for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
                if e["item"] == "iron-chest":
                    out.append({"item": item, "chest": [e["x"], e["y"]], "stand": [e["x"] + 1, e["y"]]})
    return out


def main():
    from . import oil
    args = sys.argv[1:]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:9} {fn.__doc__}")
        return
    if args[0] == "check":
        sys.exit(1 if oil.check(list(STAGES)) else 0)
    if args[0] == "needs":
        for name in STAGES:
            rows, load = oil.needs(name)
            missing = sorted({str(t) for _, t, ok in rows if not ok})
            print(f"{name:9} {load:5.0f} kW   needs: {', '.join(missing) or 'nothing (can be built now)'}")
        return
    names = list(STAGES) if args[0] == "all" else [args[0]]
    for name in names:
        plan = STAGES[name]()
        if plan.problems:
            print(plan.draw())
            raise SystemExit(f"{plan.name}: cannot lay this out:\n  " + "\n  ".join(plan.problems))
        if "-q" not in args:
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities:", plan.bill())
        for d in plan.depots:
            print("  depot:", json.dumps(d))
    oil.check(names)
