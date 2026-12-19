"""Electric power for the whole run: load forecast, the power plant stages, and a watchdog.

  bin/power                    list the power stages
  bin/power forecast           electric load of every plan in plans/ (whatever exists) against the
                               capacity, plan by plan in build order, and which power stage each needs
  bin/power status [--json]    now: production, capacity, demand, boiler fuel, coal; the next stage.
                               Reads runtime/world.db and makes one small bounded RCON call (the plant).
                               Cheap enough to run every 30 s (the director does, see watch()).
  bin/power protos             re-read the prototype numbers from the game (read-only)
  bin/power STAGE [-q]         generate plans/STAGE.json, print a picture, the bill and the check
  bin/power all                generate every power stage in order

All numbers come from the game's prototypes (cached in runtime/power-protos.json): energy use
and drain of every machine, steam engine output, boiler heat, the water an offshore pump
gives and a boiler takes, coal's fuel value, pollution per minute.

The plant (docs/power.md): plant A is the row on the lake shore (boilers on y = 36..37, coal
belt on y = 39, engines north of them), fed with water from the west by the two offshore
pumps at (-3, 41) and (0, 43). It grows east to x = 48. Plant B stands along the coal trunk
(x = 53, flowing south from the coal patch to plant A): boilers take coal straight off the
trunk, engines lie east-west, water comes from its own offshore pump on the pond at (21..30,
50..56).
"""
import json
import sys
import time
from collections import Counter, defaultdict

from .paths import ROOT, RUNTIME

PLANS = ROOT / "plans"
QUEUE = ROOT / "config" / "build-queue.json"   # read only: the director owns it
CACHE = RUNTIME / "power-protos.json"

# How much of its maximum a machine draws on average when the factory runs flat out.
# Inserters swing a fraction of the time; turrets draw their drain until a fight.
DESIGN = {"inserter": 0.3, "electric-turret": 0.0}
# Build the next stage when the peak of the last ten minutes passes this share of capacity,
# or when what is standing plus what is queued would pass it at design load.
WARN, URGENT = 0.75, 0.92

# Blocks that have no plan yet (bin/techplan rates 30: assembling-machine-2, no modules; kW).
# A row is dropped from the forecast as soon as a plan whose name contains one of its keys exists.
ESTIMATES = [
    (("blue", "chemical-science"), "blue science 30/min (machines)", 4580),
    (("purple", "production-science"), "purple science 15/min (machines)", 3290),
    (("yellow", "utility-science"), "yellow science 15/min (machines)", 4970),
    (("lab",), "labs: 30 in all", 840),
    (("rocket-part", "rocket-parts", "rocket-fuel", "lds", "processing-unit"),
     "rocket parts 100 in 60 min (31 AM2, 5 chem, 2.4 refineries)", 6900),
    (("silo",), "rocket silo (while it builds parts)", 3990),
]
DRILLS_FOR_ROCKET = 118   # docs/plan.md stage 5: electric drills for all five packs at the target rates


# --- prototypes ---------------------------------------------------------------------------

PROTO_LUA = r'''
local names = helpers.json_to_table([==[%s]==])
local out = {entities = {}}
for _, n in ipairs(names) do
  local item = prototypes.item[n]
  local p = (item and item.place_result) or prototypes.entity[n]
  if p then
    local r = {type = p.type, electric = p.electric_energy_source_prototype ~= nil}
    pcall(function() r.max_w = p.get_max_energy_usage() * 60 end)
    pcall(function() r.drain_w = p.electric_energy_source_prototype.drain * 60 end)
    pcall(function() if p.type == "generator" then r.gen_w = p.get_max_power_output() * 60 end end)
    pcall(function() if p.type == "solar-panel" then r.gen_w = p.get_max_energy_production() * 60 end end)
    pcall(function() if p.type == "accumulator" then r.buffer_j = p.electric_energy_source_prototype.buffer_capacity end end)
    pcall(function() r.pump = p.get_pumping_speed() * 60 end)
    pcall(function() r.target_temp = p.target_temperature end)
    pcall(function() r.mining_speed = p.mining_speed end)
    pcall(function()
      local src = p.electric_energy_source_prototype or p.burner_prototype
      r.pollution = src.emissions_per_joule.pollution * (r.max_w or 0) * 60
    end)
    out.entities[n] = r
  end
end
out.coal_j = prototypes.item["coal"].fuel_value
out.solid_fuel_j = prototypes.item["solid-fuel"].fuel_value
out.steam_hc = prototypes.fluid["steam"].heat_capacity
out.water_t = prototypes.fluid["water"].default_temperature
rcon.print(helpers.table_to_json(out))
'''

# A boiler's coal inserter burns coal itself: with electric ones a plant whose boilers ran dry
# could not start again (the inserters waited for the power the boilers make; the NW plant,
# 2026-12-20). A burner inserter feeds itself from the coal it moves (0.45 coal/s a boiler).
BOILER_FEED = "burner-inserter"

BASIC = ["boiler", "steam-engine", "offshore-pump", "solar-panel", "accumulator", "inserter",
         "long-handed-inserter", "fast-inserter", "assembling-machine-1", "assembling-machine-2",
         "electric-mining-drill", "lab", "electric-furnace", "stone-furnace", "steel-furnace",
         "oil-refinery", "chemical-plant", "pumpjack", "radar", "laser-turret", "rocket-silo", "pump"]


class Protos:
    def __init__(self):
        self.data = json.loads(CACHE.read_text()) if CACHE.exists() else {"entities": {}}

    def need(self, names):
        missing = sorted({n for n in names if n not in self.data["entities"]} | (set() if "coal_j" in self.data else set(BASIC)))
        if not missing:
            return
        from . import rcon
        got = json.loads(rcon.lua(PROTO_LUA % json.dumps(missing), timeout=30).strip())
        self.data["entities"].update(got.pop("entities") or {})
        self.data.update(got)
        for n in missing:
            self.data["entities"].setdefault(n, None)  # not an entity (an item, a tree): remember that
        CACHE.write_text(json.dumps(self.data, indent=0, sort_keys=True))

    def get(self, name):
        return self.data["entities"].get(name)

    # Derived numbers of the steam plant.
    @property
    def boiler_w(self):
        return self.get("boiler")["max_w"]

    @property
    def engine_w(self):
        return self.get("steam-engine")["gen_w"]

    @property
    def water_per_boiler(self):
        """Water a boiler turns into steam per second at full fire."""
        b = self.get("boiler")
        return b["max_w"] / ((b["target_temp"] - self.data["water_t"]) * self.data["steam_hc"])

    @property
    def boilers_per_pump(self):
        return self.get("offshore-pump")["pump"] / self.water_per_boiler

    @property
    def coal_per_boiler(self):
        """Coal a boiler burns per second at full fire."""
        return self.boiler_w / self.data["coal_j"]


PROTOS = Protos()


def load_of(name, design=True):
    """Electric watts one entity draws at full load (design: the share it really averages)."""
    p = PROTOS.get(name)
    if not p or not p.get("electric") or p["type"] in ("electric-pole", "generator", "solar-panel", "accumulator"):
        return 0.0
    share = DESIGN.get(p["type"], 1.0) if design else 1.0
    return share * (p.get("max_w") or 0) + (p.get("drain_w") or 0)


def supply(counts):
    """Electric capacity of a collection of entities {name: n}: the smallest of engines, boilers
    and the water their pumps give (one plant is assumed: every pump feeds every boiler)."""
    engines = counts.get("steam-engine", 0) * PROTOS.engine_w
    boilers = counts.get("boiler", 0) * PROTOS.boiler_w
    pumps = counts.get("offshore-pump", 0) * PROTOS.boilers_per_pump * PROTOS.boiler_w
    steam = min(engines, boilers, pumps) if counts.get("boiler") else 0.0
    solar = counts.get("solar-panel", 0) * (PROTOS.get("solar-panel") or {}).get("gen_w", 0) * 0.7  # day/night average
    return steam + solar


def pollution(counts):
    return sum(n * ((PROTOS.get(k) or {}).get("pollution") or 0) for k, n in counts.items())


# --- what stands and what is planned ------------------------------------------------------

def key(name, x, y):
    return name, round(x * 2), round(y * 2)


def standing():
    """Every entity of ours on the local map: Counter of names and the set of keys."""
    from . import world
    db = world.connect()
    rows = db.execute("select name, x, y from entity where force = 'player'").fetchall()
    db.close()
    return Counter(r[0] for r in rows), {key(*r) for r in rows}


def plan_files():
    """{plan name: data} of every plan file, and the plans that later versions replace."""
    plans = {}
    for path in sorted(PLANS.glob("*.json")):
        try:
            plans[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue  # someone is writing it right now
    return plans


ORDER = ["iron", "coal", "power", "copper", "red", "factory", "defense", "oil-water", "oil-east", "oil-refinery",
         "oil-chemistry", "mining", "steel", "blue", "oil-advanced", "purple", "production", "yellow", "utility",
         "lab", "rocket", "silo"]


def build_order(plans):
    """Plans in the order they will probably be built: the build queue first, then by the
    tech order of their name, power stages by number."""
    queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []

    def rank(name):
        if name in queue:
            return (0, queue.index(name), name)
        hits = [i for i, word in enumerate(ORDER) if name.startswith(word)]
        return (1, hits[-1] if hits else len(ORDER), name)
    return sorted(plans, key=rank), queue


def is_power(name):
    return name.startswith(("power-", "power2-", "coal-nw-"))


def forecast():
    """Rows of demand: what stands, then each non-power plan's new entities in build order, then
    estimates for blocks without a plan; and the power stages with the capacity they add.
    A row: (label, status, +design W, +full W, +capacity W, +pollution/min, new entities)."""
    names, keys = standing()
    plans = plan_files()
    PROTOS.need(list(names) + [e["item"] for d in plans.values() for e in d["entities"]])
    order, queue = build_order(plans)
    counted = set(keys)
    supply_counts = Counter({k: n for k, n in names.items() if k in SUPPLY})
    demand = [("standing now", "", sum(n * load_of(k) for k, n in names.items()),
               sum(n * load_of(k, False) for k, n in names.items()), supply(names), pollution(names), dict(names))]
    stages = []
    for name in [n for n in order if not is_power(n)] + sorted((n for n in order if is_power(n)), key=stage_number):
        new, total, done = Counter(), 0, 0
        for e in plans[name]["entities"]:
            total += 1
            k = key(e["item"], e["x"], e["y"])
            done += k in keys
            if k not in counted:
                counted.add(k)
                new[e["item"]] += 1
        status = ("queued, " if name in queue else "") + ("built" if done == total else f"{done / max(1, total):.0%} built")
        if is_power(name):
            before = supply(supply_counts)
            supply_counts.update({k: n for k, n in new.items() if k in SUPPLY})
            stages.append((name, status, sum(n * load_of(k) for k, n in new.items()),
                           sum(n * load_of(k, False) for k, n in new.items()), supply(supply_counts) - before,
                           pollution(new), dict(new)))
        elif new:
            demand.append((name, status, sum(n * load_of(k) for k, n in new.items()),
                           sum(n * load_of(k, False) for k, n in new.items()), 0.0, pollution(new), dict(new)))
    for words, label, kw in ESTIMATES:
        if not any(w in n for n in plans for w in words):
            demand.append((label, "estimate, no plan yet", kw * 1e3, kw * 1e3, 0.0, 0.0, {}))
    drills = sum(1 for k in counted if k[0] == "electric-mining-drill")
    if drills < DRILLS_FOR_ROCKET:
        w = (DRILLS_FOR_ROCKET - drills) * load_of("electric-mining-drill")
        demand.append((f"mining: {DRILLS_FOR_ROCKET - drills} more drills ({drills} stand or are planned)",
                       "estimate, no plan yet", w, w, 0.0, (DRILLS_FOR_ROCKET - drills) * PROTOS.get("electric-mining-drill")["pollution"], {}))
    return demand, stages


SUPPLY = ("boiler", "steam-engine", "offshore-pump", "solar-panel")


def coal_summary(demand, stages):
    """Coal once every plan stands: drills on coal (not the oil plans' plastic drills) against
    burner furnaces and boilers at full fire."""
    from . import world
    db = world.connect()
    now = coal_budget(db)
    db.close()
    ore = world.World().ore
    plans = plan_files()
    names, keys = standing()
    drills = len({key("electric-mining-drill", e["x"], e["y"]) for n, d in plans.items() if not n.startswith("oil-")
                  for e in d["entities"] if e["item"] == "electric-mining-drill"
                  and ore.get((int(e["x"] - 0.5), int(e["y"] - 0.5)), ("",))[0] == "coal"} - keys)
    furn = Counter()
    for row in demand[1:] + stages:
        for k, n in row[6].items():
            if (PROTOS.get(k) or {}).get("type") == "furnace" and not PROTOS.get(k).get("electric"):
                furn[k] += n
    per_furnace = {k: PROTOS.get(k)["max_w"] / PROTOS.data["coal_j"] * 60 for k in furn}
    total_drills = now["coal_drills"] + drills
    furnace_min = now["coal_furnace_min"] + sum(n * per_furnace[k] for k, n in furn.items())
    boilers = sum(r[6].get("boiler", 0) for r in stages) + names.get("boiler", 0)
    fed = (total_drills * 30 - furnace_min) / (PROTOS.coal_per_boiler * 60)
    print(f"\ncoal now: {now['coal_drills']} drills = {now['coal_drill_min']:.0f}/min, furnaces {now['coal_furnace_min']:.0f}/min "
          f"-> {now['boilers_fed']:.1f} boilers at full fire")
    print(f"coal when every plan stands: {total_drills} drills = {total_drills * 30}/min, furnaces "
          f"{furnace_min:.0f}/min ({sum(furn.values())} more burner furnaces) -> {fed:.1f} boilers at full fire "
          f"for the {boilers} boilers of the plans")


def print_forecast():
    demand, stages = forecast()
    base_cap = demand[0][4]
    print(f"{'demand (build order)':40} {'status':18} {'+design':>8} {'+full':>8} {'total':>8} {'boilers':>7} "
          f"{'+pollution':>10}  power stage needed")
    total = 0.0
    for label, status, d, f, _, pol, _ in demand:
        total += d
        need, acc = "", base_cap
        if total > base_cap * WARN:
            need = "more than every planned stage"
            for st in stages:
                acc += st[4]
                if total <= acc * WARN:
                    need = st[0]
                    break
        print(f"{label[:40]:40} {status[:18]:18} {d / 1e6:7.2f}M {f / 1e6:7.2f}M {total / 1e6:7.2f}M "
              f"{total / WARN / PROTOS.boiler_w:7.1f} {pol:8.0f}/m  {need}")
    print(f"\n{'power stage':40} {'status':18} {'+capacity':>9} {'capacity':>9} {'+boilers':>8} {'coal/min':>9} {'+pollution':>10}")
    cap = base_cap
    print(f"{'standing now':40} {'':18} {'':9} {cap / 1e6:8.1f}M {'':8} {cap / PROTOS.boiler_w * PROTOS.coal_per_boiler * 60:9.0f}")
    for label, status, _, _, c, pol, new in stages:
        cap += c
        print(f"{label:40} {status[:18]:18} {c / 1e6:8.1f}M {cap / 1e6:8.1f}M {new.get('boiler', 0):8} "
              f"{cap / PROTOS.boiler_w * PROTOS.coal_per_boiler * 60:9.0f} {pol:8.0f}/m"
              + (f"  (+{new['electric-mining-drill']} coal drills, {new['electric-mining-drill'] * 30}/min)" if new.get("electric-mining-drill") else ""))
    coal_summary(demand, stages)
    print(f"\nDesign load counts inserters at {DESIGN['inserter']:.0%} of their maximum and turrets at their drain; "
          f"'full' is everything at once. 'boilers' = boilers to keep the load under {WARN:.0%} of capacity.\n"
          f"A stage is needed when the total passes {WARN:.0%} of the capacity "
          f"(steam: min(engines, boilers, pumps x {PROTOS.boilers_per_pump:.0f} boilers)). coal/min = boilers at full fire.")
    print(f"Each boiler: {PROTOS.boiler_w / 1e6:.1f} MW = {PROTOS.coal_per_boiler * 60:.0f} coal/min, "
          f"{PROTOS.water_per_boiler:.0f} water/s, 2 engines of {PROTOS.engine_w / 1e3:.0f} kW. "
          f"An offshore pump: {PROTOS.get('offshore-pump')['pump']:.0f} water/s = {PROTOS.boilers_per_pump:.0f} boilers.")
    lasers = PROTOS.get("laser-turret")
    if lasers:
        print(f"Not in the totals: a laser turret draws {lasers['max_w'] / 1e6:.1f} MW while it fires (a group of 4: "
              f"{4 * lasers['max_w'] / 1e6:.1f} MW while the fight lasts).")


# --- the watchdog -------------------------------------------------------------------------

STATUS_LUA = r'''
local s = game.surfaces[1]
local boxes = helpers.json_to_table([==[%s]==])
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local out = {boilers = {}, engines = {}, made_w = 0, pumps = 0}
local seen = {}
for _, b in ipairs(boxes) do
  local area = {{b[1], b[2]}, {b[3], b[4]}}
  for _, e in pairs(s.find_entities_filtered{area = area, type = {"boiler", "generator", "offshore-pump"}, force = "player"}) do
    if seen[e.unit_number] then
    elseif e.type == "boiler" then
      local inv = e.get_fuel_inventory()
      table.insert(out.boilers, {x = e.position.x, y = e.position.y, st = names[e.status] or "-",
        fuel = inv and inv.get_item_count() or 0,
        burning = e.burner and e.burner.remaining_burning_fuel or 0})
    elseif e.type == "generator" then
      out.made_w = out.made_w + e.energy_generated_last_tick * 60
      table.insert(out.engines, names[e.status] or "-")
    else
      out.pumps = out.pumps + 1
    end
    seen[e.unit_number] = true
  end
end
out.tick = game.tick
rcon.print(helpers.table_to_json(out))
'''


def plant_boxes(db):
    """Areas around the boilers, engines and pumps on the map (one per cluster, each small)."""
    pts = db.execute("select x, y from entity where force = 'player' and name in ('boiler', 'steam-engine', 'offshore-pump')").fetchall()
    boxes = []
    for x, y in sorted(pts):
        for b in boxes:
            if b[0] - 12 <= x <= b[2] + 12 and b[1] - 12 <= y <= b[3] + 12:
                b[0], b[1], b[2], b[3] = min(b[0], x), min(b[1], y), max(b[2], x), max(b[3], y)
                break
        else:
            boxes.append([x, y, x, y])
    merged = True
    while merged:  # clusters that grew into each other become one
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] - 12 <= b[2] and b[0] - 12 <= a[2] and a[1] - 12 <= b[3] and b[1] - 12 <= a[3]:
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    out = []
    for b in boxes:
        x1, y1, x2, y2 = b[0] - 4, b[1] - 4, b[2] + 4, b[3] + 4
        if x2 - x1 > 300 or y2 - y1 > 300:  # a plant never gets this big; refuse rather than search widely
            raise RuntimeError(f"plant area {x1},{y1}..{x2},{y2} is too large to search")
        out.append([x1, y1, x2, y2])
    return out


def samples(db, key_, seconds):
    t = db.execute("select max(time) from sample").fetchone()[0] or 0
    return [v for (v,) in db.execute("select value from sample where key = ? and time >= ? order by time", (key_, t - seconds))]


def stage_status(names_keys=None):
    """[(power plan, share built)] in stage order."""
    _, keys = names_keys or standing()
    out = []
    for name, data in sorted(plan_files().items(), key=lambda kv: stage_number(kv[0])):
        if not is_power(name):
            continue
        ents = data["entities"]
        done = sum(1 for e in ents if key(e["item"], e["x"], e["y"]) in keys)
        out.append((name, done / max(1, len(ents))))
    return out


def stage_number(name):
    try:
        return int(name.split("-")[1])
    except (IndexError, ValueError):
        return 99


def coal_budget(db):
    """Coal for the boilers: drills standing on coal (except those of the oil plans, which feed
    the plastic plants), minus what the burner furnaces take at full fire; the boilers it keeps."""
    PROTOS.need(["electric-mining-drill"])
    drills = db.execute("""select d.x, d.y from entity d join resource r on r.x = cast(d.x - 0.5 as int) and r.y = cast(d.y - 0.5 as int)
                           where d.name = 'electric-mining-drill' and d.force = 'player' and r.name = 'coal'""").fetchall()
    oil = {key("electric-mining-drill", e["x"], e["y"]) for n, d in plan_files().items() if n.startswith("oil-")
           for e in d["entities"] if e["item"] == "electric-mining-drill"}
    n = sum(1 for x, y in drills if key("electric-mining-drill", x, y) not in oil)
    per_drill = 60 * (PROTOS.get("electric-mining-drill").get("mining_speed") or 0.5)  # coal takes 1 s to mine
    furnaces = db.execute("""select name, count(*) from entity where force = 'player' and type = 'furnace' group by name""").fetchall()
    furnace_min = sum(c * (PROTOS.get(f) or {}).get("max_w", 0) / PROTOS.data["coal_j"] * 60
                      for f, c in furnaces if not (PROTOS.get(f) or {}).get("electric"))
    left = n * per_drill - furnace_min
    return {"coal_drills": n, "coal_drill_min": n * per_drill, "coal_furnace_min": furnace_min,
            "boilers_fed": max(0.0, left / (PROTOS.coal_per_boiler * 60))}


def watch(live=True):
    """One look at the power: a dict with the numbers, a one-line summary, and `queue`: the
    power stage the director should queue now (None if nothing is due)."""
    from . import world
    db = world.connect()
    PROTOS.need([])
    names, keys = standing()
    PROTOS.need(list(names))
    used = samples(db, "power:used_kw", 600)
    low = db.execute("select count(*) from machine where status = 'low_power'").fetchone()[0]
    coal_made = samples(db, "made:coal", 300)
    coal_used = samples(db, "used:coal", 300)
    boxes = plant_boxes(db)
    coal = coal_budget(db)
    db.close()
    r = {"time": int(time.time()), **coal}
    plant = {"boilers": [], "engines": [], "made_w": None, "pumps": names.get("offshore-pump", 0)}
    if live and boxes:
        from . import rcon
        plant = json.loads(rcon.lua(STATUS_LUA % json.dumps(boxes), timeout=10).strip())
        plant["boilers"] = plant.get("boilers") or []
        plant["engines"] = plant.get("engines") or []
        if isinstance(plant["boilers"], dict):
            plant["boilers"] = []
    n_boilers = len(plant["boilers"]) or names.get("boiler", 0)
    n_engines = len(plant["engines"]) or names.get("steam-engine", 0)
    fed = [b for b in plant["boilers"] if b["fuel"] > 0 or b["burning"] > 0]
    cap = supply({"boiler": len(fed) if plant["boilers"] else n_boilers, "steam-engine": n_engines,
                  "offshore-pump": plant.get("pumps") or names.get("offshore-pump", 0)})
    full_cap = supply({"boiler": n_boilers, "steam-engine": n_engines, "offshore-pump": names.get("offshore-pump", 0)})
    # What the engines make right now is read from the engines themselves. The history sample
    # (world.py) reads one pole's network, and a pole that is not wired to the plant yet reads 0.
    now_w = plant.get("made_w") if plant.get("made_w") is not None else (used[-1] * 1000 if used else 0)
    peak_w = max([u * 1000 for u in used] + [now_w])
    # Committed: what stands at design load, plus the queued plans' new entities.
    stand_d = sum(n * load_of(k) for k, n in names.items())
    plans = plan_files()
    queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
    queued_d, seen = 0.0, set(keys)
    PROTOS.need([e["item"] for q in queue if q in plans for e in plans[q]["entities"]])
    for q in queue:
        for e in plans.get(q, {}).get("entities", []):
            k = key(e["item"], e["x"], e["y"])
            if k not in seen:
                seen.add(k)
                queued_d += load_of(e["item"])
    committed = stand_d + queued_d
    starving = [b for b in plant["boilers"] if b["fuel"] == 0 and b["burning"] <= 0]
    thin = [b for b in plant["boilers"] if b["fuel"] <= 1 and b not in starving]
    stages = stage_status((names, keys))
    # The next stage makes power: a pole line or a tie (power-tie-*, power2-line-*) adds no capacity.
    makes = {n for n, d in plans.items() if any(e["item"] in SUPPLY for e in d.get("entities", []))}
    nxt = next((s for s, share in stages if share < 0.98 and s in makes), None)
    r.update(now_w=now_w, peak_w=peak_w, capacity_w=cap, full_capacity_w=full_cap, made_w=plant.get("made_w"),
             committed_w=committed, standing_w=stand_d, queued_w=queued_d, low_power=low,
             boiler_list=plant["boilers"], boilers=n_boilers, engines=n_engines, pumps=plant.get("pumps"), starving=len(starving), thin=len(thin),
             coal_made=coal_made[-1] if coal_made else None, coal_used=coal_used[-1] if coal_used else None,
             coal_boilers=PROTOS.coal_per_boiler * 60 * n_boilers, next=nxt, stages=stages)
    # Decide.
    reasons, urgent = [], False
    if low:
        reasons.append(f"{low} machines on low power")
        urgent = True
    if cap and peak_w > URGENT * cap:
        reasons.append(f"peak {peak_w / 1e6:.1f} MW is {peak_w / cap:.0%} of {cap / 1e6:.1f} MW")
        urgent = True
    elif cap and peak_w > WARN * cap:
        reasons.append(f"peak {peak_w / 1e6:.1f} MW is {peak_w / cap:.0%} of capacity")
    if cap and committed > cap:
        reasons.append(f"standing + queued plans draw {committed / 1e6:.1f} MW at design load > {cap / 1e6:.1f} MW")
    coal_short = starving and (peak_w > 0.5 * cap)
    r["queue"] = nxt if reasons and nxt and nxt not in queue else None
    r["urgent"] = urgent
    r["why"] = "; ".join(reasons)
    advice = []
    if coal_short:
        advice.append(f"{len(starving)} boilers have no coal: more boilers will not help until coal arrives faster "
                      f"(coal mined {r['coal_made'] or 0:.0f}/min, boilers need {r['coal_boilers']:.0f}/min at full fire)")
    if nxt:
        after = n_boilers + sum(1 for e in plans.get(nxt, {}).get("entities", [])
                                if e["item"] == "boiler" and key("boiler", e["x"], e["y"]) not in keys)
        if after > coal["boilers_fed"] + 0.5:
            advice.append(f"coal: the drills feeding the plant give {coal['coal_drill_min']:.0f}/min, furnaces burn "
                          f"{coal['coal_furnace_min']:.0f}/min, which keeps {coal['boilers_fed']:.1f} boilers at full fire; "
                          f"{nxt} makes {after}")
    if reasons and not nxt:
        advice.append("every power stage is built: generate the next one (bin/power all) or see docs/power.md")
    elif reasons and nxt in queue:
        advice.append(f"{nxt} is already queued")
    r["advice"] = advice
    head = (f"power {now_w / 1e6:.1f} MW now, peak {peak_w / 1e6:.1f} (10 min) of {cap / 1e6:.1f} MW"
            + (f" [{full_cap / 1e6:.1f} if all boilers had coal]" if full_cap > cap + 1 else "")
            + f"; standing+queued {committed / 1e6:.1f} MW design; {n_boilers} boilers / {n_engines} engines"
            + (f", {len(starving)} without coal" if starving else "") + (f", {len(thin)} low on coal" if thin else ""))
    tail = (f"queue {r['queue']}" + (" FIRST" if urgent else "") + f" ({r['why']})") if r["queue"] else \
        (f"next stage {nxt}" if nxt else "no stage left") + (f" - {r['why']}" if r["why"] else ": fine")
    r["line"] = head + " | " + tail + ("; " + "; ".join(advice) if advice else "")
    return r


def print_status(as_json=False):
    r = watch()
    if as_json:
        print(json.dumps(r, indent=1))
        return
    print(r["line"])
    print("stages: " + ", ".join(f"{s} {share:.0%}" for s, share in r["stages"]))
    if r["coal_made"] is not None:
        print(f"coal: mined {r['coal_made']:.0f}/min, used {r['coal_used'] or 0:.0f}/min (all uses); "
              f"boilers at full fire need {r['coal_boilers']:.0f}/min")
    print(f"coal budget: {r['coal_drills']} drills on coal for the plant and furnaces = {r['coal_drill_min']:.0f}/min, "
          f"burner furnaces {r['coal_furnace_min']:.0f}/min at full fire -> enough for {r['boilers_fed']:.1f} boilers")
    for a in r["advice"]:
        print("advice: " + a)


# --- the plant stages ---------------------------------------------------------------------

A_Y = 36            # plant A: boiler row (y 36..37), engines at 31 and 26, inserters 38, coal belt 39
A_STEP = 4
TRUNK_X = 53        # the coal trunk from coal-1 runs south on this column (y -26..38)
B_TOP = -11         # plant B: top boiler's top row; boilers every four rows down to y = 23
B_BOILERS = 9


def a_column(p, x):
    """One column of plant A at x: water pipe from the boiler west of it, boiler, two engines,
    the coal inserter, poles in the gap column east of it."""
    p.lay_pipe((x - 1, A_Y + 1), "water")
    p.machine("boiler", x, A_Y, dir="north")
    p.machine("steam-engine", x, A_Y - 5, dir="north")
    p.machine("steam-engine", x, A_Y - 10, dir="north")
    p.add(BOILER_FEED, x + 1, A_Y + 2, drop="north", replace=True)
    for y in (A_Y - 8, A_Y - 3, A_Y + 2):
        p.add("small-electric-pole", x + 3, y)


def adopt_a(p):
    """What was built by hand beside power-2: the fifth column and the second pump."""
    p.phase = 0
    p.lay_pipe((17, A_Y + 1), "water")
    p.machine("boiler", 18, A_Y, dir="north")
    p.machine("steam-engine", 18, A_Y - 5, dir="north")
    p.machine("steam-engine", 18, A_Y - 10, dir="north")
    p.add(BOILER_FEED, 19, A_Y + 2, drop="north", replace=True)
    for y in (A_Y - 8, A_Y - 3, A_Y + 2):
        p.add("small-electric-pole", 17, y)
    p.machine("offshore-pump", 0, 43, dir="south")
    for y in range(38, 43):
        p.lay_pipe((0, y), "water")


def power_3():
    """Plant A east by five columns (x 22..40): 10 boilers, 20 engines, 18 MW. Coal from the belt on y = 39, water through the boiler chain."""
    p = stage("power-3", power_3)
    adopt_a(p)
    for n in range(5):
        p.phase = 1 + n
        a_column(p, 22 + A_STEP * n)
    return p


def coal_drills(p):
    """Electric drills on the free coal ground: a strip south of coal-1 dropping straight onto
    the furnace coal belt (y = -30), and a band at the patch's north-west end whose belt joins
    the start of coal-1's belt. Returns the number of drills."""
    from .base import ROW_Y
    n = 0
    # South strip: rows -33..-31, facing south onto the furnace coal belt.
    for x, pole in ((40, 43), (44, None), (47, 50)):
        if drill_ok(p, x, ROW_Y - 3) and p.add("electric-mining-drill", x, ROW_Y - 3, optional=True, dir="south"):
            n += 1
            if pole:
                p.add("small-electric-pole", pole, ROW_Y - 2, optional=True)
    p.wire((43, ROW_Y - 2), (42, ROW_Y + 2))
    if (50, ROW_Y - 2) in p.tiles:
        p.wire((50, ROW_Y - 2), (43, ROW_Y - 2))
    # North-west: rows -54..-52 above the plastic drills, facing north onto a belt on y = -55
    # that runs west and south into the first tile of coal-1's belt (32, -37) from behind.
    placed = [x for x in (36, 39, 42) if drill_ok(p, x, -54)
              and p.add("electric-mining-drill", x, -54, optional=True, dir="north")]
    if placed:
        n += len(placed)
        p.add("small-electric-pole", 38, -51)
        p.wire((38, -51), (42, -51))
        p.belt([(max(placed) + 1, -55), (34, -55)])
        p.route((33, -55), (31, -37), last="east")
    return n


def drill_ok(p, x, y, ore="coal", least=10):
    area = [p.world.ore.get((x + i, y + j), ("",))[0] for i in range(-1, 4) for j in range(-1, 4)]
    return area.count(ore) >= least and not any(a and a != ore for a in area)


def power_4():
    """Coal drills on the free ground of the coal patch, and plant A east by two more columns (x 42..48): 12 boilers, 24 engines, 21.6 MW."""
    p = stage("power-4", power_4)
    p.phase = 0
    coal_drills(p)
    for n in range(2):
        p.phase = 1 + n
        a_column(p, 42 + A_STEP * n)
    return p


def power_5():
    """Plant B along the coal trunk (x 40..52, y -11..23): 9 boilers fed straight off the trunk, 18 engines, its own offshore pump; +16.2 MW."""
    from .oil import offshore_spots
    p = stage("power-5", power_5)
    p.phase = 0
    first = None
    for i in range(B_BOILERS):
        top = B_TOP + 4 * i
        mid = top + 1
        p.phase = i
        n = p.machine("boiler", TRUNK_X - 3, top, dir="west")
        if n is None:
            continue
        p.machine("steam-engine", TRUNK_X - 8, top, dir="east")
        p.machine("steam-engine", TRUNK_X - 13, top, dir="east")
        p.add("inserter", TRUNK_X - 1, mid, drop="west")
        if i < B_BOILERS - 1:
            p.lay_pipe((TRUNK_X - 2, top + 3), "water")
        for x in (TRUNK_X - 1, TRUNK_X - 8):
            p.add("small-electric-pole", x, top + 3)
        first = first if first is not None else top
    p.add("small-electric-pole", TRUNK_X - 1, B_TOP - 1)
    p.phase = B_BOILERS
    # Wires: north to the poles along the furnace line, south to plant A.
    p.wire((TRUNK_X - 1, B_TOP - 1), (42, -24))
    p.wire((TRUNK_X - 8, B_TOP + 4 * (B_BOILERS - 1) + 3), (49, A_Y - 8))
    # Water: an offshore pump on the shore nearest the bottom boiler's south port.
    bottom = (TRUNK_X - 2, B_TOP + 4 * (B_BOILERS - 1) + 3)
    water_pump(p, bottom, {bottom: "north"})
    return p


def _pump_clear(p, land, d):
    """An offshore pump's box is wider than its tile: a pump or pipe on either side of `land`
    (across the facing) collides with it in the game although the tile check passes (power-5's
    pump at (31.5,53.5) against rocket-water's at (31.5,54.5), 2026-12-20)."""
    from .oil import STEP
    fx, fy = STEP[d]
    for side in ((-fy, fx), (fy, -fx)):
        t = (land[0] + side[0], land[1] + side[1])
        if t in p.reserved or p.world.solid.get(t) or t in p.tiles:
            return False
    return True


def water_pump(p, near, goals, tries=12):
    """An offshore pump on the shore nearest `near` and a pipe from it to `goals`: the nearest
    shore spot whose pump fits and whose pipe finds a way (one blocked spot does not sink the
    plan). Returns the pump's tile or None (with a problem)."""
    from .oil import offshore_spots
    fields = {k: v for k, v in vars(p).items() if isinstance(v, (list, dict, set)) and k not in ("reserved", "reserved_dir")}
    import copy
    snap = {k: copy.copy(v) for k, v in fields.items()}
    why = []
    for land, d, back in [s for s in offshore_spots(p, near) if _pump_clear(p, s[0], s[1])][:tries]:
        n = p.machine("offshore-pump", *land, dir=d)
        if n is not None and p.connect((back, d), goals, "water", margin=30) is not None:
            return land
        why.append(f"{land}: " + (p.problems[-1] if len(p.problems) > len(snap["problems"]) else "cannot place"))
        for k, v in snap.items():   # undo this try
            setattr(p, k, copy.copy(v))
    p.problems.append(f"no offshore pump near {near} with a pipe to the boilers ({len(why)} shore spots tried): " + "; ".join(why[:3]))
    return None


def stage(name, fn):
    from .oil import FluidPlan, register_sizes
    register_sizes(["boiler", "steam-engine", "offshore-pump", "pipe", "pipe-to-ground", "electric-mining-drill"])
    p = FluidPlan(name, fn.__doc__)
    # What stands of this plan's last version is relaid by the plan itself: FluidPlan._foreign
    # marks every standing pipe and boiler as a pipe of unknown fluid, so a regenerated plan
    # could not join its own half-built pipe (power-5, 2026-12-20: "no water pipe ...").
    for t in [t for t, v in p.pipe.items() if v[0] == "?" and t in p.ignore]:
        del p.pipe[t]
    return p


STAGES = {"power-3": power_3, "power-4": power_4, "power-5": power_5}


def main():
    args = sys.argv[1:]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:10} {fn.__doc__}")
        print("\nbin/power forecast | status [--json] | protos | STAGE [-q] | all")
        return
    if args[0] == "forecast":
        print_forecast()
        return
    if args[0] == "status":
        print_status("--json" in args)
        return
    if args[0] == "protos":
        CACHE.unlink(missing_ok=True)
        PROTOS.__init__()
        PROTOS.need([])
        print(CACHE)
        return
    from .oil import check
    for name in (STAGES if args[0] == "all" else [args[0]]):
        plan = STAGES[name]()
        if plan.problems:
            print(plan.draw())
            raise SystemExit(f"{plan.name}: cannot lay this out:\n  " + "\n  ".join(plan.problems))
        if "-q" not in args:
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities:", plan.bill())
        check([plan.name])
