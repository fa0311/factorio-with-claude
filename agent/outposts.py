"""Ore outposts and the coal fix, generated from code (docs/outposts.md).

  bin/outposts                 list the stages
  bin/outposts STAGE [-q]      generate plans/STAGE.json, print a picture and the bill, check it
  bin/outposts all             generate every stage in order
  bin/outposts check           bin/oil check of every outpost plan against all other plans
  bin/outposts coal            coal demand of all plans (stone vs steel furnaces) against supply
  bin/outposts targets         raw ore for the 90/min factory (bin/ratio, offline)

The outpost is a repeatable block (docs/outposts.md):

    ore patch ── bands of drills ── collector ─┐
                                               v
    coal (from the trunk) ─> steel row  <── plates ── iron row  <── ore
                                │                        │
                                v steel                  v plates (splitter: the steel row first)
    trunk: poles y=-29, coal y=-28 (east), plates y=-27 (west), steel y=-26 (west)
                                │
    gate at the base end (x = 96): plates -> bus lane 59 head (59,-152); steel -> lane 41 (42,-66)

Stage 1 is built today with yellow belts, small poles and stone furnaces; coal-2-east turns
the furnaces into steel furnaces in place (twice the plates from the same rows and inserters,
half the coal per plate). The same trunk rows later carry a straight shuttle railway instead
(docs/outposts.md, trains).

The north-west coal (coal-nw-*) is burnt where it is mined: boilers by the lake beside the
patch, the electricity sent to the base over about 420 tiles of small poles (a coal belt would
be about 750 tiles across the whole base). coal-nw-guard faces the nests near it.

The coal stages (coal-2-*) are steel furnaces in place of every stone furnace of the other
plans: the builder upgrades a stone furnace standing at the same spot (agent/build.py).
"""
import json
import sys

from .power import BOILER_FEED
from .layout import PLANS, Plan

# --- east iron -----------------------------------------------------------------------------

PATCH = (435, -9, 470, 28)
GATE_X = 96            # west end of the trunk (the base end)
POLE_Y, COAL_Y, PLATE_Y, STEEL_Y = -29, -28, -27, -26
IRON_ROW = (370, -14, 12)    # x, y (coal belt row), units of two furnaces: 24 furnaces x 370..429, y -14..-8
STEEL_ROW = (370, -25, 7)    # 14 furnaces x 370..404, y -25..-19
COAL_TAP = (56, -29)         # inserter taking coal off coal-1's belt (55,-29) (flows south)
HOME_POLE = (52, -38)        # a pole that stands (coal-1)
LANE59 = (59, -152)          # head of the second iron lane (north-facing belt): plates arrive here
STEEL_JOIN = (42, -66)       # west-facing belt side-loading the steel lane x = 41 (steel-1, from y = -60)
ORE_X = 430                  # the ore trunk up to the iron row
BAND_Y = {"A": 4, "B": 13, "C": -5, "D": 22}   # belt rows of the drill bands on the patch


def stage(name, fn):
    """A plan that keeps off every other plan's ground, except the coal-2 upgrades (they stand
    on the furnaces of the plans they upgrade, this one's included)."""
    others = {q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("coal-2")}
    return Plan(name, fn.__doc__, reserve=others)


def east_iron_1():
    """East iron, stage 1 (today: yellow belts, small poles, stone furnaces): band A (drills on
    rows 1..7), 24 iron furnaces and 14 steel furnaces beside the patch, the trunk west to the
    gate at x=96 (coal east, plates and steel west), plates to the head of bus lane 59 at
    (59,-152), steel into lane 41 at (42,-66), coal from coal-1's belt at (55,-29)."""
    p = stage("east-iron-1", east_iron_1)
    ix, iy, iu = IRON_ROW
    sx, sy, su = STEEL_ROW
    # Phase 0: the furnace block (it stands first: drills with nowhere to put ore are idle).
    p.phase = 0
    iron = p.furnace_row(ix, iy, iu, ore_from="east", coal_from="east", plates_to="west")
    steel = p.furnace_row(sx, sy, su, ore_from="west", coal_from="west", plates_to="west")
    # Plates leave the iron row west; a splitter gives the steel row its share, the rest goes
    # to the trunk (with the trunk blocked, everything goes to the steel row and back).
    out = iron["plates"]
    p.add("transport-belt", out[0] - 1, out[1], dir="west")
    p.add("splitter", out[0] - 2, out[1] - 1, dir="west")
    p.route((out[0] - 3, out[1] - 1), (steel["ore"][0] - 1, steel["ore"][1]), last="east")
    # Coal: through the steel row (west to east), then on to the iron row's east end.
    p.route((sx + su * 5, sy), (ix + iu * 5, iy), last="west")
    # Phase 1: the trunk, west to the gate. Poles first: the belts find their way around them.
    p.phase = 1
    p.wire(HOME_POLE, (COAL_TAP[0], COAL_TAP[1] - 1))
    p.wire((COAL_TAP[0], COAL_TAP[1] - 1), (GATE_X, POLE_Y))
    p.poles([(GATE_X, POLE_Y), (ix - 4, POLE_Y)])
    p.wire((ix - 4, POLE_Y), (sx - 1, sy + 2))
    p.wire((ix - 4, POLE_Y), (ix - 1, iy + 2))
    p.route((steel["plates"][0] - 1, steel["plates"][1]), (ix - 8, STEEL_Y), last="west")
    p.belt([(ix - 9, STEEL_Y), (GATE_X, STEEL_Y)])
    p.route((out[0] - 3, out[1]), (ix - 8, PLATE_Y), last="west")
    p.belt([(ix - 9, PLATE_Y), (GATE_X, PLATE_Y)])
    # Coal comes the other way and turns down into the steel row's coal belt.
    # Two inserters (about 50/min each): 38 furnaces burn 51/min while all work.
    p.add("inserter", *COAL_TAP, drop="east")
    p.add("inserter", COAL_TAP[0], COAL_TAP[1] + 1, drop="east")
    p.add("transport-belt", COAL_TAP[0] + 1, COAL_TAP[1] + 1, dir="north")
    p.route((COAL_TAP[0] + 1, COAL_TAP[1]), (GATE_X, COAL_Y), last="east")
    p.belt([(GATE_X + 1, COAL_Y), (ix - 11, COAL_Y)])
    p.route((ix - 10, COAL_Y), (sx - 1, sy), last="east")
    # Phase 2: plates and steel from the gate to the bus.
    p.phase = 2
    p.route((GATE_X - 1, PLATE_Y), (LANE59[0] + 1, LANE59[1]), last="west")
    p.add("transport-belt", *LANE59, dir="north")
    # Trees standing on ore: bin/build counts the ore as an obstacle there (see docs/outposts.md).
    snag = {t for t in p.world.wild if t in p.world.ore}
    p.route((GATE_X - 1, STEEL_Y), STEEL_JOIN, last="west", avoid=snag)
    # Phase 3: band A and its ore to the iron row.
    p.phase = 3
    drills, end = p.mine_band("iron-ore", BAND_Y["A"], PATCH[0], PATCH[2], flow="west")
    # The ore trunk starts at (430,6) going north. Band A side-loads its east lane at (430,4),
    # band B (east-iron-2) its west lane at (430,5): each lane takes 450/min, the belt 900.
    p.belt([(end[0] - 1, end[1]), (ORE_X + 1, end[1])])
    p.belt([(ORE_X, end[1] + 2), (ORE_X, end[1] + 1)])
    p.route((ORE_X, end[1]), (ix + iu * 5, iy + 1), last="west")
    p.wire((ix + iu * 5 - 1, iy + 2), (end[0] - 1, end[1] - 1))
    p.drills = drills
    return p


def east_iron_band(name, band):
    def fn():
        p = stage(name, fn)
        p.description = (f"East iron: drills of band {band} (belt row {BAND_Y[band]}), their ore "
                       f"side-loading the west lane of the ore trunk at (430,5). "
                       f"Build after coal-2-east (the steel furnaces take 900 ore/min).")
        drills, end = p.mine_band("iron-ore", BAND_Y[band], PATCH[0], PATCH[2], flow="west")
        # Side-load the west lane of the ore trunk at (430,5) (band A has the east lane).
        p.route((end[0] - 1, end[1]), (ORE_X - 1, BAND_Y["A"] + 1), last="east")
        p.wire((end[0] - 1, end[1] - 1), (ORE_X - 1, BAND_Y["A"] - 1))
        p.drills = drills
        return p
    fn.__doc__ = f"East iron band {band}"
    return fn


# --- coal: steel furnaces in place of stone ones --------------------------------------------

COAL_GROUPS = {
    "coal-2-iron": ["iron-1", "iron-2", "mine-iron-3"],
    "coal-2-copper": ["copper-1", "mine-copper-2"],
    "coal-2-rest": ["steel-1", "brick-1", "mine-stone-1"],
    "coal-2-east": ["east-iron-1"],
}


def upgrade(name, sources):
    def fn():
        p = Plan(name, f"Steel furnaces in place of the stone furnaces of {', '.join(sources)}: "
                       f"half the coal per plate, twice the speed (the builder upgrades in place).")
        n = 0
        for src in sources:
            path = PLANS / f"{src}.json"
            if not path.exists():
                p.problems.append(f"{src}.json is missing")
                continue
            for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
                if e["item"] == "stone-furnace":
                    p.add("steel-furnace", int(e["x"] - 1), int(e["y"] - 1), replace=True)
                    n += 1
        p.drills = n
        return p
    fn.__doc__ = f"steel furnaces over {', '.join(sources)}"
    return fn


STAGES = {"east-iron-1": east_iron_1,
          **{k: upgrade(k, v) for k, v in COAL_GROUPS.items()},
          "east-iron-2": east_iron_band("east-iron-2", "B")}



# --- north-west coal: a power plant on the coal --------------------------------------------

NW_PATCH = (-424, -384, -389, -353)
NW_COLLECT_X = -388   # the bands' coal goes north on this column...
NW_TRUNK_X = -386     # ...turns east at y = -414 and comes south past the boilers on this one
NW_TURN_Y = -414
NW_TOP = -411         # top row of the first boiler; one boiler every four rows
NW_BANDS = {"coal-nw-1": -380, "coal-nw-2": -371}
NW_BOILERS = {"coal-nw-1": range(0, 10), "coal-nw-2": range(10, 20)}
NW_LINE = [(-366, -415), (-180, -415), (-180, -200), (-100, -200)]   # poles to the base
NW_BASE_POLE = (-31, -139)    # a pole that stands (bands, north-west)


NOT_IN_THE_WAY = ("entity-ghost", "item-request-proxy")   # crew.lua: a ghost never blocks a build


def regenerable(p):
    """Let a FluidPlan be laid again over its own standing (or destroyed) last version.
    Ghosts are not in the way: the crew builds over them (lua/modules/crew.lua), and a plant that
    was overrun is all ghosts. FluidPlan._foreign marks every pipe, boiler and engine on the map
    as a pipe of unknown fluid, our own standing pieces too, so no pipe of ours could reach our
    own boilers' ports again (coal-nw-1: "no water pipe ... to (-384, -412)"): those marks go
    where the last version of this plan stands (layout.Plan.ignore)."""
    p.ignore.update(t for t, n in p.world.solid.items() if n in NOT_IN_THE_WAY)
    mine = set(p.ignore)
    # The map's box of a piece can be a tile off the plan's footprint (power2-nw-3's offshore
    # pump also covers (-423, -384), beside its first pipe): a tile next to one of our own
    # pieces holding that same piece is ours too.
    path = PLANS / f"{p.name}.json"
    if path.exists():
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            for x, y in p.footprint(e):
                mine.update(c for c in ((x + i, y + j) for i in (-1, 0, 1) for j in (-1, 0, 1))
                            if p.world.solid.get(c) == e["item"])
    for t in [t for t, v in p.pipe.items() if t in mine and v == ("?", "pipe", "north")]:
        del p.pipe[t]
    return p


def keep_old_pipes(name, cost=0.5):
    """A `penalty` for FluidPlan.connect: every tile off the pipes of this plan's last version
    costs a little more, so a plan generated again keeps the pipe run that stands (power2-nw-3
    otherwise found another run of the same length from its pump)."""
    path = PLANS / f"{name}.json"
    old = set()
    if path.exists():
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] in ("pipe", "pipe-to-ground"):
                old.add((int(e["x"] // 1), int(e["y"] // 1)))
    return lambda t: 0 if t in old else cost


def poles_sharing(p, points, item="small-electric-pole"):
    """Plan.poles, where a pole another plan lays on the same tile is not in the way (it is
    the same pole: robots-ring-02 shares coal-nw-1's line, and Plan.poles stepped every pole
    beside it back a tile)."""
    shared = {t: v for t, v in p.reserved.items() if v[1] == item}
    for t in shared:
        del p.reserved[t]
    try:
        p.poles(points, item=item)
    finally:
        p.reserved.update(shared)


def nw_stage(name):
    from .oil import FluidPlan, offshore_spots, register_sizes
    register_sizes(["boiler", "steam-engine", "offshore-pump", "pipe", "pipe-to-ground", "electric-mining-drill"])
    first = name == "coal-nw-1"
    doc = ("North-west coal, stage 1: drills on the patch's band y=-380, the coal north and back south past "
           "a column of 10 boilers and 20 steam engines east of the patch (18 MW), an offshore pump on the "
           "lake west of the patch, and a pole line about 420 tiles to the base's north-west poles."
           if first else
           "North-west coal, stage 2: the band y=-371 and 10 more boilers / 20 engines on the same pump "
           "and trunk (36 MW in all).")
    others = {q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("coal-2") and q.stem != name}
    p = regenerable(FluidPlan(name, doc, reserve=others))
    tx = NW_TRUNK_X
    if first:
        # The trunk: collector north, across, and south past every boiler of both stages.
        p.phase = 0
        last_boiler = NW_TOP + 4 * (max(NW_BOILERS["coal-nw-2"])) + 2
        p.belt([(NW_COLLECT_X, NW_BANDS["coal-nw-2"] + 2), (NW_COLLECT_X, NW_TURN_Y),
                (tx, NW_TURN_Y), (tx, last_boiler + 1)])
    for i in NW_BOILERS[name]:
        top = NW_TOP + 4 * i
        p.phase = 1 + i
        if p.machine("boiler", tx + 2, top, dir="east") is None:
            continue
        p.machine("steam-engine", tx + 4, top, dir="east")
        p.machine("steam-engine", tx + 9, top, dir="east")
        # agent/power.py: a dry plant starts again. `replace`: the builder mines an electric
        # inserter standing there and puts this one down (a burner inserter is no tier of it,
        # so without it the spot counts as blocked and the plan, or the piece, is never built).
        p.add(BOILER_FEED, tx + 1, top + 1, drop="east", replace=True)
        if i < 19:
            p.lay_pipe((tx + 2, top + 3), "water")
        for x in (tx + 1, tx + 8):
            p.add("small-electric-pole", x, top + 3)
    p.phase = 30
    drills, end = p.mine_band("coal", NW_BANDS[name], NW_PATCH[0], NW_PATCH[2], flow="east", min_ore=10)
    # Side-load the collector (north-flowing) from the west.
    p.belt([(end[0] + 1, end[1]), (NW_COLLECT_X - 1, end[1])])
    p.wire((end[0], end[1] - 1), (tx + 1, NW_TOP + 3))
    if first:
        # Water: the pump on the lake west of the patch, a pipe to the top boiler's north port.
        top_port = (tx + 2, NW_TOP - 1)
        for land, d, back in offshore_spots(p, (-420, -400))[:1]:
            p.machine("offshore-pump", *land, dir=d)
            p.connect((back, d), {top_port: "south"}, "water", margin=40, penalty=keep_old_pipes(name))
        # The pole line to the base.
        p.phase = 31
        p.wire((tx + 8, NW_TOP + 3), NW_LINE[0])
        poles_sharing(p, NW_LINE)
        p.wire(NW_LINE[-1], NW_BASE_POLE)
    p.drills = drills
    return p


STAGES.update({"coal-nw-1": lambda: nw_stage("coal-nw-1"), "coal-nw-2": lambda: nw_stage("coal-nw-2")})
STAGES["coal-nw-1"].__doc__ = "NW coal: band y=-380, 10 boilers / 20 engines on the coal, pole line to the base"
STAGES["coal-nw-2"].__doc__ = "NW coal: band y=-371, 10 more boilers / 20 engines (36 MW in all)"

# --- numbers -------------------------------------------------------------------------------

BOILER = 27.0          # coal/min at 1.8 MW
FURNACE = 1.35         # coal/min while working (stone and steel alike, 90 kW)


def coal_report():
    """Coal at full load of every plan, with stone furnaces as planned and with coal-2."""
    counts = {}
    upgraded = set()
    for path in sorted(PLANS.glob("*.json")):
        ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        if path.stem.startswith("coal-2"):
            upgraded |= {(e["x"], e["y"]) for e in ents}
            continue
        for e in ents:
            counts.setdefault(e["item"], []).append((path.stem, e["x"], e["y"]))
    stone = counts.get("stone-furnace", [])
    steel = counts.get("steel-furnace", [])
    boilers = len(counts.get("boiler", []))
    efurn = len(counts.get("electric-furnace", []))
    up = sum(1 for _, x, y in stone if (x, y) in upgraded)
    base = boilers * BOILER + (len(stone) + len(steel)) * FURNACE
    # A stone furnace makes 18.75 plates/min, a steel furnace 37.5: the same plates cost half.
    after = base - up * FURNACE / 2
    print(f"boilers {boilers} x {BOILER:.0f} = {boilers * BOILER:.0f}/min")
    print(f"furnaces: stone {len(stone)}, steel {len(steel)} -> {(len(stone) + len(steel)) * FURNACE:.0f}/min at full")
    print(f"electric furnaces {efurn} = {efurn * 0.186:.1f} MW = {efurn * 0.186 / 1.8 * BOILER:.0f} coal/min at the boilers"
          f" (as steel furnaces, same speed: {efurn * FURNACE:.0f}/min; not in the total)")
    print(f"total {base:.0f}/min; with the coal-2 upgrades ({up} furnaces, same plates) {after:.0f}/min")
    print("supply: coal-1 11 + power-4 5 drills = 480/min; usable stock about 96,000 "
          f"-> {96000 / base / 60:.1f} h now, {96000 / after / 60:.1f} h after coal-2")


def main():
    args = sys.argv[1:]
    quiet = "-q" in args
    args = [a for a in args if a != "-q"]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:14} {(fn.__doc__ or '').splitlines()[0]}")
        return
    if args[0] == "coal":
        return coal_report()
    if args[0] == "targets":
        import subprocess
        from .paths import ROOT
        subprocess.run([str(ROOT / "bin" / "ratio"), "need", "red=90/min", "green=90/min", "blue=90/min",
                        "purple=90/min", "yellow=90/min", "military-science-pack=90/min",
                        "rocket-part=72/12min", "satellite=1/12min", "--furnace", "steel", "--oil", "advanced",
                        "--offline"])
        return
    from .oil import check
    if args[0] == "check":
        names = [n for n in STAGES if (PLANS / f"{n}.json").exists()] + \
                [g for g in GUARDS if (PLANS / f"{g}.json").exists()]
        sys.exit(1 if check(names) else 0)
    if args[0] == "guard":
        return guard_plan(quiet)
    for name in (list(STAGES) if args[0] == "all" else [args[0]]):
        plan = STAGES[name]()
        if plan.problems:
            print(plan.draw())
            raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(plan.problems))
        if not quiet and args[0] != "all":
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities, drills/furnaces:", getattr(plan, "drills", 0), plan.bill())
    if args[0] == "all":
        guard_plan(quiet=True)


GUARDS = {"east-iron-guard": (("east-iron-1", "east-iron-2"), lambda b: b[0] > 300),
          "coal-nw-guard": (("coal-nw-1", "coal-nw-2"), lambda b: b[0] < -300)}


def guard_plan(quiet=False):
    for name in GUARDS:
        guard_one(name, quiet)


def guard_one(gname, quiet=False):
    """Turret groups for an outpost site (agent/defense.py `guard`)."""
    from . import defense
    defense.register_sizes()
    plans, keep = GUARDS[gname]
    names = [n for n in plans if (PLANS / f"{n}.json").exists()]
    boxes = []
    for n in names:
        ents = json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"]
        boxes += [b for b in defense.merge(defense.polluters(ents)) if keep(b)]
    box = defense.merge(boxes, link=1e9)
    every = defense.all_polluter_boxes()
    known = defense.turret_spots(skip={gname})
    p, meta = defense.guard(gname, box, every, known,
                            description=f"Guard for the outpost ({', '.join(names)}):")
    meta.update({"site": names, "order": 20})
    if p.problems:
        print(p.draw())
        raise SystemExit(f"{gname}: " + "; ".join(p.problems))
    if not p.entities:
        print(f"{gname}: nothing to face:", meta)
        return
    path = defense.save(p, meta)
    if not quiet:
        print(p.draw())
    print(path, len(p.entities), "entities", p.bill(), meta.get("facing"), meta.get("notes"))
