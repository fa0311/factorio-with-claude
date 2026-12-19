"""Factory v2: every science pack at 90 a minute, from repeatable blocks (docs/scale.md).

  bin/scale numbers [SPM]     machines, belts, raw input, power, labs at each technology level
  bin/scale blocks            the blocks of the site: ground, inputs, outputs, research, power
  bin/scale plans [-q]        generate plans/v2-*.json and check them (-q: no drawings)
  bin/scale check             check the saved v2 plans against every other plan
  bin/scale budget            iron cost of each block and the payback order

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

# Technology levels. `beacons` is how many beacons reach each machine (two speed-3 each).
LEVELS = {
    "A": {"label": "today + fast-inserter: assembler 2, steel furnace, no modules",
          "assembler": "assembling-machine-2", "furnace": "steel-furnace", "module": None, "beacons": 0,
          "lab_speed": 0.0, "lab_module": None, "mining": 0.0, "belt": "fast-transport-belt"},
    "B": {"label": "blue: + productivity-module 1 in assembler 2 / chemical plant, research-speed 1-2",
          "assembler": "assembling-machine-2", "furnace": "steel-furnace", "module": "productivity-module",
          "beacons": 0, "lab_speed": 0.5, "lab_module": None, "mining": 0.1, "belt": "fast-transport-belt"},
    "C": {"label": "purple: assembler 3 + 4x productivity-module 3, electric furnace 2x, research-speed 1-5",
          "assembler": "assembling-machine-3", "furnace": "electric-furnace", "module": "productivity-module-3",
          "beacons": 0, "lab_speed": 1.9, "lab_module": "productivity-module-3", "mining": 0.3,
          "belt": "express-transport-belt"},
    "D": {"label": "C + 8 beacons (2x speed-module 3) on every machine, research-speed 6",
          "assembler": "assembling-machine-3", "furnace": "electric-furnace", "module": "productivity-module-3",
          "beacons": 8, "lab_speed": 2.5, "lab_module": "productivity-module-3", "mining": 0.3,
          "belt": "express-transport-belt"},
}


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
    if level["module"] and slots and recipe not in NO_PRODUCTIVITY:
        p, s, c = MODULE[level["module"]]
        prod, speed, use = p * slots, s * slots, c * slots
    beacons = level["beacons"] if slots else 0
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
        if item in RAW or item in stop or item in OIL:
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
        if item not in RAW and item not in stop and item not in OIL:
            for i in d.recipes[RECIPE_FOR.get(item, item)]["in"]:
                visit(i)
        out.append(item)

    for item in list(d.recipes) + list(RAW) + list(OIL):
        if item in d.recipes or item in RAW or item in OIL:
            if item in RAW or item in OIL or item in d.recipes[RECIPE_FOR.get(item, item)]["out"] or True:
                try:
                    visit(item)
                except KeyError:
                    pass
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
    n = max(h / H, (h + (l - 0) / hl) / (H + L / hl) if True else 0)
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
        beacons += b * math.ceil(count - 1e-9) / 2 if b else 0      # a beacon is shared by about two machines... x8/2 = 4 each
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


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "numbers"
    d = Data()
    if cmd == "numbers":
        spm = float(args[1]) if len(args) > 1 and args[1][0].isdigit() else 90
        print_numbers(d, spm, [a for a in args[1:] if a in LEVELS])
    else:
        raise SystemExit(__doc__)
