"""Mining stages after iron-1 / coal-1 / copper-1: more drills on the home patches, the
furnaces their ore goes to, a stone mine with brick furnaces, generated from code.

  bin/mining                  list the stages
  bin/mining STAGE [-q]       generate plans/STAGE.json, print a picture and the bill
  bin/mining all              generate every stage in order
  bin/mining ore              ore left on the home patches: under which plan's drills, and free

Geography (docs/mining.md): the iron furnace line (y = -30..-24) puts its plates on the south
lane of the plate belt at y = -24 only (its inserters drop from the north). A second line of
furnaces south of that belt, dropping from the south, fills the north lane: same belt, same
bus lane, twice the plates. Those furnaces take ore and coal from one belt with ore on one
lane and coal on the other (each lane side-loaded at the head), so one inserter feeds each
furnace and the row is five tiles deep (y = -23..-19). The copper line gets the same.

Stages:
  mine-iron-3    16 drills on the iron rows -17..-9, 24 furnaces south of the iron plate belt
  mine-copper-2  drills on the copper rows -68..-60, 18 furnaces south of the copper plate belt
  mine-stone-1   8 drills on the stone patch west of the iron, 4 brick furnaces, two depot chests
  mine-iron-4    drills on the iron rows 0..8, joining the iron-1 belt from behind
  mine-coal-2    drills on the coal rows -57..-50, joining the coal-1 belt from behind
"""
import sys

from .layout import Plan

PLATE_Y = -24        # the plate belt of the furnace line (iron flows east, copper west)
COAL_BELT_Y = -30    # the coal belt along the top of the furnace line, flowing west
COAL_BRANCH_X = 53   # coal-1's branch to the power plant, flowing south


def stage(name, fn, **options):
    """A plan that keeps off the ground of every other plan."""
    return Plan(name, fn.__doc__, **options)


def furnaces_south(p, xs, plate_y=PLATE_Y, poles=True):
    """Stone furnaces packed two tiles apart south of a plate belt at row plate_y:

        plate_y      plate belt (exists): the output inserters drop onto its north lane
        plate_y+1    output inserter per furnace (the furnace line's poles reach this row)
        plate_y+2,3  furnaces
        plate_y+4    input inserter per furnace, a pole after every second furnace
        plate_y+5    the mixed belt: ore on its south lane, coal on its north lane

    The mixed belt is laid by the caller (it has to cross things)."""
    for i, fx in enumerate(xs):
        p.add("stone-furnace", fx, plate_y + 2)
        p.add("inserter", fx, plate_y + 1, drop="north")
        p.add("inserter", fx, plate_y + 4, drop="north")
        if poles and i % 2 == 0:
            p.add("small-electric-pole", fx + 1, plate_y + 4)


def mine_iron_3():
    """16 drills on the iron rows -17..-9 and 24 furnaces south of the iron plate belt; their
    plates take the belt's empty north lane (bus iron lane 450 -> 900/min)."""
    p = stage("mine-iron-3", mine_iron_3)
    belt_y = PLATE_Y + 5
    # The furnaces, west of the ore trunk (x = -25) and east of it. The defence-3 ammo line
    # comes north at x = -28..-27; the mixed belt dives under it and the trunk.
    p.phase = 0
    # (-36,-22) is an old gun turret: that furnace moves to the east end.
    west = [x for x in range(-56, -29, 2) if x != -36]
    east = list(range(-24, -3, 2))
    furnaces_south(p, west + east)
    p.belt([(-59, belt_y), (-30, belt_y)])
    p.add("underground-belt", -29, belt_y, dir="east", ug="input")
    p.add("underground-belt", -24, belt_y, dir="east", ug="output")
    p.belt([(-23, belt_y), (-3, belt_y)])
    # Coal: an inserter takes it off the end of the furnace line's coal belt (-56,-30) onto a
    # feeder that side-loads the north lane of the mixed belt.
    p.add("inserter", -57, COAL_BELT_Y, drop="west")
    p.belt([(-58, COAL_BELT_Y), (-58, belt_y - 1)])
    # Ore: the band's belt side-loads the south lane.
    p.phase = 1
    # Belt on row -13: two free rows (-9, -8) stay between these drills and iron-1's, where
    # a builder can stand.
    drills, end = p.mine_band("iron-ore", -13, -66, -36, flow="west")
    p.route((end[0] - 1, -13), (-57, belt_y + 1), last="north")
    p.wire((-59, -5), (-60, -14))        # iron-1's band poles -> this band
    p.wire((-53, -14), (-55, belt_y - 1))  # this band -> the furnace poles
    p.drills = drills
    return p


def mine_copper_2():
    """Drills on the copper rows -68..-60 and 18 furnaces south of the copper plate belt; their
    plates take the belt's empty north lane (bus copper lane 225 -> 560/min)."""
    p = stage("mine-copper-2", mine_copper_2)
    belt_y = PLATE_Y + 5
    p.phase = 0
    # The copper plate belt flows west from x = 42; ten more tiles at its head.
    p.belt([(52, PLATE_Y), (43, PLATE_Y)])
    xs = list(range(13, 48, 2))
    furnaces_south(p, xs)
    p.add("small-electric-pole", 46, PLATE_Y + 1)   # output inserters east of the line's poles
    # The mixed belt starts at x = 51 (power-5 has a pole at (52,-19)): coal side-loads its
    # north lane at x = 50, ore its south lane at x = 49.
    p.belt([(51, belt_y), (13, belt_y)])
    # Coal off coal-1's branch to the power plant (x = 53, flowing south).
    p.add("inserter", COAL_BRANCH_X - 1, belt_y - 2, drop="west")
    p.belt([(51, belt_y - 2), (50, belt_y - 2), (50, belt_y - 1)])
    p.wire((xs[-2] + 1, belt_y - 1), (COAL_BRANCH_X - 1, belt_y - 3))
    p.phase = 1
    # Three units (x 48..67): the turrets at x 45..46 and 75..76 and the oil plan's coal belt
    # at x = 47 leave no way out of a longer band.
    drills, end = p.mine_band("copper-ore", -64, 48, 70, flow="east")
    p.route((end[0] + 1, -64), (49, belt_y + 1), last="north")
    p.add("small-electric-pole", 51, -60)  # the band's west pole would stand on that coal belt
    p.wire((56, -56), (54, -65))         # copper-1's band poles -> this band
    p.drills = drills
    return p


STONE_DEPOT = (-56, 16)
BRICK_DEPOT = (-58, 11)


def mine_stone_1():
    """8 drills on the stone patch, a stone depot chest for builders (furnaces, walls) and
    4 brick furnaces with a brick depot chest; their coal comes from a chest."""
    p = stage("mine-stone-1", mine_stone_1)
    belt_y = 16
    p.phase = 0
    drills, end = p.mine_band("stone", belt_y, -96, -76, flow="east")
    # Under the defence-4 ammo line (x = -73) and east past the brick furnaces to the depot.
    p.belt([(end[0] + 1, belt_y), (-75, belt_y)])
    p.add("underground-belt", -74, belt_y, dir="east", ug="input")
    p.add("underground-belt", -72, belt_y, dir="east", ug="output")
    p.belt([(-71, belt_y), (STONE_DEPOT[0] - 2, belt_y)])
    p.add("inserter", STONE_DEPOT[0] - 1, belt_y, drop="east")
    p.add("iron-chest", *STONE_DEPOT, bar=8)
    p.add("small-electric-pole", STONE_DEPOT[0] - 1, belt_y - 1)
    # Brick furnaces north of the stone belt (stone by inserter, coal by long-handed inserter
    # from a coal belt south of it), bricks out north onto a belt to their depot.
    p.phase = 1
    for ux in (-70, -65):
        for fx in (ux, ux + 2):
            p.add("stone-furnace", fx, belt_y - 3)
            p.add("inserter", fx, belt_y - 1, drop="north")
            p.add("long-handed-inserter", fx + 1, belt_y - 1, drop="north")
            p.add("inserter", fx, belt_y - 4, drop="north")
        p.add("small-electric-pole", ux + 4, belt_y - 1)
        p.add("small-electric-pole", ux + 4, belt_y - 4)
    p.add("small-electric-pole", -71, belt_y - 1)
    p.belt([(-70, belt_y - 5), (BRICK_DEPOT[0] - 2, belt_y - 5)])
    p.add("inserter", BRICK_DEPOT[0] - 1, belt_y - 5, drop="east")
    p.add("iron-chest", *BRICK_DEPOT)
    # 4 furnaces burn 5.4 coal/min: 400 coal last 74 minutes (refill by hand, see docs/mining.md).
    p.add("iron-chest", -72, belt_y + 1, put={"coal": 400})
    p.add("inserter", -71, belt_y + 1, drop="east")
    p.belt([(-70, belt_y + 1), (-61, belt_y + 1)])
    p.phase = 2
    p.wire((-71, belt_y - 1), (end[0] - 5, belt_y - 1))   # brick furnaces -> the band
    # -> iron-1's band poles, west of the iron rows 0..8 (mine-iron-4 drills them)
    p.wire((-71, belt_y - 4), (-69, 7))
    p.wire((-69, 7), (-69, -2))
    p.wire((-69, -2), (-66, -5))
    p.drills = drills
    return p


def mine_iron_4():
    """Drills on the iron rows 0..8; their belt joins iron-1's belt from behind, so iron-1's
    24 furnaces stay fed while its own drills run dry."""
    p = stage("mine-iron-4", mine_iron_4)
    # Belt on row 5: rows 0..1 stay free between these drills and iron-1's for builders.
    drills, end = p.mine_band("iron-ore", 5, -67, -38, flow="west")
    p.route((end[0] - 1, 5), (-66, -4), last="east")
    p.wire((end[0] - 1, 4), (-66, -5))
    p.drills = drills
    return p


def mine_coal_2():
    """Drills on the free coal rows north of the oil plan's coal drills; their belt joins
    coal-1's belt from behind (coal-1 alone has about 80k ore under it)."""
    p = stage("mine-coal-2", mine_coal_2)
    drills, end = p.mine_band("coal", -53, 34, 50, flow="west", min_ore=6)
    p.route((end[0] - 1, -53), (31, -37), last="east")
    p.wire((end[0], -54), (30, -38))
    p.drills = drills
    return p


STAGES = {"mine-iron-3": mine_iron_3, "mine-copper-2": mine_copper_2, "mine-stone-1": mine_stone_1,
          "mine-iron-4": mine_iron_4, "mine-coal-2": mine_coal_2}

DEPOTS = [{"item": "stone", "chest": [STONE_DEPOT[0] + 0.5, STONE_DEPOT[1] + 0.5],
           "stand": [STONE_DEPOT[0] + 0.5, STONE_DEPOT[1] + 2.5]},
          {"item": "stone-brick", "chest": [BRICK_DEPOT[0] + 0.5, BRICK_DEPOT[1] + 0.5],
           "stand": [BRICK_DEPOT[0] + 0.5, BRICK_DEPOT[1] - 1.5]}]


def ore_report():
    """Ore left on the home patches: under the drills of which plan, and not under any."""
    import json
    from .layout import PLANS
    from .world import World
    w = World()
    claim = {}
    for path in sorted(PLANS.glob("*.json")):
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] == "electric-mining-drill":
                x, y = int(e["x"] - 1.5), int(e["y"] - 1.5)
                for i in range(-1, 4):
                    for j in range(-1, 4):
                        claim.setdefault((x + i, y + j), path.stem)
    total = {}
    for (x, y), (name, amount) in w.ore.items():
        if abs(x) <= 120 and abs(y) <= 120 and name != "crude-oil":
            k = (name, claim.get((x, y), "-"))
            total[k] = total.get(k, 0) + amount
    for (name, plan), amount in sorted(total.items()):
        print(f"{name:12} {plan:16} {amount:9,}")


def main():
    args = sys.argv[1:]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:14} {fn.__doc__.splitlines()[0]}")
        return
    if args[0] == "ore":
        return ore_report()
    for name in (list(STAGES) if args[0] == "all" else [args[0]]):
        plan = STAGES[name]()
        if plan.problems or ("-q" not in args and args[0] != "all"):
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities, drills:", getattr(plan, "drills", 0), plan.bill())
