"""Factory v2: every science pack at 90 a minute, from repeatable blocks (docs/scale.md).

  bin/scale numbers [SPM]     machines, belts, raw input, power, labs at each technology level
  bin/scale blocks            the blocks of the site: ground, inputs, outputs, research, power
  bin/scale plans [-q]        generate plans/v2-*.json and check them (-q: no drawings)
  bin/scale check             check the saved v2 plans against every other plan
  bin/scale budget            iron cost of each v2 plan
  bin/scale grid              the rail grid: cells, corridors, station strip; totals at 90, 300, 1000/min

Recipes come from runtime/world.db (bin/world static), machine and inserter numbers from
runtime/ratio-cache.json (bin/ratio fetch); module and beacon numbers were read from the game's
prototypes on 2026-12-19 and are constants here. Nothing in this file talks to the game except
`check`, which uses the read-only checkers of agent/oil.py.
"""
import json
import math
import sqlite3
import sys

from .paths import ROOT

DB = ROOT / "runtime" / "world.db"
CACHE = ROOT / "runtime" / "ratio-cache.json"

PACKS = ["automation-science-pack", "logistic-science-pack", "military-science-pack",
         "chemical-science-pack", "production-science-pack", "utility-science-pack",
         "space-science-pack"]
SHORT = {"automation-science-pack": "red", "logistic-science-pack": "green",
         "military-science-pack": "military", "chemical-science-pack": "blue",
         "production-science-pack": "purple", "utility-science-pack": "yellow",
         "space-science-pack": "space"}
RAW = {"iron-ore", "copper-ore", "stone", "coal", "crude-oil", "water", "steam"}
OIL = ("heavy-oil", "light-oil", "petroleum-gas")
RECIPE_FOR = {"solid-fuel": "solid-fuel-from-light-oil"}
SPACE_PER_LAUNCH = 1000   # space science packs per satellite (docs/rocket.md)
ROCKET_PARTS = 100

# Read from the game's prototypes (2.1.25): module effects, beacon, which recipes take productivity.
MODULE = {"productivity-module": (0.04, -0.05, 0.4), "productivity-module-2": (0.06, -0.10, 0.6),
          "productivity-module-3": (0.10, -0.15, 0.8),          # (productivity, speed, consumption)
          "speed-module": (0, 0.2, 0.5), "speed-module-2": (0, 0.3, 0.6), "speed-module-3": (0, 0.5, 0.7)}
BEACON = {"effectivity": 1.5, "slots": 2, "watts": 480000}
BEACON_PROFILE = lambda n: 1 / math.sqrt(n) if n else 0     # the game's table is 1/sqrt(n)
NO_PRODUCTIVITY = {"rail", "satellite", "electric-furnace", "productivity-module", "inserter", "transport-belt",
                   "piercing-rounds-magazine", "grenade", "stone-wall", "firearm-magazine", "pipe",
                   "solar-panel", "accumulator", "radar"}
SLOTS = {"assembling-machine-1": 0, "assembling-machine-2": 2, "assembling-machine-3": 4, "chemical-plant": 3,
         "oil-refinery": 3, "electric-furnace": 2, "rocket-silo": 4, "lab": 2, "stone-furnace": 0, "steel-furnace": 0}
INSERTER_WATTS = {"inserter": 14700, "long-handed-inserter": 21000, "fast-inserter": 58800, "bulk-inserter": 168000}

# Technology levels. `prod` says which recipes get productivity modules ("all", or a set of
# recipe names; "labs" and the silo are separate keys); `beacons` is how many beacons reach each
# machine (two speed-module 3 each).
END = {"automation-science-pack", "logistic-science-pack", "military-science-pack", "chemical-science-pack",
       "production-science-pack", "utility-science-pack", "rocket-part", "processing-unit", "low-density-structure",
       "rocket-fuel", "advanced-circuit", "flying-robot-frame", "electric-engine-unit", "engine-unit"}
LEVELS = {
    "A": {"label": "today + fast-inserter: assembler 2, steel furnace, no modules",
          "assembler": "assembling-machine-2", "furnace": "steel-furnace", "module": None, "prod": set(),
          "beacons": 0, "lab_speed": 0.0, "lab_module": None, "mining": 0.0, "belt": "fast-transport-belt"},
    "B": {"label": "green: A + research-speed 1-2 and productivity-module 1 in the labs only",
          "assembler": "assembling-machine-2", "furnace": "steel-furnace", "module": None, "prod": set(),
          "beacons": 0, "lab_speed": 0.5, "lab_module": "productivity-module", "mining": 0.1,
          "belt": "fast-transport-belt"},
    "C": {"label": "purple: assembler 3; productivity-module 3 in labs, silo, packs and the costly intermediates; "
                   "research-speed 1-5",
          "assembler": "assembling-machine-3", "furnace": "steel-furnace", "module": "productivity-module-3",
          "prod": END, "beacons": 0, "lab_speed": 1.9, "lab_module": "productivity-module-3", "mining": 0.3,
          "belt": "express-transport-belt"},
    "D": {"label": "C with productivity-module 3 in every machine that takes it, electric furnaces, "
                   "8 beacons (2x speed-module 3) on each, research-speed 6",
          "assembler": "assembling-machine-3", "furnace": "electric-furnace", "module": "productivity-module-3",
          "prod": "all", "beacons": 8, "lab_speed": 2.5, "lab_module": "productivity-module-3", "mining": 0.3,
          "belt": "express-transport-belt"},
}
# Research-speed bonuses are the usual +20/30/40/50/50/60 %: an assumption until the first is
# researched (the tech table only says "laboratory-speed").


# ---------------------------------------------------------------- game data

class Data:
    def __init__(self):
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        self.recipes = {}
        for name, cat, seconds in db.execute("select name, category, seconds from recipe"):
            self.recipes[name] = {"category": cat, "seconds": seconds, "in": {}, "out": {}}
        for recipe, item, amount in db.execute("select recipe, item, amount from ingredient"):
            self.recipes[recipe]["in"][item] = amount
        for recipe, item, amount in db.execute("select recipe, item, amount from product"):
            self.recipes[recipe]["out"][item] = amount
        self.tech = {n: {"researched": r, "units": u, "seconds": s, "packs": p, "requires": q}
                     for n, r, u, s, p, q in db.execute("select name, researched, units, seconds, packs, requires from tech")}
        cache = json.loads(CACHE.read_text(encoding="utf-8"))["data"]
        self.machines, self.inserters = cache["machines"], cache["inserters"]
        self.belts = {k: v * 480 for k, v in cache["belts"].items()}          # items per second, both lanes
        self.boiler_watts, self.coal_joules = cache["boiler_watts"], cache["coal_joules"]


def machine_for(d, recipe, level):
    cat = d.recipes[recipe]["category"]
    if cat in ("crafting", "advanced-crafting", "crafting-with-fluid"):
        return level["assembler"]
    if cat == "smelting":
        return level["furnace"]
    return {"chemistry": "chemical-plant", "oil-processing": "oil-refinery", "rocket-building": "rocket-silo"}[cat]


def effects(d, recipe, level):
    """(machine, crafts per second per machine, productivity, watts per machine, beacons)."""
    m = machine_for(d, recipe, level)
    spec = d.machines[m]
    slots = SLOTS.get(m, 0)
    prod = speed = use = 0.0
    if (level["module"] and slots and recipe not in NO_PRODUCTIVITY
            and (level["prod"] == "all" or recipe in level["prod"])):
        p, s, c = MODULE[level["module"]]
        prod, speed, use = p * slots, s * slots, c * slots
    beacons = level["beacons"] if slots and m != "rocket-silo" else 0
    if beacons:
        k = BEACON["effectivity"] * BEACON["slots"] * BEACON_PROFILE(beacons) * beacons
        speed += k * MODULE["speed-module-3"][1]
        use += k * MODULE["speed-module-3"][2]
    rate = spec["speed"] * max(0.2, 1 + speed) / d.recipes[recipe]["seconds"]
    watts = 0 if spec.get("burner") else spec["watts"] * max(0.2, 1 + use) + spec.get("drain", 0)
    return m, rate, prod, watts, beacons


# ---------------------------------------------------------------- the tree

def expand(d, targets, level, stop=()):
    """targets {item: per second} -> crafts per second per recipe and raw inputs per second.
    Items in `stop` are not made here (they arrive from another block) and are counted as raw."""
    need, crafts, raw = dict(targets), {}, {}
    order = _order(d, stop)
    for item in order:
        want = need.pop(item, 0)
        if want <= 0:
            continue
        if item in RAW or item in stop or item in OIL or RECIPE_FOR.get(item, item) not in d.recipes:
            raw[item] = raw.get(item, 0) + want
            continue
        name = RECIPE_FOR.get(item, item)
        r = d.recipes[name]
        prod = effects(d, name, level)[2]
        n = want / (r["out"][item] * (1 + prod))
        crafts[name] = crafts.get(name, 0) + n
        for i, a in r["in"].items():
            need[i] = need.get(i, 0) + a * n
    if need:
        raise SystemExit(f"no recipe order for {sorted(need)}")
    _oil(d, raw, crafts, level)
    return crafts, raw


def _order(d, stop):
    """Items so that every item comes before its ingredients."""
    seen, out = set(), []

    def visit(item):
        if item in seen:
            return
        seen.add(item)
        if item not in RAW and item not in stop and item not in OIL and RECIPE_FOR.get(item, item) in d.recipes:
            for i in d.recipes[RECIPE_FOR.get(item, item)]["in"]:
                visit(i)
        out.append(item)

    for item in list(d.recipes) + sorted(RAW) + list(OIL):
        if RECIPE_FOR.get(item, item) in d.recipes or item in RAW or item in OIL:
            visit(item)
    return out[::-1]


def _oil(d, raw, crafts, level):
    """Advanced oil processing with cracking: the least crude that covers heavy, light and gas."""
    h, l, g = (raw.pop(k, 0) for k in OIL)
    if not (h or l or g):
        return
    R = d.recipes
    yld = lambda name: 1 + effects(d, name, level)[2]
    aop, hc, lc = R["advanced-oil-processing"], R["heavy-oil-cracking"], R["light-oil-cracking"]
    H, L, G = (aop["out"][k] * yld("advanced-oil-processing") for k in OIL)
    hl = hc["out"]["light-oil"] * yld("heavy-oil-cracking") / hc["in"]["heavy-oil"]      # light per heavy
    lg = lc["out"]["petroleum-gas"] * yld("light-oil-cracking") / lc["in"]["light-oil"]  # gas per light
    # n refinery crafts; crack all spare heavy to light, then spare light to gas as needed.
    n_light = (l + h * hl) / (L + H * hl)                       # enough light with all spare heavy cracked
    n_gas = (g + l * lg + h * hl * lg) / (G + L * lg + H * hl * lg)
    n = max(h / H, n_light, n_gas)
    spare_h = H * n - h
    light = L * n + spare_h * hl
    spare_l = light - l
    crack_l = max(0.0, (g - G * n)) / lg                        # light oil cracked, per second
    crafts["advanced-oil-processing"] = n
    if spare_h > 1e-9:
        crafts["heavy-oil-cracking"] = spare_h / hc["in"]["heavy-oil"]
        raw["water"] = raw.get("water", 0) + crafts["heavy-oil-cracking"] * hc["in"]["water"]
    if crack_l > 1e-9:
        crafts["light-oil-cracking"] = crack_l / lc["in"]["light-oil"]
        raw["water"] = raw.get("water", 0) + crafts["light-oil-cracking"] * lc["in"]["water"]
    raw["crude-oil"] = raw.get("crude-oil", 0) + n * aop["in"]["crude-oil"]
    raw["water"] = raw.get("water", 0) + n * aop["in"]["water"]
    raw["spare-light-oil"] = max(0.0, spare_l - crack_l)


def pack_targets(spm, packs=PACKS, level=None):
    """Science per minute -> item targets per second. Space science is a satellite launch
    every SPACE_PER_LAUNCH / spm minutes: rocket parts and one satellite."""
    t = {}
    for p in packs:
        if p == "space-science-pack":
            launches = spm / 60 / SPACE_PER_LAUNCH
            t["rocket-part"] = launches * ROCKET_PARTS
            t["satellite"] = launches
        else:
            t[p] = spm / 60
    return t


def summary(d, spm, level, packs=PACKS, stop=()):
    """Everything bin/scale numbers prints for one level."""
    lab_prod = MODULE[level["lab_module"]][0] * 2 if level["lab_module"] else 0
    lab_slow = MODULE[level["lab_module"]][1] * 2 if level["lab_module"] else 0
    made = spm / (1 + lab_prod)          # packs a minute the factory has to make for `spm` worth of research
    crafts, raw = expand(d, pack_targets(made, packs, level), level, stop)
    rows, watts, coal_fuel, beacons = [], 0.0, 0.0, 0
    for name, n in sorted(crafts.items(), key=lambda kv: -kv[1]):
        m, rate, prod, w, b = effects(d, name, level)
        count = n / rate
        rows.append((name, m, n * 60, count, prod))
        watts += math.ceil(count - 1e-9) * w
        beacons += 1.3 * math.ceil(count - 1e-9) if b else 0        # rows of beacons between rows of machines
        if d.machines[m].get("burner"):
            coal_fuel += count * d.machines[m]["watts"] / d.coal_joules
    labs = spm / 60 * 60 / (1 + level["lab_speed"] + lab_slow)     # 60 s units: every infinite research
    lab_watts = labs * d.machines["lab"]["watts"] * (1 + (MODULE[level["lab_module"]][2] * 2 if level["lab_module"] else 0))
    beacon_watts = beacons * BEACON["watts"]
    mine = {k: v / (1 + level["mining"]) for k, v in raw.items() if k in ("iron-ore", "copper-ore", "stone", "coal")}
    drills = {k: v / 0.5 for k, v in mine.items()}                  # an electric drill takes 0.5 ore a second
    items = {}
    for name, n in crafts.items():
        prod = effects(d, name, level)[2]
        for i, a in d.recipes[name]["out"].items():
            items[i] = items.get(i, 0) + a * n * (1 + prod)
    return {"spm": spm, "made": made, "rows": rows, "raw": raw, "watts": watts + lab_watts + beacon_watts,
            "machine_watts": watts, "lab_watts": lab_watts, "beacon_watts": beacon_watts, "beacons": beacons,
            "coal_fuel": coal_fuel, "labs": labs, "drills": drills, "items": items, "mine": mine}


def print_numbers(d, spm, only=None):
    for key, level in LEVELS.items():
        if only and key not in only:
            continue
        s = summary(d, spm, level)
        belt = d.belts[level["belt"]]
        print(f"== level {key}: {level['label']}")
        print(f"   research {spm:.0f}/min of each pack = {s['made']:.1f} packs/min made; "
              f"a launch every {SPACE_PER_LAUNCH / s['made']:.1f} min")
        by = {}
        for name, m, per_min, count, prod in s["rows"]:
            by[m] = by.get(m, 0) + math.ceil(count - 1e-9)
            print(f"   {name:28} {m:22} {per_min:9.1f} crafts/min {count:7.1f} machines"
                  + (f"  +{prod * 100:.0f}%" if prod else ""))
        print("   machines: " + ", ".join(f"{m} {n}" for m, n in sorted(by.items())) + f", lab {math.ceil(s['labs'])}"
              + (f", beacon ~{s['beacons']:.0f}" if s["beacons"] else ""))
        raw = s["raw"]
        print("   raw /min: " + ", ".join(f"{k} {v * 60:,.0f}" for k, v in sorted(raw.items())))
        print("   belts of " + level["belt"] + f" ({belt * 60:.0f}/min): " + ", ".join(
            f"{k} {s['items'].get(k, raw.get(k, 0)) / belt:.2f}" for k in
            ("iron-ore", "copper-ore", "iron-plate", "copper-plate", "steel-plate", "copper-cable",
             "electronic-circuit", "iron-gear-wheel", "plastic-bar", "stone", "coal") if s["items"].get(k, raw.get(k, 0))))
        print("   drills (0.5/s, mining productivity +%d%%): " % (level["mining"] * 100)
              + ", ".join(f"{k} {v:.0f}" for k, v in sorted(s["drills"].items()))
              + f"; pumpjack-yield {raw.get('crude-oil', 0) * 10:.0f}% (crude {raw.get('crude-oil', 0):.0f}/s)")
        mw = s["watts"] / 1e6
        print(f"   power {mw:.0f} MW (machines {s['machine_watts'] / 1e6:.0f}, labs {s['lab_watts'] / 1e6:.1f}, "
              f"beacons {s['beacon_watts'] / 1e6:.0f}) = {mw * 1e6 / d.boiler_watts:.0f} boilers, "
              f"boiler coal {mw * 1e6 / d.coal_joules * 60:,.0f}/min; furnace coal {s['coal_fuel'] * 60:,.0f}/min")
        print()


# ---------------------------------------------------------------- the site (docs/scale.md)

FE, CU, GEAR, CABLE, CHIP = "iron-plate", "copper-plate", "iron-gear-wheel", "copper-cable", "electronic-circuit"
RED, GREEN, INS, BELT = "automation-science-pack", "logistic-science-pack", "inserter", "transport-belt"
AM2, LAB = "assembling-machine-2", "lab"

# The rail corridor south of the seed district is grid line y0 = -33 (see GRID): rows -37..-30,
# the tracks on -36..-35 and -32..-31 (straight rails are 2x2 with odd centres: -35 and -31).
GATE_Y = -37                 # first belt of every raw lane (north-facing): the corridor's north margin row
TRUNK_POLE_Y = -29           # the pole row of the plate trunk (east-iron-1): where a slot gets its power
MEDIAN_Y = -33               # the corridor's median (rows -34 and -33, between the tracks): poles may stand there
# The pack street: one west-flowing belt per pack, three rows apart so that a lane going north
# can dive under each row it has to cross. The southmost row goes to the westmost riser.
STREET = {RED: -172, GREEN: -175, "chemical-science-pack": -178, "military-science-pack": -181,
          "production-science-pack": -184, "utility-science-pack": -187, "space-science-pack": -190}
# The lab bus: four lanes, two packs on each (one on each side of the belt).
LAB_X, LAB_START, LAB_TOP, LAB_ROW_EAST = 164, -194, -210, 160
LAB_LANES = [("red|green", RED, GREEN), ("blue|military", "chemical-science-pack", "military-science-pack"),
             ("purple|yellow", "production-science-pack", "utility-science-pack"), ("space", "space-science-pack", None)]
LABS_PER_ROW = 15
# Slots: where a block's own bus starts (x of its first raw lane) and how far west its rows may go.
SLOT_A_TOP = GATE_Y - 15 - 12 * 7      # top row of slot A's northmost band (eight bands: red 2, green 6)
SITE = {"A": {"x": 222, "west": 176, "gates": [(FE, 675), (CU, 225)]},
         "W": {"x": 150, "west": 104}}          # the strip west of slot A (military, beside the stone patch)


def others(*mine):
    """Plans whose ground is kept: every plan that is not a v2 plan, and the v2 plans in `mine`
    (the ones generated before this one in the same run)."""
    from .layout import PLANS
    return [f.stem for f in PLANS.glob("*.json") if f.stem not in NAMES or f.stem in mine]


def riser(pack):
    """(column, side) of the riser that carries `pack` from its street row into its lab lane."""
    for k, (_, a, b) in enumerate(LAB_LANES):
        x = LAB_X + 3 * k
        if pack == a:
            return x - 1, "east"
        if pack == b:
            return x + 1, "west"
    raise KeyError(pack)


def to_street(p, x, head, pack):
    """Carry `pack` from the lane at column x (next free tile `head`, going north) to its street
    row, along the row west to its riser and up into the lab lane's first tile. Rows of other
    packs on the way are crossed below ground whether they are built yet or not."""
    row = STREET[pack]
    y = head
    for other in sorted((r for r in STREET.values() if r > row), reverse=True):   # the rows south of ours
        if y > other + 1:
            p.belt([(x, y), (x, other + 2)], last="north")
        p.add("underground-belt", x, other + 1, dir="north", ug="input")
        p.add("underground-belt", x, other - 1, dir="north", ug="output")
        y = other - 2
    if y > row:
        p.belt([(x, y), (x, row + 1)], last="north")
    col, side = riser(pack)
    p.belt([(x, row), (col, row), (col, LAB_START)], last=side)


def slot_a():
    """Slot A: the red block and the green block on one small bus. Returns the two plans."""
    from .layout import Bus, Plan
    slot = SITE["A"]
    x0 = slot["x"]
    p = Plan("v2-red", "v2 slot A, red science 90/min: 3 gear + 10 pack assembler 2 on their own bus "
             f"(iron lane x={x0}, copper x={x0 + 3}, gates at y={GATE_Y}); packs go to the pack street row "
             f"y={STREET[RED]} and the lab bus.", reserve=others())
    bus = Bus(p, x0, top=GATE_Y - 15, row_east=x0 - 4)
    bus.lane(FE, GATE_Y)
    bus.lane(CU, GATE_Y)
    bus.row(GEAR, 3, {"N1": FE}, GEAR, AM2, stock=0, double=("N1",))
    bus.row(RED, 10, {"N1": CU, "N2": GEAR}, RED, AM2, stock=0)
    rx, head = bus.lanes[RED]
    to_street(p, rx, head, RED)
    p.phase = 0
    # Power: from the bus's pole column across the rail corridor to the trunk's pole row. Poles
    # only on the corridor's median and margin rows, never on a track (see GRID).
    for y in (GATE_Y - 5, GATE_Y, MEDIAN_Y, TRUNK_POLE_Y):
        p.add("small-electric-pole", x0 - 1, y)
    p.save()

    q = Plan("v2-green", "v2 slot A, green science 90/min on the same bus, north of the red block: 4 gear, "
             "4 cable>circuit pairs (direct insertion), 2 inserter, 3 belt, 12 pack assembler 2; packs go to "
             f"the pack street row y={STREET[GREEN]}.", reserve=others("v2-red"))
    q.held |= p.held
    bus.p = q
    bus.row(GEAR, 4, {"N1": FE}, GEAR, AM2, stock=0, double=("N1",))
    bus.row(CHIP, 4, {"S1": FE}, CHIP, AM2, stock=0, feeder={"recipe": CABLE, "inputs": {"N1": CU}})
    bus.row(INS, 2, {"N1": GEAR, "N2": CHIP, "S2": FE}, INS, AM2, stock=0)
    bus.row(BELT, 3, {"N1": FE, "N2": GEAR}, BELT, AM2, stock=0)
    bus.row(GREEN, 12, {"N1": INS, "N2": BELT}, GREEN, AM2, stock=0)
    gx, head = bus.lanes[GREEN]
    to_street(q, gx, head, GREEN)
    q.save()
    return [p, q]


def labs(name="v2-labs", first=0, rows=4):
    """`rows` rows of LABS_PER_ROW labs on the lab bus, starting at band `first` (0 = the
    southmost). The first plan also lays the four lanes and ties the bus to the grid."""
    from .layout import Bus, Plan
    n = rows * LABS_PER_ROW
    p = Plan(name, f"v2 lab bus, bands {first + 1}..{first + rows}: {n} labs taking seven packs from four belts "
             "(red|green, blue|military, purple|yellow, space), each pack on one side of its belt. "
             f"Lanes x={LAB_X}..{LAB_X + 9}, first tiles at y={LAB_START}.",
             reserve=others(*NAMES[:NAMES.index(name)]))
    bus = Bus(p, LAB_X, top=LAB_TOP, row_east=LAB_ROW_EAST)
    for lane, _, _ in LAB_LANES:
        bus.lane(lane, LAB_START)
    if first:
        # The lanes stand up to the last tap of the earlier plan: go on from there.
        bus.bands = first
        top = LAB_TOP - 12 * (first - 1)
        for k, (lane, _, _) in enumerate(LAB_LANES):
            bus.lanes[lane][1] = top + (1, 0, 8, 7)[k]
    for _ in range(rows):
        bus.row(None, LABS_PER_ROW, {"N1": LAB_LANES[0][0], "N2": LAB_LANES[1][0],
                                     "S1": LAB_LANES[3][0], "S2": LAB_LANES[2][0]}, None, LAB, stock=0)
    if not first:
        p.phase = 0
        # Power: our own line of poles to slot A's pole column (not through other plans' poles,
        # which may never be built): east of the lanes, south past the street, east along
        # y = -168 and down the column west of slot A's lanes to its northmost band.
        ax = SITE["A"]["x"] - 1
        east = LAB_X + 3 * len(LAB_LANES)
        p.poles([(east - 4, LAB_TOP + 4), (east, LAB_TOP + 4), (east, STREET[RED] + 4), (ax, STREET[RED] + 4),
                 (ax, SLOT_A_TOP - 7)], step=6)   # stops five rows short of slot A's own pole
    p.save()
    return p


GENERATORS = {"v2-red": slot_a, "v2-green": slot_a, "v2-labs": labs,
              "v2-labs-2": lambda: labs("v2-labs-2", first=4, rows=2)}
NAMES = ["v2-red", "v2-green", "v2-labs", "v2-labs-2"]


def generate(quiet=False):
    plans = slot_a() + [labs(), labs("v2-labs-2", first=4, rows=2)]
    for p in plans:
        bill = ", ".join(f"{k} {v}" for k, v in sorted(p.bill().items(), key=lambda kv: -kv[1]))
        if not quiet:
            print(p.draw())
        print(f"{p.name}: {len(p.entities)} entities: {bill}")
    return plans


def check():
    from . import oil
    problems = grid_problems()
    for line in problems:
        print("  grid: " + line)
    return oil.check(NAMES) and not problems


# ---------------------------------------------------------------- blocks and budgets

# What a block takes at its gates instead of making it (docs/scale.md, handover).
HANDOVER = {"iron-plate", "copper-plate", "steel-plate", "stone-brick", "plastic-bar", "sulfur", "sulfuric-acid",
            "lubricant", "battery", "rocket-fuel", "stone", "coal"}
BLOCKS = [("red", [RED], "A"), ("green", [GREEN], "A"), ("military", ["military-science-pack"], "W"),
          ("blue", ["chemical-science-pack"], "cell (0,-1)"), ("purple", ["production-science-pack"], "cell (0,-2)"),
          ("yellow", ["utility-science-pack"], "cells (1,-1) (1,-2)"), ("space", ["space-science-pack"], "cells (2,-1) (2,-2)")]
NEEDS = {"military": "military-science-pack (+ stone-wall, military-2: done)",
         "blue": "chemical-science-pack, advanced-circuit, sulfur-processing, plastics",
         "purple": "production-science-pack, advanced-material-processing-2, productivity-module, railway: done",
         "yellow": "utility-science-pack, processing-unit, low-density-structure, robotics, electric-engine, battery",
         "space": "rocket-silo, space-science-pack (first satellite), solar-energy, electric-energy-accumulators"}


def print_blocks(d, spm, key="A"):
    level = LEVELS[key]
    print(f"blocks at {spm:.0f}/min, level {key} ({level['label']}); inputs are what arrives at the gates, per minute")
    for name, packs, slot in BLOCKS:
        crafts, raw = expand(d, pack_targets(spm, packs, level), level, HANDOVER)
        count, watts = {}, 0.0
        for r, n in crafts.items():
            m, rate, _, w, _ = effects(d, r, level)
            count[r] = n / rate
            watts += math.ceil(n / rate - 1e-9) * w
        total = sum(math.ceil(c - 1e-9) for c in count.values())
        print(f"\n{name}: slot {slot}, {total} machines, {watts / 1e6:.1f} MW"
              + (f"; research: {NEEDS[name]}" if name in NEEDS else "; buildable today"))
        print("   in:  " + ", ".join(f"{k} {v * 60:,.0f}" for k, v in sorted(raw.items(), key=lambda kv: -kv[1]) if v > 1e-9))
        print("   rows: " + ", ".join(f"{r} {c:.1f}" for r, c in sorted(count.items(), key=lambda kv: -kv[1])))


def raw_cost(d, bill):
    """Iron and copper plates (and the rest) that the entities of a plan cost, hand-crafted."""
    crafts, raw = expand(d, {k: v for k, v in bill.items()}, LEVELS["A"], {"iron-plate", "copper-plate", "wood"})
    return raw


def print_budget(d):
    from .layout import PLANS
    rate = 450.0   # iron plates a minute of east-iron-1 (24 stone furnaces), the first supply the site can get
    print("plan         entities  iron  copper  steel-iron  walk-min  MW    iron-min@450")
    tot = [0, 0, 0]
    for name in NAMES:
        path = PLANS / f"{name}.json"
        if not path.exists():
            continue
        ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        bill = {}
        for e in ents:
            bill[e["item"]] = bill.get(e["item"], 0) + 1
        raw = raw_cost(d, bill)
        fe, cu = raw.get("iron-plate", 0), raw.get("copper-plate", 0)
        mw = sum(d.machines[k]["watts"] * v for k, v in bill.items() if k in d.machines) / 1e6
        mw += sum(INSERTER_WATTS.get(k, 0) * v * 0.3 for k, v in bill.items()) / 1e6
        tot = [tot[0] + len(ents), tot[1] + fe, tot[2] + cu]
        print(f"{name:12} {len(ents):8} {fe:5.0f} {cu:7.0f} {bill.get('assembling-machine-2', 0) * 10:11} "
              f"{len(ents) / 60:9.0f} {mw:5.1f} {fe / rate:8.1f}")
    print(f"{'total':12} {tot[0]:8} {tot[1]:5.0f} {tot[2]:7.0f}")
    print("(walk-min: six builders place about one entity a second, trips included; steel-iron is the part of\n"
          " the iron that is steel: 2 steel = 10 iron per assembler 2)")


# ---------------------------------------------------------------- the grid (megabase)

# The rail grid east of the seed district. Everything here is the interface other generators
# (agent/rail.py, robots, power) build against; docs/scale.md explains the choices.
#
# Grid lines are ODD: a straight rail is 2x2 and the game only puts its centre on odd
# coordinates, so the two tracks of a corridor (centres line - 2 and line + 2) exist only when
# the line itself is odd. y0 = -33 is the one line that fits between what stands: the turrets
# of the east ring on rows -39..-38 and the plate trunk's pole row -29.
GRID = {"x0": 255, "y0": -33, "pitch": 128,     # grid lines at x = 255 + 128 i and y = -33 + 128 j
        "corridor": (-4, 3),                    # rows (columns) of a corridor, relative to its line
        "tracks": ((-3, -2), (1, 2)),           # the two tracks: westbound/southbound first (right-hand running)
        "track_centres": (-2, 2),               # rail centres (odd): what agent/rail.py's main_line takes as c -/+ 2
        "median": (-1, 0),                      # poles; belts crossing the corridor come up here
        "margins": (-4, 3),                     # one row outside each track: signals (right-hand running puts
                                                # them on the outer side), gates, the ends of a belt crossing
        "crossing": (3, 0, -1, -4),             # a belt going north: dives at line+3, up at line, dives at
                                                # line-1, up at line-4 (never a piece on a track row)
        "train": "1-4-1 double-headed now (straight shuttles), 1-4 single-headed once curves can be built",
        "platform": 44,                         # tiles of straight track a station needs (6 cars x 7 + stop)
        "first_track": 32,                      # a cell's first station track centre: this far north of its
                                                # south line (rail.FIRST_TRACK: the switch must clear the junction)
        "station_pitch": 10,                    # rows per station track: belt, inserter, chest, inserter, 2 rail,
                                                # inserter, chest, inserter, belt
        "station_tracks": 3,                    # up to three: rows line-57 .. line-28 of the south line
        "corner": 12,                           # the junction's turns cut this square off every corner of a cell
        "roboports": ((20, 62, 104), (22, 64, 106))}   # roboport centres (4x4), offsets from the cell's west and
                                                # north lines: neighbours 40..44 apart (a network joins at 50),
                                                # rows 62..65 north of the station tracks, 104..107 south of them


def cell(i, j):
    """Interior of grid cell (i, j) as (x1, y1, x2, y2), exclusive ends; j = -1 is the row north
    of the trunk, i = 0 the first column east of the seed district."""
    g = GRID
    x, y = g["x0"] + g["pitch"] * i, g["y0"] + g["pitch"] * j
    return (x + g["corridor"][1] + 1, y + g["corridor"][1] + 1, x + g["pitch"] + g["corridor"][0], y + g["pitch"] + g["corridor"][0])


def station_rows(i, j):
    """(first row, last row, [track centres]) of cell (i, j)'s station strip: up to three
    east-west station tracks, ten rows each, the first 32 north of the cell's south line."""
    g = GRID
    south = g["y0"] + g["pitch"] * (j + 1)
    centres = [south - g["first_track"] - g["station_pitch"] * k for k in range(g["station_tracks"])]
    return centres[-1] - 5, centres[0] + 4, centres


def roboport_sites(i, j):
    """Centres of the nine roboports of cell (i, j) (docs/robots.md): a 3 x 3 lattice that joins
    its neighbours across the corridors. Cells west of the grid (i < 0) continue the lattice."""
    g = GRID
    x, y = g["x0"] + g["pitch"] * i, g["y0"] + g["pitch"] * j
    return [(x + dx, y + dy) for dy in g["roboports"][1] for dx in g["roboports"][0]]


def site_tiles(x, y):
    """Tiles kept free at a roboport site: the 4x4 roboport, and one column on each side for
    its pole (west) and its storage chest (east)."""
    return [(x - 3 + a, y - 2 + b) for a in range(6) for b in range(4)]


def kept_free(i, j):
    """Every tile of cell (i, j) a block generator must leave alone: the roboport sites and the
    four corners the junctions' turns cut off. Use as `p.held |= scale.kept_free(i, j)`."""
    x1, y1, x2, y2 = cell(i, j)
    n = GRID["corner"]
    out = {t for site in roboport_sites(i, j) for t in site_tiles(*site)}
    for cx in (range(x1, x1 + n), range(x2 - n, x2)):
        for cy in (range(y1, y1 + n), range(y2 - n, y2)):
            out.update((x, y) for x in cx for y in cy)
    return out


def crossing(p, x, line=None, item="underground-belt"):
    """A belt going north across the east-west corridor at column x, in two dives under the two
    tracks: (x, line+3) down, (x, line) up, (x, line-1) down, (x, line-4) up. The last piece
    stands on the gate tile (GATE_Y for the seed district's corridor)."""
    line = GRID["y0"] if line is None else line
    rows = GRID["crossing"]
    for k, dy in enumerate(rows):
        p.add(item, x, line + dy, dir="north", ug="input" if k % 2 == 0 else "output")
    return (x, line + rows[0]), (x, line + rows[-1])


def grid_problems(names=None):
    """What the saved v2 plans (or `names`) put where the grid says nothing may stand: on a
    track row of the corridor south of the seed district, or on a roboport site of a cell.
    Returns strings; offline."""
    from .layout import PLANS, Plan
    g, out = GRID, []
    track = {d for t in g["tracks"] for d in t}
    west = g["x0"] + g["corridor"][0]                  # the grid's first column: west of it only line y0 runs
    sites = {t: (i, j) for i in range(0, 3) for j in range(-3, 1) for s in roboport_sites(i, j) for t in site_tiles(*s)}
    probe = Plan.__new__(Plan)
    for name in names or NAMES:
        path = PLANS / f"{name}.json"
        if not path.exists():
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            for (x, y) in probe.footprint(e):
                dx, dy = (x - g["x0"] + 4) % g["pitch"] - 4, (y - g["y0"] + 4) % g["pitch"] - 4
                if dy in track and (x >= west or y - dy == g["y0"]) or dx in track and x >= west:
                    out.append(f"{name}: {e['item']} at {e['x']},{e['y']} stands on a track of the rail grid")
                elif (x, y) in sites:
                    out.append(f"{name}: {e['item']} at {e['x']},{e['y']} stands on a roboport site of cell {sites[(x, y)]}")
    return out


CELLS = [((0, -1), "blue 90/min"), ((0, -2), "purple 90/min"), ((1, -1), "yellow 90/min (with (1,-2))"),
         ((1, -2), "yellow, second half"), ((2, -1), "space: rocket parts"), ((2, -2), "space: silo, satellite"),
         ((0, 0), "steel and brick smelting"), ((1, 0), "east iron: mine and smelter (outposts)"),
         ((0, -3), "labs 2 (when the seed's 90 are not enough)")]


def print_grid(d):
    g = GRID
    print(f"grid lines x = {g['x0']} + {g['pitch']} i, y = {g['y0']} + {g['pitch']} j (odd: rail centres are odd); "
          f"corridor = line{g['corridor'][0]}..line+{g['corridor'][1]} (8 tiles), tracks on line{g['tracks'][0][0]}..{g['tracks'][0][1]} "
          f"and line+{g['tracks'][1][0]}..+{g['tracks'][1][1]} (rail centres line-2 and line+2), median line-1..line, "
          f"signals on line-4 and line+3")
    y = g["y0"]
    print(f"the corridor south of the seed district: rows {y - 4}..{y + 3}, tracks {y - 3}..{y - 2} (westbound) and "
          f"{y + 1}..{y + 2} (eastbound), median {y - 1}..{y}; a belt crosses north at rows "
          + ", ".join(str(y + r) for r in g["crossing"]) + " (down, up, down, up)")
    print(f"train: {g['train']}; platform {g['platform']} tiles; station tracks: up to {g['station_tracks']}, "
          f"{g['station_pitch']} rows each, the first centred {g['first_track']} north of the cell's south line")
    print("seed district (not on the grid): x 104..250, y -288..-38: slot A (red, green), the pack street, the lab bus")
    for (i, j), use in CELLS:
        x1, y1, x2, y2 = cell(i, j)
        top, bottom, centres = station_rows(i, j)
        sites = roboport_sites(i, j)
        print(f"  cell ({i:2},{j:2})  x {x1}..{x2 - 1}  y {y1}..{y2 - 1}  station rows {top}..{bottom} (tracks y {centres})  "
              f"roboports x {[s[0] for s in sites[:3]]} y {[s[1] for s in sites[::3]]}  {use}")
    print("\nscale (level A = no modules, level D = productivity 3 + beacons everywhere):")
    for spm in (90, 300, 1000):
        for key in ("A", "D"):
            s = summary(d, spm, LEVELS[key])
            n = sum(math.ceil(c - 1e-9) for _, m, _, c, _ in s["rows"] if "furnace" not in m)
            fu = sum(math.ceil(c - 1e-9) for _, m, _, c, _ in s["rows"] if "furnace" in m)
            r = s["raw"]
            trains = (r["iron-ore"] + r["copper-ore"]) * 60 / 16000      # plate trains a minute (4 wagons x 4,000)
            print(f"  {spm:5} /min {key}: machines {n:5}, furnaces {fu:5}, beacons {s['beacons']:5.0f}, labs {s['labs']:4.0f}, "
                  f"iron {r['iron-ore'] * 60:7,.0f}, copper {r['copper-ore'] * 60:7,.0f}, crude {r['crude-oil']:5,.0f}/s, "
                  f"power {s['watts'] / 1e6:5,.0f} MW, plate trains {trains:4.1f}/min, cells ~{math.ceil(n / (150 if key == 'A' else 40))}")


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "numbers"
    d = Data()
    if cmd == "numbers":
        spm = float(args[1]) if len(args) > 1 and args[1][0].isdigit() else 90
        print_numbers(d, spm, [a for a in args[1:] if a in LEVELS])
    elif cmd == "blocks":
        print_blocks(d, float(args[1]) if len(args) > 1 and args[1][0].isdigit() else 90,
                     next((a for a in args[1:] if a in LEVELS), "A"))
    elif cmd == "grid":
        print_grid(d)
    elif cmd == "budget":
        print_budget(d)
    elif cmd == "plans":
        generate(quiet="-q" in args)
        check()
    elif cmd == "check":
        check()
    else:
        raise SystemExit(__doc__)
