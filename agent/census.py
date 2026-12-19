"""Census: are the drills and furnaces producing? Every 3 minutes (bin/census run, own tmux
window) the doctor's scan (bounded strips, agent/doctor.fetch) is counted per region and per
state, and the item statistics of the last 10 minutes are read. The result goes to
runtime/census.json (bin/status prints it) and, when something is wrong, to
runtime/attention.json with the region and the cause:

  - drills blocked ("waiting_for_space_in_destination") above 25% of a region's drills;
  - furnaces without fuel (any) or without ore above 25%;
  - ore mined below 70% of what the standing drills could mine (0.5/s each, +productivity).

So nobody has to read the statistics by hand to notice that the iron is not coming.
"""
import json
import math
import sys
import time
from collections import Counter, defaultdict

from . import attention, rcon
from .paths import ROOT, write_atomic

OUT = ROOT / "runtime" / "census.json"
SOURCE = "census"
EVERY = 180
REGIONS = json.loads((ROOT / "config" / "places.json").read_text(encoding="utf-8"))["places"]


def region_of(x, y, places):
    """Nearest named place (config/places.json) within 120 tiles, else a grid name."""
    best = min(places, key=lambda p: (p[1] - x) ** 2 + (p[2] - y) ** 2)
    if math.dist((best[1], best[2]), (x, y)) <= 120:
        return best[0]
    return f"({round(x / 100) * 100},{round(y / 100) * 100})"


STATS = r'''
local st = game.forces.player.get_item_production_statistics(game.surfaces[1])
local P = defines.flow_precision_index.ten_minutes
local out = {}
for _, n in pairs({"iron-ore", "iron-plate", "copper-ore", "copper-plate", "coal", "stone", "steel-plate"}) do
  out[n] = {made = st.get_flow_count{name = n, category = "input", precision_index = P, count = false},
            used = st.get_flow_count{name = n, category = "output", precision_index = P, count = false}}
end
rcon.print(helpers.table_to_json(out))
'''


def count():
    from . import doctor, tags
    places = tags.places()
    summary, ents, _ = doctor.fetch()
    drills = defaultdict(Counter)
    furnaces = defaultdict(Counter)
    for e in ents:
        if e["t"] == "mining-drill":
            drills[(region_of(e["x"], e["y"], places), e.get("ore") or "?")][e.get("st") or "?"] += 1
        elif e["t"] == "furnace":
            furnaces[region_of(e["x"], e["y"], places)][e.get("st") or "?"] += 1
    try:
        stats = json.loads(rcon.lua(STATS))
    except Exception:
        stats = {}
    return drills, furnaces, stats


def judge(drills, furnaces, stats):
    """Attention items {id: (text, command)} for what is wrong."""
    out = {}
    for (reg, ore), c in drills.items():
        n = sum(c.values())
        blocked = c.get("waiting_for_space_in_destination", 0)
        if n >= 4 and blocked / n > 0.25:
            out[f"drills:{reg}:{ore}"] = (f"{reg}: {blocked} of {n} {ore} drills are blocked (output full): the ore is "
                                          f"not taken away - furnaces starved of fuel, belt full or ending in nothing",
                                          f"bin/doctor row  # around {reg}; bin/census")
    for reg, c in furnaces.items():
        n = sum(c.values())
        nofuel, noore = c.get("no_fuel", 0), c.get("no_ingredients", 0)
        if nofuel:
            out[f"fuel:{reg}"] = (f"{reg}: {nofuel} of {n} furnaces have no fuel: no coal reaches them",
                                  f"bin/doctor  # fuel rows near {reg}")
        if n >= 4 and noore / n > 0.25:
            out[f"ore:{reg}"] = (f"{reg}: {noore} of {n} furnaces wait for ore", f"bin/doctor  # rows near {reg}")
    iron = sum(sum(c.values()) for (reg, ore), c in drills.items() if ore == "iron-ore")
    working = sum(c.get("working", 0) for (reg, ore), c in drills.items() if ore == "iron-ore")
    mined = (stats.get("iron-ore") or {}).get("made", 0)
    if iron and mined < 0.7 * iron * 0.5 * 60 * 1.1:
        out["iron-mined"] = (f"iron ore mined {mined:.0f}/min, {working} of {iron} iron drills working: "
                             f"the drills could give {iron * 33:.0f}/min", "bin/census")
    return out


def tick():
    drills, furnaces, stats = count()
    found = judge(drills, furnaces, stats)
    attention.clear(SOURCE)  # what is over goes away; the current findings are noted again below
    for key, (text, cmd) in found.items():
        attention.note(SOURCE, key, text, cmd)
    data = {"time": int(time.time()), "stats": stats,
            "drills": [{"region": r, "ore": o, **dict(c)} for (r, o), c in sorted(drills.items())],
            "furnaces": [{"region": r, **dict(c)} for r, c in sorted(furnaces.items())],
            "problems": [t for t, _ in found.values()]}
    write_atomic(OUT, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    return data


def line():
    """One line for bin/status."""
    try:
        d = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    dr = Counter()
    for r in d["drills"]:
        for k, v in r.items():
            if k not in ("region", "ore"):
                dr[k] += v
    fu = Counter()
    for r in d["furnaces"]:
        for k, v in r.items():
            if k != "region":
                fu[k] += v
    s = d.get("stats", {})
    ore = (s.get("iron-ore") or {}).get("made", 0)
    plate = (s.get("iron-plate") or {}).get("made", 0)
    age = int(time.time() - d["time"])
    return (("! " if d.get("problems") else "") + f"CENSUS    drills {dr.get('working', 0)}/{sum(dr.values())} working, "
            f"{dr.get('waiting_for_space_in_destination', 0)} blocked, {dr.get('no_minable_resources', 0)} empty | "
            f"furnaces {fu.get('working', 0)}/{sum(fu.values())} working, {fu.get('no_fuel', 0)} no fuel, "
            f"{fu.get('full_output', 0)} full | iron ore {ore:.0f}/min -> plates {plate:.0f}/min | "
            f"{len(d.get('problems', []))} problems ({age} s ago)")


def main():
    args = sys.argv[1:]
    if args and args[0] == "run":
        while True:
            try:
                tick()
            except Exception as e:  # keep running; the next round tries again
                print(time.strftime("%H:%M:%S"), "census:", e, flush=True)
            time.sleep(EVERY)
    d = tick() if args and args[0] == "now" else json.loads(OUT.read_text(encoding="utf-8"))
    print(line())
    for r in d["drills"]:
        print("  drills  ", r)
    for r in d["furnaces"]:
        print("  furnaces", r)
    for p in d.get("problems", []):
        print("  !", p)
