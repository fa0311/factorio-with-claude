"""Factory v2: every science pack at 90 a minute, from repeatable blocks (docs/scale.md).

  bin/scale numbers [SPM]     machines, belts, raw input, power, labs at each technology level
  bin/scale blocks            the blocks of the site: ground, inputs, outputs, research, power
  bin/scale plans [-q]        generate plans/v2-*.json and check them (-q: no drawings)
  bin/scale check             check the saved v2 plans against every other plan
  bin/scale budget            iron cost of each v2 plan
  bin/scale grid              the rail grid: cells, corridors, station strip; totals at 90, 300, 1000/min
  bin/scale need [N...]       raw input, machines, power, labs for N science/min (default 300 1000 3000)
  bin/scale cell              the science cell: rate, rows, gates, lanes, size, cost
  bin/scale sites             free places for a cell (runtime/world.db), best first
  bin/scale wave N [--save]   the cells of wave N; with --save: plans/v2-cell-N*.json, runtime/scale-gates.json,
                              the checks, and the plan-graph / depots / pins lines
  bin/scale gates             every saved cell's gates in config/interfaces.json format

Recipes come from runtime/world.db (bin/world static), machine and inserter numbers from
runtime/ratio-cache.json (bin/ratio fetch); module and beacon numbers were read from the game's
prototypes on 2026-12-19 and are constants here. Nothing in this file talks to the game except
`check`, which uses the read-only checkers of agent/oil.py.
"""
import glob
import os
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
        for name, cat, seconds, on in db.execute("select name, category, seconds, enabled from recipe"):
            self.recipes[name] = {"category": cat, "seconds": seconds, "in": {}, "out": {}, "enabled": bool(on)}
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
        self.force = cache.get("force", {})
        self.db = db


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
    if level.get("oil") == "basic" and not (h or l):
        # Before advanced-oil-processing: gas only, 45 from 100 crude.
        bop = R["basic-oil-processing"]
        n = g / (bop["out"]["petroleum-gas"] * (1 + effects(d, "basic-oil-processing", level)[2]))
        crafts["basic-oil-processing"] = n
        raw["crude-oil"] = raw.get("crude-oil", 0) + n * bop["in"]["crude-oil"]
        return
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
    # The retired seed plans (v2-red...) are gone; check the saved science cells instead.
    names = sorted(os.path.basename(f)[:-5] for f in glob.glob(os.path.join(ROOT, "plans", "v2-*.json")))
    return oil.check(names) and not problems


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
    west = g["x0"] + g["corridor"][0]                  # the grid's first column: west of it only line y0 runs,
                                                       # and only as far west as the seed district (x 104): the old
                                                       # base stands on the line beyond
    sites = {t: (i, j) for i in range(0, 3) for j in range(-3, 1) for s in roboport_sites(i, j) for t in site_tiles(*s)}
    probe = Plan.__new__(Plan)
    for name in names or NAMES:
        path = PLANS / f"{name}.json"
        if not path.exists():
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            for (x, y) in probe.footprint(e):
                dx, dy = (x - g["x0"] + 4) % g["pitch"] - 4, (y - g["y0"] + 4) % g["pitch"] - 4
                if dy in track and (x >= west or (y - dy == g["y0"] and x >= SITE["W"]["west"])) or dx in track and x >= west:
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


# ---------------------------------------------------------------- science blocks (the unit that tiles)
#
# One block makes one pack at a rate that one belt of each plate feeds: its raw lanes start at
# gate tiles on its south edge (one belt a gate: one lane of a smelt array of agent/expand.py),
# every intermediate is made inside, the pack leaves north on the block's last lane. Blocks do not
# depend on each other: builders raise as many at once as there are crews.

STEEL, PLASTIC, SULFUR = "steel-plate", "plastic-bar", "sulfur"
PIPE, ENGINE, RCHIP, BLUE = "pipe", "engine-unit", "advanced-circuit", "chemical-science-pack"
BLOCK_BELT = "transport-belt"       # the belt of lanes and rows (what bin/integrate and bin/lint model today)
GATE_ROWS = 15                      # rows between a block's gates and its first band (Bus: taps of the first band)
# Per pack: the raw lanes in gate order (west to east) and the rows south to north:
# (recipe, belts of the inputs, options of Bus.row). A lane must stand west of the lane that shares
# its side further out (N1 west of N2): the order below keeps that.
TEMPLATE = {
    RED: {"unit": 300, "raw": [FE, CU], "rows": [
        (GEAR, {"N1": FE}, {"double": ("N1",)}),
        (RED, {"N1": CU, "N2": GEAR}, {})]},
    GREEN: {"unit": 150, "raw": [FE, CU], "rows": [
        (GEAR, {"N1": FE}, {"double": ("N1",)}),
        (CHIP, {"S1": FE}, {"feeder": {"recipe": CABLE, "inputs": {"N1": CU}}}),
        (INS, {"N1": GEAR, "N2": CHIP, "S2": FE}, {}),
        (BELT, {"N1": FE, "N2": GEAR}, {}),
        (GREEN, {"N1": INS, "N2": BELT}, {})]},
    BLUE: {"unit": 100, "raw": [CU, FE, STEEL, PLASTIC, SULFUR], "rows": [
        (GEAR, {"N1": FE}, {"double": ("N1",)}),
        (PIPE, {"N1": FE}, {}),
        (ENGINE, {"N1": STEEL, "N2": GEAR, "S2": PIPE}, {}),
        (CABLE, {"N1": CU}, {"double": ("S1",)}),
        (CHIP, {"S1": FE}, {"feeder": {"recipe": CABLE, "inputs": {"N1": CU}}}),
        (RCHIP, {"N1": PLASTIC, "N2": CABLE, "S2": CHIP}, {}),
        (BLUE, {"N1": SULFUR, "N2": ENGINE, "S2": RCHIP}, {})]},
}
DEPOT_STOCK = {FE: 16, CU: 16, GEAR: 8, CHIP: 8, INS: 8, BELT: 8, CABLE: 0, PIPE: 4, STEEL: 8}   # stacks; 0 = no chest


def _game(level):
    from . import ratio
    return ratio.Game(ratio.load(offline=True), machine=level["assembler"],
                      inserters="fast" if level["near"] == "fast-inserter" else "basic", belt=BLOCK_BELT)


def block_design(d, pack, spm, level=None, g=None):
    """The rows of one block at `spm` packs a minute: machines per row exact for its inserters
    and belts (agent/ratio.per_machine), what every gate must bring, the load on every lane.
    Returns {"rows": [...], "gates": {item: per minute}, "lanes": {item: per minute}, "problems": [...]}."""
    from . import ratio
    level = level or level_now(d)
    g = g or _game(level)
    t = TEMPLATE[pack]
    crafts, raw = expand(d, {pack: spm / 60}, level, HANDOVER)
    cap_belt = g.belt * 60
    rows, lanes, problems = [], {}, []
    made = {}
    for recipe, inputs, opt in t["rows"]:
        fd = opt.get("feeder")      # a feeder's machines make what their row eats: that part needs no row of its own
        if fd:
            eaten = crafts.get(recipe, 0) * d.recipes[recipe]["in"][fd["recipe"]] / d.recipes[fd["recipe"]]["out"][fd["recipe"]]
            crafts[fd["recipe"]] = crafts.get(fd["recipe"], 0) - eaten
    for recipe, inputs, opt in t["rows"]:
        per = dict(d.recipes[recipe]["in"])
        out_n = d.recipes[recipe]["out"][recipe]
        want = crafts.get(recipe, 0) * 60                      # crafts a minute of this recipe in the whole block
        fd = opt.get("feeder")
        eaten = want * per[fd["recipe"]] / d.recipes[fd["recipe"]]["out"][fd["recipe"]] if fd else 0
        kw = {k: v for k, v in opt.items() if k in ("double", "feeder")}
        cap, why = ratio.per_machine(g, recipe, level["assembler"], inputs, near=level["near"], **kw)
        n = math.ceil(want / (cap * 60) - 1e-9)
        use = {i: want * per[i] for i in inputs.values()}
        if fd:
            for i in fd["inputs"].values():
                use[i] = use.get(i, 0) + eaten * d.recipes[fd["recipe"]]["in"][i]
        for i, v in use.items():
            lanes[i] = lanes.get(i, 0) + v
            if v > cap_belt + 1e-6:
                problems.append(f"{SHORT.get(pack, pack)} {spm:g}: the {recipe} row takes {v:.0f} {i}/min from one branch belt ({cap_belt:.0f})")
        made[recipe] = want * out_n
        rows.append({"recipe": recipe, "n": n, "inputs": inputs, "opt": opt, "crafts": want, "cap": cap * 60, "why": why,
                     "makes": want * out_n, "load": want / (n * cap * 60) if n else 0})
    for i, v in lanes.items():
        if v > cap_belt + 1e-6:
            problems.append(f"{SHORT.get(pack, pack)} {spm:g}: lane {i} carries {v:.0f}/min, a {BLOCK_BELT} takes {cap_belt:.0f}")
        if i in made and abs(made[i] - v) > 1e-6 * max(1, v):
            problems.append(f"{SHORT.get(pack, pack)} {spm:g}: {i} made {made[i]:.1f}/min, used {v:.1f}/min")
    gates = {i: lanes.get(i, 0) for i in t["raw"]}
    for i, v in raw.items():
        if abs(gates.get(i, 0) - v * 60) > 1e-6 * max(1, v * 60):
            problems.append(f"{SHORT.get(pack, pack)} {spm:g}: the recipe tree wants {v * 60:.1f} {i}/min, the rows take {gates.get(i, 0):.1f}")
    return {"pack": pack, "spm": spm, "rows": rows, "gates": gates, "lanes": lanes, "problems": problems,
            "machines": sum(r["n"] * (2 if r["opt"].get("feeder") else 1) for r in rows)}


def block(name, pack, spm, x0, gate_y, d, reserve=None, level=None, save=True, world=None):
    """One science block as a plan. x0 = column of its first (westmost) raw lane, gate_y = the row
    of the gate tiles (first belt of every raw lane, north-facing). The rows stand west of the lanes.
    Returns (plan, info): info has the gates, the pack's exit tile, the box, the depots."""
    from .layout import Bus, Plan
    level = level or level_now(d)
    des = block_design(d, pack, spm, level)
    t = TEMPLATE[pack]
    p = Plan(name, "", world=world, reserve=others() if reserve is None else reserve)
    p.problems += des["problems"]
    bus = Bus(p, x0, top=gate_y - GATE_ROWS, row_east=x0 - 4)
    gates = {}
    for item in t["raw"]:
        gates[item] = [bus.lane(item, gate_y), gate_y]
    for r in des["rows"]:
        opt = dict(r["opt"])
        bus.row(r["recipe"], r["n"], r["inputs"], r["recipe"], level["assembler"],
                stock=DEPOT_STOCK.get(r["recipe"], 0) if r["recipe"] != pack else 0, near=level["near"], **opt)
    # The builders' depot row: a chest on each plate lane just north of its gate (filled first,
    # then its inserter stops at the bar: 16 stacks), the product chests stand beside their lanes.
    p.phase = 0
    for item in t["raw"]:
        if DEPOT_STOCK.get(item):
            x = gates[item][0]
            p.add("small-electric-pole", x - 1, gate_y - 5)
            p.add(level["near"], x - 1, gate_y - 3, drop="west")
            p.add("iron-chest", x - 2, gate_y - 3, bar=DEPOT_STOCK[item])
            bus.depots.append({"item": item, "chest": [x - 1.5, gate_y - 2.5], "stand": [x - 1.5, gate_y - 0.5]})
    px, head = bus.lanes[pack]
    xs = [c[0] for c in p.tiles]
    ys = [c[1] for c in p.tiles]
    info = {"name": name, "pack": pack, "spm": spm, "gates": {i: {"at": at, "dir": "north", "per_min": round(des["gates"][i], 1)} for i, at in gates.items()},
            "exit": [px, head], "box": [min(xs), min(ys), max(xs) + 1, max(ys) + 1], "depots": bus.depots,
            "machines": des["machines"], "rows": [(r["recipe"], r["n"], round(r["load"], 3)) for r in des["rows"]]}
    p.description = (f"v2 science block: {SHORT[pack]} {spm:g}/min, {des['machines']} {level['assembler']} ("
                     + ", ".join(f"{r['recipe']} {r['n']}" + (f"+{r['n']} {r['opt']['feeder']['recipe']} feeding them directly" if r["opt"].get("feeder") else "")
                                 for r in des["rows"]) + "). Gates (north-facing belts): "
                     + ", ".join(f"{i} {v['per_min']:g}/min at ({v['at'][0]},{v['at'][1]})" for i, v in info["gates"].items())
                     + f". The pack leaves north at ({px},{head}). agent/scale.py")
    if save:
        p.save(x={"kind": "block", **{k: v for k, v in info.items() if k != "depots"}}, depots=bus.depots)
    return p, info


# ---------------------------------------------------------------- science cells (the unit that tiles)
#
# A cell makes red, green and blue at cell_spm() a minute each and researches them in its own labs:
# one bus from its gates (the south edge) to its last row of labs (the north edge). No pack
# leaves a cell, so there is no pack street: cells depend on nothing but their gates, a wave is
# cells stamped side by side, and builders raise as many cells at once as there are crews.
# Lanes are keyed by item, or item@k for a second lane of the same item (one yellow belt each).

LAB_ROW = "lab"
PY_LANE = "production-science-pack|utility-science-pack"   # one belt, purple on its west side, yellow on its east
FE_A, FE_B, CU_A, CU_B = FE + "@a", FE + "@b", CU + "@a", CU + "@b"
CELL = {"packs": [RED, GREEN, BLUE],
        "raw": [FE_A, FE_B, CU_A, CU_B, STEEL, PLASTIC, SULFUR],     # gate order, west to east
        "rows": [                                                    # south to north
            (GEAR, {"N1": FE_A}, {"double": ("N1",)}),
            (PIPE, {"N1": FE_B}, {}),
            (ENGINE, {"N1": STEEL, "N2": GEAR, "S2": PIPE}, {}),
            (CABLE, {"N1": CU_A}, {"double": ("S1",)}),
            (CHIP, {"S1": FE_B}, {"feeder": {"recipe": CABLE, "inputs": {"N1": CU_B}}}),
            (RCHIP, {"N1": PLASTIC, "N2": CABLE, "S2": CHIP}, {}),
            (BLUE, {"N1": SULFUR, "N2": ENGINE, "S2": RCHIP}, {}),
            (RED, {"N1": CU_A, "N2": GEAR}, {}),
            (INS, {"N1": GEAR, "N2": CHIP, "S2": FE_A}, {}),
            (BELT, {"N1": FE_A, "N2": GEAR}, {}),
            (GREEN, {"N1": INS, "N2": BELT}, {}),
            (LAB_ROW, {"N1": RED, "N2": GREEN, "S1": BLUE, "S2": PY_LANE}, {})],
        # Lanes a lab row takes from its west end instead of a bus lane: purple|yellow comes from
        # the pack cells of agent/science2.py by the link plan (docs/science-v2.md).
        "west_fed": [PY_LANE]}
CELL_DEPOTS = {FE_A: 16, CU_A: 16, STEEL: 8, GEAR: 8, CHIP: 8, INS: 8, BELT: 8, PIPE: 4}   # stacks for the builders
# A builders' chest at the head of a lane fills before any row is served. That is the builders'
# first share only while its inserter moves a small part of the lane; where it could take a
# third or more of the lane's design flow it stands at the lane's end instead (Bus depot="end",
# plain splitter: the rows are served first, the chest gets up to half of what reaches the last
# tap, and everything once the rows back up). 2026-12-20: the inserter and belt chests at the
# heads of their lanes took every inserter and belt the cell made (40 and 30 a minute, builders
# drawing them as fast), the green row got none and all 70 labs stood still.
BUILDER_SHARE = 1 / 3


def depot_where(g, lane_rate, inserter):
    """"start" if a chest filled by `inserter` takes at most BUILDER_SHARE of a lane carrying
    `lane_rate` a minute, else "end"."""
    rate = 3600 * g.data["inserters"][inserter]["rotation"] * g.stack   # items a minute (rotation is per tick)
    return "start" if rate <= BUILDER_SHARE * lane_rate + 1e-9 else "end"


def item_of(key):
    """The item a lane key carries ("iron-plate@b" -> "iron-plate")."""
    return key.split("@")[0]


def labs_for(spm, level):
    """Labs that use `spm` of each pack on 60 s research (every infinite technology)."""
    return spm / (1 + level["lab_speed"])


def split(n, most):
    """n machines as rows of at most `most`, as even as possible: 27, 23 -> [14, 13]."""
    k = max(1, math.ceil(n / most))
    return [n // k + (1 if i < n % k else 0) for i in range(k)]


def hook_power(p, item="small-electric-pole"):
    """Wire the plan's poles to the nearest standing pole (runtime/world.db): a line of small
    poles from the plan's pole nearest to it to a free tile in its reach."""
    mine = [c for c, i in p.tiles.items() if p.entities[i]["item"] == item]
    if not mine:
        return
    # Regenerating keeps the hook line of the saved version: the poles it has beyond the new
    # layout's are that line. Without this the cell's own standing poles were "the nearest
    # standing pole" and the line was dropped (2026-12-20, v2-cell-1a's three link poles).
    from .layout import PLANS
    path = PLANS / f"{p.name}.json"
    own = set(p.tiles)
    if path.exists():
        old = [e for e in json.loads(path.read_text(encoding="utf-8"))["entities"] if "electric-pole" in e["item"]]
        xs, ys = [t[0] for t in p.tiles], [t[1] for t in p.tiles]
        inside = lambda t: min(xs) <= t[0] <= max(xs) and min(ys) <= t[1] <= max(ys)
        line = [e for e in old if (math.floor(e["x"]), math.floor(e["y"])) not in p.tiles
                and not inside((math.floor(e["x"]), math.floor(e["y"])))]
        if line:
            for e in line:
                p.add(e["item"], math.floor(e["x"]), math.floor(e["y"]))
            return
        own |= {(math.floor(e["x"]), math.floor(e["y"])) for e in old}
    best = None
    for name, sx, sy in p.world.db.execute("select name, x, y from entity where type = 'electric-pole'"):
        if (math.floor(sx), math.floor(sy)) in own:     # its own poles are not the grid
            continue
        for c in mine:
            dd = math.dist((c[0] + 0.5, c[1] + 0.5), (sx, sy))
            if best is None or dd < best[0]:
                best = (dd, c, (sx, sy))
    if best is None:
        p.problems.append("no standing pole to wire to")
        return
    _, a, (sx, sy) = best
    spots = [(int(math.floor(sx)) + i, int(math.floor(sy)) + j) for i in range(-6, 7) for j in range(-6, 7)]
    spots = [t for t in spots if math.dist((t[0] + 0.5, t[1] + 0.5), (sx, sy)) <= 6.5 and p._can(*t)]
    if not spots:
        p.problems.append(f"no free tile beside the pole at ({sx}, {sy})")
        return
    if best[0] > 7:
        p.wire(a, min(spots, key=lambda t: math.dist(t, a)))


def cell_spm(d, level=None):
    """The rate a cell is made for: the most of each pack a minute (a multiple of 5) at which no
    lane carries more than one belt (BLOCK_BELT). Nothing else sets the size of a cell."""
    level = level or level_now(d)
    unit = cell_design(d, 60, level, row_max=10 ** 6, check=False)
    worst = max(v / 60 for v in unit["lanes"].values())
    return 5 * math.floor(_game(level).belt * 60 / worst / 5)


def row_max(d, spm, level=None):
    """Machines a row: the largest row of an intermediate (so that only pack and lab rows,
    the long ones, are split; a split row's parts share one product lane)."""
    rows = cell_design(d, spm, level, row_max=10 ** 6, check=False)["rows"]
    return max(r["n"] for r in rows if r["recipe"] not in CELL["packs"] and r["recipe"] != LAB_ROW)


def cell_design(d, spm=None, level=None, row_max=None, check=True):
    """The rows of one science cell at `spm` of each pack (default cell_spm): machines per row
    exact for its inserters (agent/ratio.per_machine), what every gate brings, the load of every
    lane. Returns {"rows", "gates", "lanes", "problems", "machines", "labs", "watts"}."""
    from . import ratio
    level = level or level_now(d)
    spm = spm or cell_spm(d, level)
    if row_max is None:
        row_max = globals()["row_max"](d, spm, level)
    g = _game(level)
    crafts, raw = expand(d, {p: spm / 60 for p in CELL["packs"]}, level, HANDOVER)
    cap_belt = g.belt * 60
    for recipe, _, opt in CELL["rows"]:
        fd = opt.get("feeder")
        if fd:      # the feeder's machines make what their row eats: that part needs no row of its own
            crafts[fd["recipe"]] -= crafts.get(recipe, 0) * d.recipes[recipe]["in"][fd["recipe"]] / d.recipes[fd["recipe"]]["out"][fd["recipe"]]
    rows, lanes, problems, made, watts = [], {}, [], {}, 0.0
    for recipe, inputs, opt in CELL["rows"]:
        if recipe == LAB_ROW:
            n = math.ceil(labs_for(spm, level) - 1e-9)
            for key in inputs.values():
                lanes[key] = lanes.get(key, 0) + spm
            watts += n * d.machines["lab"]["watts"]
            rows.append({"recipe": recipe, "n": n, "parts": split(n, row_max), "inputs": inputs, "opt": opt,
                         "crafts": spm, "cap": 0, "why": "60 s research", "makes": 0, "load": labs_for(spm, level) / n})
            continue
        per, out_n = d.recipes[recipe]["in"], d.recipes[recipe]["out"][recipe]
        want = crafts.get(recipe, 0) * 60
        fd = opt.get("feeder")
        eaten = want * per[fd["recipe"]] / d.recipes[fd["recipe"]]["out"][fd["recipe"]] if fd else 0
        kw = {"double": opt.get("double", ())}
        if fd:
            kw["feeder"] = {**fd, "inputs": {s: item_of(k) for s, k in fd["inputs"].items()}}
        cap, why = ratio.per_machine(g, recipe, level["assembler"], {s: item_of(k) for s, k in inputs.items()},
                                     near=level["near"], **kw)
        n = math.ceil(want / (cap * 60) - 1e-9)
        use = {k: want * per[item_of(k)] for k in inputs.values()}
        if fd:
            for k in fd["inputs"].values():
                use[k] = use.get(k, 0) + eaten * d.recipes[fd["recipe"]]["in"][item_of(k)]
        for k, v in use.items():
            lanes[k] = lanes.get(k, 0) + v
            if check and v > cap_belt + 1e-6:
                problems.append(f"cell {spm:g}: the {recipe} row takes {v:.0f} {k}/min from one branch belt ({cap_belt:.0f})")
        made[recipe] = want * out_n
        m = d.machines[level["assembler"]]
        watts += n * (2 if fd else 1) * (m["watts"] + m.get("drain", 0))
        rows.append({"recipe": recipe, "n": n, "parts": split(n, row_max), "inputs": inputs, "opt": opt, "crafts": want,
                     "cap": cap * 60, "why": why, "makes": want * out_n, "load": want / (n * cap * 60) if n else 0})
    for k, v in lanes.items():
        if check and v > cap_belt + 1e-6:
            problems.append(f"cell {spm:g}: lane {k} carries {v:.0f}/min, a {BLOCK_BELT} takes {cap_belt:.0f}")
        if k in made and abs(made[k] - v) > 1e-6 * max(1, v):
            problems.append(f"cell {spm:g}: {k} made {made[k]:.1f}/min, used {v:.1f}/min")
    gates = {k: lanes.get(k, 0) for k in CELL["raw"]}
    for item, v in raw.items():
        got = sum(g_ for k, g_ in gates.items() if item_of(k) == item)
        if abs(got - v * 60) > 1e-6 * max(1, v * 60):
            problems.append(f"cell {spm:g}: the recipe tree wants {v * 60:.1f} {item}/min, the gates bring {got:.1f}")
    machines = sum(r["n"] * (2 if r["opt"].get("feeder") else 1) for r in rows if r["recipe"] != LAB_ROW)
    return {"spm": spm, "rows": rows, "gates": gates, "lanes": lanes, "problems": problems, "machines": machines,
            "labs": next(r["n"] for r in rows if r["recipe"] == LAB_ROW), "watts": watts}


def _cell_bus():
    from .layout import Bus

    class CellBus(Bus):
        """A Bus whose rows may come in parts: a later part puts its product onto the lane the
        first part started (side-loaded from the west, the first part's items run on the east
        side), instead of starting a lane of its own."""
        merge = False
        west_fed = tuple(CELL.get("west_fed", ()))

        def tap(self, item, line_y, row, band=None):
            """A west-fed lane: the row's belt is laid along the row from its west end (the
            link plan brings the items to the tile west of it); nothing is split off the bus."""
            if item not in self.west_fed:
                return super().tap(item, line_y, row, band)
            self.p.held.difference_update((row.x + i, line_y) for i in range(row.width))
            self.p.belt([(row.x, line_y), (row.x + row.width - 1, line_y)], last="east")

        def _product(self, row, out_lane, output, stock, depot, y, second=None):
            if not (self.merge and output in self.lanes) or second:
                return super()._product(row, out_lane, output, stock, depot, y, second)
            p, x = self.p, self.lanes[output][0]
            line = row.lanes[out_lane][0]
            self.extend(output, line)
            p.held.difference_update((row.x + i, line) for i in range(row.width))
            p.route((row.x, line), (x - 1, line), last="east", straight=True)
    return CellBus


def science_cell(name, x0, gate_y, d, spm=None, level=None, reserve=None, save=True, world=None, power=None):
    """One science cell as a plan. x0 = column of its first (westmost) gate, gate_y = the row of
    the gate tiles (first belt of every raw lane, north-facing); the rows stand west of the lanes.
    `power` = a tile next to a powered pole: the cell wires itself there. Returns (plan, info)."""
    from .layout import Plan
    level = level or level_now(d)
    des = cell_design(d, spm, level)
    spm = des["spm"]
    p = Plan(name, "", world=world, reserve=others() if reserve is None else reserve)
    p.problems += des["problems"]
    bus = _cell_bus()(p, x0, top=gate_y - GATE_ROWS, row_east=x0 - 4)
    gates = {k: bus.lane(k, gate_y) for k in CELL["raw"]}
    g = _game(level)
    # where each builders' chest stands (depot_where): Bus.depot fills by a plain inserter, the
    # gate depots below by the level's near inserter
    where = {k: depot_where(g, des["lanes"].get(k, 0), level["near"] if k in gates else "inserter") for k in CELL_DEPOTS}
    for r in des["rows"]:
        lab = r["recipe"] == LAB_ROW
        for k, n in enumerate(r["parts"]):
            bus.merge = k > 0
            stock = CELL_DEPOTS.get(r["recipe"], 0) if k == 0 else 0
            bus.row(None if lab else r["recipe"], n, r["inputs"], None if lab else r["recipe"],
                    "lab" if lab else level["assembler"], stock=stock, near=level["near"],
                    depot=where.get(r["recipe"], "start"), **r["opt"])
    bus.merge = False
    # The builders' depot row: a chest beside each plate lane five rows north of its gate,
    # filled before the rows get anything (16 stacks, then its inserter stops at the bar);
    # a lane that chest could empty gets its chest past its last row instead.
    for k in gates:
        if CELL_DEPOTS.get(k) and where[k] == "end":
            bus.depot_late(k, CELL_DEPOTS[k], where="end")
    bus.finish(priority=False)
    p.phase = 0
    for k, x in gates.items():
        if CELL_DEPOTS.get(k) and where[k] == "start":
            p.add("small-electric-pole", x - 1, gate_y - 5)
            p.add(level["near"], x - 1, gate_y - 3, drop="west")
            p.add("iron-chest", x - 2, gate_y - 3, bar=CELL_DEPOTS[k])
            bus.depots.append({"item": item_of(k), "chest": [x - 1.5, gate_y - 2.5], "stand": [x - 1.5, gate_y - 0.5]})
    if power == "auto":
        hook_power(p)
    elif power:
        p.wire((x0 - 1, gate_y - 5), tuple(power))
    for dp in bus.depots:
        dp["item"] = item_of(dp["item"])
    xs, ys = [c[0] for c in p.tiles], [c[1] for c in p.tiles]
    info = {"name": name, "spm": spm, "x0": x0, "gate_y": gate_y,
            "gates": {k: {"item": item_of(k), "at": [x, gate_y], "dir": "north", "per_min": round(des["gates"][k], 1)}
                      for k, x in gates.items()},
            "box": [min(xs), min(ys), max(xs) + 1, max(ys) + 1], "depots": bus.depots, "machines": des["machines"],
            "labs": des["labs"], "mw": round(des["watts"] / 1e6, 1),
            "rows": [(r["recipe"], r["parts"], round(r["load"], 3)) for r in des["rows"]]}
    p.description = (f"v2 science cell: red, green and blue {spm:g}/min each, researched in its own {des['labs']} labs; "
                     f"{des['machines']} {level['assembler']} ("
                     + ", ".join(f"{r['recipe']} {'+'.join(map(str, r['parts']))}"
                                 + (f" (+{r['n']} {r['opt']['feeder']['recipe']} feeding them directly)" if r["opt"].get("feeder") else "")
                                 for r in des["rows"] if r["recipe"] != LAB_ROW)
                     + "). Gates (north-facing belts, one yellow belt each): "
                     + ", ".join(f"{v['item']} {v['per_min']:g}/min at ({v['at'][0]},{v['at'][1]})" for v in info["gates"].values())
                     + ". Nothing leaves the cell. agent/scale.py (bin/scale cell)")
    # Tier by need (operator, 2026-12-20), not blanket (Plan.save would rename every belt, pole
    # and inserter to the best researched one: 83,500 iron a cell instead of 23,000):
    #   belts stay yellow: cell_spm() makes every lane of the cell fit one yellow belt (cell_design
    #   checks each against BLOCK_BELT and reports a problem otherwise);
    #   poles stay small: the rows are dense, a medium pole saves none there;
    #   inserters are what the level asks per row (fast on the near side where the row needs it).
    p.tiers = False
    if save:
        p.save(x={"kind": "cell", **{k: v for k, v in info.items() if k != "depots"}}, depots=bus.depots)
    return p, info


# ---------------------------------------------------------------- where cells go (waves)
#
# A wave is cells side by side, one pitch apart, gates on one row. Its size is a proportion:
# wave 1 makes WAVE1_GROWTH times the science measured today (runtime/world.db samples), every
# later wave as many cells as all waves before it (the factory doubles with each wave). The
# ground comes from runtime/world.db: charted, no water, cliff, building or ore, no tile of
# another plan, and one free row per gate (plus one) south of the gates where the trunks arrive.
# Once a cell's plan is saved its place is read back from the plan, so regenerating never moves it.

WAVE1_GROWTH = 10       # wave 1 = ten times today's science (the user's "10x first, then exponential")
NEST_SHARE = 0.1        # no cell nearer to a spawner than this share of the factory's span (agent/extent)
WALKWAY = 4             # tiles between two cells of a wave: one lane pitch and one for walking (layout geometry)


def feed_rows():
    """Rows south of the gates kept free for the trunks: one per gate, so each can turn in, and one more."""
    return len(CELL["raw"]) + 1


SEARCH_SHARE = 0.1      # cells are looked for in the factory's box grown by this share of its span


def search_box():
    """Where cells are looked for: the factory's own box (agent/extent) grown on every side by
    SEARCH_SHARE of its span, whole tiles. Uncharted ground inside it counts as taken."""
    from .extent import extent, frac
    x1, y1, x2, y2 = extent()["box"]
    m = frac(SEARCH_SHARE)
    return (math.floor(x1 - m), math.floor(y1 - m), math.ceil(x2 + m), math.ceil(y2 + m))


# The oil agent's refinery unit stands south of a cell's gates, east of its sulfur gate (its
# request of 2026-12-19): REFINERY_APRON = (width, rows) from x = sulfur gate + 2, rows gate+1...
# It is the oil agent's number, not ours; the site search keeps that ground free.
REFINERY_APRON = (50, 30)


def apron(x0, gate_y):
    """(x1, y1, x2, y2) of the refinery apron of a cell whose first gate is at x0."""
    sx = x0 + 3 * CELL["raw"].index(SULFUR)
    return (sx + 2, gate_y + 1, sx + 2 + REFINERY_APRON[0], gate_y + 1 + REFINERY_APRON[1])


def pitch(d, level=None):
    """Cells of a row stand this far apart: the body and a walkway, and far enough that a cell's
    refinery apron ends before the next cell's feed rows start."""
    west, _, east = _cell_extent(d, level or level_now(d))
    return max(west + east, apron(0, 0)[2] + west) + WALKWAY


def science_today(d, packs=(RED, GREEN, BLUE)):
    """Science a minute today: the best of the cell's packs, each averaged over the last hour of
    samples (runtime/world.db; a five-minute average swings with every research change)."""
    latest = d.db.execute("select max(time) from sample").fetchone()[0] or 0
    rates = [d.db.execute("select avg(value) from sample where key = ? and time > ?", (f"made:{p}", latest - 3600)).fetchone()[0] or 0
             for p in packs]
    return max(rates)


def wave_cells(d, n):
    """Cells of wave n: what is saved, else WAVE1_GROWTH x today's science for wave 1 and the
    sum of the earlier waves for the others."""
    from .layout import PLANS
    saved = sorted(PLANS.glob(f"v2-cell-{n}[a-z]*.json"))
    if saved:
        return len(saved)
    if n == 1:
        return max(1, math.ceil(WAVE1_GROWTH * science_today(d) / cell_spm(d)))
    return sum(wave_cells(d, m) for m in range(1, n))


def cell_name(wave, k):
    import string
    letters = string.ascii_lowercase
    return f"v2-cell-{wave}{letters[k % 26] * (k // 26 + 1)}"


def _cell_extent(d, level):
    """(west, north, east) of a cell relative to its first gate (x0, gate_y), from a dry run."""
    import functools
    key = (level["assembler"], level["near"], level["lab_speed"])
    if key not in _EXTENT:
        from .layout import Plan
        p, info = science_cell("v2-probe", 0, 0, d, level=level, reserve=[], save=False)
        x1, y1, x2, y2 = info["box"]
        _EXTENT[key] = (-x1, -y1, x2)
    return _EXTENT[key]


_EXTENT = {}


def ground(world, box, skip=()):
    """Tiles in box (x1, y1, x2, y2) a cell may not stand on, and the charted chunks there."""
    from .layout import PLANS, Plan
    x1, y1, x2, y2 = box
    inside = lambda t: x1 <= t[0] < x2 and y1 <= t[1] < y2
    bad = {t for t in world.water if inside(t)}
    bad |= {t for t in world.solid if inside(t) and t not in world.wild}
    bad |= {t for t in world.ore if inside(t) and world.ore[t][0] != "crude-oil"}
    probe = Plan.__new__(Plan)
    for path in PLANS.glob("*.json"):
        if path.stem in skip:
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if x1 - 8 <= e["x"] <= x2 + 8 and y1 - 8 <= e["y"] <= y2 + 8:
                bad.update(t for t in probe.footprint(e) if inside(t))
    g = GRID       # the rail grid's corridors (grid_problems): line y0 at every x, every line east of x0 - 4
    west = g["x0"] + g["corridor"][0]
    for x in range(x1, x2):
        for y in range(y1, y2):
            dx, dy = (x - g["x0"] + 4) % g["pitch"] - 4, (y - g["y0"] + 4) % g["pitch"] - 4
            if (dy <= 3 and (x >= west or (y - dy == g["y0"] and x >= SITE["W"]["west"]))) or (dx <= 3 and x >= west):
                bad.add((x, y))
    charted = {(cx, cy) for cx, cy in world.db.execute(
        "select cx, cy from charted where cx between ? and ? and cy between ? and ?", (x1 // 32, x2 // 32, y1 // 32, y2 // 32))}
    for cx in range(x1 // 32, x2 // 32 + 1):
        for cy in range(y1 // 32, y2 // 32 + 1):
            if (cx, cy) not in charted:
                bad.update((x, y) for x in range(cx * 32, cx * 32 + 32) for y in range(cy * 32, cy * 32 + 32) if inside((x, y)))
    return bad


def sites(d, box=None, cells=1, skip=(), world=None, level=None, step=4, with_apron=True):
    """Rows of `cells` free cell places one pitch apart: [(score, [(x0, gate_y), ...])], best
    first (nearest the factory's centre, agent/extent). Offline."""
    from .extent import extent, frac
    from .world import World
    world = world or World()
    level = level or level_now(d)
    box = box or search_box()
    SITE_PITCH, FEED_ROWS, NEST_CLEAR = pitch(d, level), feed_rows(), frac(NEST_SHARE)
    ox, oy = extent()["centre"]
    west, north, east = _cell_extent(d, level)
    bad = ground(world, box, skip)
    nests = [(x, y) for x, y in world.db.execute("select x, y from entity where type = 'unit-spawner'")]
    x1, y1, x2, y2 = box
    W, H = x2 - x1, y2 - y1
    # prefix sums of blocked tiles
    S = [[0] * (W + 1) for _ in range(H + 1)]
    for j in range(H):
        row, above, acc = S[j + 1], S[j], 0
        for i in range(W):
            acc += (x1 + i, y1 + j) in bad
            row[i + 1] = above[i + 1] + acc
    def free(ax, ay, bx, by):       # tiles ax..bx-1, ay..by-1
        ax, ay, bx, by = ax - x1, ay - y1, bx - x1, by - y1
        if ax < 0 or ay < 0 or bx > W or by > H:
            return False
        return S[by][bx] - S[ay][bx] - S[by][ax] + S[ay][ax] == 0
    def fits(x0, gy):
        return (free(x0 - west - 1, gy - north - 1, x0 + east + 1, gy + 1)
                and free(x0 - west, gy + 1, x0 + east, gy + 1 + FEED_ROWS)
                and (not with_apron or free(*apron(x0, gy)))
                and all(math.dist((x0, gy - north / 2), n) >= NEST_CLEAR for n in nests))
    out = []
    for gy in range(y1 + north + 1, y2 - max(FEED_ROWS, REFINERY_APRON[1]) - 1, step):
        for x0 in range(x1 + west + 1, x2 - east - 1, step):
            row = [(x0 + SITE_PITCH * k, gy) for k in range(cells)]
            if all(fits(*c) for c in row):
                cx = x0 + SITE_PITCH * (cells - 1) / 2
                out.append((round(math.hypot(cx - ox, gy - north / 2 - oy)), row))
    out.sort()
    return out


def _body(d, c, level):
    """(x1, y1, x2, y2) of a cell at c = (x0, gate_y) with its feed rows."""
    west, north, east = _cell_extent(d, level)
    return (c[0] - west, c[1] - north, c[0] + east, c[1] + 1 + feed_rows())


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def has_apron(d, c, world=None, skip=()):
    """Is the refinery apron of the cell at c free ground (the oil agent may build there)?"""
    from .world import World
    box = apron(*c)
    return not ground(world or World(), box, skip)


def placed(name):
    """(x0, gate_y) of a saved cell plan, or None."""
    from .layout import PLANS
    path = PLANS / f"{name}.json"
    if not path.exists():
        return None
    x = json.loads(path.read_text(encoding="utf-8")).get("x", {})
    return (x["x0"], x["gate_y"]) if "x0" in x else None


def wave_places(d, n, level=None, world=None):
    """[(plan name, (x0, gate_y))] of wave n: saved plans keep their place; the rest are searched
    on the ground every saved plan leaves (earlier waves must be saved first): a row of cells one
    pitch apart if one fits, else the best single places, a cell's width or height apart."""
    level = level or level_now(d)
    count = wave_cells(d, n)
    names = [cell_name(n, k) for k in range(count)]
    got = {x: placed(x) for x in names if placed(x)}
    if len(got) == count:
        return [(x, got[x]) for x in names]
    for m in range(1, n):
        if not all(placed(cell_name(m, k)) for k in range(wave_cells(d, m))):
            raise SystemExit(f"wave {m} is not saved yet: `bin/scale wave {m} --save` first")
    todo = [x for x in names if x not in got]
    rows = sites(d, cells=len(todo), skip=todo, world=world, level=level) if len(todo) > 1 else []
    if rows:
        got.update(zip(todo, rows[0][1]))
        return [(x, got[x]) for x in names]
    west, north, east = _cell_extent(d, level)
    apart = lambda a, b: not _overlap(_body(d, a, level), _body(d, b, level))
    for with_apron in (True, False):        # cells without a refinery apron only when the ground runs out
        for _, [c] in sites(d, cells=1, skip=todo, world=world, level=level, with_apron=with_apron):
            if len(got) == count:
                break
            if all(apart(c, o) and not _overlap(apron(*o), _body(d, c, level))
                   and not (with_apron and _overlap(apron(*c), _body(d, o, level))) for o in got.values()):
                got[todo[len(got) - (count - len(todo))]] = c
    if len(got) < count:
        raise SystemExit(f"wave {n}: {count} cells, only {len(got)} free places in {search_box()}: chart more ground "
                         "(bin/atlas) or retire what stands on free ground")
    return [(x, got[x]) for x in names]


def wave(d, n, save=False, quiet=False):
    """Generate the cells of wave n. Returns [(plan, info)]."""
    from .world import World
    level = level_now(d)
    world = World()
    out, done = [], []
    for name, (x0, gy) in wave_places(d, n, level, world):
        p, info = science_cell(name, x0, gy, d, level=level, save=save, world=world, power="auto",
                               reserve=None)
        out.append((p, info))
        done.append(name)
        if not quiet:
            print(f"{name}: gates at y={gy}, x {x0}..{x0 + 3 * (len(CELL['raw']) - 1)}; box {info['box']}; "
                  f"{len(p.entities)} entities; {info['machines']} assemblers, {info['labs']} labs, ~{info['mw']} MW")
    return out


def ends(names):
    """What bin/integrate would say about the belts of `names` (offline): heads that nothing
    feeds (the gates count as fed: expand's trunks end there), belts that end in nothing,
    machines that miss an ingredient. Uses agent/integrate's model with the plans added even
    though config/interfaces.json ignores the v2- family."""
    from . import integrate
    inlets = {}
    for n in names:
        x = json.loads((integrate.PLANS / f"{n}.json").read_text(encoding="utf-8")).get("x", {})
        for g in x.get("gates", {}).values():
            inlets[tuple(g["at"])] = g["item"]
    m = integrate.Model(names=integrate.scope(names), inlets=inlets)
    out = [f"{plan}: {text}" for plan, text in m.flow_problems() if plan in names]
    for t in m.heads():
        n = m.belts[t]
        if (m.owners[n] & set(names) and m.ents[n]["item"] != "splitter"
                and not any(u in m.drops or u in m.drill_on or u in m.inlets for u in m.chain(t))):
            out.append(f"{m.who(n)}: belt head {t} is fed by nothing")
    return out


def check_wave(names):
    from . import oil
    problems = list(oil.check(names) or [])
    problems += grid_problems(names)
    problems += ends(names)
    return problems


GATES = ROOT / "runtime" / "scale-gates.json"
GIVER = {FE: "(expand: iron smelting)", CU: "(expand: copper smelting)", STEEL: "(expand: steel)",
         PLASTIC: "(oil: refinery unit)", SULFUR: "(oil: refinery unit)"}


def gate_lines(names=None):
    """The handovers of every saved cell in config/interfaces.json's format (one per gate) and
    each cell's refinery apron. `from` is the side that must deliver (a placeholder until that
    plan exists)."""
    from .layout import PLANS
    from .world import World
    world, out = World(), {"_doc": "Gates of the v2 science cells (agent/scale.py, bin/scale gates): handovers in "
                                    "config/interfaces.json format, and per cell the refinery apron (x1, y1, x2, y2, "
                                    "exclusive ends) kept free for the oil agent's refinery unit, or null where the "
                                    "ground was not free. Rewritten by `bin/scale wave N --save`.",
                           "handovers": [], "cells": {}}
    paths = [PLANS / f"{n}.json" for n in names] if names else sorted(PLANS.glob("v2-cell-*.json"))
    for path in paths:
        x = json.loads(path.read_text(encoding="utf-8")).get("x", {})
        if x.get("kind") != "cell":
            continue
        name = path.stem
        for key, g in x["gates"].items():
            out["handovers"].append({"id": f"{name}-{key.replace('@', '-')}", "item": g["item"], "from": GIVER[g["item"]],
                                     "to": name, "at": g["at"], "dir": "north", "rate": g["per_min"], "need": g["per_min"]})
        c = (x["x0"], x["gate_y"])
        free_ = not ground(world, apron(*c), skip=[path.stem])
        out["cells"][name] = {"x0": c[0], "gate_y": c[1], "box": x["box"], "spm": x["spm"],
                              "apron": list(apron(*c)) if free_ else None,
                              "feed_rows": [c[1] + 1, c[1] + feed_rows()]}
    return out


def write_gates():
    GATES.write_text(json.dumps(gate_lines(), indent=1) + "\n", encoding="utf-8")
    return GATES


# ---------------------------------------------------------------- need: the arithmetic of "big"

NOW_PACKS = ["automation-science-pack", "logistic-science-pack", "chemical-science-pack",
             "production-science-pack", "utility-science-pack"]
ORES = ("iron-ore", "copper-ore", "coal", "stone")
MOVED = ("iron-ore", "copper-ore", "iron-plate", "copper-plate", "steel-plate", "coal", "stone", "stone-brick",
         "plastic-bar", "sulfur", "copper-cable", "electronic-circuit", "iron-gear-wheel", "advanced-circuit", "engine-unit")
DRILL_WATTS, PUMPJACK_WATTS = 90000, 90000
INSERTERS_PER_MACHINE, INSERTER_DUTY = 3, 0.3      # an estimate: the plans' own bill is exact (bin/scale wave)


def level_now(d):
    """The technology level of today, read from the recipe table (what is enabled) and the
    force bonuses in the ratio cache: nothing assumed."""
    on = lambda r: d.recipes.get(r, {}).get("enabled")
    lv = {"assembler": next(m for m in ("assembling-machine-3", "assembling-machine-2", "assembling-machine-1") if on(m) or m[-1] == "1"),
          "furnace": next(f for f in ("electric-furnace", "steel-furnace", "stone-furnace") if on(f) or f[:5] == "stone"),
          "module": None, "prod": set(), "beacons": 0, "lab_module": None,
          "lab_speed": d.force.get("lab_speed", 0), "mining": d.force.get("mining_productivity", 0),
          "belt": next(b for b in ("express-transport-belt", "fast-transport-belt", "transport-belt") if on(b) or b[0] == "t"),
          "near": "fast-inserter" if on("fast-inserter") else "inserter",
          "oil": "advanced" if on("advanced-oil-processing") else "basic"}
    lv["label"] = (f"today: {lv['assembler']}, {lv['furnace']}, {lv['near']}, {lv['belt']}, labs +{lv['lab_speed'] * 100:.0f}%, "
                   f"mining +{lv['mining'] * 100:.0f}%, {lv['oil']} oil processing, no modules")
    return lv


def packs_now(d, extra=()):
    """The packs that can be made today (recipe enabled), in lab order; military only on request."""
    return [p for p in NOW_PACKS + ["military-science-pack"]
            if d.recipes[p]["enabled"] and (p != "military-science-pack" or "military" in extra)]


def exists(d):
    """What stands and what is charted: income of the last five minutes (sample table), the
    patch table of bin/atlas, machines by type. Empty where the database has no such table."""
    out = {"made": {}, "charted": {}, "machines": {}, "crude": 0.0}
    try:
        latest = d.db.execute("select max(time) from sample").fetchone()[0] or 0
        for key, v in d.db.execute("select key, avg(value) from sample where time > ? group by key", (latest - 300,)):
            if key.startswith("made:"):
                out["made"][key[5:]] = v
            elif key.startswith("power:"):
                out[key[6:]] = v
        for name, n, amount, drills, biggest in d.db.execute(
                "select name, count(*), sum(amount), sum(drills), max(amount) from patch where kind = 'ore' group by name"):
            out["charted"][name] = {"patches": n, "amount": amount, "drills": drills, "biggest": biggest}
        row = d.db.execute("select sum(per_min) from patch where kind = 'oil'").fetchone()
        out["crude"] = (row[0] or 0) / 60
        for name, n in d.db.execute("select name, count(*) from machine group by name"):
            out["machines"][name] = n
    except sqlite3.OperationalError:
        pass
    return out


def need(d, spm, packs, level):
    """Everything `bin/scale need` prints for one rate: per pack and in total."""
    def one(ps):
        s = summary(d, spm, level, ps)
        raw = {k: v * 60 for k, v in s["raw"].items()}
        fuel = s["coal_fuel"] * 60
        by = {}
        for name, m, per_min, count, _ in s["rows"]:
            by.setdefault(m, {})[name] = count
        n = lambda m: sum(math.ceil(c - 1e-9) for c in by.get(m, {}).values())
        drills = sum(raw.get(o, 0) for o in ORES) + fuel
        drills = drills / (30 * (1 + level["mining"]))
        machines = sum(n(m) for m in by)
        mw = (s["machine_watts"] + drills * DRILL_WATTS + raw.get("crude-oil", 0) / 60 / 10 * PUMPJACK_WATTS
              + machines * INSERTERS_PER_MACHINE * INSERTER_DUTY * INSERTER_WATTS[level["near"]]) / 1e6
        return {"raw": raw, "fuel": fuel, "by": by, "furnaces": n(level["furnace"]), "assemblers": n(level["assembler"]),
                "chem": n("chemical-plant"), "refineries": n("oil-refinery"), "mw": mw, "drills": drills,
                "items": {k: v * 60 for k, v in s["items"].items()}, "labs": s["labs"], "lab_mw": s["lab_watts"] / 1e6}
    out = {"spm": spm, "packs": {SHORT[p]: one([p]) for p in packs}, "total": one(packs)}
    out["total"]["mw"] += out["total"]["lab_mw"]
    return out


def need_lines(d, rates, packs, level, ex=None):
    """The tables of `bin/scale need` as markdown lines (docs/scale.md holds a copy)."""
    ex = exists(d) if ex is None else ex
    belt = d.belts[level["belt"]] * 60
    f = lambda v: f"{v:,.0f}"
    out = [f"science packs: {', '.join(SHORT[p] for p in packs)}; {level['label']}", ""]
    out += ["| per minute | iron ore | copper ore | coal (recipes + furnaces) | stone | crude /s | steel furnaces | assemblers | "
            "chemical plants | refineries | drills | MW (no labs) |", "| --- |" + " ---: |" * 11]
    row = lambda label, r: (f"| {label} | {f(r['raw'].get('iron-ore', 0))} | {f(r['raw'].get('copper-ore', 0))} | "
                            f"{f(r['raw'].get('coal', 0) + r['fuel'])} | {f(r['raw'].get('stone', 0))} | {r['raw'].get('crude-oil', 0) / 60:,.0f} | "
                            f"{r['furnaces']:,} | {r['assemblers']:,} | {r['chem']:,} | {r['refineries']:,} | {f(r['drills'])} | {r['mw']:,.0f} |")
    needs = [need(d, spm, packs, level) for spm in rates]
    for nd in needs:
        for short, r in nd["packs"].items():
            out.append(row(f"{short} {nd['spm']:,.0f}", r))
        out.append(row(f"**all {nd['spm']:,.0f}**", nd["total"]).replace("| ", "| **", 1).replace("****", "**"))
    m, ch = ex["made"], ex["charted"]
    mine = lambda o: ch.get(o, {}).get("drills", 0) * 30 * (1 + level["mining"])
    out.append(f"| made now (5 min) | {f(m.get('iron-ore', 0))} | {f(m.get('copper-ore', 0))} | {f(m.get('coal', 0))} | {f(m.get('stone', 0))} | "
               f"{ex['crude']:,.0f} (wells at today's yield) | {ex['machines'].get('steel-furnace', 0) + ex['machines'].get('stone-furnace', 0)} | "
               f"{sum(v for k, v in ex['machines'].items() if k.startswith('assembling'))} | {ex['machines'].get('chemical-plant', 0)} | "
               f"{ex['machines'].get('oil-refinery', 0)} | {ex['machines'].get('electric-mining-drill', 0)} | "
               f"{ex.get('used_kw', 0) / 1000:,.1f} of {ex.get('capacity_kw', 0) / 1000:,.1f} |")
    out.append(f"| every charted patch drilled | {f(mine('iron-ore'))} | {f(mine('copper-ore'))} | {f(mine('coal'))} | {f(mine('stone'))} | | | | | | "
               f"{sum(c['drills'] for c in ch.values())} | |")
    out += ["", f"plates and labs (a {level['belt']} carries {belt:,.0f}/min, {belt / 2:,.0f} a lane):", "",
            "| per minute | iron plate | copper plate | steel | plastic | sulfur | belts: iron ore | copper ore | iron plate | copper plate | "
            "cable (stays inside the blocks) | labs (60 s research) | lab MW |", "| --- |" + " ---: |" * 12]
    for nd in needs:
        it, t = nd["total"]["items"], nd["total"]
        b = lambda k: f"{(it.get(k) or t['raw'].get(k, 0)) / belt:.1f}"
        out.append(f"| all {nd['spm']:,.0f} | {f(it.get('iron-plate', 0))} | {f(it.get('copper-plate', 0))} | {f(it.get('steel-plate', 0))} | "
                   f"{f(it.get('plastic-bar', 0))} | {f(it.get('sulfur', 0))} | {b('iron-ore')} | {b('copper-ore')} | {b('iron-plate')} | "
                   f"{b('copper-plate')} | {b('copper-cable')} | {math.ceil(t['labs']):,} | {t['lab_mw']:.0f} |")
    out.append(f"| made now | {f(m.get('iron-plate', 0))} | {f(m.get('copper-plate', 0))} | {f(m.get('steel-plate', 0))} | {f(m.get('plastic-bar', 0))} | "
               f"{f(m.get('sulfur', 0))} | | | {m.get('iron-plate', 0) / belt:.1f} | {m.get('copper-plate', 0) / belt:.1f} | | {ex['machines'].get('lab', 0)} | |")
    out += ["", "machines per recipe (exact, then rounded up per block by `bin/scale wave`):", "",
            "| recipe | machine | " + " | ".join(f"{nd['spm']:,.0f}/min" for nd in needs) + " |", "| --- | --- |" + " ---: |" * len(needs)]
    names = []
    for nd in needs:
        for mname, rs in nd["total"]["by"].items():
            names += [(mname, r) for r in rs if (mname, r) not in names]
    for mname, r in sorted(names, key=lambda mr: -needs[-1]["total"]["by"].get(mr[0], {}).get(mr[1], 0)):
        out.append(f"| {r} | {mname} | " + " | ".join(f"{nd['total']['by'].get(mname, {}).get(r, 0):,.1f}" for nd in needs) + " |")
    out += ["", "ore patches (a drill gives %.0f/min; the biggest charted patch of each ore as the yardstick):" % (30 * (1 + level["mining"])), "",
            "| ore | " + " | ".join(f"{nd['spm']:,.0f}/min: ore/min = drills = patches of that size, hours it lasts" for nd in needs)
            + " | charted: patches, ore, drill sites |", "| --- |" + " --- |" * (len(needs) + 1)]
    for o in ORES:
        c = ch.get(o, {"patches": 0, "amount": 0, "drills": 0, "biggest": 0})
        big = c["biggest"] or 3_000_000
        site = max(1, round(big / 80_000))                # drill sites of such a patch: the atlas counts 1 per ~80 k ore here
        if c["drills"] and c["amount"]:
            site = max(1, round(c["drills"] * big / c["amount"]))
        cells = []
        for nd in needs:
            t = nd["total"]
            v = t["raw"].get(o, 0) + (t["fuel"] if o == "coal" else 0)
            dr = v / (30 * (1 + level["mining"]))
            cells.append(f"{f(v)} = {f(dr)} = {dr / site:.1f} x ({big / 1e6:.1f} M, {site} drills), {big * (1 + level['mining']) / max(1, v / (dr / site or 1)) / 60 if v else 0:.0f} h")
        out.append(f"| {o} | " + " | ".join(cells) + f" | {c['patches']}, {c['amount'] / 1e6:.1f} M, {c['drills']} |")
    cr = [f"{nd['total']['raw'].get('crude-oil', 0) / 60:,.0f}/s = {nd['total']['raw'].get('crude-oil', 0) / 60 / 10:,.0f} wells at 100%" for nd in needs]
    out.append("| crude-oil | " + " | ".join(cr) + f" | {ex['crude']:,.0f}/s today, falling to a fifth |")
    return out


def print_need(d, args):
    rates = [float(a) for a in args if a.replace(".", "").isdigit()] or [300, 1000, 3000]
    extra = [a.lstrip("+") for a in args if a.startswith("+")]
    print("\n".join(need_lines(d, rates, packs_now(d, extra), level_now(d))))


def plan_cost(d, path):
    """(iron plates, copper plates, entities) a saved plan costs, hand-crafted from plates."""
    ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
    bill = {}
    for e in ents:
        bill[e["item"]] = bill.get(e["item"], 0) + 1
    raw = raw_cost(d, bill)
    return raw.get("iron-plate", 0), raw.get("copper-plate", 0), len(ents)


def print_cell(d):
    level = level_now(d)
    des = cell_design(d, None, level)
    west, north, east = _cell_extent(d, level)
    print(f"science cell: red, green, blue {des['spm']:g}/min each (the most at which no lane carries more than one "
          f"{BLOCK_BELT}), {des['machines']} {level['assembler']}, {des['labs']} labs, ~{des['watts'] / 1e6:.1f} MW "
          f"(machines and labs at full speed, inserters not counted); {level['label']}")
    print(f"size {west + east} x {north + 1} tiles (+{feed_rows()} feed rows south of the gates); rows of at most "
          f"{row_max(d, des['spm'], level)} machines; pitch in a row of cells {pitch(d, level)}")
    for r in des["rows"]:
        fd = r["opt"].get("feeder")
        print(f"  {r['recipe']:26} {'+'.join(map(str, r['parts'])):>9} machines  load {r['load']:.2f}  ({r['why']})"
              + (f"  + {r['n']} {fd['recipe']} feeding them directly" if fd else ""))
    print("gates (west to east, 3 apart): " + ", ".join(f"{k} {v:.1f}" for k, v in des["gates"].items()))
    print("lanes /min: " + ", ".join(f"{k} {v:.0f}" for k, v in des["lanes"].items()))


def print_wave_lines(d, out):
    """The lines for config/ files the operator applies by hand (this module never writes config/)."""
    from .layout import PLANS
    ex = exists(d)
    fe_now = ex["made"].get("iron-plate", 0)
    tot = [0, 0, 0]
    print("\nplan-graph.json \"plans\" entries:")
    for p, info in out:
        fe, cu, n = plan_cost(d, PLANS / f"{p.name}.json")
        tot = [tot[0] + fe, tot[1] + cu, tot[2] + n]
        needs = {}
        for g in info["gates"].values():
            needs[g["item"]] = round(needs.get(g["item"], 0) + g["per_min"], 1)
        print(f'  "{p.name}": ' + json.dumps({"class": "science", "needs": [], "tech": ["chemical-science-pack"],
                                               "gives": {"science": info["spm"]}, "uses": needs,
                                               "note": f"bin/scale wave: science cell, {info['machines']} assembler 2, {info['labs']} labs, "
                                                       f"{n} entities, iron {fe:,.0f}, copper {cu:,.0f}, ~{info['mw']} MW; gates in runtime/scale-gates.json"}))
    print("\ndepots.json entries:")
    for p, info in out:
        for dp in info["depots"]:
            print("  " + json.dumps({"item": dp["item"], "chest": dp["chest"], "stand": dp["stand"]}))
    print(f"\ncost of the wave: {tot[2]:,} entities, iron {tot[0]:,.0f}, copper {tot[1]:,.0f} plates")
    if fe_now:
        print(f"at today's iron income {fe_now:,.0f}/min: {tot[0] / fe_now:.0f} min of all iron; at 10x: {tot[0] / fe_now / 10:.0f} min")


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
    elif cmd == "need":
        print_need(d, args[1:])
    elif cmd == "grid":
        print_grid(d)
    elif cmd == "cell":
        print_cell(d)
    elif cmd == "sites":
        for score, row in sites(d)[:20]:
            print(f"  {score:5}  " + "  ".join(f"({x}, {y})" for x, y in row))
    elif cmd == "wave":
        n = int(args[1]) if len(args) > 1 and args[1].isdigit() else 1
        out = wave(d, n, save="--save" in args)
        names = [p.name for p, _ in out]
        if "--save" in args:
            print(f"wrote {write_gates()}")
            problems = check_wave(names)
            for line in problems:
                print("  " + line)
            print(f"wave {n}: {len(problems)} problems")
            print_wave_lines(d, out)
    elif cmd == "gates":
        print(json.dumps(gate_lines(), indent=1))
    elif cmd == "budget":
        print_budget(d)
    elif cmd == "plans":
        generate(quiet="-q" in args)
        check()
    elif cmd == "check":
        check()
    else:
        raise SystemExit(__doc__)
