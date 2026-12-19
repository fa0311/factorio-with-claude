"""The base's master plan: each stage is a function that lays out one plan file.

  bin/plan                 list the stages
  bin/plan STAGE           generate plans/STAGE.json, print a picture and the bill
  bin/plan STAGE -q        the same without the picture
  bin/plan all             regenerate every stage in order (later stages avoid earlier ones)

Geography (see docs/base.md): iron ore comes from the west, coal and copper ore from the
east, and both are smelted in one line of furnaces along y = -30..-24. The plates leave in
the middle and run north as the main bus (x = 8 iron, x = 11 copper, then one lane every
three tiles for each product), with the production rows on its west side.
"""
import sys

from .layout import Plan

ROW_Y = -30          # top row (coal belt) of the furnace line
IRON_X = -23         # west end of the iron furnaces; they end at the bus
BUS_IRON, BUS_COPPER = 8, 11   # bus lanes are three tiles apart
PLANT_POLE = (-8, 37)  # the pole next to the steam engines


def stage(name, fn, **options):
    """A plan that keeps off the ground of the stages before it."""
    earlier = list(STAGES)[:list(STAGES).index(name)]
    return Plan(name, fn.__doc__, reserve=earlier, **options)


def iron_1():
    """Electric drills on the iron patch and a belt to 12 furnaces west of the bus."""
    p = stage("iron-1", iron_1)
    # A line of poles from the power plant north to the furnaces.
    # Phases put the ore before the furnaces: iron income is what everything waits for.
    p.phase = 3
    ends = p.furnace_row(IRON_X, ROW_Y, 6)
    px, py = ends["plates"]
    p.add("transport-belt", BUS_IRON, py, dir="north")  # the iron lane of the bus starts here
    p.phase = 1
    p.wire(PLANT_POLE, (BUS_IRON - 1, py + 3))
    p.wire((BUS_IRON - 1, py + 3), (BUS_IRON - 2, py - 1))
    p.phase = 2
    drills, end = p.mine_band("iron-ore", -4, -65, -38)
    p.belt([(end[0] + 1, -4), (IRON_X - 2, -4), (IRON_X - 2, ROW_Y + 1), (IRON_X - 1, ROW_Y + 1)], last="east")
    p.phase = 1
    p.wire((IRON_X - 1, ROW_Y + 5), (end[0] + 2, -5))
    return p


def coal_1():
    """Drills on the coal patch; one belt to the furnaces, a branch south towards the boilers."""
    p = stage("coal-1", coal_1)
    drills, end = p.mine_band("coal", -37, 32, 52)
    ex = end[0]
    # East out of the patch, south, and a splitter: left to the furnaces, right to the plant.
    p.belt([(ex + 1, -37), (54, -37), (54, -33)])
    # Output priority to the east branch (facing south that is "left"): the home boilers are on
    # it, and power comes before plates. With the furnaces first the home plant stayed dry
    # through the blackout of 2026-12-20 while the NW coal (coal-nw-export) went into furnaces
    # that had no power to run anyway.
    p.add("splitter", 54, -32, dir="south", priority="left")
    p.belt([(54, -31), (54, ROW_Y), (BUS_IRON, ROW_Y)])       # joins the iron row's coal belt
    p.phase = 1
    # Poles along the free row north of the coal belt; the furnace rows have their own.
    p.wire((6, ROW_Y + 2), (8, ROW_Y - 2))
    p.wire((8, ROW_Y - 2), (30, ROW_Y - 2))
    p.wire((30, ROW_Y - 2), (ex + 1, -38))
    p.phase = 2
    p.belt([(55, -31), (55, -28)])
    p.belt([(52, 39), (2, 39)])
    p.route((55, -27), (53, 39), last="west")
    return p


def power_2():
    """A second power plant on the lake: 4 boilers and 8 engines (7.2 MW), coal by belt."""
    p = stage("power-2", power_2)
    p.add("offshore-pump", -3, 41, dir="south")
    for t in [(-3, 40), (-3, 39), (-3, 38), (-3, 37), (-2, 37), (-1, 37), (0, 37), (1, 37)]:
        p.add("pipe", *t)
    for n in range(4):
        x = 2 + n * 4
        p.phase = n
        p.add("boiler", x, 36)
        p.add("steam-engine", x, 31)
        p.add("steam-engine", x, 26)
        p.add("inserter", x + 1, 38, drop="north")
        if n < 3:
            p.add("pipe", x + 3, 37)
        if n in (0, 2):
            for y in (38, 33, 28):
                p.add("small-electric-pole", x + 3, y)
        if n == 1:
            for y in (33, 28):
                p.add("small-electric-pole", x + 3, y)
    p.phase = 0
    p.wire(PLANT_POLE, (5, 38))
    return p


def copper_1():
    """Drills on the copper patch and a belt to 12 furnaces east of the bus."""
    p = stage("copper-1", copper_1)
    ends = p.furnace_row(BUS_COPPER + 2, ROW_Y, 6, ore_from="east", coal_from="east", plates_to="west")
    p.add("transport-belt", BUS_COPPER + 1, ROW_Y + 6, dir="west")
    p.add("transport-belt", BUS_COPPER, ROW_Y + 6, dir="north")  # the copper lane of the bus
    p.phase = 1
    drills, end = p.mine_band("copper-ore", -55, 50, 72, flow="west")
    p.route((end[0] - 1, -55), (ends["ore"][0] + 1, ROW_Y + 1), last="west")
    p.wire((ends["ore"][0], ROW_Y + 2), (end[0] - 2, -56))
    return p


FE, CU, GEAR, CABLE, CHIP = "iron-plate", "copper-plate", "iron-gear-wheel", "copper-cable", "electronic-circuit"
INS, BELT, RED, GREEN = "inserter", "transport-belt", "automation-science-pack", "logistic-science-pack"

# The rows of factory(), south to north: (recipe, machines, belts, stacks the product's depot
# chest takes (0: no depot), options of Bus.row). `bin/ratio factory` reads this table and
# prints what each row delivers and how many machines the targets need; the counts follow it.
# One inserter moves about 50 items a minute, and that, not crafting speed, limits every row
# up to the belts; 30 red + 30 green a minute need 3 + 2 + 2 + 1 + 1 + 5 + 6 machines. What is
# above that feeds the builders' depots, which take what the rows leave (depot="end").
FACTORY_ROWS = [
    (GEAR, 6, {"N1": FE}, 4, {}),
    # Cable: the two inserters on S1 (double) both drop on S1's far side, so the lane carried
    # one side = 450 cable/min (measured: 4 a tile, 3 of 8 machines full_output, copper backed
    # up to the smelters). "north_out" adds a long-handed inserter per machine putting cable
    # on the free N2 belt, which side-loads the lane's other side (S2 is stone-north's stone
    # belt, so both_sides cannot be used); fast inserters on N1/S1 let each machine run at its
    # 120 cable/min. The lane then carries 900 cable/min from 450 copper/min.
    (CABLE, 8, {"N1": CU}, 1, {"double": ("S1",), "near": "fast-inserter", "north_out": True}),
    # Circuits wait for iron as much as for cable (measured: west machines held 7-9 cable and no
    # iron): the iron tap's splitter gives the row output priority over the rows north of it
    # ("first"; the builder sets splitter_output_priority).
    (CHIP, 10, {"N1": FE, "N2": CABLE}, 4, {"first": ("N1",)}),
    (INS, 1, {"N1": FE, "N2": GEAR, "S2": CHIP}, 2, {}),
    (BELT, 2, {"N1": FE, "N2": GEAR}, 8, {}),
    (RED, 5, {"N1": CU, "N2": GEAR}, 0, {}),
    (GREEN, 6, {"N1": INS, "N2": BELT}, 0, {}),
    (None, 8, {"N1": RED, "N2": GREEN}, 0, {"machine": "lab"}),   # 16 labs: 32 units/min at 30 s a unit
    (None, 8, {"N1": RED, "N2": GREEN}, 0, {"machine": "lab"}),
]
PLATE_DEPOTS = {FE: 2, CU: 1}   # chests (an inserter each) behind the last row on the plate lanes
# The first depots stood beside the lane starts, upstream of every row, and took items before
# the rows got any. They stay listed (the builders use up what is in them) for as long as they
# stand; scrap their inserters, then the chests: see docs/base.md.
OLD_DEPOTS = [(GEAR, 12, -36), (FE, 6, -36), (FE, 6, -38), (FE, 6, -35), (CU, 9, -36), (CABLE, 15, -48),
              (CHIP, 18, -60), (INS, 21, -72), (BELT, 24, -84)]


BUS_TOP, ROW_EAST = ROW_Y - 11, 4   # the first band's top row; the rows' east edge


def factory_rows(world=None):
    """FACTORY_ROWS with the machines that stand: players add machines by hand at the west
    end of a row, and a row is never planned shorter than it is."""
    from .layout import Bus
    from .world import World
    solid = (world or World()).solid
    out = []
    for k, (recipe, n, inputs, stock, options) in enumerate(FACTORY_ROWS):
        y, machine = BUS_TOP - Bus.BAND * k, options.get("machine", "assembling-machine-1")
        while solid.get((ROW_EAST - 3 * n - 1, y + 4)) == machine:
            n += 1
        out.append((recipe, n, inputs, stock, options))
    return out


def factory():
    """The main bus north of the furnaces: gears, circuits, inserters, belts, science, labs."""
    from .layout import Bus
    p = stage("factory", factory, adopt=[(-60, -150, 8, ROW_Y - 8)])   # the rows west of the bus
    bus = Bus(p, BUS_IRON, top=BUS_TOP, row_east=ROW_EAST)
    bus.lane(FE, ROW_Y + 6)      # the iron plate belt turns north here
    bus.lane(CU, ROW_Y + 6)
    for k, (recipe, n, inputs, stock, options) in enumerate(factory_rows(p.world)):
        options = dict(options)
        second = options.pop("north_out", False)
        first = options.pop("first", ())
        y = bus.row(recipe, n, inputs, recipe, stock=stock, depot="tail", **options)
        for lane in first:
            tap_first(p, bus, inputs[lane])
        if second:
            north_out(p, bus, recipe, y, n)
        if k == 0:
            p.wire((6, ROW_Y + 2), (BUS_IRON - 1, y + 4))
            # Iron for steel (agent/smelting.py, plans/steel-1.json): a splitter on the iron lane
            # in the gap above this band; its west half runs along y = -42 to the steel furnaces.
            assert bus.lanes[FE][1] == y + 1
            p.add("transport-belt", BUS_IRON, y + 1, dir="north")
            p.add("splitter", BUS_IRON - 1, y, dir="north")
            bus.lanes[FE][1] = y - 1
    for item, chests in PLATE_DEPOTS.items():
        bus.depot_late(item, inserters=chests)
    bus.finish(phase=0)             # the depots are cheap and are what un-starves the rows: build them first
    bus.lane("plastic-bar", -139)   # x = 35; the oil-chemistry plan lays the belt into it
    bus.lane("sulfur", -140)        # x = 38
    bus.lane("steel-plate", -142)   # x = 41; plans/steel-1.json brings the steel to (41, -141)
    bus.lane("stone-brick", -142)   # x = 44; plans/brick-1.json lays the belt up to (44, -142)
    # Two chests where workers hand in what they carry home.
    p.phase = 1
    returns = []
    for x in (4, 5):
        p.add("iron-chest", x, ROW_Y - 2)
        returns.append({"item": "returns", "chest": [x + 0.5, ROW_Y - 1.5], "stand": [3.5, ROW_Y - 1.5], "returns": True})
    old = [{"item": item, "chest": [x + 0.5, y + 0.5], "stand": [x + 0.5, y + 5.5], "old": True}
           for item, x, y in OLD_DEPOTS if p.world.solid.get((x, y)) == "iron-chest"]
    # New depots first, the old ones after them: readers that keep one chest per item (the
    # last listed) go on using the chest that stands until it is scrapped.
    from .mining import DEPOTS as mine_depots
    from .smelting import depots as smelting_depots
    if not p.problems:   # a layout that failed leaves the depot list as it is
        write_depots(returns + bus.depots + smelting_depots() + mine_depots + old)
    return p


def tap_first(p, bus, item):
    """The splitter of the newest tap on `item`'s lane sends to the row first: output priority
    left (the branch west into the row); what the row leaves goes on north."""
    line = bus.taps[item][-1][0]
    at = p.tiles.get((bus.lanes[item][0] - 1, line + 1))
    if at is None or p.entities[at]["item"] != "splitter":
        p.problems.append(f"tap_first {item}: no splitter at the tap of row {line}")
        return
    p.entities[at]["priority"] = "left"


def north_out(p, bus, item, y, n):
    """A second product belt for a row whose S1 lane side is full: a long-handed inserter per
    machine (the N2 slot of machine_row, free when N2 is unused) drops the product on N2
    (row y), which runs east and side-loads the product's lane from the west: S1's items
    ride the lane's east side, N2's the west side, so the lane carries both."""
    x0, lane_x = ROW_EAST - 3 * n + 1, bus.lanes[item][0]
    for i in range(n):
        p.add("long-handed-inserter", x0 + 3 * i + 1, y + 2, drop="north")
    p.held.difference_update((x0 + i, y) for i in range(3 * n))
    p.route((x0, y), (lane_x - 1, y), last="east", straight=True)


def iron_2():
    """Twelve more iron furnaces west of the first row: all the ore the drills dig gets smelted."""
    p = stage("iron-2", iron_2)
    west = IRON_X - 33   # 30 tiles of furnaces, then the pole column, the branch and the ore trunk
    p.furnace_row(west, ROW_Y, 6, ore_from="east", coal_from="east", plates_to="east")
    trunk = IRON_X - 2
    # Half of the ore leaves the trunk two rows below its turn.
    p.add("splitter", trunk - 1, ROW_Y + 3, dir="north", replace=True)
    p.add("transport-belt", trunk - 1, ROW_Y + 2, dir="north")
    p.add("transport-belt", trunk - 1, ROW_Y + 1, dir="west")
    # Coal: the belt of the first row simply goes on west.
    p.belt([(IRON_X - 1, ROW_Y), (west + 30, ROW_Y)])
    # Plates dive under the trunk and join the first row's plate belt from behind.
    p.add("underground-belt", trunk - 1, ROW_Y + 6, dir="east", ug="input")
    p.add("underground-belt", trunk + 1, ROW_Y + 6, dir="east", ug="output")
    return p


HQ = [{"chest": [-33.5, -17.5], "stand": [-33, -15.5]}, {"chest": [-32.5, -17.5], "stand": [-33, -15.5]},
      {"chest": [8.5, -19.5], "stand": [7.5, -17.5]}, {"chest": [10.5, -21.5], "stand": [11.5, -19.5]},
      {"chest": [6.5, -21.5], "stand": [5.5, -19.5]}]  # the early chests, until they are scrapped


def write_depots(depots):
    """config/depots.json: where builders fetch materials and hand in leftovers.

    The base's own chests first; then every depot another generator declares in its plan file
    ("depots": [...], e.g. bin/expand units, x-east-link); then entries already in the file
    whose chest is still part of some plan (added by hand or by another tool). Regenerating
    the base must never drop another generator's depots (it did on 2026-12-19: the outposts'
    48 chests vanished and their 12,800 iron became unusable)."""
    import json
    from .paths import ROOT, write_atomic
    path = ROOT / "config" / "depots.json"
    out = list(depots) + list(HQ)
    have = {tuple(d["chest"]) for d in out}
    chests = set()
    for f in sorted((ROOT / "plans").glob("*.json")):
        try:
            plan = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for e in plan.get("entities") or []:
            if "chest" in e.get("item", ""):
                chests.add((e["x"], e["y"]))
        ds = plan.get("depots") or []
        for d in ds if isinstance(ds, list) else []:
            if isinstance(d, dict) and "chest" in d and tuple(d["chest"]) not in have:
                out.append(d)
                have.add(tuple(d["chest"]))
    try:
        for d in json.loads(path.read_text(encoding="utf-8")):
            if tuple(d["chest"]) not in have and tuple(d["chest"]) in chests:
                out.append(d)
                have.add(tuple(d["chest"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    depots = [d for d in out if d not in HQ]
    lines = ",\n".join(" " + json.dumps(d, ensure_ascii=False) for d in depots + HQ)
    write_atomic(ROOT / "config" / "depots.json", "[\n" + lines + "\n]\n")


STAGES = {"iron-1": iron_1, "coal-1": coal_1, "power-2": power_2, "copper-1": copper_1,
          "factory": factory, "iron-2": iron_2}


BUILT = {"iron-1", "coal-1", "power-2"}  # standing: `bin/plan all` leaves these files alone


def main():
    args = sys.argv[1:]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:12} {fn.__doc__}")
        return
    for name in ([n for n in STAGES if n not in BUILT] if args[0] == "all" else [args[0]]):
        plan = STAGES[name]()
        if plan.problems or ("-q" not in args and args[0] != "all"):
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities:", plan.bill())
