"""Quartermaster: ammunition for every gun turret, so none runs dry with nobody watching.

  bin/quartermaster [status]     every turret: magazines, what refills it, minutes left at the
                                 recent rate of use (one bounded RCON call over the base's box)
  bin/quartermaster plan         the supply scheme with its numbers, and the hauler routes
  bin/quartermaster job          write the hauler roster entries to runtime/quartermaster-roster.json
                                 and print the command that merges them into config/roster.json
  bin/quartermaster dry [FILE]   check a hauler job against the game without running it
  bin/quartermaster depot        generate plans/ammo-depot.json: a chest on the ammo line (and one
                                 on the east piercing station) for the haulers to take from
  bin/quartermaster consolidate  loose turrets that a fed group now covers: what to pick up (printed)
  bin/quartermaster need         magazines used last hour (by region), in piercing rounds at the kill
                                 mix, and the piercing production 1.5 x that takes
  bin/quartermaster tick         what the director runs every minute: a sample for the rates,
                                 warnings, and a new roster entry when the turrets changed

Supply (docs/defense.md, "弾の補給"):
  line    an inserter from an ammo belt drops into the turret (defense-1..4): nothing to do
  chest   an inserter from a chest (pinwheels, defense-5-nw, defense-g-*): the chest is the buffer
  hauler  any other turret: a rostered worker walks a loop computed from the live turret list
          (nearest neighbour + 2-opt from the depot, turned so the emptiest come first), stores
          what it carries in the depot chest, takes a load, tops every turret up to its target.
  none    not on any loop yet (run `job`, merge, or let the director's tick do it)

Rates: every status/tick call stores a sample (rounds left and damage dealt per turret) in
runtime/quartermaster-history.json. Use between two samples = the larger of the drop in rounds
and the damage dealt / damage per round (a refill hides a drop, never the damage). With under
10 minutes of samples, the force's magazine use over the last hour is shared out by each
turret's lifetime damage instead.
"""
import json
import math
import sys
import time
from pathlib import Path

from . import rcon, safepath
from .paths import ROOT, RUNTIME

PLANS = ROOT / "plans"
ROSTER = ROOT / "config" / "roster.json"
OUT = RUNTIME / "quartermaster-roster.json"
HISTORY = RUNTIME / "quartermaster-history.json"
DEPOT_PLAN = "ammo-depot"
# Plans whose "depots" the haulers take from: military-pack and ammo-piercing have piercing
# chests that machines fill from belts (agent/military.py, agent/defense.py). Besides these the
# haulers take from the config/depots.json chests of either ammunition and from the armoury
# chests that bin/arsenal's crafters fill (runtime/arsenal.json): on 2026-12-20 02:34 the
# armoury held 3,592 magazines and 1,326 piercing rounds while the hauled turrets ran dry.
DEPOT_PLANS = (DEPOT_PLAN, "military-pack", "ammo-piercing")
DEPOTS_FILE = ROOT / "config" / "depots.json"
PIERCING_ON = 1      # any piercing in a depot: the loops carry it; they stop only when no depot stands
HOLD = 100           # a source chest is kept while it holds this many (no roster rewrite per tick)
NEAR = 80            # tiles: a piercing chest this close to the magazine depot is on every loop's way

AMMO, PIERCING = "firearm-magazine", "piercing-rounds-magazine"
ROUNDS = 10                      # rounds per magazine, both kinds
DAMAGE = {AMMO: 5, PIERCING: 8}  # per round before bonuses (2.1 prototypes)
SOURCE = (1.5, -20.5)            # the magazine assembler (defense-1-ne)
SOURCE_OUT = (2.5, -18.5)        # its east output inserter

# Today's stand-ins while plans/ammo-depot.json is not built: the hand-in chest beside the old
# depots holds the magazines (so a hauler never hoards), the old iron chest pays for crafting.
RETURNS = {"chest": (4.5, -31.5), "stand": (3.5, -31.5)}
IRON = {"chest": (6.5, -34.5), "stand": (6.5, -30.5)}

# The first keeps the old ammo runner's name. Ten, not four (2026-12-20 00:40): 540 hauled
# turrets from (-430,-700) to (770,390) made one loop of 140 turrets and 650 s (estimated; far
# longer walked), and the north-west coal's turrets ran dry between two visits.
HAULERS = ["あやめ", "すみれ", "かえで", "つばき", "ぼたん", "ききょう", "りんどう", "なでしこ", "ひまわり", "あざみ"]
SPEED = 9.0          # tiles per second a worker runs (0.15 per tick)
DETOUR = 1.3         # path length over straight distance
STOP_GAP = 8         # turrets this close share one stop
PER_TURRET = 2.0     # seconds to hand over at a turret
AT_DEPOT = 4.0       # seconds to store and take
LOOP_MAX = 300       # a hauler's loop above this (s) is split between more haulers
LOOP_MIN = 180       # shorter loops wait at the depot to make this
FILL_MIN, FILL_MAX = 20, 200     # magazines a hauled turret is topped up to (one slot holds 200)
SAFETY = 3           # target = SAFETY loops of use + 10, within FILL_MIN..FILL_MAX
SLOW = 2.0           # a loop as walked: the estimate times this (paths round cliffs, flight from biters; seen 00:40)
CARRY_MAX = 600      # magazines a hauler takes per loop (3 of its 80 slots)
WINDOW = 30 * 3600   # ticks of samples the rate uses
KEEP = 2 * 3600 * 60  # ticks of samples kept
LOW_MINUTES = 15     # warn below this many minutes left
AREA_CELL = 128      # tiles: turrets are searched in boxes no bigger than this (plus a margin)
COVER = 10           # consolidate: a loose turret with FED_NEAR fed turrets this close
FED_NEAR = 2

LUA = r'''
local P = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local out = {tick = game.tick, turrets = {}, chests = {}, workers = {}, probes = {}, stats = {}}
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local KINDS = {P.ammo, P.piercing, "iron-plate", "copper-plate", "steel-plate"}
local function held(e)
  local t = {}
  for _, n in pairs(KINDS) do
    local c = e.get_item_count(n)
    if c > 0 then t[n] = c end
  end
  return t
end
for _, area in pairs(P.areas) do
for _, t in pairs(s.find_entities_filtered{type = "ammo-turret", force = f, area = area}) do
  local inv = t.get_inventory(defines.inventory.turret_ammo)
  local items, rounds = {}, 0
  if inv then
    for i = 1, #inv do
      local st = inv[i]
      if st.valid_for_read then
        items[st.name] = (items[st.name] or 0) + st.count
        rounds = rounds + (st.count - 1) * st.prototype.magazine_size + st.ammo
      end
    end
  end
  local p, feeders = t.position, {}
  for _, i in pairs(s.find_entities_filtered{type = "inserter", force = f,
      area = {{p.x - 2.5, p.y - 2.5}, {p.x + 2.5, p.y + 2.5}}}) do
    local d = i.drop_target
    if d and d.unit_number == t.unit_number then
      local src, kind, n, at = i.pickup_target, "none", 0, nil
      if src then
        kind = src.type
        at = {src.position.x, src.position.y, src.name}
        if kind == "transport-belt" or kind == "underground-belt" or kind == "splitter" then
          kind = "belt"
          for li = 1, src.get_max_transport_line_index() do
            local l = src.get_transport_line(li)
            n = n + l.get_item_count(P.ammo) + l.get_item_count(P.piercing)
          end
        else
          n = src.get_item_count(P.ammo) + src.get_item_count(P.piercing)
        end
      end
      feeders[#feeders + 1] = {kind = kind, held = n, status = names[i.status] or "?", at = at}
    end
  end
  out.turrets[#out.turrets + 1] = {name = t.name, x = p.x, y = p.y, hp = t.health / t.max_health,
    items = items, rounds = rounds, dmg = t.damage_dealt, kills = t.kills, feeders = feeders}
end
for _, c in pairs(s.find_entities_filtered{type = "container", force = f, area = area}) do
  local n = c.get_item_count(P.ammo) + c.get_item_count(P.piercing)
  if n > 0 then out.chests[#out.chests + 1] = {x = c.position.x, y = c.position.y, items = held(c)} end
end
end
for _, q in pairs(P.probes) do
  local e = s.find_entities_filtered{position = {q[1], q[2]}, force = f,
    type = {"container", "assembling-machine", "inserter"}, limit = 1}[1]
  if e then
    local o = {name = e.name, x = e.position.x, y = e.position.y, items = held(e), status = names[e.status] or ""}
    if e.type == "container" then
      local inv = e.get_inventory(defines.inventory.chest)
      o.bar = inv.get_bar() - 1
      o.free = inv.count_empty_stacks()
    end
    out.probes[#out.probes + 1] = o
  end
end
local crew = storage.claude and storage.claude.crew
if crew then
  for n, w in pairs(crew.workers) do
    if w.entity and w.entity.valid then
      local e = w.entity
      out.workers[#out.workers + 1] = {name = n, x = e.position.x, y = e.position.y,
        ammo = e.get_item_count(P.ammo), piercing = e.get_item_count(P.piercing)}
    end
  end
end
local st = f.get_item_production_statistics(s)
for _, n in pairs({P.ammo, P.piercing}) do
  for _, w in pairs({"ten_minutes", "one_hour"}) do
    local pi = defines.flow_precision_index[w]
    out.stats[n .. ":made:" .. w] = st.get_flow_count{name = n, category = "input", precision_index = pi, count = true}
    out.stats[n .. ":used:" .. w] = st.get_flow_count{name = n, category = "output", precision_index = pi, count = true}
  end
end
out.mod = {bullet = f.get_ammo_damage_modifier("bullet"), turret = f.get_turret_attack_modifier("gun-turret")}
rcon.print(helpers.table_to_json(out))
'''


# --- reading -------------------------------------------------------------------------------

def _list(v):
    return v if isinstance(v, list) else []  # an empty Lua table comes back as {}


def plan_turrets():
    """{(x, y): plan name} of every turret in a plan file."""
    out = {}
    for path in sorted(PLANS.glob("*.json")):
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] in ("gun-turret", "laser-turret"):
                out[(e["x"], e["y"])] = path.stem
    return out


def base_area(margin=24, limit=1200):
    """The box around our buildings (local map) and every planned turret, plus a margin.
    Never above `limit` tiles a side (docs/agents.md: bounded calls only)."""
    import sqlite3
    db = sqlite3.connect(RUNTIME / "world.db")
    x1, y1, x2, y2 = db.execute("select min(x1), min(y1), max(x2), max(y2) from entity "
                                "where force = 'player' and type != 'character'").fetchone()
    db.close()
    for x, y in plan_turrets():
        x1, y1, x2, y2 = min(x1, x), min(y1, y), max(x2, x), max(y2, y)
    x1, y1, x2, y2 = x1 - margin, y1 - margin, x2 + margin, y2 + margin
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    half = limit / 2
    x1, x2 = max(x1, cx - half), min(x2, cx + half)
    y1, y2 = max(y1, cy - half), min(y2, cy + half)
    return [[math.floor(x1), math.floor(y1)], [math.ceil(x2), math.ceil(y2)]]


def turret_areas(cell=AREA_CELL, margin=4):
    """Small boxes round every turret the local map knows and every planned one, outposts
    included: the turrets grouped by AREA_CELL-tile squares, one box per square (never above
    AREA_CELL + 2 * margin a side; docs/agents.md: bounded calls only). The local map is a few
    minutes old at most: a turret built since is picked up by its plan's spot."""
    import sqlite3
    db = sqlite3.connect(RUNTIME / "world.db")
    pts = db.execute("select x, y from entity where force = 'player' and type in ('ammo-turret', 'electric-turret')").fetchall()
    db.close()
    pts += list(plan_turrets())
    boxes = {}
    for x, y in pts:
        k = (math.floor(x / cell), math.floor(y / cell))
        b = boxes.get(k)
        boxes[k] = [min(b[0], x), min(b[1], y), max(b[2], x), max(b[3], y)] if b else [x, y, x, y]
    return [[[math.floor(b[0] - margin), math.floor(b[1] - margin)], [math.ceil(b[2] + margin), math.ceil(b[3] + margin)]]
            for _, b in sorted(boxes.items())]


def depot_chests():
    """Chests the haulers may take ammunition from: {"firearm-magazine": [{chest, stand}, ...], ...}.
    The depots of DEPOT_PLANS, then the config/depots.json lines of either item, then the
    armoury chests of bin/arsenal that are assigned to one (stand: the chest's door)."""
    out, seen = {}, set()

    def put(item, chest, stand):
        chest, stand = tuple(chest), tuple(stand)
        if item in (AMMO, PIERCING) and chest not in seen:
            seen.add(chest)
            out.setdefault(item, []).append({"chest": chest, "stand": stand})

    for name in DEPOT_PLANS:
        path = PLANS / f"{name}.json"
        if not path.exists():
            continue
        plan = json.loads(path.read_text(encoding="utf-8"))
        for k, v in plan.get("depots", {}).items():
            put(k, v["chest"], v["stand"])
    try:
        for d in json.loads(DEPOTS_FILE.read_text(encoding="utf-8")):
            if d.get("item") and not d.get("old") and d.get("stand"):
                put(d["item"], d["chest"], d["stand"])
    except (OSError, ValueError):
        pass
    try:
        from . import arsenal
        cfg, state = arsenal.load_config(), arsenal.load_state()
        if cfg.get("block"):
            block = arsenal.Block(cfg["block"]["x"], cfg["block"]["y"], cfg.get("cols", 40), cfg.get("rows", 4))
            for c in state.get("chests", []):
                if c.get("placed") and not c.get("bad"):
                    put(c.get("item"), (c["x"], c["y"]), block.door([c["x"], c["y"]]))
    except Exception:   # the armoury is a bonus source: never let it stop the ammunition
        pass
    return out


def observe():
    """One bounded RCON call: turrets, their feeders, magazine chests, workers, the source."""
    probes = [SOURCE, SOURCE_OUT, RETURNS["chest"], IRON["chest"]] + [d["chest"] for ds in depot_chests().values() for d in ds]
    areas = turret_areas()
    params = {"areas": areas, "ammo": AMMO, "piercing": PIERCING, "probes": [list(p) for p in probes]}
    t0 = time.time()
    raw = rcon.lua(LUA % json.dumps(params)).strip()
    try:
        obs = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"unexpected reply from the game: {raw[:400]}")
    obs["seconds"] = time.time() - t0
    obs["area"] = [[min(a[0][0] for a in areas), min(a[0][1] for a in areas)],
                   [max(a[1][0] for a in areas), max(a[1][1] for a in areas)]] if areas else [[0, 0], [0, 0]]
    obs["areas"] = len(areas)
    for k in ("turrets", "chests", "workers", "probes"):
        obs[k] = _list(obs.get(k))
    for k in ("turrets", "chests"):   # boxes that touch see the same entity twice
        obs[k] = list({(e["x"], e["y"]): e for e in obs[k]}.values())
    for t in obs["turrets"]:
        t["feeders"] = _list(t.get("feeders"))
        t["items"] = t.get("items") if isinstance(t.get("items"), dict) else {}
    obs["probe"] = {(p["x"], p["y"]): p for p in obs["probes"]}
    return obs


def key(t):
    return f"{t['x']:g},{t['y']:g}"


# --- rates ---------------------------------------------------------------------------------

def load_history():
    try:
        return json.loads(HISTORY.read_text())
    except (OSError, ValueError):
        return []


def record(obs, history):
    """Add this observation to the history (at most one sample a minute) and save it."""
    if history and obs["tick"] - history[-1]["tick"] < 3600 and obs["tick"] >= history[-1]["tick"]:
        return history
    if history and obs["tick"] < history[-1]["tick"]:
        history = []  # the save was loaded back: the old samples are of another world
    history.append({"tick": obs["tick"], "t": {key(t): [t["rounds"], t["dmg"]] for t in obs["turrets"]}})
    history = [h for h in history if h["tick"] >= obs["tick"] - KEEP]
    HISTORY.write_text(json.dumps(history))
    return history


def rates(obs, history):
    """{turret key: (rounds per minute, how it was measured)}."""
    mod = obs.get("mod") or {}
    per_round = DAMAGE[AMMO] * (1 + mod.get("bullet", 0)) * (1 + mod.get("turret", 0))
    window = [h for h in history if h["tick"] >= obs["tick"] - WINDOW] + \
        [{"tick": obs["tick"], "t": {key(t): [t["rounds"], t["dmg"]] for t in obs["turrets"]}}]
    used_1h = obs["stats"].get(f"{AMMO}:used:one_hour", 0) + obs["stats"].get(f"{PIERCING}:used:one_hour", 0)
    total_dmg = sum(t["dmg"] for t in obs["turrets"]) or 1
    out = {}
    for t in obs["turrets"]:
        k = key(t)
        seen = [h for h in window if k in h["t"]]
        used, span = 0.0, 0
        for a, b in zip(seen, seen[1:]):
            if b["tick"] <= a["tick"]:
                continue
            (ra, da), (rb, db) = a["t"][k], b["t"][k]
            used += max(ra - rb, (db - da) / per_round if db >= da else 0, 0)
            span += b["tick"] - a["tick"]
        if span >= 10 * 3600:
            out[k] = (used / (span / 3600), f"{span // 3600} min samples")
        else:
            out[k] = (used_1h * ROUNDS * t["dmg"] / total_dmg / 60, "share of last hour")
    return out


# --- supply --------------------------------------------------------------------------------

def roster_feeds(roster):
    """[(worker, x, y, radius)] of every feed command for gun turrets in a roster."""
    out = []
    for name, spec in roster.items():
        for c in spec.get("job", []):
            if c.get("type") == "feed" and c.get("entity") == "gun-turret":
                out.append((name, c["x"], c["y"], c.get("radius", 20)))
    return out


def supply(t, feeds):
    """How the turret is refilled: ("line"|"chest"|"hauler"|"none", detail, buffer magazines)."""
    for f in t["feeders"]:
        if f["kind"] == "belt":
            return "line", f"belt {f['held']}", f["held"]
    for f in t["feeders"]:
        if f["kind"] == "container":
            return "chest", f"chest {f['held']}", f["held"]
    for name, x, y, r in feeds:
        if math.dist((x, y), (t["x"], t["y"])) <= r:
            return "hauler", name, 0
    return "none", "", 0


def mags(t):
    return sum(t["items"].values())


def assess(obs, history, roster=None):
    """Every turret with its supply, use and minutes left, emptiest first."""
    roster = roster if roster is not None else json.loads(ROSTER.read_text(encoding="utf-8"))
    feeds = roster_feeds(roster)
    planned = roster_feeds(json.loads(OUT.read_text(encoding="utf-8"))) if OUT.exists() else []
    plans = plan_turrets()
    rate = rates(obs, history)
    rows = []
    for t in obs["turrets"]:
        kind, detail, buffer = supply(t, feeds)
        if kind == "none" and supply(t, planned)[0] == "hauler":
            detail = "in runtime/quartermaster-roster.json, not merged"
        per_min, how = rate[key(t)]
        rounds = t["rounds"] + buffer * ROUNDS
        left = rounds / per_min if per_min > 1e-6 else math.inf
        rows.append({**t, "supply": kind, "detail": detail, "plan": plans.get((t["x"], t["y"]), "-"),
                     "use": per_min / ROUNDS, "how": how, "left": left, "mags": mags(t)})
    rows.sort(key=lambda r: (r["left"], r["mags"]))
    return rows


# --- routes --------------------------------------------------------------------------------

def stops(turrets):
    """Group turrets within STOP_GAP of each other: one stop each, [(centre, [turrets])]."""
    groups = []
    for t in turrets:
        hit = [g for g in groups if any(math.dist((t["x"], t["y"]), (u["x"], u["y"])) <= STOP_GAP for u in g)]
        for g in hit:
            groups.remove(g)
        groups.append(sum(hit, []) + [t])
    out = []
    for g in groups:
        cx, cy = sum(u["x"] for u in g) / len(g), sum(u["y"] for u in g) / len(g)
        out.append(((cx, cy), g))
    return out


def tour_length(points):
    return sum(math.dist(a, b) for a, b in zip(points, points[1:] + points[:1]))


def tour(depot, nodes):
    """Order of `nodes` (indices) for a closed walk from the depot: nearest neighbour, then 2-opt."""
    left, at, order = set(range(len(nodes))), depot, []
    while left:
        i = min(left, key=lambda j: math.dist(at, nodes[j]))
        order.append(i)
        left.remove(i)
        at = nodes[i]

    # 2-opt on the closed walk depot -> order -> depot, by the change in length of the two
    # edges a reversal swaps (O(1) a candidate; the full length each time took 50 s a minute
    # with ~1000 turrets, 2026-12-20).
    pts = [depot] + [nodes[i] for i in order]
    n = len(pts)
    d = math.dist
    better = True
    while better:
        better = False
        for i in range(1, n - 1):
            a, b = pts[i - 1], pts[i]
            for j in range(i + 1, n):
                c, e = pts[j], pts[(j + 1) % n]
                if d(a, c) + d(b, e) < d(a, b) + d(c, e) - 1e-6:
                    pts[i:j + 1] = pts[i:j + 1][::-1]
                    order[i - 1:j] = order[i - 1:j][::-1]
                    b = pts[i]
                    better = True
    return order


def loop_seconds(depot, route, craft=0):
    pts = [depot] + [c for c, _ in route]
    walk = tour_length(pts) * DETOUR / SPEED
    return walk + AT_DEPOT + PER_TURRET * sum(len(g) for _, g in route) + craft


def urgency_first(depot, route):
    """The tour or its reverse, whichever reaches the emptiest turrets sooner."""
    def cost(r):
        at, d, total = depot, 0.0, 0.0
        for c, g in r:
            d += math.dist(at, c)
            at = c
            total += d * sum(1 / max(u["left"], 1) for u in g)
        return total
    return min(route, route[::-1], key=cost)


def split(depot, route, k):
    """Cut the tour into k contiguous parts of about equal walking, each its own loop."""
    if k <= 1:
        return [route]
    legs = [math.dist(a, b) for a, b in zip([depot] + [c for c, _ in route], [c for c, _ in route])]
    total, parts, cur, acc = sum(legs), [], [], 0.0
    for leg, stop in zip(legs, route):
        acc += leg
        cur.append(stop)
        if acc >= total * (len(parts) + 1) / k and len(parts) < k - 1:
            parts.append(cur)
            cur = []
    if cur:
        parts.append(cur)
    out = []
    for p in parts:
        order = tour(depot, [c for c, _ in p])
        out.append(urgency_first(depot, [p[i] for i in order]))
    return out


def source_of(obs, prev=None):
    """Where haulers take magazines and piercing rounds: one chest of each. A chest chosen
    before is kept while it holds HOLD (a new choice rewrites every loop); otherwise the fullest
    magazine chest, and the fullest piercing chest within NEAR tiles of it (any distance when
    none near has rounds). Without a magazine depot: the hand-in chest, topped up by crafting
    from the old iron chest."""
    prev = prev or {}
    cands = {}
    for item, ds in depot_chests().items():
        for d in ds:
            p = obs["probe"].get(tuple(d["chest"]))
            if p and p["name"].endswith("chest"):
                cands.setdefault(item, []).append({**d, "stock": p["items"].get(item, 0)})

    def keep(item, pool):
        was = prev.get(item)
        return next((c for c in pool if was and list(c["chest"]) == list(was) and c["stock"] >= HOLD), None)

    out = {}
    if cands.get(AMMO):
        out[AMMO] = keep(AMMO, cands[AMMO]) or max(cands[AMMO], key=lambda c: c["stock"])
    if cands.get(PIERCING):
        pool = cands[PIERCING]
        if AMMO in out:
            at = out[AMMO]["stand"]
            near = [c for c in pool if math.dist(c["stand"], at) <= NEAR and c["stock"] > 0]
            pool = near or [c for c in pool if c["stock"] > 0] or sorted(pool, key=lambda c: math.dist(c["stand"], at))[:1]
        out[PIERCING] = keep(PIERCING, pool) or max(pool, key=lambda c: c["stock"])
    if AMMO in out:
        return out, False
    p = obs["probe"].get(RETURNS["chest"])
    out[AMMO] = {**RETURNS, "stock": p["items"].get(AMMO, 0) if p else 0}
    return out, True


def routes(rows, obs):
    """Hauler loops over every turret that no line or chest feeds. Returns (loops, source,
    crafting, notes); each loop is {name, route, seconds, take, craft}."""
    src, craft = source_of(obs, getattr(routes, "prev", None))
    # With piercing in stock the loops also top up the chests of chest-fed turrets with it
    # (the chest's inserter loads whatever the turret takes; piercing hits harder).
    pierce = piercing_ready(src, getattr(routes, "latched", False))
    from . import autopilot
    pins = autopilot.read_pins()   # no hauler walks into an area the operator holds
    loose = [r for r in rows if (r["supply"] in ("hauler", "none") or (pierce and r["supply"] == "chest"))
             and not autopilot.held_at(r["x"], r["y"], pins)]
    for r in loose:
        r["chest"] = next((f["at"] for f in r["feeders"] if f["kind"] == "container" and f.get("at")), None) \
            if r["supply"] == "chest" else None
    depot = tuple(src[AMMO]["stand"])
    notes = []
    if not loose:
        return [], src, craft, ["every turret is fed by a line or a chest: no hauler needed"]
    for r in loose:
        r["target"] = 0
    base = stops(loose)
    route = urgency_first(depot, [base[i] for i in tour(depot, [c for c, _ in base])])
    k = max(1, math.ceil(loop_seconds(depot, route) / LOOP_MAX))
    k = min(k, len(HAULERS))
    loops = []
    for n, part in enumerate(split(depot, route, k)):
        secs = loop_seconds(depot, part)
        cycle = max(secs * SLOW, LOOP_MIN) / 60
        use = 0.0
        for _, g in part:
            for u in g:
                u["target"] = int(min(FILL_MAX, max(FILL_MIN, math.ceil(u["use"] * cycle * SAFETY) + 10)))
                use += u["use"] * cycle
        # What the loop hands out: the turrets' shortfall now plus what they use while it walks.
        # Not the sum of the targets: a hauler that carries 600 round full turrets hoards the
        # depot's stock (00:40: four haulers held 840 while the depot chest had 15).
        short = sum(max(0, u["target"] - u["mags"]) for _, g in part for u in g)
        take = int(min(CARRY_MAX, short + math.ceil(use) + 10))
        make = int(math.ceil(use)) + 2 if craft else 0  # the loop's use; the stock in the chest is the buffer
        if craft:
            secs += make  # hand-crafting: 1 s a magazine
        loops.append({"name": HAULERS[n], "route": part, "seconds": secs, "take": take, "craft": make, "use": use})
    if craft:
        notes.append("no ammo-depot chest stands yet: haulers keep their magazines in the hand-in chest "
                     f"{RETURNS['chest']} and craft the loop's use from the iron chest {IRON['chest']} "
                     "(build plans/ammo-depot.json to stop crafting)")
    return loops, src, craft, notes


def job(loop, src, craft, piercing=False):
    """The roster job of one hauler loop (commands of lua/modules/crew.lua)."""
    d = src[AMMO]
    cmds = [{"type": "walk", "x": d["stand"][0], "y": d["stand"][1], "radius": 1},
            # Hand back whatever is left from the last loop: nothing piles up on the worker.
            {"type": "store", "x": d["chest"][0], "y": d["chest"][1], "item": AMMO, "skip": True},
            {"type": "take", "x": d["chest"][0], "y": d["chest"][1], "item": AMMO, "count": loop["take"]}]
    if piercing and PIERCING in src:
        p = src[PIERCING]
        cmds += [{"type": "walk", "x": p["stand"][0], "y": p["stand"][1], "radius": 1},
                 {"type": "store", "x": p["chest"][0], "y": p["chest"][1], "item": PIERCING, "skip": True},
                 {"type": "take", "x": p["chest"][0], "y": p["chest"][1], "item": PIERCING, "count": loop["take"]}]
    for (cx, cy), g in loop["route"]:
        chests = [u for u in g if u.get("chest")]
        g = [u for u in g if not u.get("chest")]
        for u in chests:            # chest-fed: piercing into the feeder chest, the turret is untouched
            cx_, cy_, name = u["chest"]
            cmds.append({"type": "walk", "x": cx_, "y": cy_ + 1, "radius": 2})
            cmds.append({"type": "feed", "x": cx_, "y": cy_, "radius": 0.6, "entity": name,
                         "item": PIERCING, "give": 50, "max": 100})
        if not g:
            continue
        first = min(g, key=lambda u: math.dist((cx, cy), (u["x"], u["y"])))
        radius = max(math.dist((cx, cy), (u["x"], u["y"])) for u in g) + 1.5
        top = max(u["target"] for u in g)
        cmds.append({"type": "walk", "x": first["x"], "y": first["y"] + 2, "radius": 2})
        if piercing:
            # One ammo slot: take the yellow out (take reads a turret's ammo inventory), put
            # piercing in; where no piercing was given (none carried), the yellow goes back in
            # right after. A turret is without ammunition for a tick at most.
            for u in g:
                if u is not first:
                    cmds.append({"type": "walk", "x": u["x"], "y": u["y"] + 2, "radius": 2})
                cmds.append({"type": "take", "x": u["x"], "y": u["y"], "item": AMMO})
            cmds.append({"type": "feed", "x": round(cx, 1), "y": round(cy, 1), "radius": round(radius, 1),
                         "entity": "gun-turret", "item": PIERCING, "give": 10, "max": top})
        cmds.append({"type": "feed", "x": round(cx, 1), "y": round(cy, 1), "radius": round(radius, 1),
                     "entity": "gun-turret", "item": AMMO, "give": 10, "max": top})
    if craft and loop["craft"]:
        # After the turrets: if the iron runs out and the craft fails, the director restarts
        # the job and the turrets have still been served.
        cmds += [{"type": "walk", "x": IRON["stand"][0], "y": IRON["stand"][1], "radius": 1},
                 {"type": "take", "x": IRON["chest"][0], "y": IRON["chest"][1], "item": "iron-plate",
                  "count": 4 * loop["craft"]},
                 {"type": "craft", "recipe": AMMO, "count": loop["craft"], "bg": True}]
    cmds.append({"type": "walk", "x": d["stand"][0], "y": d["stand"][1], "radius": 1})
    # Round every nest on the way (agent/safepath.py): the pathfinder takes the shortest way.
    cmds = safepath.walks(cmds, d["stand"])
    if loop["seconds"] < LOOP_MIN:
        cmds.append({"type": "wait", "ticks": int((LOOP_MIN - loop["seconds"]) * 60)})
    return cmds


def roster_entries(loops, src, craft, piercing=False):
    d = src[AMMO]
    out = {}
    for loop in loops:
        n = sum(len(g) for _, g in loop["route"])
        out[loop["name"]] = {"role": f"弾の補給(砲塔 {n} 基、bin/quartermaster)",
                             "spawn": [d["stand"][0], d["stand"][1]],
                             "job": job(loop, src, craft, piercing)}
    return out


def piercing_ready(src, was=False):
    """Loops carry piercing once a depot holds PIERCING_ON, and keep carrying it while a depot
    stands (an empty one costs nothing: the job puts the yellow back where it gave no piercing).
    Without the latch the roster flipped every time a loop emptied the chest."""
    return PIERCING in src and (was or src[PIERCING].get("stock", 0) >= PIERCING_ON)


MERGE = ("python3 -c 'import json; r = json.load(open(\"config/roster.json\")); "
         "q = json.load(open(\"runtime/quartermaster-roster.json\")); "
         "[r.pop(n, None) for n in %s if n not in q]; r.update(q); "
         "open(\"config/roster.json\", \"w\").write(json.dumps(r, ensure_ascii=False, indent=1) + \"\\n\")'")


def merge_command():
    return MERGE % json.dumps(HAULERS, ensure_ascii=False)


# --- the depot chest -----------------------------------------------------------------------

def depot_plan():
    """plans/ammo-depot.json: an inserter off the ammo line's first belts into an iron chest
    limited to one stack (200 magazines: it fills, then the line runs on as before), and the
    magazine assembler's upgrade (machine 2, two plate inserters)."""
    from . import defense
    from .layout import Plan
    defense.register_sizes()
    p = Plan(DEPOT_PLAN, "Magazine depot: a chest of 200 magazines filled from the ammo line beside the "
             "magazine assembler, for the haulers of bin/quartermaster (piercing rounds: ammo-piercing).")
    depots = {}

    def powered(at):
        poles = [t for t, n in p.world.solid.items() if n == defense.POLE]
        poles += [t for t, (_, item) in p.reserved.items() if item == defense.POLE]
        return any(abs(t[0] - at[0]) <= 2 and abs(t[1] - at[1]) <= 2 for t in poles)

    def chest_off(belts, sides, item):
        """Inserter beside one of `belts` taking off it toward `side`, chest one further."""
        for b in belts:
            for side in sides:
                ins, chest = defense.move(b, side), defense.move(b, side, 2)
                stand = defense.move(b, side, 3)
                if not (p._can(*ins) and p._can(*chest) and p._can(*stand)):
                    continue
                if ins in defense.KEEP_OFF or chest in defense.KEEP_OFF:
                    continue
                pole = None
                if not powered(ins):
                    across = defense.LEFT[side]
                    pole = next((t for t in (defense.move(ins, across), defense.move(ins, across, -1))
                                 if p._can(*t) and t not in defense.KEEP_OFF), None)
                    if pole is None:
                        continue
                p.add("inserter", *ins, drop=side)
                if pole:
                    p.add(defense.POLE, *pole)
                    defense.power(p, pole)
                p.add("iron-chest", *chest, bar=1)
                depots[item] = {"chest": [chest[0] + 0.5, chest[1] + 0.5], "stand": [stand[0] + 0.5, stand[1] + 0.5]}
                return True
        return False

    # The magazine assembler of defense-1-ne made 12.5 magazines/min (machine 1, a basic
    # inserter of plates) while the turrets used 17 (2026-12-20 00:45). Machine 2 and a fast
    # inserter in its place: 45/min of machine, 2.3 plates/s in, about 34 magazines/min.
    # An upgrade in place (bin/build: a lower tier standing there is upgraded, recipe kept).
    p.add("assembling-machine-2", *defense.SOURCE, recipe=AMMO, replace=True)
    p.add("fast-inserter", *defense.SOURCE_IN, drop="south", replace=True)

    # The east line leaves the assembler south along x=2 (y -18..-15), then east along y=-14.
    line = [(2, -17), (2, -16), (2, -15)] + [(x, -14) for x in range(3, 13)]
    if not chest_off(line, ("west", "south"), AMMO):
        p.problems.append("no free ground beside the first belts of the ammo line")

    # One more plate inserter into the magazine assembler: the fast inserter alone moves ~138
    # plates/min, the machine 2 uses 180 at full speed (45 magazines/min); ammo-piercing takes
    # up to 30 of them off the east line (2026-12-20).
    p.add("inserter", defense.SOURCE_IN[0] + 1, defense.SOURCE_IN[1], drop="south")

    # Piercing rounds: plans/ammo-piercing.json (agent/defense.py) has its own depot chest on its
    # two machines. Before it existed, a second output inserter on the east piercing assembler of
    # defense-5-piercing filled a chest here by hand-fed steel and copper.
    return p, depots


def save_depot():
    p, depots = depot_plan()
    if p.problems:
        print("ammo-depot: cannot lay this out:\n  " + "\n  ".join(p.problems))
        return None
    path = p.save(depots=depots)   # one atomic write
    print(path, len(p.entities), "entities:", p.bill())
    for item, d in depots.items():
        print(f"  {item}: chest {tuple(d['chest'])}, haulers stand at {tuple(d['stand'])}")
    return path


# --- need: how much piercing to make --------------------------------------------------------

NEED_LUA = r'''
local f, s = game.forces.player, game.surfaces[1]
local out = {kills = {}, enemy = {}, flow = {}}
local ks = f.get_kill_count_statistics(s)
local pi = defines.flow_precision_index.one_hour
for name, _ in pairs(ks.input_counts) do
  local n = ks.get_flow_count{name = name, category = "input", precision_index = pi, count = true}
  local p = prototypes.entity[name]
  if n > 0 and p and (p.type == "unit" or p.type == "turret" or p.type == "unit-spawner") then
    out.kills[name] = n
    local r = p.resistances and p.resistances.physical or {}
    out.enemy[name] = {hp = p.get_max_health(), dec = r.decrease or 0, pct = r.percent or 0}
  end
end
local st = f.get_item_production_statistics(s)
for _, n in pairs({"firearm-magazine", "piercing-rounds-magazine"}) do
  for _, w in pairs({"ten_minutes", "one_hour"}) do
    local p = defines.flow_precision_index[w]
    out.flow[n .. ":made:" .. w] = st.get_flow_count{name = n, category = "input", precision_index = p, count = true}
    out.flow[n .. ":used:" .. w] = st.get_flow_count{name = n, category = "output", precision_index = p, count = true}
  end
end
out.mod = {bullet = f.get_ammo_damage_modifier("bullet"), turret = f.get_turret_attack_modifier("gun-turret")}
rcon.print(helpers.table_to_json(out))
'''
MARGIN = 1.5          # piercing made = this times the turrets' use (in piercing rounds)
PER_MACHINE = 15.0    # piercing rounds a minute from one assembling machine 2 (6 s for 2, speed 0.75)


def hit(dmg, dec, pct):
    """Damage one round does after the target's flat and percent resistance (the game's rule)."""
    return ((dmg - dec) if dmg > dec else 1 / (2 + dec - dmg)) * (1 - pct)


def need(raw=None, rows=None):
    """The turrets' magazine use over the last hour, what it is in piercing rounds at the kill
    mix of the last hour, and the piercing production MARGIN times that takes.
    Turret use = yellow magazines used - piercing rounds made (each craft turns 2 into 2) +
    piercing used (military packs use piercing too: counted, a margin)."""
    raw = raw or json.loads(rcon.lua(NEED_LUA).strip())
    mod = raw.get("mod") or {}
    boost = (1 + mod.get("bullet", 0)) * (1 + mod.get("turret", 0))
    f = raw["flow"]
    yellow_h = f[f"{AMMO}:used:one_hour"] - f[f"{PIERCING}:made:one_hour"]
    pierce_h = f[f"{PIERCING}:used:one_hour"]
    kills = raw.get("kills") if isinstance(raw.get("kills"), dict) else {}
    enemy = raw.get("enemy") if isinstance(raw.get("enemy"), dict) else {}
    rounds = {AMMO: 0.0, PIERCING: 0.0}
    for name, n in kills.items():
        e = enemy.get(name)
        if not e:
            continue
        for item in rounds:
            rounds[item] += n * math.ceil(e["hp"] / hit(DAMAGE[item] * boost, e["dec"], e["pct"]))
    ratio = rounds[AMMO] / rounds[PIERCING] if rounds[PIERCING] else DAMAGE[PIERCING] / DAMAGE[AMMO]
    in_piercing = yellow_h / ratio + pierce_h
    target = MARGIN * in_piercing / 60
    out = {"yellow_per_hour": yellow_h, "piercing_used_per_hour": pierce_h, "kills": kills, "ratio": ratio,
           "piercing_per_hour": in_piercing, "target_per_min": target,
           "machines": math.ceil(target / PER_MACHINE - 1e-9),
           "made_per_min": f[f"{PIERCING}:made:ten_minutes"] / 10, "flow": f}
    if rows is not None:
        regions = {}
        for r in rows:
            d = math.hypot(r["x"], r["y"])
            sector = ["E", "NE", "N", "NW", "W", "SW", "S", "SE"][int(((math.degrees(math.atan2(-r["y"], r["x"])) + 382.5) % 360) // 45)]
            band = "<150" if d < 150 else "150-350" if d < 350 else "350+"
            g = regions.setdefault(f"{sector} {band}", {"turrets": 0, "use": 0.0, "dry": 0})
            g["turrets"] += 1
            g["use"] += r["use"] * 60
            g["dry"] += r["mags"] == 0
        out["regions"] = dict(sorted(regions.items(), key=lambda kv: -kv[1]["use"]))
    return out


NEED_FILE = RUNTIME / "quartermaster-need.json"   # read by agent/defense.py turret_ammo()
NEED_EVERY = 600     # seconds between two readings in the director's tick


def save_need(n, obs):
    """Write the reading with the piercing rounds the depot chests hold now."""
    stock = sum(obs["probe"].get(tuple(d["chest"]), {}).get("items", {}).get(PIERCING, 0)
                for d in depot_chests().get(PIERCING, []))
    keep = {k: v for k, v in n.items() if k not in ("flow", "regions")}
    NEED_FILE.write_text(json.dumps({**keep, "stock": stock, "time": time.time()}) + "\n", encoding="utf-8")


def print_need(n):
    print(f"turret magazines last hour: {n['yellow_per_hour']:.0f} yellow (used {n['flow'][AMMO + ':used:one_hour']:.0f}, "
          f"of them {n['flow'][PIERCING + ':made:one_hour']:.0f} into piercing) + {n['piercing_used_per_hour']:.0f} piercing")
    print("kills last hour: " + ", ".join(f"{k} {v:.0f}" for k, v in sorted(n["kills"].items(), key=lambda kv: -kv[1])))
    print(f"one piercing magazine does the work of {n['ratio']:.2f} yellow at this mix (rounds to kill, bonuses in)")
    print(f"use in piercing: {n['piercing_per_hour']:.0f}/h = {n['piercing_per_hour'] / 60:.1f}/min; x{MARGIN} = "
          f"{n['target_per_min']:.1f}/min -> {n['machines']} assembling machine 2 ({PER_MACHINE:.0f}/min each)")
    print(f"piercing made now: {n['made_per_min']:.1f}/min (last 10 min)")
    if n.get("regions"):
        print("use by region (magazines/h, sampled per turret):")
        for k, g in n["regions"].items():
            if g["use"] >= 1 or g["dry"]:
                print(f"  {k:12} {g['turrets']:4} turrets {g['use']:6.0f}/h  dry {g['dry']}")


# --- consolidation -------------------------------------------------------------------------

def consolidate(rows):
    """Loose (hauled or unfed) turrets that FED_NEAR line- or chest-fed turrets now cover,
    and those that a planned fed group will cover once it stands."""
    fed = [(r["x"], r["y"]) for r in rows if r["supply"] in ("line", "chest")]
    standing = {(r["x"], r["y"]) for r in rows}
    later = {}
    for path in sorted(PLANS.glob("defense-*.json")):
        if path.stem.startswith(("defense-0", "defense-auto", "defense-ring-")):  # hauled, not fed groups
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] == "gun-turret" and (e["x"], e["y"]) not in standing:
                later.setdefault(path.stem, []).append((e["x"], e["y"]))
    now, wait = [], []
    for r in rows:
        if r["supply"] in ("line", "chest"):
            continue
        near = [f for f in fed if math.dist(f, (r["x"], r["y"])) <= COVER]
        if len(near) >= FED_NEAR:
            now.append((r, near))
            continue
        for plan, spots in later.items():
            near = [f for f in spots if math.dist(f, (r["x"], r["y"])) <= COVER]
            if len(near) >= FED_NEAR:
                wait.append((r, plan))
                break
    return now, wait


# --- output --------------------------------------------------------------------------------

def fmt_left(m):
    if m == math.inf:
        return "idle"
    return f"{m:.0f} min" if m < 600 else f"{m / 60:.0f} h"


def print_status(obs, rows):
    a = obs["area"]
    print(f"tick {obs['tick']}  {len(rows)} turrets in {a[0]}..{a[1]} "
          f"({a[1][0] - a[0][0]}x{a[1][1] - a[0][1]} tiles, {obs['seconds']:.2f} s)")
    print(f"{'turret':12} {'plan':20} {'mags':>5} {'hp':>4}  {'supply':28} {'use/h':>6}  left")
    for r in rows:
        items = "+".join(f"{n}{'p' if k == PIERCING else ''}" for k, n in r["items"].items()) or "0"
        sup = r["supply"] + (f" ({r['detail']})" if r["detail"] else "")
        print(f"({r['x']:g},{r['y']:g})".ljust(12), r["plan"][:20].ljust(20), items.rjust(5),
              f"{r['hp'] * 100:3.0f}%", " " + sup[:28].ljust(28), f"{r['use'] * 60:6.1f}", " " + fmt_left(r["left"]),
              "" if "samples" in r["how"] else "*")
    by = {}
    for r in rows:
        by[r["supply"]] = by.get(r["supply"], 0) + 1
    st = obs["stats"]
    print("supply: " + ", ".join(f"{k} {v}" for k, v in sorted(by.items())) +
          f"; magazines in turrets {sum(r['mags'] for r in rows)}")
    print(f"magazines made/used: last 10 min {st.get(AMMO + ':made:ten_minutes', 0):.0f}/"
          f"{st.get(AMMO + ':used:ten_minutes', 0):.0f}, last hour {st.get(AMMO + ':made:one_hour', 0):.0f}/"
          f"{st.get(AMMO + ':used:one_hour', 0):.0f}; piercing last hour "
          f"{st.get(PIERCING + ':made:one_hour', 0):.0f}/{st.get(PIERCING + ':used:one_hour', 0):.0f}")
    src = obs["probe"].get(SOURCE)
    out = obs["probe"].get(SOURCE_OUT)
    if src:
        print(f"magazine assembler: {src['status']}" + (f", output inserter {out['status']}" if out else "")
              + (" (the line is full and waiting)" if out and out["status"] == "waiting_for_space_in_destination" else ""))
    else:
        print("magazine assembler: not standing")
    for item, ds in depot_chests().items():
        for d in ds:
            p = obs["probe"].get(tuple(d["chest"]))
            print(f"depot {item}: " + (f"{p['items'].get(item, 0)} at {tuple(d['chest'])}" if p
                                       else f"planned at {tuple(d['chest'])}, not built"))
    carried = [w for w in obs["workers"] if w["ammo"] or w["piercing"]]
    if carried:
        print("carried: " + ", ".join(f"{w['name']} {w['ammo']}" + (f"+{w['piercing']}p" if w["piercing"] else "")
                                      for w in carried))
    chests = [c for c in obs["chests"]]
    if chests:
        print("chests with magazines: " + ", ".join(
            f"({c['x']:g},{c['y']:g}) {c['items'].get(AMMO, 0)}" + (f"+{c['items'][PIERCING]}p" if PIERCING in c["items"] else "")
            for c in chests))
    low = [r for r in rows if (r["left"] < LOW_MINUTES or r["mags"] < 3) and not (r["supply"] == "line" and r["detail"] != "belt 0")]
    if low:
        print("LOW: " + ", ".join(f"({r['x']:g},{r['y']:g}) {r['mags']} mags, {fmt_left(r['left'])}, {r['supply']}" for r in low))
    print("* = rate from the last hour's force total shared by damage dealt (under 10 min of samples)")


def print_plan(obs, rows):
    loops, src, craft, notes = routes(rows, obs)
    st = obs["stats"]
    used_h = st.get(AMMO + ":used:one_hour", 0)
    fed = sum(1 for r in rows if r["supply"] in ("line", "chest"))
    loose = [r for r in rows if r["supply"] not in ("line", "chest")]
    print("Supply scheme")
    print(f"  turrets {len(rows)}: fed by a line or chest {fed}, need a hauler {len(loose)}")
    print(f"  magazine use last hour {used_h:.0f} (= {used_h * 4:.0f} iron/h); the assembler can make about "
          "750/h (one inserter of plates, ~50/min = 12.5 magazines/min)")
    print("  1. haulers now: a loop from the live turret list, no iron spent on belts or poles")
    print("  2. ammo-depot: a 200-magazine chest off the line beside the assembler, the haulers' source")
    print("  3. loose turrets go once a belt-fed group covers them (bin/quartermaster consolidate)")
    for n in notes:
        print("  note: " + n)
    for loop in loops:
        n = sum(len(g) for _, g in loop["route"])
        print(f"\n{loop['name']}: {n} turrets in {len(loop['route'])} stops, loop {loop['seconds']:.0f} s "
              f"(+wait to {LOOP_MIN} s), takes {loop['take']}, about {loop['use']:.1f} magazines used per loop"
              + (f", crafts {loop['craft']}" if loop["craft"] else ""))
        for (cx, cy), g in loop["route"]:
            print(f"  ({cx:.0f},{cy:.0f}) " + ", ".join(
                f"({u['x']:g},{u['y']:g}) {u['mags']}->{u['target']} [{fmt_left(u['left'])}]" for u in g))
    return loops, src, craft


DRY_LUA = r'''
local C = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local out = {}
for i, c in ipairs(C) do
  local r = {i = i, type = c.type}
  if c.type == "feed" then
    r.found = s.count_entities_filtered{name = c.entity, force = f, position = {c.x, c.y}, radius = c.radius}
  elseif c.type == "take" or c.type == "store" then
    local e = s.find_entities_filtered{position = {c.x, c.y}, force = f, limit = 1}[1]
    r.found = e and e.name or ""
    if e then r.has = e.get_item_count(c.item) end
  elseif c.type == "walk" then
    r.found = s.count_entities_filtered{position = {c.x, c.y}, collision_mask = "player"}
  end
  out[#out + 1] = r
end
rcon.print(helpers.table_to_json(out))
'''


def dry(path=OUT):
    """Check a hauler job against the game without running it: every chest it uses stands,
    every feed finds its turrets, every hauled turret is in exactly one feed; length and time."""
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    obs = observe()
    rows = assess(obs, load_history())
    loose = {(r["x"], r["y"]) for r in rows if r["supply"] not in ("line", "chest")}
    fed = {}
    for name, spec in entries.items():
        cmds = spec["job"]
        got = json.loads(rcon.lua(DRY_LUA % json.dumps(cmds)).strip())
        bad = []
        for c, r in zip(cmds, got):
            if c["type"] == "feed":
                inside = [t for t in loose if math.dist(t, (c["x"], c["y"])) <= c["radius"]]
                for t in inside:
                    fed.setdefault(t, {})[c["item"]] = fed.get(t, {}).get(c["item"], 0) + 1
                if r["found"] != len(inside) or not r["found"]:
                    bad.append(f"feed at ({c['x']},{c['y']}) r {c['radius']}: {r['found']} turrets in the game, {len(inside)} loose")
            elif c["type"] in ("take", "store"):
                if not r["found"] and not c.get("skip"):
                    bad.append(f"{c['type']} at ({c['x']},{c['y']}): nothing stands there")
                elif not r["found"]:
                    bad.append(f"{c['type']} at ({c['x']},{c['y']}): not built yet (skipped)")
            elif c["type"] == "walk" and r["found"]:
                bad.append(f"walk to ({c['x']},{c['y']}): the spot is taken (the radius {c.get('radius')} lets it stop beside)")
        walks = [(c["x"], c["y"]) for c in cmds if c["type"] == "walk"]
        length = sum(math.dist(a, b) for a, b in zip(walks, walks[1:] + walks[:1]))
        wait = sum(c["ticks"] for c in cmds if c["type"] == "wait") / 60
        print(f"{name}: {len(cmds)} commands, walk {length:.0f} tiles straight (~{length * DETOUR / SPEED:.0f} s), "
              f"wait {wait:.0f} s")
        for b in bad:
            print("  " + b)
    missing = loose - set(fed)
    twice = [t for t, n in fed.items() if max(n.values()) > 1]
    print(f"hauled turrets: {len(loose)}; in a feed: {len(fed)}"
          + (f"; NOT covered: {sorted(missing)}" if missing else "") + (f"; fed twice: {twice}" if twice else ""))


def main():
    args = sys.argv[1:] or ["status"]
    cmd = args[0]
    if cmd == "depot":
        save_depot()
        return
    obs = observe()
    history = record(obs, load_history())
    rows = assess(obs, history)
    if cmd == "status":
        print_status(obs, rows)
    elif cmd == "need":
        n = need(rows=rows)
        save_need(n, obs)
        print_need(n)
    elif cmd == "plan":
        print_plan(obs, rows)
    elif cmd == "job":
        loops, src, craft = print_plan(obs, rows)
        entries = roster_entries(loops, src, craft, piercing_ready(src))
        OUT.write_text(json.dumps(entries, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"\nwrote {OUT} ({', '.join(entries)}); merge into config/roster.json (from the repo root):")
        print("  " + merge_command())
    elif cmd == "consolidate":
        now, wait = consolidate(rows)
        if not now and not wait:
            print("no loose turret is covered by a fed group yet")
        for r, near in now:
            x, y = r["x"], r["y"]
            print(f"pick up ({x:g},{y:g}) [{r['plan']}]: fed turrets at " + ", ".join(f"({a:g},{b:g})" for a, b in near))
            print(f"  1. take it out of plans/{r['plan']}.json   2. bin/build scrap {x - 1:g} {y - 1:g} {x + 1:g} {y + 1:g} --turrets"
                  " (--turrets: build.py patch in the quartermaster report; scrap spares turrets today)")
        for r, plan in wait:
            x, y = r["x"], r["y"]
            print(f"later ({x:g},{y:g}) [{r['plan']}]: once {plan} stands; then plans/{r['plan']}.json "
                  f"without it and bin/build scrap {x - 1:g} {y - 1:g} {x + 1:g} {y + 1:g} --turrets")
    elif cmd == "dry":
        dry(args[1] if len(args) > 1 else OUT)
    elif cmd == "tick":
        print(json.dumps(tick({}, obs=obs, rows=rows), ensure_ascii=False, indent=1))
    else:
        sys.exit(__doc__)


LOG = RUNTIME / "logs" / "director.log"
UNSERVED = RUNTIME / "quartermaster-unserved.json"
BENCH_REPEAT = 2      # the same stop this many times in BENCH_WINDOW: the hauler leaves
BENCH_WINDOW = 600    # seconds of director.log looked at
BENCH_FOR = 3600      # seconds a benched hauler stays off the roster before its loop is tried again


def failures(text, now_s, window=BENCH_WINDOW):
    """{hauler: (error, count)} of the latest repeated stop of each hauler in the director
    log text ("HH:MM:SS NAME stopped (ERROR); restarting the job") within `window` seconds of
    `now_s` (seconds since midnight)."""
    import re
    seen = {}
    for line in text.splitlines():
        m = re.match(r"(\d\d):(\d\d):(\d\d) (\S+) stopped \((.*)\); restarting the job", line)
        if not m or m[4] not in HAULERS:
            continue
        age = (now_s - (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]))) % 86400
        if age > window:
            continue
        err = m[5]
        last = seen.get(m[4])
        seen[m[4]] = (err, last[1] + 1 if last and last[0] == err else 1)
    return seen


def bench(state, loops, now=None, text=None):
    """No hauler sits in a restart loop: one whose job stopped BENCH_REPEAT times the same way
    leaves the roster (the director then has it hand in and leave) for BENCH_FOR seconds, and
    the turrets of its loop are written to runtime/quartermaster-unserved.json for belt or chest
    supply (bin/defense site, defence v2). Returns (loops still hauled, notes)."""
    now = now or time.time()
    benched = state.setdefault("qm_benched", {})
    if text is None:
        try:
            with open(LOG, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 400_000))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            text = ""
    lt = time.localtime(now)
    for name, (err, n) in failures(text, lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec).items():
        if n >= BENCH_REPEAT and name not in benched:
            benched[name] = {"error": err, "since": now}
    for name in [n for n, b in benched.items() if now - b["since"] > BENCH_FOR]:
        del benched[name]
    keep, notes, unserved = [], [], []
    for lp in loops:
        if lp["name"] in benched:
            ts = [(u["x"], u["y"]) for _, g in lp["route"] for u in g]
            unserved += ts
            notes.append(f"{lp['name']} left the roster ({benched[lp['name']]['error']}, {BENCH_REPEAT}x): "
                         f"{len(ts)} turrets need belt or chest supply (bin/defense site)")
        else:
            keep.append(lp)
    try:
        UNSERVED.write_text(json.dumps({"time": int(now), "benched": benched, "turrets": unserved}, ensure_ascii=False) + "\n",
                            encoding="utf-8")
    except OSError:
        pass
    return keep, notes


def tick(state, obs=None, rows=None):
    """For the director, once a minute: sample the turrets (rates), warn about low ones, and
    return new roster entries when the set of hauled turrets or the source changed.
    Returns {"warn": [{"at", "text"}], "roster": {...} or None}."""
    if obs is None:
        obs = observe()
        rows = assess(obs, record(obs, load_history()))
    warn = [{"at": key(r), "text": f"turret ({r['x']:g},{r['y']:g}) {r['mags']} magazines, {fmt_left(r['left'])} left, "
                                   f"supply {r['supply']}"}
            for r in rows if (r["left"] < LOW_MINUTES or r["mags"] < 3) and not (r["supply"] == "line" and r["detail"] != "belt 0")]
    routes.latched = bool(state.get("qm_pierce"))
    routes.prev = state.get("qm_src")
    loops, src, craft, _ = routes(rows, obs)
    state["qm_src"] = {k: list(v["chest"]) for k, v in src.items()}
    loops, benched = bench(state, loops)
    warn += [{"at": "bench:" + n.split(" ")[0], "text": n} for n in benched]
    pierce = piercing_ready(src, bool(state.get("qm_pierce")))
    state["qm_pierce"] = pierce
    # A loop's load follows the turrets' need (take = shortfall + use): when it doubles or
    # halves, the job is written again, so a loop that was quiet carries enough once attacked.
    shape = json.dumps([sorted((u["x"], u["y"]) for _, g in lp["route"] for u in g) for lp in loops] +
                       [[round(math.log2(lp["take"] + 1)) for lp in loops]] +
                       [list(src[AMMO]["chest"]), list(src.get(PIERCING, {}).get("chest", ())), craft, pierce])
    if time.time() - state.get("qm_need_t", 0) > NEED_EVERY:
        state["qm_need_t"] = time.time()
        try:
            save_need(need(), obs)
        except Exception as e:   # a reading is for the generators; the ammunition goes on without it
            warn.append({"at": "need", "text": f"quartermaster need failed: {e}"})
    out = {"warn": warn, "roster": None}
    if shape != state.get("qm_shape"):
        state["qm_shape"] = shape
        entries = roster_entries(loops, src, craft, pierce)
        OUT.write_text(json.dumps(entries, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        out["roster"] = entries
    return out
