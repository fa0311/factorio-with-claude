"""Audit: what the system says, checked against the game (docs/audit.md).

  bin/audit              one round now: print the findings, write runtime/audit.json and a
                         Japanese line to runtime/logs/audit.log
  bin/audit run [MIN]    a round every MIN minutes (default 12), for its own tmux window
  bin/audit show         the last round from runtime/audit.json
  bin/audit numbers      module-level fixed numbers in agent/*.py, classified (physics / timing /
                         layout / should scale), worst offenders per owner

Read-only. RCON calls are bounded: the generator network around the plants' box, the labs'
box, production statistics, one entity lookup per depot chest, game.tick twice. Nothing in the
game, config/ or plans/ is changed; the only files written are runtime/audit.json and
runtime/logs/audit.log. Serious findings are marked `serious`; the operator's agent sends them
on (the loop does not talk to anyone).

Every finding: id, level (serious / warn / info), what, evidence, owner (by file), fix,
first_seen, new (first round it appears).
"""
import json
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from .paths import ROOT, RUNTIME, write_atomic

OUT = RUNTIME / "audit.json"
LOG = RUNTIME / "logs" / "audit.log"
AGENT = ROOT / "agent"

# Thresholds. The checks compare two readings of one thing, so they are shares, not amounts;
# the times are the operator's own rules (CLAUDE.md, the audit task).
EVERY_MIN = 12
UPS_SERIOUS = 55.0        # CLAUDE.md task: server below this is serious
UPS_WINDOW = 20           # seconds between the two game.tick reads
MISMATCH = 0.25           # two readings of one rate that differ by more than this share
HEAD_STUCK_S = 600        # the queue head without progress
ATTENTION_OLD_S = 1200    # attention items older than this
WORKER_ERR_S = 60         # idle worker with an error
IDLE_S = 120              # "nobody building" (CLAUDE.md: more than two minutes)
IDLE_SERIOUS_S = 900
BLOCKED_SHARE = 0.4       # of all drills blocked, or furnaces without fuel: production is stopping
NOFUEL_SHARE = 0.2

OWNERS = {  # file stem -> owner (the audit task's list)
    "director": "builders", "handin": "builders", "build": "builders",
    "expand": "east iron", "defense": "defence", "perimeter": "defence", "quartermaster": "defence",
    "robots": "robots", "schedule": "scheduler", "autopilot": "scheduler", "power2": "power", "power": "power",
    "mining": "base mines", "copper": "copper", "smelting": "copper", "steel": "steel",
    "late": "purple/rocket", "rocket": "purple/rocket", "garrison": "military", "assault": "military",
    "arsenal": "military", "explore": "military", "scout": "military",
    "census": "operator (census)", "status": "operator (status)", "world": "operator (world.db sync)",
    "guards": "operator (guards)", "attention": "operator",
}
PLAN_OWNERS = [  # plan name prefix -> owner
    ("defense-", "defence"), ("radar-", "defence"), ("coal-nw-guard", "defence"), ("ammo-", "defence"),
    ("robots", "robots"), ("x-", "east iron"), ("east-", "east iron"), ("power", "power"),
    ("mine-", "base mines"), ("coal-", "base mines"), ("iron-", "base mines"), ("copper", "copper"),
    ("steel", "steel"), ("late", "purple/rocket"), ("rocket", "purple/rocket"), ("purple", "purple/rocket"),
    ("blue-", "blue"), ("oil", "oil"), ("v2-", "scale"), ("mall", "builders"), ("returns", "builders"),
]


def plan_owner(name):
    return next((o for p, o in PLAN_OWNERS if name.startswith(p)), "operator")


def finding(fid, level, what, evidence, owner, fix):
    return {"id": fid, "level": level, "what": what, "evidence": evidence, "owner": owner, "fix": fix}


def off(a, b, share=MISMATCH, floor=0.0):
    """True when two readings differ by more than `share` of the larger and more than `floor`."""
    big = max(abs(a), abs(b))
    return abs(a - b) > floor and big > 0 and abs(a - b) / big > share


# --- the game (bounded reads) -------------------------------------------------------------

LIVE = r'''
local s, f = game.surfaces[1], game.forces.player
local GEN, LAB, DEPOTS = %s, %s, %s
local out = {tick = game.tick, consumed_kw = 0, produced_kw = 0, gen_cap_kw = 0, labs = {}, items = {}, depot = {}}
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local nets, first = {}, {}
for _, g in pairs(s.find_entities_filtered{area = GEN, type = "generator", force = f}) do
  local id = g.electric_network_id
  if id then nets[id] = (nets[id] or 0) + g.prototype.get_max_power_output() * 60 / 1000; first[id] = first[id] or g end
  local k = "generator:" .. (names[g.status] or "?")
  out.plant = out.plant or {}
  out.plant[k] = (out.plant[k] or 0) + 1
end
for _, b in pairs(s.find_entities_filtered{area = GEN, type = "boiler", force = f}) do
  local k = "boiler:" .. (names[b.status] or "?")
  out.plant = out.plant or {}
  out.plant[k] = (out.plant[k] or 0) + 1
end
local main, cap = nil, 0
for id, c in pairs(nets) do if c > cap then main, cap = id, c end end
out.gen_cap_kw = cap
if main then
  for _, q in pairs(s.find_entities_filtered{position = first[main].position, radius = 16, type = "electric-pole", force = f}) do
    if q.electric_network_id == main then
      local st = q.electric_network_statistics
      local P = defines.flow_precision_index.one_minute
      for n in pairs(st.input_counts) do out.consumed_kw = out.consumed_kw + st.get_flow_count{name = n, category = "input", precision_index = P} * 60 / 1000 end
      for n in pairs(st.output_counts) do out.produced_kw = out.produced_kw + st.get_flow_count{name = n, category = "output", precision_index = P} * 60 / 1000 end
      break
    end
  end
end
out.ghosts = {}
for _, g in pairs(s.find_entities_filtered{area = GEN, type = "entity-ghost", force = f}) do
  out.ghosts[g.ghost_name] = (out.ghosts[g.ghost_name] or 0) + 1
end
if LAB then
  for _, l in pairs(s.find_entities_filtered{area = LAB, type = "lab", force = f}) do
    local k = names[l.status] or "?"
    out.labs[k] = (out.labs[k] or 0) + 1
  end
end
local st = f.get_item_production_statistics(s)
local P = defines.flow_precision_index.ten_minutes
for _, n in pairs({"automation-science-pack", "logistic-science-pack", "chemical-science-pack", "iron-plate", "copper-plate", "steel-plate", "coal"}) do
  out.items[n] = {made = st.get_flow_count{name = n, category = "input", precision_index = P},
                  used = st.get_flow_count{name = n, category = "output", precision_index = P}}
end
for _, p in pairs(DEPOTS) do
  for _, c in pairs(s.find_entities_filtered{position = p, type = {"container", "logistic-container"}, force = f, limit = 1}) do
    local inv = c.get_inventory(defines.inventory.chest)
    if inv then for _, it in pairs(inv.get_contents()) do out.depot[it.name] = (out.depot[it.name] or 0) + it.count end end
  end
end
out.research = f.current_research and f.current_research.name or "-"
rcon.print(helpers.table_to_json(out))
'''


def _box(rows, pad, side=4000):
    if not rows:
        return None
    xs, ys = [r[0] for r in rows], [r[1] for r in rows]
    x1, y1, x2, y2 = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    if x2 - x1 > side or y2 - y1 > side:   # never an unbounded search
        return None
    return [[x1, y1], [x2, y2]]


def _lua_box(b):
    return "nil" if b is None else "{{%g, %g}, {%g, %g}}" % (b[0][0], b[0][1], b[1][0], b[1][1])


def live():
    """One bounded RCON read of the facts the status lines claim."""
    import sqlite3
    from . import rcon
    db = sqlite3.connect(f"file:{RUNTIME / 'world.db'}?mode=ro", uri=True)
    try:
        gens = db.execute("select x, y from machine where type = 'generator'").fetchall()
        labs = db.execute("select x, y from machine where type = 'lab'").fetchall()
    finally:
        db.close()
    depots = [d["chest"] for d in json.loads((ROOT / "config" / "depots.json").read_text(encoding="utf-8"))]
    lua_depots = "{" + ",".join("{%g, %g}" % (x, y) for x, y in depots) + "}"
    code = LIVE % (_lua_box(_box(gens, 20)) or "{{0,0},{0,0}}", _lua_box(_box(labs, 5)), lua_depots)
    return json.loads(rcon.lua(code))


def ups(seconds=UPS_WINDOW):
    from . import rcon
    a, t1 = int(rcon.lua("rcon.print(game.tick)")), time.time()
    time.sleep(seconds)
    b, t2 = int(rcon.lua("rcon.print(game.tick)")), time.time()
    return (b - a) / (t2 - t1)


def connected_names():
    from . import rcon
    out = rcon.lua("local t = {} for _, p in pairs(game.connected_players) do t[#t + 1] = p.name end "
                   "rcon.print(helpers.table_to_json(t))")
    return json.loads(out or "[]")


# --- judges (pure: tested offline) --------------------------------------------------------

def judge_ups(value):
    if value is None:
        return []
    if value < UPS_SERIOUS:
        return [finding("ups", "serious", f"server at {value:.1f} UPS", f"game.tick delta over {UPS_WINDOW} s",
                        "operator", "bin/status BUILD line (limit/UPS); look for a large RCON caller in the logs")]
    if value < 58:
        return [finding("ups", "warn", f"server at {value:.1f} UPS", f"game.tick delta over {UPS_WINDOW} s", "operator",
                        "watch it; the director, garrison and assault stop recruiting below 57")]
    return []


def judge_power(status, game):
    out = []
    said = status["power"]["used_mw"]
    real = game["consumed_kw"] / 1000
    if off(said, real, floor=1.0):
        out.append(finding("power-used", "warn", f"bin/status POWER says {said} MW used, the game {real:.1f} MW",
                           "status: world.rate('power:used_kw', 600) (10-min mean of 5-s samples); game: main generator "
                           "network, consumers over one minute", "scheduler (agent/schedule.py income)",
                           "a 10-minute mean of samples follows a change late (and mixes in samples taken before a fix); "
                           "use the last minute: world.rate('power:used_kw', 60) in schedule.income, like guards.py does"))
    cap = status["power"]["capacity_mw"]
    if game["gen_cap_kw"] and off(cap, game["gen_cap_kw"] / 1000, share=0.1):
        out.append(finding("power-capacity", "warn", f"bin/status says {cap} MW capacity, the game's main network {game['gen_cap_kw'] / 1000:.1f} MW",
                           "generator max output on the main network", "operator (world.db sync)", "bin/world sync; check world.py POWER block"))
    plant = game.get("plant") or {}
    gens = sum(v for k, v in plant.items() if k.startswith("generator:"))
    dry = plant.get("generator:no_input_fluid", 0)
    if gens and dry / gens > 0.5 and game["consumed_kw"] < 0.1 * (game["gen_cap_kw"] or 1):
        out.append(finding("power-dead", "serious", f"{dry} of {gens} steam engines have no steam: the grid gives {game['consumed_kw'] / 1000:.1f} MW",
                           "boilers: " + ", ".join(f"{k[7:]} {v}" for k, v in sorted(plant.items()) if k.startswith("boiler:")),
                           "power", "coal to the boilers by hand-carry (the coal drills need the power they feed); then a burner/solar start-up reserve"))
    starved = game["labs"].get("low_power", 0) + game["labs"].get("no_power", 0)
    if gens and starved and dry / gens > 0.3 and not any(f["id"] == "power-dead" for f in out):
        nofuel = plant.get("boiler:no_fuel", 0)
        out.append(finding("power-fuel", "warn", f"machines lack power ({starved} labs low/no power) while {dry} of {gens} steam engines stand without steam",
                           f"boilers without fuel: {nofuel} of {sum(v for k, v in plant.items() if k.startswith('boiler:'))}; grid gives {game['consumed_kw'] / 1000:.1f} of {game['gen_cap_kw'] / 1000:.1f} MW",
                           "power / base mines (coal)", "coal to the boilers: the plants are fuel-bound, not capacity-bound"))
    ghosts = game.get("ghosts") or {}
    if ghosts:
        out.append(finding("plant-ghosts", "serious" if any(k in ghosts for k in ("steam-engine", "boiler", "pipe", "offshore-pump")) else "warn",
                           "ghosts stand in the power plants' box: " + ", ".join(f"{n} {k}" for k, n in sorted(ghosts.items())),
                           "entity-ghost in the generators' bounding box: destroyed entities nobody rebuilt; bin/lint reports them as 'occupied'",
                           "builders (build.py placement) / power", "revive or remove a ghost of the same entity before placing; then the director repairs the plan"))
    if game["produced_kw"] and game["consumed_kw"] > 0.95 * game["produced_kw"] and game["gen_cap_kw"] and game["produced_kw"] > 0.9 * game["gen_cap_kw"]:
        out.append(finding("power-short", "serious", f"the plants give {game['produced_kw'] / 1000:.1f} of {game['gen_cap_kw'] / 1000:.1f} MW and it is all used",
                           "electric network statistics, one minute", "power", "bin/power status; queue more steam/solar (bin/power2)"))
    return out


def judge_science(status, game):
    out = []
    said = status["science"]["per_min"]
    real = min(game["items"][p]["used"] for p in ("automation-science-pack", "logistic-science-pack"))
    if off(said, real, floor=3):
        out.append(finding("science-rate", "info", f"bin/status SCIENCE {said}/min, game 10-min mean {real:.1f}/min",
                           "status uses the 5-min mean of one-minute samples; differences up to this size are noise when research changes",
                           "operator (status)", "none unless it persists over two rounds"))
    labs_said = status["science"]["labs"]
    w_said, n_said = labs_said.get("working", 0), sum(labs_said.values())
    w_real, n_real = game["labs"].get("working", 0), sum(game["labs"].values())
    if n_real != n_said or off(w_said, w_real, share=0.5, floor=4):
        out.append(finding("labs", "warn", f"status labs {w_said}/{n_said} working, game {w_real}/{n_real}",
                           "find_entities_filtered type=lab in the labs' box", "operator (world.db sync)", "bin/world sync"))
    if n_real and w_real / n_real < 0.5:
        missing = game["labs"].get("missing_science_packs", 0)
        out.append(finding("labs-idle", "warn", f"{n_real - w_real} of {n_real} labs idle ({missing} missing packs)",
                           f"science made/min: red {game['items']['automation-science-pack']['made']:.1f}, green {game['items']['logistic-science-pack']['made']:.1f}, "
                           f"blue {game['items']['chemical-science-pack']['made']:.1f}", "purple/rocket (pack rows) / scheduler",
                           "more pack rows, or fewer labs: the labs are built for more packs than are made"))
    return out


def judge_income(status, game):
    out = []
    for item, key in (("iron-plate", "iron"), ("copper-plate", "copper"), ("steel-plate", "steel")):
        said = status["income"].get(item, 0)
        real = (game["items"].get(item) or {}).get("made", 0)
        if off(said, real, floor=50 if key != "steel" else 15):
            out.append(finding(f"income-{key}", "warn", f"bin/status INCOME {key} {said}/min, game 10-min mean {real:.0f}/min",
                               "status: max(made over 2 min, 0.8 x design of supply plans)", "scheduler (agent/schedule.py income)",
                               "if status is higher: the design term counts mines that do not deliver; use the measured rate"))
    iron = game["items"]["iron-plate"]
    if iron["used"] > 1.25 * iron["made"] and iron["used"] - iron["made"] > 100:
        out.append(finding("iron-deficit", "warn", f"iron plates used {iron['used']:.0f}/min, made {iron['made']:.0f}/min",
                           "production statistics, 10 minutes", "base mines / east iron",
                           "the gap comes out of stock; see the census (blocked drills, furnaces without fuel)"))
    return out


def judge_depots(world_depot, game_depot, items=("iron-plate", "copper-plate", "steel-plate", "stone-brick", "electronic-circuit")):
    out = []
    for item in items:
        a, b = world_depot.get(item, 0), game_depot.get(item, 0)
        if off(a, b, share=0.5, floor=200):
            out.append(finding(f"depot-{item}", "warn", f"world.db says the depots hold {a} {item}, the game {b}",
                               "config/depots.json chests read one by one", "operator (world.db sync)",
                               "world.db stock is a scan; if it stays off, a depot chest is outside the scanned strips"))
    return out


def judge_census(census, now):
    if not census:
        return [finding("census-missing", "warn", "runtime/census.json missing", "-", "operator (census)", "bin/census now; bin/up")]
    out = []
    age = now - census.get("time", 0)
    if age > 600:
        out.append(finding("census-stale", "warn", f"census is {age / 60:.0f} min old", "runtime/census.json time",
                           "operator (census)", "the census window: bin/up"))
    dr, fu = Counter(), Counter()
    for r in census.get("drills", []):
        for k, v in r.items():
            if k not in ("region", "ore"):
                dr[k] += v
    for r in census.get("furnaces", []):
        for k, v in r.items():
            if k != "region":
                fu[k] += v
    nd, nf = sum(dr.values()), sum(fu.values())
    blocked = dr.get("waiting_for_space_in_destination", 0)
    worst = sorted(((r.get("waiting_for_space_in_destination", 0), r["region"], r["ore"]) for r in census.get("drills", [])), reverse=True)[:4]
    if nd and blocked / nd > BLOCKED_SHARE:
        out.append(finding("drills-blocked", "serious", f"{blocked} of {nd} drills blocked (output full)",
                           "census: " + ", ".join(f"{reg} {ore} {n}" for n, reg, ore in worst if n),
                           "base mines / copper / east iron (by region)",
                           "the ore is not taken: furnaces without fuel or belts ending in nothing; fix fuel first (bin/doctor)"))
    nofuel = fu.get("no_fuel", 0)
    fworst = sorted(((r.get("no_fuel", 0), r["region"]) for r in census.get("furnaces", [])), reverse=True)[:4]
    if nf and nofuel / nf > NOFUEL_SHARE:
        out.append(finding("furnaces-nofuel", "serious", f"{nofuel} of {nf} furnaces have no fuel",
                           "census: " + ", ".join(f"{reg} {n}" for n, reg in fworst if n),
                           "base mines / copper (coal lines)",
                           "coal delivery to those regions: bin/doctor"))
    return out


def judge_attention(items, census, now):
    out = []
    current = set(census.get("problems", [])) if census else set()
    stale_census = [i for i in items if i["source"] == "census" and current and i["text"] not in current]
    if stale_census:
        out.append(finding("census-clear", "warn", f"{len(stale_census)} census attention items no longer in census.json stay listed",
                           "census.tick calls attention.clear(SOURCE, prefix=\"\"): an empty prefix is falsy in attention.clear, so nothing is cleared",
                           "operator (census)", "agent/census.py tick: attention.clear(SOURCE) (no prefix) clears the whole source"))
    for i in items:
        age = now - i.get("since", now)
        if age > ATTENTION_OLD_S:
            src = i["source"]
            m = re.match(r"build:(\S+)", i["id"])
            owner = plan_owner(m[1]) if m else OWNERS.get(src, src)
            out.append(finding(f"attention:{src}:{i['id']}", "warn", f"attention item {age / 60:.0f} min old: {i['text'][:140]}",
                               f"runtime/attention.json since {time.strftime('%H:%M', time.localtime(i['since']))}",
                               owner, i.get("command") or "-"))
    return out


def judge_workers(crew_status, state, now):
    """Idle workers (nothing doing, nothing queued) with an error for more than WORKER_ERR_S."""
    seen = state.setdefault("worker_errors", {})
    current = {}
    out = []
    for name, w in crew_status.items():
        if w.get("error") and not w.get("doing") and not w.get("queued"):
            key = f"{name}|{w['error']}"
            current[key] = seen.get(key, now)
            if now - current[key] >= WORKER_ERR_S:
                out.append(finding(f"worker:{name}", "warn", f"worker idle with an error for {(now - current[key]) / 60:.0f} min: {w['error'][:100]}",
                                   f"crew.status at ({w.get('x', 0):.0f},{w.get('y', 0):.0f})", "builders (director/handin)",
                                   "the director should retire or re-task a worker whose last order failed"))
    state["worker_errors"] = current
    return out


def judge_building(status, state, now):
    b = status["build"]
    out = []
    if not b["teams"] and b["unbuilt_plans"]:
        since = state.setdefault("idle_since", now)
        if now - since > IDLE_S:
            out.append(finding("idle", "serious" if now - since > IDLE_SERIOUS_S else "warn",
                               f"nobody building for {(now - since) / 60:.0f} min with {b['unbuilt_plans']} plans unbuilt",
                               "; ".join((status.get("gates") or [])[:2] + (status.get("blocked") or [])[:2])[:300],
                               "builders / scheduler", "bin/status GATE lines: pin the plan that makes the gate item first"))
    else:
        state.pop("idle_since", None)
    head = (b.get("head") or [None])[0]
    if head:
        name, done = head.rsplit(" ", 1)
        prev = state.get("head")
        if prev and prev["name"] == name and prev["done"] == done:
            if now - prev["since"] > HEAD_STUCK_S:
                why = [x for x in (status.get("blocked") or []) + (status.get("gates") or []) if name in x]
                out.append(finding(f"head:{name}", "warn", f"queue head {name} at {done} for {(now - prev['since']) / 60:.0f} min",
                                   "; ".join(why)[:300] or "no GATE or BLOCKED line names it", plan_owner(name),
                                   f"bin/schedule queue; bin/build check plans/{name}.json --partial"))
        else:
            state["head"] = {"name": name, "done": done, "since": now}
    return out


def judge_health(status):
    h = status["health"]
    out = []
    hb = h.get("director_heartbeat_s")
    if hb is not None and hb > 180:
        out.append(finding("director-beat", "serious", f"director heartbeat {hb} s old", "runtime/director-heartbeat",
                           "builders (director)", "tail runtime/logs/director.log; restart the director window"))
    down = [n for n, ok in h["alive"].items() if ok is False]
    if down:
        out.append(finding("services", "serious", f"down: {', '.join(down)}", "pgrep", "operator", "bin/up"))
    return out


def judge_rollback(state, tick, crash_text, watchdog_lines, now):
    """The game tick went back (a server restart from an autosave), the last server log ended in a
    script error, the watchdog restarted the director during the last hour."""
    out = []
    last = state.get("tick")
    if tick is not None:
        if last and tick < last:
            lost = (last - tick) / 60
            m = re.search(r"Error while running event (\S+).*?\n(\S+:\d+: [^\n]+)", crash_text or "", re.S)
            out.append(finding(f"rollback:{last}", "serious", f"the game went back {lost / 60:.0f} min (tick {last} -> {tick}): the server restarted from an autosave",
                               (f"previous server log: {m[1]} {m[2]}" if m else "runtime/server/factorio-previous.log")[:300],
                               "owner of the module in the error (lua/modules/)", "fix the error, reload the module (bin/crew load NAME), check nothing else depends on the lost minutes"))
        state["tick"] = max(tick, 0)
    crashes = []
    for line in watchdog_lines:
        mm = re.match(r"(\d\d):(\d\d):(\d\d) restarted server", line)
        if mm:
            t = time.localtime(now)
            if ((t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec) - (int(mm[1]) * 3600 + int(mm[2]) * 60 + int(mm[3]))) % 86400 <= 3600:
                crashes.append(line[:8])
    if crashes:
        errs = re.findall(r"Error while running event (\S+)[^\n]*\n([^\n]+)\n(?:stack traceback:\n(?:\s*\[C\][^\n]*\n)?\s*([^\n]+))?", crash_text or "")
        where = "; ".join(sorted({f"{e} {m[:80]} at {at.strip()[:40]}" for e, m, at in errs}))
        out.append(finding(f"server-restart:{crashes[-1]}", "serious", f"the watchdog restarted the server {len(crashes)} times in the last hour ({', '.join(crashes)}): viewers were disconnected",
                           ("last crash: " + where if where else "runtime/server/factorio-previous.log")[:300],
                           "owner of the module in the error (lua/modules/)", "guard the failing handler (entity.valid, nil compares), reload the module"))
    recent = []
    for line in watchdog_lines:
        mm = re.match(r"(\d\d):(\d\d):(\d\d) restarted director", line)
        if mm:
            t = time.localtime(now)
            age = ((t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec) - (int(mm[1]) * 3600 + int(mm[2]) * 60 + int(mm[3]))) % 86400
            if age <= 3600:
                recent.append(line[:8])
    if len(recent) >= 2:
        out.append(finding("director-hangs", "warn", f"the watchdog restarted the director {len(recent)} times in the last hour ({', '.join(recent)})",
                           "runtime/logs/watchdog.log: no heartbeat for over 2 min", "builders (director)",
                           "find the part that blocks: py-spy dump on the director, or the last lines of director.log before each restart"))
    return out


def judge_lint(report):
    out = []
    for f in report.get("findings", []):
        if f.get("level") != "E":
            continue
        plan = f.get("plan") or "-"
        tag = re.sub(r"\W+", "-", str(f.get("text"))[:40]).strip("-")
        out.append(finding(f"lint:{f.get('rule')}:{plan}:{tag}", "warn", f"lint {f.get('rule')}: {str(f.get('text'))[:160]}",
                           f"bin/lint --errors ({plan}" + (f" at {f['x']},{f['y']})" if f.get("x") is not None else ")"), plan_owner(plan), str(f.get("fix") or f.get("command") or "-")[:200]))
    return out


def judge_privacy(texts, names=()):
    """texts: {source: text shown or spoken}. Never puts the private text itself in a finding."""
    from . import say
    out = []
    for src, text in texts.items():
        if not text:
            continue
        if say.redact(text) != text:
            out.append(finding(f"privacy:{src}", "serious", f"{src}: text that say.redact would change is on the stream",
                               "a pattern (address, path, IP, token or a secret) matched; the text is not copied here",
                               "operator (stream)", "find the writer of that text and pass it through say.redact"))
        for n in names:
            if n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text):
                out.append(finding(f"privacy-name:{src}", "serious", f"{src}: a connected player's name is shown or spoken",
                                   "player name matched (not copied here)", "operator (stream)", "remove the name from that writer"))
                break
    return out


# --- fixed numbers ------------------------------------------------------------------------

NUM = re.compile(r"^([A-Z_][A-Z0-9_]*) = ([0-9][^#\n]*?)\s*(?:#\s*(.*))?$")
PHYSICS_WORDS = ("game", "range", "prototype", "stack", "recipe", "0.5/s", "mj", "kw", " mw", "tick", "zoom", "chunk", "measured",
                 "default_pipeline", "per satellite", "per launch", "productivity", "health", "reach", "constant", "infinite_depletion")
TIMING_NAMES = ("EVERY", "_S", "GAP", "DELAY", "TIMEOUT", "WAIT", "SECONDS", "RETRY", "REST", "GRACE", "STALL", "LINGER", "CALM",
                "QUIET", "AGAIN", "FRESH", "HOLD", "SKIP", "STANDS", "STARVED", "WINDOW", "SOONEST", "RECHECK", "REPLAN", "SETTLE",
                "FOR", "AFTER", "ROUND", "FROZEN", "YIELD", "TIME")
LAYOUT_NAMES = ("_X", "_Y", "LANE", "ROWS", "PITCH", "SPINE", "RIB", "JUNCTION", "TRACK", "CELL", "SPACING", "SNAP", "ROW", "LINK")
DISPLAY_NAMES = ("HUD", "MAX_LINE", "MAX_WIDTH", "MAX_CHARS", "MEMORY", "PIXELS", "COLUMNS", "CHUNK", "PAGE", "AREA_MAX", "MAX_SIDE", "KEEP")
SCALE_HINTS = {  # names whose meaning is a distance from the base, a count of people, a stock floor or a budget
    "distance": ("REACH", "FAR", "MUSTER", "NEST", "GAP", "MARGIN", "RADIUS", "_R", "THREAT", "CREEP", "COVER", "HOP", "KNOWN",
                 "CLEAR", "WALK", "INSIDE", "DEEP", "NEAR", "REMOTE", "RALLY", "LEG"),
    "count": ("BUILDERS", "TEAMS", "CREW", "GUARDS", "BATCH", "KITTING", "SQUAD", "CAP", "STANDING", "HEAD", "PER", "BLOCKS",
              "MAX", "MIN", "DRILLS", "LABS", "SPM", "MAGAZINES", "MAGS", "LOW", "CYCLES"),
    "stock": ("FLOOR", "STOCK", "PLATES", "ORE", "CARRY", "FILL", "LOAD", "TOKEN", "AMMO", "TRIP", "PACK", "BURN", "REARM", "IRON"),
}
# Read by hand (2026-12-19): the numbers that most clearly should follow the factory's size or income.
WORST = {
    ("director", "CREW"): "builders out at once: should follow builder supply (depot income) and UPS headroom, not 240",
    ("director", "TEAMS"): "plans built at once: a share of the queue / of builders, not 24",
    ("director", "BUILDERS"): "builders per plan: should follow the plan's size",
    ("director", "GUARDS"): "automatic turret pairs: should follow the outline's length",
    ("garrison", "CHEST_FLOOR"): "plates a chest keeps: a share of income",
    ("explore", "MUSTER"): "muster circle 'beyond the turret ring' as a fixed 620 tiles: should be the ring radius + a margin (perimeter outline)",
    ("explore", "REACH"): "exploration reach: should follow the factory's radius and ore need",
    ("explore", "STANDING"): "scouts kept: a share, not 128",
    ("cameraman", "FAR"): "'far from the base' as 130 tiles while the base is ~600 wide: extent.frac()",
    ("handin", "FAR"): "furnace groups walked to: a share of the span",
    ("handin", "LOW"): "free stacks before more return chests: a share of builder count",
    ("handin", "BLOCKS"): "return chest blocks at most: should follow the builder count",
    ("defense", "THREAT_R"): "nest threat radius: pollution-cloud based, not 300",
    ("defense", "SOURCE_REACH"): "depot chest too far from the outline: a share of the span",
    ("atlas", "NEST_KNOWN"): "box around spawn for nests: the factory's box plus a margin",
    ("atlas", "HOP"): "tour hop: a share of the span",
    ("world", "MARGIN"): "base area margin: fine as a tile margin, but the scan box grows with the base",
    ("power", "DRILLS_FOR_ROCKET"): "drill count from docs/plan.md: derive from the target rates",
    ("scale", "NEST_CLEAR"): "cell distance from spawners: pollution-cloud based",
    ("schedule", "ROUND"): "entities a team places a minute: measured once from director.log; measure it live",
    ("assault", "KITTING_MAX"): "recruits at once: should follow UPS headroom and iron income",
    ("assault", "TOKEN_CAP"): "an amount cap: a share of income",
    ("quartermaster", "CARRY_MAX"): "magazines a loop: should follow the turrets on the loop",
    ("defense", "CHEST_AMMO"): "magazines in a chest: a share of ammo income / turret count",
}


FINE = {  # read by hand: fixed on purpose (game physics, the server's limit, an order of the user, a bounded call)
    "UPS_MIN": ("protocol", "the server's limit, not the factory's size"),
    "WAVE_MIN": ("order", "the user's order: waves of 100 and more"),
    "FIRE_REACH": ("physics", "crew.lua fire range"), "REACH": ("physics", "character / gun reach"),
    "RALLY": ("physics", "kept out of worm range"), "RALLY_GAP": ("physics", "kept out of worm range"),
    "INSIDE": ("physics", "turret range + margin"), "DEEP": ("physics", "turret range x 2"), "COVER": ("physics", "turret range"),
    "OFFSHORE": ("physics", "offshore pump 1200/s"), "WELL_FLOOR": ("physics", "pumpjack minimum yield"),
    "GUARD_IRON": ("physics", "recipe cost"), "PURPLE_YELLOW": ("layout", "a stage's design rate"),
    "LOOP_MAX": ("timing", "seconds"), "LOOP_MIN": ("timing", "seconds"),
    "FILL": ("physics", "slot sizes"), "BURN": ("physics", "fuel slot"), "LOAD": ("physics", "turret slot"), "FAR_FILL": ("physics", "slot sizes"),
    "SURVEY_RADIUS": ("protocol", "bounded RCON area"), "WATCH_RADIUS": ("protocol", "bounded RCON area"),
    "CLEARANCE": ("protocol", "pathing clearance"), "LEG": ("protocol", "walk order length"), "LEGS": ("protocol", "orders at once"),
    "MUSTER_POINTS": ("protocol", "points on a circle"), "CYCLES": ("protocol", "rounds per order"), "FOLLOW": ("protocol", "camera hysteresis"),
}


def classify(stem, name, value, comment):
    c = (comment or "").lower()
    if (stem, name) in WORST:
        return "should scale", WORST[(stem, name)]
    if name in FINE:
        return FINE[name]
    if any(w in c for w in PHYSICS_WORDS) or name in ("CH", "CHUNK", "TICKS_PER_HOUR", "OLD"):
        return "physics", comment or "game constant"
    if any(n in name for n in DISPLAY_NAMES):
        return "protocol", comment or "display / RCON packet size"
    if any(n in name for n in TIMING_NAMES) or "second" in c or "ticks" in c or "minutes" in c:
        return "timing", comment or "cadence"
    if any(name.endswith(n) or name.startswith(n.strip("_")) for n in LAYOUT_NAMES) or re.search(r"\b(rows?|column|lane|x \d|y \d)\b", c):
        return "layout", comment or "generator geometry"
    for kind, words in SCALE_HINTS.items():
        if any(w in name for w in words):
            return "should scale", f"a fixed {kind}: {comment or 'no comment'}"
    return "review", comment or "no comment"


def numbers(folder=AGENT):
    rows = []
    for path in sorted(Path(folder).glob("*.py")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            m = NUM.match(line)
            if not m or not re.match(r"[0-9]{2,}", m[2]):
                continue
            kind, why = classify(path.stem, m[1], m[2], m[3])
            rows.append({"file": f"agent/{path.name}", "line": n, "name": m[1], "value": m[2].strip(), "class": kind,
                         "why": why, "owner": OWNERS.get(path.stem, path.stem)})
    return rows


def numbers_summary(rows):
    by_class = Counter(r["class"] for r in rows)
    worst = defaultdict(list)
    for r in rows:
        if r["class"] == "should scale":
            worst[r["owner"]].append(f"{r['file']}:{r['line']} {r['name']} = {r['value']} ({r['why'][:110]})")
    return {"total": len(rows), "by_class": dict(by_class),
            "worst_by_owner": {o: v for o, v in sorted(worst.items(), key=lambda kv: -len(kv[1]))}}


# --- a round ------------------------------------------------------------------------------

def merge(found, previous, now):
    """Keep first_seen of findings seen before; mark the rest new."""
    before = {f["id"]: f for f in previous}
    for f in found:
        old = before.get(f["id"])
        f["first_seen"] = old["first_seen"] if old else int(now)
        f["new"] = old is None
    return found


def _json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def summary_ja(found, ups_value):
    serious = [f for f in found if f["level"] == "serious"]
    new = [f for f in found if f["new"]]
    head = f"監査: 指摘 {len(found)} 件(重大 {len(serious)}、新規 {len(new)})"
    if ups_value is not None:
        head += f"、UPS {ups_value:.1f}"
    if serious:
        head += "。重大: " + " / ".join(f["what"][:60] for f in serious[:3])
    return head


def run_round(now=None):
    from . import attention, crew, status
    now = now or time.time()
    prev = _json(OUT, {})
    state = prev.get("state", {})
    found, errors = [], []

    def step(name, fn):
        try:
            found.extend(fn() or [])
        except Exception as e:  # one failed check does not stop the others
            errors.append(f"{name}: {e}"[:200])

    st = None
    for attempt in range(3):   # another agent may be rewriting a file status reads (plan-graph, a plan)
        try:
            st = status.gather()
            break
        except Exception as e:
            errors.append(f"status attempt {attempt + 1}: {type(e).__name__} {e}"[:200])
            time.sleep(5)
    census = _json(RUNTIME / "census.json", None)
    game = {}
    try:
        game = live()
    except Exception as e:
        errors.append(f"live: {e}"[:200])
    ups_value = None
    try:
        ups_value = ups()
        if ups_value < UPS_SERIOUS:   # one 20-s dip (a profile, a save) is not a slow server: measure again
            ups_value = max(ups_value, ups())
    except Exception as e:
        errors.append(f"ups: {e}"[:200])
    step("ups", lambda: judge_ups(ups_value))
    if game and st:
        step("power", lambda: judge_power(st, game))
        step("science", lambda: judge_science(st, game))
        step("income", lambda: judge_income(st, game))
    if game:
        step("depots", lambda: judge_depots(_world_depot(), game["depot"]))
    step("rollback", lambda: judge_rollback(state, game.get("tick"), _tail(ROOT / "runtime" / "server" / "factorio-previous.log", 60000),
                                            _tail(RUNTIME / "logs" / "watchdog.log", 8000).splitlines(), now))
    step("census", lambda: judge_census(census, now))
    step("attention", lambda: judge_attention(attention.items(), census, now))
    step("workers", lambda: judge_workers(crew.status(), state, now))
    if st:
        step("building", lambda: judge_building(st, state, now))
        step("health", lambda: judge_health(st))
    step("lint", lambda: judge_lint(_lint()))
    step("privacy", lambda: judge_privacy(_stream_texts(), [n for n in connected_names() if n != "Claude"]))
    found = merge(found, prev.get("findings", []), now)
    nums = numbers()
    data = {"time": int(now), "ups": ups_value, "errors": errors,
            "game": {k: game.get(k) for k in ("tick", "consumed_kw", "produced_kw", "gen_cap_kw", "plant", "ghosts", "labs", "research", "items", "depot")} if game else None,
            "findings": sorted(found, key=lambda f: (f["level"] != "serious", not f["new"], f["id"])),
            "numbers": numbers_summary(nums), "numbers_rows": nums, "state": state}
    write_atomic(OUT, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ", time.localtime(now)) + summary_ja(found, ups_value) + "\n")
    return data


def _world_depot():
    from . import schedule
    world, _, _ = schedule.load()
    try:
        return dict(world.depot)
    finally:
        world.db.close()


def _tail(path, size):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _lint():
    p = subprocess.run([str(ROOT / "bin" / "lint"), "--json", "--errors"], capture_output=True, text=True, timeout=300, cwd=ROOT)
    return json.loads(p.stdout or "{}")


SPOKEN = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def _stream_texts():
    out = {}
    for name in ("hud.txt", "thought.txt"):
        try:
            out[f"overlay/{name}"] = (RUNTIME / "overlay" / name).read_text(encoding="utf-8")
        except OSError:
            pass
    for name in ("speech.log", "narration.log", "chatter.log"):
        try:
            lines = (RUNTIME / "logs" / name).read_text(encoding="utf-8", errors="replace").splitlines()[-60:]
        except OSError:
            continue
        # only spoken lines (Japanese); the clock at the start is ours, English lines are diagnostics
        out[f"logs/{name}"] = "\n".join(re.sub(r"^\d\d:\d\d:\d\d ", "", l) for l in lines if SPOKEN.search(l))
    return out


def show(data):
    print(f"audit {time.strftime('%H:%M:%S', time.localtime(data['time']))}  UPS {data.get('ups')}  "
          f"{len(data['findings'])} findings" + (f"  errors: {data['errors']}" if data.get("errors") else ""))
    for f in data["findings"]:
        print(f"{'*' if f['new'] else ' '} {f['level']:7} [{f['owner']}] {f['what']}")
        print(f"          evidence: {f['evidence'][:200]}")
        print(f"          fix: {f['fix'][:200]}")
    n = data.get("numbers") or {}
    print(f"fixed numbers: {n.get('total')} {n.get('by_class')}")


def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    if args and args[0] == "show":
        show(_json(OUT, {"time": 0, "findings": []}))
    elif args and args[0] == "numbers":
        s = numbers_summary(numbers())
        print(f"{s['total']} module-level numbers: {s['by_class']}")
        for owner, rows in s["worst_by_owner"].items():
            print(f"{owner}:")
            for r in rows:
                print("   ", r)
    elif args and args[0] == "run":
        minutes = float(args[1]) if len(args) > 1 else EVERY_MIN
        while True:
            try:
                show(run_round())
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "audit:", e, flush=True)
            sys.stdout.flush()
            time.sleep(minutes * 60)
    else:
        show(run_round())
