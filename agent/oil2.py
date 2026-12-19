"""Oil for the whole run: the fluid budget per stage, the oil fields' decline, and the second
refinery step of the main block (docs/oil2.md).

  bin/oil2                    list the plans
  bin/oil2 budget             crude, refineries, cracking and chemical plants per stage (recipes from world.db)
  bin/oil2 fields [H]         crude per second of every well over the next H hours (default 12)
  bin/oil2 all [-q]           generate every oil2 plan in build order, draw, check
  bin/oil2 PLAN [-q]          generate one plan (the plans before it must exist)
  bin/oil2 check [PLAN...]    overlaps, fluids, power, with oil-advanced as context (see check())
  bin/oil2 needs              research and electric load of each plan (one small read-only query each)

Plans (build order):
  oil-refinery-2   two more refineries (advanced processing) east of the block, two light-oil
                   crackers, a crude tank and a gas tank; joins oil-advanced's headers.
  oil2-plastic     three chemical plants on plastic south of the block, gas from the gas header,
                   fast inserters; plastic belt west and up x = 35 into the bus lane's tail.
  oil2-coal        electric drills on the free coal of the home patch, a belt to oil2-plastic.
  oil2-ne-well     the lone well at (205,-161): pumpjack, poles, pipe to the crude network.
  oil2-balance     the block's self-regulation: sulfur lane x = 38 to the robot fab, a gated
                   petroleum sink (solid fuel into chests while lubricant is low) and the circuit
                   gate of the heavy-oil cracker (only while the lubricant tank is high).

  bin/oil2 fit [--dry]        lay the circuit wires and conditions the oil plans name (a worker,
                              agent/rocket.py's fit actions); idempotent
  bin/oil2 flow               10-minute flow per minute of crude, gas, oils, sulfur, plastic, acid,
                              batteries, robots, and the state of every refinery/plant of the block

The router, the fluid model and the checker are agent/oil.py's; nothing there is changed.
"""
import json
import math
import sys
from collections import defaultdict

from . import layout, oil
from .layout import OPPOSITE, PLANS, STEP
from .oil import DIRS, PROTOS, connections, footprint, load

# --- the budget ---------------------------------------------------------------------------

# Read from the game (prototypes, 2.1.25): crafting speed 1 for refinery and chemical plant,
# 420 kW and 210 kW; pumps and offshore pumps 1200/s; pumpjack 1 cycle/s at speed 1, crude-oil
# normal 300000, minimum 60000, 10 depleted per cycle; productivity module 3 +10 %, module 1 +4 %.
REFINERY_KW, CHEM_KW, PUMPJACK_KW = 420, 210, 90
OFFSHORE = 1200
NORMAL, MINIMUM, DEPLETE = 300000, 60000, 10
PURPLE_YELLOW = 19.3 / 60      # packs/s each (agent/late.py stage 1: three pack machines)
BLUE = 30 / 60
PART_RATE = 0.0333             # rocket parts/s of the rocket block's rows (docs/rocket.md)
PARTS_SATELLITE = 72           # parts per launch with 4 productivity module 3 in the silo
PARTS_FIRST = 87               # with 4 productivity module 1 (docs/rocket.md)

# Items made from other items (recipe = item unless named); everything else is a leaf.
MADE = {"chemical-science-pack": None, "production-science-pack": None, "utility-science-pack": None,
        "rail": None, "iron-stick": None, "electric-furnace": None, "productivity-module": None,
        "processing-unit": None, "flying-robot-frame": None, "low-density-structure": None,
        "electric-engine-unit": None, "engine-unit": None, "battery": None, "advanced-circuit": None,
        "electronic-circuit": None, "copper-cable": None, "iron-gear-wheel": None, "pipe": None,
        "rocket-part": None, "satellite": None, "accumulator": None, "solar-panel": None, "radar": None,
        "rocket-fuel": None, "solid-fuel": "solid-fuel-from-light-oil", "sulfuric-acid": None,
        "plastic-bar": None, "sulfur": None, "lubricant": None}
CHEMISTRY = ["plastic-bar", "sulfur", "sulfuric-acid", "lubricant", "solid-fuel", "battery"]


def recipes():
    from .world import connect
    db = connect()
    ing, out, sec = defaultdict(list), {}, {}
    for r, i, a, f in db.execute("select recipe, item, amount, fluid from ingredient"):
        ing[r].append((i, a))
    for r, i, a, f in db.execute("select recipe, item, amount, fluid from product"):
        out.setdefault(r, {})[i] = a
    for n, s in db.execute("select name, seconds from recipe"):
        sec[n] = s
    return ing, out, sec


def expand(want):
    """Per-second flows of everything needed for `want` ({item: per second}), down to plates,
    ores, coal and the three oils and water. Returns {item: per second} for every item."""
    ing, out, _ = recipes()
    need = defaultdict(float)
    for k, v in want.items():
        need[k] += v
    # Topological order: an item before its ingredients.
    order, seen = [], set()

    def visit(item):
        if item in seen or item not in MADE:
            return
        seen.add(item)
        for i, _ in ing[MADE[item] or item]:
            visit(i)
        order.append(item)
    for item in list(MADE):
        visit(item)
    for item in reversed(order):
        r = MADE[item] or item
        crafts = need[item] / out[r][item]
        for i, a in ing[r]:
            need[i] += crafts * a
    return need


def refining(gas, light, heavy, basic=False):
    """Refineries for gas/light/heavy per second with full cracking (the least crude):
    {refineries, crude, heavy_cracking, light_cracking (plants), water, kW}."""
    if basic:
        r = gas / 9
        return {"refineries": r, "crude": 20 * r, "heavy_cracking": 0, "light_cracking": 0, "water": 0}
    r = max(heavy / 5, (light + 0.75 * heavy) / 12.75, (gas + 0.5 * heavy + 2 * light / 3) / 19.5)
    hc = 5 * r - heavy                               # heavy oil to crack
    spare_light = 9 * r + 0.75 * hc - light
    lc = min(spare_light, max(0.0, (gas - 11 * r) * 1.5))   # light oil to crack
    return {"refineries": r, "crude": 20 * r, "heavy_cracking": hc / 20, "light_cracking": lc / 15,
            "water": 10 * r + 0.75 * hc + lc}


def stage_flows(want, basic=False):
    """Fluids and plants for `want` (items per second)."""
    need = expand(want)
    gas = need["petroleum-gas"]
    light = need["light-oil"]
    heavy = need["heavy-oil"]
    ref = refining(gas, light, heavy, basic)
    _, out, sec = recipes()
    plants = {}
    for item in CHEMISTRY:
        r = MADE[item] or item
        plants[item] = need[item] / out[r][item] * sec[r]
    water = ref["water"] + need["water"]
    n_chem = sum(plants.values()) + ref["heavy_cracking"] + ref["light_cracking"]
    kw = ref["refineries"] * REFINERY_KW + n_chem * CHEM_KW
    return {"need": need, "gas": gas, "light": light, "heavy": heavy, "ref": ref, "plants": plants,
            "water": water, "coal": need["coal"], "kw": kw}


SCIENCE = {"chemical-science-pack": BLUE, "production-science-pack": PURPLE_YELLOW,
           "utility-science-pack": PURPLE_YELLOW}


def launch(parts, satellite=True):
    """Items for one launch."""
    w = {"rocket-part": parts}
    if satellite:
        w["satellite"] = 1
    return w


def per_second(items, seconds):
    return {k: v / seconds for k, v in items.items()}


def merge(*ds):
    out = defaultdict(float)
    for d in ds:
        for k, v in d.items():
            out[k] += v
    return dict(out)


def stages():
    """(name, where, flows) for every stage of the run."""
    main_blue = {"chemical-science-pack": BLUE}
    main_late = dict(SCIENCE)
    rocket1 = {"rocket-part": PART_RATE}
    out = [("1 blue 30/min (basic processing)", "main", stage_flows(main_blue, basic=True)),
           ("2 blue 30 + purple/yellow 19.3/min (advanced)", "main", stage_flows(main_late)),
           ("3 first rocket: rocket block rows at 0.0333 parts/s", "rocket", stage_flows(rocket1))]
    for minutes in (34, 30, 20):
        out.append((f"4 satellite every {minutes} min ({PARTS_SATELLITE} parts + satellite)", "rocket",
                    stage_flows(per_second(launch(PARTS_SATELLITE), minutes * 60))))
    return out


def budget():
    print("Per second, from the recipes in runtime/world.db. Refineries on advanced processing with every")
    print("surplus heavy and light oil cracked (the least crude); 'basic' = basic oil processing.")
    print()
    hdr = f"{'stage':54} {'crude':>6} {'refin':>6} {'hcrk':>5} {'lcrk':>5} {'plast':>6} {'sulf':>5} {'acid':>6} {'lube':>5} {'sfuel':>5} {'batt':>5} {'water':>6} {'coal':>5} {'MW':>5}"
    print(hdr)
    rows = stages()
    for name, where, f in rows:
        n, r, p = f["need"], f["ref"], f["plants"]
        print(f"{name:54} {r['crude']:6.1f} {r['refineries']:6.2f} {r['heavy_cracking']:5.2f} {r['light_cracking']:5.2f} "
              f"{n['plastic-bar']:6.2f} {n['sulfur']:5.2f} {n['sulfuric-acid']:6.1f} {n['lubricant']:5.2f} "
              f"{n['solid-fuel']:5.2f} {n['battery']:5.2f} {f['water']:6.1f} {n['coal']:5.2f} {f['kw'] / 1000:5.2f}")
    print()
    print("chemical plants (busy, by recipe):")
    for name, where, f in rows:
        print(f"  {name:52} " + ", ".join(f"{k} {v:.2f}" for k, v in f["plants"].items() if v > 0.005))
    # One launch, in crude.
    for parts, sat, label in ((100, False, "rocket, 100 parts, no modules"), (PARTS_FIRST, False, "first rocket, 87 parts (4 x module 1)"),
                              (PARTS_SATELLITE, True, "launch with satellite, 72 parts (4 x module 3)")):
        f = stage_flows(launch(parts, sat))
        print(f"{label:52} crude {f['ref']['crude']:9.0f}  plastic {f['need']['plastic-bar']:6.0f}  "
              f"light {f['light']:7.0f}  coal {f['coal']:6.0f}")
    print()
    main = rows[1][2]["ref"]["crude"]
    for name, where, f in rows[3:]:
        tot = main + f["ref"]["crude"]
        print(f"main block (stage 2) + {name[2:]:44} = crude {tot:6.1f}/s")


# --- the fields ---------------------------------------------------------------------------

# Well amounts read from the game at tick 531219 (2.46 h), 2026-12-19 (`bin/oil2 fields --live` re-reads).
WELLS = {
    "east": {(180, -24): 369244, (167, -22): 233427, (168, -19): 250896, (172, -16): 368998},
    "west": {(-253, -159): 401558, (-238, -157): 232388, (-257, -151): 398591, (-250, -152): 720806,
             (-249, -145): 393832, (-252, -143): 306885},
    "ne-lone": {(205, -161): 222032},
    "s-lone": {(80, 139): 228588},
}
NOW_H = 531219 / 216000

LIVE_LUA = r'''
local s = game.surfaces[1]
local out = {tick = game.tick, wells = {}}
for _, box in pairs({{{160,-30},{190,-10}}, {{-262,-164},{-232,-137}}, {{200,-166},{210,-156}}, {{75,134},{85,144}}}) do
  for _, e in pairs(s.find_entities_filtered{area = box, name = "crude-oil"}) do
    table.insert(out.wells, {math.floor(e.position.x), math.floor(e.position.y), e.amount})
  end
end
rcon.print(helpers.table_to_json(out))
'''


def live_wells():
    """Re-read the wells (4 small bounded areas, read-only)."""
    from . import rcon
    got = json.loads(rcon.lua(LIVE_LUA).strip())
    found = {(x, y): a for x, y, a in got["wells"]}
    for field in WELLS.values():
        for t in field:
            if t in found:
                field[t] = found[t]
    return got["tick"] / 216000


def field_rate(amounts, hours, bonus=0.0, speed=0.0):
    """Crude per second of wells after `hours` of pumping (mining productivity `bonus`,
    speed modules `speed`): each cycle takes 10 from the amount, down to the minimum."""
    total = 0.0
    for a in amounts:
        left = max(MINIMUM, a - DEPLETE * 3600 * hours * (1 + speed))
        total += 10 * left / NORMAL * (1 + speed) * (1 + bonus)
    return total


def field_total(amounts):
    """Crude a well gives while it falls to the minimum (independent of speed):
    sum over cycles of amount/30000 = (a^2 - min^2) / (2 * 10 * 30000)."""
    return sum((a * a - MINIMUM * MINIMUM) / (2 * DEPLETE * NORMAL / 10) for a in amounts if a > MINIMUM)


def fields(hours=12):
    print(f"crude per second after H hours of pumping (now {NOW_H:.2f} h game time; the jacks are not built yet)")
    print(f"{'field':10} {'wells':>5} " + " ".join(f"{h:>6}" for h in range(0, hours + 1, 2)) + "   to floor   floor/s")
    for name, wells in WELLS.items():
        a = list(wells.values())
        print(f"{name:10} {len(a):5} " + " ".join(f"{field_rate(a, h):6.1f}" for h in range(0, hours + 1, 2))
              + f"   {field_total(a) / 1000:7.0f}k   {2 * len(a):6.1f}")
    allw = [a for w in WELLS.values() for a in w.values()]
    print(f"{'all':10} {len(allw):5} " + " ".join(f"{field_rate(allw, h):6.1f}" for h in range(0, hours + 1, 2))
          + f"   {field_total(allw) / 1000:7.0f}k   {2 * len(allw):6.1f}")
    for label, bonus in (("+20 % (mining-productivity 1, 2)", 0.2), ("+30 % (mining-productivity 1..3)", 0.3)):
        print(f"{label:34} " + " ".join(f"{field_rate(allw, h, bonus):6.1f}" for h in range(0, hours + 1, 2)))
    print(f"{'2 x speed module 1 in every jack':34} " + " ".join(f"{field_rate(allw, h, 0, 0.4):6.1f}" for h in range(0, hours + 1, 2)))
    print(f"{'2 x speed module 3 in every jack':34} " + " ".join(f"{field_rate(allw, h, 0, 1.0):6.1f}" for h in range(0, hours + 1, 2)))
    # Cumulative crude from the four fields in the first H hours.
    cum = sum(field_rate(allw, m / 60) * 60 for m in range(hours * 60))
    print(f"crude pumped in the first {hours} h from all wells (no bonus): {cum / 1000:.0f}k")


# --- plans --------------------------------------------------------------------------------

# oil2-balance: lubricant tank levels (of 25,000) that gate the block. Below LUBE_LOW the gas
# sink runs (the refineries keep making heavy oil although plastic and sulfur are backed up);
# above LUBE_HIGH the heavy-oil cracker may take heavy oil (the lubricant plant comes first).
LUBE_LOW, LUBE_HIGH = 15000, 20000
NAMES = ["oil-refinery-2", "oil2-plastic", "oil2-coal", "oil2-ne-well", "oil2-balance"]
DOC = {
    "oil-refinery-2": "Main refinery block, step 2: two more refineries on advanced oil processing (x 86 and 93) and two "
                      "light-oil crackers (x 92 and 99) east of oil-advanced, on its crude, water, heavy, light and gas "
                      "headers; a crude tank and a petroleum-gas tank. Brings the block to 4 refineries = 80 crude/s.",
    "oil2-plastic": "Three chemical plants on plastic south of the refinery block (y -124), gas by pipe from the gas header, "
                    "fast inserters; the plastic belt runs west and up x = 35 into the tail of the bus's plastic lane; coal "
                    "comes on a belt from oil2-coal (inlet at the west end of the coal belt).",
    "oil2-coal": "Electric drills on the free coal of the home patch and a belt to oil2-plastic's coal inlet "
                 "(interim: the long-term coal is the north-west field, docs/oil2.md).",
    "oil2-ne-well": "The lone well at (205,-161): pumpjack, poles, a pipe into the crude network of the refinery block.",
    "oil2-balance": "Self-regulation of the main refinery block: the sulfur lane x = 38 from the block to the robot fab's "
                    "acid tap (39,-188.5); a petroleum sink (chemical plant on solid fuel from gas, two steel chests) "
                    "enabled by a red wire from the lubricant tank while lubricant < %d, so a full gas network never "
                    "starves the lubricant; the heavy-oil cracker enabled only while lubricant > %d (fit list). "
                    "bin/oil2 fit lays the wires and conditions (circuit-network)." % (LUBE_LOW, LUBE_HIGH),
}
EXTENT_LIMIT = 300            # a fluid segment's width/height we allow (game: 320, default_pipeline_extent)

REF_Y = oil.REF_Y             # -136: top row of the refineries
# East of the east-iron plate belt (x = 94, north to y = -152, then west): a block of its own,
# with its own headers, joined to the old block's crude, gas and water by pipes under that belt.
REFS2 = [96, 102]             # new refineries (top-left x)
HCRACK2 = 96                  # heavy-oil cracker (top-left x) on the chemical row y = -149
CRACK2 = [103, 110]           # light-oil crackers
CY = oil.CHEM_Y               # -149
GAS_ROW, HEAVY_ROW, LIGHT_ROW = oil.GAS_ROW, oil.GAS_ROW - 2, oil.GAS_ROW - 4   # -138, -140, -142
CRUDE_ROW = oil.CRUDE_ROW     # -130
PL_Y = -123                   # oil2-plastic: top row of the plastic plants (gas header on PL_Y - 2)
PLASTIC2 = [66, 70, 74]       # their top-left x
BUS_PLASTIC_TAIL = (35, -138) # the belt that feeds the bus's plastic lane (35, -139) from behind
COAL_BOX = (42, -52, 58, -38) # oil2-coal: where its drills may stand (free coal of the home patch)
NE_WELL_BOX = (200, -166, 210, -156)


def gone_plans():
    files = {q.stem: json.loads(q.read_text(encoding="utf-8")).get("replaces", []) for q in sorted(PLANS.glob("*.json"))}
    return files, {r for rep in files.values() for r in rep}


def context(*skip):
    """Every plan file but `skip`; of a plan and the plans it replaces, the later version
    (oil-advanced, not oil-refinery and oil-chemistry: our pipes join its headers)."""
    files, gone = gone_plans()
    return [n for n in files if n not in gone and n not in skip]


class O2Plan(oil.FluidPlan):
    """A FluidPlan that
    - sees oil-advanced's pipes and ports (later version wins, as in agent/late.py),
    - keeps its own later plans (in NAMES order) out of the way while regenerating,
    - never puts a pipe-to-ground on another plan's underground line, nor dives under another
      plan's pipe-to-ground (the checker takes the first one on a line as the partner),
    - but may lay a plain pipe on the surface over another plan's underground pipe (the game allows it)."""

    def __init__(self, name):
        oil.register_sizes(oil.OIL_ITEMS + ["fast-inserter", "electric-mining-drill"])
        later = set(NAMES[NAMES.index(name):])
        files, gone = gone_plans()
        self.foreign_dive = set()
        super().__init__(name, DOC[name], reserve=[n for n in files if n not in later and n not in gone])

    def _foreign(self):
        later = NAMES[NAMES.index(self.name):]
        ents = [e for _, e in load(context(*later))]
        nets, _ = oil.fluid_networks(ents)
        fluid_of = {}
        for net in nets:
            fs = [f for f in net["fluids"] if f]
            for n, _ in net["members"]:
                fluid_of[n] = fs[0] if len(fs) == 1 else "?"
        for n, e in enumerate(ents):
            fl = oil.box_fluids(e)
            for box, tile, d, kind, _ in connections(e):
                if e["item"] in oil.PIPES:
                    if kind == "normal":
                        self.pipe[tile] = (e.get("fluid") or fluid_of.get(n, "?"), e["item"], e.get("dir", "north"))
                elif kind == "normal":
                    dx, dy = STEP[d]
                    self.port[(tile[0] + dx, tile[1] + dy)] = (fl.get(box) or e.get("fluid") or "?", OPPOSITE[d])
        for t, name in self.world.solid.items():
            if t not in self.pipe and (name in oil.PIPES or name in ("boiler", "steam-engine", "offshore-pump", "storage-tank")):
                self.pipe[t] = ("?", "pipe", "north")
        at = {footprint(e)[0]: e for e in ents if e["item"] == "pipe-to-ground"}
        for (x, y), e in at.items():
            dx, dy = STEP[OPPOSITE[e.get("dir", "north")]]
            for k in range(1, 11):
                other = at.get((x + dx * k, y + dy * k))
                if other is not None and other.get("dir") == OPPOSITE[e.get("dir", "north")]:
                    for j in range(1, k):
                        self.foreign_dive.add((x + dx * j, y + dy * j))
                    break

    def can_pipe(self, t, fluid, avoid=()):
        return self._free(t, avoid) and not self.dive.get(t) and all(self._touch_ok(t, fluid, d) for d in DIRS)

    def can_ptg(self, t, fluid, facing, avoid=()):
        return super().can_ptg(t, fluid, facing, avoid) and t not in self.foreign_dive and not self.dive.get(t)

    def _under_clear(self, a, b, axis):
        if not super()._under_clear(a, b, axis):
            return False
        dx, dy = (b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1])
        t = (a[0] + dx, a[1] + dy)
        while t != b:
            if (t in self.pipe and self.pipe[t][1] == "pipe-to-ground") or self.dive.get(t):
                return False
            t = (t[0] + dx, t[1] + dy)
        return True

    def header(self, a, b, fluid):
        """A straight run of plain pipes; it may cross over underground pipes (ours and others')."""
        dx, dy = (b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1])
        t = tuple(a)
        while True:
            if not (self._free(t, ()) and all(self._touch_ok(t, fluid, d) for d in DIRS)):
                self.problems.append(f"{fluid} header blocked at {t}")
            self.lay_pipe(t, fluid)
            if t == tuple(b):
                break
            t = (t[0] + dx, t[1] + dy)

    def port_tile(self, n, fluid):
        (t, into, _), = self.ports(n, fluid)
        return t, into

    def check(self):
        tmp = oil.RUNTIME / f"{self.name}.check.json"
        tmp.write_text(json.dumps({"name": self.name, "entities": self.entities}), encoding="utf-8")
        try:
            return check_files([str(tmp)], skip=NAMES[NAMES.index(self.name):], verbose=False)
        finally:
            tmp.unlink()


def connect_tank(p, fluid, tx, ty):
    """A storage tank with its top-left at tx, ty, piped from its nearest free port to our `fluid` pipes."""
    n = p.machine("storage-tank", tx, ty, fluid=fluid)
    if n is None:
        return
    own = p.network_goals(fluid, near=(tx, ty), limit=30)
    best = None
    for t, into, _ in p.ports(n):
        if p.can_pipe(t, fluid) and own:
            d = min(abs(t[0] - g[0]) + abs(t[1] - g[1]) for g in own)
            if best is None or d < best[0]:
                best = (d, t, into)
    if best:
        p.connect((best[1], best[2]), own, fluid, margin=6)
    else:
        p.problems.append(f"{fluid} tank at {tx},{ty}: no free port")


def oil_refinery_2():
    p = O2Plan("oil-refinery-2")
    y = REF_Y
    # Phase 0: machines and poles.
    p.phase = 0
    refs = [p.machine("oil-refinery", x, y, recipe="advanced-oil-processing") for x in REFS2]
    heavy = p.machine("chemical-plant", HCRACK2, CY, recipe="heavy-oil-cracking")
    cracks = [p.machine("chemical-plant", x, CY, recipe="light-oil-cracking") for x in CRACK2]
    if None in refs + cracks + [heavy]:
        return p
    p.wire((oil.REFINERIES[-1] - 1, y + 2), (REFS2[0] - 1, y + 2))         # from oil-refinery's pole between its refineries
    p.wire((REFS2[0] - 1, y + 2), (REFS2[1] - 1, y + 2))
    p.wire((REFS2[1] - 1, y + 2), (HCRACK2 + 3, CY + 1))
    for a, b in zip([HCRACK2] + CRACK2, CRACK2):
        p.wire((a + 3, CY + 1), (b + 3, CY + 1))
    # Phase 1: headers first (the dives go under them), then the refineries' risers and dives.
    p.phase = 1
    crude_ports = [p.port_tile(n, "crude-oil")[0] for n in refs]
    gas_ports = [p.port_tile(n, "petroleum-gas")[0] for n in refs]
    x0 = REFS2[0]
    p.header((crude_ports[0][0], CRUDE_ROW), (crude_ports[-1][0], CRUDE_ROW), "crude-oil")
    gas_end = max(CRACK2[-1], gas_ports[-1][0])
    p.header((x0, GAS_ROW), (gas_end, GAS_ROW), "petroleum-gas")
    p.header((x0, HEAVY_ROW), (REFS2[-1], HEAVY_ROW), "heavy-oil")
    p.header((HCRACK2, LIGHT_ROW), (CRACK2[-1] + 4, LIGHT_ROW), "light-oil")
    for n in refs:
        t, _ = p.port_tile(n, "crude-oil")
        p.lay_pipe(t, "crude-oil")
        t, _ = p.port_tile(n, "petroleum-gas")
        p.lay_pipe(t, "petroleum-gas")
        t, _ = p.port_tile(n, "heavy-oil")
        oil._dive(p, t[0], t[1], HEAVY_ROW + 1, "heavy-oil")
        t, _ = p.port_tile(n, "light-oil")
        oil._dive(p, t[0], t[1], LIGHT_ROW + 1, "light-oil")
    # Water: each refinery's inlet dives under the crude header to a water header on y = -128.
    wports = [p.port_tile(n, "water")[0] for n in refs]
    for t in wports:
        oil._dive(p, t[0], t[1], CRUDE_ROW + 1, "water")
    p.header((wports[0][0], CRUDE_ROW + 2), (wports[-1][0], CRUDE_ROW + 2), "water")
    # Crackers as oil-advanced's: water on top; heavy oil up a riser and under the light header
    # into the heavy header, light oil out down into the light header; light oil up a riser into
    # the light header, gas out down under light and heavy into the gas header.
    p.phase = 2
    x = HCRACK2
    p.lay_pipe((x, CY - 1), "water")
    p.lay_pipe((x, CY - 2), "water")
    for t in [(x + 2, CY - 1), (x + 3, CY - 1)] + [(x + 4, yy) for yy in range(CY - 1, LIGHT_ROW - 1)]:
        p.lay_pipe(t, "heavy-oil")
    oil._dive(p, x + 4, LIGHT_ROW - 1, HEAVY_ROW - 1, "heavy-oil")
    for yy in range(CY + 3, LIGHT_ROW):
        p.lay_pipe((x, yy), "light-oil")
    for x in CRACK2:
        p.lay_pipe((x, CY - 1), "water")
        p.lay_pipe((x, CY - 2), "water")
        for t in [(x + 2, CY - 1), (x + 3, CY - 1)] + [(x + 4, yy) for yy in range(CY - 1, LIGHT_ROW)]:
            p.lay_pipe(t, "light-oil")
        oil._dive(p, x, CY + 3, GAS_ROW - 1, "petroleum-gas")
    chain = [HCRACK2] + CRACK2
    for a, b in zip(chain, chain[1:]):
        p.lay_pipe((a + 1, CY - 2), "water", "pipe-to-ground", "west")
        p.lay_pipe((b - 1, CY - 2), "water", "pipe-to-ground", "east")
        for xx in range(a + 2, b - 1):
            p.dive[(xx, CY - 2)].add("x")
    # Phase 3: the joins to the old block, under the east-iron belt at x = 94: crude and gas
    # headers to theirs, water to oil-advanced's chemical row (its water chain on y = -151).
    p.phase = 3
    p.connect(((crude_ports[0][0] - 1, CRUDE_ROW), "east"),
              p.network_goals("crude-oil", foreign="only", box=(oil.REFINERIES[0], CRUDE_ROW - 2, REFS2[0], CRUDE_ROW + 2)),
              "crude-oil", margin=12)
    p.connect(((x0 - 1, GAS_ROW), "east"),
              p.network_goals("petroleum-gas", foreign="only", box=(oil.REFINERIES[0], GAS_ROW, REFS2[0], GAS_ROW)),
              "petroleum-gas", margin=12)
    p.connect(((HCRACK2 - 1, CY - 2), "east"),
              p.network_goals("water", foreign="only", near=(HCRACK2, CY - 2), limit=60), "water", margin=15)
    p.connect(((wports[0][0] - 1, CRUDE_ROW + 2), "east"),
              p.network_goals("water", foreign="only", box=(oil.REFINERIES[0], CRUDE_ROW, REFS2[0], CRUDE_ROW + 10)),
              "water", margin=20)
    # Phase 4: buffer tanks at the east ends of the crude and gas headers.
    p.phase = 4
    connect_tank(p, "crude-oil", crude_ports[-1][0] + 3, CRUDE_ROW - 1)
    connect_tank(p, "petroleum-gas", CRACK2[-1] + 6, GAS_ROW + 1)
    return p


def oil2_plastic():
    p = O2Plan("oil2-plastic")
    y = PL_Y
    p.phase = 0
    plants = [p.machine("chemical-plant", x, y, recipe="plastic-bar") for x in PLASTIC2]
    if None in plants:
        return p
    for x in [PLASTIC2[0] - 1] + [px + 3 for px in PLASTIC2]:
        p.add("small-electric-pole", x, y + 3)
    # From a pole of the refinery block itself (the nearest pole of any plan was one of a
    # turret group that reached no standing pole: bin/integrate power).
    block = [(round(e["x"] - 0.5), round(e["y"] - 0.5)) for n in ("oil-advanced",)
             for e in json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"]
             if e["item"] == "small-electric-pole"]
    near = min(block, key=lambda t: abs(t[0] - PLASTIC2[-1] - 3) + abs(t[1] - y - 3))
    p.wire(near, (PLASTIC2[-1] + 3, y + 3))
    # Gas: a header over the plants' gas inlets, one pipe to the gas network.
    p.phase = 1
    # (one row above the inlets: a header on the inlet row would touch the unused second inlets)
    inlets = [p.port_tile(n, "petroleum-gas")[0] for n in plants]
    for t in inlets:
        p.lay_pipe(t, "petroleum-gas")
    p.header((inlets[0][0], inlets[0][1] - 1), (inlets[-1][0], inlets[-1][1] - 1), "petroleum-gas")
    goals = p.network_goals("petroleum-gas", foreign="only", box=(oil.REFINERIES[0], GAS_ROW, 10 ** 6, GAS_ROW))
    p.connect(((inlets[-1][0] + 1, inlets[-1][1] - 1), "west"), goals, "petroleum-gas", margin=25)
    # Items: coal in by long-handed inserters from the far belt, plastic out by fast inserters onto the near belt.
    p.phase = 2
    for x in PLASTIC2:
        p.add("long-handed-inserter", x, y + 3, drop="north")
        p.add("fast-inserter", x + 1, y + 3, drop="south")
    p.belt([(PLASTIC2[-1] + 1, y + 4), (PLASTIC2[0], y + 4)])               # plastic runs west
    p.belt([(PLASTIC2[0] - 1, y + 5), (PLASTIC2[-1], y + 5)])               # coal runs east
    p.coal_inlet = (PLASTIC2[0] - 2, y + 5)
    p.phase = 3
    p.route((PLASTIC2[0] - 1, y + 4), BUS_PLASTIC_TAIL, last="north")
    oil.apply_taps(p)      # the v2 cell's plastic trunk (v2-feed-plastic-1) first
    return p


def oil2_coal():
    """Drills facing north on the free coal band of the home patch (rows -43..-41, between the
    drill rows of coal-1 and power-4), their outputs on one belt along y = -44 running east, then a
    route to oil2-plastic's coal inlet. Only spots whose 5x5 area holds coal and nothing else."""
    p = O2Plan("oil2-coal")
    q = json.loads((PLANS / "oil2-plastic.json").read_text(encoding="utf-8"))
    belts = [e for e in q["entities"] if e["item"] == "transport-belt" and e.get("dir") == "east"]
    if not belts:
        p.problems.append("oil2-plastic has no coal belt")
        return p
    head = min(belts, key=lambda e: e["x"])
    target = (math.floor(head["x"]) - 1, math.floor(head["y"]))
    x1, y1, x2, y2 = COAL_BOX
    spots = []
    for x in range(x1, x2 - 2):
        y = -43
        area = [p.world.ore.get((x + i, y + j)) for i in range(-1, 4) for j in range(-1, 4)]
        n = sum(1 for a in area if a and a[0] == "coal")
        if n < 12 or any(a and a[0] != "coal" for a in area):
            continue
        if all(p._can(x + i, y + j) for i in range(3) for j in range(3)) and p._can(x + 1, y - 1):
            spots.append((sum(a[1] for a in area if a and a[0] == "coal"), x))
    chosen = []
    for coal, x in sorted(spots, reverse=True):
        if all(abs(x - c) >= 3 for _, c in chosen):
            chosen.append((coal, x))
    # Only drills whose outputs can share one belt along y = -44 (free tiles between them).
    chosen = sorted(chosen, key=lambda c: c[1])
    run = []
    for coal, x in chosen:
        if run and not all(p._can(xx, -44) for xx in range(run[-1][1] + 1, x + 2)):
            run = []
        run.append((coal, x))
    if not run:
        p.problems.append(f"no room for coal drills in {COAL_BOX}")
        return p
    p.phase = 0
    for _, x in run:
        p.add("electric-mining-drill", x, -43, dir="north")
    first, last = run[0][1] + 1, run[-1][1] + 1
    for xx in range(first - 1, last + 3, 3):
        if p.add("small-electric-pole", xx, -45, optional=True):
            pass
    poles = [(round(e["x"] - 0.5), round(e["y"] - 0.5)) for e in p.entities if e["item"] == "small-electric-pole"]
    for a, b in zip(poles, poles[1:]):
        p.wire(a, b)
    if poles:
        p.wire(p.nearest_pole(*poles[0]), poles[0])
    p.phase = 1
    p.belt([(first, -44), (last, -44)])
    p.route((last + 1, -44), target, last="east")
    p.drills = len(run)
    p.coal = sum(c for c, _ in run)
    p.description += f" ({len(run)} drills = {0.5 * len(run):.1f} coal/s; about {p.coal // 1000}k coal in their areas)"
    return p


def oil2_ne_well():
    p = O2Plan("oil2-ne-well")
    goals = p.network_goals("crude-oil", foreign=True, box=(REFS2[0], CRUDE_ROW - 4, 10 ** 6, CRUDE_ROW + 4))
    # Power: a straight pole line from oil-refinery-2's last chemical-row pole east to the well
    # (Plan.wire would rather follow other plans' pole lines round by the south).
    feed = (CRACK2[-1] + 3, CY + 1)
    wx, wy = min(oil.wells(p.world, NE_WELL_BOX))[0]
    end = (wx - 4, feed[1])
    p.phase = 0
    p.poles([feed, end], step=7)
    p.nearest_pole = lambda x, y, built=True: end
    n, total = oil.pumpjack_field(p, NE_WELL_BOX, goals)
    p.description += f" ({n} pumpjack, {total}% = {total / 10:.1f} crude/s when planned)"
    return p


# oil2-balance ------------------------------------------------------------------------------
# The sulfur lane x = 38 north of the block was blue-pack's and went with it (retired
# 2026-12-20); the robot fab's acid plant taps it at the splitter (39,-188.5).
SULFUR_LANE = (oil.BUS_SULFUR[0], oil.BUS_SULFUR[1] - 1, -188)   # x, first and last tile row
LUBE_TANK = (oil.LUBE_X - 6 + 1.5, CY + 1.5)                       # oil-advanced's lubricant tank (52.5,-147.5)
LUBE_PLANT = (oil.LUBE_X + 1.5, CY + 1.5)                          # (58.5,-147.5)
HEAVY_CRACKER = (oil.HEAVY_CRACK_X + 1.5, CY + 1.5)                # (65.5,-147.5), the one on the lubricant's heavy oil
SINK = (oil.LUBE_X - 6, CY + 6)                                    # top-left of the gas sink, 6 south of the tank


def oil2_balance():
    p = O2Plan("oil2-balance")
    # Phase 0: the sulfur lane, block -> robot fab (one yellow belt: 900/min against ~30/min for
    # the fab's acid and 52.5/min for a v2 cell).
    p.phase = 0
    x, y1, y2 = SULFUR_LANE
    p.belt([(x, y1), (x, y2)], last="north")
    # Phase 1: the gas sink. Solid fuel from petroleum gas (20 gas -> 1 solid fuel, 1 s) into two
    # steel chests (4,800 solid fuel = 96,000 gas; later rocket fuel). Enabled only while the
    # lubricant tank is below LUBE_LOW: then a full gas network (plastic and sulfur backed up)
    # cannot stop the refineries, and their heavy oil goes to the lubricant plant.
    p.phase = 1
    sx, sy = SINK
    sink = p.machine("chemical-plant", sx, sy, dir="south", recipe="solid-fuel-from-petroleum-gas",
                     wire={"to": list(LUBE_TANK), "color": "red"},
                     condition={"signal": "lubricant", "signal_type": "fluid", "comparator": "<", "constant": LUBE_LOW})
    if sink is None:
        return p
    p.add("fast-inserter", sx + 3, sy + 1, drop="east")
    p.add("steel-chest", sx + 4, sy + 1)
    p.add("fast-inserter", sx + 5, sy + 1, drop="east")
    p.add("steel-chest", sx + 6, sy + 1)
    # One pole; it reaches robots-ring-04's medium pole (59.5,-143.5), 5 tiles east.
    p.add("small-electric-pole", sx + 3, sy)
    p.phase = 2
    (t, into, _), = p.ports(sink, "petroleum-gas")
    p.connect((t, into), p.network_goals("petroleum-gas", foreign="only", near=t, limit=60), "petroleum-gas", margin=25)
    return p


# Circuit settings on entities that stand in other plans of the block (agent/rocket.py's fit
# format: wire to, condition). The lubricant tank -> lubricant plant -> heavy-oil cracker, red.
FIT = [
    {"item": "storage-tank", "x": LUBE_TANK[0], "y": LUBE_TANK[1], "wire": {"to": list(LUBE_PLANT), "color": "red"}},
    {"item": "chemical-plant", "x": LUBE_PLANT[0], "y": LUBE_PLANT[1], "wire": {"to": list(HEAVY_CRACKER), "color": "red"}},
    {"item": "chemical-plant", "x": HEAVY_CRACKER[0], "y": HEAVY_CRACKER[1],
     "condition": {"signal": "lubricant", "signal_type": "fluid", "comparator": ">", "constant": LUBE_HIGH}},
]


def fit_list():
    """Every wire and condition the oil plans name: their entities' keys and FIT."""
    from .rocket import FIT_KEYS
    names = [n for n in NAMES if (PLANS / f"{n}.json").exists()]
    return [e for _, e in load(names) if any(k in e for k in FIT_KEYS)] + FIT


def fit(dry=False):
    """Lay what fit_list() names and the game lacks, by one worker (agent/rocket.py's actions)."""
    from . import build, rocket
    ents = fit_list()
    info = build.lua_json(rocket.FIT_LUA % json.dumps(ents))
    if not isinstance(info.get("entities"), list):
        info["entities"] = []
    kit = build.Kit(rocket.depot_stock(set()))
    cmds, notes = rocket.fit_orders(ents, info, kit)
    text = "; ".join(notes)
    if not cmds:
        return "fit: nothing to do" + (f" ({text})" if text else "")
    first = next(c for c in cmds if c["type"] == "walk")
    cmds = build.fetch(kit, (first["x"], first["y"])) + cmds
    n = sum(1 for c in cmds if c.get("endgame"))
    if dry:
        return f"fit: {n} actions" + (f" ({text})" if text else "")
    rocket.ensure_loaded()
    return f"fit: {rocket.send(cmds)} does {n} actions" + (f" ({text})" if text else "")


FLOW_LUA = r'''
local f, s = game.forces.player, game.surfaces[1]
local is, fs = f.get_item_production_statistics(s), f.get_fluid_production_statistics(s)
local ten = defines.flow_precision_index.ten_minutes
local out = {tick = game.tick, fluids = {}, items = {}, machines = {}}
local function flow(st, n)
  return {st.get_flow_count{name = n, category = "input", precision_index = ten, count = false},
          st.get_flow_count{name = n, category = "output", precision_index = ten, count = false}}
end
for _, n in pairs({"crude-oil", "petroleum-gas", "light-oil", "heavy-oil", "lubricant", "sulfuric-acid"}) do out.fluids[n] = flow(fs, n) end
for _, n in pairs({"plastic-bar", "sulfur", "battery", "electric-engine-unit", "flying-robot-frame", "construction-robot", "solid-fuel"}) do out.items[n] = flow(is, n) end
local st = {}
for k, v in pairs(defines.entity_status) do st[v] = k end
for _, e in pairs(s.find_entities_filtered{area = {{40, -200}, {125, -115}}, name = {"oil-refinery", "chemical-plant", "storage-tank"}}) do
  local r = e.type == "assembling-machine" and e.get_recipe()
  local fl = {}
  for i = 1, e.fluids_count do local x = e.get_fluid(i); if x then fl[x.name] = math.floor(x.amount) end end
  out.machines[#out.machines + 1] = {e.name, e.position.x, e.position.y, r and r.name or "", st[e.status] or "", fl,
                                     e.type == "assembling-machine" and not e.is_crafting() and e.status == defines.entity_status.disabled_by_control_behavior}
end
rcon.print(helpers.table_to_json(out))
'''


def flow():
    """10-minute flow per minute and the block's machines (one bounded read-only query)."""
    from . import build
    d = build.lua_json(FLOW_LUA)
    print(f"tick {d['tick']}: 10-minute flow per minute (made / used)")
    for k, (a, b) in list(d["fluids"].items()) + list(d["items"].items()):
        print(f"  {k:22} {a:8.1f} {b:8.1f}")
    for name, x, y, recipe, status, fl, _ in sorted(d["machines"], key=lambda m: (m[2], m[1])):
        print(f"  {name:15} {x:6.1f},{y:7.1f} {recipe:30} {status:28} {fl}")


GENERATORS = {"oil-refinery-2": oil_refinery_2, "oil2-plastic": oil2_plastic, "oil2-coal": oil2_coal,
              "oil2-ne-well": oil2_ne_well,
              "oil2-balance": oil2_balance}


# --- checks -------------------------------------------------------------------------------

def check_files(paths, skip=(), verbose=True):
    """oil.check with the context of `context()` (oil-advanced, not the plans it replaces)."""
    names = [str(x) for x in paths]
    mine = load(names)
    own_names = {json.loads(open(PLANS / f"{n}.json" if "/" not in n else n, encoding="utf-8").read())["name"] for n in names}
    other = load(context(*own_names, *skip))
    ents = [e for _, e in mine] + [e for _, e in other]
    own = range(len(mine))
    problems, seen = [], {}
    for n, e in enumerate(ents):
        for t in footprint(e):
            if t in seen:
                m = seen[t]
                same = (ents[m]["item"] == e["item"] and len(footprint(e)) == 1) or e.get("replace") or ents[m].get("replace")
                if (n in own or m in own) and not same:
                    problems.append(f"overlap at {t}: {ents[m]['item']} and {e['item']}")
            else:
                seen[t] = n
    from .world import World
    anchors = oil.world_poles(World())
    for _, e in other:
        proto = PROTOS.entity(e["item"])
        if proto and proto["type"] == "electric-pole":
            anchors.append((e["x"], e["y"], proto["wire"]))
    # Pipe problems (pairs) are reported for every plan given; keep those on our tiles.
    ours = {t for _, e in mine for t in footprint(e)}
    for q in oil.check_fluids(ents, own)[0]:
        import re
        m = re.search(r"at \((-?\d+), (-?\d+)\)", q)
        if ("dives into" in q or "no partner" in q) and m and (int(m.group(1)), int(m.group(2))) not in ours:
            continue
        problems.append(q)
    problems += oil.check_power(ents, own, anchors)
    problems += check_segments(names, skip)
    if verbose:
        print(f"check {', '.join(names)}: {len(mine)} entities, " + (f"{len(problems)} problems" if problems else "ok"))
        for q in problems:
            print("  " + q)
    return problems


def segments(names, skip=()):
    """Fluid segments (pipes and tanks joined; pumps and machines end them) that hold a pipe of
    the named plans, with every plan as context: [(width, height, box)]."""
    mine = [e for _, e in load(names)]
    own_names = {json.loads(open(PLANS / f"{n}.json" if "/" not in n else n, encoding="utf-8").read())["name"] for n in names}
    others = [e for _, e in load(context(*own_names, *skip))]
    kinds = ("pipe", "pipe-to-ground", "storage-tank")
    ents = [e for e in mine if (PROTOS.entity(e["item"]) or {}).get("type") in kinds]
    n_mine = len(ents)
    ents += [e for e in others if (PROTOS.entity(e["item"]) or {}).get("type") in kinds]
    nets, _ = oil.fluid_networks(ents)
    out = []
    for net in nets:
        members = {n for n, _ in net["members"]}
        if not any(n < n_mine for n in members):
            continue
        tiles = [t for n in members for t in footprint(ents[n])]
        xs, ys = [t[0] for t in tiles], [t[1] for t in tiles]
        out.append((max(xs) - min(xs) + 1, max(ys) - min(ys) + 1, (min(xs), min(ys), max(xs), max(ys))))
    return out


def check_segments(names, skip=()):
    """Segments over the game's limit are problems; over EXTENT_LIMIT, a warning (printed)."""
    out = []
    for w, h, box in segments(names, skip):
        if max(w, h) > 320:
            out.append(f"fluid segment {w} x {h} over the game limit 320: {box}")
        elif max(w, h) > EXTENT_LIMIT:
            print(f"  warning: fluid segment {w} x {h} near the limit 320: {box}")
    return out


def check(names=None):
    names = [n for n in (names or NAMES) if (PLANS / f"{n}.json").exists()]
    return check_files(names)


# --- main ---------------------------------------------------------------------------------

def generate(name, quiet=False):
    p = GENERATORS[name]()
    if p.problems:
        print(p.draw())
        raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
    if not quiet:
        print(p.draw())
    path = p.save()
    print(path, len(p.entities), "entities:", p.bill())
    return p


def main():
    args = sys.argv[1:]
    if not args:
        for name in NAMES:
            print(f"{name:16} {DOC[name]}")
        print(__doc__.split("Plans")[0])
        return
    if args[0] == "budget":
        return budget()
    if args[0] == "block":
        from . import oil_block
        return oil_block.main(args[1:])
    if args[0] == "fields":
        if "--live" in args:
            global NOW_H
            NOW_H = live_wells()
        h = [a for a in args[1:] if a.isdigit()]
        return fields(int(h[0]) if h else 12)
    if args[0] == "check":
        sys.exit(1 if check(args[1:] or None) else 0)
    if args[0] == "fit":
        return print(fit(dry="--dry" in args))
    if args[0] == "flow":
        return flow()
    if args[0] == "needs":
        for name in NAMES:
            if (PLANS / f"{name}.json").exists():
                rows, kw = oil.needs(name)
                missing = sorted({str(t) for _, t, ok in rows if not ok})
                print(f"{name:16} {kw:6.0f} kW   needs: {', '.join(missing) or 'nothing (can be built now)'}")
        return
    want = NAMES if args[0] == "all" else [args[0]] if args[0] in NAMES else None
    if want is None:
        sys.exit(__doc__)
    made = [generate(n, "-q" in args) for n in want]
    check([p.name for p in made])
    for p in made:
        for w, h, box in segments([p.name]):
            print(f"  {p.name}: fluid segment {w} x {h} {box}")
