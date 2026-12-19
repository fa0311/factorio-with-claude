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
    p.add("splitter", 54, -32, dir="south")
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


def factory():
    """The main bus north of the furnaces: gears, circuits, inserters, belts, science, labs."""
    from .layout import Bus
    p = stage("factory", factory, adopt=[(-60, -150, 8, ROW_Y - 8)])   # the rows west of the bus
    fe, cu, gear, cable, chip = "iron-plate", "copper-plate", "iron-gear-wheel", "copper-cable", "electronic-circuit"
    ins, belt, red, green = "inserter", "transport-belt", "automation-science-pack", "logistic-science-pack"
    bus = Bus(p, BUS_IRON, top=ROW_Y - 11, row_east=4)
    bus.lane(fe, ROW_Y + 6)      # the iron plate belt turns north here
    bus.lane(cu, ROW_Y + 6)
    y = bus.row(gear, 6, {"N1": fe}, gear, stock=4)   # counts from bin/ratio: inserters, not crafting speed, limit
    for dy in (5, 3, 6):          # builders eat iron: three inserters keep up with them
        bus.depot(fe, y + dy)
    bus.depot(cu, y + 5)
    p.wire((6, ROW_Y + 2), (BUS_IRON - 1, y + 4))
    bus.row(cable, 8, {"N1": cu}, cable, stock=1)
    bus.row(chip, 10, {"N1": fe, "N2": cable}, chip, stock=4)   # 30/min for green, the rest for builders
    bus.row(ins, 1, {"N1": fe, "N2": gear, "S2": chip}, ins, stock=2)
    bus.row(belt, 1, {"N1": fe, "N2": gear}, belt)
    bus.row(red, 5, {"N1": cu, "N2": gear}, red, stock=0)
    bus.row(green, 6, {"N1": ins, "N2": belt}, green, stock=0)
    bus.row(None, 7, {"N1": red, "N2": green}, machine="lab")
    bus.row(None, 7, {"N1": red, "N2": green}, machine="lab")
    bus.lane("plastic-bar", -139)   # x = 35; the oil-chemistry plan lays the belt into it
    bus.lane("sulfur", -140)        # x = 38
    # Two chests where workers hand in what they carry home.
    p.phase = 1
    returns = []
    for x in (4, 5):
        p.add("iron-chest", x, ROW_Y - 2)
        returns.append({"item": "returns", "chest": [x + 0.5, ROW_Y - 1.5], "stand": [3.5, ROW_Y - 1.5], "returns": True})
    write_depots(returns + bus.depots)
    return p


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
    """config/depots.json: where builders fetch materials and hand in leftovers."""
    import json
    from .paths import ROOT
    lines = ",\n".join(" " + json.dumps(d, ensure_ascii=False) for d in depots + HQ)
    (ROOT / "config" / "depots.json").write_text("[\n" + lines + "\n]\n", encoding="utf-8")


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
