"""The power roadmap past steam on the home coal: options per MW, the stage plans, and a watchdog
that tells the director which power stage is due next (docs/power2.md).

  bin/power2                     the roadmap: stages, what each needs, which plans exist / stand
  bin/power2 options             every way to make power compared per MW (numbers from the game)
  bin/power2 nuclear             reactor layouts, heat exchanger / turbine ratios, water, fuel, ore
  bin/power2 forecast            demand by factory stage against the roadmap's capacity
  bin/power2 watch [--json]      now: the coal clock, capacity, the plan to queue and the research
                                 to ask for (world.db + power.watch's one small RCON call)
  bin/power2 STAGE [-q]          generate plans/STAGE.json (refuses while a recipe is not researched)
  bin/power2 STAGE --dry [-q]    generate anyway into runtime/power2-dry/STAGE.json and check it there
  bin/power2 all                 generate every stage whose recipes are researched
  bin/power2 check [--dry]       bin/oil check + heat check of every power2 plan (or dry plan)
  bin/power2 protos              re-read the prototype numbers from the game (read-only)
  bin/power2 steam               the 2.1 steam ratio, one block's numbers, the waves and their coal
  bin/power2 steam N [--save]    wave N's site plans and big-pole lines (runtime/power2-dry/, or plans/)
  bin/power2 backbone [--save]   big poles base -> east ore, and the v2 grid's corridor spine
  bin/power2 uranium             uranium patches, the research chain, mine / centrifuge numbers
  bin/power2 ties [--dry]        pole islands (bin/doctor) wired to the grid, solar kept for remote small loads

Stages (plans/power2-*.json):
  power2-nw-3        13 more boilers / 26 engines on the north-west coal, fed by the surplus of the
                     coal-nw-* drills (no new drills), own offshore pump: NW steam to 59.4 MW
  power2-nw-line     a second, big-pole line from the north-west plant to the base (redundancy)
  power2-solar-N     a field of 6 x 5 tileable solar cells (18 x 16: 24 panels, 17 accumulators,
                     1 substation) near the base, wired by big poles to the nearest pole
  power2-nuclear-N   a tileable 2 x N reactor block on a shore (N=2: 480 MW, N=4: 1120 MW): heat
                     pipe spines, ribs of heat exchangers each feeding two turbines, water mains
                     from offshore pumps, fuel chests with inserters

All game numbers come from the prototypes (cached in runtime/power2-protos.json) and the recipe
and technology tables of runtime/world.db. A stage is generated only when every item it places
has its recipe enabled (world.db recipe table); --dry skips that test and writes outside plans/.
"""
import heapq
import json
import math
import sys
import time
from collections import Counter, defaultdict

from . import layout
from .power import BOILER_FEED
from .paths import ROOT, RUNTIME, write_atomic

PLANS = ROOT / "plans"
QUEUE = ROOT / "config" / "build-queue.json"   # read only: the director owns it
CACHE = RUNTIME / "power2-protos.json"
DRY = RUNTIME / "power2-dry"

BASE_CENTRE = (10, -60)
HOME_COAL_BOX = (20, -70, 70, -20)     # the home coal patch (32..54, -55..-31)
NW_COAL_BOX = (-450, -400, -380, -340)
LEAD_H = 4.0      # start the stage that replaces the home coal this many hours before it runs out
WARN = 0.75       # same thresholds as agent/power.py
URGENT = 0.92


# --- numbers from the game ------------------------------------------------------------------

PROTO_LUA = r'''
local out = {e = {}, fuel = {}}
local function try(t, k, f) local ok, v = pcall(f); if ok and v ~= nil then t[k] = v end end
for _, n in ipairs({"nuclear-reactor", "heat-exchanger", "steam-turbine", "heat-pipe", "solar-panel",
    "accumulator", "boiler", "steam-engine", "offshore-pump", "big-electric-pole", "medium-electric-pole",
    "small-electric-pole", "substation", "centrifuge", "storage-tank", "electric-mining-drill", "laser-turret"}) do
  local p = prototypes.entity[n]
  local r = {w = p.tile_width, h = p.tile_height}
  try(r, "use_w", function() return p.get_max_energy_usage() * 60 end)
  try(r, "gen_w", function() return p.get_max_power_output() * 60 end)
  try(r, "solar_w", function() return p.get_max_energy_production() * 60 end)
  try(r, "bonus", function() return p.neighbour_bonus end)
  try(r, "target_temp", function() return p.target_temperature end)
  try(r, "max_temp", function() return p.maximum_temperature end)
  try(r, "pump", function() return p.get_pumping_speed() * 60 end)
  try(r, "supply", function() return p.get_supply_area_distance() end)
  try(r, "wire", function() return p.get_max_wire_distance() end)
  try(r, "tank", function() return p.fluid_capacity end)
  try(r, "heat", function()
    local h = p.heat_buffer_prototype or (p.heat_energy_source_prototype and p.heat_energy_source_prototype.heat_buffer_prototype)
    return {max = h.max_temperature, sh = h.specific_heat, transfer = h.max_transfer * 60, min_work = h.min_working_temperature}
  end)
  try(r, "buffer", function() local e = p.electric_energy_source_prototype; return {j = e.buffer_capacity, out_w = p.get_max_energy_usage() * 60} end)
  try(r, "pollution", function()
    local s = p.electric_energy_source_prototype or p.burner_prototype
    return s.emissions_per_joule.pollution * p.get_max_energy_usage() * 60 * 60
  end)
  out.e[n] = r
end
for _, n in ipairs({"coal", "wood", "solid-fuel", "rocket-fuel", "nuclear-fuel", "uranium-fuel-cell"}) do
  out.fuel[n] = prototypes.item[n].fuel_value
end
local ore = prototypes.entity["uranium-ore"].mineable_properties
out.uranium_ore = {time = ore.mining_time, fluid = ore.required_fluid, amount = ore.fluid_amount}
local u = {}
for _, x in pairs(prototypes.recipe["uranium-processing"].products) do
  u[x.name] = x.amount * (x.shared_probability and (x.shared_probability.max - x.shared_probability.min) or 1) * (x.independent_probability or 1)
end
out.u235_share = u["uranium-235"] / (u["uranium-235"] + u["uranium-238"])
out.steam_hc = prototypes.fluid["steam"].heat_capacity
out.water_t = prototypes.fluid["water"].default_temperature
local s = game.surfaces[1]
out.day = {ticks = s.ticks_per_day, dusk = s.dusk, evening = s.evening, morning = s.morning, dawn = s.dawn, mult = s.solar_power_multiplier}
rcon.print(helpers.table_to_json(out))
'''


class Numbers:
    """Prototype numbers (one small read-only RCON call the first time, then the cache)."""

    def __init__(self):
        self.d = json.loads(CACHE.read_text()) if CACHE.exists() else None

    def load(self, fresh=False):
        if self.d is None or fresh:
            from . import rcon
            self.d = json.loads(rcon.lua(PROTO_LUA, timeout=30).strip())
            write_atomic(CACHE, json.dumps(self.d, indent=0, sort_keys=True))
        return self

    def e(self, name):
        return self.load().d["e"][name]

    @property
    def fuel(self):
        return self.load().d["fuel"]

    # steam
    @property
    def boiler_w(self):
        return self.e("boiler")["use_w"]

    @property
    def engine_w(self):
        return self.e("steam-engine")["gen_w"]

    def steam_per_s(self, watts, temp):
        """Steam (or water) per second that carries `watts` heated from water to `temp`."""
        return watts / ((temp - self.load().d["water_t"]) * self.d["steam_hc"])

    @property
    def pump(self):
        return self.e("offshore-pump")["pump"]

    @property
    def coal_per_mw_min(self):
        return 1e6 / self.fuel["coal"] * 60

    # nuclear
    @property
    def reactor_w(self):
        return self.e("nuclear-reactor")["use_w"]

    @property
    def hx_w(self):
        return self.e("heat-exchanger")["use_w"]

    @property
    def turbine_w(self):
        return self.e("steam-turbine")["gen_w"]

    @property
    def hx_steam(self):
        return self.steam_per_s(self.hx_w, self.e("heat-exchanger")["target_temp"])

    @property
    def turbine_steam(self):
        return self.steam_per_s(self.turbine_w, self.e("steam-turbine")["max_temp"])

    @property
    def cell_s(self):
        """Seconds one fuel cell lasts in one reactor (the neighbour bonus adds heat, not burn)."""
        return self.fuel["uranium-fuel-cell"] / self.reactor_w

    # solar
    def solar_shape(self):
        """(average output as a share of the peak, storage in peak-seconds per panel needed for
        a flat load equal to the average) for this surface's day."""
        day = self.load().d["day"]
        dusk, evening, morning, dawn = day["dusk"], day["evening"], day["morning"], day["dawn"]

        def light(x):
            if x <= dusk or x >= dawn:
                return 1.0
            if x < evening:
                return 1 - (x - dusk) / (evening - dusk)
            if x <= morning:
                return 0.0
            return (x - morning) / (dawn - morning)
        n = 20000
        lights = [light((i + 0.5) / n) for i in range(n)]
        avg = sum(lights) / n
        deficit = sum(max(0.0, avg - v) for v in lights) / n
        return avg, deficit * day["ticks"] / 60


N = Numbers()


# --- recipes and research (world.db) ------------------------------------------------------------

def db():
    from . import world
    return world.connect()


def enabled(items):
    """{item: recipe enabled} for the recipe of the same name (what the builder can make)."""
    con = db()
    out = {i: bool((con.execute("select enabled from recipe where name = ?", (i,)).fetchone() or (0,))[0]) for i in items}
    con.close()
    return out


RAW = {"iron-plate", "copper-plate", "steel-plate", "stone-brick", "stone", "plastic-bar", "sulfuric-acid",
       "iron-ore", "water", "coal", "wood", "uranium-fuel-cell", "petroleum-gas"}


def raw(counts):
    """Counter of raw materials for {item: n}, following the recipe named like the item."""
    con = db()
    out = Counter()

    def walk(item, n):
        rec = con.execute("select amount from product where recipe = ? and item = ?", (item, item)).fetchone()
        if item in RAW or not rec:
            out[item] += n
            return
        for ing, a in con.execute("select item, amount from ingredient where recipe = ?", (item,)):
            walk(ing, n * a / rec[0])
    for item, n in counts.items():
        walk(item, n)
    con.close()
    return out


def plates(counts):
    """Iron (steel counted as 5 iron), copper, steel, stone, petroleum gas (plastic 10 + 0.5 coal,
    sulfuric acid 1.5 via sulfur) for {item: n}."""
    r = raw(counts)
    return {"iron": r["iron-plate"] + 5 * r["steel-plate"] + r["iron-ore"] + 0.02 * r["sulfuric-acid"],
            "copper": r["copper-plate"], "steel": r["steel-plate"],
            "stone": r["stone"] + 2 * r["stone-brick"],
            "gas": 10 * r["plastic-bar"] + 1.5 * r["sulfuric-acid"], "wood": r["wood"]}


def tech_cost(name, seen=None):
    """Units x packs of a technology and every unresearched prerequisite: {pack: count}."""
    con = db()
    seen = set() if seen is None else seen
    out = Counter()

    def walk(t):
        if t in seen:
            return
        seen.add(t)
        row = con.execute("select researched, units, packs, requires from tech where name = ?", (t,)).fetchone()
        if not row or row[0]:
            return
        for pack in (row[2] or "").split(","):
            if pack and pack != "-":
                out[pack] += row[1] or 0
        for req in (row[3] or "").split(","):
            if req and req != "-":
                walk(req)
    walk(name)
    con.close()
    return out


def researched(names):
    """Live research state for a few technologies (one tiny RCON call); world.db's tech table
    is refreshed less often than its recipe table."""
    try:
        from . import rcon
        code = ("local f = game.forces.player; local o = {}; for _, n in ipairs(helpers.json_to_table([==[%s]==])) do "
                "local t = f.technologies[n]; o[n] = t and t.researched or false end; rcon.print(helpers.table_to_json(o))")
        return json.loads(rcon.lua(code % json.dumps(list(names)), timeout=10).strip())
    except Exception:  # offline: the table
        con = db()
        out = {n: bool((con.execute("select researched from tech where name = ?", (n,)).fetchone() or (0,))[0]) for n in names}
        con.close()
        return out


# --- options per MW -----------------------------------------------------------------------------

def nuclear_layout(n_rows):
    """A 2 x n_rows reactor block: reactors, heat MW, heat exchangers, turbines, water."""
    reactors = 2 * n_rows
    links = n_rows + 2 * (n_rows - 1)          # neighbour pairs in a 2 x n ladder
    heat = N.reactor_w * (reactors + 2 * links * N.e("nuclear-reactor")["bonus"])
    hx = math.ceil(heat / N.hx_w)
    turbines = math.ceil(hx * N.hx_steam / N.turbine_steam)
    water = hx * N.hx_steam
    return {"reactors": reactors, "heat_w": heat, "hx": hx, "turbines": turbines, "water": water,
            "pumps": math.ceil(water / N.pump), "cells_min": reactors * 60 / N.cell_s,
            "out_w": min(heat, turbines * N.turbine_w)}


def uranium_per_cell():
    """Uranium ore per fuel cell: plain processing, with Kovarex, with Kovarex and reprocessing."""
    share = N.load().d["u235_share"]                 # U-235 out of one processing run's uranium
    con = db()
    cell = dict(con.execute("select item, amount from ingredient where recipe = 'uranium-fuel-cell'").fetchall())
    made = con.execute("select amount from product where recipe = 'uranium-fuel-cell' and item = 'uranium-fuel-cell'").fetchone()[0]
    ore_run = con.execute("select amount from ingredient where recipe = 'uranium-processing'").fetchone()[0]
    con.close()
    u235, u238 = cell["uranium-235"] / made, cell["uranium-238"] / made
    plain = u235 / share * ore_run
    # Kovarex: 40 U-235 + 5 U-238 -> 41 U-235 + 2 U-238, i.e. 3 U-238 become 1 U-235.
    kovarex = (u238 + 3 * u235) / (1 - share + 3 * share) * ore_run
    back = 3 / 5                                   # reprocessing: 5 spent cells -> 3 U-238
    both = (u238 - back + 3 * u235) / (1 - share + 3 * share) * ore_run
    return {"plain": plain, "kovarex": kovarex, "kovarex+reprocessing": both, "u235_share": share,
            "kovarex_seed": 40 / share * ore_run}


def options():
    """Rows comparing ways to make one more MW of average power."""
    mw = 1e6
    boilers = mw / N.boiler_w
    engines = mw / N.engine_w
    drill_coal_min = 30.0      # electric drill, speed 0.5, coal takes 1 s
    coal_min = N.coal_per_mw_min
    pumps = N.steam_per_s(mw, N.e("boiler")["target_temp"]) / N.pump
    rows = []
    steam = {"boiler": boilers, "steam-engine": engines, "offshore-pump": pumps,
             "electric-mining-drill": coal_min / drill_coal_min, "inserter": boilers, "small-electric-pole": 2 * boilers}
    pol_steam = boilers * N.e("boiler")["pollution"] + coal_min / drill_coal_min * N.e("electric-mining-drill")["pollution"]
    rows.append(("steam on coal (NW field)", steam, "none", f"coal {coal_min:.0f}/min", pol_steam,
                 boilers * 60, "linear; the NW field (3.94M) lasts 3.94M/(15/min/MW): 73 h at 59 MW, 22 h at 200 MW"))
    sf = mw / N.fuel["solid-fuel"] * 60
    rows.append(("steam on solid fuel", {k: v for k, v in steam.items() if k not in ("electric-mining-drill", "transport-belt")},
                 "oil-processing, advanced-oil-processing", f"solid fuel {sf:.1f}/min = light oil {sf * 10:.0f}/min (about crude 0.9/s)",
                 boilers * N.e("boiler")["pollution"], boilers * 60,
                 "no: the 12 wells fall to 24 crude/s and the rocket needs them (docs/oil2.md)"))
    avg, store_s = N.solar_shape()
    panels = mw / (N.e("solar-panel")["solar_w"] * avg)
    acc = panels * N.e("solar-panel")["solar_w"] * store_s / N.e("accumulator")["buffer"]["j"]
    rows.append(("solar + accumulators", {"solar-panel": panels, "accumulator": acc, "substation": panels / 24},
                 "solar-energy, electric-energy-accumulators (battery, sulfur), EED-2 for substations",
                 "none", 0.0, panels * 9 + acc * 4 + panels / 24 * 4, f"linear, {panels:.1f} panels + {acc:.1f} accumulators per MW"))
    rows.append(("solar only (day; steam or nuclear at night)", {"solar-panel": panels, "substation": panels / 24},
                 "solar-energy", "none", 0.0, panels * 9, "saves fuel by day only: the plant must still cover the night"))
    lay = nuclear_layout(2)
    per = mw / lay["out_w"]
    nuc = {"nuclear-reactor": lay["reactors"] * per, "heat-exchanger": lay["hx"] * per, "steam-turbine": lay["turbines"] * per,
           "heat-pipe": 140 * per, "offshore-pump": lay["pumps"] * per, "medium-electric-pole": 60 * per,
           "iron-chest": 2 * lay["reactors"] * per, "inserter": 2 * lay["reactors"] * per}
    ore = uranium_per_cell()
    rows.append(("nuclear 2x2 (480 MW block)", nuc, "concrete, uranium-mining, nuclear-power (+ kovarex later)",
                 f"fuel cells {lay['cells_min'] * per:.4f}/min = uranium ore {lay['cells_min'] * per * ore['plain']:.2f}/min "
                 f"({lay['cells_min'] * per * ore['kovarex+reprocessing']:.3f} with Kovarex)", 0.0, 64 * 52 / lay["out_w"] * mw,
                 "in blocks of 480 MW (2x2) or 1120 MW (2x4); ore needs a uranium patch"))
    return rows


def print_options():
    rows = options()
    print(f"{'per MW of average power':44} {'iron':>6} {'copper':>6} {'steel':>5} {'stone':>5} {'gas':>6} {'entities':>8} "
          f"{'tiles':>6} {'pollution/min':>13}")
    for name, counts, research, fuel, pol, tiles, scale in rows:
        m = plates(counts)
        print(f"{name:44} {m['iron']:6.0f} {m['copper']:6.0f} {m['steel']:5.0f} {m['stone']:5.0f} {m['gas']:6.0f} "
              f"{sum(counts.values()):8.1f} {tiles:6.0f} {pol:13.1f}")
        print(f"{'':6}research: {research}\n{'':6}fuel: {fuel}\n{'':6}scale: {scale}")
    avg, store_s = N.solar_shape()
    print(f"\nsolar: average {avg:.2f} of the peak ({N.e('solar-panel')['solar_w'] / 1e3:.0f} kW -> "
          f"{N.e('solar-panel')['solar_w'] * avg / 1e3:.0f} kW); a flat load needs {store_s:.0f} peak-seconds of storage per panel "
          f"= {N.e('solar-panel')['solar_w'] * store_s / N.e('accumulator')['buffer']['j']:.3f} accumulators per panel "
          f"(day {N.d['day']['ticks']} ticks)")
    for t in ("solar-energy", "electric-energy-accumulators", "electric-energy-distribution-2", "nuclear-power",
              "uranium-mining", "kovarex-enrichment-process", "nuclear-fuel-reprocessing"):
        cost = tech_cost(t)
        print(f"research {t:32} " + (", ".join(f"{n} {p.replace('-science-pack', '')}" for p, n in cost.items()) or "done"))


def print_nuclear():
    ore = uranium_per_cell()
    print(f"reactor {N.reactor_w / 1e6:.0f} MW (+{N.e('nuclear-reactor')['bonus']:.0%} per working neighbour), one fuel cell "
          f"= {N.fuel['uranium-fuel-cell'] / 1e9:.0f} GJ = {N.cell_s:.0f} s; heat exchanger {N.hx_w / 1e6:.0f} MW = steam "
          f"{N.hx_steam:.1f}/s at {N.e('heat-exchanger')['target_temp']:.0f} C; turbine {N.turbine_w / 1e6:.2f} MW takes "
          f"{N.turbine_steam:.1f}/s -> {N.hx_steam / N.turbine_steam:.3f} turbines per exchanger; offshore pump "
          f"{N.pump:.0f}/s = {N.pump / N.hx_steam:.1f} exchangers")
    print(f"{'layout':8} {'reactors':>8} {'heat MW':>8} {'HX':>5} {'turbines':>8} {'water/s':>8} {'pumps':>5} "
          f"{'cells/h':>7} {'ore/h plain':>11} {'ore/h kovarex+r':>15}")
    for n in (1, 2, 3, 4, 6, 8):
        lay = nuclear_layout(n)
        print(f"2x{n:<6} {lay['reactors']:8} {lay['heat_w'] / 1e6:8.0f} {lay['hx']:5} {lay['turbines']:8} {lay['water']:8.0f} "
              f"{lay['pumps']:5} {lay['cells_min'] * 60:7.0f} {lay['cells_min'] * 60 * ore['plain']:11.0f} "
              f"{lay['cells_min'] * 60 * ore['kovarex+reprocessing']:15.0f}")
    print(f"\nuranium ore per fuel cell: {ore['plain']:.0f} plain (U-235 is {ore['u235_share']:.1%} of processing), "
          f"{ore['kovarex']:.1f} with Kovarex, {ore['kovarex+reprocessing']:.1f} with Kovarex and reprocessing; "
          f"Kovarex needs 40 U-235 to start = {ore['kovarex_seed']:,.0f} ore processed first")
    u = N.load().d["uranium_ore"]
    print(f"uranium ore: {u['time']} s to mine -> {30 / u['time']:.0f}/min per electric drill, needs {u['fluid']} "
          f"(fluid_amount {u['amount']} per 10 ore, i.e. 1 per ore)")
    tank = N.e("storage-tank")["tank"]
    print(f"buffers: steam tank {tank:.0f} at 500 C = {tank * N.d['steam_hc'] * (500 - N.d['water_t']) / 1e9:.2f} GJ "
          f"({tank * N.d['steam_hc'] * (500 - N.d['water_t']) / N.e('accumulator')['buffer']['j']:.0f} accumulators); "
          f"reactor heat {N.e('nuclear-reactor')['heat']['sh'] / 1e6:.0f} MJ/C x 500 C = "
          f"{N.e('nuclear-reactor')['heat']['sh'] * 500 / 1e9:.0f} GJ; laser turret {N.e('laser-turret')['use_w'] / 1e6:.1f} MW "
          f"while it fires = {N.e('laser-turret')['use_w'] / N.e('accumulator')['buffer']['out_w']:.0f} accumulators")
    con = db()
    u_tiles = con.execute("select count(*), coalesce(sum(amount), 0) from resource where name = 'uranium-ore'").fetchone()
    con.close()
    print(f"uranium ore on the local map: {u_tiles[0]} tiles, {u_tiles[1]:,}" +
          ("" if u_tiles[0] else "  -> scout for it (docs/power2.md)"))


# --- shared plan helpers ------------------------------------------------------------------------

def new_plan(name, doc, dry):
    from .oil import FluidPlan, register_sizes
    register_sizes(["boiler", "steam-engine", "offshore-pump", "pipe", "pipe-to-ground", "nuclear-reactor",
                    "heat-exchanger", "steam-turbine", "heat-pipe", "solar-panel", "accumulator", "substation",
                    "big-electric-pole", "medium-electric-pole", "iron-chest"])
    others = [q.stem for q in PLANS.glob("*.json") if q.stem != name]
    return FluidPlan(name, doc, reserve=others)


def save(p, dry, **meta):
    """plans/NAME.json, or runtime/power2-dry/NAME.json for a dry run (same format)."""
    if not dry:
        return p.save(**meta)
    if p.problems:
        raise SystemExit(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
    DRY.mkdir(parents=True, exist_ok=True)
    ranked = sorted(range(len(p.entities)), key=lambda i: p.order[i])
    lines = ",\n".join("  " + json.dumps(p.entities[i], ensure_ascii=False) for i in ranked)
    extra = "".join(' %s: %s,\n' % (json.dumps(k), json.dumps(v, ensure_ascii=False)) for k, v in meta.items())
    return write_atomic(DRY / f"{p.name}.json", '{\n "name": %s,\n "description": %s,\n%s "entities": [\n%s\n ]\n}\n' % (
        json.dumps(p.name), json.dumps(p.description, ensure_ascii=False), extra, lines))


def pole_tiles(p, item=None):
    """Pole tiles (top-left) standing on the map or reserved by other plans."""
    out = {}
    for t, name in p.world.solid.items():
        if name.endswith("electric-pole") or name == "substation":
            out.setdefault(t, name)
    for t, (_, name) in p.reserved.items():
        if name.endswith("electric-pole") or name == "substation":
            out.setdefault(t, name)
    return {t: n for t, n in out.items() if item is None or n == item}


def free2(p, x, y):
    return all(p._can(x + i, y + j) for i in (0, 1) for j in (0, 1))


def big_line(p, points, reach=30, nudge=5, first=None):
    """Big poles along a polyline of tiles (top-left tiles of the ideal spots): one at least every
    `reach` tiles centre to centre, nudged up to `nudge` tiles around obstacles. `first`: the
    centre of a pole that stands at points[0] already (the line goes on from it). Returns the
    centres placed."""
    placed = [first] if first else []
    ideal = []
    for a, b in zip(points, points[1:]):
        length = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
        steps = max(1, math.ceil(length / (reach - 3)))
        for k in range(0 if not ideal and not first else 1, steps + 1):
            ideal.append((a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps))
    for ix, iy in ideal:
        best = None
        for r in range(0, nudge + 1):
            ring = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1) if max(abs(dx), abs(dy)) == r]
            for dx, dy in ring:
                x, y = round(ix) + dx, round(iy) + dy
                if placed and math.dist((x + 1, y + 1), placed[-1]) > reach:
                    continue
                if free2(p, x, y):
                    best = (x, y)
                    break
            if best:
                break
        if not best:
            p.problems.append(f"big pole line: no free spot near ({ix:.0f}, {iy:.0f})")
            return placed[1:] if first else placed
        p.add("big-electric-pole", *best)
        placed.append((best[0] + 1, best[1] + 1))
    return placed[1:] if first else placed


def link_to_grid(p, start, reach=30):
    """Big poles from `start` (the centre of a big pole of this plan) to the nearest pole that
    stands on the map; the last one within that pole's own wire reach. Returns the anchor."""
    from .oil import PROTOS
    poles = {t: n for t, n in p.world.solid.items() if n.endswith("electric-pole") or n == "substation"}
    if not poles:
        p.problems.append("no standing pole to wire to")
        return None
    t, name = min(poles.items(), key=lambda kv: math.dist(kv[0], start))
    proto = PROTOS.entity(name)
    centre = (t[0] + 0.5, t[1] + 0.5)          # a 2x2 pole covers t and its neighbours: close enough
    lim = min(reach, proto["wire"] if proto else 7.5) - 0.5
    if math.dist(centre, start) <= lim:
        return centre
    spots = sorted(((x, y) for x in range(int(centre[0]) - 9, int(centre[0]) + 9)
                    for y in range(int(centre[1]) - 9, int(centre[1]) + 9)
                    if math.dist((x + 1, y + 1), centre) <= lim and free2(p, x, y)),
                   key=lambda s: math.dist((s[0] + 1, s[1] + 1), start))
    if not spots:
        p.problems.append(f"no room for a big pole beside the pole at {t}")
        return None
    end = spots[0]
    s0 = (round(start[0]) - 1, round(start[1]) - 1)
    corner = (s0[0], end[1])
    pts = [s0, corner, end] if corner not in (s0, end) else [s0, end]
    big_line(p, pts, reach, first=start)
    return centre


# --- (a) north-west coal: more boilers, second line ---------------------------------------------

def nw_3(dry=False):
    """13 more boilers / 26 engines on the north-west coal (+23.4 MW, NW steam to 59.4 MW). Fed by
    the surplus of the coal-nw drills (32 drills = 960/min on one yellow trunk: 900/min = 33
    boilers): the trunk is extended from its south end east and north up a second column at
    x = -368 or the first column east of it that is free (the outpost's turret ring moves out
    after this plan exists). Own offshore pump on the lake west of the patch."""
    for off in NW3_OFFSETS:
        p = nw_3_at(off, dry)
        if not p.problems:
            break
    return p


NW3_OFFSETS = (18, 20, 22, 24, 26, 28, 30)


def nw_3_at(off, dry):
    from .oil import offshore_spots
    from .outposts import NW_BOILERS, NW_TOP, NW_TRUNK_X, keep_old_pipes, regenerable
    p = regenerable(new_plan("power2-nw-3", nw_3.__doc__, dry))   # it stands (or its ghosts do)
    last_top = NW_TOP + 4 * max(NW_BOILERS["coal-nw-2"])           # -335: their southmost boiler
    end = (NW_TRUNK_X, last_top + 3)                               # their trunk's last belt (south)
    tx = NW_TRUNK_X + off                                          # my trunk column (north-flowing)
    n = 13
    tops = [last_top - 4 * k for k in range(n)]                    # south to north
    p.phase = 0
    p.belt([(end[0], end[1] + 1), (tx, end[1] + 1), (tx, min(tops) + 1)], last="north")
    for k, top in enumerate(tops):
        p.phase = 1 + k
        if p.machine("boiler", tx + 2, top, dir="east") is None:
            continue
        p.machine("steam-engine", tx + 4, top, dir="east")
        p.machine("steam-engine", tx + 9, top, dir="east")
        p.add(BOILER_FEED, tx + 1, top + 1, drop="east", replace=True)
        if k:
            p.lay_pipe((tx + 2, top + 3), "water")
        for x in (tx + 1, tx + 8):
            p.add("small-electric-pole", x, top + 3)
    p.add("small-electric-pole", tx + 1, min(tops) - 1)
    # Wire to the coal-nw poles on the row below their last boiler.
    p.phase = 20
    theirs = [t for t, n_ in pole_tiles(p, "small-electric-pole").items() if t[1] == end[1] and t[0] < tx]
    if theirs:
        p.wire((tx + 1, end[1]), max(theirs))
    else:
        p.problems.append("no coal-nw pole on the row below their last boiler")
    # Water: a pump on the nearest shore, piped to the north or south end of the boiler chain.
    p.phase = 21
    goals = {(tx + 2, min(tops) - 1): "south", (tx + 2, last_top + 3): "north"}
    for land, d, back in offshore_spots(p, (tx + 2, min(tops) - 1))[:4]:
        p.problems, saved = [], p.problems
        if p.machine("offshore-pump", *land, dir=d) is not None and p.connect(
                (back, d), goals, "water", margin=45, penalty=keep_old_pipes(p.name)):
            p.problems = saved
            break
        p.problems = saved
        # undo a pump that could not be piped
        if p.entities and p.entities[-1]["item"] == "offshore-pump":
            drop_last(p)
    else:
        p.problems.append("no offshore pump could be piped to the new boilers")
    p.mw = n * N.boiler_w / 1e6
    p.trunk_x = tx
    return p


def drop_last(p):
    e = p.entities.pop()
    p.order.pop()
    for c in [c for c, i in p.tiles.items() if i == len(p.entities)]:
        del p.tiles[c]
    p.machines = [m for m in p.machines if m < len(p.entities)]


def nw_line(dry=False):
    """A second line from the north-west plant to the base, big poles (EED-1), from a pole of the
    plant that stands (coal-nw-1 by its boilers) to the base's poles near (-31,-139), found by
    search: it ties the plant to the base by itself, so one fallen pole or a gap in the coal-nw-1
    small-pole line (the blackout of 2026-12-19) does not cut the plant off."""
    p = new_plan("power2-nw-line", nw_line.__doc__, dry)
    from . import outposts
    gate = outposts.nw_gate()
    # The line starts on the base side of the plant's black-start switch (outposts.NW_GATE), beside
    # the first pole of the small line, and keeps out of wire reach of every pole of the island:
    # a wire of its own to the plant would bypass the switch.
    old = []
    path_ = PLANS / f"{p.name}.json"
    if path_.exists():
        old = [(e["x"], e["y"]) for e in json.loads(path_.read_text(encoding="utf-8"))["entities"]
               if e["item"] == "big-electric-pole"]
    own_old = {(int(x - 1 + i), int(y - 1 + j)) for x, y in old for i in (0, 1) for j in (0, 1)}
    x1, y1, x2, y2 = outposts.NW_SITE
    island = [(c, outposts.WIRE[n]) for c, (n, w) in outposts.pole_spots(p, (x1, y1, x2, y2), skip=own_old).items()
              if not outposts.on_base_side((int(c[0] // 1), int(c[1] // 1)), w)]

    def near_island(x, y):
        # a small pole counts as medium (9): generators upgrade pole tiers in place
        c = (x + 1, y + 1)
        return any(math.dist(c, o) <= min(max(r, 9), 32) + 0.5 for o, r in island)
    base_cost = line_cost(p)
    cost = lambda x, y: math.inf if near_island(x, y) else base_cost(x, y)
    c, r = gate["base"], 7.5
    spots = [(x, y) for x in range(int(c[0]) - 9, int(c[0]) + 9) for y in range(int(c[1]) - 9, int(c[1]) + 9)
             if math.dist((x + 1, y + 1), c) <= r - 0.5 and free2(p, x, y) and not near_island(x, y)]
    if not spots:
        p.problems.append(f"no room for a big pole beside the gate's base pole at {c}")
        return p
    # Where the line goes on: the last version's poles that stand clear of the island (kept as they
    # stand), else the base's poles near LINE_TARGETS["north"].
    keep = [o for o in old if not near_island(o[0] - 1, o[1] - 1)]
    target = keep[0] if keep else LINE_TARGETS["north"]
    goals = [(keep[0], 31.5)] if keep else standing_poles(p, target)
    first = min(spots, key=lambda s_: math.dist((s_[0] + 1, s_[1] + 1), target))
    p.phase = 0
    p.add("big-electric-pole", *first)
    path = big_path(p, first, goals, target, cost=cost)
    if path is None:
        p.problems.append(f"no big-pole route from the gate to the base (got as far as {big_path.closest})")
        return p
    for k, s_ in enumerate(path):
        p.phase = 1 + k // 10
        p.add("big-electric-pole", *s_)
    for k, (x, y) in enumerate(keep):
        p.phase = 1 + (len(path) + k) // 10
        p.add("big-electric-pole", int(x - 1), int(y - 1))
    n = len(path) + len(keep) + 1
    p.description = (f"Second line north-west plant -> base: {n} big poles from beside the black-start gate's base pole "
                     f"{c} to the base's poles near {LINE_TARGETS['north']}; ties the plant to the base by itself "
                     f"(through the plant's power switch, as the small line).")
    return p


# --- (b) solar field ------------------------------------------------------------------------------

CELL_W, CELL_H = 18, 16


def solar_cell(p, x0, y0):
    """One cell, top-left (x0, y0), 18 x 16: panels on rows 0..5 and 10..15 (2 x 6 each), two rows
    of accumulators on rows 6..9 with the substation in the middle of the upper one."""
    for row in (0, 3, 10, 13):
        for c in range(6):
            p.add("solar-panel", x0 + 3 * c, y0 + row)
    for row in (6, 8):
        for c in range(9):
            if row == 6 and c == 4:
                p.add("substation", x0 + 8, y0 + 6)
                continue
            p.add("accumulator", x0 + 2 * c, y0 + row)


def solar(index, cols=6, rows=5, dry=False):
    p = new_plan(f"power2-solar-{index}", "", dry)
    w, h = cols * CELL_W, rows * CELL_H
    site = find_site(p, w, h, margin=2, nest_r=160)
    if not site:
        p.problems.append(f"no free {w} x {h} site")
        return p
    x0, y0 = site
    for j in range(rows):
        for i in range(cols):
            p.phase = j * cols + i
            solar_cell(p, x0 + i * CELL_W, y0 + j * CELL_H)
    p.phase = rows * cols
    subs = [(x0 + i * CELL_W + 9, y0 + j * CELL_H + 7) for i in range(cols) for j in range(rows)]
    near = min(subs, key=lambda s: math.dist(s, BASE_CENTRE))
    # One big pole just outside the field edge nearest the base, within the substation's reach.
    edge = nearest_edge_spot(p, near, (x0, y0, x0 + w, y0 + h))
    if edge:
        p.add("big-electric-pole", *edge)
        link_to_grid(p, (edge[0] + 1, edge[1] + 1))
    else:
        p.problems.append("no spot for the field's first big pole")
    panels, acc = 24 * cols * rows, 17 * cols * rows
    avg, store_s = N.solar_shape()
    peak = panels * N.e("solar-panel")["solar_w"]
    firm = min(peak * avg, acc * N.e("accumulator")["buffer"]["j"] / store_s * avg)
    p.description = (f"Solar field {index}: {cols} x {rows} cells of 18 x 16 (24 panels, 17 accumulators, 1 substation), "
                     f"{panels} panels / {acc} accumulators at ({x0},{y0})..({x0 + w},{y0 + h}): peak {peak / 1e6:.1f} MW, "
                     f"average {peak * avg / 1e6:.1f} MW, {firm / 1e6:.1f} MW day and night. Big poles to the nearest base pole.")
    p.mw = firm / 1e6
    return p


def nearest_edge_spot(p, sub, box):
    x1, y1, x2, y2 = box
    cands = []
    for x in range(x1 - 3, x2 + 2):
        for y in (y1 - 3, y2 + 1):
            cands.append((x, y))
    for y in range(y1 - 3, y2 + 2):
        for x in (x1 - 3, x2 + 1):
            cands.append((x, y))
    cands = [c for c in cands if math.dist((c[0] + 1, c[1] + 1), sub) <= 17.5 and free2(p, *c)]
    return min(cands, key=lambda c: math.dist((c[0] + 1, c[1] + 1), BASE_CENTRE)) if cands else None


# --- site finder --------------------------------------------------------------------------------

def find_site(p, w, h, margin=2, nest_r=160, water=False, step=4, bounds=(-440, -500, 440, 350), centre=BASE_CENTRE,
              shore=30):
    """Top-left of a w x h rectangle (plus `margin` all round) on free land: no water, no ore,
    nothing standing but trees and rocks, no other plan's ground, at least `nest_r` from a nest,
    inside the charted map. With `water`, a shore within `shore` tiles. Nearest `centre` (the base
    centre by default) wins, trees cost a little (the builder cuts them)."""
    X1, Y1, X2, Y2 = bounds
    W, H = X2 - X1, Y2 - Y1
    nests = [(x, y) for x, y in p.world.db.execute("select x, y from entity where type = 'unit-spawner'")]
    blocked = [bytearray(W) for _ in range(H)]
    trees = [bytearray(W) for _ in range(H)]
    wet = [bytearray(W) for _ in range(H)]
    for (x, y) in p.world.water:
        if X1 <= x < X2 and Y1 <= y < Y2:
            blocked[y - Y1][x - X1] = 1
            wet[y - Y1][x - X1] = 1
    for (x, y) in p.world.ore:
        if X1 <= x < X2 and Y1 <= y < Y2:
            blocked[y - Y1][x - X1] = 1
    for (x, y), name in p.world.solid.items():
        if X1 <= x < X2 and Y1 <= y < Y2:
            if (x, y) in p.world.wild:
                trees[y - Y1][x - X1] = 1
            else:
                blocked[y - Y1][x - X1] = 1
    for (x, y) in list(p.reserved) + list(p.tiles) + list(p.held):
        if X1 <= x < X2 and Y1 <= y < Y2:
            blocked[y - Y1][x - X1] = 1
    charted = {(cx, cy) for cx, cy in p.world.db.execute(
        "select cx, cy from charted where cx between ? and ? and cy between ? and ?", (X1 // 32, X2 // 32, Y1 // 32, Y2 // 32))}
    if charted:     # an uncharted chunk is not known to be land
        for cy in range(Y1 // 32, (Y2 - 1) // 32 + 1):
            for cx in range(X1 // 32, (X2 - 1) // 32 + 1):
                if (cx, cy) in charted:
                    continue
                for y in range(max(Y1, cy * 32), min(Y2, cy * 32 + 32)):
                    row = blocked[y - Y1]
                    for x in range(max(X1, cx * 32), min(X2, cx * 32 + 32)):
                        row[x - X1] = 1

    def prefix(g):
        s = [[0] * (W + 1) for _ in range(H + 1)]
        for j in range(H):
            row, acc, up, cur = g[j], 0, s[j], s[j + 1]
            for i in range(W):
                acc += row[i]
                cur[i + 1] = up[i + 1] + acc
        return s

    def total(s, x, y, ww, hh):
        x, y = max(0, x), max(0, y)
        xe, ye = min(W, x + ww), min(H, y + hh)
        if xe <= x or ye <= y:
            return 0
        return s[ye][xe] - s[y][xe] - s[ye][x] + s[y][x]
    sb, st = prefix(blocked), prefix(trees)
    sw = prefix(wet) if water else None
    best = None
    ww, hh = w + 2 * margin, h + 2 * margin
    for y in range(0, H - hh, step):
        for x in range(0, W - ww, step):
            if total(sb, x, y, ww, hh):
                continue
            cx, cy = X1 + x + ww / 2, Y1 + y + hh / 2
            if any(math.dist((cx, cy), n) < nest_r + max(w, h) / 2 for n in nests):
                continue
            if water and total(sw, x - shore, y - shore, ww + 2 * shore, hh + 2 * shore) < 40:
                continue
            score = math.dist((cx, cy), centre) + 0.05 * total(st, x, y, ww, hh)
            if best is None or score < best[0]:
                best = (score, X1 + x + margin, Y1 + y + margin)
    return best and best[1:]


# --- (c) nuclear block --------------------------------------------------------------------------

RIB = 26     # rows per rib band: 12 above (heat exchanger, 2 turbines), the rib, 12 below, 1 spacer


def nuclear_geometry(n_rows):
    """Units per rib and ribs per side for a 2 x n_rows block."""
    lay = nuclear_layout(n_rows)
    side = math.ceil(lay["hx"] / 2)
    units = 3 if side <= 24 else 4
    ribs = math.ceil(side / (4 * units))
    return lay, units, ribs


def nuclear(index, n_rows=2, dry=False):
    from .oil import offshore_spots
    lay, U, R = nuclear_geometry(n_rows)
    p = new_plan(f"power2-nuclear-{index}", "", dry)
    side_w = 7 * U + 6
    W, H = 10 + 2 * side_w, R * RIB
    site = find_site(p, W, H, margin=3, nest_r=200, water=True)
    if not site:
        p.problems.append(f"no free {W} x {H} site near water")
        return p
    X0, Y0 = site
    rx0 = X0 + side_w                       # left reactor column's x
    ry0 = Y0 + (H - 5 * n_rows) // 2        # top reactor row
    ribs = [Y0 + 13 + RIB * j for j in range(R)]

    def X(side, d):
        """x of the tile at distance d from the reactor column on that side."""
        return rx0 - d if side == "west" else rx0 + 9 + d
    p.phase = 0
    for i in range(n_rows):
        for c in (0, 5):
            p.add("nuclear-reactor", rx0 + c, ry0 + 5 * i)
    hx_count = 0
    heat_rows = {ry0 + 5 * i + k for i in range(n_rows) for k in (0, 2, 4)}
    for side in ("west", "east"):
        out_dir, in_dir = ("west", "east") if side == "west" else ("east", "west")
        p.phase = 1
        # Fuel and heat beside the reactors.
        for i in range(n_rows):
            y = ry0 + 5 * i
            for k in (0, 2, 4):
                p.add("heat-pipe", X(side, 1), y + k)
                p.add("heat-pipe", X(side, 2), y + k)
            p.add("inserter", X(side, 1), y + 1, drop=in_dir)      # fuel cells in
            p.add("iron-chest", X(side, 2), y + 1)
            p.add("inserter", X(side, 1), y + 3, drop=out_dir)     # spent cells out
            p.add("iron-chest", X(side, 2), y + 3)
        top, bottom = min(ribs[0], min(heat_rows)), max(ribs[-1], max(heat_rows))
        for y in range(top, bottom + 1):
            p.add("heat-pipe", X(side, 3), y)                      # the spine
        main_d, pole_d = 5 + 7 * U, 6 + 7 * U
        for j, r in enumerate(ribs):
            p.phase = 2 + j
            for d in range(4, 5 + 7 * U):
                p.add("heat-pipe", X(side, d), r)                  # the rib
            for u in range(U + 1):
                gap = X(side, 4 + 7 * u)
                p.lay_pipe((gap, r - 1), "water")
                p.lay_pipe((gap, r + 1), "water")
                p.add("medium-electric-pole", gap, r - 8)
                p.add("medium-electric-pole", gap, r + 8)
            for u in range(U):
                for k in (0, 1):
                    d0 = 5 + 7 * u + 3 * k                         # nearest tile of this exchanger
                    x = min(X(side, d0), X(side, d0 + 2))
                    for up in (True, False):
                        if hx_count >= 2 * math.ceil(lay["hx"] / 2):
                            continue
                        if up:
                            p.machine("heat-exchanger", x, r - 2, dir="north")
                            p.machine("steam-turbine", x, r - 7, dir="north")
                            p.machine("steam-turbine", x, r - 12, dir="north")
                        else:
                            p.machine("heat-exchanger", x, r + 1, dir="south")
                            p.machine("steam-turbine", x, r + 3, dir="south")
                            p.machine("steam-turbine", x, r + 8, dir="south")
                        hx_count += 1
        p.phase = 2 + R
        for y in range(ribs[0] - 1, ribs[-1] + 2):
            p.lay_pipe((X(side, main_d), y), "water")              # the water main
        for y in list(range(ribs[0] - 8, ribs[-1] + 9, 8)):
            p.add("medium-electric-pole", X(side, pole_d), y, optional=True)
        for i in range(n_rows):                                    # poles for the fuel inserters
            for y in (ry0 + 5 * i + 2, ry0 + 5 * i + 1, ry0 + 5 * i + 3):
                if p.add("medium-electric-pole", X(side, 4), y, optional=True):
                    break
    # Water: offshore pumps on the nearest shore, each piped to its side's main, around the block.
    rect = {(x, y) for x in range(X0 - 1, X0 + W + 1) for y in range(Y0 - 1, Y0 + H + 1)}
    for side in ("west", "east"):
        p.phase = 3 + R
        need = math.ceil(hx_count_side(p, side, X) * N.hx_steam / N.pump)
        mx = X(side, 5 + 7 * U)
        avoid = {t for t in rect if t[0] != mx}
        got, mine = 0, []
        for land, d, back in offshore_spots(p, (mx, Y0))[:16]:
            if got >= need:
                break
            goals = {}
            for t in mine:          # beside a pipe this side's pumps laid already
                for dd, (dx, dy) in layout.STEP.items():
                    nb = (t[0] + dx, t[1] + dy)
                    if nb not in rect and p.can_pipe(nb, "water"):
                        goals[nb] = layout.OPPOSITE[dd]
            goals[(mx, ribs[0] - 2)] = "south"
            goals[(mx, ribs[-1] + 2)] = "north"
            saved = p.problems
            p.problems = []
            laid = p.machine("offshore-pump", *land, dir=d) is not None and \
                p.connect((back, d), goals, "water", avoid=avoid, margin=50, ug_cost=6)
            if laid:
                mine += [t for t in laid if p.entities[p.tiles[t]]["item"] == "pipe"]
                got += 1
                p.problems = saved
            else:
                if p.entities and p.entities[-1]["item"] == "offshore-pump":
                    drop_last(p)
                p.problems = saved
        if got < need:
            p.problems.append(f"{side}: only {got} of {need} offshore pumps could be piped")
    p.phase = 5 + R
    join_poles(p, "medium-electric-pole", 9)
    # Wire the block to the grid with big poles from its north-east corner pole.
    poles = [(e["x"], e["y"]) for e in p.entities if e["item"] == "medium-electric-pole"]
    start = min(poles, key=lambda c: math.dist(c, BASE_CENTRE))
    first = nearest_free_big(p, start, 8.5)
    if first:
        p.add("big-electric-pole", *first)
        link_to_grid(p, (first[0] + 1, first[1] + 1))
    else:
        p.problems.append("no spot for the block's first big pole")
    hx = sum(1 for e in p.entities if e["item"] == "heat-exchanger")
    tu = sum(1 for e in p.entities if e["item"] == "steam-turbine")
    out = min(lay["heat_w"], hx * N.hx_w, tu * N.turbine_w)
    p.description = (f"Nuclear block {index}: 2 x {n_rows} reactors ({lay['heat_w'] / 1e6:.0f} MW of heat with the neighbour "
                     f"bonus), {hx} heat exchangers, {tu} turbines (two per exchanger), {R} ribs a side, water from "
                     f"offshore pumps, at ({X0},{Y0})..({X0 + W},{Y0 + H}): {out / 1e6:.0f} MW. Fuel: put uranium fuel cells "
                     f"in the chests beside each reactor ({lay['cells_min'] * 60:.0f} cells/h in all); the other chest "
                     f"collects the spent cells.")
    p.mw = out / 1e6
    return p


def hx_count_side(p, side, X):
    mid = X(side, 1)
    return sum(1 for e in p.entities if e["item"] == "heat-exchanger" and ((e["x"] < mid) == (side == "west")))


def nearest_free_big(p, c, reach):
    spots = [(x, y) for x in range(int(c[0]) - 9, int(c[0]) + 9) for y in range(int(c[1]) - 9, int(c[1]) + 9)
             if math.dist((x + 1, y + 1), c) <= reach and free2(p, x, y)]
    return min(spots, key=lambda s: math.dist((s[0] + 1, s[1] + 1), BASE_CENTRE)) if spots else None


def join_poles(p, item, reach):
    """Wire every group of this plan's poles to the largest one (layout.Plan.wire)."""
    for _ in range(20):
        poles = [(round(e["x"] - 0.5), round(e["y"] - 0.5)) for e in p.entities if e["item"] == item]
        comp = {t: t for t in poles}

        def find(a):
            while comp[a] != a:
                comp[a] = comp[comp[a]]
                a = comp[a]
            return a
        for i, a in enumerate(poles):
            for b in poles[i + 1:]:
                if math.dist(a, b) <= reach:
                    comp[find(a)] = find(b)
        groups = defaultdict(list)
        for t in poles:
            groups[find(t)].append(t)
        if len(groups) <= 1:
            return
        main = max(groups.values(), key=len)
        other = min((g for g in groups.values() if g is not main), key=len)
        a, b = min(((x, y) for x in other for y in main), key=lambda ab: math.dist(*ab))
        p.wire(a, b, reach=int(reach), item=item)


# --- heat check -----------------------------------------------------------------------------------

def heat_check(ents):
    """Heat network of a plan's entities: each exchanger reaches a reactor, reactor neighbours,
    the longest heat-pipe path. Returns (problems, info)."""
    rot = {"north": 0, "east": 1, "south": 2, "west": 3}
    D = [(0, -1), (1, 0), (0, 1), (-1, 0)]
    tile_of, conns = {}, defaultdict(list)    # tile -> entity index; index -> [(tile, dir)]
    for n, e in enumerate(ents):
        item = e["item"]
        if item not in ("nuclear-reactor", "heat-pipe", "heat-exchanger"):
            continue
        w, h = layout.SIZE[item]
        if e.get("dir") in ("east", "west"):
            w, h = h, w
        x0, y0 = round(e["x"] - w / 2), round(e["y"] - h / 2)
        for i in range(w):
            for j in range(h):
                tile_of[(x0 + i, y0 + j)] = n
        if item == "heat-pipe":
            conns[n] = [((x0, y0), k) for k in range(4)]
        elif item == "nuclear-reactor":
            for k in range(4):
                for off in (-2, 0, 2):
                    dx, dy = D[k]
                    px, py = (off, -2) if k == 0 else (2, off) if k == 1 else (off, 2) if k == 2 else (-2, off)
                    conns[n].append(((x0 + 2 + px, y0 + 2 + py), k))
        else:   # heat exchanger: back centre, pointing backwards
            k = (rot[e.get("dir", "north")] + 2) % 4
            f = rot[e.get("dir", "north")]
            back = {0: (x0 + 1, y0 + 1), 2: (x0 + 1, y0), 1: (x0, y0 + 1), 3: (x0 + 1, y0 + 1)}[f]
            conns[n].append((back, k))
    adj = defaultdict(set)
    for n, cs in conns.items():
        for (tx, ty), k in cs:
            dx, dy = D[k]
            m = tile_of.get((tx + dx, ty + dy))
            if m is None or m == n:
                continue
            if any(t2 == (tx + dx, ty + dy) and (k2 + 2) % 4 == k for t2, k2 in conns[m]):
                adj[n].add(m)
    reactors = [n for n in conns if ents[n]["item"] == "nuclear-reactor"]
    hxs = [n for n in conns if ents[n]["item"] == "heat-exchanger"]
    dist = {r: 0 for r in reactors}
    q = list(reactors)
    while q:
        nxt = []
        for a in q:
            for b in adj[a]:
                if b not in dist:
                    dist[b] = dist[a] + 1
                    nxt.append(b)
        q = nxt
    problems = [f"heat exchanger at ({ents[n]['x']}, {ents[n]['y']}) gets no heat from a reactor" for n in hxs if n not in dist]
    pairs = sum(1 for r in reactors for s in adj[r] if ents[s]["item"] == "nuclear-reactor") // 2
    info = {"reactors": len(reactors), "neighbour_pairs": pairs, "exchangers": len(hxs),
            "longest_path": max((dist[n] for n in hxs if n in dist), default=0)}
    return problems, info


def check(names, dry=False):
    """bin/oil check (overlaps, fluids, power) and the heat check of plans or dry plans."""
    from .oil import check as oil_check
    bad = 0
    if dry and len(names) > 1:   # dry plans that belong together (a site and its line) are checked as one
        bad += len(oil_check([str(DRY / f"{n}.json") for n in names], exclude=list(names)))
    for n in names:
        path = DRY / f"{n}.json" if dry else PLANS / f"{n}.json"
        problems = [] if dry and len(names) > 1 else oil_check([str(path)], exclude=[n]) if dry else oil_check([n])
        ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        hp, info = heat_check(ents)
        if info["reactors"] or info["exchangers"]:
            print(f"heat {n}: {info}" + (f", {len(hp)} problems" if hp else ", ok"))
            for x in hp[:20]:
                print("  " + x)
        bad += len(problems) + len(hp)
    return bad


# --- the roadmap ------------------------------------------------------------------------------

def stages():
    """The roadmap's plan stages in build order: (name, generator, capacity MW, what for)."""
    return [
        ("power2-nw-3", nw_3, 23.4, "when the home coal ends: NW steam 36 -> 59.4 MW (first rocket)"),
        ("power2-nw-line", nw_line, 0.0, "redundant big-pole line to the NW plant"),
        ("power2-nuclear-1", lambda dry=False: nuclear(1, 2, dry), nuclear_layout(2)["out_w"] / 1e6,
         "90 packs/min (about 200 MW): one 2x2 block"),
        ("power2-nuclear-2", lambda dry=False: nuclear(2, 4, dry), nuclear_layout(4)["out_w"] / 1e6,
         "megabase: 2x4 blocks of 1.12 GW, repeat"),
        ("power2-solar-1", lambda dry=False: solar(1, dry=dry), 25.0, "only if no uranium is found: 25 MW day and night"),
        ("power2-uranium-mine", lambda dry=False: uranium_mine(dry), 0.0,
         "uranium ore for 2 x (2x2) blocks; its first ore sets off uranium-processing (bin/power2 uranium)"),
        ("power2-line-uranium", lambda dry=False: line_uranium(dry), 0.0, "big poles from the uranium mine to the east ore's poles"),
    ]


ROADMAP = [
    # (stage label, plans, steady MW, factory stage it serves)
    ("A home steam", ["power-2", "power-3", "power-4", "power-5"], 37.8, "now, until the home coal ends"),
    ("B NW steam", ["coal-nw-1", "coal-nw-2", "power2-nw-3"], 59.4, "first rocket (44 MW design, 30-35 real)"),
    ("C nuclear 2x2", ["power2-nuclear-1"], 480.0, "90 packs/min + rocket every 12 min (197 MW)"),
    ("D nuclear 2x4 blocks", ["power2-nuclear-2"], 1120.0, "megabase 300-1000 packs/min (0.7-2.2 GW, more with beacons)"),
]
TARGETS = [("first rocket", 44.0), ("90 packs/min + rocket/12 min", 197.0), ("300 packs/min", 657.0),
           ("1000 packs/min", 2190.0)]


def built_share(name, keys):
    path = PLANS / f"{name}.json"
    if not path.exists():
        return None
    from .power import key
    ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
    return sum(1 for e in ents if key(e["item"], e["x"], e["y"]) in keys) / max(1, len(ents))


def gate(name):
    """Items of a stage plan (or dry plan) whose recipe is not enabled yet."""
    for path in (PLANS / f"{name}.json", DRY / f"{name}.json"):
        if path.exists():
            items = {e["item"] for e in json.loads(path.read_text(encoding="utf-8"))["entities"]}
            return sorted(i for i, ok in enabled(items).items() if not ok)
    return None


def coal_clock(names_keys=None):
    """Home coal left, the rate it is mined at, hours left; the same for the NW field.

    Only coal a drill can reach counts: the resource tiles under the 5x5 mining area of each
    drill on the patch that does not report no_minable_resources. The old sum over the whole
    box counted ore no drill stands on and kept saying "home coal 139,210 = 7.8 h" while 18 of
    the 38 home drills had run dry and the home boilers starved (2026-12-20)."""
    con = db()
    drills = con.execute("""select d.x, d.y, coalesce(m.status, '') from entity d left join machine m
                            on m.x = d.x and m.y = d.y and m.name = d.name
                            where d.name = 'electric-mining-drill' and d.force = 'player'
                            and ((d.x between ? and ? and d.y between ? and ?) or (d.x between ? and ? and d.y between ? and ?))""",
                         (*HOME_COAL_BOX[0::2], *HOME_COAL_BOX[1::2], *NW_COAL_BOX[0::2], *NW_COAL_BOX[1::2])).fetchall()

    def ore(box):
        return {(x, y): a for x, y, a in con.execute(
            "select x, y, amount from resource where name = 'coal' and x between ? and ? and y between ? and ?",
            (box[0] - 3, box[2] + 3, box[1] - 3, box[3] + 3))}
    home_ore, nw_ore = ore(HOME_COAL_BOX), ore(NW_COAL_BOX)
    t = con.execute("select max(time) from sample").fetchone()[0] or 0
    made = [v for (v,) in con.execute("select value from sample where key = 'made:coal' and time >= ? order by time", (t - 900,))]
    con.close()
    home, home_d, home_dry = reach(drills, HOME_COAL_BOX, home_ore)
    nw, nw_d, _ = reach(drills, NW_COAL_BOX, nw_ore)
    full = home_d * DRILL_PER_MIN
    rate = (sum(made) / len(made)) if made else (home_d + nw_d) * DRILL_PER_MIN
    home_rate = (min(full, rate * home_d / max(1, home_d + nw_d)) or full) if home_d else 0.0
    return {"home_coal": home, "home_drills": home_d, "home_dry": home_dry, "home_rate": home_rate,
            "home_hours": (home / home_rate / 60 if home_rate else 0.0) if home_d or home_dry else None,
            "home_hours_full": home / full / 60 if full else None,
            "nw_coal": nw, "nw_drills": nw_d}


DRILL_PER_MIN = 30.0   # an electric mining drill: 0.5 ore/s


def reach(drills, box, ore):
    """(coal under the live drills in box, live drills, dry drills): each tile counted once."""
    tiles, live, dry = set(), 0, 0
    for x, y, status in drills:
        if not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
            continue
        if status == "no_minable_resources":
            dry += 1
            continue
        cx, cy = math.floor(x), math.floor(y)
        under = {(i, j) for i in range(cx - 2, cx + 3) for j in range(cy - 2, cy + 3) if (i, j) in ore}
        if under:
            live += 1
            tiles |= under
        else:
            dry += 1
    return sum(ore[k] for k in tiles), live, dry


def capacity(names):
    """Steady capacity of what stands: steam min(engines, boilers, pumps), turbines limited by
    exchangers and reactors (bonus not counted: reactors x 40 MW is the floor), solar average."""
    steam = min(names.get("steam-engine", 0) * N.engine_w, names.get("boiler", 0) * N.boiler_w,
                names.get("offshore-pump", 0) * N.pump / N.steam_per_s(N.boiler_w, N.e("boiler")["target_temp"]) * N.boiler_w)
    nuclear = min(names.get("steam-turbine", 0) * N.turbine_w, names.get("heat-exchanger", 0) * N.hx_w,
                  names.get("nuclear-reactor", 0) * N.reactor_w * 3)
    avg, _ = N.solar_shape()
    solar = names.get("solar-panel", 0) * N.e("solar-panel")["solar_w"] * avg
    return steam + nuclear + solar


def watch(live=True):
    """One look: power.watch() plus the coal clock and the roadmap. Returns a dict with `queue`
    (the plan to queue now or None), `urgent`, `why`, `research` (technologies to ask for, in
    order), `generate` (stages whose recipes are ready but have no plan file) and `line`."""
    from . import power
    w = power.watch(live)
    names, keys = power.standing()
    clock = coal_clock()
    queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
    cap = capacity(names)
    need = max(w["peak_w"], w["committed_w"])
    status = {}
    for _, plans, _, _ in ROADMAP:
        for n in plans:
            status[n] = built_share(n, keys)
    why, pick, urgent = [], None, False
    home_h = clock["home_hours"]
    home_dying = home_h is not None and home_h < LEAD_H
    # 1. The coal clock: the NW plant before the home coal ends.
    if home_dying or w.get("starving"):
        for n in ROADMAP[1][1]:
            if status.get(n) is not None and status[n] < 0.98 and not gate(n):
                if n not in queue:
                    pick = n
                    why.append(f"home coal {clock['home_coal']:,} left = {home_h:.1f} h at {clock['home_rate']:.0f}/min"
                               if home_h is not None else "boilers without coal")
                    urgent = (home_h is not None and home_h < 1.5) or bool(w.get("starving"))
                break
    # 1b. The rule (user, 2026-12-19): capacity >= 2 x the forecast of standing + queued plans;
    # when it fails, the next steam wave's first unbuilt plan goes first in the queue.
    # Wave 0: the north-west plant on its own coal field (no other taker on its belts) and its
    # big-pole line, so the base's power never hangs on shared coal or one small-pole line.
    nw = [(n, built_share(n, keys)) for n in NW_FIRST]
    waves = [(0, with_needs(nw, keys))] + [(n, with_needs(wave_status(n, keys), keys)) for n in sorted(STEAM_WAVES)]
    unfed = unfed_sites()
    rule_pick, rule_why = capacity_rule(cap, w["committed_w"], waves, queue,
                                        gated=lambda n: bool(gate(n)) or n in unfed)
    if unfed:
        why.append("steam sites without a coal feed plan wait (bin/power2 feeds): " + ", ".join(sorted(unfed)))
    if not pick and rule_pick:
        pick, urgent = rule_pick, True
        why.append(rule_why)
    elif rule_why and not rule_pick:
        why.append(rule_why)
    # 2. Capacity: the next roadmap plan that exists, is researched and does not stand.
    if not pick and (need > WARN * max(cap, 1) or w.get("low_power")):
        for label, plans, _, _ in ROADMAP:
            if label.startswith("A") and home_dying:
                continue   # no new boilers on a dying patch
            for n in plans:
                if status.get(n) is None or status[n] >= 0.98 or gate(n):
                    continue
                if n not in queue:
                    pick = n
                    why.append(f"need {need / 1e6:.1f} MW (peak or standing+queued) > {WARN:.0%} of {cap / 1e6:.1f} MW")
                    urgent = need > URGENT * cap or bool(w.get("low_power"))
                break
            if pick or any(status.get(n) is not None and status[n] < 0.98 and n in queue for n in plans):
                break
    # 3. Research and scouting for the next stage the forecast will need.
    tech = researched(["electric-energy-distribution-1", "concrete", "uranium-mining", "nuclear-power",
                       "sulfur-processing", "kovarex-enrichment-process", "solar-energy"])
    con = db()
    uranium = con.execute("select count(*) from resource where name = 'uranium-ore'").fetchone()[0]
    con.close()
    design = forecast_design()
    research = []
    steam_ceiling = 59.4e6 + (37.8e6 if not home_dying else 0)
    if design > WARN * 59.4e6 or need > 0.5 * steam_ceiling:
        for t in ("electric-energy-distribution-1", "concrete", "sulfur-processing", "uranium-mining", "nuclear-power"):
            if not tech.get(t):
                research.append(t)
    if tech.get("nuclear-power") and need > 300e6 and not tech.get("kovarex-enrichment-process"):
        research.append("kovarex-enrichment-process")
    scout = (not uranium) and bool(research or tech.get("nuclear-power"))
    generate = []
    for name, _, _, _ in stages():
        if not (PLANS / f"{name}.json").exists() and gate_dry_ready(name):
            generate.append(name)
    r = dict(w)
    r.update(coal=clock, capacity2_w=cap, need_w=need, roadmap=status, design_all_w=design,
             queue=pick, urgent=urgent, why="; ".join(why), research=research, scout_uranium=scout, generate=generate,
             rule={"ok": not rule_why, "pin": rule_pick, "why": rule_why, "x": RULE_X})
    if not pick and w.get("queue") and w["queue"] not in unfed and not (home_dying and w["queue"].startswith("power-")):
        r["queue"], r["urgent"], r["why"] = w["queue"], w["urgent"], w["why"]
    hh = f"{home_h:.1f} h" if home_h is not None else "?"
    r["line"] = (f"power2: {w['now_w'] / 1e6:.1f} MW now, capacity {cap / 1e6:.1f} MW, need {need / 1e6:.1f} MW; home coal "
                 f"{clock['home_coal']:,} under {clock['home_drills']} live drills ({clock.get('home_dry', 0)} dry) = {hh}; NW coal {clock['nw_coal']:,} ({clock['nw_drills']} drills)"
                 + (f" | queue {r['queue']}" + (" FIRST" if r["urgent"] else "") + f" ({r['why']})" if r["queue"] else " | nothing to queue")
                 + (f" | steam sites wait for coal feeds: {', '.join(sorted(n for n in unfed if 'steam' in n))}" if unfed else "")
                 + (f" | research {', '.join(research)}" if research else "")
                 + (" | scout for uranium ore" if scout else "")
                 + (f" | generate {', '.join(generate)}" if generate else ""))
    return r


def gate_dry_ready(name):
    """A stage with no plan file whose dry plan's recipes are all enabled now."""
    path = DRY / f"{name}.json"
    if not path.exists():
        return False
    items = {e["item"] for e in json.loads(path.read_text(encoding="utf-8"))["entities"]}
    return all(enabled(items).values())


def forecast_design():
    """Design load of everything planned plus the estimates (agent/power.py forecast)."""
    from . import power
    demand, _ = power.forecast()
    return sum(row[2] for row in demand)


def print_forecast():
    design = forecast_design()
    print(f"design load of every plan in plans/ plus the estimates (bin/power forecast): {design / 1e6:.1f} MW\n")
    print(f"{'factory stage':32} {'MW':>7}  roadmap stage that carries it (at {WARN:.0%} of capacity)")
    caps, acc = [], 0.0
    for st, _, cap, _ in ROADMAP:
        acc = cap if st.startswith(("A", "B")) else acc + cap     # the home plant goes cold with its coal
        caps.append((st, acc))
    for label, mw in TARGETS + [("all plans now (design)", design / 1e6)]:
        which = next((f"{st} ({c:.0f} MW)" for st, c in caps if mw <= WARN * c), "beyond the roadmap: more 2x4 blocks")
        print(f"{label:32} {mw:7.1f}  {which}")
    print("\n90 packs/min: bin/outposts targets (bin/ratio need); 300 and 1000/min scale that linearly (2.19 MW per pack/min),"
          " before modules and beacons.")


def print_roadmap():
    from .power import standing
    names, keys = standing()
    print(f"{'stage':22} {'MW':>7}  {'for':58} plans")
    for label, plans, mw, what in ROADMAP:
        parts = []
        for n in plans:
            s = built_share(n, keys)
            g = gate(n)
            parts.append(f"{n} " + ("(no plan)" if s is None else f"{s:.0%}") + (f" waits for {', '.join(g)}" if g else ""))
        print(f"{label:22} {mw:7.1f}  {what:58} " + "; ".join(parts))
    print("\nplan generators (bin/power2 NAME, --dry to try one before its research):")
    for name, fn, mw, what in stages():
        print(f"  {name:18} +{mw:6.1f} MW  {what}")


# --- main -------------------------------------------------------------------------------------

def generate(name, dry, quiet):
    fns = {n: fn for n, fn, _, _ in stages()}
    p = fns[name](dry=dry)
    if p.problems:
        if not quiet:
            try:
                print(p.draw())
            except ValueError:
                pass
        raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems[:30]))
    items = {e["item"] for e in p.entities}
    missing = sorted(i for i, ok in enabled(items).items() if not ok)
    if missing and not dry:
        raise SystemExit(f"{name}: not generated, these recipes are not researched yet: {', '.join(missing)} "
                         f"(bin/power2 {name} --dry tries the layout without writing plans/)")
    if not quiet:
        print(p.draw())
    meta = {k: list(getattr(p, k)) for k in ("hub", "handover") if getattr(p, k, None)}
    path = save(p, dry, **meta)
    print(path, len(p.entities), "entities", f"{getattr(p, 'mw', 0):.1f} MW", p.bill())
    if missing:
        print(f"dry: waits for the recipes of {', '.join(missing)}")
    check([name], dry=dry)


# --- (d) tiling steam blocks on far coal, the big-pole backbone -----------------------------------

BLOCK_PAIRS = 5                    # pairs of touching boilers on each side of a block's belt
BLOCK_ROWS = 2 * BLOCK_PAIRS       # boilers on each side
PAIR_STEP = 9                      # 6 rows of a boiler pair + 3 free rows a builder can stand in
BLOCK_W, BLOCK_H = 27, 3 + PAIR_STEP * BLOCK_PAIRS
# Waves: (site name, a point in the coal patch, blocks). The patch is looked up by that point in
# world.db's patch table (ids change when bin/atlas rebuilds). Wave 1 takes the grid to 160 MW,
# wave 2 to 500 MW (docs/power2.md section 10).
STEAM_WAVES = {
    # north: 2 blocks, not 4: only two block sites near the patch stand in the defence interior
    # (block_nest_r); the other ground is the oil field pipes of oil-f-m166-m1380 or near the
    # spawners at (-260,-937). Wave 2's north block (east of the patch) makes it 108 MW.
    1: [("north", (-128, -1116), 2)],
    2: [("north", (-128, -1116), 1), ("west", (-712, -368), 1), ("far-east", (1109, -24), 2), ("wsw", (-1121, 628), 4)],
}
LINE_TARGETS = {   # where each site's big-pole line joins the grid: standing poles within 60 tiles of this point
    "north": (-31, -139), "west": (-407, -340), "far-east": (469, -28), "wsw": (-31, -139),
}
BACKBONE_EAST = ((104, -29), (469, -28))   # base trunk pole -> the east ore's poles (x 400..470)
V2_SPINE_X = 254                           # the v2 grid's corridor x = 255: its middle rows are 254..255
V2_SPINE_Y = (-33 - 4 - 13, -33 - 2 * 128 - 4)   # cells j = -1, -2: from the corridor edge + 13 (curves) north
V2_GRID_Y = -33                            # grid lines y = -33 + 128 j (docs/scale.md)
NW_FIRST = ["power2-nw-line", "coal-nw-1", "coal-nw-2", "power2-nw-3"]   # generators on dedicated coal first
RULE_X = 2.0                               # capacity >= 2 x (standing + queued design load): the user's rule
SITE_AROUND = 3.0                          # a steam site's blocks stand within 3 patch-widths of the patch
NEST_SHARE = 0.03                          # blocks keep this share of the factory's span from a nest
LINE_NEST_SHARE = 0.05                     # big-pole lines pay for passing within this share of the span of a nest
JOIN_SHARE = 0.03                          # a line ends at poles within this share of the span of its target


def steam_ratio():
    """Offshore pump : boilers : engines, and the coal of one boiler, from the prototypes."""
    water = N.steam_per_s(N.boiler_w, N.e("boiler")["target_temp"])
    return {"boilers_per_pump": N.pump / water, "engines_per_boiler": N.boiler_w / N.engine_w,
            "water_per_boiler": water, "coal_per_boiler_min": N.boiler_w / N.fuel["coal"] * 60}


def block_numbers(blocks=1):
    """MW, coal/min, drills, pumps and parts of `blocks` steam blocks."""
    r = steam_ratio()
    boilers = 2 * BLOCK_ROWS * blocks
    engines = round(boilers * r["engines_per_boiler"])
    coal = boilers * r["coal_per_boiler_min"]
    return {"blocks": blocks, "boilers": boilers, "engines": engines, "pumps": math.ceil(boilers * r["water_per_boiler"] / N.pump),
            "mw": min(boilers * N.boiler_w, engines * N.engine_w) / 1e6, "coal_min": coal,
            "drills": math.ceil(coal / 30.0), "belts_yellow": coal / 900}


def steam_block(p, bx, y0, pairs=BLOCK_PAIRS):
    """One block, 27 x (3 + 9 pairs) from (bx - 13, y0): a north-flowing coal belt on column bx
    (fed at its south end, (bx, y0 + height)); on each side pairs of touching boilers (their water
    ports meet) with three free rows after each pair, so a builder can stand within reach of
    everything; each boiler with an inserter from the belt and two engines; three pipes join the
    pairs across the free rows; a five-pipe bar on row y0 + 2 joins the two chains' north ends, so
    one offshore pump (1 : 20 boilers) feeds the block; medium poles in the free rows. Returns
    the water goals {tile: direction into the network} for the pump's pipe."""
    h = 3 + PAIR_STEP * pairs
    p.belt([(bx, y0 + h), (bx, y0 + 4)], last="north")
    for x in range(bx - 2, bx + 3):
        p.lay_pipe((x, y0 + 2), "water")
    for x in (bx - 8, bx - 1, bx + 7):
        p.add("medium-electric-pole", x, y0 + 1)
    for k in range(pairs):
        top0 = y0 + 3 + PAIR_STEP * k
        for top in (top0, top0 + 3):
            p.machine("boiler", bx + 2, top, dir="east")
            p.machine("steam-engine", bx + 4, top, dir="east")
            p.machine("steam-engine", bx + 9, top, dir="east")
            p.add(BOILER_FEED, bx + 1, top + 1, drop="east", replace=True)
            p.machine("boiler", bx - 3, top, dir="west")
            p.machine("steam-engine", bx - 8, top, dir="west")
            p.machine("steam-engine", bx - 13, top, dir="west")
            p.add(BOILER_FEED, bx - 1, top + 1, drop="west", replace=True)
        gap = top0 + 6
        if k < pairs - 1:
            for dy in range(3):
                p.lay_pipe((bx + 2, gap + dy), "water")
                p.lay_pipe((bx - 2, gap + dy), "water")
        for x in (bx - 8, bx - 1, bx + 7):
            p.add("medium-electric-pole", x, gap + 1)
    south = y0 + 3 + PAIR_STEP * (pairs - 1) + 6
    return {(bx - 3, y0 + 2): "east", (bx + 3, y0 + 2): "west", (bx - 2, y0 + 1): "south", (bx + 2, y0 + 1): "south",
            (bx, y0 + 1): "south", (bx - 2, south): "north", (bx + 2, south): "north"}


def water_chain(p, goals, near, rect):
    """An offshore pump on the nearest shore, piped to one of `goals` (steam_block's)."""
    from .oil import offshore_spots
    avoid = {t for t in rect if t not in goals}
    for land, d, back in offshore_spots(p, near)[:16]:
        saved, p.problems = p.problems, []
        ok = p.machine("offshore-pump", *land, dir=d) is not None and \
            p.connect((back, d), goals, "water", avoid=avoid, margin=BLOCK_H + 10, ug_cost=4)
        p.problems = saved
        if ok:
            return True
        if p.entities and p.entities[-1]["item"] == "offshore-pump":
            drop_last(p)
    p.problems.append(f"no offshore pump could be piped to the block near {near}")
    return False


def block_nest_r():
    """Tiles a steam block or a feed drill keeps from every spawner: the defence interior."""
    from .extent import frac
    from .schedule import NEST_SAFE
    return max(frac(NEST_SHARE), NEST_SAFE)


def nest_gap(p, pt, box=400):
    """Distance from `pt` to the nearest known spawner within `box` tiles (world.db), else inf."""
    rows = p.world.db.execute("select x, y from entity where type = 'unit-spawner' and x between ? and ? "
                              "and y between ? and ?", (pt[0] - box, pt[0] + box, pt[1] - box, pt[1] + box)).fetchall()
    return min((math.dist(pt, r) for r in rows), default=math.inf)


def coal_patch(point):
    """The coal patch row (world.db patch table) whose box holds `point`, else the nearest."""
    con = db()
    rows = con.execute("select id, amount, tiles, cx, cy, x1, y1, x2, y2, nest_dist, nest_spawners, drills, per_min "
                       "from patch where kind = 'ore' and name = 'coal'").fetchall()
    con.close()
    keys = ("id", "amount", "tiles", "cx", "cy", "x1", "y1", "x2", "y2", "nest_dist", "nest_spawners", "drills", "per_min")
    if not rows:
        return None
    best = min(rows, key=lambda r: 0 if r[5] <= point[0] <= r[7] and r[6] <= point[1] <= r[8] else math.dist(point, (r[3], r[4])))
    return dict(zip(keys, best))


def steam_site(name, point, blocks, wave, dry=False, shores=None):
    """plans/power2-steam-NAME-W.json: `blocks` steam blocks on free land beside the coal patch at
    `point`, each within reach of a shore (its two offshore pumps), wired together by medium poles,
    with a big hub pole on the side nearest the grid. The coal comes from the patch's drills (the
    expander's plan): one yellow belt per block into its feed tile."""
    pname = f"power2-steam-{name}-{wave}"
    p = new_plan(pname, "", dry)
    patch = coal_patch(point)
    if not patch:
        p.problems.append("no coal patch in world.db (bin/atlas build)")
        return p
    cx, cy = patch["cx"], patch["cy"]
    from .extent import frac
    around = SITE_AROUND * max(patch["x2"] - patch["x1"], patch["y2"] - patch["y1"])
    bounds = (int(patch["x1"] - around), int(patch["y1"] - around), int(patch["x2"] + around), int(patch["y2"] + around))
    feeds = []
    # A block is a polluter: it stands in the interior (schedule.NEST_SAFE from every known nest),
    # where the defence rule asks no turret of it. NEST_SHARE alone put north-1's south-west blocks
    # 136 and 187 tiles from the spawners at (-260,-937) (2026-12-20).
    nest_r = block_nest_r()
    # Blocks stay where the last version of this plan put them (the expander lays its coal belts
    # to their feed tiles): reuse each old box while its ground is still free.
    old = []
    for path_ in ((DRY if dry else PLANS) / f"{pname}.json", PLANS / f"{pname}.json"):
        if path_.exists():
            old = [f_.get("box") for f_ in json.loads(path_.read_text(encoding="utf-8")).get("feeds", []) if f_.get("box")]
            break
    for b in range(blocks):
        site = None
        if b < len(old) and any((x, y) in p.ignore for x in range(old[b][0], old[b][2]) for y in range(old[b][1], old[b][3])):
            # only a block that has begun to stand keeps its box; an unbuilt one is placed afresh
            ox, oy = old[b][0], old[b][1]
            if all(p._can(x, y) for x in range(ox - 2, ox + BLOCK_W + 2) for y in range(oy - 2, oy + BLOCK_H + 2)) \
                    and nest_gap(p, (ox + BLOCK_W / 2, oy + BLOCK_H / 2)) >= nest_r + max(BLOCK_W, BLOCK_H) / 2 + 2:
                site = (ox, oy)
        for shore in shores or (BLOCK_H // 2, BLOCK_H):     # a longer pump pipe before giving up
            site = site or find_site(p, BLOCK_W, BLOCK_H, margin=2, nest_r=nest_r, water=True, step=2,
                                     bounds=bounds, centre=(cx, cy), shore=shore)
        if not site:
            if shores is None:
                # the first block took the ground the next one needed (nearest the patch with a
                # short pump pipe): place them all again allowing the longer pipe from the start
                return steam_site(name, point, blocks, wave, dry, shores=(BLOCK_H,))
            p.problems.append(f"block {b + 1}: no free {BLOCK_W} x {BLOCK_H} site within {around:.0f} tiles of the patch "
                              f"and {BLOCK_H} of a shore")
            return p
        x0, y0 = site
        bx = x0 + 13
        rect = {(x, y) for x in range(x0 - 1, x0 + BLOCK_W + 1) for y in range(y0 - 1, y0 + BLOCK_H + 1)}
        p.phase = 10 * b
        goals = steam_block(p, bx, y0)
        p.phase = 10 * b + 1
        water_chain(p, goals, (bx, y0 + BLOCK_H // 2), rect)
        feeds.append({"block": b + 1, "feed": [bx, y0 + BLOCK_H], "dir": "north", "box": [x0, y0, x0 + BLOCK_W, y0 + BLOCK_H],
                      "coal_min": round(block_numbers()["coal_min"])})
        # keep the feed tile and the column south of it free for the expander's belt
        p.held |= {(bx, y0 + BLOCK_H + k) for k in range(1, 4)}
    p.phase = 10 * blocks
    # Each block's medium poles are one group; a big pole beside each block, and big-pole hops
    # (searched, kept off the ore) join the blocks: no small wiring across the coal patch.
    target = LINE_TARGETS.get(name, BASE_CENTRE)
    reach_big = N.e("big-electric-pole")["wire"] - 0.5
    bigs = []
    for b, f in enumerate(feeds):
        bx, y0 = f["feed"][0], f["feed"][1] - BLOCK_H
        mine = [(e["x"], e["y"]) for e in p.entities if e["item"] == "medium-electric-pole"
                and bx - 13 <= e["x"] <= bx + 14 and y0 <= e["y"] <= y0 + BLOCK_H]
        spots = [(x, y) for (mx, my) in mine for x in range(int(mx) - 9, int(mx) + 9) for y in range(int(my) - 9, int(my) + 9)
                 if math.dist((x + 1, y + 1), (mx, my)) <= 8.5 and free2(p, x, y)]
        if not spots:
            p.problems.append(f"block {b + 1}: no room for its big pole")
            return p
        spot = min(spots, key=lambda s_: math.dist((s_[0] + 1, s_[1] + 1), target))
        p.add("big-electric-pole", *spot)
        bigs.append(spot)
    order = sorted(range(len(bigs)), key=lambda i: math.dist(bigs[i], target))
    hub = bigs[order[0]]
    joined = [hub]
    cost = line_cost(p, ore=3.0)
    for i in order[1:]:
        goals = [((x + 1, y + 1), 32.0) for x, y in joined]
        path = big_path(p, bigs[i], goals, (hub[0] + 1, hub[1] + 1), cost=cost)
        if path is None:
            p.problems.append(f"no big-pole hop from block pole {bigs[i]} to the others")
            return p
        for s_ in path:
            p.add("big-electric-pole", *s_)
        joined += [bigs[i]] + path
    n = block_numbers(blocks)
    p.description = (f"Steam wave {wave}, site {name}: {blocks} blocks of 20 boilers / 40 engines / 1 offshore pump "
                     f"(2.1 ratio 1 pump : 20 boilers : 40 engines) = {n['mw']:.0f} MW, coal {n['coal_min']:.0f}/min from the "
                     f"patch at ({cx:.0f},{cy:.0f}) ({patch['amount']:,} coal, {patch['drills']} drills max = "
                     f"{patch['per_min']:.0f}/min): one yellow belt of {n['coal_min'] / max(1, blocks):.0f}/min into each feed tile. "
                     f"Hub big pole {hub}; {line_name(name, wave)} wires it to the grid.")
    p.mw = n["mw"]
    p.feeds = feeds
    p.hub = hub
    p.patch = patch
    return p


# Big-pole lines found by search: any direction, around water, cliffs, buildings and other plans.

def _big_offsets(reach):
    """Hops for the big-pole search: 96 directions x 3 lengths near the wire reach."""
    out = set()
    for k in range(96):
        a = 2 * math.pi * k / 96
        for r in (reach - 1.0, reach - 4.0, reach - 9.0):
            dx, dy = round(r * math.cos(a)), round(r * math.sin(a))
            if math.hypot(dx, dy) <= reach - 0.5:
                out.add((dx, dy))
    return sorted(out)





def chunk_route(p, a, b):
    """Chunks (32 x 32) from the chunk of tile a to the chunk of tile b over charted ground: A* on
    the chunk graph (8 neighbours), dear through water and near nests. The big-pole search then
    stays within one chunk of this route, so a long line costs seconds, not minutes."""
    db_ = p.world.db
    charted = {(cx, cy) for cx, cy in db_.execute("select cx, cy from charted")}
    from . import world
    wet = world.water_chunks(db_)   # kept per chunk by the scan: no group-by over every water tile
    nests = defaultdict(int)
    for x, y in db_.execute("select x, y from entity where type = 'unit-spawner'"):
        for i in (-2, -1, 0, 1, 2):
            for j in (-2, -1, 0, 1, 2):
                nests[(int(x // 32) + i, int(y // 32) + j)] += 1
    s0, g0 = (int(a[0] // 32), int(a[1] // 32)), (int(b[0] // 32), int(b[1] // 32))
    best, prev, heap = {s0: 0.0}, {}, [(0.0, 0.0, s0)]
    while heap:
        _, g, c = heapq.heappop(heap)
        if c == g0:
            out = [c]
            while c in prev:
                c = prev[c]
                out.append(c)
            return out[::-1]
        if g > best.get(c, 1e18):
            continue
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                n = (c[0] + i, c[1] + j)
                if (i or j) and (n in charted or n == g0):
                    step = math.hypot(i, j) * (1 + 30 * wet.get(n, 0) / 1024 + min(3, nests.get(n, 0)))
                    if g + step < best.get(n, 1e18):
                        best[n], prev[n] = g + step, c
                        heapq.heappush(heap, (g + step + math.dist(n, g0), g + step, n))
    return None


def big_path(p, start, goals, target, reach=None, limit=40000, cost=None, weight=1.5, corridor=None):
    """Top-left tiles of big poles from the big pole whose top-left is `start` to a pole that
    stands in `goals` [(centre, wire reach)]: weighted A* over 2 x 2 spots, each hop at most
    `reach`. `cost(x, y)`: extra cost of a spot (ore, nests, trees). Returns the spots after
    `start` ([] when start already reaches a goal), or None."""
    reach = reach or (N.e("big-electric-pole")["wire"] - 0.5)
    cost = cost or (lambda x, y: 0.0)
    if corridor is None and math.dist(start, target) > 8 * reach:
        # A long line: legs along the chunk route, each a short search to a waypoint.
        route = chunk_route(p, start, target)
        if route:
            corridor = {(c[0] + i, c[1] + j) for c in route for i in (-2, -1, 0, 1, 2) for j in (-2, -1, 0, 1, 2)}
            ways = [(c[0] * 32 + 16, c[1] * 32 + 16) for c in route[4:-4:4]]
            out, at = [], start
            for w in ways:
                leg = big_path(p, at, [(w, reach + 24)], w, reach, limit, cost, weight, corridor)
                if leg is None:
                    return None
                out += leg
                at = out[-1] if out else at
            leg = big_path(p, at, goals, target, reach, limit, cost, weight, corridor)
            return None if leg is None else out + leg
    offs = _big_offsets(reach)
    ok = {}
    charted = {(cx, cy) for cx, cy in p.world.db.execute("select cx, cy from charted")}
    if corridor:
        charted &= corridor

    def free(t):
        v = ok.get(t)
        if v is None:
            v = ok[t] = ((t[0] // 32, t[1] // 32) in charted and ((t[0] + 1) // 32, (t[1] + 1) // 32) in charted
                         and free2(p, *t))
        return v

    def done(s):
        c = (s[0] + 1, s[1] + 1)
        return any(math.dist(c, g) <= (r if r > reach else min(reach, r) - 0.5) for g, r in goals)
    h = lambda s: weight * math.dist((s[0] + 1, s[1] + 1), target) / reach
    best, prev, closed, costs = {start: 0.0}, {}, set(), {}
    big_path.closest = None     # the spot nearest the target reached (for the problem report)
    heap = [(h(start), 0.0, start)]
    while heap and len(closed) < limit:
        _, g, s = heapq.heappop(heap)
        if s in closed:
            continue
        closed.add(s)
        if big_path.closest is None or h(s) < h(big_path.closest):
            big_path.closest = s
        if done(s):
            path = []
            while s != start:
                path.append(s)
                s = prev[s]
            return path[::-1]
        for dx, dy in offs:
            t = (s[0] + dx, s[1] + dy)
            if t in closed or not free(t):
                continue
            k = costs.get(t)
            if k is None:
                k = costs[t] = cost(*t)
            c = g + 1.0 + k
            if c == math.inf:
                continue
            if c < best.get(t, 1e18):
                best[t], prev[t] = c, s
                heapq.heappush(heap, (c + h(t), c, t))
    return None


big_path.closest = None


def standing_poles(p, near, radius=None):
    """[(centre, wire reach)] of the poles standing within `radius` (default: JOIN_SHARE of the
    factory's span) of `near` (world.db)."""
    from .oil import PROTOS
    from .extent import frac
    radius = radius or frac(JOIN_SHARE)
    rows = p.world.db.execute("select name, x, y from entity where type = 'electric-pole' and force = 'player' "
                              "and x between ? and ? and y between ? and ?",
                              (near[0] - radius, near[0] + radius, near[1] - radius, near[1] + radius)).fetchall()
    out = []
    for name, x, y in rows:
        proto = PROTOS.entity(name)
        out.append(((x, y), proto["wire"] if proto else 7.5))
    return out


def in_corridor(x, y):
    """Is the 2 x 2 spot with top-left (x, y) on a rail row of the v2 grid (docs/scale.md)? A
    corridor is 8 wide (line -4 .. line +3); only its two middle rows/columns (line -1, line) may
    hold a pole. Grid lines: x = 255 + 128 i (i >= 0, y < -29), y = -33 + 128 j (j <= 0, x >= 104)."""
    def bad(a, line):
        lo, hi = line - 4, line + 3
        if a + 1 < lo or a > hi:
            return False
        return not (a == line - 1)          # the pole's two rows/columns are exactly line-1, line
    for j in range(-3, 1):
        line = V2_GRID_Y + 128 * j
        if x + 1 >= (104 if j == 0 else 251) and bad(y, line):
            return True
    if y < -29:
        for i in range(0, 4):
            if bad(x, V2_SPINE_X + 1 + 128 * i):
                return True
    return False


def line_cost(p, ore=0.5):
    """Extra cost of a big-pole spot: ore under it, trees, and nests within 100 tiles."""
    from .extent import frac
    near = frac(LINE_NEST_SHARE)
    cell = max(16, int(near))
    nests = [(x, y) for x, y in p.world.db.execute("select x, y from entity where type = 'unit-spawner'")]
    grid = defaultdict(list)
    for x, y in nests:
        grid[(int(x // cell), int(y // cell))].append((x, y))

    def cost(x, y):
        if in_corridor(x, y):
            return math.inf
        c = 0.0
        for i in (0, 1):
            for j in (0, 1):
                t = (x + i, y + j)
                if t in p.world.ore:
                    c += ore
                if t in p.world.wild:
                    c += 0.05
        gx, gy = int(x // cell), int(y // cell)
        danger = 0.0
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                for n in grid.get((gx + a, gy + b), ()):
                    d = math.dist((x, y), n)
                    if d < near:
                        danger += (near - d) / near
        return c + 3 * min(1.0, danger)     # at most 3 hops' worth: a line may pass nests when there is no other way
    return cost


def line_plan(name, start_spot, target, dry=False, start_is_new=False, doc=""):
    """plans/NAME.json: big poles from the spot `start_spot` (a big pole of another plan, or a new
    one when `start_is_new`) to the standing poles near `target`."""
    p = new_plan(name, doc, dry)
    goals = standing_poles(p, target)
    if not goals:
        p.problems.append(f"no standing pole near {target}")
        return p
    p.phase = 0
    if start_is_new:
        if not free2(p, *start_spot):
            p.problems.append(f"the first big pole's spot {start_spot} is taken")
            return p
        p.add("big-electric-pole", *start_spot)
    path = big_path(p, tuple(start_spot), goals, target, cost=line_cost(p))
    if path is None:
        p.problems.append(f"no big-pole route from {start_spot} to the poles near {target} (got as far as {big_path.closest})")
        return p
    for k, s in enumerate(path):
        p.phase = 1 + k // 10
        p.add("big-electric-pole", *s)
    length = math.dist(start_spot, path[-1]) if path else 0
    p.description = (doc + " " if doc else "") + (f"{len(path) + (1 if start_is_new else 0)} big poles from {tuple(start_spot)} to the "
                                                   f"grid near {target} ({length:.0f} tiles as the crow flies).")
    return p


def line_name(name, wave):
    """power2-line-NAME for a site's first wave, power2-line-NAME-WAVE for later waves on it."""
    first = min(w for w, sites in STEAM_WAVES.items() if any(n == name and b for n, _, b in sites))
    return f"power2-line-{name}" if wave == first else f"power2-line-{name}-{wave}"


def line_for(name, wave, dry=False):
    """The big-pole line from a steam site's hub to the grid."""
    path = (DRY if dry else PLANS) / f"power2-steam-{name}-{wave}.json"
    if not path.exists():
        p = new_plan(line_name(name, wave), "", dry)
        p.problems.append(f"generate power2-steam-{name}-{wave} first ({path} is missing)")
        return p
    data = json.loads(path.read_text(encoding="utf-8"))
    hub = data.get("hub")
    if not hub:
        p = new_plan(line_name(name, wave), "", dry)
        p.problems.append(f"{path.name} has no hub")
        return p
    lname = line_name(name, wave)
    kept = standing_line(lname)
    if kept:
        return line_extend(lname, tuple(hub), kept, dry,
                           doc=f"Backbone: the steam site {name} (hub pole {tuple(hub)}) to the main grid.")
    return line_plan(lname, tuple(hub), LINE_TARGETS.get(name, BASE_CENTRE), dry,
                     doc=f"Backbone: the steam site {name} (hub pole {tuple(hub)}) to the main grid.")


def standing_line(lname):
    """Top-left spots of the big poles of plans/LNAME.json that stand (world.db), when they all
    stand: a built line is kept and only extended when its site moves."""
    path = PLANS / f"{lname}.json"
    if not path.exists():
        return []
    spots = [(math.floor(e["x"] - 1), math.floor(e["y"] - 1)) for e in json.loads(path.read_text(encoding="utf-8"))["entities"]
             if e["item"] == "big-electric-pole"]
    con = db()
    try:
        have = sum(1 for x, y in spots if con.execute(
            "select 1 from entity where name = 'big-electric-pole' and x = ? and y = ?", (x + 1, y + 1)).fetchone())
    finally:
        con.close()
    return spots if spots and have == len(spots) else []


def line_extend(lname, hub, kept, dry, doc=""):
    """The standing line `kept` (every pole stays in the plan, so a lost one is rebuilt) plus
    big-pole hops from the site's hub to its nearest pole. A steam site regenerated away from
    its old hub (north-1 left the ground near the spawners at (-260,-937), 2026-12-20) costs a
    few poles, not a second line to the base."""
    p = new_plan(lname, doc, dry)
    p.phase = 0
    for s in kept:
        p.add("big-electric-pole", *s)
    reach = N.e("big-electric-pole")["wire"] - 0.5
    goals = [((x + 1, y + 1), reach + 0.5) for x, y in kept]
    near = min(kept, key=lambda s: math.dist(s, hub))
    path = big_path(p, hub, goals, (near[0] + 1, near[1] + 1), cost=line_cost(p))
    if path is None:
        p.problems.append(f"no big-pole route from the hub {hub} to the standing line (got as far as {big_path.closest})")
        return p
    p.phase = 1
    for s in path:
        p.add("big-electric-pole", *s)
    p.description = (doc + " " if doc else "") + (f"{len(kept)} standing big poles and {len(path)} new ones from the hub "
                                                   f"{hub} to the line's pole {near}.")
    return p


def backbone_east(dry=False):
    """Big poles from the base trunk to the east ore (x 400..470, y -30..30): the first big pole
    beside the trunk's pole nearest (104,-29), then a search to the east ore's poles."""
    p = new_plan("power2-backbone-east", "", dry)
    src = standing_poles(p, BACKBONE_EAST[0], N.e("big-electric-pole")["wire"])
    if not src:
        p.problems.append(f"no standing pole near {BACKBONE_EAST[0]}")
        return p
    (c, r) = min(src, key=lambda g: math.dist(g[0], BACKBONE_EAST[0]))
    spots = [(x, y) for x in range(int(c[0]) - 8, int(c[0]) + 8) for y in range(int(c[1]) - 8, int(c[1]) + 8)
             if math.dist((x + 1, y + 1), c) <= min(r, 30) - 0.5 and free2(p, x, y)]
    if not spots:
        p.problems.append(f"no room for a big pole beside the pole at {c}")
        return p
    first = min(spots, key=lambda s: math.dist((s[0] + 1, s[1] + 1), BACKBONE_EAST[1]))
    p.phase = 0
    p.add("big-electric-pole", *first)
    goals = standing_poles(p, BACKBONE_EAST[1])
    path = big_path(p, first, goals, BACKBONE_EAST[1], cost=line_cost(p))
    if path is None:
        p.problems.append("no big-pole route to the east ore")
        return p
    for k, s in enumerate(path):
        p.phase = 1 + k // 10
        p.add("big-electric-pole", *s)
    p.description = (f"Backbone east: {len(path) + 1} big poles from the trunk pole {c} to the east ore's poles near "
                     f"{BACKBONE_EAST[1]}, so the east ore, the v2 grid and the far-east steam site share one strong line.")
    return p


def backbone_v2(dry=False):
    """Big poles on the v2 grid's west corridor (x = 255, middle columns 254..255), y -40..-290,
    joined to the east backbone: every cell (0,-1), (0,-2) and the cells east draw from it
    (docs/scale.md: power on the corridor's middle rows)."""
    p = new_plan("power2-backbone-v2", "", dry)
    reach = N.e("big-electric-pole")["wire"] - 0.5
    lines = [V2_GRID_Y + 128 * j for j in range(-4, 1)]

    def at_crossing(yy):    # 13 tiles each side of a grid line's corridor: the junction curves
        return any(abs(yy + 0.5 - ln) <= 4 + 13 for ln in lines)
    # Anchors: the spine's south end and the centre 2 x 2 of every junction it passes (it lies
    # between all four rail pairs); poles between them evenly, out of the junction zones.
    anchors = [V2_SPINE_Y[0]] + [ln - 1 for ln in lines if V2_SPINE_Y[1] <= ln - 1 < V2_SPINE_Y[0]]
    anchors = sorted(set(anchors), reverse=True)
    if anchors[-1] > V2_SPINE_Y[1] + 4:
        anchors.append(V2_SPINE_Y[1])
    spots = []
    for k, (ya, yb) in enumerate(zip(anchors, anchors[1:])):
        n = max(1, math.ceil((ya - yb) / (reach - 3)))
        for m in range(0 if k == 0 else 1, n + 1):
            yi = round(ya - (ya - yb) * m / n)
            junction = yi in anchors[1:] and yi != V2_SPINE_Y[1]
            for dy in (0, -1, 1, -2, 2, -3, 3):
                y = yi + dy
                if free2(p, V2_SPINE_X, y) and (junction and dy == 0 or not (at_crossing(y) or at_crossing(y + 1))):
                    spots.append((V2_SPINE_X, y))
                    break
            else:
                p.problems.append(f"v2 corridor: no free 2x2 at x={V2_SPINE_X} near y={yi}")
                return p
    p.phase = 0
    for s in spots:
        p.add("big-electric-pole", *s)
    # Join the spine's south end to the east backbone (a reserved plan) or a standing pole.
    east = PLANS / "power2-backbone-east.json"
    joins = []
    if east.exists():
        joins = [((e["x"], e["y"]), 32.0) for e in json.loads(east.read_text(encoding="utf-8"))["entities"]
                 if e["item"] == "big-electric-pole"]
    joins += standing_poles(p, (V2_SPINE_X, -30), reach)
    s0 = (spots[0][0] + 1, spots[0][1] + 1)
    if not any(math.dist(s0, g) <= min(reach, r) - 0.5 for g, r in joins):
        path = big_path(p, spots[0], joins, (V2_SPINE_X, -30), cost=line_cost(p)) if joins else None
        if not path:
            p.problems.append("the v2 spine reaches neither the east backbone nor a standing pole")
            return p
        for s in path:
            p.add("big-electric-pole", *s)
    p.description = (f"Backbone v2: big poles on the grid corridor x = {V2_SPINE_X}..{V2_SPINE_X + 1} from y {V2_SPINE_Y[0]} "
                     f"to {V2_SPINE_Y[1]}, joined to the east backbone; cells draw from their south corridor (docs/scale.md).")
    return p


def steam_wave(wave, save_=False, quiet=False, only=None):
    """Generate a wave's site plans and their lines (runtime/power2-dry/, or plans/ with save_).
    Prints the numbers, the coal request for the expander, and the plan-graph lines."""
    dry = not save_
    sites = STEAM_WAVES.get(wave)
    if not sites:
        raise SystemExit(f"no steam wave {wave}; waves: {', '.join(map(str, STEAM_WAVES))}")
    made, bad = [], 0
    for name, point, blocks in sites:
        if not blocks or (only and name not in only):
            continue
        p = steam_site(name, point, blocks, wave, dry)
        if p.problems:
            print(f"power2-steam-{name}-{wave}: " + "; ".join(p.problems[:6]))
            bad += 1
            continue
        save(p, dry, hub=list(p.hub), feeds=p.feeds, mw=round(p.mw, 1))
        made.append(p.name)
        n = block_numbers(blocks)
        pt = p.patch
        print(f"{p.name}: {len(p.entities)} entities, {n['mw']:.0f} MW, coal {n['coal_min']:.0f}/min = {n['drills']} drills "
              f"on the coal patch at ({pt['cx']:.0f},{pt['cy']:.0f}) [{pt['amount']:,}, {pt['drills']} drills max, "
              f"nest {pt['nest_dist']:.0f} tiles], {p.bill()}")
        for f in p.feeds:
            print(f"  expand request: block {f['block']}: {f['coal_min']} coal/min on a yellow belt heading {f['dir']} into "
                  f"({f['feed'][0]},{f['feed'][1]})")
        if feed_main([p.name], dry, quiet=True):
            bad += 1
            continue
        made.append(feed_name(p.name))
        line = (DRY if dry else PLANS) / f"{line_name(name, wave)}.json"
        q = line_for(name, wave, dry)
        if q.problems:
            print(f"{q.name}: " + "; ".join(q.problems[:6]))
            bad += 1
            continue
        save(q, dry)
        made.append(q.name)
        print(f"{q.name}: {len(q.entities)} big poles, {q.bill()}  -> {line}")
    return made, bad


def feed_status():
    """{steam site plan: [(feed tile, the plan whose belt ends on it, or None)]}. A steam site
    takes its coal from a belt someone else lays into each block's feed tile (steam_site); a site
    whose feed tiles no plan reaches would stand cold: 80 boilers of power2-steam-north-1 were
    queued first with nothing to fuel them (lint, 2026-12-20)."""
    belts = {}
    for path in PLANS.glob("*.json"):
        if path.stem.startswith("power2-steam-"):
            continue
        try:
            ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        except (OSError, ValueError, KeyError):
            continue
        for e in ents:
            if "belt" in e["item"]:
                belts.setdefault((math.floor(e["x"]), math.floor(e["y"])), path.stem)
    out = {}
    for path in sorted(PLANS.glob("power2-steam-*.json")):
        try:
            feeds = json.loads(path.read_text(encoding="utf-8")).get("feeds") or []
        except (OSError, ValueError):
            continue
        out[path.stem] = [((f["feed"][0], f["feed"][1]), belts.get((f["feed"][0], f["feed"][1]))) for f in feeds]
    return out


def unfed_sites():
    """Steam site plans (and their big-pole lines) to hold back: a block of the site has no
    coal belt planned into its feed tile. The line is useless before the site, so it waits too."""
    out = set()
    for site, feeds in feed_status().items():
        if not feeds or any(by is None for _, by in feeds):
            out.add(site)
            parts = site[len("power2-steam-"):].rsplit("-", 1)
            if len(parts) == 2 and parts[1].isdigit() and any(n == parts[0] for n, _, _ in STEAM_WAVES.get(int(parts[1]), [])):
                out.add(line_name(parts[0], int(parts[1])))
    return out


def print_feeds():
    for site, feeds in feed_status().items():
        ok = sum(1 for _, by in feeds if by)
        print(f"{site}: {ok} of {len(feeds)} feed tiles reached by a coal belt"
              + "".join(f"\n  block feed {t}: " + (by or "NOTHING (expand request: a coal belt heading north into it)")
                        for t, by in feeds))


FEED_STUB = 3      # tiles of straight north-going belt that end a feed: the site keeps them free


def feed_name(site):
    """power2-steam-north-1 -> power2-feed-north-1."""
    return "power2-feed-" + site[len("power2-steam-"):]


def feed_bands(p, patch_box, spawners, keep):
    """coalnw.pack's drill bands over the coal in patch_box, without the drills that stand
    within `keep` of a spawner (a drill pollutes too: the feed stays in the interior)."""
    from . import coalnw
    x1, y1, x2, y2 = patch_box
    patches = coalnw.coal_patches(p.world, box=(x1 - 4, y1 - 4, x2 + 4, y2 + 4))
    if not patches:
        return []
    out = []
    for tiles in patches[:3]:
        if len(tiles) < 40:
            continue
        for b in coalnw.pack(p, coalnw.bbox(tiles), busy=frozenset(t for o in out for d in o["drills"]
                                                                    for t in [(d[0] + i, d[1] + j) for i in range(3) for j in range(3)])):
            far = lambda d: all(math.dist((d[0] + 1.5, d[1] + 1.5), s_) >= keep for s_ in spawners)
            units = [dict(u, drills=[d for d in u["drills"] if far(d)]) for u in b["unit_list"]]
            # keep the longest run of units that still has drills (a band's belt is one piece)
            runs, cur = [], []
            for u in units:
                if u["drills"]:
                    cur.append(u)
                elif cur:
                    runs.append(cur)
                    cur = []
            if cur:
                runs.append(cur)
            if not runs:
                continue
            best = max(runs, key=lambda r: sum(len(u["drills"]) for u in r))
            poles = []
            for u in best:
                poles += [t for t in u["poles"] if t not in poles]
            out.append({**b, "unit_list": best, "drills": [d for u in best for d in u["drills"]], "poles": poles,
                        "belt": (best[0]["ux"], best[-1]["ux"] + 5), "units": len(best)})
    return out


def feed_band(p, b, target):
    """coalnw.lay_band, the belt flowing toward `target`'s side (a band is 7 rows of drills and
    belt: a feeder cannot dive under the next one). Returns (last tile, the tile after it)."""
    for x, y, facing in b["drills"]:
        p.add("electric-mining-drill", x, y, dir=facing)
    for t in b["poles"]:
        p.add("small-electric-pole", *t)
    xa, xb = b["belt"]
    if target[0] < (xa + xb) / 2:
        p.belt([(xb, b["by"]), (xa, b["by"])])
        return (xa, b["by"]), (xa - 1, b["by"])
    p.belt([(xa, b["by"]), (xb, b["by"])])
    return (xb, b["by"]), (xb + 1, b["by"])


def feed_region(p, bands, rate, target, then):
    """coalnw.region without its NW-island wiring: lay the bands, route a feeder from the band
    nearest `target` into it (then `then` lays the stub), join the other bands from the side,
    chain the bands' first poles. Returns {drills, bands, feeder}."""
    from . import coalnw
    total = sum(len(b["drills"]) for b in bands) * rate
    feeder_item = coalnw.belt_item(total / 2) if len(bands) == 1 else coalnw.belt_item(total)
    feeder = None
    for b in bands:
        side = max(sum(1 for d in b["drills"] if d[2] == f_) for f_ in ("south", "north"))
        n0 = len(p.entities)
        b["end"], b["out"] = feed_band(p, b, target)
        coalnw.retier(p, n0, coalnw.belt_item(side * rate))
    for b in bands:
        start = b["out"]
        n1 = len(p.entities)
        if feeder is None:
            p.route(start, target, last="north")
            then(p)
            feeder = [t for t, i in p.tiles.items() if i >= n1 and layout.base(p.entities[i]["item"]) in
                      ("transport-belt", "underground-belt")]
        else:
            laid = coalnw.join(p, start, feeder)
            if laid is None:
                p.problems.append(f"band y={b['by']} found no way into the feeder")
                continue
            feeder += laid
        coalnw.retier(p, n1, feeder_item)
    firsts = [b["poles"][0] for b in bands]
    for a, c in zip(firsts, firsts[1:]):
        p.wire(a, c)
    return {"drills": sum(len(b["drills"]) for b in bands), "bands": len(bands), "feeder": feeder_item}


def steam_feed(site, dry=False):
    """plans/power2-feed-SITE.json: the coal for a steam site's blocks (steam_site leaves it to
    "the expander", and nobody made it: every site stood in `hold`, 2026-12-20). For each block:
    drill bands on the site's coal patch, nearest its feed tile first, as many as the block burns
    (540/min = 18 drills at 30/min, fewer with mining productivity), their belts joined into one
    feeder that ends going north on the block's feed tile (the site's own first belt tile: the same
    belt, the same way). Drills stand in the interior like the blocks (block_nest_r). Power: the
    bands' small poles, wired to the nearest medium pole of the site's block."""
    from . import coalnw
    src = ((DRY if dry else PLANS) / f"{site}.json")
    if not src.exists():
        src = PLANS / f"{site}.json"
    doc = json.loads(src.read_text(encoding="utf-8"))
    feeds = doc.get("feeds") or []
    name = feed_name(site)
    others = [q.stem for q in PLANS.glob("*.json") if q.stem not in (name, site)]
    p = layout.Plan(name, "", reserve=others)
    site_ents = doc["entities"]
    for e in site_ents:     # the site's ground (dry or real) is not ours to build on
        for c in p.footprint(e):
            p.reserved.setdefault(c, (site, e["item"]))
            if layout.base(e["item"]) in layout.BELTS:
                p.reserved_dir.setdefault(c, (e.get("dir", "north"), e.get("ug")))
    rate = coalnw.drill_rate(coalnw.productivity_levels(p.world))
    if not feeds:
        p.problems.append(f"{site}: no feeds in the plan")
        return p
    xs = [f["box"][0] for f in feeds] + [f["box"][2] for f in feeds]
    ys = [f["box"][1] for f in feeds] + [f["box"][3] for f in feeds]
    mid = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    patch = coal_patch(mid)
    if not patch:
        p.problems.append("no coal patch in world.db (bin/atlas build)")
        return p
    keep = block_nest_r()
    m = 600
    spawners = [tuple(r) for r in p.world.db.execute(
        "select x, y from entity where type = 'unit-spawner' and x between ? and ? and y between ? and ?",
        (patch["x1"] - m, patch["x2"] + m, patch["y1"] - m, patch["y2"] + m))]
    stubs = {(f_["feed"][0], f_["feed"][1] + k) for f_ in feeds for k in range(1, FEED_STUB + 1)}
    p.held |= stubs      # no drill on a feed's last tiles
    pool = feed_bands(p, (patch["x1"], patch["y1"], patch["x2"], patch["y2"]), spawners, keep)
    medium = [(math.floor(e["x"]), math.floor(e["y"])) for e in site_ents if e["item"] == "medium-electric-pole"]
    report = []
    # The block whose feed is farthest from the coal chooses first (the near ones have more choice).
    centre = (patch["cx"], patch["cy"])
    for f in sorted(feeds, key=lambda f_: -math.dist(f_["feed"], centre)):
        fx, fy = f["feed"]
        want = math.ceil(f["coal_min"] / rate - 1e-9)
        chosen = coalnw.choose(pool, (fx, fy), want)
        got = sum(len(b["drills"]) for b in chosen)
        if got < want:
            p.problems.append(f"block {f['block']}: {got} of {want} drills left on the patch in the interior")
            return p
        used = {id(b) for b in chosen}
        # a trimmed band is a copy: drop its original from the pool
        pool = [b for b in pool if id(b) not in used and not any(b["by"] == c["by"] and b["belt"][0] <= c["belt"][0]
                                                                 and c["belt"][1] <= b["belt"][1] for c in chosen)]
        p.phase = 10 * f["block"]
        n0 = len(p.entities)
        stub = (fx, fy + FEED_STUB)
        for t in [(fx, fy + k) for k in range(1, FEED_STUB + 1)]:
            p.held.discard(t)
        r = feed_region(p, chosen, rate, stub, lambda p_: p_.belt([(fx, fy + FEED_STUB - 1), (fx, fy)], last="north"))
        if p.problems:
            return p
        # the feed tile is the site's own first belt: the same piece, not a faster one
        if (fx, fy) in p.tiles and (fx, fy) in p.reserved:
            p.entities[p.tiles[(fx, fy)]]["item"] = p.reserved[(fx, fy)][1]
        first = chosen[0]["poles"][0]
        mine = [t for t in medium if f["box"][0] - 1 <= t[0] <= f["box"][2] + 1 and f["box"][1] - 1 <= t[1] <= f["box"][3] + 1]
        goal = min(mine or medium, key=lambda t: abs(t[0] - first[0]) + abs(t[1] - first[1]))
        near = [(goal[0] + dx, goal[1] + dy) for dx in range(-6, 7) for dy in range(-6, 7)
                if abs(dx) + abs(dy) <= 7 and p._can(goal[0] + dx, goal[1] + dy)]
        if not near:
            p.problems.append(f"block {f['block']}: no tile beside its pole {goal} for the feed's last pole")
            return p
        end = min(near, key=lambda t: abs(t[0] - first[0]) + abs(t[1] - first[1]))
        p.wire(first, end)
        report.append(f"block {f['block']}: {r['drills']} drills ({r['drills'] * rate:.0f}/min) in {r['bands']} bands, "
                      f"{r['feeder']} into ({fx},{fy})")
        p.order[n0:] = [p.phase] * (len(p.entities) - n0)
    p.description = (f"Coal for {site}: " + "; ".join(report) + f". Drills {keep:.0f}+ tiles from every spawner, "
                     f"{rate:.1f} coal/min each (docs/power2.md).")
    return p


def feed_main(sites, dry, quiet=False):
    bad = 0
    for site in sites:
        p = steam_feed(site, dry)
        if p.problems:
            print(f"{p.name}: " + "; ".join(p.problems[:6]))
            bad += 1
            continue
        path = save(p, dry)
        print(f"{p.name}: {len(p.entities)} entities, {p.bill()} -> {path}")
        if not quiet:
            print("  " + p.description)
    return bad


def wave_status(wave, keys=None):
    """[(plan, built share or None)] of a wave's plans in build order (line first, then the site)."""
    out = []
    for name, _, blocks in STEAM_WAVES.get(wave, []):
        if not blocks:
            continue
        for n in (line_name(name, wave), f"power2-steam-{name}-{wave}", f"power2-feed-{name}-{wave}"):
            out.append((n, built_share(n, keys) if keys is not None else None))
    return out


def with_needs(plans, keys):
    """[(plan, share)] with each plan's unbuilt `needs` (config/plan-graph.json, read only) put
    before it: a steam site is pinned only after the expander's coal drills it needs."""
    try:
        graph = json.loads((ROOT / "config" / "plan-graph.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        graph = {}
    out, seen = [], set()

    def visit(n, depth=0):
        if n in seen or depth > 6:
            return
        seen.add(n)
        for m in (graph.get(n) or {}).get("needs", []) if isinstance(graph.get(n), dict) else []:
            visit(m, depth + 1)
        out.append((n, built_share(n, keys) if keys is not None else None))
    for n, _ in plans:
        visit(n)
    return out


def capacity_rule(cap_w, committed_w, waves, queue, gated=lambda n: False):
    """The rule (user, 2026-12-19): capacity >= RULE_X x the demand forecast (standing + queued
    plans at design load). When it does not hold, the next steam wave's first plan that exists,
    is researched and does not stand is put first. `waves`: [(wave, [(plan, share)])] in order.
    Returns (plan or None, why)."""
    if cap_w >= RULE_X * committed_w:
        return None, ""
    why = (f"capacity {cap_w / 1e6:.1f} MW < {RULE_X:.0f} x {committed_w / 1e6:.1f} MW (standing + queued at design)")
    for _, plans in waves:
        for n, share in plans:
            if share is None or share >= 0.98 or gated(n):
                continue
            return n, why
    return None, why + ": no steam wave plan left to build (bin/power2 steam N --save, or nuclear)"


def print_steam():
    r = steam_ratio()
    one = block_numbers()
    print(f"2.1 ratio: 1 offshore pump ({N.pump:.0f} water/s) : {r['boilers_per_pump']:.0f} boilers ({r['water_per_boiler']:.0f}/s, "
          f"{N.boiler_w / 1e6:.1f} MW, coal {r['coal_per_boiler_min']:.0f}/min) : {r['boilers_per_pump'] * r['engines_per_boiler']:.0f} "
          f"engines ({N.engine_w / 1e6:.1f} MW)")
    print(f"block ({BLOCK_W} x {BLOCK_H}): {one['boilers']} boilers, {one['engines']} engines, {one['pumps']} pumps = {one['mw']:.0f} MW, "
          f"coal {one['coal_min']:.0f}/min = {one['drills']} electric drills = {one['belts_yellow']:.2f} yellow belt")
    for wave, sites in STEAM_WAVES.items():
        for name, point, blocks in sites:
            if not blocks:
                continue
            pt = coal_patch(point) or {}
            n = block_numbers(blocks)
            hours = pt.get("amount", 0) / n["coal_min"] / 60 if n["coal_min"] else 0
            print(f"wave {wave} {name:9} {blocks} blocks {n['mw']:5.0f} MW  coal {n['coal_min']:5.0f}/min = {n['drills']:3} drills on "
                  f"({pt.get('cx', 0):.0f},{pt.get('cy', 0):.0f}) {pt.get('amount', 0):,} ({pt.get('drills')} drills max, "
                  f"{hours:.0f} h at this rate, nest {pt.get('nest_dist', 0):.0f})")


# --- (e) the nuclear path: uranium patch, mine with sulfuric acid, research chain ------------------

URANIUM_POINT = (847, 837)         # patch 70 in world.db: 4.38M, 1,228 tiles from the base, a lake beside it
NUCLEAR_TECHS = ["uranium-mining", "uranium-processing", "nuclear-power", "kovarex-enrichment-process",
                 "nuclear-fuel-reprocessing"]
MINE_BLOCKS = 2                    # 2x2 reactor blocks the first mine is sized for (960 MW of fuel)


def uranium_patches():
    """Uranium patches of world.db with distance, nests within 100 / 160 tiles of the patch edge,
    water near it."""
    con = db()
    rows = con.execute("select id, amount, x1, y1, x2, y2 from patch where kind = 'ore' and name = 'uranium-ore'").fetchall()
    out = []
    for pid, amount, x1, y1, x2, y2 in rows:
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        sp = con.execute("select x, y from entity where type = 'unit-spawner' and x between ? and ? and y between ? and ?",
                         (x1 - 160, x2 + 160, y1 - 160, y2 + 160)).fetchall()
        d = sorted(math.dist((x, y), (max(x1, min(x2, x)), max(y1, min(y2, y)))) for x, y in sp)
        water = con.execute("select count(*) from water where x between ? and ? and y between ? and ?",
                            (x1 - 60, x2 + 60, y1 - 60, y2 + 60)).fetchone()[0]
        out.append({"id": pid, "amount": amount, "box": (x1, y1, x2, y2), "centre": (cx, cy),
                    "dist": math.dist((cx, cy), BASE_CENTRE), "nests_100": sum(1 for v in d if v <= 100),
                    "nests_160": len(d), "nearest_nest": round(d[0]) if d else None, "water_60": water})
    con.close()
    return sorted(out, key=lambda r: (r["nests_100"], r["dist"]))


def uranium_mine(dry=False, blocks=MINE_BLOCKS):
    """plans/power2-uranium-mine.json: electric drills in touching rows on both sides of east-flowing
    belts on the uranium patch at URANIUM_POINT, so the sulfuric acid passes from drill to drill;
    a pipe and medium poles in the row between back-to-back drills; an acid header on the west
    edge fed by an assembler emptying acid barrels (chest in, chest for the empty barrels out)
    into a storage tank. The belts end on a collector at the east edge, its last tile is the
    handover to the processing plan (centrifuges, later). Sized for `blocks` 2x2 reactor blocks."""
    p = new_plan("power2-uranium-mine", "", dry)
    pat = next((u for u in uranium_patches() if u["box"][0] <= URANIUM_POINT[0] <= u["box"][2]
                and u["box"][1] <= URANIUM_POINT[1] <= u["box"][3]), None)
    if not pat:
        p.problems.append(f"no uranium patch at {URANIUM_POINT} in world.db")
        return p
    lay = nuclear_layout(2)
    ore = uranium_per_cell()["plain"]
    need_min = blocks * lay["cells_min"] * ore                   # ore per minute, plain processing
    u = N.load().d["uranium_ore"]
    per_drill = 30.0 / u["time"]                                  # electric drill: speed 0.5
    drills = math.ceil(need_min / per_drill)
    x1, y1, x2, y2 = pat["box"]
    cols = max(2, math.ceil(math.sqrt(drills / 2) * 1.5))         # a little wider than tall
    bands = max(1, math.ceil(drills / (2 * cols)))
    # Centre the field on the patch. Bands 10 rows apart: 3 free rows between back-to-back drills
    # (medium poles in the middle one) where a builder can stand; the acid passes along each row
    # of touching drills and from the west header into the first drill of every row.
    BAND = 10
    w, h = 3 * cols, BAND * bands + 1
    fx = int((x1 + x2) / 2 - w / 2)
    fy = int((y1 + y2) / 2 - h / 2)
    placed = 0
    bys = [fy + 6 + BAND * b for b in range(bands)]
    for b, by in enumerate(bys):
        p.phase = b
        for c in range(cols):
            x = fx + 3 * c
            for y, facing in ((by - 3, "south"), (by + 1, "north")):
                under = sum(1 for i in range(-1, 4) for j in range(-1, 4)
                            if p.world.ore.get((x + i, y + j), ("",))[0] == "uranium-ore")
                if under and p.machine("electric-mining-drill", x, y, dir=facing) is not None:
                    placed += 1
                else:    # keep the acid passing along the row
                    for i in range(3):
                        p.lay_pipe((x + i, y + 1), "sulfuric-acid")
            if c % 2 == 0:
                p.add("medium-electric-pole", x, by + 5)
                if b == 0:
                    p.add("medium-electric-pole", x, by - 5)
        p.belt([(fx, by), (fx + w, by)], last="south")
    # Collector: east edge, south to below the field.
    p.phase = bands
    col_x = fx + w
    end = (col_x, bys[-1] + 6)
    p.belt([(col_x, bys[0] + 1), end], last="south")
    # Acid header on the west edge, along every drill row.
    p.phase = bands + 1
    hx = fx - 1
    for y in range(bys[0] - 3, bys[-1] + 4):
        p.lay_pipe((hx, y), "sulfuric-acid")
    # Barrel emptier and tank west of the header.
    tank = p.machine("storage-tank", hx - 4, fy + 2, fluid="sulfuric-acid")
    asm = p.machine("assembling-machine-2", hx - 4, fy - 6, recipe="empty-sulfuric-acid-barrel")
    if tank is None or asm is None:
        p.problems.append("no room west of the field for the acid tank and the barrel emptier")
        return p
    header = {(hx - 1, y): "east" for y in range(bys[0] - 3, bys[-1] + 4)}
    for (t, into, f) in p.ports(asm, "sulfuric-acid")[:1]:
        if not p.connect((t, into), header, "sulfuric-acid", margin=8):
            return p
    for (t, into, f) in p.ports(tank)[:1]:
        if not p.connect((t, into), header, "sulfuric-acid", margin=8):
            return p
    p.add("inserter", hx - 5, fy - 5, drop="east")      # full barrels into the emptier
    p.add("steel-chest", hx - 6, fy - 5)
    p.add("inserter", hx - 5, fy - 4, drop="west")      # empty barrels out
    p.add("steel-chest", hx - 6, fy - 4)
    p.add("medium-electric-pole", hx - 6, fy - 3)
    join_poles(p, "medium-electric-pole", 9)
    hub = nearest_free_big(p, next((e["x"], e["y"]) for e in p.entities if e["item"] == "medium-electric-pole"), 8.5)
    if hub:
        p.add("big-electric-pole", *hub)
    acid = placed * per_drill * u["amount"] / 10
    p.description = (f"Uranium mine on the patch at ({pat['centre'][0]:.0f},{pat['centre'][1]:.0f}) ({pat['amount']:,} ore, "
                     f"{pat['nests_100']} spawners within 100 tiles: clear them first): {placed} drills = {placed * per_drill:.0f} ore/min "
                     f"for {blocks} 2x2 blocks ({need_min:.0f}/min plain processing), sulfuric acid {acid:.0f}/min = "
                     f"{acid / 50:.1f} barrels/min into the chest at ({hx - 6},{fy - 5}); the empty barrels collect in "
                     f"({hx - 6},{fy - 4}). Ore handover: the collector's last tile {end}. Mining the first ore sets off the "
                     f"uranium-processing technology.")
    p.hub = hub
    p.handover = end
    p.mw = 0
    return p


def line_uranium(dry=False):
    path = (DRY if dry else PLANS) / "power2-uranium-mine.json"
    if not path.exists():
        p = new_plan("power2-line-uranium", "", dry)
        p.problems.append(f"generate power2-uranium-mine first ({path} is missing)")
        return p
    hub = json.loads(path.read_text(encoding="utf-8")).get("hub")
    return line_plan("power2-line-uranium", tuple(hub), LINE_TARGETS["far-east"], dry,
                     doc="Backbone: the uranium mine to the east ore's poles.")


def print_uranium():
    print("uranium patches (world.db), fewest nests first:")
    for u in uranium_patches():
        print(f"  #{u['id']} ({u['centre'][0]:.0f},{u['centre'][1]:.0f}) {u['amount']:,} ore, {u['dist']:.0f} tiles from the base, "
              f"spawners within 100 tiles {u['nests_100']} (160: {u['nests_160']}, nearest {u['nearest_nest']}), water within 60: {u['water_60']}")
    print(f"chosen: the patch at {URANIUM_POINT} (bin/assault before the mine)")
    tech = researched(NUCLEAR_TECHS + ["production-science-pack", "rocket-fuel", "concrete", "sulfur-processing"])
    print("research chain (queue in this order):")
    for t in NUCLEAR_TECHS:
        cost = tech_cost(t)
        note = {"uranium-processing": "trigger: mine one uranium ore (power2-uranium-mine standing)",
                "kovarex-enrichment-process": "needs production-science-pack and rocket-fuel; at 300 MW+",
                "nuclear-fuel-reprocessing": "after kovarex"}.get(t, "")
        print(f"  {t:28} {'done' if tech.get(t) else ', '.join(f'{n} {p.replace('-science-pack', '')}' for p, n in cost.items()) or 'trigger'}"
              + (f"  ({note})" if note else ""))
    lay2, lay4 = nuclear_layout(2), nuclear_layout(4)
    ore = uranium_per_cell()
    u = N.load().d["uranium_ore"]
    for name, lay in (("2x2", lay2), ("2x4", lay4)):
        m = lay["cells_min"] * ore["plain"]
        print(f"{name}: {lay['out_w'] / 1e6:.0f} MW, fuel cells {lay['cells_min'] * 60:.0f}/h, ore {m:.0f}/min plain = "
              f"{math.ceil(m / (30 / u['time']))} drills, acid {m * u['amount'] / 10:.0f}/min, centrifuges "
              f"{math.ceil(m / 10 * 12 / 60)}, uranium-fuel-cell assembler 1")


# --- ties: islands of poles wired to the main network ---------------------------------------------

TIES = ROOT / "runtime" / "power-ties.json"
REMOTE_SHARE = 0.05  # "remote": farther from the grid than this share of the factory's span (extent.frac)
SMALL_SHARE = 0.01   # "small load": the island at full load draws at most this share of the grid's capacity


def tie_name(t):
    def n(v):
        v = round(v)
        return f"m{-v}" if v < 0 else str(v)
    return f"power-tie-{n(t['a'][0])}-{n(t['a'][1])}"


def wanted_ties():
    """Islands from the last bin/doctor run (runtime/power-ties.json) that get a line to the grid.
    Rule (user, 2026-12-19): solar only where it is remote AND the load is small; everything else is
    powered from the main network by poles."""
    try:
        ties = json.loads(TIES.read_text(encoding="utf-8"))["ties"]
    except (OSError, ValueError, KeyError):
        return []
    from .extent import frac
    remote = frac(REMOTE_SHARE)
    small = SMALL_SHARE * grid_capacity_w()
    return [t for t in ties if not (t["dist"] > remote and (t.get("if_all_ran_w") or 0) <= small)
            and not crosses_gate(t)]


def crosses_gate(t):
    """A tie with an end in the north-west plant's site (outposts.NW_SITE, 12 tiles around it): the
    site's two sides meet only at its black-start switch, and its pieces join on the island side
    by their own plans. Ties there wired the plant past the switch three times on 2026-12-20 (the
    gate's own poles; power2-nw-3 by (-346,-380); power2-nw-line's big pole (-356,-408), which the
    side test took for the island's): no tie is made in the site at all."""
    from . import outposts
    x1, y1, x2, y2 = outposts.NW_SITE
    inside = lambda c: x1 - 12 <= c[0] <= x2 + 12 and y1 - 12 <= c[1] <= y2 + 12
    return inside(t["a"][:2]) or inside(t["b"][:2])


def grid_capacity_w():
    """The grid's largest capacity in the last hour (world.db samples; no RCON)."""
    con = db()
    t = con.execute("select max(time) from sample").fetchone()[0] or 0
    v = con.execute("select max(value) from sample where key = 'power:capacity_kw' and time >= ?", (t - 3600,)).fetchone()[0]
    con.close()
    return (v or 0) * 1000.0


def tie(t, dry=False):
    """Poles from pole a (on the island) to pole b (on the main network). A short gap gets small
    poles, a long one big poles whose first and last stand within the small pole's wire reach."""
    from .oil import PROTOS
    name = tie_name(t)
    p = new_plan(name, f"Wire the pole island at x={t['box'][0]}..{t['box'][2]} y={t['box'][1]}..{t['box'][3]} "
                       f"({t['users']} machines) to the main network: {t['dist']} tiles from "
                       f"({t['a'][0]},{t['a'][1]}) to ({t['b'][0]},{t['b'][1]}).", dry)
    a, b = (t["a"][0], t["a"][1]), (t["b"][0], t["b"][1])

    def wire(n):
        proto = PROTOS.entity(n)
        return (proto["wire"] if proto else 7.5)
    ra, rb = wire(t["a"][2]), wire(t["b"][2])
    p.phase = 0
    d = math.dist(a, b)
    if d <= 2 * 7.5 * 3:
        # small poles every <= 7 tiles on the straight line
        steps = max(2, math.ceil(d / 6.5))
        last = a
        for k in range(1, steps):
            ix, iy = a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps
            spot = None
            for r in range(0, 3):
                for dx in range(-r, r + 1):
                    for dy in range(-r, r + 1):
                        x, y = math.floor(ix) + dx, math.floor(iy) + dy
                        c = (x + 0.5, y + 0.5)
                        if spot is None and p._can(x, y) and math.dist(c, last) <= min(7.5, ra if last == a else 7.5) - 0.1:
                            spot = (x, y)
            if spot is None:
                p.problems.append(f"no free tile for a pole near ({ix:.0f},{iy:.0f})")
                return p
            # wired by hand to the pole before it and, the last one, to the grid's pole: beside a
            # fallen pole's ghost the game wires a new pole to the ghost alone (crew.lua wire_pole)
            wires = [list(last)] + ([list(b)] if k == steps - 1 else [])
            p.add("small-electric-pole", *spot, wires=wires)
            last = (spot[0] + 0.5, spot[1] + 0.5)
        if math.dist(last, b) > min(7.5, rb) - 0.1:
            p.problems.append(f"last pole {last} is out of reach of {b}")
        return p
    lim_a, lim_b = min(30, ra) - 0.5, min(30, rb) - 0.5

    def near(c, lim, toward):
        spots = [(x, y) for x in range(int(c[0]) - 9, int(c[0]) + 9) for y in range(int(c[1]) - 9, int(c[1]) + 9)
                 if math.dist((x + 1, y + 1), c) <= lim and free2(p, x, y)]
        return min(spots, key=lambda s: math.dist((s[0] + 1, s[1] + 1), toward)) if spots else None
    s0 = near(a, lim_a, b)
    end = near(b, lim_b, a)
    if not s0 or not end:
        p.problems.append("no room for a big pole beside " + ("the island's pole" if not s0 else "the grid's pole"))
        return p
    p.add("big-electric-pole", *s0)
    big_line(p, [s0, end], first=(s0[0] + 1, s0[1] + 1))
    last = [e for e in p.entities if e["item"] == "big-electric-pole"][-1]
    if math.dist((last["x"], last["y"]), b) > lim_b:
        p.problems.append(f"the last big pole ({last['x']},{last['y']}) is out of reach of {b}")
    return p


def ties_main(dry=False, quiet=False):
    """Generate and save one plan per wanted tie; prints the plan-graph lines that are missing."""
    out = []
    for t in wanted_ties():
        p = tie(t, dry)
        if p.problems:
            print(f"{p.name}: " + "; ".join(p.problems))
            continue
        save(p, dry)
        out.append(p.name)
        if not quiet:
            print(f"{p.name}: {len(p.entities)} poles, {t['users']} machines, {t['dist']} tiles")
    return out


TIES_EVERY = 600     # seconds between two island scans (the scan is the doctor's bounded strips, ~15 s)


def blackstart_running():
    """Is the sentinel's black start holding a power switch open (runtime/blackstart.json)?"""
    try:
        return json.loads((RUNTIME / "blackstart.json").read_text(encoding="utf-8")).get("phase", "closed") != "closed"
    except (OSError, ValueError, AttributeError):
        return False


def ties_tick(state=None, log=print):
    """Every TIES_EVERY s (director, in its own thread): scan the power networks (doctor.fetch,
    bounded strips), write runtime/power-ties.json, generate a power-tie plan for every island
    with machines on it that the rule does not leave on solar, and return the tie plans that
    do not stand yet: the director asks the scheduler for each (autopilot.force, urgent).
    Returns {"islands": n, "wanted": [plan names], "skipped": [why], "pending": [plan names]}."""
    import time
    from . import doctor
    state = state if state is not None else {}
    now = time.time()
    if now < state.get("ties_next", 0):
        return None
    if blackstart_running():
        # The NW plant is an island on purpose (its power switch is open, agent/sentinel.py): a tie
        # now would wire it past the switch for good.
        state["ties_next"] = now + 60
        return None
    state["ties_next"] = now + TIES_EVERY
    summary, ents, _ = doctor.fetch()
    if not ents:
        return None
    info, _ = doctor.networks(ents, as_protos(summary), summary.get("networks"))
    ties = doctor.island_ties(info)
    from .paths import write_atomic
    write_atomic(TIES, json.dumps({"ties": ties}, indent=1))
    keys = {(e["n"], float(e["x"]), float(e["y"])) for e in ents}
    wanted, skipped, pending, taken = [], [], [], []
    for t in sorted(wanted_ties(), key=lambda t: (-t["users"], t["dist"])):
        # An island nearer to another island's tie than to the grid waits for that tie: the
        # grid comes to it (three ties of 5-7 big poles each to one pole, -288..-248 y 148).
        near = [o for o in taken if math.dist(t["a"][:2], o["a"][:2]) < t["dist"]]
        if near:
            skipped.append(f"{tie_name(t)}: waits for {tie_name(near[0])} ({math.dist(t['a'][:2], near[0]['a'][:2]):.0f} tiles away)")
            continue
        taken.append(t)
        p = tie(t)
        if p.problems:
            skipped.append(f"{p.name}: " + "; ".join(p.problems))
            continue
        old = PLANS / f"{p.name}.json"
        if not old.exists() or json.loads(old.read_text(encoding="utf-8"))["entities"] != p.entities:
            save(p, False)
        wanted.append(p.name)
        # The island is still one (it is on the list): a tie whose poles all stand is not wired
        # through (a pole wired to a fallen pole's ghost alone): it is asked for until the scan
        # finds one network.
        if any((e["item"], float(e["x"]), float(e["y"])) not in keys for e in p.entities) or any(e.get("wires") for e in p.entities):
            pending.append(p.name)
    out = {"islands": len(ties), "wanted": wanted, "skipped": skipped, "pending": pending}
    state["ties"] = out
    return out


def as_protos(summary):
    from .doctor import as_dict
    return as_dict(summary.get("protos"))


COAL_EXPORT_START = (-364, -383)        # tile after the NW trunk's end (belt at -363.5,-381.5 heading north)
COAL_EXPORT_GOAL = (29, -56)            # tile north of power-4's column head (29.5,-54.5); the last piece faces south
# Waypoints along power2-nw-line's corridor (its poles run (-377,-371) -> (-96,-180) -> (-31,-139)),
# a few tiles off the poles so the belt never needs their ground; inside the turret ring at the end.
COAL_EXPORT_VIA = [(-340, -383), (-250, -300), (-160, -230), (-96, -186), (-31, -146), (20, -120), COAL_EXPORT_GOAL]


def _toward(a, b):
    """The axis direction that covers most of the way from a to b."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    return ("east" if dx > 0 else "west") if abs(dx) >= abs(dy) else ("south" if dy > 0 else "north")


def _snap(t, free, r=12):
    """The free tile nearest to waypoint t (a waypoint is only a hint)."""
    for d in range(r + 1):
        for c in sorted(((t[0] + i, t[1] + j) for i in range(-d, d + 1) for j in range(-d, d + 1)
                         if max(abs(i), abs(j)) == d), key=lambda c: math.dist(c, t)):
            if free(c):
                return c
    return t


def coal_export(quiet=False, dry=False):
    """plans/coal-nw-export.json: the north-west coal the NW boilers do not burn, by belt to the
    home fuel belt (2026-12-20 coal study). The NW trunk (coal-nw-1/-2, ~960/min on one yellow
    belt) passes 33 boilers in series and dead-ends at (-363.5,-381.5): 22 of 32 drills stood
    blocked. Continuing that end keeps the boilers first (upstream); the rest lands on the top of
    power-4's dead coal column (29.5,-54.5) and so in coal-1's fuel belt: the home rows and,
    through the takers at (56.5,-28.5), x-east-plant and x-coal-01."""
    from .layout import Plan, STEP
    p = Plan("coal-nw-export", "")
    wild = set(p.world.wild)
    a, legs = COAL_EXPORT_START, []
    free = lambda t: p._can(*t) and t not in p.tiles and t not in wild
    via = [b if b == COAL_EXPORT_GOAL else _snap(b, free) for b in COAL_EXPORT_VIA]
    for i, b in enumerate(via):
        nxt = via[i + 1] if i + 1 < len(via) else None
        last = _toward(b, nxt) if nxt else "south"
        n0, k = len(p.entities), len(p.problems)
        p.route(a, b, last=last, avoid=wild - {a, b})
        if len(p.problems) > k:                         # through the trees after all (builders cut them)
            del p.problems[k:]
            p.route(a, b, last=last)
        legs.append({"from": list(a), "to": list(b), "pieces": len(p.entities) - n0})
        if nxt:
            a = (b[0] + STEP[last][0], b[1] + STEP[last][1])
    bill = p.bill()
    belts = sum(n for i, n in bill.items() if "belt" in i)
    iron = 1.5 * bill.get("transport-belt", 0) + 5 * bill.get("underground-belt", 0)   # 2 belts = 1 gear + 1 plate; 2 UG = 10 plates + 5 belts
    p.description = (f"North-west coal home: the NW trunk's end at (-363.5,-381.5) continued {belts} pieces to the top "
                     f"of power-4's coal column (29.5,-54.5) and so into coal-1's fuel belt. The 33 NW boilers stay "
                     f"upstream and take first; the rest (900 - 15 x NW MW coal/min, ~510/min at 26 MW) feeds the home "
                     f"furnace rows and, through the takers at (56.5,-28.5), x-east-plant and x-coal-01. agent/power2.py")
    meta = {"x": {"kind": "fuel", "source": "coal-nw-1", "into": "coal-1", "legs": legs, "iron": round(iron),
                  "coal_per_min": 510, "fuel_source": "belt", "needs": ["coal-nw-1", "coal-nw-2", "power2-nw-3"]}}
    # the tap splitters other plans take coal from (agent/pyfeed.py SPLICES: the oil blocks' coal,
    # military-coal): put back into the fresh trunk, as cellfeed.generate does for its plans
    from .expand import splice
    from .pyfeed import taps_into
    for tl, d, prio in taps_into(p.name):
        p.entities, msgs = splice(p.entities, tl, d, prio, tiles=p.tiles)
        p.problems += [f"the tap at {tl} for agent/pyfeed.py no longer fits: {m}" for m in msgs]
    if not quiet:
        print(p.draw() if len(p.entities) < 400 else f"({len(p.entities)} entities)")
    print(f"{p.name}: {len(p.entities)} entities, bill {bill}, ~{iron:.0f} iron; legs {legs}")
    if p.problems:
        print("problems:\n  " + "\n  ".join(p.problems[:20]))
    if not p.problems:
        save(p, dry, **meta)
    return p



def main():
    args = sys.argv[1:]
    quiet, dry = "-q" in args, "--dry" in args
    args = [a for a in args if a not in ("-q", "--dry", "--json", "--save")]
    as_json = "--json" in sys.argv
    if not args:
        return print_roadmap()
    cmd = args[0]
    if cmd == "coal-export":
        p = coal_export(quiet=quiet, dry=dry)
        sys.exit(1 if p.problems else 0)
    if cmd == "options":
        return print_options()
    if cmd == "nuclear":
        return print_nuclear()
    if cmd == "forecast":
        return print_forecast()
    if cmd == "protos":
        N.load(fresh=True)
        print(CACHE)
        return
    if cmd == "watch":
        r = watch()
        if as_json:
            print(json.dumps({k: v for k, v in r.items() if k != "boiler_list"}, indent=1, default=str))
        else:
            print(r["line"])
        return
    if cmd == "ties":
        return ties_main(dry, quiet)
    if cmd == "tick":   # what the director runs every TIES_EVERY s: scan, ties, the plans still to build
        print(json.dumps(ties_tick(), indent=1))
        return
    if cmd == "feeds":
        return print_feeds()
    if cmd == "feed":      # bin/power2 feed power2-steam-north-1 [--dry]: the coal belts for a site
        sys.exit(1 if feed_main(args[1:] or sorted(q.stem for q in PLANS.glob("power2-steam-*.json")), dry, quiet) else 0)
    if cmd == "steam":
        if len(args) < 2:
            return print_steam()
        _, bad = steam_wave(int(args[1]), save_="--save" in sys.argv, quiet=quiet, only=args[2:] or None)
        sys.exit(1 if bad else 0)
    if cmd == "backbone":
        bad = 0
        for fn in (backbone_east, backbone_v2):
            p = fn(dry=not ("--save" in sys.argv))
            if p.problems:
                print(f"{p.name}: " + "; ".join(p.problems[:6]))
                bad += 1
                continue
            path = save(p, not ("--save" in sys.argv))
            print(f"{p.name}: {len(p.entities)} big poles, {p.bill()} -> {path}")
        sys.exit(1 if bad else 0)
    if cmd == "uranium":
        return print_uranium()
    if cmd == "check":
        names = args[1:] or sorted(q.stem for q in (DRY if dry else PLANS).glob("power2-*.json"))
        sys.exit(1 if check(names, dry=dry) else 0)
    names = [n for n, _, _, _ in stages()]
    if cmd == "all":
        for n in names:
            try:
                generate(n, dry, True)
            except SystemExit as e:
                print(e)
        return
    if cmd not in names:
        raise SystemExit(f"unknown stage {cmd}; stages: {', '.join(names)}")
    generate(cmd, dry, quiet)
