"""Chemical (blue) science at 30 packs/min: five bus bands north of the labs.

  bin/blue                 list the plans
  bin/blue all [-q]        generate every plans/blue-*.json in order, draw, check
  bin/blue balance         every lane: made against used per minute (static and simulated)
  bin/blue check           overlaps, power (agent.oil.check) for all blue plans
  bin/blue needs           research and electric load of each plan (one small read-only query each)

The bus of base.factory() is continued, not regenerated: the lanes and their heads are read
from the plan files (factory, oil, smelting), and each band is its own plan so it can be built
as soon as its research is done. See docs/blue.md.

  band top  plan          row                                   new lane
  -149      blue-pipe     2 x pipe                              x = 47
  -161      blue-cable    4 x copper cable (for red circuits)   x = 50
  -173      blue-engine   7 x engine unit                       x = 53
  -185      blue-circuit  6 x advanced circuit                  x = 56
  -197      blue-pack     8 x chemical science pack             none: the packs leave west
            blue-labs     third pack belt (S1) of both lab rows, fed from the west
"""
import copy
import json
import sys

from .layout import PLANS, Bus, Plan

FE, CU, GEAR, CABLE, CHIP = "iron-plate", "copper-plate", "iron-gear-wheel", "copper-cable", "electronic-circuit"
PLASTIC, SULFUR, STEEL, BRICK = "plastic-bar", "sulfur", "steel-plate", "stone-brick"
PIPE, ENGINE, RED_CHIP, BLUE = "pipe", "engine-unit", "advanced-circuit", "chemical-science-pack"
RED, GREEN = "automation-science-pack", "logistic-science-pack"
AM1, AM2 = "assembling-machine-1", "assembling-machine-2"

# The bus as base.factory() and the other agents lay it: item -> lane x.
LANES = {FE: 8, CU: 11, GEAR: 14, CABLE: 17, CHIP: 20, "inserter": 23, "transport-belt": 26,
         RED: 29, GREEN: 32, PLASTIC: 35, SULFUR: 38, STEEL: 41, BRICK: 44}
BUS_X, BUS_TOP, ROW_EAST = 8, -41, 4
FIRST_BAND = 9          # nine bands stand (gears .. second lab row): ours start at top -149
FIRST_LANE = 47         # our product lanes: 47, 50, 53, 56 (59 stays free)
LANE_START = -142       # where a lane nobody has laid yet (steel, bricks) is taken to begin
OLD_CABLE = CABLE + "@17"

# rows: (plan, recipe, machines, inputs by belt, machine). Counts are by inserter throughput
# (plain 0.84/s on N1/S1, long-handed 1.2/s on N2/S2), see balance().
ROWS = [
    ("blue-pipe", PIPE, 2, {"N1": FE}, AM1),
    ("blue-cable", CABLE, 4, {"N1": CU}, AM1),
    ("blue-engine", ENGINE, 7, {"N1": PIPE, "N2": STEEL, "S2": GEAR}, AM2),
    ("blue-circuit", RED_CHIP, 6, {"N1": CABLE, "N2": PLASTIC, "S2": CHIP}, AM2),
    ("blue-pack", BLUE, 8, {"N1": RED_CHIP, "N2": ENGINE, "S2": SULFUR}, AM2),
]
NAMES = ["blue-labs"] + [r[0] for r in ROWS]
DOC = {
    "blue-labs": "Third pack belt of the labs: an inserter per lab from belt S1, both rows fed from the west.",
    "blue-pipe": "Band -149: 2 machines make pipes from the iron lane; new lane x = 47.",
    "blue-cable": "Band -161: 4 machines make copper cable for the advanced circuits; new lane x = 50.",
    "blue-engine": "Band -173: 7 assembling machines 2 make engine units (pipes, steel, gears); new lane x = 53.",
    "blue-circuit": "Band -185: 6 assembling machines 2 make advanced circuits (cable, plastic, circuits); new lane x = 56.",
    "blue-pack": "Band -197: 8 assembling machines 2 make chemical science packs; the packs run west and south to the labs.",
}


# agent/late.py builds on our lanes and on our pack column (purple-*, yellow-*, late2-*): its
# plans are regenerated after ours. Read as "others" they pushed every lane head to their own
# north end (our rows lost the belts between) and held the ground of a column we had to move.
LATER = ("purple-", "yellow-", "late2-")


def others(later=False):
    """Plan files that are not ours; without those of the generators that come after us."""
    return sorted(q for q in PLANS.glob("*.json") if not q.stem.startswith("blue-")
                  and (later or not q.stem.startswith(LATER)))


def lane_heads():
    """x -> row of the next free tile north, from the north-running belts in other plans."""
    top = {}
    for q in others():
        for e in json.loads(q.read_text(encoding="utf-8"))["entities"]:
            if e.get("dir") != "north" or e["item"] not in ("transport-belt", "underground-belt", "splitter"):
                continue
            y = round(e["y"] - 0.5)
            xs = [round(e["x"] - 1), round(e["x"])] if e["item"] == "splitter" else [round(e["x"] - 0.5)]
            for x in xs:
                top[x] = min(top.get(x, 0), y)
    return {x: top[x] - 1 if x in top else LANE_START for x in LANES.values()}


def lab_rows():
    """[(top row, west tile, number of labs)] of the lab bands in the factory plan, north first."""
    bands = {}
    for e in json.loads((PLANS / "factory.json").read_text(encoding="utf-8"))["entities"]:
        if e["item"] == "lab":
            bands.setdefault(round(e["y"] - 1.5) - 3, []).append(round(e["x"] - 1.5))
    return [(top, min(xs), len(xs)) for top, xs in sorted(bands.items())]


def over_stale(p, x, y):
    """{"replace": True} for a tile where a belt piece stands that no plan lays any more (the
    pack column that stood at x = -21 until the lab rows grew west over it): the builder takes
    the piece away and places ours. Anything else that stands is a problem, as always."""
    stale = p.world.solid.get((x, y)) in ("transport-belt", "underground-belt", "splitter") and (x, y) not in p.reserved
    return {"replace": True} if stale else {}


def new_plan(name, done, bus):
    """A plan that keeps off every other agent's plans and our earlier ones; every lane column
    stays free north of its head (the lanes of later bands and of other agents run there)."""
    p = Plan(name, DOC[name], reserve=[q.stem for q in others()] + done)
    for x, head in bus.lanes.values():
        p.held.update((x, y) for y in range(head - Bus.FAR, head + 1))
    bus.p = p
    return p


def band_poles(bus, y):
    p = bus.p
    for lx, _ in bus.lanes.values():
        p.add("small-electric-pole", lx - 1, y + 4)
    p.add("small-electric-pole", min(l[0] for l in bus.lanes.values()) - 1, y - 2)


def pack_column(labs):
    """The column the packs come south in: two tiles west of the widest row."""
    blue_x = ROW_EAST - 3 * ROWS[-1][2] + 1
    return min([blue_x] + [x for _, x, _ in labs]) - 2


def generate(save=True):
    """Lay out all plans in build order. Returns them; with `save` each is written before the
    next is laid out (a later plan keeps off the earlier files)."""
    heads = lane_heads()
    labs = lab_rows()
    cx = pack_column(labs)
    north_lab = labs[0][0]                 # top of the northern lab row
    split_y = north_lab + 6                # the splitter sits one row above that row's S1 belt
    bus = Bus(None, BUS_X, top=BUS_TOP, row_east=ROW_EAST)
    bus.next_x, bus.bands = FIRST_LANE, FIRST_BAND
    bus.lanes = {item: [x, heads[x]] for item, x in LANES.items()}
    plans, done = [], []

    def finish(p):
        if p.problems:
            print(p.draw())
            raise SystemExit(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        if save:
            p.save()
        plans.append(p)
        done.append(p.name)

    # --- the labs' third belt: no research needed, can be built first
    p = new_plan("blue-labs", done, bus)
    p.add("transport-belt", cx, split_y - 1, dir="south")
    p.add("splitter", cx, split_y, dir="south")
    for k, (top, x, n) in enumerate(labs):
        s1 = top + 7
        east = x + 3 * n - 1
        for i in range(n):
            p.add("inserter", x + 3 * i, top + 6, drop="north", **over_stale(p, x + 3 * i, top + 6))
            p.add("small-electric-pole", x + 3 * i + 2, top + 6, **over_stale(p, x + 3 * i + 2, top + 6))
        if k == 0:
            p.belt([(cx + 1, s1), (east, s1)])                    # the splitter's east half
        else:
            p.belt([(cx, split_y + 1), (cx, s1), (east, s1)])     # its west half goes on south
    finish(p)

    # --- the bands
    for name, recipe, n, inputs, machine in ROWS:
        p = new_plan(name, done, bus)
        if recipe == BLUE:
            y = bus.top - bus.BAND * bus.bands
            bus.bands += 1
            p.phase = bus.bands
            lanes = {lane: ("in", item) for lane, item in inputs.items()}
            lanes["S1"] = ("out", BLUE)
            row = p.machine_row(ROW_EAST - 3 * n + 1, y, n, machine, recipe, lanes)
            for lane, item in inputs.items():
                bus.tap(item, row.lanes[lane][0], row)
            line = row.lanes["S1"][0]
            p.belt([(row.x + row.width - 1, line), (cx, line), (cx, split_y - 2)])   # west, then south
            band_poles(bus, y)
        elif recipe == CABLE:
            old = bus.lanes[CABLE]
            bus.row(recipe, n, inputs, recipe, machine=machine, stock=0)
            bus.lanes[OLD_CABLE] = old     # x = 17 keeps feeding the circuit row only
        else:
            bus.row(recipe, n, inputs, recipe, machine=machine, stock=0)
        finish(p)
    return plans, bus


# ---------------------------------------------------------------- balance

SUPPLY = {STEEL: 30.0, PLASTIC: 90.0, SULFUR: 15.0}   # per minute; what the other agents' lanes are sized for


def balance(args=()):
    """Made against used on every lane, at red/green/blue 30 per minute."""
    from . import ratio
    g = ratio.Game(ratio.load(offline=True), machine=AM2)
    # The second cable row and its only user get their own item name: two lanes, one item.
    g.recipes = dict(g.recipes)
    cable2 = CABLE + "@50"
    r = copy.deepcopy(g.recipes[CABLE])
    r["products"][0][0] = cable2
    g.recipes[cable2] = r
    r = copy.deepcopy(g.recipes[RED_CHIP])
    for ing in r["ingredients"]:
        if ing[0] == CABLE:
            ing[0] = cable2
    g.recipes[RED_CHIP] = r
    rows, supply, notes = ratio.read_plan(g, PLANS / "factory.json")
    supply = {k: v for k, v in supply.items()}
    for item, v in SUPPLY.items():
        supply[item] = v / 60
    for a in args:
        if "=" in a:
            k, v = a.split("=")
            supply[k] = float(v.split("/")[0]) / 60
    for row in rows:
        if row["machine"] == "lab":
            row["inputs"]["S1"] = BLUE
    for name, recipe, n, inputs, machine in ROWS:
        rec = cable2 if recipe == CABLE else recipe
        ins = {s: (cable2 if recipe == RED_CHIP and i == CABLE else i) for s, i in inputs.items()}
        rows.append({"recipe": rec, "n": n, "machine": machine, "inputs": ins,
                     "output": g.recipes[rec]["products"][0][0], "mixed": False, "plan": name})
    unit = g.unit_seconds([RED, GREEN, BLUE])[0]
    sim = ratio.simulate(g, rows, supply, lab_unit=lambda row: unit)

    # Static: what 30/min of each pack asks of every lane, against what its row can make.
    cap, makes = {}, {}
    for k, row in enumerate(rows):
        if row["machine"] == "lab":
            continue
        out = row["output"]
        cap[out] = sim["caps"][k] * g.product(row["recipe"], out) * 60
        makes[out] = row
    need = {RED: 30.0, GREEN: 30.0, BLUE: 30.0}
    order = [r["output"] for r in rows if r["machine"] != "lab"]
    for _ in range(len(order)):          # a few passes: products before their ingredients
        use = {}
        for out in order:
            row = makes[out]
            crafts = need.get(out, 0) / g.product(row["recipe"], out)
            for item, a in g.solids(row["recipe"]):
                use[item] = use.get(item, 0) + crafts * a
        for item, v in use.items():
            need[item] = v
    xs = dict(LANES)
    xs.update({PIPE: 47, cable2: 50, ENGINE: 53, RED_CHIP: 56, BLUE: "west"})
    print(f"(inserters near {g.ins_rate['N1']:.2f}/s, long {g.ins_rate['N2']:.2f}/s; labs {unit:.1f} s/unit)")
    for n in notes:
        print("supply:", n)
    print(f"\n{'lane':26s} {'x':>5s} {'can make':>9s} {'used':>7s} {'spare':>7s}  simulated  row")
    made = {}
    for k, row in enumerate(rows):
        if row["machine"] != "lab":
            made[row["output"]] = sim["rate"][k] * g.product(row["recipe"], row["output"]) * 60
    for item in list(supply) + order:
        if item not in xs:
            continue
        can = supply[item] * 60 if item in supply else cap[item]
        used = need.get(item, 0)
        row = makes.get(item)
        what = (f"{row['n']} x {row['machine'].replace('assembling-machine-', 'AM')}, limit: {row.get('limit', '')}"
                if row else "source lane")
        simd = f"{made[item]:8.1f}" if item in made else "        "
        flag = "  SHORT" if used > can + 0.01 else ""
        print(f"{item:26s} {str(xs[item]):>5s} {can:9.1f} {used:7.1f} {can - used:7.1f}  {simd}   {what}{flag}")
    labs = [k for k, r in enumerate(rows) if r["machine"] == "lab"]
    units = sum(sim["rate"][k] for k in labs) * 60
    print(f"\nresearch (simulated): {units:.1f} units/min; the {sum(rows[k]['n'] for k in labs)} labs could do "
          f"{sum(sim['caps'][k] for k in labs) * 60:.1f}")
    for b in sim["bottlenecks"]:
        print("  bottleneck:", b)
    for w in sim["warnings"]:
        print("  held back:", w)


# ---------------------------------------------------------------- command

def main():
    args = sys.argv[1:]
    if not args:
        for name in NAMES:
            print(f"{name:13} {DOC[name]}")
        return
    if args[0] == "balance":
        return balance(args[1:])
    if args[0] == "check":
        from . import oil
        sys.exit(1 if oil.check(NAMES) else 0)
    if args[0] == "needs":
        from . import oil
        for name in NAMES:
            rows, load = oil.needs(name)
            missing = sorted({str(t) for _, t, ok in rows if not ok})
            print(f"{name:13} {load:5.0f} kW   needs: {', '.join(missing) or 'nothing (can be built now)'}")
        return
    want = NAMES if args[0] == "all" else [args[0]]
    plans, bus = generate()
    for p in plans:
        if p.name in want:
            if "-q" not in args:
                print(p.draw())
            print(PLANS / f"{p.name}.json", len(p.entities), "entities:", p.bill())
    print("lane heads (x, next free row north):",
          ", ".join(f"{i} {x},{h}" for i, (x, h) in sorted(bus.lanes.items(), key=lambda kv: kv[1][0])))
    print("next free lane x:", bus.next_x, " next band top:", bus.top - bus.BAND * bus.bands)
