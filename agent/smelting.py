"""Steel plates and stone bricks for the main bus: furnace lines generated from code.

  bin/smelting                 list the stages
  bin/smelting all [-q]        generate every stage in order, draw, bill, check
  bin/smelting STAGE [-q]      generate one stage (steel-1, brick-1, steel-2)
  bin/smelting check           overlaps and power of all smelting plans (agent.oil.check)
  bin/smelting needs           research and electric load of each plan (small read-only query)

Where (docs/smelting.md): a block north of the iron furnaces and west of the bus bands,
x = -74..-24, y = -56..-28. Iron ore comes from the iron patch to the south, coal from the
west end of the furnace line's coal belt (-56, -30), stone from the west. Steel leaves along
y = -44 and bricks along y = -42 (the gap between the first two bus bands, where only the
lanes 8, 11 and 14 have to be crossed), go north east of the bus on x = 33 / 34, and become
the bus lanes x = 41 (steel) and x = 44 (bricks), which begin at y = -142.

The steel line makes iron plates and steel in one go (12 rows, one coal belt for both):

    y      iron ore belt (flows east)
    y+1    inserter: ore into the iron furnace
    y+2,3  iron furnaces
    y+4    inserter: plates out (south) | long-handed: coal from y+6 into the iron furnace
    y+5    plate belt (flows east; the furnaces below take what the ones above put on it)
    y+6    coal belt (flows east)
    y+7    long-handed: plates from y+5 into the steel furnace | inserter: coal from y+6
    y+8,9  steel furnaces
    y+10   inserter: steel out
    y+11   steel belt (flows WEST, so the line can be made longer to the east later)

Units of five columns: a pole column (poles on y+2 and y+8), then two furnace pairs.
"""
import json
import sys

from .layout import PLANS, Plan

X0, Y = -69, -56            # pole column of the first unit, top row of the steel line
STEEL_ROW, BRICK_ROW = -44, -42   # rows the products run east on, across the bus
STEEL_UP, BRICK_UP = 33, 34       # columns they run north on, east of the bus
STEEL_EAST, BRICK_EAST = -60, -59  # rows they turn east on (bricks first: they go further east)
STEEL_LANE, BRICK_LANE = 41, 44   # the bus lanes
LANE_START = -142                 # first tile of both lanes (blue-engine lays steel from here)
ORE_IN = (-59, -28)               # first tile of our iron ore belt (the mining plan feeds it)
STONE_IN = (-74, -39)             # first tile of our stone belt (the mining plan feeds it)
COAL_FROM = (-57, -30)            # the tile west of the end of iron-2's coal belt
ORE_X, COAL_X = X0 - 3, X0 - 2    # the input columns west of the line
BRICK_X, BRICK_Y = X0 + 1, -40    # brick furnace row (Plan.furnace_row)
SPLIT_Y = -38                     # coal splitter: left on to the steel line, right to the bricks
DEPOT_X = 24                      # depot chests beside the product belts, east of lane 14


def steel_line(p, first, units, furnace):
    """Units first .. first+units-1 of the steel line, with the belts through them."""
    x0, y = X0, Y
    for u in range(first, first + units):
        ux = x0 + 5 * u
        p.add("small-electric-pole", ux, y + 2)
        p.add("small-electric-pole", ux, y + 8)
        for fx in (ux + 1, ux + 3):
            p.add(furnace, fx, y + 2)                                  # iron plates
            p.add(furnace, fx, y + 8)                                  # steel
            p.add("inserter", fx, y + 1, drop="south")                 # ore in
            p.add("inserter", fx, y + 4, drop="south")                 # plates out
            p.add("long-handed-inserter", fx + 1, y + 4, drop="north")  # coal in
            p.add("long-handed-inserter", fx, y + 7, drop="south")     # plates in
            p.add("inserter", fx + 1, y + 7, drop="south")             # coal in
            p.add("inserter", fx, y + 10, drop="south")                # steel out
    a, b = x0 + 5 * first, x0 + 5 * (first + units)                    # b: the closing pole column
    p.add("small-electric-pole", b, y + 2)
    p.add("small-electric-pole", b, y + 8)
    p.belt([(a, y), (b, y)])
    p.belt([(a, y + 5), (b, y + 5)])
    p.belt([(a, y + 6), (b, y + 6)])
    p.belt([(b, y + 11), (a, y + 11)])
    return b


def depot(p, item, belt, side, stock):
    """An iron chest filled by an inserter from the product belt at tile `belt`, on `side`."""
    dy = -1 if side == "north" else 1
    x, y = belt
    p.add("inserter", x, y + dy, drop=side)
    p.add("iron-chest", x, y + 2 * dy, bar=stock)
    return {"item": item, "chest": [x + 0.5, y + 2 * dy + 0.5], "stand": [x + 1.5, y + 2 * dy + 0.5]}


def world_pole(p, x, y):
    cands = [t for t, item in p.world.solid.items() if item == "small-electric-pole"]
    return min(cands, key=lambda t: abs(t[0] - x) + abs(t[1] - y))


def steel_1():
    """Steel line, first part: 8 stone furnaces making iron plates and 8 making steel (30 steel/min from 150 iron ore/min), the coal and ore feeds, the steel belt to the bus lane x = 41 and a depot chest."""
    p = Plan("steel-1", steel_1.__doc__)
    # Power first: a line from the iron furnaces' poles to the line's west pole column.
    p.phase = 0
    p.wire(world_pole(p, X0, Y + 8), (X0, Y + 8))
    p.phase = 1
    steel_line(p, 0, 4, "stone-furnace")
    # Coal: on from the end of iron-2's coal belt, west along y = -29, north on x = COAL_X under
    # the defence ammo belt (y = -32). The splitter's right half is for the bricks.
    p.phase = 2
    cx, cy = COAL_FROM
    p.add("transport-belt", cx, cy, dir="west")
    p.add("transport-belt", cx - 1, cy, dir="south")
    p.belt([(cx - 1, cy + 1), (COAL_X, cy + 1)], last="north")
    p.add("transport-belt", COAL_X, cy, dir="north")
    p.add("underground-belt", COAL_X, -31, dir="north", ug="input")
    p.add("underground-belt", COAL_X, -33, dir="north", ug="output")
    p.belt([(COAL_X, -34), (COAL_X, SPLIT_Y + 1)])
    p.add("splitter", COAL_X, SPLIT_Y, dir="north")
    p.belt([(COAL_X, SPLIT_Y - 1), (COAL_X, Y + 6), (X0 - 1, Y + 6)])
    # Iron ore: from ORE_IN west along y = -28, north on x = ORE_X, also under the ammo belt.
    ox, oy = ORE_IN
    p.belt([(ox, oy), (ORE_X, oy), (ORE_X, -30)])
    p.add("underground-belt", ORE_X, -31, dir="north", ug="input")
    p.add("underground-belt", ORE_X, -33, dir="north", ug="output")
    p.belt([(ORE_X, -34), (ORE_X, Y), (X0 - 1, Y)])
    # Steel: out of the line's west end, east along y = -44 under the lanes 8, 11, 14, north on
    # x = 33, east on y = -60, north on x = 41 (under the plastic and sulfur belts) to the lane.
    p.phase = 3
    p.add("transport-belt", X0 - 1, Y + 11, dir="south")
    p.route((X0 - 1, STEEL_ROW), (STEEL_UP, STEEL_ROW), last="north", straight=True)
    p.route((STEEL_UP, STEEL_ROW - 1), (STEEL_UP, STEEL_EAST), last="east", straight=True)
    p.route((STEEL_UP + 1, STEEL_EAST), (STEEL_LANE, STEEL_EAST), last="north", straight=True)
    p.route((STEEL_LANE, STEEL_EAST - 1), (STEEL_LANE, LANE_START + 1), last="north", straight=True)
    p.phase = 4
    p.depots = [depot(p, "steel-plate", (DEPOT_X, STEEL_ROW), "north", 4)]
    p.wire(world_pole(p, DEPOT_X + 1, STEEL_ROW + 1), (DEPOT_X + 1, STEEL_ROW + 1))
    return p


def brick_1():
    """Stone bricks: 4 stone furnaces (75 bricks/min from 150 stone/min), coal from the steel line's splitter, the brick belt to the bus lane x = 44 and a depot chest."""
    p = Plan("brick-1", brick_1.__doc__)
    p.phase = 0
    p.wire((X0, Y + 8), (BRICK_X - 1, BRICK_Y + 2))
    p.phase = 1
    ends = p.furnace_row(BRICK_X, BRICK_Y, 2, ore_from="west", coal_from="west", plates_to="east")
    p.phase = 2
    # Coal from the right half of the steel line's splitter.
    p.add("transport-belt", COAL_X + 1, SPLIT_Y - 1, dir="north")
    p.belt([(COAL_X + 1, BRICK_Y), (BRICK_X - 1, BRICK_Y)])
    # Stone from STONE_IN, under the ore column, the coal column and the coal branch.
    sx, sy = STONE_IN
    assert sy == BRICK_Y + 1
    p.add("transport-belt", sx, sy, dir="east")
    p.add("underground-belt", sx + 1, sy, dir="east", ug="input")
    p.add("underground-belt", BRICK_X - 1, sy, dir="east", ug="output")
    # Bricks: north on the column east of the row, east along y = -42 under the lanes, north on
    # x = 34, east on y = -59, north on x = 44 to the lane's first tile.
    p.phase = 3
    bx, by = ends["plates"]
    p.belt([(bx + 1, by), (bx + 1, BRICK_ROW + 1)])
    p.route((bx + 1, BRICK_ROW), (BRICK_UP, BRICK_ROW), last="north", straight=True)
    p.route((BRICK_UP, BRICK_ROW - 1), (BRICK_UP, BRICK_EAST), last="east", straight=True)
    p.route((BRICK_UP + 1, BRICK_EAST), (BRICK_LANE, BRICK_EAST), last="north", straight=True)
    p.route((BRICK_LANE, BRICK_EAST - 1), (BRICK_LANE, LANE_START), last="north", straight=True)
    p.phase = 4
    p.depots = [depot(p, "stone-brick", (DEPOT_X, BRICK_ROW), "south", 8)]
    p.wire(world_pole(p, DEPOT_X + 1, BRICK_ROW - 1), (DEPOT_X + 1, BRICK_ROW - 1))
    return p


def steel_2():
    """Steel line made longer: 5 more units with steel furnaces (10 for iron, 10 for steel), +75 steel/min from +375 iron ore/min (105 steel/min with steel-1). Needs advanced-material-processing."""
    p = Plan("steel-2", steel_2.__doc__)
    p.phase = 0
    steel_line(p, 4, 5, "steel-furnace")
    p.depots = []
    return p


STAGES = {"steel-1": steel_1, "brick-1": brick_1, "steel-2": steel_2}


def depots():
    """The depot chests of the smelting plans (for config/depots.json), read from the plan files."""
    out = []
    for name, item in (("steel-1", "steel-plate"), ("brick-1", "stone-brick")):
        path = PLANS / f"{name}.json"
        if not path.exists():
            continue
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
    for name in (list(STAGES) if args[0] == "all" else [args[0]]):
        plan = STAGES[name]()
        if plan.problems or "-q" not in args:
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities:", plan.bill())
        for d in plan.depots:
            print("  depot:", json.dumps(d))
    oil.check(list(STAGES) if args[0] == "all" else [args[0]])
