"""Clear enemy nests: the standing horde (every charted nest), or one nest by turret creep or wave.

  bin/assault run [--first 'X,Y;X,Y']  the standing campaign (tmux window `assault`; resumes from
                                      runtime/assault.json): one wave of 100+ armed workers per
                                      region, every charted nest nearest our assets first
  bin/assault status                  waves, workers, own share, nests standing over time, cleared
  bin/assault targets                 the ranked target list (read-only)
  bin/assault stop                    the campaign sends everyone home (store, leave) and ends
  bin/assault campaign                the same as `run` (the director's autopilot starts this name)
  bin/assault status --game           the single assault registered in the game (lua module)

One nest at a time (older tools, kept):
  bin/assault plan NEST               dry: survey, rings, stages, materials, ammunition, evolution cost
  bin/assault run NEST [--workers N]  do it and follow it to the end
      --mode creep   gun turrets carried by 2 to 4 workers (default 2)
      --mode wave    2 to 20 workers with submachine guns (default 8)
      --mode auto    (default) whichever the numbers favour for this nest
      --mode heavy   1 to 4 tanks driven by workers: machine gun, poison capsules (agent/heavy.py,
                     docs/heavy.md; --deploy X,Y sets where the tanks are set down)
  bin/assault compare [NEST]          the candidate weapons against this evolution's enemies
  bin/assault campaign [X,Y ...]      standing order: keep taking the nest the pollution cloud reaches
                                      (those named first), wait for the depot when it is short, stop
                                      when no nest is within 2 chunks of the cloud (--reach N)
  bin/assault abort                   everyone retreats, turrets are picked up, workers go home
  bin/assault status                  the registered assault as the game sees it
  bin/assault next                    which nest to take next, by threat
  bin/assault order NEST NEST ...     those nests (points of one nest merged) nearest our buildings first,
                                      with mode, squad, magazines and evolution cost each
  bin/assault loot NEST [--run]       the fallen workers' corpses near a nest: which lie on quiet
                                      ground (looted now with --run: one helper, quiet walks) and
                                      what the others wait for
  bin/assault watch [--json] [--strike]  early nests (1-3 spawners within 3 chunks of the cloud or 96
                                      tiles of ours), new ones since the last look marked
                                      (runtime/assault-watch.json), a dry plan for the nearest 3;
                                      --strike takes the nearest one whose plan is ok (bin/assault run)

NEST is `X,Y` (about the middle of the nest), a compass word seen from spawn (ne, w, ...) or
`nearest`. `--from X,Y` sets the side to come from (default: the depot).

Only gameplay: workers take made turrets, piercing (or firearm) magazines, repair packs, a
submachine gun and light armour from the depot and armoury chests (turrets and magazines are
never hand-crafted), walk out, and the turrets do the killing. Nothing is spawned,
no enemy is damaged or removed by script. The in-game half is lua/modules/assault.lua.

Strikes (no turret ever holds a position; numbers from the game, see docs/assault.md "strikes"):
  every step is a strike: the turrets are set where they reach their targets at once, enough of
  them and loaded with enough magazines to kill every target in reach within a few seconds
  (strike_sim: bullet by bullet, spawner HP at this evolution, turret DPS with the research,
  units spawned at this evolution's cooldown, worst case on one turret), then all are picked up
  at once and the squad moves to the next strike. Worms first (they out-range a turret; build
  reach bridges the gap, a medium worm gets a salvo from just inside its range), then the
  spawners, all in reach of one strike when the ground allows.
Commitment: every worker carries reserve turrets and magazines (lost turrets are set again on
the spot), a hurt worker steps back behind the turrets and heals while the others carry on. The
assault withdraws only when no strike that still kills its targets can be set with what is left,
on abort, or when the worms survive 3 strikes in a row; once the worms are dead it does not leave
while a spawner stands. `plan` shows the reserve and the point at which the attack is lost.
"""
import json
import math
import os
import sys
import time
from collections import Counter

from . import crew, rcon
from .build import DEPOTS, Kit, Stock, refresh_depots
from .paths import ROOT, RUNTIME

HOME = (5.0, -30.0)             # the depot: the default side to come from
SPAWN = (5, -13)
NAMES = ["たける", "はやと", "りく", "げん"]  # the turret squad (not builders, not on the roster)
WAVE_NAMES = ["だいき", "しょうた", "けんた", "ゆうま", "そうた", "かいと", "れん", "ゆうと", "はると", "こうき",
              "りょう", "たくみ", "なおき", "しゅん", "けいた", "まこと", "あつし", "ごろう", "いさむ", "つよし"]  # the wave (given names, as every worker)
# The standing horde (bin/assault run): old-style given names from parts no other pool uses
# (build, garrison, explore; tests/test_assault.py checks). Part of WAVE_NAMES so that the
# pools that avoid assault.WAVE_NAMES (garrison, build) avoid them too.
HORDE_A = ["いわ", "くま", "とら", "たつ", "うし", "いの", "しか", "さる", "すぎ", "ふじ", "もり", "はや", "かね", "いし",
           "くろ", "こま", "よね", "たね", "まめ", "なみ", "うみ", "やま", "かわ", "たに", "はし", "みね", "さか", "かぜ",
           "くも", "ほし", "つき", "そら", "いね", "あわ", "むぎ", "くり", "はと", "とび", "わし", "つる", "かめ", "さめ",
           "こい", "ふな", "うめ", "かき", "なし", "はぎ", "あし", "かや", "おの", "さと", "むら", "のぎ", "やな", "たき",
           "いけ", "ぬま", "しま", "おか", "はら", "きし"]
HORDE_B = ["きち", "ぞう", "すけ", "へい", "ろう", "じ", "た", "お", "まる", "さく", "べえ", "ごろう", "はち", "のじょう",
           "えもん", "じろう", "たろう", "さぶろう", "へえ", "ぞうまる"]
HORDE_NAMES = [a + b for b in HORDE_B for a in HORDE_A]
WAVE_NAMES = WAVE_NAMES + HORDE_NAMES
WAVE_MAGAZINES = 40             # game: magazines per wave worker (its kit: 2 stacks of 20 in the ammo slots and inventory)
GUN_RANGE, GUN_DPS = 18, 50     # submachine gun: 10 bullets a second (read from the game)
WORM_DPS = 27                   # a small worm on one target, measured on a turret in the first run
MAX_TURRETS, MAX_MAGAZINES = 64, 400       # what one assault may take: turrets; magazines hand-made from plates (wave)
CREEP_MAGAZINES = 2000          # made magazines one turret assault may take from the chests (none is crafted; what is not fired comes back)
AMMOS = ["piercing-rounds-magazine", "firearm-magazine"]   # turret ammunition, the better first
MADE = ("gun-turret", "piercing-rounds-magazine", "firearm-magazine", "repair-pack", "grenade", "poison-capsule",
        "heavy-armor", "modular-armor", "power-armor", "power-armor-mk2",
        "energy-shield-mk2-equipment", "energy-shield-equipment", "fission-reactor-equipment",
        "solar-panel-equipment")   # never hand-crafted by creep (bin/arsenal makes them)
REPAIR = 20                     # repair packs per creep worker (mends its turrets during a strike)
SAFETY = 2.0                    # ratio: least HP / worst-case damage for a worker in a worm step
TURRET_SAFETY = 1.0             # ratio: ... for a turret, when every worm that reaches the step fires at that one
PATH_SLACK = 1.5                # seconds a worker inside a worm's range may lose to path requests and turning
TURRET_SETUP = 1.0              # seconds from placing a turret to its first shot (turning, loading)
FLOORS = {(6.5, -34.5): {"iron-plate": 400}}  # a chest keeps this much for the builders (the base is being rebuilt)
TOPUP_ROUNDS = 2                          # top-ups from the chests before a short kit withdraws the run
LOAD, RESERVE, OWN = 12, 15, 15            # magazines per turret (a firing turret empties one a second; the
                                           # worker reloads it from its spare), least spare per worker, for its gun
HOLD = {"type": "wait", "ticks": 72000, "hold": True}
SURVEY_RADIUS = 50              # tiles around the nest that are looked at (bounded)
WATCH_RADIUS = 75               # the area the module watches during a run (covers the rally point)
RALLY = 62                      # tiles from the nest centre where the squad gathers and retreats to
BULLET = 5                      # firearm magazine: 10 bullets of 5 physical (read from the game)
REACH_USED = 9.8                # of the build reach (10)
RANGE_USED = 0.3                # a turret must be this much inside its range of the target
WORM_MARGIN = 0.8               # a worker stands this far outside a worm's range
PID = RUNTIME / "assault.pid"
LOG = RUNTIME / "logs" / "assault.log"


class Withdraw(Exception):
    """The assault cannot go on: retreat, collect, go home."""


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --- game access ---------------------------------------------------------------------------

def call(fn, *args):
    return crew.call(fn, *args, module="assault")


def _list(v):
    return v if isinstance(v, list) else []  # an empty Lua table arrives as {}


MODULE_VERSION = 6   # lua/modules/assault.lua VERSION
READ_VERSION = 2     # the oldest module whose survey/state a dry plan can read


def module_version():
    try:
        out = call("ping")
    except Exception:
        return None
    try:
        return int(str(out).split()[1]) if str(out).startswith("ok ") else None
    except (IndexError, ValueError):
        return None


def ensure_module(reload=True):
    """The game's assault module is this version, loaded again when it is not. A dry plan
    (reload=False) never loads it into the running game: it reads with whatever module is there
    (READ_VERSION or newer) and says so; without one it stops."""
    v = module_version()
    if v == MODULE_VERSION:
        return v
    if not reload:
        if v is not None and v >= READ_VERSION:
            print(f"note: the game runs assault module v{v}, this tool is v{MODULE_VERSION}; the plan reads with "
                  f"v{v} (a run loads v{MODULE_VERSION}: throws need it)", file=sys.stderr)
            return v
        raise SystemExit(f"the assault module is not loaded in the game (ping: {v}); a dry plan does not load it: "
                         f"bin/assault load first, or bin/assault run")
    crew.load("assault")
    return MODULE_VERSION


def load_module():
    crew.load("assault")


# Where every unit of the area stands and the corpses' kit, for a module older than v5 (a dry plan
# does not load the module): one bounded search of the survey's box.
H_UNITS_AT = r'''
local x, y, r = %f, %f, %f
local s = game.surfaces[1]
local function round(v) return math.floor(v * 10 + 0.5) / 10 end
local out = {units_at = {}, corpses = {}}
for _, e in pairs(s.find_entities_filtered{force = "enemy", type = "unit", area = {{x - r, y - r}, {x + r, y + r}}, limit = 400}) do
  out.units_at[#out.units_at + 1] = {e.name, round(e.position.x), round(e.position.y)}
end
for _, c in pairs(s.find_entities_filtered{type = "character-corpse", area = {{x - r, y - r}, {x + r, y + r}}}) do
  local inv = c.get_inventory(defines.inventory.character_corpse)
  local row = {x = round(c.position.x), y = round(c.position.y), stacks = 0, items = {}}
  if inv then
    row.stacks = #inv - inv.count_empty_stacks()
    for _, st in pairs(inv.get_contents()) do row.items[st.name] = (row.items[st.name] or 0) + st.count end
  end
  out.corpses[#out.corpses + 1] = row
end
rcon.print(helpers.table_to_json(out))
'''


def survey(x, y, r=SURVEY_RADIUS):
    sv = json.loads(call("survey", x, y, r))
    sv["spawners"], sv["worms"] = _list(sv["spawners"]), _list(sv["worms"])
    sv["units"] = sv["units"] if isinstance(sv["units"], dict) else {}
    if "units_at" not in sv:   # a module older than v5
        try:
            more = json.loads(rcon.lua(H_UNITS_AT % (x, y, min(r, 80))).strip())
            sv["units_at"], sv["corpses"] = more.get("units_at"), more.get("corpses")
        except Exception:
            sv["units_at"], sv["corpses"] = None, []
    if sv.get("units_at") is not None:
        sv["units_at"] = _list(sv["units_at"])
    sv["corpses"] = _list(sv.get("corpses"))
    for c in sv["corpses"]:
        c["items"] = c["items"] if isinstance(c.get("items"), dict) else {}
    return sv


def state():
    st = json.loads(call("state"))
    for key in ("spawners", "worms", "turrets", "corpses", "names", "units_at"):
        st[key] = _list(st.get(key))
    for key in ("kills", "lost", "errors", "retreats", "workers"):
        st[key] = st.get(key) if isinstance(st.get(key), dict) else {}
    return st


PLACE_MEMO = None   # a dry plan (draft) asks the game once per spot: {point: bool}; None while a run plays


def placeable(points):
    if not points:
        return []
    if PLACE_MEMO is None:
        return json.loads(call("sites", [list(p) for p in points]))
    ask = [p for p in dict.fromkeys(tuple(p) for p in points) if p not in PLACE_MEMO]
    if ask:
        PLACE_MEMO.update(zip(ask, json.loads(call("sites", [list(p) for p in ask]))))
    return [PLACE_MEMO[tuple(p)] for p in points]


SOURCES = []   # the chests of the last depot_stock(): DEPOTS, then the armoury's (kit_orders indexes this)


def armoury_chests():
    """The armoury's placed chests (bin/arsenal, runtime/arsenal.json) as depot-like rows."""
    try:
        ars = json.loads((RUNTIME / "arsenal.json").read_text(encoding="utf-8")).get("chests") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [{"chest": [c["x"], c["y"]], "stand": [c["x"], c["y"]], "armoury": True}
            for c in ars if isinstance(c, dict) and c.get("placed") and c.get("item") != "spare"]


def depot_stock():
    """Depot and armoury chests and the recipes of the kit, in the form agent.build.Stock takes."""
    # config/depots.json grows while a campaign runs (gang chests, expansion units). A process
    # that kept the list of its start saw only the old, empty chests and waited for ever
    # ("short of 649 iron-plate" beside 23,000 plates): reload it on every read.
    refresh_depots()
    # Kit takes in chest order: the depots first, then the armoury's chests (made turrets,
    # magazines, repair packs) for what the depots lack.
    SOURCES[:] = list(DEPOTS) + armoury_chests()
    payload = json.dumps({"chests": [d["chest"] for d in SOURCES],
                          "items": ["gun-turret", "firearm-magazine", "piercing-rounds-magazine", "submachine-gun",
                                    "light-armor", "heavy-armor", "modular-armor", "power-armor", "power-armor-mk2",
                                    "repair-pack", "raw-fish", "grenade", "poison-capsule",
                                    "energy-shield-mk2-equipment", "energy-shield-equipment",
                                    "fission-reactor-equipment", "solar-panel-equipment"]})
    info = build_json(r'''
local p = helpers.json_to_table([==[
''' + payload + r''']==])
local s, f = game.surfaces[1], game.forces.player
local out = {stock = {}, recipes = {}}
for i, c in ipairs(p.chests) do
  local chest = s.find_entities_filtered{position = c, type = "container"}[1]
  local items = {}
  if chest then
    for _, st in pairs(chest.get_inventory(defines.inventory.chest).get_contents()) do
      items[st.name] = (items[st.name] or 0) + st.count
    end
  end
  out.stock[i] = items
end
local seen = {}
local function walk(name)
  if seen[name] then return end
  seen[name] = true
  local rec = f.recipes[name]
  if not rec then return end
  local ing = {}
  for _, g in pairs(rec.ingredients) do table.insert(ing, {g.name, g.amount}); walk(g.name) end
  local made = 0
  for _, pr in pairs(rec.products) do if pr.name == name then made = pr.amount or 1 end end
  out.recipes[name] = {enabled = rec.enabled, categories = rec.prototype.categories, ingredients = ing, makes = made, energy = rec.energy}
end
for _, item in ipairs(p.items) do walk(item) end
rcon.print(helpers.table_to_json(out))
''')
    info["stock"] = _list(info["stock"])
    for i, dp in enumerate(DEPOTS):
        for item, keep in FLOORS.get(tuple(dp["chest"]), {}).items():
            if i < len(info["stock"]) and isinstance(info["stock"][i], dict) and item in info["stock"][i]:
                info["stock"][i][item] = max(0, info["stock"][i][item] - keep)
    return info


def build_json(code):
    out = rcon.lua(code).strip()
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise RuntimeError(f"unexpected reply from the game: {out[:400]}")


# --- geometry ------------------------------------------------------------------------------

def unit(dx, dy):
    n = math.hypot(dx, dy) or 1.0
    return dx / n, dy / n


def centre_of(points):
    return (sum(p["x"] for p in points) / len(points), sum(p["y"] for p in points) / len(points))


def d(a, b):
    return math.dist(a, b)


def xy(e):
    return (e["x"], e["y"])


def pick_sites(stand, count, ok, score, gap, avoid=()):
    """Up to `count` turret spots within build reach of `stand`: integer centres (a turret is
    2x2) that pass `ok`, are placeable in the game, do not overlap, best `score` first."""
    sx, sy = stand
    cands = []
    for gx in range(math.floor(sx) - 10, math.floor(sx) + 12):
        for gy in range(math.floor(sy) - 10, math.floor(sy) + 12):
            t = (float(gx), float(gy))
            if 2.2 <= d(t, stand) <= REACH_USED and ok(t) and all(d(t, a) >= 2.2 for a in avoid):
                cands.append(t)
    cands.sort(key=score)
    cands = cands[:120]
    free = placeable(cands)
    chosen = []
    for t, good in zip(cands, free):
        if good and all(abs(t[0] - c[0]) >= gap or abs(t[1] - c[1]) >= gap for c in chosen):
            chosen.append(t)
            if len(chosen) == count:
                break
    return chosen


def worm_stand(worm, worms, spawners, toward, turret_range, away=()):
    """Stage 2: a spot just outside the target worm's range (and every other live worm's)
    from which turrets can be set inside turret range of it, 6 tiles or more from the
    points `away` (a pair's first worker). None if there is none."""
    r = worm["range"] + WORM_MARGIN
    if r - REACH_USED > turret_range - RANGE_USED:
        return None  # the worm out-ranges turret range + build reach: no safe spot exists
    w = xy(worm)
    base = math.atan2(toward[1] - w[1], toward[0] - w[0])
    for step in range(0, 37):
        for sign in ((1,) if step == 0 else (1, -1)):
            a = base + sign * step * math.radians(5)
            s = (round(w[0] + r * math.cos(a), 1), round(w[1] + r * math.sin(a), 1))
            if all(d(s, xy(o)) >= o["range"] + WORM_MARGIN for o in worms if o is not worm) and \
                    all(d(s, xy(sp)) >= 12 for sp in spawners) and all(d(s, a_) >= 6 for a_ in away):
                return s
    return None


def worm_rule(worm, turret_range, others=()):
    """Turret spots in range of the worm: those fewest other worms reach first, then the nearest."""
    w = xy(worm)
    return (lambda t: d(t, w) <= turret_range - RANGE_USED), \
        (lambda t: (sum(1 for o in others if d(t, xy(o)) <= o["range"]), d(t, w)))


def nest_stand(spawners, toward):
    c = centre_of(spawners)
    u = unit(toward[0] - c[0], toward[1] - c[1])
    spread = max(d(c, xy(s)) for s in spawners)
    dist = max(13.0, min(spread + 9, 20.0))
    return (round(c[0] + u[0] * dist, 1), round(c[1] + u[1] * dist, 1))


def nest_rule(spawners, turret_range):
    pts = [xy(s) for s in spawners]
    reach = turret_range - RANGE_USED
    ok = lambda t: all(d(t, p) >= 6 for p in pts) and any(d(t, p) <= reach for p in pts)
    # as many spawners in range as possible, then as close to all of them as possible
    score = lambda t: (-sum(1 for p in pts if d(t, p) <= reach), max(d(t, p) for p in pts))
    return ok, score


def safe(point, worms):
    return all(d(point, xy(w)) >= w["range"] + WORM_MARGIN - 0.4 for w in worms)


def clear_line(a, b, worms, margin=WORM_MARGIN - 0.4):
    """No point of the straight walk from a to b (every half tile) is inside a live worm's range."""
    n = max(1, math.ceil(d(a, b) * 2))
    return all(d((a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n), xy(w)) >= w["range"] + margin
               for i in range(n + 1) for w in worms)


def detour(a, b, worms, centre, step=math.radians(20)):
    """Waypoints from a to b that keep out of every live worm's range: straight when that is
    clear, else out to a ring round the nest centre beyond every range, along it the shorter way,
    and in. A worker in the open is safe (worm_stand, salvo pre); only the walk between was not."""
    if not worms or clear_line(a, b, worms):
        return [b]
    radius = max(d(centre, xy(w)) + w["range"] + WORM_MARGIN + 1 for w in worms)
    a0 = math.atan2(a[1] - centre[1], a[0] - centre[0])
    a1 = math.atan2(b[1] - centre[1], b[0] - centre[0])
    turn = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
    n = max(1, math.ceil(abs(turn) / step))
    ring = [(round(centre[0] + radius * math.cos(a0 + turn * i / n), 1),
             round(centre[1] + radius * math.sin(a0 + turn * i / n), 1)) for i in range(n + 1)]
    return ring + [b]


def walk_cmds(points, radius):
    return [{"type": "walk", "x": p[0], "y": p[1], "radius": radius if i == len(points) - 1 else 2}
            for i, p in enumerate(points)]


# --- numbers from the game (turret creep) ---------------------------------------------------

H_CREEP = r'''
local f = game.forces.player
local function phys(p) local r = p.resistances and p.resistances.physical
  return r and {r.decrease, r.percent} or {0, 0} end
local function dmg(item) local n = 0
  local function walk(t) if type(t) ~= "table" then return end
    for k, v in pairs(t) do
      if k == "damage" and type(v) == "table" and v.amount then if v.type == "physical" then n = n + v.amount end
      else walk(v) end end end
  walk(prototypes.item[item].get_ammo_type().action) return n end
local out = {ammo = {}, res = {}, mod = {}, hp = {}, spawn = {}, range = {}}
for _, a in pairs({"piercing-rounds-magazine", "firearm-magazine"}) do out.ammo[a] = dmg(a) end
for name, p in pairs(prototypes.get_entity_filtered{{filter = "type", type = {"turret", "unit-spawner", "unit"}}}) do
  out.res[name], out.hp[name] = phys(p), p.get_max_health()
  if p.type == "turret" and p.attack_parameters then
    out.mod[name], out.range[name] = p.attack_parameters.damage_modifier or 1, p.attack_parameters.range
  end
  if p.type == "unit-spawner" then
    local units = {}
    for _, r in pairs(p.result_units) do
      local pts = {}
      for _, q in pairs(r.spawn_points) do pts[#pts + 1] = {q.evolution_factor, q.weight} end
      units[r.unit] = pts
    end
    out.spawn[name] = units
  end
end
local t, c = prototypes.entity["gun-turret"], prototypes.entity["character"]
out.ammo_bonus = f.get_ammo_damage_modifier("bullet")
out.turret_bonus = f.get_turret_attack_modifier("gun-turret")
out.speed = f.get_gun_speed_modifier("bullet")
out.cooldown = t.attack_parameters.cooldown
out.turret_hp = t.get_max_health()
out.run = c.running_speed * 60
out.worker_hp = c.get_max_health()
out.stack, out.mag = {}, {}
for _, a in pairs({"piercing-rounds-magazine", "firearm-magazine", "gun-turret", "raw-fish", "repair-pack"}) do
  out.stack[a] = prototypes.item[a].stack_size end
for _, a in pairs({"piercing-rounds-magazine", "firearm-magazine"}) do out.mag[a] = prototypes.item[a].magazine_size end
out.heal, out.combat = c.healing_per_tick * 60, c.ticks_to_stay_in_combat / 60
out.inv = c.get_inventory_size(defines.inventory.character_main)
out.turret_res = {}
for k, r in pairs(t.resistances or {}) do out.turret_res[k] = {decrease = r.decrease, percent = r.percent} end
out.units, out.spawner = {}, {}
for name, p in pairs(prototypes.get_entity_filtered{{filter = "type", type = "unit"}}) do
  local a = p.attack_parameters
  local dm = {}
  local function walk(v) if type(v) ~= "table" then return end
    for k, x in pairs(v) do if k == "damage" and type(x) == "table" and x.amount then dm[#dm + 1] = {x.amount, x.type} else walk(x) end end end
  if a and a.ammo_type then walk(a.ammo_type.action) end
  out.units[name] = {cooldown = a and a.cooldown or 60, range = a and a.range or 1, kind = a and a.type or "",
    mod = a and a.damage_modifier or 1, damage = dm, speed = p.speed * 60, radius = p.radius,
    vision = p.vision_distance}
end
for name, p in pairs(prototypes.get_entity_filtered{{filter = "type", type = "unit-spawner"}}) do
  out.spawner[name] = {cool = p.spawn_cooldown, owned = p.max_count_of_owned_units,
    defensive = p.max_count_of_owned_defensive_units, heal = (p.healing_per_tick or 0) * 60}
end
out.allres, out.help = {}, {}
for name, p in pairs(prototypes.get_entity_filtered{{filter = "type", type = {"turret", "unit-spawner", "unit"}}}) do
  local r = {}
  for k, v in pairs(p.resistances or {}) do r[k] = {v.decrease, v.percent} end
  out.allres[name] = r
  local ok, h = pcall(function() return p.call_for_help_radius end)
  if ok and h then out.help[name] = h end
end
out.armor, out.enabled = {}, {}
for _, a in pairs({"power-armor-mk2", "power-armor", "modular-armor", "heavy-armor", "light-armor"}) do
  local p = prototypes.item[a]
  if p then
    local r = {}
    for k, v in pairs(p.resistances or {}) do r[k] = {v.decrease, v.percent} end
    out.armor[a] = r
  end
end
out.grid, out.equip = {}, {}
for _, a in pairs({"power-armor-mk2", "power-armor", "modular-armor", "heavy-armor", "light-armor"}) do
  local g = prototypes.item[a] and prototypes.item[a].equipment_grid
  if g then out.grid[a] = {g.width, g.height} end
end
for _, a in pairs({"energy-shield-mk2-equipment", "energy-shield-equipment", "fission-reactor-equipment",
                   "solar-panel-equipment"}) do
  local p = prototypes.equipment[a]
  if p then
    local es = p.electric_energy_source_prototype
    out.equip[a] = {w = p.shape.width, h = p.shape.height, shield = p.get_shield(), eps = p.energy_per_shield,
      prod = p.energy_production * 60, buffer = es and es.buffer_capacity or 0}
  end
end
out.throw = {}
for _, a in pairs({"grenade", "poison-capsule", "cluster-grenade"}) do
  local p = prototypes.item[a]
  local ap = p and p.capsule_action and p.capsule_action.attack_parameters
  if ap then out.throw[a] = {range = ap.range, cooldown = ap.cooldown} end
end
for _, a in pairs({"power-armor-mk2", "power-armor", "modular-armor", "heavy-armor", "light-armor",
                   "grenade", "poison-capsule", "cluster-grenade", "energy-shield-mk2-equipment",
                   "energy-shield-equipment", "fission-reactor-equipment", "solar-panel-equipment"}) do
  out.enabled[a] = f.recipes[a] and f.recipes[a].enabled or false
end
out.grenade_bonus = f.get_ammo_damage_modifier("grenade")
out.capsule_bonus = f.get_ammo_damage_modifier("capsule")
rcon.print(helpers.table_to_json(out))
'''

_CF = {}


def creep_facts():
    """Prototype numbers for the turret creep (read once per process: they change only with research)."""
    if not _CF:
        f = json.loads(rcon.lua(H_CREEP).strip())
        f["res"] = {k: v for k, v in f["res"].items() if isinstance(v, list)}
        for k in ("units", "spawner", "turret_res", "mag", "stack", "allres", "help", "armor", "throw", "enabled",
                  "grid", "equip"):
            f[k] = f[k] if isinstance(f.get(k), dict) else {}
        _CF.update(f)
    return _CF


def named(worms, cf):
    """Worm rows of the module's state() before it named them: the name from the range."""
    by_range = {r: n for n, r in (cf.get("range") or {}).items()}
    for w in worms:
        w.setdefault("name", by_range.get(w["range"], "small-worm-turret"))
    return worms


def turret_rate(cf):
    """Bullets a gun turret fires per second (cooldown and the shooting speed research)."""
    return 60 / cf["cooldown"] * (1 + cf["speed"])


def turret_hit(cf, ammo, name):
    """Damage one turret bullet of `ammo` does to `name`: research bonuses added (the lower of the
    two ways they could combine), then the flat and the percent physical resistance."""
    return per_bullet(cf["ammo"][ammo], cf["ammo_bonus"] + cf["turret_bonus"], cf["res"].get(name))


def turret_dps(cf, ammo, name):
    return turret_hit(cf, ammo, name) * turret_rate(cf)


def worm_dps(cf, name):
    """A worm's damage per second on one target: the small worm's, measured on a turret in the
    first run (WORM_DPS), scaled by the prototypes' damage_modifier (small 36, medium 48, big 72)."""
    mod = cf["mod"]
    return WORM_DPS * mod.get(name, mod.get("small-worm-turret", 1)) / mod.get("small-worm-turret", 1)


def unit_mix(sv, cf):
    """Share of each unit a spawner of this nest makes now (weights read from the prototypes)."""
    names = [s["name"] for s in sv["spawners"]] or ["biter-spawner"]
    mix = Counter()
    for sp in names:
        weights = {u: _weight(pts, sv["evolution"]) for u, pts in (cf["spawn"].get(sp) or {}).items()}
        total = sum(weights.values()) or 1.0
        for u, w in weights.items():
            mix[u] += w / total / len(names)
    return mix


def _weight(pts, evo):
    pts = sorted(pts)
    if not pts or evo <= pts[0][0]:
        return pts[0][1] if pts and evo >= pts[0][0] else 0.0
    if evo >= pts[-1][0]:
        return pts[-1][1]
    for (e1, w1), (e2, w2) in zip(pts, pts[1:]):
        if e1 <= evo < e2:
            return w1 + (w2 - w1) * (evo - e1) / (e2 - e1)
    return 0.0


def creep_ammo(sv, cf, ammo):
    """Magazines of `ammo` the turrets should fire on this nest: (magazines, parts)."""
    units = Counter(sv["units"])
    mix = unit_mix(sv, cf)
    spawned = 10 * len(sv["spawners"])        # spawned while the fight lasts (measured ~5 at evolution 0.2)
    for u, share in mix.items():
        units[u] += spawned * share
    biter = sum(n * cf["hp"].get(u, 15) / turret_hit(cf, ammo, u) * 1.5 for u, n in units.items())   # overkill
    worm = sum(w["hp"] / turret_hit(cf, ammo, w["name"]) * 1.2 for w in sv["worms"])
    spawner = sum(s["hp"] / turret_hit(cf, ammo, s["name"]) * 1.2 for s in sv["spawners"])           # regenerates
    total = biter + worm + spawner
    return math.ceil(total / 10), {"biters": round(sum(units.values())), "biter": biter, "worm": worm, "spawner": spawner}


def pick_ammo(sv, cf, stock_counts, workers, g):
    """The turret ammunition: piercing when the chests hold what this nest takes, else firearm
    magazines when no worm is armoured against them; None when neither is there."""
    for ammo in AMMOS:
        need = creep_carry(sv, cf, ammo, workers, g)
        if stock_counts.get(ammo, 0) >= need:
            return ammo
    return None


def creep_carry(sv, cf, ammo, workers, g):
    """Magazines the squad carries: 1.6 x the estimate, at least each turret's load + reserve."""
    return workers * (g * LOAD + creep_spare(sv, cf, ammo, workers, g))


def creep_spare(sv, cf, ammo, workers, g):
    total = math.ceil(creep_ammo(sv, cf, ammo)[0] * 1.6)
    return max(RESERVE + OWN, math.ceil(total / workers) - g * LOAD)


# --- a worm step: from outside its range, or a salvo from just inside it --------------------

def strike_depth(worm, turret_range):
    """How far inside the worm's range a worker must stand to set turrets in turret range of it."""
    return max(0.0, worm["range"] + WORM_MARGIN - REACH_USED - (turret_range - RANGE_USED))


def kill_order(targets, k, cf, ammo):
    """The worms a step's turrets fight, in the order that keeps the damage they take least:
    the most worm fire removed per second of killing first (Smith's rule). [(worm, kill s)]."""
    rows = [(w, w["hp"] / (k * turret_dps(cf, ammo, w["name"]))) for w in targets]
    rows.sort(key=lambda r: -worm_dps(cf, r[0]["name"]) / r[1])
    return rows


def priority(names, cf, ammo="piercing-rounds-magazine"):
    """Turret target priority by worm name, in kill_order's order (one worm of each name)."""
    return [w["name"] for w, _ in kill_order([{"name": n, "hp": cf["hp"].get(n, 200)} for n in sorted(set(names))],
                                             1, cf, ammo)]


def salvo_numbers(worm, inside, k, cf, ammo, others=()):
    """Safety of one worm step: the worker walks `inside` tiles into the worm's range (0: it
    never enters), sets k turrets (a place and a put each, one tick apart) and walks out; the
    turrets kill the worm and every other worm that reaches them (`others`), in kill_order,
    from TURRET_SETUP on. Worst case: all that fire lands on one turret, and on the worker
    while it is inside. Returns the expected damage and the margins (HP / damage)."""
    dps = worm_dps(cf, worm["name"])
    exposure = 2 * inside / cf["run"] + 2 * k / 60 + PATH_SLACK if inside > 0 else 0.0
    t, turret = TURRET_SETUP, 0.0
    for w, secs in kill_order([worm] + list(others), k, cf, ammo):
        t += secs
        turret += worm_dps(cf, w["name"]) * t
    worker = worm_on_worker(cf, worm["name"]) * exposure   # through the worker's armour (cf["worn"])
    return {"worm_dps": dps, "exposure": exposure, "kill": t, "worker_damage": worker, "turret_damage": turret,
            "worker_margin": worker_pool(cf) / worker if worker else math.inf,
            "turret_margin": cf["turret_hp"] / turret if turret else math.inf,
            "turret_dps": turret_dps(cf, ammo, worm["name"]), "turrets": k, "others": len(others)}


def salvo_ok(n):
    """The worker's margin at least SAFETY (2: it also stays above the half health that pulls it
    back), the turret's at least TURRET_SAFETY (no turret is lost even if all worm fire lands on it)."""
    return n["worker_margin"] >= SAFETY and n["turret_margin"] >= TURRET_SAFETY


def margin(n):
    return min(n["worker_margin"] / SAFETY, n["turret_margin"] / TURRET_SAFETY)


def reaching(sites, others):
    """The other worms whose range covers any of the sites."""
    return [o for o in others if any(d(t, xy(o)) <= o["range"] for t in sites)]


def worm_step(worm, worms, spawners, toward, tr, g, cf, ammo, pick=True, pair=False, avoid=()):
    """How to kill `worm` now: {'kind': 'creep'|'salvo', stand, (pre), sites, numbers} or None.
    creep: the worker never enters any worm's range (build reach bridges the gap).
    salvo: the worm out-ranges turret range + reach; the worker waits at `pre` just outside its
    range, steps in to `stand` (outside every other worm's range), sets all its turrets at once
    and steps back out; enough turrets out-trade the worm before it kills one. With pair, two
    workers do it together from two sides (2 g turrets): {'pair': [step, step]}.
    pick=False: geometry only (no game call, no sites)."""
    others = [o for o in worms if o is not worm]
    if strike_depth(worm, tr) <= 0:
        parts = []
        for _ in range(2 if pair else 1):
            s = worm_stand(worm, worms, spawners, toward, tr, away=[p["stand"] for p in parts])
            if not s:
                return None
            taken = list(avoid) + [t for p in parts for t in p["sites"]]
            sites = pick_sites(s, g, *worm_rule(worm, tr, others), 2, avoid=[s] + taken) if pick else []
            sites = [t for t in sites if all(max(abs(t[0] - u[0]), abs(t[1] - u[1])) >= 2 for u in taken)]
            if pick and len(sites) < 2:
                return None
            parts.append({"kind": "creep", "stand": s, "sites": sites})
        both = [t for p in parts for t in p["sites"]]
        n = salvo_numbers(worm, 0, max(1, len(both) or g * len(parts)), cf, ammo, reaching(both, others))
        for p in parts:
            p["numbers"] = n
        if not pair:
            return parts[0]
        return {"kind": "creep", "pair": parts, "stand": parts[0]["stand"], "sites": both, "numbers": n}
    w = xy(worm)
    base = math.atan2(toward[1] - w[1], toward[0] - w[0])
    r_pre = worm["range"] + WORM_MARGIN
    best = tr - RANGE_USED + REACH_USED
    first = None
    for s_dist in (best - 0.5, best - 1.0, best - 1.5, best - 2.5):
        for step in range(0, 19):
            for sign in ((1,) if step == 0 or step == 18 else (1, -1)):
                a = base + sign * step * math.radians(10)
                pre = (round(w[0] + r_pre * math.cos(a), 1), round(w[1] + r_pre * math.sin(a), 1))
                stand = (round(w[0] + s_dist * math.cos(a), 1), round(w[1] + s_dist * math.sin(a), 1))
                if not (all(d(p, xy(o)) >= o["range"] + WORM_MARGIN for o in others for p in (pre, stand))
                        and all(d(p, xy(sp)) >= 12 for sp in spawners for p in (pre, stand))):
                    continue
                if first and d(stand, first["stand"]) < 6:
                    continue   # the pair's second worker: another side
                inside = worm["range"] - s_dist
                if not pick:
                    return {"kind": "salvo", "pre": pre, "stand": stand, "sites": [],
                            "numbers": salvo_numbers(worm, inside, g * (2 if pair else 1), cf, ammo)}
                taken = list(avoid) + (first["sites"] if first else [])
                sites = pick_sites(stand, g, *worm_rule(worm, tr, others), 2, avoid=[stand, pre] + taken)
                if len(sites) < g or any(max(abs(t[0] - u[0]), abs(t[1] - u[1])) < 2 for t in sites for u in taken):
                    continue
                one = {"kind": "salvo", "pre": pre, "stand": stand, "sites": sites, "inside": inside}
                if not pair:
                    one["numbers"] = salvo_numbers(worm, inside, g, cf, ammo, reaching(sites, others))
                    return one
                if not first:
                    first = one
                    continue
                both = first["sites"] + sites
                n = salvo_numbers(worm, max(first["inside"], inside), 2 * g, cf, ammo, reaching(both, others))
                first["numbers"] = one["numbers"] = n
                return {"kind": "salvo", "pair": [first, one], "pre": first["pre"], "stand": first["stand"],
                        "sites": both, "numbers": n}
    return None


def next_worm(worms, spawners, at, tr, g, cf, ammo, workers=1, candidates=6):
    """The next worm step: among the nearest live worms (then the rest), the first creep step,
    else salvo (one worker, then two together); first one where even a single turret could
    take all the fire (both margins >= SAFETY), else the first that is salvo_ok, else the
    safest found. Steps are worked out once each. Returns (worm, step) or None."""
    ranked = sorted(worms, key=lambda w: d(xy(w), at))
    tried = []
    for near in (ranked[:candidates], ranked[candidates:]):
        for kind, pair in (("creep", False), ("creep", True), ("salvo", False), ("salvo", True)):
            if pair and workers < 2:
                continue
            for w in near:
                if (kind == "creep") != (strike_depth(w, tr) <= 0):
                    continue
                step = worm_step(w, worms, spawners, at, tr, g, cf, ammo, pair=pair)
                if not step:
                    continue
                n = step["numbers"]
                if n["worker_margin"] >= SAFETY and n["turret_margin"] >= SAFETY:
                    return w, step
                tried.append((w, step))
        good = [r for r in tried if salvo_ok(r[1]["numbers"])]
        if good:
            return good[0]
    if not tried:
        return None
    return max(tried, key=lambda r: margin(r[1]["numbers"]))


# --- the dry plan --------------------------------------------------------------------------

def group_size(workers):
    return min(4, MAX_TURRETS // workers)


def stock_totals(info):
    t = Counter()
    for c in info["stock"]:
        if isinstance(c, dict):
            t.update(c)
    return t


def kit_for(workers, mags=RESERVE + OWN, ammo="firearm-magazine", info=None, turrets=None, fish=0,
            armour="light-armor", throw=None, suit=None):
    """Reserve each worker's kit from the depot and armoury chests: `turrets` gun turrets (default
    group_size), `mags` magazines of `ammo` in all (OWN of them go to its gun), a submachine gun,
    light armour, REPAIR repair packs and `fish` raw fish, and `suit` ({equipment: n}) for the
    armour's grid. Returns (kits, stock info, problem).
    Made turrets, magazines and repair packs are taken, never hand-crafted (MADE)."""
    info = info or depot_stock()
    stock = Stock(info)
    g = group_size(workers) if turrets is None else turrets
    kits = []
    for _ in range(workers):
        kit = Kit(stock)
        wanted = [{"item": "gun-turret"} for _ in range(g)]
        wanted += [{"item": "submachine-gun", "put": {ammo: mags}}, {"item": armour},
                   {"item": "repair-pack", "_count": REPAIR}]
        for item, n in sorted((suit or {}).items()):
            wanted.append({"item": item, "_count": n})
        if throw and throw[1]:
            wanted.append({"item": throw[0], "_count": throw[1]})
        if fish:
            wanted.append({"item": "raw-fish", "_count": fish})
        for ent in wanted:
            for _ in range(ent.pop("_count", 1)):
                problem = kit.add(dict(ent))
                if problem:
                    return kits, info, problem
        crafted = [r for r in kit.crafts if r in MADE]
        if crafted:
            short = ", ".join(f"{kit.crafts[r]} {r}" for r in crafted)
            return kits, info, f"the chests lack made {short} (bin/arsenal makes them; creep crafts none by hand)"
        kits.append(kit)
    return kits, info, None


def kit_orders(kit):
    cmds, at = [], None
    chests = SOURCES or DEPOTS
    for (i, item), n in sorted(kit.takes.items()):
        (cx, cy), stand = chests[i]["chest"], chests[i]["stand"]
        if stand != at:
            at = stand
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 1})
        cmds.append({"type": "take", "x": cx, "y": cy, "item": item, "count": n, "need": True})
    for recipe, runs in kit.ordered_crafts():
        cmds.append({"type": "craft", "recipe": recipe, "count": runs})
    return cmds


def ammo_estimate(sv):
    """Bullets the nest should take from a submachine gun wave (firearm magazines): (magazines, the parts)."""
    units = sum(sv["units"].values())
    spawners, worms = sv["spawners"], sv["worms"]
    biters = units + 5 * len(spawners)        # those standing there plus those spawned during the fight
    biter_bullets = biters * math.ceil(15 / BULLET) * 1.5   # several guns fire at one target: overkill
    worm_bullets = sum(w["hp"] / BULLET * 1.2 for w in worms)
    spawner_bullets = sum(s["hp"] / ((BULLET - 2) * 0.85) * 1.2 for s in spawners)  # armour 2 / 15 %, regenerates
    total = biter_bullets + worm_bullets + spawner_bullets
    return math.ceil(total / 10), {"biters": biters, "biter": biter_bullets, "worm": worm_bullets, "spawner": spawner_bullets}


def evolution_cost(sv):
    """Rise of the evolution factor for killing the nest's spawners. destroy_factor adds to the
    internal sum S (get_evolution_factor_by_killing_spawners: +0.002 each, measured); the factor is
    1 - 1/(1 + S) (wiki 敵 "EFの増加"; checked 2026-12-20: time 0.2474 + pollution 0.8712 + kill
    0.0680 -> 0.5427, as the game said), so each spawner raises it by (1 - EF)^2 * destroy_factor."""
    evo = sv.get("evolution", 0)
    s = evo / (1 - evo) if evo < 1 else 0
    return 1 - 1 / (1 + s + len(sv["spawners"]) * sv["destroy_factor"]) - evo


def worm_order(sv, stands, workers, g, tr, cf, ammo):
    """Worm steps in the order the run takes them (next_worm, each worker in turn).
    Returns (steps, problems): a step under SAFETY is listed as a problem."""
    at = list(stands)
    live = list(sv["worms"])
    steps, problems, order = [], [], 0
    while live:
        j = order % workers
        found = next_worm(live, sv["spawners"], at[j], tr, g, cf, ammo, workers)
        if not found:
            for w in live:
                problems.append(f"{w['name']} at ({w['x']:.0f},{w['y']:.0f}): no spot to set turrets from, "
                                f"outside every other worm's range")
            return steps, problems, True
        w, step = found
        step.update(worker=j, target=xy(w), range=w["range"], name=w["name"], hp=w["hp"])
        if "pair" in step:
            step["workers"] = [j, (j + 1) % workers]
        n = step["numbers"]
        if not salvo_ok(n):
            problems.append(f"{w['name']} at ({w['x']:.0f},{w['y']:.0f}): margins worker {n['worker_margin']:.1f} "
                            f"(least {SAFETY}), turret {n['turret_margin']:.1f} (least {TURRET_SAFETY})")
        steps.append(step)
        for i, part in enumerate(step.get("pair") or [step]):
            at[(j + i) % workers] = part.get("pre") or part["stand"]
        live = [o for o in live if o is not w]
        order += len(step.get("pair") or [step])
    return steps, problems, False


# --- strikes: no turret ever holds a position (2026-12-20) ---------------------------------
#
# The user's rules after the 10:31 run on the E nest (16 turrets on a "base line" 25-35 tiles
# out, 12 of them dry, 58 kills in 9 s, then everything withdrew because one worker was hurt):
#  * A turret cannot move. Against spawners that make units without end, a turret that holds a
#    position burns ammunition without end and is destroyed in the end; one set halfway, where
#    the nest reaches it but it does not reach the spawners, is the weakest thing there is.
#  * Attack with commitment: plan every strike to finish (rather too many turrets than too few),
#    carry reserves, replace losses on the spot, a hurt worker steps back and the others carry on,
#    withdraw only when what is left can no longer kill the targets, and once the worms are dead
#    do not leave while a spawner stands.
# So every step is a strike: turrets are set where they reach their targets at once (worms
# first, they out-range; then the spawners, all in reach at once if the ground allows), with
# enough turrets and magazines to kill every target in reach within a few seconds; then they are
# picked up at once and the squad moves to the next strike. strike_sim() works each strike out
# bullet by bullet from the game's numbers (creep_facts).

STRIKE_SECONDS = 8.0     # a planned strike's targets are dead this long after the turrets are set ("a few seconds")
STRIKE_LIMIT = 45.0      # seconds the simulation runs at most
STRIKE_SAFETY = 1.5      # ratio: HP / the damage of the turret that takes most in a planned strike (every enemy on its nearest turret)
LOST_SAFETY = 1.0        # ratio: under this a strike is lost (a turret could die before its targets do)
GROUP_MAX = 12           # turrets one worker sets in one worm strike (the lens in a worm's range holds ~4; the rest guard)
NEST_GROUP = 12          # ... in a spawner strike (no worm left: the whole build reach is free ground)
RESERVE_TURRETS = 2      # turrets each worker carries beyond the most it sets in a strike (losses replaced on the spot)
LOAD_SPARE = 1.5         # ratio: magazines loaded into a turret / the most a turret of the strike is expected to fire
AMMO_RESERVE = 0.5       # ratio: magazines carried beyond the plan's consumption (re-strikes, replacements)
WANDER = 0.0             # tiles a nest's units stand off their spawner towards us (0: they start at it; spawning_radius 2)
TURRET_HALF = 1.0        # a 2x2 turret: a worm whose range reaches this close to its centre can hit it
TURRET_LIFT = 0.7        # seconds the worms keep firing after a strike's targets die (poll 0.3 s, the pick-up orders)
STRIKE_POLL = 0.3        # seconds between two looks while a strike's turrets fire
STREAM_BASE = 1.0        # acid of one spitter stream before its damage_modifier (the API does not show a stream's damage)
HEALED = 0.9             # ratio: a worker that stepped back hurt rejoins at this share of its health
FISH = 10                # raw fish per worker when the chests hold any (a player eats one to heal)
STALLS = 3               # worm strikes in a row that kill nothing before the squad gives up (never once the worms are dead)
SLOTS = 80               # fallback: the character's main inventory (read from the game: inv)


def cheb(a, b):
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def unit_fact(cf, name):
    return (cf.get("units") or {}).get(name)


def unit_hit(cf, name):
    """Damage one attack of unit `name` does to a gun turret (the turret's resistances from the game).
    A spitter's stream carries its damage in the stream prototype, which the API does not show:
    STREAM_BASE acid times the attack's damage_modifier (12 / 24 / 36 for small / medium / big)."""
    u = unit_fact(cf, name)
    if not u:
        return 0.0
    res = cf.get("turret_res") if isinstance(cf.get("turret_res"), dict) else {}
    dmg = _list(u.get("damage")) or [[STREAM_BASE * (u.get("mod") or 1), "acid"]]
    total = 0.0
    for amount, kind in dmg:
        r = res.get(kind) if isinstance(res.get(kind), dict) else {}
        total += max(0.0, amount - r.get("decrease", 0)) * (1 - r.get("percent", 0))
    return total


MELEE = 3.0              # tiles: a unit with a shorter attack range bites (it needs room round the turret)


def melee_room(cf, u):
    """How many melee units of this size fit round one gun turret: the ring at its attack range
    off the turret's collision box (0.7), one unit diameter each (prototype radius)."""
    r = u.get("radius") or 0.4
    ring = 2 * math.pi * ((cf.get("turret_box") or 0.7) + u.get("range", 1) + r)
    return max(1, math.floor(ring / (2 * r)))


def unit_dps(cf, name):
    u = unit_fact(cf, name)
    return unit_hit(cf, name) * 60 / u["cooldown"] if u else 0.0


def fire_of(cf, name):
    """Damage per second `name` does to one turret: worms (measured), units (prototypes), spawners none."""
    if name.endswith("worm-turret"):
        return worm_dps(cf, name)
    return unit_dps(cf, name)


def threat_rank(cf, ammo, names):
    """Turret target priority over everything a strike meets (Smith's rule, as kill_order): the
    most fire removed per second of killing first. Small units, then worms and bigger units,
    spawners (no fire) last. The module sets the same list on every turret it is told about."""
    def value(n):
        kill = cf["hp"].get(n, 100) / max(1e-6, turret_dps(cf, ammo, n))
        return fire_of(cf, n) / kill
    return sorted(set(names), key=lambda n: (-value(n), n))


def spawn_seconds(cf, name, evo):
    """Seconds between two units of one spawner at this evolution (spawn_cooldown: min at 0, max at 1)."""
    sp = (cf.get("spawner") or {}).get(name) or {}
    c = sp.get("cool") if isinstance(sp.get("cool"), dict) else {"min": 360, "max": 150}
    return (c["min"] + (c["max"] - c["min"]) * evo) / 60


def spawner_mix(cf, name, evo):
    weights = {u: _weight(pts, evo) for u, pts in (cf["spawn"].get(name) or {}).items()}
    total = sum(weights.values()) or 1.0
    return {u: w / total for u, w in weights.items() if w > 0} or {"small-biter": 1.0}


class Brood:
    """The units one spawner makes, in its shares at this evolution, without dice (largest remainder)."""

    def __init__(self, mix):
        self.mix, self.acc = mix, Counter()

    def next(self):
        for u, s in self.mix.items():
            self.acc[u] += s
        u = max(self.acc, key=lambda k: (self.acc[k], k))
        self.acc[u] -= 1
        return u


def spawner_name(s, known=()):
    """state() rows of an older module carry no name: the surveyed spawner at that spot."""
    if s.get("name"):
        return s["name"]
    for k in known:
        if d(xy(k), xy(s)) < 1:
            return k["name"]
    return "biter-spawner"


def refill(spawners, cf, evo):
    """The units the live spawners keep around them (max_count_of_owned_units each, in their mix):
    by the next strike (a strike and the walk take longer than 7 spawn cooldowns) they are back."""
    out = []
    for s in spawners:
        b = Brood(spawner_mix(cf, s["name"], evo))
        owned = int(((cf.get("spawner") or {}).get(s["name"]) or {}).get("owned", 7))
        out += [(b.next(), xy(s)) for _ in range(owned)]
    return out


def defenders_from(units, spawners, worms):
    """The surveyed units by name, placed round the live spawners (round robin)."""
    homes = [xy(s) for s in spawners] or [xy(w) for w in worms] or [(0.0, 0.0)]
    names = [n for n, c in sorted(units.items()) for _ in range(int(c))]
    return [(n, homes[i % len(homes)]) for i, n in enumerate(names)]


# --- the garrison's reach (2026-12-20, docs/assault.md "reach") ----------------------------
#
# Strike 1 on the east nest (378,173) was planned with margins >= 1.5 and lost all four workers
# within 16 s, before a turret stood. The rally point (323,145) lay behind a 70-tile cliff
# (348,122)-(309,190); the real walks went round its south end, 100-123 tiles instead of the
# 26-34 the plan drew as straight lines, through ground the garrison sees (unit vision 30; the
# home garrison stands up to 14 tiles off its spawners), and the workers met 85 units (42 medium
# and big spitters: 11.5 and 17.3 acid a second each through light armour) in the open, while
# strike_sim had every unit run at a turret standing from t = 0 and no worker take a hit.
# Now (wiki タレット 攻略用タレット運用: set turrets at the edge of the enemies' reaction range,
# then leapfrog forward; 敵 終盤: lure the garrison onto many turrets first):
#   * quiet ground: outside every worm's range, beyond vision + spread of every spawner (the home
#     garrison) and vision of every roaming unit. Every walk goes through quiet ground over the
#     known map (Ground: world.db cliffs, water, buildings), never a straight line through a cliff;
#   * a strike begins at quiet stages, one per worker behind its stand; the workers step in
#     together and set their turrets at once (PLACE_SECONDS each);
#   * the garrison reacts when they step in and runs at the nearest of our turrets *and workers*
#     (a turret only once it is set); the turrets and guns shoot it where it stands. The workers'
#     damage (through their armour) is a hard rule: ok needs SAFETY, a run needs WORKER_HOLD.

VISION = 30.0            # tiles: a unit goes for a character this close (prototype vision_distance, read)
SPREAD_DEFAULT = 12.0    # tiles the home garrison stands off its spawners when the survey has no positions
SPREAD_MIN, SPREAD_MAX = 4.0, 20.0
HOME_RADIUS = 20.0       # a unit this near a spawner is at home; one further out roams (and is a home itself)
REACT_MARGIN = 2.0       # tiles a quiet point keeps beyond the reach
PLACE_SECONDS = 4 / 60   # one turret set and loaded (crew place + put, a tick each and one command a tick, x2)
STAGE_BACK = 70.0        # tiles a stage may lie behind its stand (a spawner strike stands in the nest)
WORKER_HOLD = 1.25       # ratio: worker HP / its worst-case damage under which no strike is run
GROUND_RADIUS = 120      # tiles round the nest centre the walks' grid covers (world.db)
LEG = 24                 # tiles: the longest straight leg of a walk (crew asks the pathfinder for each)


def vision(cf):
    return max([u.get("vision") or 0 for u in (cf.get("units") or {}).values() if isinstance(u, dict)]
               or [0]) or VISION


def spread_of(sv):
    """Tiles the home garrison stands off its spawners: the 90th percentile of the surveyed units
    within HOME_RADIUS of a spawner (SPREAD_MIN..SPREAD_MAX), SPREAD_DEFAULT without positions."""
    at, sps = sv.get("units_at"), [xy(s) for s in sv.get("spawners") or []]
    if not at or not sps:
        return SPREAD_DEFAULT if sps else 0.0
    near = sorted(min(d((u[1], u[2]), p) for p in sps) for u in at)
    home = [x for x in near if x <= HOME_RADIUS]
    if not home:
        return SPREAD_DEFAULT
    return max(SPREAD_MIN, min(SPREAD_MAX, home[min(len(home) - 1, int(0.9 * len(home)))]))


def roam_of(units_at, spawners):
    """Where the units away from home stand (each roaming unit's spot rounded to 4 tiles, once)."""
    sps = [xy(s) for s in spawners]
    out = set()
    for u in units_at or []:
        p = (u[1], u[2])
        if not sps or min(d(p, q) for q in sps) > HOME_RADIUS:
            out.add((round(p[0] / 4) * 4.0, round(p[1] / 4) * 4.0))
    return sorted(out)


def reach(cf):
    """How near a live spawner a worker may come unseen: vision + spread + REACT_MARGIN."""
    return vision(cf) + cf.get("spread", SPREAD_DEFAULT) + REACT_MARGIN


def noise(p, spawners, worms, cf):
    """How far inside the nest's reach point p lies (0: quiet): a worm's range + WORM_MARGIN,
    the home garrison's reach round every spawner, a roaming unit's vision + REACT_MARGIN."""
    r = reach(cf)
    v = vision(cf) + REACT_MARGIN
    out = 0.0
    for w in worms:
        out = max(out, w["range"] + WORM_MARGIN - d(p, xy(w)))
    for s in spawners:
        out = max(out, r - d(p, xy(s)))
    for q in cf.get("roam") or ():
        out = max(out, v - d(p, q))
    return out


def quiet(p, spawners, worms, cf):
    return noise(p, spawners, worms, cf) <= 0


GROUND = None   # the Ground of the plan or run in hand: a step in is a straight walk over it


def run_length(a, b):
    """Tiles a worker runs from a to b: round cliffs and water on the known map (GROUND), else straight."""
    if GROUND is None:
        return d(a, b)
    got = GROUND.length(a, b)
    return got if got is not None else math.inf


def open_at(p):
    """A worker can stand at p on the known map (no cliff, water or building cell; True without a map)."""
    if GROUND is None:
        return True
    i = GROUND.g.index(*p)
    return i is None or not GROUND.base[i]


def stage_for(stand, spawners, worms, cf):
    """The quiet point a worker waits at before it steps in to `stand`: straight behind it (away
    from the nest), or up to 60 degrees aside, the nearest first; the straight step in crosses no
    worm's range and nothing blocked on the known map (GROUND: a cliff, water). None within
    STAGE_BACK."""
    if not open_at(stand):
        return None
    if quiet(stand, spawners, worms, cf):
        return stand
    pts = spawners or worms
    if not pts:
        return stand
    c = centre_of(pts)
    base = math.atan2(stand[1] - c[1], stand[0] - c[0])
    best = None
    for k in (0, 1, -1, 2, -2, 3, -3):
        a_ = base + k * math.radians(20)
        u = (math.cos(a_), math.sin(a_))
        for r in range(1, int(STAGE_BACK) + 1):
            p = (round(stand[0] + u[0] * r, 1), round(stand[1] + u[1] * r, 1))
            if GROUND is not None and not GROUND.clear(p, stand):
                break   # a cliff or water between: further out on this bearing is no better
            if quiet(p, spawners, worms, cf):
                if clear_line(p, stand, worms) and open_at(p) and (best is None or r < best[0]):
                    best = (r, p)
                break
    return best[1] if best else None


def step_in(part, cf):
    """Seconds from leaving the stage to the part's last turret set: the walk in (stage, the
    salvo's waiting spot, the stand) and PLACE_SECONDS a turret."""
    pts = [p for p in (part.get("stage"), part.get("pre"), part["stand"]) if p]
    walk = sum(d(a, b) for a, b in zip(pts, pts[1:]))
    return walk / cf.get("run", 9.0) + len(part["sites"]) * PLACE_SECONDS


def cut_legs(points, start):
    """The walk start -> points cut into straight legs of at most LEG tiles."""
    out, at = [], start
    for p in points:
        n = max(1, math.ceil(d(at, p) / LEG))
        for k in range(1, n + 1):
            out.append((round(at[0] + (p[0] - at[0]) * k / n, 1), round(at[1] + (p[1] - at[1]) * k / n, 1)))
        at = p
    return out


class Ground:
    """The ground round a nest from world.db (cliffs and water block; route.build_grid), read once:
    walks through quiet ground only (Ground.path), the way a worker really goes."""

    def __init__(self, centre, radius=GROUND_RADIUS, db=None):
        from . import route
        self.route = route
        c, m = centre, max(1.0, radius - route.MARGIN)
        if db is None:
            from . import world
            with world.reading() as db_:
                self.g = route.build_grid(db_, (c[0] - m, c[1] - m), (c[0] + m, c[1] + m))
        else:
            self.g = route.build_grid(db, (c[0] - m, c[1] - m), (c[0] + m, c[1] + m))
        self.base = bytes(self.g.blocked)
        self._masks = {}
        self._runs = {}
        self._labels = {}

    def clear(self, a, b):
        """Nothing blocked (cliff, water, a building) on the straight walk from a to b; ground
        beyond the grid counts as open."""
        g = self.g
        i, j = g.index(*a), g.index(*b)
        if i is None or j is None:
            return True
        return not any(self.base[c] for c in self.route._line(g, i, j) if c not in (i, j))

    def length(self, a, b):
        """Tiles of the walk from a to b round cliffs and water only (a run that ignores the
        nest's reach: a bait running back); None when there is none on the known map."""
        g = self.g
        s, t = g.index(*a), g.index(*b)
        if s is None or t is None or s == t or self.clear(a, b):
            return d(a, b)
        key = (s, t)
        if key not in self._runs:
            blocked = g.blocked
            g.blocked = bytearray(self.base)
            try:
                g.blocked[s] = g.blocked[t] = 0
                cells = self.route.astar(g, s, t)
                pts = [a] + [g.centre(c) for c in self.route.smooth(g, cells)[1:-1]] + [b] if cells else None
            finally:
                g.blocked = blocked
            self._runs[key] = sum(d(p, q) for p, q in zip(pts, pts[1:])) if pts else None
        return self._runs[key]

    def mask(self, spawners, worms, cf):
        key = (tuple(xy(s) for s in spawners), tuple((xy(w), w["range"]) for w in worms),
               tuple(cf.get("roam") or ()), round(reach(cf), 1))
        m = self._masks.get(key)
        if m is None:
            g = self.g
            m = bytearray(self.base)
            for i in range(g.w * g.h):
                # a cell is closed when its centre lies more than 0.7 cell inside: its quiet corner
                # is still REACT_MARGIN off the reach (a strip between a cliff and the reach stays open)
                if not m[i] and noise(g.centre(i), spawners, worms, cf) > g.cell * 0.7:
                    m[i] = 1
            if len(self._masks) > 16:
                self._masks.clear()
            self._masks[key] = m
        return m

    def labels(self, spawners, worms, cf):
        """Connected quiet ground (8-neighbours, no squeezing between two blocked cells): a label per cell."""
        m = self.mask(spawners, worms, cf)
        key = id(m)
        got = self._labels.get(key)
        if got is not None and got[0] is m:
            return got[1]
        g = self.g
        w, h = g.w, g.h
        lab = [0] * (w * h)
        n = 0
        for i0 in range(w * h):
            if m[i0] or lab[i0]:
                continue
            n += 1
            lab[i0] = n
            stack = [i0]
            while stack:
                i = stack.pop()
                x, y = i % w, i // w
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    nx, ny = x + dx, y + dy
                    if not (0 <= nx < w and 0 <= ny < h):
                        continue
                    j = ny * w + nx
                    if m[j] or lab[j] or (dx and dy and (m[y * w + nx] or m[ny * w + x])):
                        continue
                    lab[j] = n
                    stack.append(j)
        if len(self._labels) > 16:
            self._labels.clear()
        self._labels[key] = (m, lab)
        return lab

    def reachable(self, a, b, spawners, worms, cf):
        """Whether a quiet walk from a to b exists (cheap, for the planners' choices); a point off
        the grid counts as reachable. A noisy end is joined through its quiet neighbours."""
        g = self.g
        lab = self.labels(spawners, worms, cf)

        def tags(p):
            i = g.index(*p)
            if i is None:
                return None
            if lab[i]:
                return {lab[i]}
            x, y = i % g.w, i // g.w
            return {lab[(y + dy) * g.w + x + dx] for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                    if 0 <= x + dx < g.w and 0 <= y + dy < g.h and lab[(y + dy) * g.w + x + dx]}

        ta, tb = tags(a), tags(b)
        if ta is None or tb is None:
            return True
        return bool(ta & tb)

    def path(self, a, b, spawners, worms, cf):
        """(waypoints after a up to b, length in tiles) through quiet ground, or None when the
        known map has no such way. a and b may be noisy themselves (a stand, a corpse): only their
        own cells are opened."""
        g = self.g
        s, t = g.index(*a), g.index(*b)
        if s is None or t is None:
            return None
        if s == t:
            return [b], d(a, b)
        blocked = g.blocked
        g.blocked = bytearray(self.mask(spawners, worms, cf))
        try:
            g.blocked[s] = g.blocked[t] = 0
            cells = self.route.astar(g, s, t)
            if cells is None:
                return None
            pts = [g.centre(c) for c in self.route.smooth(g, cells)[1:-1]] + [b]
        finally:
            g.blocked = blocked
        pts = cut_legs(pts, a)
        return pts, sum(d(p, q) for p, q in zip([a] + pts, pts))


INTERCEPT_DT = 0.1       # seconds: the time step of intercept()


def walker_at(points, speed, t):
    """Where a worker walking `points` at `speed` from t = 0 stands at time t (the last point after)."""
    left = max(0.0, t) * speed
    for a, b in zip(points, points[1:]):
        leg = d(a, b)
        if left <= leg:
            f = left / leg if leg else 1.0
            return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
        left -= leg
    return tuple(points[-1])


def intercept(p, speed, reach, t0, points, wspeed, latest):
    """The first time from t0 a unit at p (running at `speed`, biting from `reach` tiles) can be at
    the worker that walks `points` at `wspeed` from t = 0: the least t with
    d(p, worker(t)) - reach <= speed (t - t0). `latest`: when it would stand at the end point; the
    worker is there from the end of its walk, so the answer is at most the later of the two."""
    walked = sum(d(a, b) for a, b in zip(points, points[1:])) / max(wspeed, 0.1)
    latest = max(latest, walked)
    t = max(t0, 0.0)
    while t < latest:
        if d(p, walker_at(points, wspeed, t)) - reach <= speed * (t - t0):
            return t
        t += INTERCEPT_DT
    return latest


def strike_sim(sites, worms, spawners, kind, defenders, cf, ammo, evo, tr, targets=None,
               limit=STRIKE_LIMIT, setup=TURRET_SETUP, gunners=(), lure=False, born=None, owners=None,
               walks=None):
    """One strike, bullet by bullet. `sites`: the turrets, set at t = 0, firing from `setup` at
    turret_rate. `worms`, `spawners`: everything alive in the nest. The strike's targets are the
    live ones of `kind` ('worm' or 'spawner') within turret range of a turret (or the positions
    `targets`). defenders: [(unit, (x, y))] standing round the nest; every live spawner also
    makes a unit every spawn_seconds from t = 0. Every enemy fires at the turret nearest to it,
    as turret targeting does: a unit runs (its speed, from WANDER tiles off its home) at the
    turret nearest its home and fires from its attack range (the turrets can shoot it from
    turret range on); a worm fires at the nearest turret within its range, from t = 0 until
    TURRET_LIFT after the targets die (the pick-up). Turrets shoot in threat_rank order.
    Spawners regenerate. The damage is counted per turret; the strike's is the worst turret's,
    and STRIKE_SAFETY stands on top of it (a turret that dies sends its attackers to the next).
    gunners: where the strike's workers stand; each fires its submachine gun (the same rounds,
    the bullet research but not the turret one) at units attacking a turret within FIRE_REACH.
    lure: the kill box (lure_sim): no structure is a target, the spawners' new units stay at home
    (only the garrison that was called comes), and the sim runs until every defender is dead.
    The workers (gunners) are targets too ("reach"): t = 0 is when they step in from their quiet
    stages; born[i] is when turret i is set (default 0; the kill box's turrets stand already:
    -inf); owners[i] the gunner who sets it. A defender starts cf["spread"] tiles off its home
    towards its target and runs at the nearest of the turrets and workers; one that would reach
    a turret before it is set goes for the worker setting it. A unit at a worker hits it through
    its armour (unit_on_worker) until a turret within range of where it stands or a gun within
    FIRE_REACH kills it. worker_damage / worker_margin: the worst worker's.
    walks[g]: (points, speed) of gunner g's step in (its stage first, its stand last; t = 0 at the
    stage). A unit going for that worker bites from when it can first reach the worker on that
    walk (intercept), not from when it would stand at the worker's stand: the worker is not there
    yet (2026-12-20: every unit near the stand was counted biting from t = 0 while its worker was
    still 34 tiles out, which put every small nest's worker margin under 1).
    Returns the numbers, or None when no target is in reach."""
    k = len(sites)
    if not k:
        return None
    born = list(born) if born is not None else [0.0] * k
    set_at = max(born + [0.0])
    limit = limit + set_at
    spread = cf.get("spread", 0.0)
    stands = list(gunners)
    rate = turret_rate(cf)
    dt = 1.0 / rate
    mags = (cf.get("mag") or {}).get(ammo, 10)
    spawn_units = {u for s in spawners for u in spawner_mix(cf, s["name"], evo)}
    order = threat_rank(cf, ammo, [w["name"] for w in worms] + [s["name"] for s in spawners]
                        + [n for n, _ in defenders] + list(spawn_units))
    if not order:
        order = []
    rank = {n: i for i, n in enumerate(order)}
    hit = {n: turret_hit(cf, ammo, n) for n in order}
    structs = []
    for w in worms:
        structs.append({"kind": "worm", "name": w["name"], "p": xy(w), "hp": float(w["hp"]), "range": w["range"],
                        "dps": worm_dps(cf, w["name"]), "heal": 0.0})
    for s in spawners:
        sp = (cf.get("spawner") or {}).get(s["name"]) or {}
        structs.append({"kind": "spawner", "name": s["name"], "p": xy(s), "hp": float(s["hp"]), "max": float(s["hp"]),
                        "dps": 0.0, "heal": sp.get("heal", 1.2), "cool": spawn_seconds(cf, s["name"], evo),
                        "next": 0.0, "brood": Brood(spawner_mix(cf, s["name"], evo))})
    in_reach = [sorted((j for j, s in enumerate(structs) if d(t, s["p"]) <= tr),
                       key=lambda j: (rank[structs[j]["name"]], d(t, structs[j]["p"]))) for t in sites]
    # a unit at the turret it attacks is in range of the turrets within turret range of that one
    covers = [[d(sites[i], sites[j]) <= tr for j in range(k)] for i in range(k)]
    guns = [[d(g, sites[j]) <= FIRE_REACH for j in range(k)] for g in gunners]
    gun_rate = 60 / 6 * (1 + cf.get("speed", 0))       # submachine gun: cooldown 6 ticks, shooting speed research
    gun_hit = {n: per_bullet(cf["ammo"][ammo], cf["ammo_bonus"], cf["res"].get(n)) for n in order}
    gun_due = [0.0] * len(gunners)
    fire_on = [[] for _ in sites]
    for j, s in enumerate(structs):
        if s["kind"] == "worm":
            near_t = min(range(k), key=lambda i: d(sites[i], s["p"]))
            if d(sites[near_t], s["p"]) <= s["range"] + TURRET_HALF:
                fire_on[near_t].append(j)
    if targets is None:
        goal = {j for j, s in enumerate(structs) if s["kind"] == kind and any(j in r for r in in_reach)}
    else:
        goal = {j for j, s in enumerate(structs) if any(d(s["p"], p) < 0.5 for p in targets)}
        if len(goal) < len(targets) or not all(any(j in r for r in in_reach) for j in goal):
            return {"done": False, "kill": None, "seconds": limit, "worst": math.inf, "margin": 0.0, "targets": [],
                    "killed": [], "bullets": [0] * k, "mags": [0] * k, "spawned": 0, "units": 0, "turrets": k,
                    "unit_damage": 0.0, "brood_damage": 0.0, "worm_damage": 0.0, "rate": 0.0, "fired": 0}
    if not goal and not lure:
        return None

    by_dist = {}
    crowd = Counter()   # melee units alive at each turret

    def aim(p, u):
        """The nearest turret with room for one more melee unit round it (the rest go on to the next)."""
        if p not in by_dist:
            by_dist[p] = sorted(range(k), key=lambda i: d(p, sites[i]))
        order_ = by_dist[p]
        if u.get("range", 1) >= MELEE:
            return order_[0], d(p, sites[order_[0]])
        room = melee_room(cf, u)
        for i in order_:
            crowd[i] = sum(1 for v in units if v["on"] == i and v["melee"] and v["hp"] > 0)
            if crowd[i] < room:
                return i, d(p, sites[i])
        return order_[0], d(p, sites[order_[0]])

    units = []

    def add(name, p, t0, brood):
        u = unit_fact(cf, name) or {"range": 1, "speed": 10, "cooldown": 60}
        p = tuple(p)
        i, dist = aim(p, u)
        speed = max(0.5, u.get("speed") or 10)
        off = WANDER if brood else max(WANDER, spread)   # a new unit starts at its spawner
        rng = u.get("range", 1)
        g = None
        if stands:
            gw = min(range(len(stands)), key=lambda j: d(p, stands[j]))
            # the worker when it is nearer than every turret, or when the turret is not set yet
            # by the time the unit would be there (it goes for the worker setting it)
            late = t0 + max(0.0, dist - rng - off) / speed < born[i]
            if d(p, stands[gw]) < dist or late:
                g = owners[i] if (late and owners and owners[i] is not None and d(p, stands[gw]) >= dist) else gw
        if g is not None:
            tp = stands[g]
            dist = d(p, tp)
            uu = unit(p[0] - tp[0], p[1] - tp[1])
            pos = (tp[0] + uu[0] * rng, tp[1] + uu[1] * rng)
            cov = [d(sites[j], pos) <= tr for j in range(k)]
            gun = [d(q, pos) <= FIRE_REACH for q in gunners]
        else:
            cov = covers[i]
            gun = [guns[j][i] for j in range(len(gunners))]
        arrive = t0 + max(0.0, dist - rng - off) / speed
        if g is not None and walks and g < len(walks) and walks[g]:
            arrive = intercept(p, speed, rng + off, t0, walks[g][0], walks[g][1], arrive)
        units.append({"name": name, "hp": float(cf["hp"].get(name, 15)), "rank": rank.get(name, 0),
                      "arrive": arrive,
                      "seen": t0 + max(0.0, dist - tr - off) / speed,
                      "dps": unit_dps(cf, name), "wdps": unit_on_worker(cf, name) if g is not None else 0.0,
                      "brood": brood, "on": i if g is None else None, "worker": g,
                      "melee": u.get("range", 1) < MELEE and g is None, "cov": cov, "gun": gun})

    for name, p in defenders:
        add(name, p, 0.0, False)
    dmg_w, dmg_u, dmg_b = [0.0] * k, [0.0] * k, [0.0] * k
    dmg_k = [0.0] * len(stands)
    bullets = [0] * k
    spawned, kill_t, done_t, t = 0, None, None, 0.0
    while t <= limit:
        for s in structs:
            if s["kind"] == "spawner" and s["hp"] > 0 and not lure:
                while s["next"] <= t:
                    add(s["brood"].next(), s["p"], s["next"], True)
                    s["next"] += s["cool"]
                    spawned += 1
        here = [u for u in units if u["hp"] > 0 and u["seen"] <= t]
        for u in here:
            if u["arrive"] <= t:
                if u["worker"] is not None:
                    dmg_k[u["worker"]] += dt * u["wdps"]
                    u["dealt"] = u.get("dealt", 0.0) + dt * u["wdps"]
                    continue
                dmg_u[u["on"]] += dt * u["dps"]
                if u["brood"]:
                    dmg_b[u["on"]] += dt * u["dps"]
        for i in range(k):
            if t >= born[i]:
                dmg_w[i] += dt * sum(structs[j]["dps"] for j in fire_on[i] if structs[j]["hp"] > 0)
        if t >= min(born) + setup:
            here.sort(key=lambda u: (u["rank"], u["arrive"]))
            for i in range(k):
                if t < born[i] + setup:
                    continue
                cu = next((u for u in here if u["hp"] > 0 and u["cov"][i]), None)
                su = next((j for j in in_reach[i] if structs[j]["hp"] > 0), None)
                if su is not None and (cu is None or rank[structs[su]["name"]] < cu["rank"]):
                    structs[su]["hp"] -= hit[structs[su]["name"]]
                elif cu is not None:
                    cu["hp"] -= hit.get(cu["name"]) or turret_hit(cf, ammo, cu["name"])
                else:
                    continue
                bullets[i] += 1
        # the workers' guns fire from the start (crew.lua: the nearest enemy within FIRE_REACH)
        here.sort(key=lambda u: (u["rank"], u["arrive"]))
        for g in range(len(gunners)):
            gun_due[g] += gun_rate * dt
            while gun_due[g] >= 1:
                gun_due[g] -= 1
                cu = next((u for u in here if u["hp"] > 0 and u["gun"][g]), None)
                if cu is None:
                    gun_due[g] = 0.0
                    break
                cu["hp"] -= gun_hit.get(cu["name"]) or 0.5
        for s in structs:
            if s["kind"] == "spawner" and 0 < s["hp"] < s["max"]:
                s["hp"] = min(s["max"], s["hp"] + s["heal"] * dt)
        if lure:
            if not any(u["hp"] > 0 for u in units):
                kill_t = done_t = t
                break
            t += dt
            continue
        if kill_t is None and all(structs[j]["hp"] <= 0 for j in goal):
            kill_t = t
        if kill_t is not None and not any(u["hp"] > 0 and u["seen"] <= t for u in units):
            done_t = t
            break
        t += dt
    if kill_t is not None:   # the worms that out-live the strike fire on until its turrets are picked up
        lift = (done_t if done_t is not None else t) + TURRET_LIFT - t
        for i in range(k):
            dmg_w[i] += max(0.0, lift) * sum(structs[j]["dps"] for j in fire_on[i] if structs[j]["hp"] > 0)
    total = [a + b for a, b in zip(dmg_w, dmg_u)]
    w_i = max(range(k), key=lambda i: total[i])
    worst = total[w_i]
    live_sp = [s for s in structs if s["kind"] == "spawner"]
    wk = max(dmg_k, default=0.0)
    if kill_t is not None:
        kill_t = max(0.0, kill_t - set_at)
    if done_t is not None:
        done_t = max(0.0, done_t - set_at)
    return {"done": done_t is not None, "kill": kill_t, "seconds": done_t if done_t is not None else limit - set_at,
            "set_at": set_at, "worker_damage": wk, "worker_hits": dmg_k,
            "worker_units": [(u["name"], u["worker"], round(u["arrive"], 1), round(u.get("dealt", 0.0)), u["brood"])
                             for u in units if u.get("dealt")],
            "worker_margin": worker_pool(cf) / wk if wk > 0 else math.inf,
            "worst": worst, "margin": cf["turret_hp"] / worst if worst else math.inf,
            "targets": [structs[j]["p"] for j in sorted(goal)],
            "target_names": Counter(structs[j]["name"] for j in goal),
            "killed": [s["p"] for s in structs if s["hp"] <= 0],
            "bullets": bullets, "mags": [math.ceil(b / mags) for b in bullets], "fired": math.ceil(sum(bullets) / mags),
            "spawned": spawned, "units": len(units), "defenders": len(defenders), "turrets": k,
            "unit_damage": dmg_u[w_i], "brood_damage": max(dmg_b), "worm_damage": dmg_w[w_i],
            "rate": sum(1 / s["cool"] for s in live_sp), "spawners": len(live_sp)}


def judge(parts, worms, spawners, kind, defenders, cf, ammo, evo, tr, targets=None, extra=()):
    """strike_sim on the parts' turrets, plus the workers' exposure in salvo parts. ok: done, every
    turret keeps STRIKE_SAFETY, the targets dead within STRIKE_SECONDS, salvo workers keep SAFETY.
    extra: turrets that stand already (the kill box): they fire and take bites, they are no part."""
    sites = [t for p in parts for t in p["sites"]] + list(extra)
    # every worker waits at a quiet stage and all step in together ("reach"): its turrets are
    # set one after the other once it stands; the box's stand already
    born, owners, loud = [], [], []
    for g, p in enumerate(parts):
        if "stage" not in p:
            p["stage"] = stage_for(p.get("pre") or p["stand"], spawners, worms, cf)
        if p["stage"] is None:
            loud.append(g)
        walk = step_in(dict(p, sites=[], stage=p["stage"] or p["stand"]), cf)
        born += [walk + (r + 1) * PLACE_SECONDS for r in range(len(p["sites"]))]
        owners += [g] * len(p["sites"])
    born += [-1e9] * len(extra)
    owners += [None] * len(extra)
    walks = [([q for q in (p["stage"] or p["stand"], p.get("pre"), p["stand"]) if q], cf.get("run", 9.0))
             for p in parts]
    n = strike_sim(sites, worms, spawners, kind, defenders, cf, ammo, evo, tr, targets=targets,
                   gunners=[p.get("pre") or p["stand"] for p in parts], born=born, owners=owners, walks=walks)
    if not n:
        return None
    hp = worker_pool(cf)
    hits = list(n.get("worker_hits") or [0.0] * len(parts))
    for g, p in enumerate(parts):
        if p["kind"] == "salvo":
            on = sum(1 for t in sites if d(t, xy(p["target"])) <= tr)
            sm = salvo_numbers(p["target"], p["inside"], max(1, on), cf, ammo)["worker_margin"]
            hits[g] += hp / sm if sm and sm < math.inf else 0.0
    worst = max(hits, default=0.0)
    wm = hp / worst if worst > 0 else math.inf
    n["worker_margin"], n["worker_damage"], n["loud"] = wm, worst, loud
    n["step_in"] = max(born[:len(born) - len(extra)] or [0.0])
    kill = n["kill"] if n["kill"] is not None else STRIKE_LIMIT
    n["ok"] = bool(n["done"] and n["margin"] >= STRIKE_SAFETY and kill <= STRIKE_SECONDS and wm >= SAFETY
                   and not loud)
    n["holds"] = bool(n["done"] and n["margin"] >= LOST_SAFETY and wm >= WORKER_HOLD and not loud)
    n["score"] = (n["ok"], n["holds"], round(min(n["margin"] / STRIKE_SAFETY, wm / SAFETY, 9), 2), -kill)
    return n


def worm_part(worm, live, spawners, toward, tr, g, away=(), avoid=()):
    """One worker's share of a worm strike: up to g turret spots in turret range of `worm`.
    creep: the worker stands outside every live worm's range and build reach bridges the gap;
    salvo (the worm out-ranges turret range + reach): it waits at `pre` outside the range, steps
    `inside` tiles in, sets its turrets and steps out. Stands keep 6 tiles from `away` (the other
    workers of the strike), spots 2 tiles (2x2) from `avoid`. None when there is no such spot."""
    others = [o for o in live if o is not worm]
    rule = worm_rule(worm, tr, others)
    apart = lambda ts: [t for t in ts if all(cheb(t, u) >= 2 for u in avoid)]
    if strike_depth(worm, tr) <= 0:
        s = worm_stand(worm, live, spawners, toward, tr, away=away)
        if not s:
            return None
        sites = apart(pick_sites(s, g, *rule, 2, avoid=[s] + list(away) + list(avoid)))
        if len(sites) < 2:
            return None
        guards = []
        if len(sites) < g:
            # the rest of its turrets where no worm reaches them, nearest the fight: they shoot the
            # units that come at the strike and are picked up with it (no turret holds a position)
            ok = lambda t: all(d(t, xy(o)) >= o["range"] + TURRET_HALF + 0.5 for o in live)
            guards = [t for t in apart(pick_sites(s, g - len(sites), ok, lambda t: d(t, xy(worm)), 2,
                                                  avoid=[s] + list(away) + list(avoid) + sites))
                      if all(cheb(t, u) >= 2 for u in sites)]
        return {"kind": "creep", "target": worm, "stand": s, "pre": None, "sites": sites + guards, "inside": 0.0,
                "guards": len(guards)}
    w = xy(worm)
    base = math.atan2(toward[1] - w[1], toward[0] - w[0])
    r_pre = worm["range"] + WORM_MARGIN
    best = tr - RANGE_USED + REACH_USED
    # a fuller salvo first (5 spots, a step deeper if need be), then the least that still counts (3)
    for least in (min(g, 5), min(g, 3)):
        for s_dist in (best - 0.5, best - 1.5, best - 2.5):
            for step in range(0, 19):
                for sign in ((1,) if step in (0, 18) else (1, -1)):
                    a = base + sign * step * math.radians(10)
                    pre = (round(w[0] + r_pre * math.cos(a), 1), round(w[1] + r_pre * math.sin(a), 1))
                    stand = (round(w[0] + s_dist * math.cos(a), 1), round(w[1] + s_dist * math.sin(a), 1))
                    if not (all(d(p, xy(o)) >= o["range"] + WORM_MARGIN for o in others for p in (pre, stand))
                            and all(d(p, xy(sp)) >= 12 for sp in spawners for p in (pre, stand))
                            and all(d(stand, q) >= 6 for q in away)):
                        continue
                    sites = apart(pick_sites(stand, g, *rule, 2, avoid=[stand, pre] + list(away) + list(avoid)))
                    if len(sites) < least:
                        continue
                    return {"kind": "salvo", "target": worm, "stand": stand, "pre": pre, "sites": sites,
                            "inside": worm["range"] - s_dist}
    return None


def worm_strike(live, spawners, at, caps, tr, cf, ammo, evo, defenders, candidates=5, firsts=3, extra=()):
    """The next strike on the worms. Worker by worker (at: where each is, caps: the turrets each
    may set): a part on a new worm, nearest the squad first, while the strike stays ok; when it
    is not ok, first a part on a worm that fires at the strike's turrets from beyond their reach
    (it becomes a target too), then another angle on a worm it already has (more turrets on it).
    A part that makes the strike worse is left out. The strike is built from each of the `firsts`
    first worms in turn, the first ok one (else the best) is taken. Returns (parts, numbers) or None."""
    # worms that can be crept from outside every range first, nearest the squad first; a worm
    # that needs a salvo waits until the worms round it are dead (alone it is cheap: salvo_numbers)
    ranked = sorted(live, key=lambda w: (strike_depth(w, tr) > 0, min(d(xy(w), p) for p in at)))
    best = None
    for first in ranked[:firsts]:
        got = _worm_strike(first, ranked, live, spawners, at, caps, tr, cf, ammo, evo, defenders, candidates, extra)
        if got and (best is None or got[1]["score"] > best[1]["score"]):
            best = got
        if best and best[1]["ok"]:
            break
    return best


def _worm_strike(first, ranked, live, spawners, at, caps, tr, cf, ammo, evo, defenders, candidates, extra=()):
    parts, n = [], None
    for j, (where, cap) in enumerate(zip(at, caps)):
        if cap < 2:
            continue
        taken = [t for p in parts for t in p["sites"]] + list(extra)
        away = [q for p in parts for q in (p["stand"], p["pre"]) if q]
        mine = []
        for p in parts:
            if not any(p["target"] is x for x in mine):
                mine.append(p["target"])
        # the worms that fire at the strike's turrets from beyond their reach: a part on them
        # makes them targets of this strike instead of shooters for the whole of it
        threats = [w for w in live if not any(w is x for x in mine) and n
                   and any(d(t, xy(w)) <= w["range"] + TURRET_HALF for t in taken)
                   and not any(d(t, xy(w)) <= tr for t in taken)]
        threats.sort(key=lambda w: sum(1 for t in taken if d(t, xy(w)) <= w["range"] + TURRET_HALF), reverse=True)
        new = [w for w in ranked if not any(w is x for x in mine) and not any(w is x for x in threats)][:candidates]
        if not parts:
            new = [first] + [w for w in new if w is not first]
        order = (threats + mine + new) if (n and not n["ok"]) else (new + threats + mine)
        best = None
        for w in order:
            p = worm_part(w, live, spawners, where, tr, min(cap, GROUP_MAX), away=away, avoid=taken)
            if not p:
                continue
            p["stage"] = stage_for(p.get("pre") or p["stand"], spawners, live, cf)
            if p["stage"] is None:
                continue   # the garrison would see the worker wait ("reach")
            if GROUND is not None and not GROUND.reachable(where, p["stage"], spawners, live, cf):
                continue   # no quiet way from where the worker is to that stage
            p["worker"] = j
            m = judge(parts + [p], live, spawners, "worm", defenders, cf, ammo, evo, tr, extra=extra)
            if m is None:
                continue
            if m["ok"]:
                best = (p, m)
                break
            if best is None or m["score"] > best[1]["score"]:
                best = (p, m)
        if best and (n is None or best[1]["ok"] or best[1]["score"] > n["score"]):
            parts.append(best[0])
            n = best[1]
    return (parts, n) if parts else None


def spawner_strike(spawners, at, caps, tr, cf, ammo, evo, defenders, extra=()):
    """A strike on the spawners (no worm is left): every worker stands where its turrets reach
    the most spawners not yet covered (the near side first), and sets its turrets on the spots
    that reach the most of them: all spawners in reach of one strike when the ground allows."""
    pts = [xy(s) for s in spawners]
    reach = tr - RANGE_USED
    c = centre_of(spawners)
    cover = Counter()
    parts = []
    radius = max(d(c, p) for p in pts) + 14
    for j, (where, cap) in enumerate(zip(at, caps)):
        if cap < 2:
            continue
        taken = [t for p in parts for t in p["sites"]] + list(extra)
        stands = [p["stand"] for p in parts]
        weight = lambda p_: 1.0 / (1 + cover[p_])
        cands = []
        for gx in range(math.floor(c[0] - radius), math.ceil(c[0] + radius) + 1, 2):
            for gy in range(math.floor(c[1] - radius), math.ceil(c[1] + radius) + 1, 2):
                s = (gx + 0.5, gy + 0.5)
                if d(s, c) > radius or any(d(s, p) < 7 for p in pts) or any(d(s, q) < 6 for q in stands):
                    continue
                v = sum(weight(p) for p in pts if d(s, p) <= reach + REACH_USED - 2) - 0.01 * d(s, where)
                cands.append((v, s))
        cands.sort(key=lambda vs: -vs[0])
        best = stage = None
        for v, s in cands[:60]:   # the best stand that has a quiet stage the worker can reach ("reach")
            stage = stage_for(s, spawners, [], cf)
            if stage is not None and (GROUND is None or GROUND.reachable(where, stage, spawners, [], cf)):
                best = s
                break
        if best is None:
            continue
        ok = lambda t: all(d(t, p) >= 4 for p in pts) and any(d(t, p) <= reach for p in pts)
        score = lambda t: (-sum(weight(p) for p in pts if d(t, p) <= reach), d(t, c))
        sites = [t for t in pick_sites(best, min(cap, NEST_GROUP), ok, score, 2, avoid=[best] + stands + taken)
                 if all(cheb(t, u) >= 2 for u in taken)]
        if len(sites) < 2:
            continue
        for t in sites:
            for p in pts:
                if d(t, p) <= reach:
                    cover[p] += 1
        parts.append({"kind": "nest", "worker": j, "stand": best, "pre": None, "sites": sites, "target": None,
                      "inside": 0.0, "stage": stage})
    if not parts:
        return None
    return parts, judge(parts, [], spawners, "spawner", defenders, cf, ammo, evo, tr, extra=extra)


def cover_point(part, live, centre):
    """Where a worker of this part steps back to when hurt: its quiet stage ("reach"), else
    behind its turrets, away from the nest and outside every live worm's range (the salvo's
    waiting spot is that already)."""
    if part.get("stage"):
        return part["stage"]
    if part.get("pre"):
        return part["pre"]
    s = part["stand"]
    u = unit(s[0] - centre[0], s[1] - centre[1])
    for back in (6, 9, 12, 16):
        p = (round(s[0] + u[0] * back, 1), round(s[1] + u[1] * back, 1))
        if safe(p, live):
            return p
    return s


def strike_load(n):
    """Magazines loaded into every turret of a strike: LOAD_SPARE times the most one turret is
    expected to fire, one more, never under LOAD (a turret that runs dry is a planning error)."""
    return max(LOAD, math.ceil(max(n["mags"] or [0]) * LOAD_SPARE) + 1)


def least_turrets(strike, cf, ammo, evo, tr):
    """The fewest of the strike's turrets (taken away from the biggest part first) that still kill
    the same targets before a turret could die (LOST_SAFETY): below that the strike is lost."""
    parts = [list(p["sites"]) for p in strike["parts"]]
    n = strike["numbers"]
    best = sum(len(p) for p in parts)
    while sum(len(p) for p in parts) > 1:
        big = max(parts, key=len)
        big.pop()
        sites = [t for p in parts for t in p] + list(strike.get("extra") or [])
        m = strike_sim(sites, strike["worms"], strike["spawners"], strike["kind"], strike["defenders"], cf, ammo, evo, tr,
                       targets=n["targets"], gunners=[p.get("pre") or p["stand"] for p in strike["parts"]])
        if not (m and m["done"] and m["margin"] >= LOST_SAFETY):
            break
        best = len(sites) - len(strike.get("extra") or [])
    return best


# --- armour, throws and the kill box (2026-12-20, docs/assault.md "lure") ------------------
#
# Armour: the kit takes the best armour the chests hold one of for every worker (never
# hand-crafted when better than light armour); its resistances (prototypes) are in every number
# of damage on a worker.
# Throws: a worker throws grenades or poison capsules from its inventory, as a player does
# (lua/modules/assault.lua throw: the item's own projectile, range and cooldown from the
# prototypes). A worm can be killed by throws before the strikes; the throw also calls the
# nest's garrison (a damaged worm calls for help within 40 tiles, a spawner within 50).
# Lure (wiki 敵 "終盤": 多めのタレットをおいた場所に敵を釣り出して減らしておく): a kill box of
# turrets outside every worm's range on our side; a bait (a throw, or a worker's gun on the
# nearest structure) calls the garrison, which runs into the box and dies there; the strike
# that follows meets only what the spawners made since. The box stands until the last strike
# that needs it and is collected with the rest at the end.

ARMOURS = ["power-armor-mk2", "power-armor", "modular-armor", "heavy-armor", "light-armor"]   # best first
# What a throw does is in the projectile's action, which the API does not show: wiki 敵 投擲武器
# (grenade 35 explosion in about 6.5 tiles; poison capsule 320 poison over 20 s, about 6.5 tiles).
# Range and cooldown are read from the item prototypes (creep_facts "throw").
THROWN = {"grenade": {"damage": 35.0, "kind": "explosion", "radius": 6.5, "over": 0.0, "bonus": "grenade_bonus"},
          "poison-capsule": {"damage": 320.0, "kind": "poison", "radius": 6.5, "over": 20.0, "bonus": "capsule_bonus"}}
THROW_ORDER = ["poison-capsule", "grenade"]   # the better first (poison out-ranges every small and medium worm)
THROW_SPEED = 18.0       # tiles/s a thrown projectile flies (starting_speed 0.3 a tick)
AIM_INSIDE = 1.5         # the aim point stands this far inside the blast radius from the worm's centre
THROW_SPARE = 1.25       # ratio: throwables carried / the throws planned
BOX_CLEAR = TURRET_HALF + WORM_MARGIN   # a box turret stands this much outside every live worm's range
BOX_SPREAD = 7.0         # tiles between two workers' box stands, across the line of approach
BAIT_IN = 4.0            # tiles a bait steps inside the garrison's reach (vision + spread) of the nearest spawner
BAIT_FIRE = 0.5          # seconds a bait waits there (the units see it) before it runs back behind the box
LURE_WAIT = 4.0          # seconds from the garrison dead to the strike's turrets set (the workers wait at their stands)
LURE_LIMIT = 120.0       # seconds the box simulation runs at most


def armour_res(cf, kind):
    """(decrease, percent) of the armour the workers wear (cf["worn"]) against `kind`; none known: (0, 0)."""
    r = ((cf.get("armor") or {}).get(cf.get("worn") or "light-armor") or {}).get(kind)
    return (r[0], r[1]) if isinstance(r, list) and len(r) == 2 else (0.0, 0.0)


def worm_on_worker(cf, name):
    """A worm's acid on one worker per second: the measured fire (worm_dps; a gun turret has no
    acid resistance) less the armour's acid percent (the flat acid decrease is 0 on every armour)."""
    dec, pct = armour_res(cf, "acid")
    return worm_dps(cf, name) * (1 - pct)


def unit_on_worker(cf, name):
    """A unit's damage per second on one worker through its armour (the prototypes' attack)."""
    u = unit_fact(cf, name)
    if not u:
        return 0.0
    dmg = _list(u.get("damage")) or [[STREAM_BASE * (u.get("mod") or 1), "acid"]]
    total = 0.0
    for amount, kind in dmg:
        dec, pct = armour_res(cf, kind)
        total += max(0.0, amount - dec) * (1 - pct)
    return total * 60 / u["cooldown"]


def pick_armour(have, workers, cf):
    """(armour, note): the best armour the chests hold for every worker, light armour else (made
    from plates as before when the chests lack it). The note says when a better armour is
    researched and the chests lack it (it is not hand-crafted: the mall or bin/arsenal makes it)."""
    enabled = cf.get("enabled") or {}
    pick = next((a_ for a_ in ARMOURS[:-1] if have.get(a_, 0) >= workers), "light-armor")
    better = [a_ for a_ in ARMOURS[:ARMOURS.index(pick)] if enabled.get(a_)]
    note = None
    if better:
        note = (f"{better[-1]} is researched but the chests hold {have.get(better[-1], 0)} of the {workers} the squad "
                f"wears: the workers go in {pick} (not hand-crafted; the mall or bin/arsenal should make {better[-1]})")
    return pick, note


SHIELDS = ["energy-shield-mk2-equipment", "energy-shield-equipment"]     # best first
GENERATORS = ["fission-reactor-equipment", "solar-panel-equipment"]     # best first
CHARGED = 0.95           # ratio: a strike waits until every worker's shield holds this share of its own
CHARGE_WAIT = 150        # seconds a strike waits at most for the shields (solar: nothing at night)


def suit_layout(grid, shield, gen):
    """(shields, generators) for one armour grid [w, h]: as many shields (shape [w, h]) as pack in
    rows and columns while room is left for at least one generator, the rest of the cells
    generators. A shield without a generator never charges (equipment put in a grid starts empty),
    so none then. Used by the kit and by bin/arsenal's suit orders."""
    if not grid or not shield or not gen:
        return 0, 0
    gw, gh = grid
    sw, sh = shield
    pack = (gw // sw) * (gh // sh)
    while pack > 0 and gw * gh - pack * sw * sh < gen[0] * gen[1]:
        pack -= 1
    gens = (gw * gh - pack * sw * sh) // (gen[0] * gen[1])
    return (pack, gens) if gens and pack else (0, 0)


def pick_suit(armour, have, workers, cf):
    """The equipment each worker puts in its armour's grid, from what the chests hold for every
    worker (none is crafted by creep): ({item: n per worker}, shield points per worker, note).
    A player does the same: armour on, shields and generators into the grid (lua equip)."""
    grid = (cf.get("grid") or {}).get(armour)
    eq, enabled = cf.get("equip") or {}, cf.get("enabled") or {}
    if not grid:
        return {}, 0.0, None
    best = None
    for sh in SHIELDS:
        for gen in GENERATORS:
            if sh not in eq or gen not in eq:
                continue
            n_s, n_g = suit_layout(grid, (eq[sh]["w"], eq[sh]["h"]), (eq[gen]["w"], eq[gen]["h"]))
            n_s = min(n_s, have.get(sh, 0) // max(1, workers))
            n_g = min(n_g, have.get(gen, 0) // max(1, workers))
            if not (n_s and n_g):
                continue
            hp = n_s * eq[sh]["shield"]
            if best is None or hp > best[2]:
                best = ({sh: n_s, gen: n_g}, None, hp)
    if best:
        return best[0], float(best[2]), None
    want = [i for i in (SHIELDS + GENERATORS) if enabled.get(i)]
    note = None
    if any(enabled.get(i) for i in SHIELDS):
        note = (f"{armour} has a {grid[0]}x{grid[1]} grid and shields are researched, but the chests hold too few "
                f"shields and generators for {workers} workers ({', '.join(f'{have.get(i, 0)} {i}' for i in want)}): "
                f"no shield (bin/arsenal suit orders make them)")
    return {}, 0.0, note


def worker_pool(cf):
    """What a worker takes before it dies: its health and its charged shield (cf["shield"]; damage
    passes the armour's resistances first, then the shield takes it before the health)."""
    return cf.get("worker_hp", 250) + (cf.get("shield") or 0.0)


def throw_hit(cf, item, name):
    """Damage of one throw of `item` on structure `name`: the wiki's base, the research bonus, the
    target's flat and percent resistance to its kind (prototypes)."""
    t = THROWN[item]
    r = ((cf.get("allres") or {}).get(name) or {}).get(t["kind"])
    dec, pct = (r[0], r[1]) if isinstance(r, list) else (0.0, 0.0)
    base = t["damage"] * (1 + (cf.get(t["bonus"]) or 0))
    if t["over"]:   # a cloud's damage comes in many small ticks: the flat decrease is per tick, ~ none
        return base * (1 - pct)
    return max(0.0, base - dec) * (1 - pct)


def throwables(cf, have, workers=1):
    """The throwable items a strike plan may use: researched, in the chests, best first."""
    out = []
    for item in THROW_ORDER:
        if item in (cf.get("throw") or {}) and (cf.get("enabled") or {}).get(item) and have.get(item, 0) > 0:
            out.append(item)
    return out


def exposure(spot, worms, inside_time):
    """{worm index: seconds a worker at `spot` stands in its range}: walking in and out (the
    depth both ways at the run speed is added by the caller) plus `inside_time` and PATH_SLACK."""
    out = {}
    for i, w in enumerate(worms):
        depth = w["range"] + WORM_MARGIN - d(spot, xy(w))
        if depth > 0:
            out[i] = depth
    return {i: (depth, inside_time + PATH_SLACK) for i, depth in out.items()}


def worker_hit(spot, worms, cf, inside_time, dead_at=None):
    """Acid a worker takes at `spot`: every live worm whose range holds the spot fires at it while
    it walks in, stays `inside_time` and walks out. dead_at: {worm index: seconds after the worker
    arrives when that worm dies} (a target of the worker's own throws stops firing then)."""
    total, longest = 0.0, 0.0
    for i, (depth, stay) in exposure(spot, worms, inside_time).items():
        secs = 2 * depth / 9.0 + stay
        if dead_at and i in dead_at:
            secs = min(secs, depth / 9.0 + dead_at[i])
        longest = max(longest, secs)
        total += worm_on_worker(cf, worms[i]["name"]) * secs
    return total, longest


def throw_part(worm, live, spawners, item, cf, toward):
    """A worker kills `worm` by throws of `item`: where it stands, where it aims, how many it
    throws, the acid it takes there (every worm whose range holds the spot), its margin. The aim
    point lies AIM_INSIDE inside the blast radius on our side of the worm; the worker stands the
    throw's range behind it, or just outside the worm's range when the throw reaches that far.
    The other worms within the blast take the same damage (counted in `kills`). None when there
    is no spot or the item does not hurt the worm."""
    t = THROWN[item]
    rng = (cf.get("throw") or {}).get(item, {}).get("range", 15)
    cool = (cf.get("throw") or {}).get(item, {}).get("cooldown", 30) / 60
    hit = throw_hit(cf, item, worm["name"])
    if hit <= 0:
        return None
    w = xy(worm)
    run = cf.get("run", 9.0)
    blast = t["radius"] - AIM_INSIDE
    reach = rng + blast
    base = math.atan2(toward[1] - w[1], toward[0] - w[0])
    best = None
    for step in range(0, 13):
        for sign in ((1,) if step == 0 else (1, -1)):
            a_ = base + sign * step * math.radians(10)
            u = (math.cos(a_), math.sin(a_))
            dist = min(reach, worm["range"] + WORM_MARGIN)
            spot = (round(w[0] + u[0] * dist, 1), round(w[1] + u[1] * dist, 1))
            aim = (round(spot[0] - u[0] * rng * 0.98, 1), round(spot[1] - u[1] * rng * 0.98, 1)) \
                if dist - rng >= 0 else w
            if d(aim, w) > t["radius"] - 0.5 or any(d(spot, xy(s_)) < 4 for s_ in spawners):
                continue
            n = math.ceil(worm["hp"] / hit)
            fly = rng / THROW_SPEED
            if t["over"]:   # a cloud: n capsules at once, the worm dies when their sum has done its HP
                n = max(1, math.ceil(worm["hp"] / hit))
                dies = (n - 1) * cool + fly + worm["hp"] / (n * hit / t["over"])
                stay = (n - 1) * cool + 0.2   # the worker leaves when the last capsule is thrown
            else:
                dies = (n - 1) * cool + fly
                stay = dies
            j = next(i for i, o in enumerate(live) if o is worm)
            dmg, longest = worker_hit(spot, live, cf, stay, dead_at={j: dies})
            kills = [o for o in live if d(xy(o), aim) <= t["radius"] - 0.5 and throw_hit(cf, item, o["name"]) * n >= o["hp"]]
            row = {"kind": "throw", "item": item, "target": worm, "stand": spot, "aim": aim, "count": n,
                   "inside": max(0.0, worm["range"] + WORM_MARGIN - dist), "seconds": dies, "exposure": longest,
                   "worker_damage": dmg, "worker_margin": worker_pool(cf) / dmg if dmg else math.inf,
                   "kills": kills}
            if best is None or (row["worker_margin"], -step) > (best["worker_margin"], -best.get("_step", 0)):
                row["_step"] = step
                best = row
    return best


def chase(spot, cover, homes, names, cf, box_sites, tr, wait=0.0):
    """The garrison a bait calls runs at it; the bait runs back to `cover` (behind the box). The
    garrison starts cf["spread"] off its homes and catches the worker when it is within its attack
    range (a spitter's 13-15, not only a bite): the fastest unit closes the gap while the bait
    waits `wait` s, then after gap * v_w / (v_u - v_w) tiles of its run; the bait is safe when that
    is beyond the cover or already inside the box's fire. (ok, text)."""
    facts = [unit_fact(cf, n) or {} for n in set(names)] or [{}]
    speeds = [u.get("speed", 12.0) for u in facts]
    v_u, v_w = max(speeds), cf.get("run", 9.0)
    run = run_length(spot, cover)   # round a cliff, not through it (2026-12-20)
    if run == math.inf:
        return False, "cut off from the cover by cliffs or water"
    rng = max(u.get("range", 1) for u in facts)
    gap = min((d(spot, h) for h in homes), default=30.0) - cf.get("spread", 0.0) - rng - wait * v_u
    if gap <= 0:
        return False, f"within the garrison's reach before it runs (gap {gap:.0f} tiles): bait from further out"
    if v_u <= v_w:
        return True, f"no unit outruns the bait ({v_u:.1f} vs {v_w:.1f} tiles/s)"
    caught = gap * v_w / (v_u - v_w)
    if caught >= run:
        return True, f"back behind the box ({run:.0f} tiles) before the fastest unit ({v_u:.1f} tiles/s) catches it"
    if run > 1.3 * d(spot, cover) + 3:   # the way back bends round a cliff: no straight line to the box's fire
        return False, f"caught after {caught:.0f} of {run:.0f} tiles round a cliff or water: bait from the box's side"
    f = caught / run if run else 1.0
    at = (spot[0] + (cover[0] - spot[0]) * f, spot[1] + (cover[1] - spot[1]) * f)
    near = min((d(at, t) for t in box_sites), default=99.0)
    if near <= tr - 2:
        return True, (f"caught after {caught:.0f} of {run:.0f} tiles, {near:.0f} tiles from a box turret "
                      f"(inside its fire)")
    return False, (f"caught after {caught:.0f} of {run:.0f} tiles, {near:.0f} tiles from the nearest box turret "
                   f"(out of its fire): set the box closer")


def bait_part(worms, spawners, box_sites, cover, cf):
    """The bait: a worker steps BAIT_IN tiles inside the garrison's reach of the nearest spawner
    (the units see it and come: no shot is needed, wiki タレット "巣の敵がプレイヤーに反応する場所"),
    waits BAIT_FIRE s and runs back behind the box. Its spot keeps outside every worm's range; the
    shortest run back first. The old bait stood 15 tiles from a spawner, inside every spitter's
    range of the home garrison (2026-12-20). None when no spawner stands (no garrison)."""
    if not spawners:
        return None
    best = None
    c = centre_of(box_sites and [{"x": t[0], "y": t[1]} for t in box_sites] or [{"x": cover[0], "y": cover[1]}])
    near = min(spawners, key=lambda s_: d(xy(s_), c))
    p = xy(near)
    r = reach(cf) - REACT_MARGIN - BAIT_IN
    base = math.atan2(c[1] - p[1], c[0] - p[0])
    for step in range(-6, 7):
        a_ = base + step * math.radians(10)
        spot = (round(p[0] + r * math.cos(a_), 1), round(p[1] + r * math.sin(a_), 1))
        if not safe(spot, worms) or any(d(spot, xy(s_)) < r - 0.5 for s_ in spawners if s_ is not near):
            continue
        dmg, longest = worker_hit(spot, worms, cf, BAIT_FIRE)
        if not open_at(spot):
            continue
        row = {"kind": "bait", "stand": spot, "target": near, "worker_damage": dmg, "exposure": longest,
               "worker_margin": worker_pool(cf) / dmg if dmg else math.inf, "run": run_length(spot, cover)}
        if best is None or (row["worker_damage"], row["run"]) < (best["worker_damage"], best["run"]):
            best = row
    return best


def box_parts(worms, spawners, toward, caps, k, cf=None):
    """The kill box: per worker a stand on our side of the nest, outside every worm's range, and
    up to k turret spots within its build reach that every worm's range misses by BOX_CLEAR (no
    worm can fire at the box), nearest the nest first (the front faces the garrison). With cf the
    stand is quiet ground (beyond the garrison's reach, "reach"): the box is set unseen at the
    edge of the reaction range (wiki タレット 攻略用タレット運用) and the bait calls the garrison."""
    pts = list(worms) + list(spawners)
    c = centre_of(pts)
    u = unit(toward[0] - c[0], toward[1] - c[1])
    perp = (-u[1], u[0])
    use = [j for j, cap in enumerate(caps) if cap >= 2]
    ok = lambda t: all(d(t, xy(w)) >= w["range"] + BOX_CLEAR for w in worms) and all(d(t, xy(s_)) >= 6 for s_ in spawners)
    parts = []
    for i, j in enumerate(use):
        off = (i - (len(use) - 1) / 2) * BOX_SPREAD
        stand = None
        for r in range(4, 160):
            s_ = (round(c[0] + u[0] * r + perp[0] * off, 1), round(c[1] + u[1] * r + perp[1] * off, 1))
            if all(d(s_, xy(w)) >= w["range"] + BOX_CLEAR + 3.5 for w in worms) and all(d(s_, xy(sp)) >= 10 for sp in spawners) \
                    and (cf is None or quiet(s_, spawners, worms, cf)) and open_at(s_) \
                    and run_length(s_, (s_[0] - u[0] * 12, s_[1] - u[1] * 12)) <= 12 * 1.5 + 8:
                stand = s_   # on the nest's side of any cliff: the bait runs back to it, the strikes leave from it
                break
        if stand is None:
            continue
        taken = [t for p in parts for t in p["sites"]]
        stands = [p["stand"] for p in parts]
        sites = [t for t in pick_sites(stand, min(caps[j], k), ok, lambda t: (d(t, c), t), 2, avoid=[stand] + stands + taken)
                 if all(cheb(t, q) >= 2 for q in taken)]
        if len(sites) >= 2:
            parts.append({"kind": "box", "worker": j, "stand": stand, "pre": None, "sites": sites, "target": None,
                          "inside": 0.0})
    return parts


def box_cover(box, centre):
    """Where a bait runs back to: behind the middle of the box, away from the nest."""
    sites = [t for p in box for t in p["sites"]]
    m = (sum(t[0] for t in sites) / len(sites), sum(t[1] for t in sites) / len(sites))
    u = unit(m[0] - centre[0], m[1] - centre[1])
    return (round(m[0] + u[0] * 5, 1), round(m[1] + u[1] * 5, 1))


def lure_sim(box_sites, worms, spawners, defenders, cf, ammo, evo, tr, gunners=()):
    """The box against the called garrison (strike_sim, lure): every defender runs at its nearest
    box turret and bites (melee room per turret), the box shoots in threat_rank order."""
    return strike_sim(list(box_sites), worms, spawners, "lure", defenders, cf, ammo, evo, tr, limit=LURE_LIMIT,
                      gunners=gunners, lure=True)


def lure_residual(spawners, cf, evo, seconds):
    """The units at home when the strike after a lure begins: what each spawner made in `seconds`
    (spawn_seconds each, max_count_of_owned_units at most), at the spawner."""
    out = []
    for s_ in spawners:
        b = Brood(spawner_mix(cf, s_["name"], evo))
        owned = int(((cf.get("spawner") or {}).get(s_["name"]) or {}).get("owned", 7))
        n = min(owned, int(seconds / max(0.1, spawn_seconds(cf, s_["name"], evo))))
        out += [(b.next(), xy(s_)) for _ in range(n)]
    return out


def size_box(worms, spawners, toward, caps, garrisons, cf, ammo, evo, tr):
    """The smallest box (turrets per worker) that holds every garrison it is to take (the surveyed
    one, what the spawners keep) with STRIKE_SAFETY: (parts, numbers of the worst), or the biggest
    one tried when none holds."""
    best = None
    for k in range(2, max(caps, default=0) + 1):
        parts = box_parts(worms, spawners, toward, caps, k, cf)
        if not parts:
            continue
        sites = [t for p in parts for t in p["sites"]]
        runs = [lure_sim(sites, worms, spawners, g, cf, ammo, evo, tr, gunners=[p["stand"] for p in parts])
                for g in garrisons if g]
        n = min((r for r in runs if r), key=lambda r: (r["done"], min(r["margin"], r["worker_margin"] / SAFETY * STRIKE_SAFETY)),
                default=None)
        best = (parts, n)
        if n and n["done"] and n["margin"] >= STRIKE_SAFETY and n["worker_margin"] >= SAFETY:
            return best
    return best


def plan_strikes(sv, cf, ammo, workers, start, caps=None, box=None, throws=(), ground=None, rally=None):
    """Every strike from the survey until the nest is dead: (strikes, problems).
    box: the kill box's parts (it stands from the start): a strike that does not hold against the
    garrison is planned after a lure instead (the box takes the garrison, the strike meets what
    the spawners made since: lure_residual), with the box's turrets firing beside it.
    throws: the worms killed by throws before the strikes (plan_throws) are not struck.
    ground (Ground) and rally: every worker's walk (rally -> box stand -> stage -> stage ...) is
    planned over the known map through quiet ground; a walk that has none is a problem, and each
    part gets its length ("walk") and the straight distance ("line")."""
    evo, tr = sv["evolution"], sv["turret"]["range"]
    dead0 = [xy(w) for t in throws for w in t["kills"]]
    live_w = [dict(w) for w in sv["worms"] if not any(d(xy(w), q) < 0.5 for q in dead0)]
    live_s = [dict(s) for s in sv["spawners"]]
    at = [start] * workers
    caps = caps or [NEST_GROUP] * workers
    extra = [t for p in (box or []) for t in p["sites"]]
    walked = [rally or start] * workers
    walk_problems = []
    cfs = {"now": cf}   # the facts the walks and stages see (the roaming units are gone after a lure)

    def walk(j, goal, ws, ss, what):
        """The quiet walk of worker j from where it is to goal: (length, straight)."""
        a_ = walked[j]
        line = d(a_, goal)
        length = line
        if ground is not None:
            got = ground.path(a_, goal, ss, ws, cfs["now"])
            if got is None:
                walk_problems.append(f"worker {j + 1}: no quiet way known from ({a_[0]:.0f},{a_[1]:.0f}) to {what} "
                                     f"({goal[0]:.0f},{goal[1]:.0f}) (cliffs, water or the nest's reach in between; "
                                     f"{line:.0f} tiles straight)")
            else:
                length = got[1]
        walked[j] = goal
        return length, line

    if box:
        for p in box:
            at[p["worker"]] = p["stand"]
            p["walk"], p["line"] = walk(p["worker"], p["stand"], live_w, live_s, "its kill-box stand")
    defenders = defenders_from(sv["units"], live_s, live_w)
    if throws:   # the throws called the garrison into the box; what is home is what was made since
        defenders = lure_residual(live_s, cf, evo, max(t["lure"]["seconds"] for t in throws) + LURE_WAIT)
    strikes, problems = [], []
    while (live_w or live_s) and len(strikes) < 40:
        kind = "worm" if live_w else "spawner"

        def find(dfn, ext, cf_=None):
            cf_ = cf_ or cfs["now"]
            return (worm_strike(live_w, live_s, at, caps, tr, cf_, ammo, evo, dfn, extra=ext) if live_w
                    else spawner_strike(live_s, at, caps, tr, cf_, ammo, evo, dfn, extra=ext))

        found = find(defenders, extra)
        lure = None
        if box and (not found or not found[1] or not found[1]["ok"]):
            ln = lure_sim(extra, live_w, live_s, defenders, cf, ammo, evo, tr, gunners=[p["stand"] for p in box])
            resid = lure_residual(live_s, cf, evo, (ln["seconds"] if ln else 0) + LURE_WAIT)
            calm = dict(cfs["now"], roam=[])   # the bait calls the roaming units too: they die in the box
            lured = find(resid, extra, calm)
            if lured and lured[1] and (not found or not found[1] or lured[1]["score"] > found[1]["score"]):
                cover = box_cover(box, centre_of(live_s or live_w))
                bait = bait_part(live_w, live_s, extra, cover, cf)
                ok_c, why_c = chase(bait["stand"], cover, [xy(s_) for s_ in live_s], [n_ for n_, _ in defenders],
                                    cf, extra, tr, wait=BAIT_FIRE) if bait else (False, "nothing to bait")
                lure = {"numbers": ln, "bait": bait, "cover": cover, "chase": why_c, "chase_ok": ok_c,
                        "garrison": len(defenders), "residual": len(resid)}
                found, defenders = lured, resid
                cfs["now"] = calm
        if not found or not found[1]:
            left = live_w or live_s
            problems.append(f"no strike reaches the {len(left)} {kind}s left (e.g. ({left[0]['x']:.0f},{left[0]['y']:.0f}))")
            break
        parts, n = found
        for p in parts:
            if p.get("stage"):
                p["walk"], p["line"] = walk(p["worker"], p["stage"], live_w, live_s, f"its stage for strike {len(strikes) + 1}")
        dead = n["killed"]
        own = sum(len(p["sites"]) for p in parts)
        st = {"kind": kind, "parts": parts, "numbers": n, "defenders": defenders, "worms": live_w, "spawners": live_s,
              "load": strike_load(dict(n, mags=n["mags"][:own])), "extra": extra, "lure": lure,
              "box_fired": sum(n["mags"][own:])}
        strikes.append(st)
        if lure:
            ln = lure["numbers"]
            if not (ln and ln["done"] and ln["margin"] >= LOST_SAFETY):
                problems.append(f"lure before strike {len(strikes)}: the box ({len(extra)} turrets) does not hold the "
                                f"{lure['garrison']} called (margin {ln['margin'] if ln else 0:.1f}, least {LOST_SAFETY})")
            b = lure["bait"]
            if not b or b["worker_margin"] < SAFETY:
                problems.append(f"lure before strike {len(strikes)}: the bait's margin is "
                                f"{b['worker_margin'] if b else 0:.1f} (least {SAFETY})")
            if not lure["chase_ok"]:
                problems.append(f"lure before strike {len(strikes)}: the bait is {lure['chase']}")
            if ln and ln.get("worker_margin", math.inf) < SAFETY:
                problems.append(f"lure before strike {len(strikes)}: a box worker takes <= {ln['worker_damage']:.0f} of "
                                f"{worker_pool(cf):.0f} (margin {ln['worker_margin']:.1f}, least {SAFETY})")
        if n.get("loud"):
            problems.append(f"strike {len(strikes)} ({kind}s): no quiet stage within {STAGE_BACK:.0f} tiles behind the stand of "
                            f"worker(s) {', '.join(str(parts[g]['worker'] + 1) for g in n['loud'])}: the garrison sees them wait")
        if n["worker_margin"] < SAFETY:
            problems.append(f"strike {len(strikes)} ({kind}s): a worker takes <= {n['worker_damage']:.0f} of "
                            f"{worker_pool(cf):.0f} while it steps in ({n['step_in']:.1f} s until its last turret is "
                            f"set) and the strike fires: worker margin {n['worker_margin']:.1f} (least {SAFETY})")
        if not n["holds"]:
            st["most"] = most_defenders(st, cf, ammo, evo, tr)
            problems.append(f"strike {len(strikes)} ({kind}s): turret margin {n['margin']:.1f} (least {LOST_SAFETY}: a turret "
                            f"could die before its targets)"
                            + (f", worker margin {n['worker_margin']:.1f} (least {WORKER_HOLD})" if n["worker_margin"] < WORKER_HOLD else "")
                            + ("" if n["done"] else ", NOT finished")
                            + (f"; it holds with at most {st['most']} of the {len(defenders)} defenders" if st["most"] is not None else ""))
        if st["load"] > (cf.get("stack") or {}).get(ammo, 100):
            problems.append(f"strike {len(strikes)}: {st['load']} magazines a turret, its slot holds {(cf.get('stack') or {}).get(ammo, 100)}")
        before = len(live_w) + len(live_s)
        live_w = [w for w in live_w if not any(d(xy(w), p) < 0.5 for p in dead)]
        live_s = [s for s in live_s if not any(d(xy(s), p) < 0.5 for p in dead)]
        if len(live_w) + len(live_s) == before:
            problems.append(f"strike {len(strikes)} kills nothing")
            break
        centre = centre_of(live_s or live_w) if (live_s or live_w) else start
        for p in parts:
            at[p["worker"]] = cover_point(p, live_w, centre)
        defenders = refill(live_s, cf, evo)
    return strikes, problems + walk_problems


def plan_throws(sv, cf, ammo, item, workers, box, garrison):
    """The worms killed by throws before the strikes, the cheapest for the thrower first, while
    the thrower keeps SAFETY: [{throw_part..., worker, lure}] and the problems. Every throw calls
    the garrison into the box: the first one the surveyed garrison, the later ones what the
    spawners keep (refill); the box must hold it (lure_sim)."""
    evo, tr = sv["evolution"], sv["turret"]["range"]
    live = [dict(w) for w in sv["worms"]]
    spawners = [dict(s_) for s_ in sv["spawners"]]
    extra = [t for p in box for t in p["sites"]]
    cover = box_cover(box, centre_of(spawners or live))
    out, problems, j = [], [], 0
    dfn = garrison
    while live:
        rows = [r for r in (throw_part(w, live, spawners, item, cf, cover) for w in live) if r]
        rows = [r for r in rows if r["worker_margin"] >= SAFETY and r["kills"]]
        if not rows:
            break
        r = max(rows, key=lambda r_: (len(r_["kills"]), r_["worker_margin"], -d(r_["stand"], cover)))
        ok_c, why_c = chase(r["stand"], cover, [xy(s_) for s_ in spawners], [n_ for n_, _ in dfn], cf, extra, tr)
        ln = lure_sim(extra, live, spawners, dfn, cf, ammo, evo, tr, gunners=[p["stand"] for p in box])
        r.update(worker=box[j % len(box)]["worker"] if box else j % workers, cover=cover, chase=why_c, chase_ok=ok_c,
                 lure=ln or {"seconds": 0.0, "done": True, "margin": math.inf}, garrison=len(dfn))
        if not ok_c:
            problems.append(f"throw at {r['target']['name']} ({r['target']['x']:.0f},{r['target']['y']:.0f}): the thrower is {why_c}")
        if ln and not (ln["done"] and ln["margin"] >= LOST_SAFETY):
            problems.append(f"throw at {r['target']['name']}: the box does not hold the {len(dfn)} it calls "
                            f"(margin {ln['margin']:.1f})")
        out.append(r)
        j += 1
        killed = {id(o) for o in r["kills"]}
        live = [o for o in live if id(o) not in killed]
        dfn = refill(spawners, cf, evo)
    return out, problems


def most_defenders(strike, cf, ammo, evo, tr):
    """The most defenders (the strike's own, cut evenly over their homes) with which the strike
    holds (LOST_SAFETY): when a nest holds more, wait until they have gone to attack (they die on
    the defences) or come with more turrets. None when it does not hold even without any."""
    sites = [t for p in strike["parts"] for t in p["sites"]] + list(strike.get("extra") or [])
    full = strike["defenders"]

    def holds(m):
        cut = full[::max(1, len(full) // max(1, m))][:m] if m else []
        r = strike_sim(sites, strike["worms"], strike["spawners"], strike["kind"], cut, cf, ammo, evo, tr,
                       targets=strike["numbers"]["targets"], gunners=[p.get("pre") or p["stand"] for p in strike["parts"]])
        return bool(r and r["done"] and r["margin"] >= LOST_SAFETY)

    if not holds(0):
        return None
    lo, hi = 0, len(full)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if holds(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def strike_carry(strikes, workers):
    """What every worker carries (one kit for all, the largest share): turrets = the most it sets
    in a strike + RESERVE_TURRETS; magazines = the most it holds before a strike (fired so far +
    loads of the turrets it sets) + AMMO_RESERVE of what it fires + loads for its reserve turrets
    + OWN for its gun. Returns (turrets, magazines, fired per worker, the largest load)."""
    sets, need, fired = Counter(), Counter(), Counter()
    load_max = LOAD
    for st in strikes:
        n, load = st["numbers"], st["load"]
        load_max = max(load_max, load)
        i = 0
        for p in st["parts"]:
            k = len(p["sites"])
            j = p["worker"]
            sets[j] = max(sets[j], k)
            need[j] = max(need[j], fired[j] + k * load)
            fired[j] += sum(n["mags"][i:i + k])
            i += k
    turrets = max(sets.values(), default=2) + RESERVE_TURRETS
    mags = max((need[j] + math.ceil(AMMO_RESERVE * fired[j]) for j in range(workers)), default=0) \
        + RESERVE_TURRETS * load_max + OWN
    return turrets, mags, fired, load_max


def lure_variant(sv, cf, ammo, workers, start, have, throw=True, ground=None, rally=None):
    """The plan with a kill box (and throws when `throw` and the chests hold a throwable): the box
    sized for the largest garrison it takes, the strikes' turrets cut so that box + strikes +
    reserve stay within MAX_TURRETS and the turrets in the chests. A dict of the plan's parts,
    or None when no box can be set."""
    evo, tr = sv["evolution"], sv["turret"]["range"]
    worms, spawners = [dict(w) for w in sv["worms"]], [dict(s_) for s_ in sv["spawners"]]
    if not worms and not spawners:
        return None
    budget = min(MAX_TURRETS, have.get("gun-turret", 0)) if have else MAX_TURRETS
    garrison = defenders_from(sv["units"], spawners, worms)
    kept = refill(spawners, cf, evo)
    biggest = garrison if len(garrison) >= len(kept) else kept
    per = budget // workers - RESERVE_TURRETS
    if per < 4:
        return None
    sized = size_box(worms, spawners, start, [min(NEST_GROUP, per - 2)] * workers, [garrison, kept], cf, ammo, evo, tr)
    if not sized:
        return None
    box, bn = sized
    share = Counter()
    for p in box:
        share[p["worker"]] += len(p["sites"])
    caps = [min(NEST_GROUP, per - share[j]) for j in range(workers)]
    throws, tprob, item = [], [], None
    if throw:
        for it in throwables(cf, have, workers):
            got, pr = plan_throws(sv, cf, ammo, it, workers, box, garrison)
            need = 0
            keep = []
            for t in got:
                if need + math.ceil(t["count"] * THROW_SPARE) > have.get(it, 0):
                    pr.append(f"the chests hold {have.get(it, 0)} {it}: {len(got) - len(keep)} throws left out")
                    break
                need += math.ceil(t["count"] * THROW_SPARE)
                keep.append(t)
            if keep:
                throws, tprob, item = keep, pr, it
                break
    strikes, problems = plan_strikes(sv, cf, ammo, workers, start, caps=caps, box=box, throws=throws,
                                     ground=ground, rally=rally)
    box_problems = [] if bn and bn["done"] and bn["margin"] >= LOST_SAFETY else [
        f"the kill box ({sum(share.values())} turrets) does not hold the largest garrison ({len(biggest)}): margin "
        f"{bn['margin'] if bn else 0:.1f}, done {bn['done'] if bn else False}"]
    if box_problems:
        box_problems.append(box_missing(worms, spawners, start, workers, per, biggest, cf, ammo, evo, tr, have))
    return {"box": box, "box_numbers": bn, "garrison": len(biggest), "share": dict(share), "throws": throws,
            "throw_item": item, "strikes": strikes, "problems": box_problems + tprob + problems, "caps": caps}


def box_missing(worms, spawners, toward, workers, per, garrison, cf, ammo, evo, tr, have):
    """What a box that does not hold lacks: the bullet damage research at which the same box holds
    (each +10 % of ammo bonus, physical-projectile-damage), the turrets it would take with today's
    research (up to 8 workers x 16), and what the garrison is made of."""
    mix = Counter(n_ for n_, _ in garrison)
    out = [f"the garrison: " + ", ".join(f"{v} {k_}" for k_, v in mix.most_common())]
    hard = max(mix, key=lambda k_: cf["hp"].get(k_, 15) / max(0.1, turret_hit(cf, ammo, k_)) * mix[k_])
    out.append(f"the hardest share is {hard} ({mix[hard]}: {turret_hit(cf, ammo, hard):.1f} a bullet through its "
               f"armour {cf['res'].get(hard, [0, 0])[0]}/{cf['res'].get(hard, [0, 0])[1]:.0%})")
    caps = [min(NEST_GROUP, per - 2)] * workers
    parts = box_parts(worms, spawners, toward, caps, caps[0], cf)
    sites = [t for p in parts for t in p["sites"]]
    for extra in range(1, 31):
        cf2 = dict(cf, ammo_bonus=cf["ammo_bonus"] + 0.1 * extra)
        n = lure_sim(sites, worms, spawners, garrison, cf2, ammo, evo, tr, gunners=[p["stand"] for p in parts])
        if n and n["done"] and n["margin"] >= LOST_SAFETY:
            out.append(f"this box ({len(sites)} turrets) holds with +{0.1 * extra:.0%} more bullet damage "
                       f"(now +{cf['ammo_bonus'] + cf['turret_bonus']:.0%}: physical-projectile-damage research)")
            break
    else:
        out.append("no bullet research up to +300 % makes this box hold")
    for w_ in (6, 8):
        for k in (12, 16):
            ps = box_parts(worms, spawners, toward, [k] * w_, k, cf)
            ss = [t for p in ps for t in p["sites"]]
            n = lure_sim(ss, worms, spawners, garrison, cf, ammo, evo, tr, gunners=[p["stand"] for p in ps])
            if n and n["done"] and n["margin"] >= LOST_SAFETY:
                out.append(f"with today's research a box of {len(ss)} turrets ({w_} workers) holds (the chests hold "
                           f"{have.get('gun-turret', 0)}; one assault may take {MAX_TURRETS})")
                return "missing: " + "; ".join(out)
    out.append(f"with today's research no box up to 128 turrets holds the {len(garrison)} at once")
    return "missing: " + "; ".join(out)


def lure_carry(plan, workers):
    """Turrets and magazines the box and the throws add to every worker's kit: its box turrets,
    their loads (LOAD_SPARE over the most one box turret fires in any lure), and what the lures
    fire with AMMO_RESERVE on top, spread over the box's workers. Throwables: each thrower's
    throws x THROW_SPARE. Returns (turrets, magazines, box load, throwables per worker)."""
    box = plan.get("box") or []
    if not box:
        return 0, 0, 0, 0
    lures = [plan.get("box_numbers")] + [t["lure"] for t in plan.get("throws") or []] \
        + [st["lure"]["numbers"] for st in plan["strikes"] if st.get("lure")]
    lures = [n for n in lures if n and n.get("mags")]
    most = max((max(n["mags"]) for n in lures), default=0)
    load = max(LOAD, math.ceil(most * LOAD_SPARE) + 1)
    fired = sum(n["fired"] for n in lures[1:]) if len(lures) > 1 else sum(n["fired"] for n in lures)
    fired += sum(st.get("box_fired", 0) for st in plan["strikes"])   # the box fires beside the strikes too
    each = math.ceil(fired * (1 + AMMO_RESERVE) / len(box))
    turrets = max(len(p["sites"]) for p in box)
    per = Counter()
    for t in plan.get("throws") or []:
        per[t["worker"]] += math.ceil(t["count"] * THROW_SPARE)
    return turrets, turrets * load + each, load, max(per.values(), default=0)


def lost_point(strikes, cf, ammo, evo, tr, workers, turrets, mags):
    """When the attack is really lost: fewer turrets left than the hardest strike's least_turrets,
    or fewer magazines than that many turrets need loaded (LOAD each) plus what the rest fires."""
    least = [least_turrets(st, cf, ammo, evo, tr) for st in strikes]
    need_t = max(least, default=0)
    fired = sum(st["numbers"]["fired"] for st in strikes)
    return {"least": least, "turrets": need_t, "turret_reserve": workers * turrets - need_t,
            "mags": need_t * LOAD, "fired": fired, "mag_reserve": workers * (mags - OWN) - fired,
            "workers": max(1, math.ceil(need_t / max(1, min(NEST_GROUP, turrets))))}


RALLIES = 3   # rally points (bearings 40 degrees apart or more) a plan is tried from


def pick_rally(sv, cf, ground, c, u):
    """Rally points on quiet ground that the squad reaches through quiet ground from the side it
    comes from: [(rally, entry, waypoints entry -> rally)], up to RALLIES, best first. The entry is the edge of the
    ground (GROUND_RADIUS) towards the origin (the router brings the squad there); candidates
    within 90 degrees of that bearing, the nearest to the nest first (short walks to the stages),
    the first reachable one taken. 2026-12-20: the straight rally (323,145) of the east nest lay
    behind a cliff, 100-123 tiles of walking from the stages 26-34 tiles away."""
    ws, ss = sv["worms"], sv["spawners"]
    base = math.atan2(u[1], u[0])
    entry = None
    for k in (0, 1, -1, 2, -2, 3, -3, 4, -4):
        a_ = base + k * math.radians(15)
        e = (round(c[0] + math.cos(a_) * (GROUND_RADIUS - 10), 1), round(c[1] + math.sin(a_) * (GROUND_RADIUS - 10), 1))
        i = ground.g.index(*e)
        if i is not None and not ground.g.blocked[i] and quiet(e, ss, ws, cf):
            entry = e
            break
    if entry is None:
        return None
    cands = []
    for k in range(-6, 7):
        a_ = base + k * math.radians(15)
        for r in range(26, GROUND_RADIUS - 15, 4):
            p = (round(c[0] + math.cos(a_) * r, 1), round(c[1] + math.sin(a_) * r, 1))
            i = ground.g.index(*p)
            if i is None or ground.g.blocked[i] or not quiet(p, ss, ws, cf) or noise(p, ss, ws, cf) < -8:
                continue   # the first quiet radius on this bearing (and up to 8 tiles beyond it)
            cands.append((r + 2 * abs(k), p))
    out = []
    for _, p in sorted(cands):
        if any(abs((math.atan2(p[1] - c[1], p[0] - c[0]) - math.atan2(q[1] - c[1], q[0] - c[0]) + math.pi)
                   % (2 * math.pi) - math.pi) < math.radians(40) for q, _, _ in out):
            continue   # another bearing than the rallies already taken
        # the rally is on the nest's side of every cliff: the last quiet point on the way to the
        # nest centre is reached through quiet ground without a long way round
        probe, n_ = p, max(1, int(d(p, c)))
        for k in range(1, n_):
            q = (p[0] + (c[0] - p[0]) * k / n_, p[1] + (c[1] - p[1]) * k / n_)
            if not quiet(q, ss, ws, cf):
                break
            probe = q
        if probe != p:
            near = ground.path(p, probe, ss, ws, cf)
            if not near or near[1] > 2 * d(p, probe) + 15:
                continue
        got = ground.path(entry, p, ss, ws, cf)
        if got:
            out.append((p, entry, got[0]))
            if len(out) >= RALLIES:
                break
    return out


def approach(sv, origin):
    """The nest centre, the unit vector towards the side we come from, and the rally point (RALLY
    tiles out, and outside every worm's range with room to spare)."""
    c = centre_of(sv["spawners"] or sv["worms"])
    u = unit(origin[0] - c[0], origin[1] - c[1])
    dist = max([RALLY] + [d(c, xy(w)) + w["range"] + 10 for w in sv["worms"]])
    return c, u, (round(c[0] + u[0] * dist, 1), round(c[1] + u[1] * dist, 1))


def draft(nest, origin, workers, cf=None, info=None):
    """Survey and plan every strike as far as it can be known before the fight."""
    global PLACE_MEMO, GROUND
    PLACE_MEMO = {}
    try:
        return _draft(nest, origin, workers, cf, info)
    finally:
        PLACE_MEMO = None
        GROUND = None


def _draft(nest, origin, workers, cf=None, info=None):
    sv = survey(*nest)
    if not sv["spawners"] and not sv["worms"]:
        raise SystemExit(f"no spawner or worm within {SURVEY_RADIUS} tiles of {nest}")
    cf = dict(cf or creep_facts())   # this draft's own: worn, shield, spread and roam differ per squad
    info = info or depot_stock()
    have = stock_totals(info)
    # the armour first: every number of damage on a worker counts its resistances (cf["worn"])
    armour, armour_note = pick_armour(have, workers, cf)
    cf["worn"] = armour
    suit, shield, suit_note = pick_suit(armour, have, workers, cf)
    cf["shield"] = shield      # the strikes wait for it charged (Run.charge)
    # the garrison's reach ("reach"): where it stands (survey positions), roaming groups, the
    # ground (world.db) every walk is planned over, and a rally point the squad reaches through
    # quiet ground from the side it comes from
    cf["spread"] = spread_of(sv)
    cf["roam"] = roam_of(sv.get("units_at"), sv["spawners"])
    c, u, rally = approach(sv, origin)
    tr = sv["turret"]["range"]
    ground, ground_note, entry, entry_path = None, None, None, None
    global GROUND
    try:
        ground = GROUND = Ground(c)
    except Exception as why:   # no world.db here (tests, a fresh checkout): straight walks, said so
        ground_note = f"the known map (world.db) could not be read ({why}): walks are planned as straight lines"
    rallies = [(rally, None, None)]
    if ground is not None:
        rallies = pick_rally(sv, cf, ground, c, u) or []
        if not rallies:
            ground_note = ("no quiet rally point is reachable through quiet ground from the side we come from "
                           "(cliffs, water or the nest's reach in between)")
            rallies = [(rally, None, None)]
    hard = any(not w["name"].startswith("small") for w in sv["worms"])
    tried = []
    for rally, entry, entry_path in rallies:   # the first rally whose plan holds
        tried += _variants(nest, origin, workers, sv, cf, info, have, c, rally, entry, entry_path, ground, hard)
        if any(not p_["problems"] for p_ in tried):
            break
    plan = next((p for p in tried if not p["problems"] and have.get(p["ammo"], 0) >= workers * p["mags"]), None) \
        or next((p for p in tried if not p["problems"]), None) \
        or min(tried, key=lambda p: (not p["strikes"], len(p["problems"])))
    plan["armour"], plan["armour_note"] = armour, armour_note
    plan["suit"], plan["shield"], plan["suit_note"] = suit, shield, suit_note
    plan["ground_note"] = ground_note
    if ground_note and ground is not None:
        plan["problems"] = list(plan["problems"]) + [ground_note]
    plan["throw_note"] = "; ".join(
        f"{it} is researched but the chests hold none: no worm is killed by throws (not hand-crafted: the mall "
        f"or bin/arsenal should make {it}; small worms take {math.ceil(200 / max(0.1, throw_hit(cf, it, 'small-worm-turret')))} each)"
        for it in THROW_ORDER if (cf.get("enabled") or {}).get(it) and not have.get(it, 0) and sv["worms"]) or None
    plan["variants"] = [(("box + " + p["throw_item"]) if p.get("throws") else "box" if p.get("box") else "plain",
                         p["ammo"], len(p["problems"]), p["rally"]) for p in tried]
    plan["lost"] = lost_point(plan["strikes"], cf, plan["ammo"], sv["evolution"], tr, workers, plan["turrets"], plan["mags"])
    plan["fish"] = FISH if have.get("raw-fish", 0) >= workers * FISH else 0
    return plan


def _variants(nest, origin, workers, sv, cf, info, have, c, rally, entry, entry_path, ground, hard):
    """The plans from one rally point: plain, then with a kill box (and throws), per ammunition."""
    start = (round(c[0] + (rally[0] - c[0]) * 0.75, 1), round(c[1] + (rally[1] - c[1]) * 0.75, 1))
    # The better ammunition first. A plan that is feasible but finds the chests short beats one
    # in stock that is not feasible (firearm rounds against medium biters: 2.7 a bullet, not 6.5):
    # `plan` then says what the chests lack instead of planning a fight that is lost.
    tried = []
    for ammo in AMMOS:
        if ammo != AMMOS[0] and hard:
            break   # firearm rounds hardly scratch a medium worm (2 a bullet)
        strikes, problems = plan_strikes(sv, cf, ammo, workers, start, ground=ground, rally=rally)
        variants = [{"strikes": strikes, "problems": problems}]
        if problems:   # the garrison or the worms break a strike: a kill box first (and throws)
            for throw in (True, False):
                v = lure_variant(sv, cf, ammo, workers, start, have, throw=throw, ground=ground, rally=rally)
                if v and not (throw and not v["throws"]):
                    variants.append(v)
        for v in variants:
            turrets, mags, fired, load = strike_carry(v["strikes"], workers)
            bt, bm, bload, per_throw = lure_carry(v, workers)
            plan = {"nest": nest, "centre": c, "origin": origin, "survey": sv, "rally": rally, "start": start,
                    "workers": workers, "ammo": ammo, "facts": cf, "info": info, "box": None, "throws": [],
                    "throw_item": None, "box_load": bload, "throw_each": per_throw, "entry": entry,
                    "entry_path": entry_path}
            plan.update(v)
            plan.update(turrets=turrets + bt, mags=mags + bm, fired=fired, load=load)
            tried.append(plan)
        if any(not p_["problems"] and have.get(ammo, 0) >= workers * p_["mags"] for p_ in tried):
            break
    return tried





def creep_workers(sv):
    """Squad size: 2 workers for a small nest, 4 when it has more than 8 structures."""
    return 4 if len(sv["spawners"]) + len(sv["worms"]) > 8 else 2


MAX_SQUAD = 4            # workers a creep assault takes at most (NAMES, run)


def creep_plan(nest, origin, workers, grow=False):
    """The dry plan and the kits it takes: (plan, kits, info, problem). With grow, a squad whose plan
    has problems is tried again one worker larger, up to MAX_SQUAD: the units that go for the workers
    while they step in split over more of them, and each sets fewer turrets (2026-12-20: 2 workers
    took <= 300 of 450 in modular armour with 4 shields at (-83,-441), 3 workers took <= 175).
    Returns the first squad without problems, else the one with the fewest."""
    best = None
    for w in range(workers, (MAX_SQUAD if grow else workers) + 1):
        got = _creep_plan(nest, origin, w)
        bad = len(got[0]["problems"]) + (1 if got[3] else 0)
        if best is None or bad < best[0]:
            best = (bad, got)
        if not bad:
            break
    return best[1]


def _creep_plan(nest, origin, workers):
    info = depot_stock()
    plan = draft(nest, origin, workers, info=info)
    kits, info, problem = kit_for(workers, plan["mags"], plan["ammo"], info=info, turrets=plan["turrets"],
                                  fish=plan["fish"], armour=plan.get("armour", "light-armor"),
                                  suit=plan.get("suit"), throw=(plan["throw_item"], plan.get("throw_each", 0)) if plan.get("throws") else None)
    return plan, kits, info, problem


def describe(plan, kits, info, problem):
    sv, cf, ammo = plan["survey"], plan["facts"], plan["ammo"]
    c, n_w = plan["centre"], plan["workers"]
    evo, tr = sv["evolution"], sv["turret"]["range"]
    units = sum(sv["units"].values())
    print(f"nest centre ({c[0]:.1f},{c[1]:.1f}): {len(sv['spawners'])} spawners, {len(sv['worms'])} worms, "
          f"{units} units {dict(sv['units'])}; {sv['ours']} buildings of ours within {SURVEY_RADIUS} tiles")
    for s in sv["spawners"]:
        print(f"  {s['name']:20} ({s['x']:6.1f},{s['y']:6.1f}) hp {s['hp']}")
    for w in sv["worms"]:
        print(f"  {w['name']:20} ({w['x']:6.1f},{w['y']:6.1f}) hp {w['hp']} range {w['range']}")
    ch = sv["character"]
    bonus = cf["ammo_bonus"] + cf["turret_bonus"]
    print(f"game: gun turret range {tr}, hp {cf['turret_hp']}, {turret_rate(cf):.1f} bullets/s "
          f"(= {turret_rate(cf) / (cf.get('mag') or {}).get(ammo, 10):.1f} magazines/s firing); {ammo} {cf['ammo'][ammo]} physical "
          f"+{bonus:.0%} research; worker hp {cf['worker_hp']}, heals {cf.get('heal', 9):.0f}/s after "
          f"{cf.get('combat', 10):.0f} s out of combat, build reach {ch['build']}, runs {cf['run']:.1f} tiles/s")
    seen = sorted({x["name"] for x in sv["worms"] + sv["spawners"]}
                  | {u_ for s in sv["spawners"] for u_ in spawner_mix(cf, s["name"], evo)} | set(sv["units"]))
    print("  one turret's damage per second on: " + ", ".join(f"{k} {turret_dps(cf, ammo, k):.0f}" for k in seen))
    print("  damage per second on one turret: " + ", ".join(f"{k} {fire_of(cf, k):.0f}" for k in seen if fire_of(cf, k)))
    for s_name in sorted({s["name"] for s in sv["spawners"]}):
        sp = (cf.get("spawner") or {}).get(s_name) or {}
        mix = spawner_mix(cf, s_name, evo)
        print(f"  {s_name}: a unit every {spawn_seconds(cf, s_name, evo):.2f} s at evolution {evo:.2f}, keeps "
              f"{sp.get('owned', 7)} (+{sp.get('defensive', 0)} defending), heals {sp.get('heal', 1.2):.1f}/s; makes "
              + ", ".join(f"{k} {v:.0%}" for k, v in sorted(mix.items(), key=lambda kv: -kv[1])))
    print("  turret priority (Smith's rule, most fire removed per second of killing first): "
          + " > ".join(threat_rank(cf, ammo, seen)))
    print(f"approach from ({plan['origin'][0]:.0f},{plan['origin'][1]:.0f}); rally and retreat point {plan['rally']}"
          + (f", reached from {plan['entry']} through quiet ground ({len(plan.get('entry_path') or [])} legs)"
             if plan.get("entry") else ""))
    roam = cf.get("roam") or []
    print(f"reach (docs/assault.md): units see a worker {vision(cf):.0f} tiles off; the home garrison stands up to "
          f"{cf.get('spread', SPREAD_DEFAULT):.0f} tiles off its spawners (surveyed): quiet ground is {reach(cf):.0f}+ "
          f"tiles from every spawner, outside every worm's range +{WORM_MARGIN}"
          + (f", {vision(cf) + REACT_MARGIN:.0f}+ from {len(roam)} spots of roaming units (e.g. "
             + " ".join(f"({q[0]:.0f},{q[1]:.0f})" for q in roam[:4]) + ")" if roam else "")
          + "; every walk goes through it over the known map, every strike starts at quiet stages and steps in together")
    if plan.get("ground_note"):
        print("  NOTE: " + plan["ground_note"])
    print(f"squad: {n_w} workers, each carries {plan['turrets']} turrets and {plan['mags']} {ammo} "
          f"(incl. {OWN} for its gun), ammunition {ammo}; no turret holds a position: every step is a strike, "
          f"then all its turrets are picked up at once")
    arm = plan.get("armour", "light-armor")
    res = ", ".join(f"{k_} {v[0]:g}/{v[1]:.0%}" for k_, v in sorted(((cf.get("armor") or {}).get(arm) or {}).items()))
    print(f"armour: {arm} ({res or 'resistances unknown'}); a small worm's acid on a worker "
          f"{worm_on_worker(cf, 'small-worm-turret'):.1f}/s, a medium biter's bite "
          f"{unit_on_worker(cf, 'medium-biter'):.1f}/s (through the armour)")
    if plan.get("armour_note"):
        print("  NOTE: " + plan["armour_note"])
    if plan.get("suit"):
        print(f"  grid: {', '.join(f'{n} {k}' for k, n in sorted(plan['suit'].items()))} per worker: shield "
              f"{plan['shield']:.0f} on top of {cf['worker_hp']} health ({worker_pool(cf):.0f} in all); every strike "
              f"waits until the shields are {CHARGED:.0%} charged (at most {CHARGE_WAIT} s, solar charges nothing at night)")
    if plan.get("suit_note"):
        print("  NOTE: " + plan["suit_note"])
    if plan.get("throw_note"):
        print("  NOTE: " + plan["throw_note"])
    print("variants tried: " + "; ".join(f"{v[0]} with {v[1]} from ({v[3][0]:.0f},{v[3][1]:.0f}): {v[2]} problems"
                                         if len(v) > 3 else f"{v[0]} with {v[1]}: {v[2]} problems"
                                         for v in plan.get("variants") or []))
    if plan.get("box"):
        bn = plan.get("box_numbers") or {}
        print(f"kill box (lure, wiki 敵 終盤): {sum(len(p['sites']) for p in plan['box'])} turrets outside every worm's "
              f"range (by {BOX_CLEAR:.1f}), {plan['box_load']} magazines loaded in each; stands until the last strike "
              f"that needs it, collected at the end")
        for p in plan["box"]:
            print(f"      worker {p['worker'] + 1} at {p['stand']}: " + " ".join(f"({t[0]:.0f},{t[1]:.0f})" for t in p["sites"]))
        if bn:
            print(f"      against the largest garrison ({plan['garrison']} units, all called at once, each on its nearest "
                  f"box turret, at most the melee room round it): dead in {bn['seconds']:.1f} s, worst turret takes "
                  f"<= {bn['worst']:.0f} of {cf['turret_hp']} (margin {bn['margin']:.1f}), fires {bn['fired']} magazines")
    for t in plan.get("throws") or []:
        w = t["target"]
        print(f"  throw: worker {t['worker'] + 1} stands at {t['stand']} ({t['inside']:.1f} inside the range of "
              f"{w['name']} ({w['x']:.0f},{w['y']:.0f})), throws {t['count']} {t['item']} at {t['aim']} "
              f"({throw_hit(cf, t['item'], w['name']):.0f} a throw), kills {len(t['kills'])} worms in "
              f"{t['seconds']:.1f} s; acid on the thrower <= {t['worker_damage']:.0f} of {worker_pool(cf):.0f} "
              f"(margin {t['worker_margin']:.1f}); the {t['garrison']} called run into the box "
              f"(margin {t['lure']['margin']:.1f}, dead in {t['lure']['seconds']:.1f} s); runs back: {t['chase']}")
    for k, st in enumerate(plan["strikes"], 1):
        n = st["numbers"]
        lu = st.get("lure")
        if lu:
            b, ln = lu["bait"], lu["numbers"] or {}
            print(f"  lure before strike {k}: " + (
                f"a worker steps to {b['stand']} ({d(b['stand'], xy(b['target'])):.0f} tiles from {b['target']['name']} "
                f"({b['target']['x']:.0f},{b['target']['y']:.0f}), {BAIT_IN:.0f} inside the reach), waits {BAIT_FIRE:.1f} s (worm acid <= "
                f"{b['worker_damage']:.0f}, margin {b['worker_margin']:.1f}) and runs back to {lu['cover']}: {lu['chase']}; "
                if b else "no bait spot; ")
                + f"the box takes the {lu['garrison']} called in {ln.get('seconds', 0):.1f} s (margin "
                  f"{ln.get('margin', 0):.1f}, box workers {ln.get('worker_margin', math.inf):.1f}); the strike meets the "
                  f"{lu['residual']} made since")
        names = ", ".join(f"{v} {kk}" for kk, v in sorted(n["target_names"].items()))
        print(f"  strike {k} [{st['kind']}s] {len(n['targets'])} targets ({names}) with {n['turrets']} turrets "
              f"from {len(st['parts'])} workers, {st['load']} magazines loaded in each:")
        for p in st["parts"]:
            what = {"creep": "outside every worm's range", "salvo": f"waits at {p['pre']}, steps {p['inside']:.1f} into the range to",
                    "nest": "in the nest (no worm left)"}[p["kind"]]
            aim = f" on {p['target']['name']} ({p['target']['x']:.0f},{p['target']['y']:.0f})" if p.get("target") else ""
            print(f"      worker {p['worker'] + 1} {what} {p['stand']}{aim}: " + " ".join(f"({t[0]:.0f},{t[1]:.0f})" for t in p["sites"]))
            if p.get("stage"):
                print(f"        waits at {p['stage']} (quiet; walk there {p.get('walk', 0):.0f} tiles, {p.get('line', 0):.0f} "
                      f"straight), steps in {d(p['stage'], p.get('pre') or p['stand']):.1f} tiles")
        kill = n["kill"] if n["kill"] is not None else STRIKE_LIMIT
        print(f"      numbers: targets dead {kill:.1f} s after the turrets are set (1 s setup), units cleared at "
              f"{n['seconds']:.1f} s; {n['defenders']} defenders + {n['spawned']} spawned "
              f"({n['rate']:.2f}/s from {n['spawners']} live spawners); worst turret takes <= {n['worst']:.0f} of "
              f"{cf['turret_hp']} (worms {n['worm_damage']:.0f}, units {n['unit_damage']:.0f}, of which spawned "
              f"{n['brood_damage']:.0f}): margin {n['margin']:.1f}; fires {n['fired']} magazines "
              f"(most in one turret {max(n['mags'] or [0])}, loaded {st['load']})"
              + f"; workers: last turret set {n.get('step_in', 0):.1f} s after the step in, the worst worker takes <= "
                f"{n.get('worker_damage', 0):.0f} of {worker_pool(cf):.0f} (margin {n['worker_margin']:.1f}, least {SAFETY})"
              + ("" if n["ok"] else "  <-- NOT HOLDING" if not n["holds"] else
                 (f"  <-- thin (worker margin under {SAFETY}: the plan refuses it)"
                  if n.get("worker_margin", 1e9) < SAFETY else
                  f"  <-- thin (under {STRIKE_SAFETY}: the reserve replaces a loss)")))
        if st["kind"] == "spawner":
            print(f"      out-pacing the spawners: {len(n['targets'])} spawners ({sum(s['hp'] for s in st['spawners'] if any(d(xy(s), p) < .5 for p in n['targets'])):.0f} HP) "
                  f"dead in {kill:.1f} s; in that time they make {n['spawned']} units, whose bites on one turret come to "
                  f"<= {n['brood_damage']:.0f} of {cf['turret_hp']}")
    lost = plan["lost"]
    print(f"reserve: {n_w} x {plan['turrets']} = {n_w * plan['turrets']} turrets carried, the largest strike sets "
          f"{max((s['numbers']['turrets'] for s in plan['strikes']), default=0)}; magazines {n_w * plan['mags']} carried, "
          f"{lost['fired']} expected to be fired")
    print(f"the attack is really lost when: fewer than {lost['turrets']} turrets are left (the hardest strike's least: "
          f"{lost['turret_reserve']} may be lost and replaced), fewer than {lost['mags'] + lost['fired']} magazines "
          f"before the first strike ({lost['mag_reserve']} may go beyond the plan), or fewer than {lost['workers']} "
          f"workers can set them; least turrets per strike: {lost['least']}")
    print(f"healing: a hurt worker (under half health) steps back behind its turrets and rejoins at {HEALED:.0%}"
          + (f"; {plan['fish']} raw fish each" if plan["fish"] else "; no raw fish in the chests: regeneration only"))
    slots = plan["turrets"] / ((cf.get("stack") or {}).get("gun-turret", 50)) + plan["mags"] / ((cf.get("stack") or {}).get(ammo, 100))
    print(f"inventory: ~{math.ceil(slots) + 3 + (1 if plan['fish'] else 0)} of {cf.get('inv', SLOTS)} slots per worker")
    takes, crafts, seconds = Counter(), Counter(), 0.0
    for kit in kits:
        for (_, item), count in kit.takes.items():
            takes[item] += count
        for recipe, runs in kit.crafts.items():
            crafts[recipe] += runs
            seconds += runs * info["recipes"][recipe].get("energy", 1)
    have = stock_totals(info)
    print("taken from the chests: " + (", ".join(f"{c_} {item} (of {have[item]})" for item, c_ in takes.items()) or "nothing"))
    print("hand-crafted: " + (", ".join(f"{c_} {item}" for item, c_ in crafts.items()) or "nothing")
          + f" (~{seconds / max(1, len(kits)):.0f} s per worker)")
    walk = d(HOME, c) / (ch["speed"] * 60)
    walks = [p.get("walk", 0) for st in plan["strikes"] for p in st["parts"]]
    fight = sum(st["numbers"]["seconds"] + 25 for st in plan["strikes"]) + sum(walks) / max(1, n_w) / cf.get("run", 9.0)
    print(f"time: ~{seconds / max(1, len(kits)) + 2 * walk + fight:.0f} s ({walk:.0f} s walk each way, "
          f"~{fight:.0f} s of strikes incl. 30 s each to walk, set and pick up)")
    cost = evolution_cost(sv)
    print(f"cost: evolution {evo:.4f} -> +{cost:.4f} for {len(sv['spawners'])} spawners "
          f"(destroy_factor {sv['destroy_factor']} each); returned afterwards: turrets, unused magazines and repair packs")
    bad = list(plan["problems"])
    if problem:
        bad.append("chests: " + problem)
    carried = n_w * plan["mags"]
    if n_w * plan["turrets"] > MAX_TURRETS or carried > CREEP_MAGAZINES:
        bad.append(f"over the allowance ({MAX_TURRETS} turrets, {CREEP_MAGAZINES} made magazines): "
                   f"{n_w * plan['turrets']} turrets, {carried} magazines")
    if have.get(ammo, 0) < carried:
        bad.append(f"the chests hold {have.get(ammo, 0)} {ammo}, the squad carries {carried}")
    if plan["mags"] - OWN < plan["turrets"] * LOAD:
        bad.append(f"a worker carries {plan['mags'] - OWN} magazines for {plan['turrets']} turrets x {LOAD}")
    for b in bad:
        print("PROBLEM: " + b)
    if not bad:
        print(f"ok: ready to run ({len(plan['strikes'])} strikes)")
    return not bad


# --- the fallen workers' kit (bin/assault loot) ----------------------------------------------
#
# A strike that goes wrong leaves its workers' corpses near the nest with the whole kit (the east
# nest, 2026-12-20: 15 corpses, ~56 turrets, ~1,480 piercing magazines at (339..342, 126..170)).
# build.salvage only takes corpses 90 tiles from every nest. A corpse is looted when it lies on
# quiet ground ("reach": outside every worm's range, beyond the garrison's reach of every spawner
# and every roaming unit's vision) and a quiet walk leads there from a rally point; one helper
# goes (crew `loot` takes what fits), the director hands its load in. A corpse inside the reach
# waits until what makes it noisy is gone: the worms or spawners named (a strike), or the roaming
# units (they go home, or a lure into a kill box takes them).

def loot_plan(nest, origin=HOME):
    sv = survey(*nest)
    cf = dict(creep_facts())
    cf["spread"], cf["roam"] = spread_of(sv), roam_of(sv.get("units_at"), sv["spawners"])
    c, u, rally = approach(sv, origin)
    global GROUND
    ground, note = None, None
    try:
        ground = GROUND = Ground(c)
    except Exception as why:
        note = f"the known map (world.db) could not be read ({why})"
    try:
        ws, ss = named(sv["worms"], cf), sv["spawners"]
        rallies = pick_rally(sv, cf, ground, c, u) if ground else []
        start = rallies[0] if rallies else None
        rows = []
        for k in sv["corpses"]:
            p = (k["x"], k["y"])
            why = []
            for w in ws:
                if d(p, xy(w)) < w["range"] + WORM_MARGIN:
                    why.append(f"{w['name']} ({w['x']:.0f},{w['y']:.0f}) reaches it by {w['range'] + WORM_MARGIN - d(p, xy(w)):.0f}")
            for s_ in ss:
                if d(p, xy(s_)) < reach(cf):
                    why.append(f"{s_['name']} ({s_['x']:.0f},{s_['y']:.0f}): its garrison sees it ({reach(cf) - d(p, xy(s_)):.0f} inside)")
            near = [q for q in cf["roam"] if d(p, q) < vision(cf) + REACT_MARGIN]
            if near:
                why.append(f"roaming units at {len(near)} spots within {vision(cf) + REACT_MARGIN:.0f} (e.g. ({near[0][0]:.0f},{near[0][1]:.0f}))")
            way = None
            if not why and ground and start:
                way = ground.path(start[0], p, ss, ws, cf)
                if way is None:
                    why.append("no quiet way from the rally point")
            rows.append({"corpse": k, "why": why, "way": way})
        return {"survey": sv, "facts": cf, "rally": start, "rows": rows, "note": note}
    finally:
        GROUND = None


def describe_loot(lp):
    rows = lp["rows"]
    total = Counter()
    for r in rows:
        total.update(r["corpse"]["items"])
    print(f"{len(rows)} corpses within {SURVEY_RADIUS} tiles: " + (", ".join(f"{v} {k}" for k, v in total.most_common(8)) or "empty"))
    cf = lp["facts"]
    print(f"quiet ground: {reach(cf):.0f}+ tiles from every spawner, outside every worm's range, "
          f"{vision(cf) + REACT_MARGIN:.0f}+ from roaming units ({len(cf.get('roam') or [])} spots)")
    if lp.get("note"):
        print("NOTE: " + lp["note"])
    ready = [r for r in rows if not r["why"]]
    for r in rows:
        k = r["corpse"]
        what = ", ".join(f"{v} {n}" for n, v in sorted(k["items"].items(), key=lambda kv: -kv[1])[:4]) or "empty"
        state_ = (f"ready ({r['way'][1]:.0f} tiles from the rally)" if r["way"] else "ready") if not r["why"] \
            else "waits: " + "; ".join(r["why"][:3])
        print(f"  ({k['x']:.0f},{k['y']:.0f}) {k['stacks']} stacks ({what}): {state_}")
    if rows and not ready:
        print("needs: the corpses lie inside the nest's reach; they are looted after the strikes that kill what is "
              "named (the run's wrap-up loots them while workers are alive), or once the roaming units have gone")
    return ready


def run_loot(nest, origin=HOME):
    """One helper walks through quiet ground to every ready corpse and loots it (crew `loot`, only
    what fits); the director hands its load in when it is done (as build.salvage)."""
    lp = loot_plan(nest, origin)
    ready = describe_loot(lp)
    if not ready or not lp["rally"]:
        print("nothing to loot now")
        return []
    from . import build
    rally, entry, entry_path = lp["rally"]
    cmds = [{"type": "walk", "x": entry[0], "y": entry[1], "radius": 2}] + walk_cmds(entry_path, 2)
    at = rally
    for r in sorted(ready, key=lambda r_: d(rally, (r_["corpse"]["x"], r_["corpse"]["y"])))[:SALVAGE_TRIP]:
        p = (r["corpse"]["x"], r["corpse"]["y"])
        cmds += walk_cmds(cut_legs([p], at), 1.5) + [{"type": "loot"}]
        at = p
    cmds += walk_cmds(cut_legs([rally, entry], at), 2)
    names = build.start([(None, None, cmds)], build.HELPERS)
    print("looting: " + ", ".join(names) + f" ({min(len(ready), SALVAGE_TRIP)} corpses; the director hands the load in)")
    return names


SALVAGE_TRIP = 8   # corpses one loot trip visits (each holds a worker's kit: ~14 turrets, ~350 magazines, 5 slots)


# --- nests ---------------------------------------------------------------------------------

COMPASS = ["e", "se", "s", "sw", "w", "nw", "n", "ne"]


def nests():
    from . import threat
    obs = threat.observe()
    out = []
    for n in obs["nests"]:
        a = math.atan2(n["y"], n["x"])
        n["compass"] = COMPASS[round(a / (math.pi / 4)) % 8]
        out.append(n)
    return out


def resolve(word):
    if "," in word:
        x, y = word.split(",")
        return float(x), float(y)
    found = nests()
    if word.lower() != "nearest":
        found = [n for n in found if n["compass"] == word.lower()]
    if not found:
        raise SystemExit(f"no nest matches {word!r}; give X,Y")
    n = min(found, key=lambda n: n["distance"])
    return round(n["x"], 1), round(n["y"], 1)


def rank():
    """Nests by threat: those inside the pollution cloud first, then by how close the cloud and they are."""
    found = nests()
    found.sort(key=lambda n: (0 if (n["cloud_gap"] == 0 or n["pollution"] > 0) else 1, n["cloud_gap"], n["distance"]))
    print("  #  cloud  dist  centre        spawners worms units  note")
    for i, n in enumerate(found[:8], 1):
        cloud = "IN" if n["cloud_gap"] == 0 or n["pollution"] > 0 else (f"{n['cloud_gap']} ch" if n["cloud_gap"] < 99 else "-")
        note = "attacking now" if cloud == "IN" else ("next to be polluted" if n["cloud_gap"] == 1 else "")
        print(f"  {i}  {cloud:>5} {n['distance']:5.0f}  ({n['x']:5.0f},{n['y']:5.0f})  {n['spawners']:8} {n['worms']:5} {n['units']:5}  {note}")
    return found


H_NEAREST = r'''
local p = helpers.json_to_table([==[
%s]==])
local s = game.surfaces[1]
local best, what = 1e9, nil
for _, e in pairs(s.find_entities_filtered{force = "player", area = {{p.x - p.r, p.y - p.r}, {p.x + p.r, p.y + p.r}}}) do
  if not (e.type == "character" or e.type == "character-corpse" or e.type == "entity-ghost"
      or e.type == "tile-ghost" or e.type == "item-entity" or e.type == "item-request-proxy") then
    local q = e.position
    for _, t in pairs(p.enemies) do
      local dx, dy = q.x - t[1], q.y - t[2]
      local dd = math.sqrt(dx * dx + dy * dy)
      if dd < best then best, what = dd, {e.name, q.x, q.y} end
    end
  end
end
rcon.print(helpers.table_to_json({d = best, what = what}))
'''


def nearest_asset(sv, centre, r=SURVEY_RADIUS + 30):
    """Our nearest building to any spawner or worm of the nest (bounded box around it)."""
    enemies = [[e["x"], e["y"]] for e in sv["spawners"] + sv["worms"]]
    out = json.loads(rcon.lua(H_NEAREST % json.dumps({"x": centre[0], "y": centre[1], "r": r, "enemies": enemies})).strip())
    return out["d"] if out.get("what") else None, out.get("what")


def order_nests(words):
    """The given nests, one row per nest (points whose surveys find the same spawners are one),
    nearest to our buildings first: what each costs and how it is taken."""
    cf = creep_facts()
    seen, rows = {}, []
    for word in words:
        nest = resolve(word)
        sv = survey(*nest)
        key = frozenset((round(s_["x"]), round(s_["y"])) for s_ in sv["spawners"] + sv["worms"])
        if not key:
            print(f"{word}: no spawner or worm within {SURVEY_RADIUS} tiles")
            continue
        if key in seen:
            seen[key]["names"].append(word)
            continue
        c = centre_of(sv["spawners"] or sv["worms"])
        dist, what = nearest_asset(sv, c)
        mode, why = choose(sv)
        workers = creep_workers(sv)
        row = {"names": [word], "centre": c, "sv": sv, "dist": dist, "what": what, "mode": mode, "why": why,
               "workers": workers, "mags": creep_ammo(sv, cf, AMMOS[0])[0],
               "carry": creep_carry(sv, cf, AMMOS[0], workers, group_size(workers))}
        seen[key] = row
        rows.append(row)
    rows.sort(key=lambda r: (r["dist"] if r["dist"] is not None else 1e9, -len(r["sv"]["spawners"])))
    print(" #  nest (points)                         spawners worms (medium+)  nearest building of ours        "
          "mode   squad  magazines (carried)  evolution")
    evo = 0.0
    for i, r in enumerate(rows, 1):
        sv = r["sv"]
        hard = sum(1 for w in sv["worms"] if not w["name"].startswith("small"))
        near = (f"{r['dist']:5.1f} tiles ({r['what'][0]})" if r["dist"] is not None else "none within reach")
        cost = evolution_cost(sv)
        evo += cost
        print(f"{i:2}  ({r['centre'][0]:.0f},{r['centre'][1]:.0f}) {'+'.join(r['names']):26} {len(sv['spawners']):8} "
              f"{len(sv['worms']):5} ({hard})       {near:31} {r['mode']:6} {r['workers']:5}  ~{r['mags']:3} ({r['carry']:3})"
              f"           +{cost:.4f}")
    print(f"evolution now {rows[0]['sv']['evolution']:.4f} -> about +{evo:.4f} for all of them" if rows else "nothing")
    for r in rows:
        print(f"  bin/assault plan {r['names'][0]}   then   bin/assault run {r['names'][0]} --mode {r['mode']}"
              + ("" if r["mode"] != "none" else "   (no mode: " + r["why"] + ")"))
    return rows


# --- early-nest watch (2026-12-20, wiki 敵: a new nest is set 3-7 chunks from an old one, in a
# chunk with few buildings, by a small group that takes time to settle; killed while it has 1-3
# spawners it never grows) -----------------------------------------------------------------

WATCH = RUNTIME / "assault-watch.json"
WATCH_SPAWNERS = 3       # a nest with at most this many spawners is an early nest
WATCH_CHUNKS = 3         # ... watched while it is within this many chunks of the pollution cloud
WATCH_NEAR = 96          # ... or this many tiles from our nearest building
WATCH_ALONE = 64         # tiles: a small group nearer than this to another nest is part of it (the
                         # threat look groups spawners within 24 tiles), not an early nest
WATCH_PLANS = 3          # dry plans per look (each a bounded survey and a few placeability asks)
NESTS_FRESH = 600        # seconds: runtime/threat-nests.json (the director's minute look) is used when this fresh


def nest_chunk(n):
    return f"{math.floor(n['x'] / 32)},{math.floor(n['y'] / 32)}"


def watch_nests():
    """The nests as the director last saw them (agent/threat.py writes runtime/threat-nests.json
    every minute: one bounded look), or one look now when that file is stale."""
    from . import threat
    try:
        if time.time() - threat.NESTS.stat().st_mtime < NESTS_FRESH:
            rows = json.loads(threat.NESTS.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                return rows
    except (OSError, ValueError):
        pass
    return [{k: n.get(k) for k in ("x", "y", "spawners", "worms", "cloud_gap", "distance")} for n in threat.observe()["nests"]]


def early(nests):
    """The early nests: 1 to WATCH_SPAWNERS spawners, WATCH_ALONE tiles or more from every other
    nest, within WATCH_CHUNKS of the cloud or WATCH_NEAR tiles of our buildings, nearest first."""
    alone = lambda n: all(m is n or d((m["x"], m["y"]), (n["x"], n["y"])) >= WATCH_ALONE for m in nests)
    out = [n for n in nests if 1 <= (n.get("spawners") or 0) <= WATCH_SPAWNERS and alone(n)
           and ((n.get("cloud_gap") if n.get("cloud_gap") is not None else 99) <= WATCH_CHUNKS
                or (n.get("distance") if n.get("distance") is not None else 1e9) <= WATCH_NEAR)]
    return sorted(out, key=lambda n: (n.get("distance") or 1e9, n.get("cloud_gap") or 99))


def watch_diff(nests, seen):
    """Mark each early nest new (its chunk not seen at the last look, or more spawners than then)."""
    rows = []
    for n in early(nests):
        key = nest_chunk(n)
        old = seen.get(key)
        rows.append(dict(n, key=key, new=old is None or (n.get("spawners") or 0) > old.get("spawners", 0),
                         first=(old or {}).get("first")))
    return rows


def quiet_plan(nest, origin):
    """creep_plan + describe without the printout: (ok, workers, summary lines)."""
    import contextlib
    import io
    sv = survey(*nest)
    if not sv["spawners"] and not sv["worms"]:
        return False, 0, ["nothing there any more"]
    mode, why = choose(sv)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        plan, kits, info, problem = creep_plan(nest, origin, creep_workers(sv), grow=True)
        workers = plan["workers"]
        ok = describe(plan, kits, info, problem)
    keep = [ln for ln in buf.getvalue().splitlines()
            if ln.startswith(("PROBLEM", "ok:", "variants", "kill box", "  throw:", "  NOTE", "cost:"))]
    return ok, workers, [f"mode {mode}: {why}"] + keep


def watch(strike=False, as_json=False, origin=HOME):
    """`bin/assault watch`: the early nests, new ones marked, a dry plan for the nearest
    WATCH_PLANS. --strike: the nearest one whose plan is ok is taken (`bin/assault run` in this
    process, so the director's pgrep sees it). State: runtime/assault-watch.json."""
    try:
        st = json.loads(WATCH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    seen = st.get("seen") or {}
    nests = watch_nests()
    rows = watch_diff(nests, seen)
    now = time.time()
    ensure_module(reload=False)
    for r in rows[:WATCH_PLANS]:
        try:
            r["ok"], r["workers"], r["plan"] = quiet_plan((round(r["x"], 1), round(r["y"], 1)), origin)
        except (SystemExit, Exception) as e:   # a plan that cannot be made is a line, not a crash
            r["ok"], r["workers"], r["plan"] = False, 0, [f"no plan: {e}"]
    st["seen"] = {nest_chunk(n): {"x": n["x"], "y": n["y"], "spawners": n.get("spawners") or 0,
                                  "first": (seen.get(nest_chunk(n)) or {}).get("first") or now} for n in nests}
    st["looked"] = now
    st["early"] = [{k: r.get(k) for k in ("x", "y", "spawners", "worms", "cloud_gap", "distance", "new", "ok")} for r in rows]
    from .paths import write_atomic
    write_atomic(WATCH, json.dumps(st, ensure_ascii=False) + "\n")
    ready = next((r for r in rows if r.get("ok")), None)
    if as_json:
        print(json.dumps({"early": st["early"], "ready": [round(ready["x"], 1), round(ready["y"], 1)] if ready else None,
                          "workers": ready["workers"] if ready else None}))
    else:
        print(f"early nests (1-{WATCH_SPAWNERS} spawners within {WATCH_CHUNKS} chunks of the cloud or {WATCH_NEAR} tiles "
              f"of ours): {len(rows)} of {len(nests)} nests" + ("" if seen else " (first look: every nest counts as new)"))
        for r in rows:
            age = f", first seen {time.strftime('%H:%M', time.localtime(r['first']))}" if r.get("first") else ""
            print(f"  {'NEW ' if r['new'] else '    '}({r['x']:.0f},{r['y']:.0f}) {r.get('spawners')} spawners, "
                  f"{r.get('worms')} worms, cloud {r.get('cloud_gap')} ch, {r.get('distance') or 0:.0f} tiles from ours{age}")
            for line in r.get("plan") or []:
                print("      " + line)
            if "ok" in r:
                print(f"      -> {'ok' if r['ok'] else 'not ready'}: bin/assault plan {r['x']:.0f},{r['y']:.0f}"
                      + (f"   bin/assault run {r['x']:.0f},{r['y']:.0f} --mode creep --workers {r['workers']}" if r["ok"] else ""))
    if strike:
        if not ready:
            print("strike: no early nest has a plan that is ok")
            return 1
        print(f"strike: ({ready['x']:.0f},{ready['y']:.0f}) with {ready['workers']} workers")
        os.execv(str(ROOT / "bin" / "assault"), [str(ROOT / "bin" / "assault"), "run",
                                                 f"{ready['x']:.1f},{ready['y']:.1f}", "--mode", "creep",
                                                 "--workers", str(ready["workers"])])
    return 0


# --- the run -------------------------------------------------------------------------------

class Run:
    """One turret assault: strikes until the nest is dead (docs/assault.md, "strikes").
    Withdraws only when no strike that can still kill its targets can be set with what is left
    (turrets, magazines, workers that are not healing), on abort, or when the worms survive
    STALLS strikes in a row; once the worms are dead, never while a spawner stands."""

    def __init__(self, plan, names):
        self.plan, self.names = plan, names
        self.sv = plan["survey"]
        self.cf = plan["facts"]
        self.tr = self.sv["turret"]["range"]
        self.ammo = plan.get("ammo", "firearm-magazine")
        self.active = list(names)    # alive
        self.resting = set()         # stepped back hurt: healing behind the turrets
        self.last = None
        self.seen_retreats = {}
        self.seen_errors = {}
        self.lost = 0                # turrets lost (each replaced from the reserve when one is carried)
        self.down = set()            # sites whose turret is down and not yet replaced
        self.afield = False
        self.box = plan.get("box") or []          # the kill box's parts (worker index, stand, sites)
        self.box_load = plan.get("box_load") or LOAD
        self.throws = plan.get("throws") or []
        self.box_set = []                         # the box's spots that were set
        global GROUND
        try:   # every walk of the run goes through quiet ground over the known map ("reach")
            GROUND = Ground(plan["centre"])
        except Exception as why:
            GROUND = None
            log(f"  the known map (world.db) could not be read ({why}): walks go straight, round the worms only")

    def walk(self, name, goal, st, radius=0.3):
        """The orders that walk `name` from where it is to `goal` through quiet ground (the live
        worms, spawners and roaming units); None when the known map has no such way."""
        w = st["workers"][name]
        here = (w["x"], w["y"])
        cf = self.live_cf(st)
        if GROUND is None:
            return walk_cmds(detour(here, goal, st["worms"], self.plan["centre"]), radius)
        got = GROUND.path(here, goal, st["spawners"], named(st["worms"], self.cf), cf)
        if got is None:
            return None
        return walk_cmds(got[0], radius)

    def live_cf(self, st):
        """The facts with the roaming units where they stand now (state units_at)."""
        if st.get("units_at"):
            self.cf["roam"] = roam_of(st["units_at"], st["spawners"])
        return self.cf

    # the kill box, throws and lures -------------------------------------------------------

    def set_box(self):
        """Every box worker walks to its box stand (out of every worm's range) and sets its box
        turrets, loaded. They stand until the end (collect picks them up)."""
        st = self.poll()
        centre = self.plan["centre"]
        names = []
        for p in self.box:
            name = self.names[p["worker"]]
            if name not in self.ready():
                continue
            way = self.walk(name, p["stand"], st)
            if way is None:
                raise Withdraw(f"{name}: no quiet way to its kill-box stand {p['stand']}")
            self.give(name, way + self.place(name, p["sites"], p["stand"], self.box_load))
            names.append(name)
            self.box_set += [tuple(t) for t in p["sites"]]
        log(f"kill box: {len(self.box_set)} turrets x {self.box_load} magazines by " + ", ".join(names))
        self.settle(names, 240, "setting the kill box")

    def box_sites(self, st):
        standing = {(t["x"], t["y"]) for t in st["turrets"] if t["stands"]}
        return [t for t in self.box_set if t in standing]

    def wait_garrison(self, expect, timeout=60):
        """After a bait: hold while the box kills what came (the nest's units down to `expect` and
        none within 12 tiles of anything of ours, twice in a row), reloading what runs low."""
        deadline, calm = time.time() + timeout, 0
        while time.time() < deadline:
            st = self.poll()
            self.check(st)
            self.resupply(st, self.box_load)
            calm = calm + 1 if (st["units"] <= expect + 2 and st["near"] > 12) else 0
            if calm >= 2:
                log(f"  the garrison is down: {st['units']} units left in the nest (expected {expect}), "
                    f"kills {sum(st['kills'].values())}")
                return st
            time.sleep(1.0)
        log(f"  the garrison is not down after {timeout} s ({self.last['units']} units): the strike goes on")
        return self.last

    def bait(self, b, back, expect):
        """The nearest ready worker walks to the bait spot (BAIT_IN inside the garrison's reach: the
        units see it and come), waits BAIT_FIRE seconds, runs back to `back` (behind the box or its
        own quiet stage), then the box kills the garrison."""
        st = self.poll()
        ready = self.ready()
        if not ready:
            return
        name = min(ready, key=lambda n_: d(b["stand"], (st["workers"][n_]["x"], st["workers"][n_]["y"])))
        back_to = back.get(name) or b.get("cover") or b["stand"]
        log(f"  bait: {name} walks to {b['stand']} ({b['target']['name']} at "
            f"({b['target']['x']:.0f},{b['target']['y']:.0f})), fires {BAIT_FIRE:.0f} s, runs back to {back_to}")
        self.give(name, [{"type": "walk", "x": b["stand"][0], "y": b["stand"][1], "radius": 0.5},
                         {"type": "wait", "ticks": int(BAIT_FIRE * 60)},
                         {"type": "walk", "x": back_to[0], "y": back_to[1], "radius": 0.5}])
        self.settle([name], 60, "the bait")
        self.wait_garrison(expect)

    def throw_all(self):
        """The planned throws, in order: the thrower walks out of every range to the spot's line,
        steps in to its spot, throws the planned count at the aim point (the module: its own
        items, the prototype's range and cooldown), runs back behind the box; the box kills the
        garrison the throw called. A worm that still stands after two rounds is left to the strikes."""
        cf = self.cf
        for t in self.throws:
            for attempt in range(2):
                st = self.poll()
                self.check(st)
                w = next((o for o in named(st["worms"], cf) if d(xy(o), xy(t["target"])) < 0.5), None)
                if not w:
                    break
                ready = self.ready()
                if not ready:
                    self.wait_heal()
                    ready = self.ready()
                name = self.names[t["worker"]] if self.names[t["worker"]] in ready else min(
                    ready, key=lambda n_: d(t["stand"], (st["workers"][n_]["x"], st["workers"][n_]["y"])))
                have = st["workers"][name]["items"].get(t["item"], 0)
                count = min(have, math.ceil(w["hp"] / max(0.1, throw_hit(cf, t["item"], w["name"]))))
                if count < 1:
                    log(f"  {name} has no {t['item']} left: {w['name']} is left to the strikes")
                    break
                u = unit(t["stand"][0] - w["x"], t["stand"][1] - w["y"])
                pre = (round(w["x"] + u[0] * (w["range"] + WORM_MARGIN + 1), 1),
                       round(w["y"] + u[1] * (w["range"] + WORM_MARGIN + 1), 1))
                here = (st["workers"][name]["x"], st["workers"][name]["y"])
                self.give(name, walk_cmds(detour(here, pre, st["worms"], self.plan["centre"]), 0.5))
                self.settle([name], 120, "walking to the throw")
                log(f"  {name} throws {count} {t['item']} at {w['name']} ({w['x']:.0f},{w['y']:.0f}) from {t['stand']}")
                self.give(name, [{"type": "walk", "x": t["stand"][0], "y": t["stand"][1], "radius": 0.3}])
                self.settle([name], 20, "stepping in")
                out = call("throw", name, {"x": t["aim"][0], "y": t["aim"][1], "item": t["item"], "count": count})
                if out != "ok":
                    log(f"  throw refused: {out}")
                    break
                deadline = time.time() + count * 0.6 + 6
                while time.time() < deadline:
                    st = self.poll()
                    job = (st["workers"].get(name) or {}).get("throws") or {}
                    if isinstance(job, dict) and job.get("left", 1) <= 0:
                        if job.get("why"):
                            log(f"  {name}: {job['why']}")
                        break
                    time.sleep(STRIKE_POLL)
                self.give(name, [{"type": "walk", "x": t["cover"][0], "y": t["cover"][1], "radius": 1.0}])
                self.wait_garrison(0)

    def lured(self, worms, spawners, at, caps, cf, evo):
        """next_strike's strike after a lure: the box stands, the defenders are what the spawners
        make in LURE_WAIT and the bait's walk; (found, bait, residual) or None."""
        st = self.last
        extra = self.box_sites(st)
        if not extra:
            return None
        resid = lure_residual(spawners, cf, evo, LURE_WAIT + 4.0)
        found = (worm_strike(worms, spawners, at, caps, self.tr, cf, self.ammo, evo, resid, extra=extra) if worms
                 else spawner_strike(spawners, at, caps, self.tr, cf, self.ammo, evo, resid, extra=extra))
        if not found or not found[1]:
            return None
        cover = box_cover([{"sites": extra}], centre_of(spawners or worms))
        b = bait_part(worms, spawners, extra, cover, cf)
        if b:
            b["cover"] = cover
        return found, b, resid, extra

    # orders and waiting ---------------------------------------------------------------

    def give(self, name, cmds):
        out = call("order", name, cmds + [HOLD])
        if out != "ok":
            raise Withdraw(f"{name}: order refused ({out})")

    def poll(self):
        st = state()
        self.last = st
        return st

    def ready(self):
        return [n for n in self.active if n not in self.resting]

    def check(self, st, names=None):
        """Bookkeeping on every poll. Raises Withdraw only on abort or when nobody is left: a hurt
        worker steps back and heals (the module walks it to its cover point), a dead one is counted."""
        if st.get("abort"):
            raise Withdraw("abort requested")
        for name in list(self.active):
            w = st["workers"].get(name)
            if not w:
                self.active.remove(name)
                self.resting.discard(name)
                log(f"  {name} is down; the others carry on (its kit is looted at the end)")
                continue
            if w.get("error") and self.seen_errors.get(name) != w["error"]:
                self.seen_errors[name] = w["error"]
                log(f"  {name}: {w['error']}")
        for name, r in st["retreats"].items():
            if self.seen_retreats.get(name) != r["tick"]:
                self.seen_retreats[name] = r["tick"]
                if name in self.active and name not in self.resting:
                    self.resting.add(name)
                    log(f"  {name} steps back behind the turrets ({r['why']}, {st['workers'][name]['hp']:.0f} hp); "
                        f"the others carry on")
        for name in list(self.resting):
            w = st["workers"].get(name)
            if w and w["hp"] >= HEALED * self.cf["worker_hp"] and (w["ammo"] or not w["gun"]) and w.get("hold"):
                self.resting.discard(name)
                log(f"  {name} is back ({w['hp']:.0f} hp)")
        if not self.active:
            raise Withdraw("no worker is left")

    def settle(self, names, timeout, what, checked=True):
        """Wait until the workers are through their orders (holding). A worker that steps back
        hurt or falls is not waited for. Returns False on timeout."""
        deadline = time.time() + timeout
        while True:
            st = self.poll()
            if checked:
                self.check(st, names)
            ws = [st["workers"].get(n) for n in names if n in self.active and n not in self.resting]
            if all(w and w.get("hold") and not w["queued"] for w in ws):
                return True
            if time.time() > deadline:
                log(f"  {what}: not finished after {timeout} s")
                return False
            time.sleep(0.7)

    def resupply(self, st, load=LOAD):
        """Every ready worker tops up the turrets within its reach that run low (from its magazines)."""
        for name in self.ready():
            w = st["workers"].get(name)
            if not (w and w.get("hold") and not w["queued"]):
                continue
            have = w["items"].get(self.ammo, 0)   # the main inventory; the gun's slot keeps its own
            cmds = []
            for t in sorted(st["turrets"], key=lambda t: t.get("ammo", 99)):
                if t["stands"] and t.get("ammo", 99) < max(4, load // 3) and have >= 5 and d((w["x"], w["y"]), xy(t)) <= 10:
                    give = min(load, have)
                    cmds.append({"type": "put", "x": t["x"], "y": t["y"], "item": self.ammo, "count": give})
                    have -= give
            if cmds:
                log(f"  {name} reloads {len(cmds)} turrets")
                self.give(name, cmds)

    def fight(self, done, timeout, what, must=True):
        """Hold while the field calms down (the mop-up after the last strike)."""
        deadline = time.time() + timeout
        calm = 0
        while True:
            st = self.poll()
            self.check(st)
            self.resupply(st)
            calm = calm + 1 if (st["units"] < 4 or st["near"] > 20) else 0
            if done(st) and calm >= 3:
                return st
            if time.time() > deadline:
                if must and not done(st):
                    raise Withdraw(f"{what}: not done after {timeout} s")
                return st
            time.sleep(1.0)

    def place(self, name, sites, stand, load=LOAD):
        call("claim", [{"x": t[0], "y": t[1], "sx": stand[0], "sy": stand[1], "owner": name} for t in sites])
        cmds = []
        for t in sites:
            cmds.append({"type": "place", "item": "gun-turret", "x": t[0], "y": t[1]})
            cmds.append({"type": "put", "x": t[0], "y": t[1], "item": self.ammo, "count": load})
        return cmds

    def here(self, name):
        w = self.poll()["workers"][name]
        return (w["x"], w["y"])

    def prepare(self, kits):
        for k, (name, kit) in enumerate(zip(self.names, kits)):
            cmds = kit_orders(kit) + [HOLD]
            out = rcon.lua(
                f'local ok = remote.call("claude", "call", "crew", "spawn", "{name}", {SPAWN[0] + k}, {SPAWN[1]}) '
                f'rcon.print(ok .. " " .. remote.call("claude", "call", "assault", "order", "{name}", '
                f'{crew._lua_value(cmds)}))').strip()
            if out != "ok ok":
                raise Withdraw(f"could not start {name}: {out}")
        log("shopping and crafting: " + ", ".join(self.names))
        if not self.settle(self.names, 600, "crafting"):
            raise Withdraw("the kits were not ready after 600 s")
        for name in self.names:
            call("equip", name)
        st = self.poll()
        turrets = self.plan["turrets"]
        need = max(turrets * LOAD, self.plan["mags"] - OWN - 5)
        # Every turret is loaded from the main inventory: a worker without them sets empty
        # turrets (2026-12-20, E nest: 3 of 4 workers had none, 12 turrets stood dry and the
        # run fell back within 9 s). A take that came up short at the chest (the haulers emptied
        # it after the plan read it: 362 of 442, 2026-12-20) is topped up from the chests that
        # hold the ammunition now, up to TOPUP_ROUNDS times, before anyone withdraws.
        for _ in range(TOPUP_ROUNDS):
            short = {n: need - st["workers"][n]["items"].get(self.ammo, 0) for n in self.names
                     if st["workers"][n]["items"].get(self.ammo, 0) < need}
            if not short:
                break
            self.top_up(short)
            st = self.poll()
        for name in self.names:
            w = st["workers"][name]
            if not w["gun"] or not w["ammo"] or w["items"].get("gun-turret", 0) < turrets:
                raise Withdraw(f"{name} is not equipped: {w}")
            left = [k for k in (self.plan.get("suit") or {}) if w["items"].get(k)]
            if self.plan.get("shield") and (not w.get("max_shield") or left):
                raise Withdraw(f"{name}'s armour grid did not take its equipment (max shield "
                               f"{w.get('max_shield')}, still carried: {left})")
            if w["items"].get(self.ammo, 0) < need:
                raise Withdraw(f"{name} carries {w['items'].get(self.ammo, 0)} {self.ammo}, the plan needs {need} "
                               f"(its {turrets} turrets x {LOAD} at least; the chests held fewer than they said)")
        log("equipped: " + "; ".join(f"{n} {st['workers'][n]['items']}" for n in self.names))

    def top_up(self, short):
        """short: {worker: magazines missing}. Reads the chests again and sends each worker to
        the ones holding self.ammo now, the fullest first, taking what is there."""
        stock = depot_stock()["stock"]
        have = sorted(((s.get(self.ammo, 0) if isinstance(s, dict) else 0), i) for i, s in enumerate(stock))
        have = [[n, i] for n, i in reversed(have) if n > 0]
        log("topping up " + ", ".join(f"{n} +{m}" for n, m in short.items())
            + f": {sum(n for n, _ in have)} {self.ammo} in {len(have)} chests")
        for name, missing in short.items():
            cmds = []
            for row in have:
                if missing <= 0:
                    break
                n, i = row
                take = min(n, missing)
                if take <= 0:
                    continue
                src = SOURCES[i]
                cmds += [{"type": "walk", "x": src["stand"][0], "y": src["stand"][1], "radius": 1},
                         {"type": "take", "x": src["chest"][0], "y": src["chest"][1], "item": self.ammo,
                          "count": take}]
                row[0] -= take
                missing -= take
            if cmds:
                self.give(name, cmds)
        self.settle(list(short), 300, "topping up")

    def march(self):
        """To the rally point: the router brings the squad to the edge of the nest's ground
        (plan entry), then the planned quiet waypoints lead in (never a straight line through a
        cliff or past the garrison: 2026-12-20)."""
        rx, ry = self.plan["rally"]
        lead = []
        if self.plan.get("entry"):
            e = self.plan["entry"]
            lead = [{"type": "walk", "x": e[0], "y": e[1], "radius": 2}] + walk_cmds(self.plan.get("entry_path") or [], 2)[:-1]
        for k, name in enumerate(self.names):
            self.give(name, lead + [{"type": "walk", "x": rx + (k % 2) * 2, "y": ry + (k // 2) * 2, "radius": 1.5}])
        self.afield = True
        log(f"walking to the rally point {self.plan['rally']}")
        self.settle(self.names, 300, "march")

    # strikes ----------------------------------------------------------------------------

    def next_strike(self, st):
        """The next strike from the live state with what the ready workers carry now: (strike, why
        not). The planner's own rules (worm_strike, spawner_strike); a worker gets fewer turrets
        when its magazines cannot load them all. None when no strike holds (LOST_SAFETY)."""
        cf, evo = self.live_cf(st), st["evolution"]
        worms = named(st["worms"], cf)
        spawners = [dict(s, name=spawner_name(s, self.sv["spawners"])) for s in st["spawners"]]
        ready = self.ready()
        if not ready:
            return None, "every worker is healing"
        at = [(st["workers"][n]["x"], st["workers"][n]["y"]) for n in ready]
        items = {n: st["workers"][n]["items"] for n in ready}
        caps = [min(NEST_GROUP, items[n].get("gun-turret", 0)) for n in ready]
        defenders = refill(spawners, cf, evo)
        found = (worm_strike(worms, spawners, at, caps, self.tr, cf, self.ammo, evo, defenders) if worms
                 else spawner_strike(spawners, at, caps, self.tr, cf, self.ammo, evo, defenders))
        what = "worms" if worms else "spawners"
        lure, extra = None, []
        if self.box_set and (not found or not found[1] or not found[1]["ok"]):
            got = self.lured(worms, spawners, at, caps, cf, evo)
            if got and got[1] and (not found or not found[1] or got[0][1]["score"] > found[1]["score"]):
                found, lure, defenders, extra = got[0], got[1], got[2], got[3]
        if not found or not found[1]:
            return None, f"no strike on the {len(worms or spawners)} {what} left can be set with {sum(caps)} turrets"
        parts, n = found
        load = strike_load(n)
        cut = False
        for p in parts:
            have = items[ready[p["worker"]]].get(self.ammo, 0)
            if have < len(p["sites"]) * load:
                p["sites"] = p["sites"][:have // load]
                cut = True
        parts = [p for p in parts if len(p["sites"]) >= 2]
        if cut and parts:
            n = judge(parts, worms, spawners, "worm" if worms else "spawner", defenders, cf, self.ammo, evo, self.tr,
                      extra=extra)
        if not parts or not n or not n["holds"]:
            return None, (f"the best strike on the {what} with what is left does not hold "
                          f"(turret margin {n['margin']:.1f}, done {n['done']})" if parts and n else
                          f"the magazines left cannot load a strike on the {what} ({load} a turret)")
        for p in parts:
            p["name"] = ready[p["worker"]]
        return {"kind": "worm" if worms else "spawner", "parts": parts, "numbers": n, "load": load,
                "lure": lure, "residual": len(defenders) if lure else None}, None

    def strike(self, s):
        """Walk to the spots, set every turret of the strike at once (a salvo steps in and out),
        hold while they kill their targets (replacing losses), then pick every turret up at once.
        Returns how many of its targets died."""
        parts, n, load = s["parts"], s["numbers"], s["load"]
        names = [p["name"] for p in parts]
        st = self.poll()
        centre = self.plan["centre"]
        # 1. every worker walks through quiet ground to its stage and waits there unseen ("reach")
        for p in parts:
            p["stage"] = p.get("stage") or p["pre"] or p["stand"]
            try:
                call("cover", p["name"], [p["stage"][0], p["stage"][1]])   # a hurt worker steps back here
            except Exception:
                pass
            way = self.walk(p["name"], p["stage"], st, 0.5)
            if way is None:
                log(f"  {p['name']}: no quiet way to its stage {p['stage']}: strike planned again")
                return 0
            self.give(p["name"], way)
        self.settle(names, 300, "walking to the stages")
        if s.get("lure"):
            # the bait runs back behind the box (the plan's chase), then to its stage again
            self.bait(s["lure"], {}, s.get("residual") or 0)
            st = self.poll()
            back = [p for p in parts if p["name"] in self.ready() and st["workers"].get(p["name"])
                    and d((st["workers"][p["name"]]["x"], st["workers"][p["name"]]["y"]), p["stage"]) > 2]
            for p in back:
                way = self.walk(p["name"], p["stage"], st, 0.5)
                if way is None:
                    log(f"  {p['name']}: no quiet way back to its stage {p['stage']}: strike planned again")
                    return 0
                self.give(p["name"], way)
            if back:
                self.settle([p["name"] for p in back], 120, "back to the stages")
        st = self.poll()
        parts = [p for p in parts if p["name"] in self.ready()]
        for p in parts:
            w = st["workers"][p["name"]]
            if d((w["x"], w["y"]), p["stage"]) > 3:
                log(f"  {p['name']} is not at its stage ({w['x']},{w['y']}): strike planned again")
                return 0
            if w["hp"] < 0.9 * self.cf["worker_hp"]:
                log(f"  {p['name']} was hit on its way ({w['hp']:.0f} hp): strike planned again")
                return 0
        free = placeable([t for p in parts for t in p["sites"]])
        if not parts or not all(free):
            log(f"  {free.count(False)} turret spots taken since the plan: strike planned again")
            return 0
        for p in parts:
            p["cover"] = p["stage"]
        # 2. all step in together and set their turrets at once (the garrison reacts now)
        orders = []
        for p in parts:
            if p["kind"] == "salvo":
                cmds = ([{"type": "walk", "x": p["pre"][0], "y": p["pre"][1], "radius": 0.5}] if p["stage"] != p["pre"] else []) \
                    + ([{"type": "walk", "x": p["stand"][0], "y": p["stand"][1], "radius": 0.15}]
                       + self.place(p["name"], p["sites"], p["pre"], load)
                       + [{"type": "walk", "x": p["pre"][0], "y": p["pre"][1], "radius": 0.5}])
            else:
                cmds = ([{"type": "walk", "x": p["stand"][0], "y": p["stand"][1], "radius": 0.2}] if p["stage"] != p["stand"] else []) \
                    + self.place(p["name"], p["sites"], p["stand"], load)
            orders.append((p["name"], cmds))
        for name, cmds in orders:
            self.give(name, cmds)
        kill = n["kill"] if n["kill"] is not None else STRIKE_LIMIT
        log(f"  set {sum(len(p['sites']) for p in parts)} turrets x {load} magazines: " + "; ".join(
            f"{p['name']} " + " ".join(f"({t[0]:.0f},{t[1]:.0f})" for t in p["sites"]) for p in parts)
            + f"; expected: {len(n['targets'])} targets dead in {kill:.1f} s, worst turret <= {n['worst']:.0f} of "
              f"{self.cf['turret_hp']}")
        self.settle(names, 30 + n.get("step_in", 0), "setting the turrets")
        sites = {(t[0], t[1]): p for p in parts for t in p["sites"]}
        dead = self.hold(n["targets"], sites, load, 3 * n["seconds"] + 25)
        self.lift_all(parts)
        return dead

    def hold(self, targets, sites, load, timeout):
        """While the strike's turrets fire: replace a lost turret on the spot from the reserve,
        reload, log. Returns the number of targets dead when all are, or at the timeout."""
        deadline = time.time() + timeout
        shown = None
        while True:
            st = self.poll()
            self.check(st)
            self.replace(st, sites, load)
            self.resupply(st, load)
            alive = [p for p in targets if any(d(xy(e), p) < 0.5 for e in st["worms"] + st["spawners"])]
            line = (f"{len(st['spawners'])} spawners, {len(st['worms'])} worms, {st['units']} units (nearest {st['near']}); "
                    f"{len(targets) - len(alive)} of {len(targets)} targets dead; kills {sum(st['kills'].values())}, "
                    f"turrets lost {self.lost}")
            if line != shown:
                log("    " + line)
                shown = line
            if not alive:
                return len(targets)
            if time.time() > deadline:
                log(f"  the strike did not finish in {timeout:.0f} s: {len(alive)} targets left")
                return len(targets) - len(alive)
            time.sleep(STRIKE_POLL)

    def replace(self, st, sites, load):
        """A strike turret that is down is set again on its spot by a ready worker that carries a
        turret and its load (its owner first), from the spot it was set from."""
        standing = {(t["x"], t["y"]): t for t in st["turrets"]}
        for key, p in sites.items():
            row = standing.get(key)
            if row and row["stands"]:
                self.down.discard(key)
                continue
            if key not in self.down:
                self.down.add(key)
                self.lost += 1
                log(f"  turret at ({key[0]:.0f},{key[1]:.0f}) lost ({self.lost} so far)")
            if p["kind"] == "salvo" and any(d(xy(w), xy(p["target"])) < 0.5 for w in st["worms"]):
                continue   # its spot is inside the worm's range: no worker walks in to set it again
            for name in sorted(self.ready(), key=lambda n_: (n_ != p["name"], d(key, (st["workers"][n_]["x"], st["workers"][n_]["y"])))):
                w = st["workers"][name]
                if not (w.get("hold") and not w["queued"]) or w["items"].get("gun-turret", 0) < 1 \
                        or w["items"].get(self.ammo, 0) < load:
                    continue
                spot = p["stand"]
                cmds = ([] if d((w["x"], w["y"]), spot) < 1 else [{"type": "walk", "x": spot[0], "y": spot[1], "radius": 0.3}]) \
                    + self.place(name, [key], spot, load)
                log(f"  {name} sets a reserve turret at ({key[0]:.0f},{key[1]:.0f})")
                self.give(name, cmds)
                self.down.discard(key)
                w["queued"] = 1   # this pass: busy
                break

    def lift_all(self, parts):
        """Every turret of the strike picked up at once: by its worker, or by the nearest ready one
        when its worker is healing or down."""
        st = self.poll()
        standing = {(t["x"], t["y"]) for t in st["turrets"] if t["stands"]}
        jobs = {}
        ready = self.ready() or self.active
        for p in parts:
            mine = [t for t in p["sites"] if (t[0], t[1]) in standing]
            if not mine:
                continue
            who = p["name"] if p["name"] in ready else min(
                ready, key=lambda n_: d(p["stand"], (st["workers"][n_]["x"], st["workers"][n_]["y"])))
            cmds = jobs.setdefault(who, [])
            cmds.append({"type": "walk", "x": p["stand"][0], "y": p["stand"][1], "radius": 0.5})
            cmds += [{"type": "unbuild", "x": t[0], "y": t[1], "name": "gun-turret"} for t in mine]
            if p.get("stage"):   # and back to its quiet stage: the next strike leaves from there
                cmds.append({"type": "walk", "x": p["stage"][0], "y": p["stage"][1], "radius": 1.0})
        for who, cmds in jobs.items():
            self.give(who, cmds)
        if jobs:
            self.settle(list(jobs), 60, "picking up")
        st = self.poll()
        gone = [t for t in st["turrets"] if not t["stands"]]
        call("release", [{"x": t["x"], "y": t["y"]} for t in gone])
        self.down.clear()
        left = [t for t in st["turrets"] if t["stands"]]
        if left:
            log(f"  {len(left)} turrets could not be picked up now (collected at the end)")

    def mend(self):
        """Every ready worker mends its own hurt turrets within reach (repair packs)."""
        st = self.poll()
        hp = self.sv["turret"]["hp"]
        for name in self.ready():
            w = st["workers"].get(name)
            if not (w and w.get("hold") and not w["queued"] and w["items"].get("repair-pack")):
                continue
            here = (w["x"], w["y"])
            cmds = [{"type": "repair", "x": t["x"], "y": t["y"]} for t in st["turrets"]
                    if t["owner"] == name and t["stands"] and t.get("hp", hp) < 0.8 * hp and d(here, xy(t)) <= REACH_USED]
            if cmds:
                log(f"  {name} mends {len(cmds)} turrets")
                self.give(name, cmds)

    def charge(self, timeout=CHARGE_WAIT):
        """Before a strike: wait (at most timeout s) until every ready worker's shield is CHARGED of
        its maximum, then plan the strike with the least shield there is (self.cf["shield"]): a
        worker never goes in counting on a shield the sun has not charged."""
        if not self.plan.get("shield"):
            return
        deadline, st = time.time() + timeout, None
        while True:
            st = self.poll()
            self.check(st)
            ws = [st["workers"][n] for n in self.ready() if n in st["workers"]]
            low = [w for w in ws if (w.get("shield") or 0) < CHARGED * (w.get("max_shield") or 0)]
            if not low or time.time() > deadline:
                break
            time.sleep(2.0)
        least = min(((w.get("shield") or 0) for w in ws), default=0.0)
        if low:
            log(f"  shields: {len(low)} workers below {CHARGED:.0%} after {timeout} s (least {least:.0f}): "
                f"the strike is planned with {least:.0f}")
        self.cf["shield"] = float(min(least, self.plan["shield"]))

    def wait_heal(self, timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.poll()
            self.check(st)
            if self.ready():
                return
            time.sleep(1.0)
        raise Withdraw(f"every worker still healing after {timeout} s")

    def campaign(self):
        """The kill box and the throws (when planned), then strike until the nest is dead."""
        if self.box:
            self.set_box()
        if self.throws:
            self.throw_all()
        done, stalls = 0, 0
        while True:
            st = self.poll()
            self.check(st)
            if not st["worms"] and not st["spawners"]:
                return
            self.charge()
            st = self.poll()
            s, why = self.next_strike(st)
            if not s:
                if not self.ready():
                    log("  every worker is healing: waiting")
                    self.wait_heal()
                    continue
                raise Withdraw(why)
            done += 1
            if done > 40:
                raise Withdraw("40 strikes and the nest still stands")
            n = s["numbers"]
            names = ", ".join(f"{v} {k}" for k, v in sorted(n["target_names"].items()))
            log(f"strike {done} on the {s['kind']}s: {names} with {n['turrets']} turrets from "
                + ", ".join(p["name"] for p in s["parts"]))
            worms = bool(st["worms"])
            dead = self.strike(s)
            if worms:
                stalls = 0 if dead else stalls + 1
                if stalls >= STALLS:
                    raise Withdraw(f"{STALLS} strikes in a row on the worms killed nothing")


def collect(names=None, wait_calm=45):
    """Pick up every claimed turret, loot fallen workers, pick up litter. Works from the game's
    own record, so it also runs from a fresh process (abort)."""
    st = state()
    alive = [n for n in st["names"] if n in st["workers"]]
    if not alive:
        return st
    # calm first: armed workers and the turrets deal with what follows them
    deadline = time.time() + wait_calm
    while time.time() < deadline:
        st = state()
        if st["units"] == 0 or st["near"] > 18:
            break
        time.sleep(1)
    for attempt in range(3):
        st = state()
        alive = [n for n in st["names"] if n in st["workers"]]
        standing = [t for t in st["turrets"] if t["stands"]]
        call("release", [{"x": t["x"], "y": t["y"]} for t in st["turrets"] if not t["stands"]])
        if not standing or not alive:
            break
        jobs = {n: [] for n in alive}
        for t in standing:
            owner = t["owner"] if t["owner"] in alive else min(
                alive, key=lambda n: d((st["workers"][n]["x"], st["workers"][n]["y"]), xy(t)))
            # stand close to the turret when no live worm reaches there, else where it was set from
            u = unit(t["sx"] - t["x"], t["sy"] - t["y"])
            close = (round(t["x"] + u[0] * 3.5, 1), round(t["y"] + u[1] * 3.5, 1))
            spot, radius = (close, 0.5) if safe(close, st["worms"]) and all(d(close, xy(s)) > 8 for s in st["spawners"]) \
                else ((t["sx"], t["sy"]), 0.1)
            jobs[owner].append((t, spot, radius))
        for n, todo in jobs.items():
            cmds, at = [], None
            for t, spot, radius in sorted(todo, key=lambda j: j[1]):
                if spot != at:
                    at = spot
                    cmds.append({"type": "walk", "x": spot[0], "y": spot[1], "radius": radius})
                cmds.append({"type": "unbuild", "x": t["x"], "y": t["y"], "name": "gun-turret"})
                cmds.append({"type": "pickup", "x": t["x"], "y": t["y"], "radius": 4})
            if cmds:
                call("order", n, cmds + [HOLD])
        log(f"collecting {len(standing)} turrets (attempt {attempt + 1})")
        _wait_hold(alive, 150)
    st = state()
    alive = [n for n in st["names"] if n in st["workers"]]
    if alive and st["corpses"]:
        for c in st["corpses"]:
            if safe(xy(c), st["worms"]):
                call("order", alive[0], [{"type": "walk", "x": c["x"], "y": c["y"], "radius": 3}, {"type": "loot"}, HOLD])
                _wait_hold(alive[:1], 90)
    return state()


def _wait_hold(names, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = state()
        ws = [st["workers"].get(n) for n in names if n in st["workers"]]
        if all(w.get("hold") and not w["queued"] for w in ws):
            return st
        time.sleep(0.8)
    return state()


def retreat():
    st = state()
    alive = [n for n in st["names"] if n in st["workers"]]
    rx, ry = st["rally"]["x"], st["rally"]["y"]
    for k, n in enumerate(alive):
        call("order", n, [{"type": "walk", "x": rx + (k % 2) * 2, "y": ry + (k // 2) * 2, "radius": 2}, HOLD])
    log(f"retreat to the rally point ({rx},{ry}): " + ", ".join(alive))
    _wait_hold(alive, 90)


def go_home():
    """Walk back, unload everything into the return chests, leave. Returns what was carried."""
    st = state()
    alive = [n for n in st["names"] if n in st["workers"]]
    returns = sorted((dp for dp in DEPOTS if dp.get("returns") or "item" not in dp), key=lambda dp: not dp.get("returns"))
    first = returns[0]["stand"]
    call("homebound")
    for n in alive:
        call("order", n, [{"type": "walk", "x": first[0], "y": first[1], "radius": 1}, HOLD])
    log("going home: " + ", ".join(alive))
    _wait_hold(alive, 400)
    carried = Counter()
    for n in alive:
        call("disarm", n)
    st = state()
    for n in alive:
        for item, count in st["workers"][n]["items"].items():
            carried[item] += count
    for n in alive:
        cmds, at = [], first
        for dp in returns:
            if dp["stand"] != at:
                at = dp["stand"]
                cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1})
            cmds.append({"type": "store", "x": dp["chest"][0], "y": dp["chest"][1], "skip": True})
        crew.order(n, cmds + [{"type": "leave"}], True)
    deadline = time.time() + 240
    while time.time() < deadline:
        st = state()
        if not any(n in st["workers"] for n in alive):
            break
        time.sleep(1)
    left = [n for n in alive if n in st["workers"]]
    if left:
        log("still here with items (the director will see them out): " + ", ".join(left))
    return carried


def wrap_up(reason=None, taken=None, afield=True):
    """Collect, go home, report. The end of every run and of `abort`."""
    if reason:
        log(f"WITHDRAW: {reason}")
        if afield:
            retreat()
    st = collect()
    standing = [t for t in st["turrets"] if t["stands"]]
    carried = go_home()
    st = state()
    call("finish")
    seconds = (st["tick"] - (st.get("started") or st["tick"])) / 60
    log("--- report ---")
    log(f"result: {'withdrawn (' + reason + ')' if reason else 'nest cleared' if not st['spawners'] and not st['worms'] else 'ended'}; "
        f"left in the nest area: {len(st['spawners'])} spawners, {len(st['worms'])} worms, {st['units']} units")
    log(f"kills: {dict(st['kills']) or 'none'}; lost: {dict(st['lost']) or 'nothing'}")
    log(f"brought back: {dict(carried)}")
    if taken:
        ammo = taken.get("ammo", "firearm-magazine")
        used = taken.get(ammo, 0) - carried.get(ammo, 0)
        log(f"used: {used} {ammo} of {taken.get(ammo, 0)}; "
            f"turrets {carried.get('gun-turret', 0)} of {taken.get('gun-turret', 0)} back")
    log(f"evolution {st.get('evolution0') or 0:.4f} -> {st['evolution']:.4f} (+{st['evolution'] - (st.get('evolution0') or 0):.4f}); "
        f"game time {seconds:.0f} s")
    if standing:
        log("TURRETS LEFT STANDING: " + " ".join(f"({t['x']},{t['y']})" for t in standing))
    if st["litter"]:
        log(f"items on the ground in the area: {st['litter']}")
    if st["corpses"]:
        log(f"fallen workers' kit still there: {st['corpses']}")
    return not reason and not standing


# --- the wave ------------------------------------------------------------------------------

def wave_estimate(sv, n):
    """What a wave of n submachine guns should cost, from the numbers read from the game:
    seconds every worm can fire, the damage that does, the workers that could cost."""
    worms = sv["worms"]
    hard = [w["name"] for w in worms if not w["name"].startswith("small-")]
    approach = 1.5  # from the worm's range to gun range at running speed, shooting
    kill = sum(w["hp"] for w in worms) / (n * GUN_DPS)
    # every living worm fires all the time; they die one after the other
    damage = WORM_DPS * 0.8 * (len(worms) * approach + sum((len(worms) - i) * w["hp"] / (n * GUN_DPS) for i, w in enumerate(worms)))
    spawner_time = sum(s["hp"] / ((BULLET - 2) * 0.85) / 10 for s in sv["spawners"]) / n
    return {"hard": hard, "worm_seconds": approach + kill, "damage": damage, "deaths": damage / sv["character"]["hp"],
            "seconds": approach + kill + spawner_time + 4 * len(sv["spawners"])}


def salvo_check(sv, workers=2):
    """The nominal salvo numbers (piercing, the default squad) of every worm that out-ranges
    turret range + reach: [(worm, numbers)]. No game call but the prototype facts."""
    tr = sv["turret"]["range"]
    hard = [w for w in sv["worms"] if strike_depth(w, tr) > 0]
    if not hard:
        return []
    cf = creep_facts()
    inside = lambda w: w["range"] - (tr - RANGE_USED + REACH_USED - 0.5)
    out = []
    for w in hard:
        n = salvo_numbers(w, inside(w), group_size(workers), cf, AMMOS[0])
        if not salvo_ok(n) and workers >= 2:
            n = salvo_numbers(w, inside(w), 2 * group_size(workers), cf, AMMOS[0])
        out.append((w, n))
    return out


def choose(sv, workers_wave=8):
    """Turret creep or wave for this nest. Returns (mode, reason)."""
    est = wave_estimate(sv, workers_wave)
    tr = sv["turret"]["range"]
    salvos = salvo_check(sv)
    creep_ok = all(salvo_ok(n) for _, n in salvos)
    if est["hard"] or sv["evolution"] >= 0.2:
        why = "worms or biters with armour: a submachine gun does almost nothing to them"
        if not salvos:
            return "creep", why
        worst = min((n["worker_margin"], n["turret_margin"]) for _, n in salvos)
        how = (f"; {len(salvos)} worms out-range turret + reach: a salvo of turrets from just inside "
               f"(alone, margins worker {worst[0]:.1f}, turret {worst[1]:.1f}; `plan` counts the worms around it)")
        return ("creep", why + how) if creep_ok else ("none", why + how + f", under {SAFETY} / {TURRET_SAFETY}")
    if est["deaths"] < 0.5:
        return "wave", f"worm fire on the squad ~{est['damage']:.0f} damage in all (a worker has {sv['character']['hp']})"
    if creep_ok:
        return "creep", f"worm fire on a wave ~{est['damage']:.0f} damage (~{est['deaths']:.1f} workers): turrets take it instead"
    return "wave", "turret creep is not possible here"


def wave_magazines(sv, workers):
    return min(WAVE_MAGAZINES, max(15, math.ceil(ammo_estimate(sv)[0] * 2 / workers)))


def wave_kits(workers, magazines=WAVE_MAGAZINES):
    info = depot_stock()
    stock = Stock(info)
    kits = []
    for _ in range(workers):
        kit = Kit(stock)
        for ent in ({"item": "submachine-gun", "put": {"firearm-magazine": magazines}}, {"item": "light-armor"}):
            problem = kit.add(ent)
            if problem:
                return kits, info, problem
        kits.append(kit)
    return kits, info, None


def describe_wave(sv, c, rally, workers, kits, info, problem):
    est = wave_estimate(sv, workers)
    units = sum(sv["units"].values())
    print(f"WAVE on nest centre ({c[0]:.1f},{c[1]:.1f}): {len(sv['spawners'])} spawners, {len(sv['worms'])} worms, {units} units")
    for w in sv["worms"]:
        print(f"  {w['name']:20} ({w['x']:6.1f},{w['y']:6.1f}) hp {w['hp']} range {w['range']} (gun range {GUN_RANGE}: "
              f"the squad is under its fire for the last {w['range'] - GUN_RANGE + 3:.0f} tiles)")
    print(f"squad: {workers} workers, submachine gun ({GUN_DPS} damage/s each, {workers * GUN_DPS} together), light armour, "
          f"{wave_magazines(sv, workers)} magazines each; rally {rally}")
    print("order: worms first (the only thing that out-ranges a gun; each dies in "
          f"{max((w['hp'] for w in sv['worms']), default=0) / (workers * GUN_DPS):.1f} s of focus fire), then spawners nearest first; "
          "biters at arm's length are shot before either")
    print(f"expected: worms can fire for ~{est['worm_seconds']:.1f} s = ~{est['damage']:.0f} damage on the squad "
          f"(~{est['deaths']:.1f} workers if it all lands on one); fight ~{est['seconds']:.0f} s")
    mags, parts = ammo_estimate(sv)
    takes, crafts, seconds = Counter(), Counter(), 0.0
    for kit in kits:
        for (_, item), count in kit.takes.items():
            takes[item] += count
        for recipe, runs in kit.crafts.items():
            crafts[recipe] += runs
            seconds += runs * info["recipes"][recipe].get("energy", 1)
    print(f"ammunition: expect ~{mags} magazines ({mags * 4} iron); carried {workers * wave_magazines(sv, workers)}")
    print("from the depot: " + (", ".join(f"{n} {item}" for item, n in takes.items()) or "nothing"))
    print("hand-crafted: " + (", ".join(f"{n} {item}" for item, n in crafts.items()) or "nothing")
          + f" (~{seconds / max(1, len(kits)):.0f} s per worker)")
    print(f"cost: evolution +{evolution_cost(sv):.4f}; a dead worker costs nothing but its kit, which is looted back")
    bad = []
    if problem:
        bad.append("depot: " + problem)
    if workers * WAVE_MAGAZINES > MAX_MAGAZINES:
        bad.append(f"over the depot allowance of {MAX_MAGAZINES} magazines")
    if est["hard"]:
        bad.append(f"armoured worms {est['hard']}: not for submachine guns")
    for b in bad:
        print("PROBLEM: " + b)
    if not bad:
        print("ok: ready to run")
    return not bad


class Wave:
    def __init__(self, sv, c, u, rally, names):
        self.sv, self.c, self.u, self.rally, self.names = sv, c, u, rally, names
        self.active = list(names)   # alive
        self.resting = set()        # pulled back hurt, healing at the rally point
        self.seen = {}
        self.deaths = 0
        self.limit = max(2, len(names) // 4)
        self.afield = False
        self.slots = {}

    def give(self, name, cmds):
        call("order", name, cmds + [HOLD])

    def poll(self):
        st = state()
        if st.get("abort"):
            raise Withdraw("abort requested")
        gone = [n for n in self.active if n not in st["workers"]]
        for n in gone:
            self.active.remove(n)
            self.resting.discard(n)
            self.deaths += 1
            log(f"  {n} is down ({self.deaths} lost)")
        if self.deaths > self.limit or not self.active:
            raise Withdraw(f"{self.deaths} workers lost (limit {self.limit})")
        for n, r in st["retreats"].items():
            if self.seen.get(n) != r["tick"] and n in self.active:
                self.seen[n] = r["tick"]
                self.resting.add(n)
                log(f"  {n} falls back to the rally point ({r['why']}, hp {st['workers'][n]['hp']})")
        for n in self.active:
            w = st["workers"][n]
            if w.get("error"):   # a blocked walk: send it again
                slot = self.slots.get(n)
                if slot and n not in self.resting:
                    self.give(n, [{"type": "walk", "x": slot[0], "y": slot[1], "radius": 1.5}])
        return st

    def settle(self, timeout, what):
        deadline = time.time() + timeout
        while True:
            st = self.poll()
            ws = [st["workers"][n] for n in self.active if n not in self.resting]
            if all(w.get("hold") and not w["queued"] for w in ws):
                return st
            if time.time() > deadline:
                raise Withdraw(f"{what}: not finished after {timeout} s")
            time.sleep(0.7)

    def prepare(self, kits):
        for k, (name, kit) in enumerate(zip(self.names, kits)):
            cmds = kit_orders(kit) + [HOLD]
            out = rcon.lua(
                f'local ok = remote.call("claude", "call", "crew", "spawn", "{name}", {SPAWN[0] + k % 5}, {SPAWN[1] + k // 5}) '
                f'rcon.print(ok .. " " .. remote.call("claude", "call", "assault", "order", "{name}", '
                f'{crew._lua_value(cmds)}))').strip()
            if out != "ok ok":
                raise Withdraw(f"could not start {name}: {out}")
        log(f"shopping and crafting: {len(self.names)} workers")
        self.settle(600, "crafting")
        for name in self.names:
            call("equip", name)
        st = self.poll()
        for name in self.names:
            w = st["workers"][name]
            if not w["gun"] or not w["ammo"]:
                raise Withdraw(f"{name} is not armed: {w}")
        log("armed: " + ", ".join(f"{n} {st['workers'][n]['mags']}" for n in self.names))

    def line(self, centre, bearing, radius, names, gap=2.2):
        """Slots on an arc of `radius` around `centre`, centred on `bearing` (radians)."""
        out = {}
        for i, n in enumerate(names):
            a = bearing + (i - (len(names) - 1) / 2) * gap / radius
            out[n] = (round(centre[0] + radius * math.cos(a), 1), round(centre[1] + radius * math.sin(a), 1))
        return out

    def march(self):
        self.afield = True
        self.slots = self.line(self.c, math.atan2(self.u[1], self.u[0]), RALLY, self.active)
        for n, p in self.slots.items():
            self.give(n, [{"type": "walk", "x": p[0], "y": p[1], "radius": 1.5}])
        log(f"walking to the rally line at {self.rally}")
        self.settle(400, "march")
        # the start line: just outside every worm's range, one line facing the nest
        worms = self.sv["worms"]
        radius = max([d(self.c, xy(w)) + w["range"] + 1.5 for w in worms] + [GUN_RANGE + 12.0])
        self.slots = self.line(self.c, math.atan2(self.u[1], self.u[0]), radius, self.active)
        for n, p in self.slots.items():
            self.give(n, [{"type": "walk", "x": p[0], "y": p[1], "radius": 1}])
        self.settle(120, "forming the line")
        log(f"line formed {radius:.0f} tiles from the nest centre")

    def squad_centre(self, st):
        ws = [st["workers"][n] for n in self.active if n not in self.resting] or [st["workers"][n] for n in self.active]
        return (sum(w["x"] for w in ws) / len(ws), sum(w["y"] for w in ws) / len(ws))

    def attack(self):
        rounds = 0
        while True:
            st = self.poll()
            targets = st["worms"] or st["spawners"]
            if not targets:
                return
            rounds += 1
            if rounds > 30:
                raise Withdraw("targets remain after 30 rounds")
            kind = "worm" if st["worms"] else "spawner"
            at = self.squad_centre(st)
            target = min(targets, key=lambda t: d(xy(t), at))
            key = xy(target)
            call("focus", key[0], key[1])
            fighters = [n for n in self.active if n not in self.resting]
            radius = 14.0 if kind == "worm" else 12.0
            self.slots.update(self.line(key, math.atan2(at[1] - key[1], at[0] - key[0]), radius, fighters))
            for n in fighters:
                p = self.slots[n]
                self.give(n, [{"type": "walk", "x": p[0], "y": p[1], "radius": 1}])
            log(f"target: {kind} at ({key[0]:.0f},{key[1]:.0f}) hp {target['hp']}, {len(fighters)} guns")
            deadline = time.time() + 90
            shown = None
            while True:
                st = self.poll()
                alive = [t for t in st["worms"] + st["spawners"] if d(xy(t), key) < 0.5]
                if not alive:
                    log(f"  {kind} dead")
                    break
                # the rested come back in; the dry go home for magazines
                for n in list(self.resting):
                    w = st["workers"][n]
                    if w.get("hold") and not w["queued"] and w["hp"] >= 0.9 * self.sv["character"]["hp"] and w["mags"] >= 8:
                        self.resting.discard(n)
                        p = self.line(key, math.atan2(at[1] - key[1], at[0] - key[0]), radius + 1.5, [n])[n]
                        self.slots[n] = p
                        self.give(n, [{"type": "walk", "x": p[0], "y": p[1], "radius": 1}])
                        log(f"  {n} is back in the line")
                for n in self.active:
                    w = st["workers"][n]
                    if n not in self.resting and w["mags"] < 8:
                        self.rearm(n)
                line = f"{kind} hp {alive[0]['hp']}, {st['units']} units, squad hp " + " ".join(
                    f"{st['workers'][n]['hp']:.0f}" for n in self.active)
                if line != shown:
                    log("  " + line)
                    shown = line
                if time.time() > deadline:
                    raise Withdraw(f"{kind} at {key} not dead after 90 s")
                time.sleep(0.7)

    def rearm(self, name):
        """Out of magazines: home, 80 plates, 20 magazines, back to the rally point."""
        depot = next(dp for dp in DEPOTS if dp.get("item") == "iron-plate")
        self.resting.add(name)
        log(f"  {name} goes home for magazines")
        self.give(name, [
            {"type": "walk", "x": depot["stand"][0], "y": depot["stand"][1], "radius": 1},
            {"type": "take", "x": depot["chest"][0], "y": depot["chest"][1], "item": "iron-plate", "count": 80},
            {"type": "craft", "recipe": "firearm-magazine", "count": 20},
            {"type": "walk", "x": self.rally[0], "y": self.rally[1], "radius": 2}])


def run_wave(nest, origin, workers):
    if not 2 <= workers <= 20:
        raise SystemExit("2 to 20 workers")
    ensure_module()
    if state().get("active"):
        raise SystemExit("an assault is already registered: bin/assault status / abort")
    busy = crew.status()
    names = [n for n in WAVE_NAMES if n not in busy][:workers]
    sv = survey(*nest)
    if not sv["spawners"] and not sv["worms"]:
        raise SystemExit(f"no spawner or worm within {SURVEY_RADIUS} tiles of {nest}")
    c = centre_of(sv["spawners"] or sv["worms"])
    u = unit(origin[0] - c[0], origin[1] - c[1])
    rally = (round(c[0] + u[0] * RALLY, 1), round(c[1] + u[1] * RALLY, 1))
    kits, info, problem = wave_kits(workers, wave_magazines(sv, workers))
    if not describe_wave(sv, c, rally, workers, kits, info, problem):
        raise SystemExit("not started")
    taken = {"firearm-magazine": workers * wave_magazines(sv, workers), "gun-turret": 0}
    PID.write_text(str(os.getpid()))
    call("begin", {"nest": {"x": round(c[0], 1), "y": round(c[1], 1), "r": WATCH_RADIUS}, "workers": names,
                   "rally": {"x": rally[0], "y": rally[1]}, "own_ammo": WAVE_MAGAZINES, "wave": True})
    w = Wave(sv, c, u, rally, names)
    reason = None
    try:
        w.prepare(kits)
        w.march()
        w.attack()
        log("all spawners and worms are dead")
        time.sleep(5)
    except Withdraw as e:
        reason = str(e)
    except KeyboardInterrupt:
        reason = "interrupted"
    except Exception as e:
        reason = f"error: {e!r}"
    try:
        call("focus")
        return wrap_up(reason, taken, w.afield)
    finally:
        PID.unlink(missing_ok=True)


def run(nest, origin, workers, grow=False):
    if not 2 <= workers <= MAX_SQUAD:
        raise SystemExit(f"2 to {MAX_SQUAD} workers")
    ensure_module()
    old = state()
    if old.get("active"):
        raise SystemExit("an assault is already registered: bin/assault status / abort")
    busy = crew.status()
    if len([n for n in NAMES if n not in busy]) < workers:
        raise SystemExit("assault workers from an earlier run are still in the game")
    plan, kits, info, problem = creep_plan(nest, origin, workers, grow=grow)
    workers = plan["workers"]
    names = [n for n in NAMES if n not in busy][:workers]
    if len(names) < workers:
        raise SystemExit(f"{workers} workers wanted, assault workers from an earlier run are still in the game")
    if not describe(plan, kits, info, problem):
        raise SystemExit("not started")
    taken = {"gun-turret": workers * plan["turrets"], plan["ammo"]: workers * plan["mags"], "ammo": plan["ammo"]}
    c = plan["centre"]
    sv, cf = plan["survey"], plan["facts"]
    seen = ([w["name"] for w in sv["worms"]] + [s_["name"] for s_ in sv["spawners"]] + list(sv["units"])
            + [u for s_ in sv["spawners"] for u in spawner_mix(cf, s_["name"], 1.0)]
            + [u for s_ in sv["spawners"] for u in spawner_mix(cf, s_["name"], sv["evolution"])])
    PID.write_text(str(os.getpid()))
    call("begin", {"nest": {"x": round(c[0], 1), "y": round(c[1], 1), "r": WATCH_RADIUS}, "workers": names,
                   "rally": {"x": plan["rally"][0], "y": plan["rally"][1]}, "own_ammo": OWN,
                   "priority": threat_rank(cf, plan["ammo"], seen)})
    r = Run(plan, names)
    reason = None
    try:
        r.prepare(kits)
        r.march()
        r.campaign()
        log("all spawners and worms are dead")
        r.fight(lambda st: True, 20, "mopping up", must=False)
    except Withdraw as e:
        reason = str(e)
    except KeyboardInterrupt:
        reason = "interrupted"
    except Exception as e:  # a bug must not leave turrets and workers in the field
        reason = f"error: {e!r}"
    try:
        return wrap_up(reason, taken, r.afield)
    finally:
        PID.unlink(missing_ok=True)


# --- the horde: a standing campaign against every charted nest -------------------------------
#
# `bin/assault run` (no NEST): waves of brave armed workers, one per region around the factory
# (N, NW, SW, S, SE, E), each sized from the nest it goes for, recruited continuously from the
# assault's own share of the depots' iron and copper, sweeping every charted nest nearest to our
# assets first, then outward, and coming back to cleared ground when a nest appears again.
# The killing is done by the workers' own submachine guns: crew.lua makes an armed worker shoot
# the nearest enemy within 16 tiles whatever it is doing. Nothing is spawned but the workers,
# nothing is damaged by script. State: runtime/assault.json (killed and started again at will).

STATE = RUNTIME / "assault.json"
GONE = ("home", "leaving", "handed")   # roles of workers that no longer belong to a wave
SAY = ROOT / "bin" / "say"
REGIONS = {"E": -30, "N": -90, "NW": -150, "SW": 150, "S": 90, "SE": 30}   # sector centres, degrees (y south)
# The user's rules (2026-12-19): no fixed distances, counts or budgets; each is a share of the
# factory (agent/extent.py), read from the game, or measured. What stays fixed is the user's own
# order, game physics, ratios and the timing of this loop.
WAVE_MIN = 100                  # the user's order: waves of 100 and more
UPS_MIN = 57.0                  # the user's server-health rule
FIRE_REACH = 16                 # crew.lua: an armed worker fires at the nearest enemy this close (physics of the tool)
OVERKILL = 3.0                  # ratio: bullets fired per bullet needed (many guns on one target)
GO_SHARE = 0.9                  # ratio: a wave attacks when this share of its size stands at the rally point
FALL_BACK = 0.35                # ratio: ... and falls back when the fighters in the nest drop under this share
LOW_SHARE = 0.25                # ratio: a fighter under this share of its kit goes to rearm
SHARE = 0.15                    # ratio (user, 2026-12-19: all military together ~30%): the assault's own share of the plate income and of the stock in the chests
LEG_SHARE = 0.05                # ratio: a walk order on a long march covers this share of the factory's span
SITE_GAP_SHARE = 0.035          # ratio: an ore patch this share of the span from every chunk of ours is an expansion site
CHEST_FLOOR = 0                 # the tokens are the share: a chest floor on top starved the assault for ever
PASS = 3.0                      # seconds between two passes (timing)
HOLDS = 6                       # 20-minute waits queued after every order (the director sends idle strangers home)
TARGETS_EVERY = 300             # seconds between two rebuilds of the target list (timing)
# Read from the game by facts() on start and every 10 minutes; these values are only used until then.
G = {"join": 32.0,              # one chunk (map geometry): spawners closer than this are one nest
     "recheck": 600.0,          # the enemy's min_expansion_cooldown: cleared ground is looked at again after it
     "stack": 100,              # magazine stack size: a kit holds at most three stacks
     "rate": 13.0,              # submachine-gun bullets a second with the shooting-speed research
     "run": 8.9,                # character running speed, tiles a second
     "smg": {"iron-plate": 30, "copper-plate": 5}, "mag_iron": 4,
     "kit_s": 15.0,
     "hp": 250}                 # character health             # hand-crafting seconds of a gun (gears included)
COLOR = (0.95, 0.55, 0.1)


def region_of(point, centre):
    a = math.degrees(math.atan2(point[1] - centre[1], point[0] - centre[0]))
    return min(REGIONS, key=lambda r: abs((a - REGIONS[r] + 180) % 360 - 180))


def cluster(points, join=None):
    """Spawner positions -> nests [{x, y, spawners}] (single linkage within `join`)."""
    join = join or G["join"]
    nests = []
    for p in points:
        near = [n for n in nests if any(d(p, q) < join for q in n["pts"])]
        merged = {"pts": [p]}
        for n in near:
            merged["pts"] += n["pts"]
            nests.remove(n)
        nests.append(merged)
    out = []
    for n in nests:
        xs, ys = [q[0] for q in n["pts"]], [q[1] for q in n["pts"]]
        out.append({"x": round(sum(xs) / len(xs), 1), "y": round(sum(ys) / len(ys), 1), "spawners": len(n["pts"])})
    return out


def guns_per_structure(sv, f):
    """(guns per spawner, guns per worm). A worm fires back: enough guns to kill the toughest one in
    the time a fighter is under its fire before it is in its own firing reach (worm range -
    FIRE_REACH at running speed, at least a second). A spawner does not: enough to kill it while the
    wave crosses the nest (two nest radii at running speed)."""
    def guns(hp_bullets, seconds):
        return max(1, math.ceil(hp_bullets / (G["rate"] * seconds)))
    reach = max([w["range"] for w in sv["worms"]] + [FIRE_REACH])
    exposure = max(1.0, (reach - FIRE_REACH) / G["run"])
    worm = max([w["hp"] / per_bullet(f["damage"], f["bonus"], f["phys"].get(w["name"])) for w in sv["worms"]] + [1])
    spawner = max([s["hp"] / per_bullet(f["damage"], f["bonus"], f["spawner_phys"]) for s in sv["spawners"]] + [1])
    return guns(spawner, 2 * G["join"] / G["run"]), guns(worm, exposure)


def wave_size(spawners, worms, units, measured=(0, 0), guns=(8, 8), floor=WAVE_MIN):
    """Workers for a nest: guns per spawner and per worm, the deaths the measured kill rate expects
    (one per worm before anything was measured), half a gun per biter standing there."""
    if isinstance(guns, (int, float)):
        guns = (guns, guns)
    structures = spawners + worms
    if measured[0] > 0:
        deaths = structures * measured[1] / measured[0]
    else:
        deaths = worms
    n = guns[0] * spawners + guns[1] * worms + math.ceil(deaths) + units // 2
    return max(floor, n)


def wave_need(sv, measured, f):
    """What a nest needs (no recruiting floor): the size a wave may attack it with."""
    return wave_size(len(sv["spawners"]), len(sv["worms"]), sum(sv["units"].values()), measured,
                     guns_per_structure(sv, f), floor=1)


def march_seconds(rally, run):
    """How long a recruit walks from the depots to the rally point: what a wave may wait there."""
    return d(HOME, rally) / run


def go_now(ready, size, need, waited, march):
    """'attack' when the wave is complete or its fighters cover the nest's need; after waiting
    longer than its march time without that: 'retarget' (a nearer nest it can beat)."""
    if ready >= GO_SHARE * size or (ready > 0 and ready >= need):
        return "attack"
    if ready > 0 and waited > march:
        return "retarget"
    return "wait"


def walk_failure(error):
    return error.startswith("walk")


def per_bullet(damage, bonus, resist):
    flat, pct = resist or (0, 0)
    return max(1.0, damage * (1 + bonus) - flat) * (1 - pct)


def magazines_for(sv, n, facts):
    """Magazines each of n workers carries for this nest (from hp, armour and damage bonus)."""
    dmg, bonus = facts["damage"], facts["bonus"]
    spawner = per_bullet(dmg, bonus, facts["spawner_phys"])
    bullets = sum(s["hp"] for s in sv["spawners"]) / spawner
    bullets += sum(w["hp"] / per_bullet(dmg, bonus, facts["phys"].get(w["name"])) for w in sv["worms"])
    units = sum(sv["units"].values()) + 10 * len(sv["spawners"])   # standing there and spawned during the fight
    bullets += units * 75 / per_bullet(dmg, bonus, facts["phys"].get("medium-biter")) * facts["medium_share"] \
        + units * 15 / per_bullet(dmg, bonus, None) * (1 - facts["medium_share"])
    need = math.ceil(bullets * OVERKILL / 10 / n)
    # at least what one gun spends on one spawner, at most three stacks
    one = math.ceil(max([s["hp"] for s in sv["spawners"]] + [0]) / spawner * OVERKILL / 10)
    return max(one, min(3 * G["stack"], need))


def kit_cost(mags):
    return {"iron-plate": G["smg"]["iron-plate"] + G["mag_iron"] * mags, "copper-plate": G["smg"]["copper-plate"]}


def low_mark(mags):
    return max(1, math.ceil(LOW_SHARE * mags))


def tokens_step(tokens, income, dt):
    """The assault's own share: SHARE of the plate income accrues, whatever the scheduler says."""
    out = dict(tokens)
    for item, per_min in income.items():
        out[item] = min(SHARE * per_min * 60, out.get(item, 0.0) + SHARE * per_min * dt / 60.0)   # at most an hour's share
    return out


def leg_length():
    try:
        from . import extent
        return max(4 * FIRE_REACH, extent.frac(LEG_SHARE))
    except Exception:
        return 6 * FIRE_REACH


def legs(start, goal, leg=None, swerve=0):
    """Walk orders cut into legs: one path request across the factory is slow and often fails.
    `swerve` bends the line sideways (k quarter legs, alternating side) after a leg had no path."""
    leg = leg or leg_length()
    dist = d(start, goal) or 1.0
    u = unit(goal[0] - start[0], goal[1] - start[1])
    off = leg / 4 * swerve * (1 if swerve % 2 else -1)
    cmds = []
    for i in range(1, math.ceil(dist / leg)):
        t = i * leg / dist
        bend = off * math.sin(math.pi * t)
        cmds.append({"type": "walk", "x": round(start[0] + (goal[0] - start[0]) * t - u[1] * bend, 1),
                     "y": round(start[1] + (goal[1] - start[1]) * t + u[0] * bend, 1), "radius": leg / 8})
    return cmds + [{"type": "walk", "x": round(goal[0], 1), "y": round(goal[1], 1), "radius": 3}]


def spread(centre, i, r=1.6):
    a, rr = i * 2.4, r * math.sqrt(i % 40)
    return round(centre[0] + rr * math.cos(a), 1), round(centre[1] + rr * math.sin(a), 1)


def rally_gap(sv):
    """Twice the longest worm range (the rally point is out of every worm's reach with room)."""
    return 2 * max([w["range"] for w in sv["worms"]] + [FIRE_REACH])


def rally_for(nest, toward, gap):
    u = unit(toward[0] - nest[0], toward[1] - nest[1])
    return round(nest[0] + u[0] * gap, 1), round(nest[1] + u[1] * gap, 1)


SAFE_CHUNKS = 2       # a rally point stands this many chunks from every spawner (the user's rule, 2026-12-19)
READY_CHUNKS = 1      # a fighter within this many chunks of the rally point counts as there
HURT = 0.8            # ratio: a fighter under this share of its health was hit
ROUTE_FAILS = 3       # workers with "no path" to one rally point before it is moved (an eighth turn around the nest)
TURNS = 3             # ... and moves before the nest is skipped until the next look


def safe_rally(nest, toward, spawners, min_gap=SAFE_CHUNKS * 32, turn=0):
    """A rally point on the way from the nest to our nearest asset (turned by `turn` quarter
    turns after failed routes) that is min_gap from every spawner known; the asset itself if
    there is none on the way."""
    # turns 1, 2, 3, ... = +45, -45, +90, -90 ... degrees: always the side facing our assets first
    a = math.atan2(toward[1] - nest[1], toward[0] - nest[0]) + math.ceil(turn / 2) * math.pi / 4 * (1 if turn % 2 else -1)
    reach = max(d(nest, toward), min_gap) + min_gap
    t = min_gap
    while t <= reach:
        p = (round(nest[0] + t * math.cos(a), 1), round(nest[1] + t * math.sin(a), 1))
        if all(d(p, sp) >= min_gap for sp in spawners):
            return p
        t += 8
    return (round(toward[0], 1), round(toward[1], 1))


def under_fire(hps, max_hp, recent_deaths):
    """A mustering wave is being hit: one of its fighters at the rally point died or is hurt."""
    return recent_deaths > 0 or any(hp < HURT * max_hp for hp in hps)


def overdue(sent, now, march):
    """A member that has not reached the rally point in its march time leaves the wave."""
    return sent is not None and now - sent > march


def slots(structures, fighters, rally, gap=FIRE_REACH / 2):
    """{fighter: (x, y)}: worms first, then spawners nearest the rally point; at least 15 guns on
    each structure taken at once; every spot on the rally side of its target."""
    order = sorted(structures, key=lambda s: (0 if s.get("worm") else 1, d(xy(s), rally)))
    k = max(1, min(len(order), len(fighters) // 15))
    out = {}
    for i, f in enumerate(fighters):
        t = order[i % k]
        base = math.atan2(rally[1] - t["y"], rally[0] - t["x"])
        a = base + ((i // k) % 9 - 4) * 0.25
        out[f] = (round(t["x"] + gap * math.cos(a), 1), round(t["y"] + gap * math.sin(a), 1))
    return out


def hold_cmds():
    return [dict(HOLD) for _ in range(HOLDS)]


def fetch(taken, item):
    """Walk to each chest of `taken` [(chest, count)] and take that many. A take counts per chest,
    and `need` compares the whole carried amount, so only a single take can check it; a short
    multi-chest fetch shows up as a failed craft instead."""
    cmds = []
    for c, n in taken:
        cmds += [{"type": "walk", "x": c["stand"][0], "y": c["stand"][1], "radius": 2},
                 {"type": "take", "x": c["chest"][0], "y": c["chest"][1], "item": item, "count": n, "need": len(taken) == 1}]
    return cmds


def kit_cmds(site, mags, rally, start):
    """Shopping, hand-crafting and the march. From the armoury first: a finished gun
    (site["smg"]) and magazines (site["mags"]); what is missing is hand-made from plates (gears
    from a gear chest when there are some: the gun then takes 10 plates instead of 30)."""
    cmds = fetch(site.get("smg") or [], "submachine-gun") + fetch(site.get("mags") or [], "firearm-magazine")
    cmds += fetch(site.get("copper") or [], "copper-plate") + fetch(site.get("gears") or [], "iron-gear-wheel")
    cmds += fetch(site.get("iron") or [], "iron-plate")
    if not site.get("smg"):
        if not site.get("gears"):
            cmds.append({"type": "craft", "recipe": "iron-gear-wheel", "count": 10})
        cmds.append({"type": "craft", "recipe": "submachine-gun", "count": 1})
    if not site.get("mags"):
        cmds.append({"type": "craft", "recipe": "firearm-magazine", "count": mags})
    cmds += [{"type": "arm"}, {"type": "brave"}]
    last = next(c for c in reversed(cmds) if c["type"] == "walk")
    return cmds + legs((last["x"], last["y"]), rally) + hold_cmds()


def rearm_cmds(taken, mags, back_to, here, item="iron-plate"):
    """To the armoury for magazines (item firearm-magazine) or to plate chests to make them."""
    cmds = legs(here, taken[0][0]["stand"]) + fetch(taken, item)
    if item == "iron-plate":
        cmds.append({"type": "craft", "recipe": "firearm-magazine", "count": mags})
    cmds.append({"type": "arm"})
    return cmds + legs(taken[-1][0]["stand"], back_to) + hold_cmds()


# game access for the horde (every call bounded: the crew's own table, a list of chests, or a
# box of at most 160 tiles around one nest) ---------------------------------------------------------

H_OBSERVE = r'''
local W = storage.claude.crew.workers
local rows = {}
for name, w in pairs(W) do
  if w.horde and w.entity and w.entity.valid then
    local e = w.entity
    local main = e.get_main_inventory()
    local ammo = e.get_inventory(defines.inventory.character_ammo)
    local guns = e.get_inventory(defines.inventory.character_guns)
    local m = main.get_item_count("firearm-magazine")
    if m > 0 and guns.get_item_count() > 0 and ammo.get_item_count() < 20 and e.crafting_queue_size == 0 then
      local moved = ammo.insert{name = "firearm-magazine", count = m}
      if moved > 0 then main.remove{name = "firearm-magazine", count = moved} end
    end
    local mags = ammo.get_item_count() + main.get_item_count("firearm-magazine") + main.get_item_count("piercing-rounds-magazine")
    rows[#rows + 1] = {name, math.floor(e.position.x * 10) / 10, math.floor(e.position.y * 10) / 10, math.floor(e.health), mags,
      guns.get_item_count(), w.cmd and w.cmd.type or "", (w.cmd and w.cmd.hold) and 1 or 0, #w.queue, w.error or "",
      w.horde, e.crafting_queue_size, main.is_empty() and 1 or 0, main.get_item_count("iron-plate"),
      main.get_item_count("copper-plate"), main.get_item_count("iron-gear-wheel"), main.get_item_count("submachine-gun")}
  end
end
local s = game.surfaces[1]
rcon.print(helpers.table_to_json({rows = rows, tick = game.tick, evo = game.forces.enemy.get_evolution_factor(s)}))
'''

H_SPAWN = r'''
local o = helpers.json_to_table([==[
%s]==])
local out = {}
for _, r in ipairs(o) do
  local res = remote.call("claude", "call", "crew", "spawn", r.name, r.x, r.y, {%s, %s, %s})
  if res == "ok" then
    storage.claude.crew.workers[r.name].horde = r.wave
    remote.call("claude", "call", "crew", "order", r.name, helpers.table_to_json(r.cmds), false, false)
  end
  out[#out + 1] = res
end
rcon.print(helpers.table_to_json(out))
'''

H_ORDER = r'''
local o = helpers.json_to_table([==[
%s]==])
local n = 0
for _, r in ipairs(o) do
  local w = storage.claude.crew.workers[r[1]]
  if w then
    remote.call("claude", "call", "crew", "order", r[1], helpers.table_to_json(r[2]), true, false)
    if r[3] then w.horde = r[3] end
    n = n + 1
  end
end
rcon.print(n)
'''

H_CHESTS = r'''
local s = game.surfaces[1]
local out = {}
for i, c in ipairs(helpers.json_to_table([==[
%s]==])) do
  local chest = s.find_entities_filtered{position = {c[1], c[2]}, type = "container"}[1]
  out[i] = chest and chest.get_inventory(defines.inventory.chest).get_item_count(c[3]) or -1
end
rcon.print(helpers.table_to_json(out))
'''

H_LITTER = r'''
local s = game.surfaces[1]
local x, y, r = %s, %s, math.min(%s, 80)
local out = {}
for _, e in pairs(s.find_entities_filtered{area = {{x - r, y - r}, {x + r, y + r}}, type = {"character-corpse", "item-entity"}, limit = 60}) do
  out[#out + 1] = {math.floor(e.position.x), math.floor(e.position.y), e.type == "character-corpse" and 1 or 0}
end
rcon.print(helpers.table_to_json(out))
'''

H_DISARM = r'''
local n = 0
for _, name in ipairs(helpers.json_to_table([==[
%s]==])) do
  local w = storage.claude.crew.workers[name]
  if w and w.entity and w.entity.valid then
    local e = w.entity
    local main = e.get_main_inventory()
    for _, id in pairs{defines.inventory.character_guns, defines.inventory.character_ammo, defines.inventory.character_armor} do
      local slot = e.get_inventory(id)
      for _, stack in pairs(slot.get_contents()) do
        local moved = main.insert{name = stack.name, count = stack.count}
        if moved > 0 then slot.remove{name = stack.name, count = moved} end
      end
    end
    n = n + 1
  end
end
rcon.print(n)
'''

H_FACTS = r'''
local f = game.forces.player
local function res(n) local p = prototypes.entity[n] local r = p and p.resistances and p.resistances.physical
  return r and {r.decrease, r.percent} end
local dmg
local function walk(t) if type(t) ~= "table" then return end
  for k, v in pairs(t) do if k == "damage" and type(v) == "table" and v.amount then dmg = v.amount else walk(v) end end end
walk(prototypes.item["firearm-magazine"].get_ammo_type().action)
local share = {}
for _, r in pairs(prototypes.entity["biter-spawner"].result_units) do
  local pts = {}
  for _, s in pairs(r.spawn_points) do pts[#pts + 1] = {s.evolution_factor, s.weight} end
  share[r.unit] = pts
end
local x = game.map_settings.enemy_expansion
local function ing(n) local t = {} for _, i in pairs(f.recipes[n].ingredients) do t[i.name] = i.amount end
  return {ing = t, energy = f.recipes[n].energy} end
local gun = prototypes.item["submachine-gun"].attack_parameters
rcon.print(helpers.table_to_json({damage = dmg, bonus = f.get_ammo_damage_modifier("bullet"),
  speed = f.get_gun_speed_modifier("bullet"), cooldown = gun.cooldown,
  cooldown_min = x.min_expansion_cooldown, run = prototypes.entity["character"].running_speed * 60,
  hp = prototypes.entity["character"].get_max_health(),
  recipes = {smg = ing("submachine-gun"), gear = ing("iron-gear-wheel"), mag = ing("firearm-magazine")},
  spawner_phys = res("biter-spawner"), phys = {["medium-worm-turret"] = res("medium-worm-turret"),
  ["big-worm-turret"] = res("big-worm-turret"), ["medium-biter"] = res("medium-biter")},
  spawn = share, evo = game.forces.enemy.get_evolution_factor(game.surfaces[1]),
  stack = prototypes.item["firearm-magazine"].stack_size}))
'''


def hjson(code):
    out = rcon.lua(code).strip()
    if not out.startswith(("{", "[")) and not out.lstrip("-").isdigit():
        out = rcon.lua(code).strip()   # the first /sc after a server start only warns
    return json.loads(out)


def medium_share(spawn, evo):
    w = {}
    for unit_, pts in spawn.items():
        pts = sorted(pts)
        v = 0.0
        if evo >= pts[-1][0]:
            v = pts[-1][1]
        for (e1, w1), (e2, w2) in zip(pts, pts[1:]):
            if e1 <= evo < e2:
                v = w1 + (w2 - w1) * (evo - e1) / (e2 - e1)
        w[unit_] = v
    total = sum(w.values()) or 1.0
    return sum(v for k, v in w.items() if not k.startswith("small")) / total


def facts():
    f = hjson(H_FACTS)
    f["medium_share"] = medium_share(f.get("spawn") or {}, f["evo"])
    f["phys"] = {k: v for k, v in (f.get("phys") or {}).items() if isinstance(v, list)}
    r = f["recipes"]
    gear_iron = r["gear"]["ing"].get("iron-plate", 2)
    G.update(recheck=f["cooldown_min"] / 60, stack=f["stack"],
             rate=60 / f["cooldown"] * (1 + f["speed"]), run=f["run"], mag_iron=r["mag"]["ing"].get("iron-plate", 4),
             smg={"iron-plate": r["smg"]["ing"].get("iron-plate", 0) + gear_iron * r["smg"]["ing"].get("iron-gear-wheel", 0),
                  "copper-plate": r["smg"]["ing"].get("copper-plate", 0)},
             hp=f.get("hp", 250), kit_s=r["smg"]["energy"] + r["smg"]["ing"].get("iron-gear-wheel", 0) * r["gear"]["energy"])
    return f


def plate_sources():
    """Plate chests: depots of config/depots.json and general (returns) chests."""
    refresh_depots()
    out = []
    for dp in DEPOTS:
        if dp.get("item") in ("iron-plate", "copper-plate", "iron-gear-wheel"):
            out.append({"item": dp["item"], "chest": dp["chest"], "stand": dp["stand"]})
        elif "item" not in dp or dp.get("returns"):
            out += [{"item": i, "chest": dp["chest"], "stand": dp["stand"]} for i in ("iron-plate", "copper-plate", "iron-gear-wheel")]
    seen = {tuple(c["chest"]) for c in out}
    # the armoury (bin/arsenal): finished guns and magazines
    try:
        ars = json.loads((RUNTIME / "arsenal.json").read_text(encoding="utf-8")).get("chests") or []
    except (OSError, ValueError, AttributeError):
        ars = []
    for c in ars:
        if isinstance(c, dict) and c.get("placed") and c.get("item") in ("submachine-gun", "firearm-magazine"):
            out.append({"item": c["item"], "chest": [c["x"], c["y"]], "stand": [c["x"], c["y"]]})
    # the outposts' end chests (plans x-*): plates pile up there (x-chain-01 held 12,800 iron)
    from .layout import PLANS as PLAN_DIR
    for path in sorted(PLAN_DIR.glob("x-*.json")):
        try:
            ents = json.loads(path.read_text(encoding="utf-8")).get("entities") or []
        except (OSError, ValueError):
            continue
        for e in ents:
            if e.get("item") in ("iron-chest", "steel-chest", "wooden-chest") and (e["x"], e["y"]) not in seen:
                seen.add((e["x"], e["y"]))
                out += [{"item": i, "chest": [e["x"], e["y"]], "stand": [e["x"], e["y"]]} for i in ("iron-plate", "copper-plate")]
    return out


def chest_counts(srcs):
    out = []
    for i in range(0, len(srcs), 60):
        part = srcs[i:i + 60]
        got = hjson(H_CHESTS % json.dumps([[c["chest"][0], c["chest"][1], c["item"]] for c in part]))
        out += got if isinstance(got, list) else [-1] * len(part)
    for c, n in zip(srcs, out):
        c["n"] = n
    return [c for c in srcs if c["n"] >= 0]


def batch_lua(template, rows, size=2600):
    """Send rows in as few calls as the RCON packet allows; returns the replies."""
    out, part = [], []
    for r in rows:
        part.append(r)
        if len(json.dumps(part, ensure_ascii=False)) > size:
            if len(part) > 1:
                part.pop()
                out.append(rcon.lua(template % json.dumps(part, ensure_ascii=False)).strip())
                part = [r]
    if part:
        out.append(rcon.lua(template % json.dumps(part, ensure_ascii=False)).strip())
    return out


# where things are (offline: the local map, plans, the explore and threat files) -----------------

def asset_points():
    """Chunk centres of the factory: what stands, every plan file, and the next expansion sites."""
    from . import perimeter, tidy
    from .world import World
    pts = set()
    try:
        site = perimeter.Site()
        for cx, cy in site.factory_cells():
            pts.add((math.floor(cx * 4 / 32), math.floor(cy * 4 / 32)))
    except Exception as e:   # the map being rewritten: plans alone still give the extent
        log(f"targets: factory cells unavailable ({e!r})")
    for name, plan in tidy.plan_files().items():
        for e in plan.get("entities", []):
            pts.add((math.floor(e["x"] / 32), math.floor(e["y"] / 32)))
    chunks = [(c[0] * 32 + 16, c[1] * 32 + 16) for c in pts]
    sites = []
    try:
        rows = World().db.execute("select name, cx, cy, amount from patch where name in "
                                  "('iron-ore', 'copper-ore', 'coal', 'stone', 'uranium-ore', 'crude-oil') "
                                  "order by dist").fetchall()
        # the next expansion sites: the richer half of the ore patches (oil always), nearest first,
        # one per region, away from everything of ours by a share of the factory's span
        ores = sorted(a_ for n_, _, _, a_ in rows if n_ != "crude-oil" and a_)
        rich = ores[len(ores) // 2] if ores else 0
        try:
            from . import extent
            gap = extent.frac(SITE_GAP_SHARE)
        except Exception:
            gap = 4 * FIRE_REACH
        for name, cx, cy, amount in rows:
            if (amount or 0) >= rich or name == "crude-oil":
                if chunks and min(d((cx, cy), c) for c in chunks) > gap:
                    sites.append((cx, cy))
            if len(sites) >= len(REGIONS):
                break
    except Exception:
        pass
    return chunks, sites


def known_nests():
    """Every charted nest: spawners in the local map clustered, plus the scouts' and bin/threat's."""
    from .world import World
    pts = [(x, y) for x, y in World().db.execute(
        "select x, y from entity where type = 'unit-spawner' and force = 'enemy'")]
    nests = cluster(pts)
    for path, key in ((RUNTIME / "explore-danger.json", "nests"), (RUNTIME / "threat-nests.json", None)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for n in (data.get(key) if key else data) or []:
            if (n.get("spawners") or 0) > 0 and all(d((n["x"], n["y"]), xy(m)) > G["join"] for m in nests):
                nests.append({"x": float(n["x"]), "y": float(n["y"]), "spawners": n["spawners"]})
            for m in nests:
                if key is None and d((n["x"], n["y"]), xy(m)) <= G["join"] and n.get("cloud_gap") == 0:
                    m["cloud"] = True
    return nests


def cloud_gap(nest, polluted, limit=99):
    """Chunks (Chebyshev) from the nest's chunk to the nearest polluted chunk; 0 = in the cloud."""
    cx, cy = math.floor(nest[0] / 32), math.floor(nest[1] / 32)
    best = limit
    for px, py in polluted:
        g = max(abs(px - cx), abs(py - cy))
        if g < best:
            best = g
    return best


def rank_targets(nests, chunks, sites, polluted=None):
    """The user's order (2026-12-19): nests in the pollution cloud first (they send the attacks),
    then by chunks to the cloud, smallest first (the cloud grows toward them); the distance to
    our assets only breaks ties. Without pollution data: by distance."""
    assets = chunks + sites
    if not assets:
        return []
    cx = sum(p[0] for p in chunks or assets) / len(chunks or assets)
    cy = sum(p[1] for p in chunks or assets) / len(chunks or assets)
    out = []
    for n in nests:
        dist = max(0, min(d(xy(n), a) for a in assets) - 16)
        near = min(assets, key=lambda a: d(xy(n), a))
        gap = 0 if n.get("cloud") else (cloud_gap(xy(n), polluted) if polluted is not None else 99)
        out.append({**n, "dist": round(dist), "cloud_gap": gap, "key": (gap, dist),
                    "region": region_of(xy(n), (cx, cy)), "toward": [round(near[0]), round(near[1])]})
    out.sort(key=lambda n: n["key"])
    return out


H_POLLUTED = r'''
local s = game.surfaces[1]
local out = {}
for cx = %d, %d do
  for cy = %d, %d do
    if s.is_chunk_generated{cx, cy} and s.get_pollution{cx * 32 + 16, cy * 32 + 16} > 0 then out[#out + 1] = {cx, cy} end
  end
end
rcon.print(helpers.table_to_json(out))
'''


def polluted_chunks(points):
    """Polluted chunks in the box around `points` (the nests) and a margin: one bounded chunk
    loop (no entity search), split in bands so no call is long."""
    if not points:
        return []
    x1 = math.floor(min(p[0] for p in points) / 32) - 8
    x2 = math.floor(max(p[0] for p in points) / 32) + 8
    y1 = math.floor(min(p[1] for p in points) / 32) - 8
    y2 = math.floor(max(p[1] for p in points) / 32) + 8
    out = []
    for bx in range(x1, x2 + 1, 32):
        got = hjson(H_POLLUTED % (bx, min(x2, bx + 31), y1, y2))
        out += [tuple(c) for c in got] if isinstance(got, list) else []
    return out


# the supervisor ---------------------------------------------------------------------------------

def say(text):
    try:
        import subprocess
        subprocess.Popen([str(SAY), text], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def nest_key(n):
    return f"{round(n['x'])},{round(n['y'])}"


class Horde:
    def __init__(self):
        try:
            self.s = json.loads(STATE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.s = {}
        s = self.s
        s.setdefault("waves", {})
        s.setdefault("workers", {})     # name -> {wave, role}
        s.setdefault("nests", {})       # key -> {x, y, state: cleared|gone|skip, at, tries}
        s.setdefault("cleared", [])
        s.setdefault("measured", [0, 0])   # structures killed, workers lost (in waves that fought)
        s.setdefault("tokens", None)
        s.setdefault("history", [])
        s.setdefault("spent", {"iron-plate": 0, "copper-plate": 0})
        self.targets, self.targets_at = [], 0
        self.facts = None
        self.ups, self.mark = None, None
        self.last_pass = time.time()
        self.chests, self.chests_at = [], 0
        self.funding = True
        self.last_pos = {}

    def save(self):
        self.s["saved"] = time.time()
        from .paths import write_atomic
        write_atomic(STATE, json.dumps(self.s, ensure_ascii=False, indent=0) + "\n")

    # -- looks
    def observe(self):
        o = hjson(H_OBSERVE)
        rows = o["rows"] if isinstance(o["rows"], list) else []
        o["rows"] = {r[0]: {"x": r[1], "y": r[2], "hp": r[3], "mags": r[4], "gun": r[5], "doing": r[6], "hold": r[7],
                            "queued": r[8], "error": r[9], "wave": r[10], "crafting": r[11], "empty": r[12],
                            "iron": r[13] if len(r) > 13 else 0, "copper": r[14] if len(r) > 14 else 0,
                            "gears": r[15] if len(r) > 15 else 0, "smg": r[16] if len(r) > 16 else 0} for r in rows}
        now = time.time()
        if self.mark and now - self.mark[0] >= 10:
            self.ups = round((o["tick"] - self.mark[1]) / (now - self.mark[0]), 1)
            self.mark = (now, o["tick"])
        elif not self.mark:
            self.mark = (now, o["tick"])
        return o

    def refresh_targets(self, force=False):
        now = time.time()
        if not force and now - self.targets_at < TARGETS_EVERY:
            return
        self.targets_at = now
        chunks, sites = asset_points()
        nests = known_nests()
        try:
            polluted = polluted_chunks([xy(n) for n in nests])
        except Exception as e:
            log(f"targets: pollution unreadable ({e!r}); ranked by distance")
            polluted = None
        self.targets = rank_targets(nests, chunks, sites, polluted)
        alive = [t for t in self.targets if self.s["nests"].get(nest_key(t), {}).get("state") not in ("cleared", "gone")]
        evo = self.facts["evo"] if self.facts else None
        self.s["history"] = (self.s["history"] + [[int(now), len(alive), len(self.s["cleared"]), evo]])[-500:]
        log(f"targets: {len(alive)} charted nests standing ({len(self.targets)} known), {len(self.s['cleared'])} cleared; "
            f"assets {len(chunks)} chunks + {len(sites)} expansion sites; evolution {evo if evo is None else round(evo, 4)}; "
            "first: " + ", ".join(f"({t['x']:.0f},{t['y']:.0f}) {t['region']} cloud {t['cloud_gap']} ch, {t['dist']} tiles"
                                  for t in alive[:6]))

    def free_target(self, region, now):
        taken = {w.get("target_key") for w in self.s["waves"].values() if w.get("target")}
        def usable(t):
            rec = self.s["nests"].get(nest_key(t), {})
            if nest_key(t) in taken:
                return False
            if rec.get("state") in ("cleared", "gone") and now - rec.get("at", 0) < G["recheck"]:
                return False
            if rec.get("state") == "skip" and now - rec.get("at", 0) < G["recheck"]:
                return False
            return True
        first = [t for t in self.targets if usable(t) and any(d(xy(t), f) < G["join"] for f in self.s.get("first", []))]
        if first:
            return next((t for t in first if t["region"] == region), first[0])
        # the user's order (cloud first, then cloud gap, then distance) over the region: only the
        # first waves get recruits anyway
        return next((t for t in self.targets if usable(t)), None)

    def income(self):
        try:
            inc = json.loads((RUNTIME / "budget.json").read_text())["income"]
            return {"iron-plate": float(inc["iron-plate"]), "copper-plate": float(inc["copper-plate"])}
        except (OSError, ValueError, KeyError, TypeError):
            return {"iron-plate": 1500.0, "copper-plate": 300.0}

    def chest_list(self, now):
        if now - self.chests_at > 2 * PASS:   # fresh: a recruit is only sent for plates that are there now
            self.chests = chest_counts(plate_sources())
            self.chests_at = now
            # the share is also a share of what lies in the chests now (an outpost's full chest counts)
            tok = self.s.get("tokens")
            if tok is not None:
                for item in ("iron-plate", "copper-plate"):
                    stock = sum(c["n"] for c in self.chests if c["item"] == item)
                    tok[item] = max(tok.get(item, 0.0), SHARE * stock)
        return self.chests

    def pick(self, item, n, toward, most=3):
        """Up to `most` chests that hold n of `item` together, nearest `toward` first: [(chest, count)]."""
        have = sorted((c for c in self.chests if c["item"] == item and c["n"] > CHEST_FLOOR), key=lambda c: d(c["chest"], toward))
        one = next((c for c in have if c["n"] - CHEST_FLOOR >= n), None)
        if one:
            have = [one]
        else:   # no chest holds it all: the fullest few
            have = sorted(have, key=lambda c: -c["n"])
        out, left = [], n
        for c in have[:most]:
            k = min(left, c["n"] - CHEST_FLOOR)
            out.append((c, k))
            left -= k
            if left <= 0:
                break
        if left > 0:
            return None
        for c, k in out:
            c["n"] -= k
        return out

    def unpick(self, taken):
        for c, k in taken or []:
            c["n"] += k

    # -- the pass
    def step(self):
        now = time.time()
        dt, self.last_pass = now - self.last_pass, now
        if self.facts is None or now - self.facts.get("_at", 0) > 600:
            self.facts = facts()
            self.facts["_at"] = now
        self.refresh_targets()
        o = self.observe()
        rows = o["rows"]
        self.facts["evo"] = o["evo"]
        if self.s["tokens"] is None:
            self.chest_list(now)
            stock = {i: sum(max(0, c["n"] - CHEST_FLOOR) for c in self.chests if c["item"] == i) for i in ("iron-plate", "copper-plate")}
            self.s["tokens"] = {i: SHARE * v for i, v in stock.items()}
        self.s["tokens"] = tokens_step(self.s["tokens"], self.income(), min(dt, 60))
        # the dead and the vanished
        for name in list(self.s["workers"]):
            if name not in rows:
                rec = self.s["workers"].pop(name)
                if rec.get("role") not in GONE:
                    wave = self.s["waves"].get(rec.get("wave"))
                    if wave is not None:
                        wave["deaths"] = wave.get("deaths", 0) + 1
                        if wave.get("phase") == "attack":
                            wave["fight_deaths"] = wave.get("fight_deaths", 0) + 1
                        elif wave.get("phase") == "muster" and wave.get("rally") and name in self.last_pos \
                                and d(self.last_pos[name], tuple(wave["rally"])) < READY_CHUNKS * 32:
                            wave["muster_deaths"] = wave.get("muster_deaths", 0) + 1   # died at the rally point
                    log(f"  {name} ({rec.get('wave')}) is down")
        self.last_pos = {n: (r["x"], r["y"]) for n, r in rows.items()}
        for name, r in rows.items():   # adopted after a restart of this process
            if name not in self.s["workers"]:
                self.s["workers"][name] = {"wave": r["wave"] if r["wave"] in REGIONS else "E", "role": "rally"}
        # the wave going for the nest nearest our assets is paid first
        # (named first nests before all); while the depots cannot fill that wave, the later ones wait
        # for their recruits: iron spread over six half-raised waves kills nothing.
        rank = {nest_key(t): i - (10 ** 6 if any(d(xy(t), f) < G["join"] for f in self.s.get("first", [])) else 0)
                for i, t in enumerate(self.targets)}
        self.funding = True
        self.last_pos = {}
        for region in sorted(REGIONS, key=lambda r: rank.get((self.s["waves"].get(r) or {}).get("target_key"), 10 ** 7)):
            self.wave(region, rows, now)
        self.gather(sorted(REGIONS, key=lambda r: rank.get((self.s["waves"].get(r) or {}).get("target_key"), 10 ** 7)), rows)
        self.homebound(rows)
        self.save()

    def gather(self, order, rows):
        """The first wave still short of its size takes the waiting members of the waves after it."""
        for i, region in enumerate(order):
            w = self.s["waves"].get(region) or {}
            if w.get("phase") != "muster":
                continue
            short = w["size"] - len(self.members(region, rows))
            if short <= 0:
                continue
            moved = {}
            for later in order[i + 1:]:
                lw = self.s["waves"].get(later) or {}
                if lw.get("phase") == "attack":
                    continue
                for m in self.members(later, rows, "rally"):
                    if len(moved) >= short:
                        break
                    # only from near by: a lone march across the map past other nests cost 20 lives
                    if d((rows[m]["x"], rows[m]["y"]), w["rally"]) > 2 * leg_length():
                        continue
                    self.s["workers"][m]["wave"] = region
                    self.s["workers"][m]["sent"] = time.time()
                    r = rows[m]
                    moved[m] = legs((r["x"], r["y"]), spread(w["rally"], len(moved))) + hold_cmds()
            if moved:
                log(f"[{region}] {len(moved)} join from the waves behind it")
                self.send(moved, region)
            return

    def members(self, region, rows, role=None):
        return [n for n, rec in self.s["workers"].items() if rec["wave"] == region and n in rows
                and rec["role"] not in GONE and (role is None or rec["role"] == role)]

    def wave(self, region, rows, now):
        w = self.s["waves"].setdefault(region, {"phase": "idle", "deaths": 0, "kills": 0})
        self.take_pinned(region, rows, w)
        if not w.get("target"):
            t = self.free_target(region, now)
            if not t:
                w["phase"] = "idle"
                return
            sv = survey(t["x"], t["y"], 1.5 * G["join"])
            if not sv["spawners"] and not sv["worms"]:
                self.s["nests"][nest_key(t)] = {"x": t["x"], "y": t["y"], "state": "gone", "at": now}
                return
            c = centre_of(sv["spawners"] or sv["worms"])
            units = sum(sv["units"].values())
            n = wave_size(len(sv["spawners"]), len(sv["worms"]), units, self.s["measured"], guns_per_structure(sv, self.facts))
            need = wave_need(sv, self.s["measured"], self.facts)
            mags = magazines_for(sv, n, self.facts)
            gap = rally_gap(sv)
            rally = self.rally_point(c, t["toward"], sv)
            w.update(toward=list(t["toward"]), safe_extra=0, turn=0, noroute_by=[], muster_deaths=0, ready_since=None, target=[round(c[0], 1), round(c[1], 1)], target_key=nest_key(t), size=n, need=need, mags=mags, rally=list(rally), gap=gap,
                     phase="muster", since=now, structures=len(sv["spawners"]) + len(sv["worms"]), last_kill=now,
                     fight_deaths=0, tries=self.s["nests"].get(nest_key(t), {}).get("tries", 0))
            log(f"[{region}] target ({c[0]:.0f},{c[1]:.0f}) {t['dist']} tiles from our assets: {len(sv['spawners'])} spawners, "
                f"{len(sv['worms'])} worms, {units} units -> wave of {n} (needs {need}), {mags} magazines each; rally {rally}")
            # those already in the wave walk to the new rally point
            self.regroup(region, rows, w, now)
            for m in self.members(region, rows):
                if self.s["workers"][m]["role"] == "fight":
                    self.s["workers"][m]["role"] = "rally"
        if w.pop("rerally", False) and w.get("phase") == "muster" and w.get("target"):
            sv = survey(*w["target"], 1.5 * G["join"])
            toward = tuple(w.get("toward") or min(self.targets, key=lambda t: d(xy(t), tuple(w["target"])))["toward"])
            w["toward"] = list(toward)
            w["rally"] = list(self.rally_point(tuple(w["target"]), toward, sv, w.get("turn", 0), w.get("safe_extra", 0)))
            log(f"[{region}] rally point moved to {w['rally']} ({SAFE_CHUNKS} chunks from every spawner)")
            self.regroup(region, rows, w, now)
        self.errors(region, rows, w)
        self.recruit(region, rows, w, now)
        self.rearm(region, rows, w)
        if w["phase"] == "muster":
            near = READY_CHUNKS * 32
            ready = [m for m in self.members(region, rows, "rally")
                     if d((rows[m]["x"], rows[m]["y"]), w["rally"]) < near and rows[m]["gun"]
                     and rows[m]["mags"] >= low_mark(w["mags"])]
            w["ready"] = len(ready)
            march = march_seconds(w["rally"], G["run"]) + G["kit_s"] + w["mags"] * 1.0
            # members that do not arrive in their march time leave the wave (ready never sticks below members)
            for m in self.members(region, rows, "rally"):
                rec, r = self.s["workers"][m], rows[m]
                if d((r["x"], r["y"]), w["rally"]) < near:
                    rec.pop("sent", None)
                    if r["doing"] == "wait" and (not r["gun"] or r["mags"] < low_mark(w["mags"])) and not self.can_rearm(w, r):
                        # at the rally point and dry, with nothing to rearm from: of no use here, hands in and leaves
                        rec.update(role="home", dropped=True)
                        log(f"  [{region}] {m} leaves the wave: {r['mags']} magazines and no iron or magazines to rearm")
                    continue
                rec.setdefault("sent", now)
                if overdue(rec["sent"], now, march):
                    rec.update(role="home", dropped=True)
                    log(f"  [{region}] {m} leaves the wave: not at the rally point after {now - rec['sent']:.0f} s "
                        f"(march {march:.0f} s; at ({r['x']:.0f},{r['y']:.0f}), {r['doing'] or 'idle'})")
            # never stand still under fire: go if the need is covered, else fall back to a safer rally point
            hit = under_fire([rows[m]["hp"] for m in ready], G["hp"], w.get("muster_deaths", 0))
            w["muster_deaths"] = 0
            if hit and "need" in w:
                if len(ready) >= w["need"]:
                    log(f"[{region}] hit at the rally point: {len(ready)} ready cover the need {w['need']}: attack now")
                    self.attack(region, rows, w, ready, now)
                    return
                w["safe_extra"] = w.get("safe_extra", 0) + 1
                sv = survey(*w["target"], 1.5 * G["join"])
                w["rally"] = list(self.rally_point(tuple(w["target"]), tuple(w.get("toward") or HOME), sv, w.get("turn", 0),
                                                   extra=w["safe_extra"]))
                w["ready_since"] = None
                log(f"[{region}] hit at the rally point with {len(ready)} of the {w['need']} needed: falls back to {w['rally']}")
                self.regroup(region, rows, w, now)
                return
            if "need" not in w:
                w["need"] = wave_need(survey(*w["target"], 1.5 * G["join"]), self.s["measured"], self.facts)
            # the clock runs from the first fighter at the rally point; a recruit needs its kit time and the march
            if ready and not w.get("ready_since"):
                w["ready_since"] = now
            waited = now - w.get("ready_since", now) if ready else 0
            verdict = go_now(len(ready), w["size"], w["need"], waited, march)
            if verdict == "attack":
                self.attack(region, rows, w, ready, now)
            elif verdict == "retarget" and not self.pinned(w):   # a named nest is waited for: recruits go there first
                self.retarget(region, rows, w, ready, now)
        elif w["phase"] == "attack":
            self.fight(region, rows, w, now)

    def can_rearm(self, w, r):
        """Whether a rearm trip could be paid now (armoury magazines, or plates within the share)."""
        mags = w.get("mags") or G["stack"]
        have = {i: sum(c["n"] for c in self.chests if c["item"] == i) for i in ("firearm-magazine", "iron-plate")}
        return have["firearm-magazine"] >= mags or (have["iron-plate"] >= G["mag_iron"] * mags
                                                   and self.s["tokens"]["iron-plate"] >= G["mag_iron"] * mags)

    def rally_point(self, c, toward, sv, turn=0, extra=0):
        """SAFE_CHUNKS (+ extra) chunks from every spawner of this nest and every other nest known."""
        spawners = [xy(s_) for s_ in sv["spawners"]] + [xy(t) for t in self.targets
                                                        if self.s["nests"].get(nest_key(t), {}).get("state") != "cleared"]
        return safe_rally(c, toward, spawners, (SAFE_CHUNKS + extra) * 32, turn)

    def regroup(self, region, rows, w, now):
        """Everyone of the wave not fighting walks to its (new) rally point; their march clock restarts."""
        orders = {}
        for i, m in enumerate(self.members(region, rows)):
            rec = self.s["workers"][m]
            if rec["role"] in ("rally", "fight"):
                rec["role"] = "rally"
                rec["sent"] = now
                orders[m] = legs((rows[m]["x"], rows[m]["y"]), spread(w["rally"], i)) + hold_cmds()
        self.send(orders)

    def pinned(self, w):
        return bool(w.get("target")) and any(d(tuple(w["target"]), tuple(f)) < G["join"] for f in self.s.get("first", []))

    def take_pinned(self, region, rows, w):
        """A named first nest goes to the wave with the most fighters: one that holds more than the
        mustering wave that has it takes it over (that wave picks again)."""
        if w.get("phase") == "attack" or not self.s.get("first"):
            return
        mine = len(self.members(region, rows))
        for other, ow in self.s["waves"].items():
            if other == region or ow.get("phase") != "muster" or not ow.get("target"):
                continue
            if not any(d(tuple(ow["target"]), tuple(f)) < G["join"] for f in self.s["first"]):
                continue
            if w.get("target") and any(d(tuple(w["target"]), tuple(f)) < G["join"] for f in self.s["first"]):
                continue
            if mine > len(self.members(other, rows)):
                log(f"[{region}] takes over the named nest ({ow['target'][0]:.0f},{ow['target'][1]:.0f}) from [{other}] "
                    f"({mine} against {len(self.members(other, rows))} workers)")
                for k in ("target", "target_key", "size", "need", "mags", "rally", "gap", "structures", "toward", "turn", "safe_extra"):
                    w[k] = ow.get(k)
                w.update(phase="muster", since=time.time(), ready_since=None, last_kill=time.time(), fight_deaths=0)
                ow.update(target=None, target_key=None, phase="idle")
                self.regroup(region, rows, w, time.time())
                return

    def retarget(self, region, rows, w, ready, now):
        """The wave waited longer than a march: the nearest nest its fighters can beat now, or disband."""
        taken = {x.get("target_key") for x in self.s["waves"].values() if x.get("target")}
        here = tuple(w["rally"])
        looked = 0
        for t in sorted(self.targets, key=lambda t: d(xy(t), here)):
            rec = self.s["nests"].get(nest_key(t), {})
            if nest_key(t) in taken or rec.get("state") in ("cleared", "gone") and now - rec.get("at", 0) < G["recheck"]:
                continue
            looked += 1
            if looked > 2 * len(REGIONS):   # bounded: a few surveys a pass
                break
            sv = survey(t["x"], t["y"], 1.5 * G["join"])
            if not sv["spawners"] and not sv["worms"]:
                self.s["nests"][nest_key(t)] = {"x": t["x"], "y": t["y"], "state": "gone", "at": now}
                continue
            need = wave_need(sv, self.s["measured"], self.facts)
            if need <= len(ready):
                c = centre_of(sv["spawners"] or sv["worms"])
                gap = rally_gap(sv)
                rally = self.rally_point(c, here, sv)
                log(f"[{region}] waited {now - w.get('since', now):.0f} s with {len(ready)} of {w['size']}: "
                    f"takes ({c[0]:.0f},{c[1]:.0f}) instead (needs {need})")
                w.update(toward=list(here), turn=0, safe_extra=0, noroute_by=[], ready_since=None, target=[round(c[0], 1), round(c[1], 1)], target_key=nest_key(t), size=len(ready), need=need,
                         mags=w["mags"], rally=list(rally), gap=gap, phase="muster", since=now, last_kill=now,
                         structures=len(sv["spawners"]) + len(sv["worms"]), fight_deaths=0)
                self.attack(region, rows, w, ready, now)
                return
        # no nest it can beat alone: join the wave that these fighters bring over its need
        for other, ow in sorted(self.s["waves"].items(), key=lambda kv: d(tuple(kv[1].get("rally") or here), here)):
            if other == region or ow.get("phase") != "muster" or not ow.get("need"):
                continue
            if ow.get("ready", 0) + len(ready) >= ow["need"] and d(tuple(ow["rally"]), here) <= 2 * leg_length():
                log(f"[{region}] waited {now - w.get('since', now):.0f} s with {len(ready)}: joins [{other}] "
                    f"({ow.get('ready', 0)} ready, needs {ow['need']})")
                for i, m in enumerate(self.members(region, rows)):
                    if self.s["workers"][m]["role"] == "rally":
                        self.s["workers"][m]["wave"] = other
                self.send({m: legs((rows[m]["x"], rows[m]["y"]), spread(ow["rally"], i)) + hold_cmds()
                           for i, m in enumerate(ready)}, other)
                w.update(target=None, target_key=None, phase="idle")
                return
        log(f"[{region}] waited {now - w.get('since', now):.0f} s with {len(ready)} fighters and no nest near that they can beat: "
            "the wave disbands and goes home")
        for m in self.members(region, rows):
            if self.s["workers"][m]["role"] in ("rally", "kit", "kitwait"):
                self.s["workers"][m]["role"] = "home"
        w.update(target=None, target_key=None, phase="idle")

    def errors(self, region, rows, w):
        fix = {}
        for m in self.members(region, rows):
            r = rows[m]
            if r["error"] or (not r["doing"] and not r["queued"]):
                rec = self.s["workers"][m]
                rec["errors"] = rec.get("errors", 0) + (1 if r["error"] else 0)
                if r["error"] and walk_failure(r["error"]):
                    rec["walk_errors"] = rec.get("walk_errors", 0) + 1
                    if rec["role"] == "rally" and w.get("phase") == "muster":
                        w["noroute_by"] = sorted(set(w.get("noroute_by") or []) | {m})   # distinct workers
                if r["error"]:
                    log(f"  [{region}] {m}: {r['error'][:80]}")
                if rec["role"] in ("kit", "kitwait") and not r["gun"]:
                    rec["role"] = "kitwait"   # a chest ran dry under it or the way was blocked: shop again
                elif r["gun"] and w.get("rally"):
                    rec["role"] = "rally"
                    fix[m] = legs((r["x"], r["y"]), spread(w["rally"], len(fix)), swerve=rec.get("walk_errors", 0)) + hold_cmds()
                # a blocked walk: the second time a new route (bent a quarter leg), the fourth time home
                if rec.get("walk_errors", 0) >= 4 or rec.get("errors", 0) >= 8:
                    rec["role"] = "home"
        if w.get("phase") == "muster" and len(w.get("noroute_by") or []) >= ROUTE_FAILS:
            # the way to this rally point fails for several workers: an eighth turn around the nest, then skip it
            # (one worker that cannot get through swerves, then goes home: errors() above)
            w["noroute_by"] = []
            w["turn"] = w.get("turn", 0) + 1
            if w["turn"] > TURNS:
                log(f"[{region}] no way to a rally point of ({w['target'][0]:.0f},{w['target'][1]:.0f}) after {TURNS} moves: skipped")
                self.s["nests"][w["target_key"]] = {"x": w["target"][0], "y": w["target"][1], "state": "skip", "at": time.time()}
                w.update(target=None, target_key=None, phase="idle")
                return
            sv = survey(*w["target"], 1.5 * G["join"])
            w["rally"] = list(self.rally_point(tuple(w["target"]), tuple(w.get("toward") or HOME), sv, w["turn"], w.get("safe_extra", 0)))
            log(f"[{region}] repeated no path to the rally point: moved to {w['rally']} (turn {w['turn']})")
            self.regroup(region, rows, w, time.time())
            return
        for m in self.members(region, rows, "kitwait"):
            if m not in fix and w.get("rally") and w.get("mags"):
                cmds = self.rekit(rows[m], w, swerve=self.s["workers"][m].get("walk_errors", 0))
                if cmds:
                    self.s["workers"][m]["role"] = "kit"
                    fix[m] = cmds
                else:   # the plates are not there now: hand in what it took and leave (never wait for plates)
                    self.s["workers"][m]["role"] = "home"
        self.send(fix)

    def rekit(self, r, w, swerve=0):
        """Shopping again for what the worker still lacks (it keeps what it carries)."""
        has_gun = r["gun"] or r["smg"]
        short_mags = max(0, w["mags"] - r["mags"])
        gun_iron = 0 if has_gun else (G["smg"]["iron-plate"] - (2 * min(10, r["gears"])))
        need_iron = max(0, gun_iron + G["mag_iron"] * short_mags - r["iron"])
        need_copper = max(0, (0 if has_gun else G["smg"]["copper-plate"]) - r["copper"])
        here = (r["x"], r["y"])
        self.chest_list(time.time())
        iron = self.pick("iron-plate", need_iron, here) if need_iron else []
        copper = self.pick("copper-plate", need_copper, here, most=1) if need_copper else []
        if iron is None or copper is None:
            self.unpick(iron)
            self.unpick(copper)
            return None
        tok = self.s["tokens"]
        tok["iron-plate"] -= need_iron
        tok["copper-plate"] -= need_copper
        cmds = []
        for taken, item in ((iron, "iron-plate"), (copper, "copper-plate")):
            for c, n in taken:
                cmds += legs(here, c["stand"], swerve=swerve)[:-1] + fetch([(c, n)], item)
                here = tuple(c["stand"])
        if not has_gun:
            if r["gears"] < 10:
                cmds.append({"type": "craft", "recipe": "iron-gear-wheel", "count": 10 - r["gears"]})
            cmds.append({"type": "craft", "recipe": "submachine-gun", "count": 1})
        if short_mags:
            cmds.append({"type": "craft", "recipe": "firearm-magazine", "count": short_mags})
        cmds += [{"type": "arm"}, {"type": "brave"}]
        return cmds + legs(here, spread(w["rally"], int(r["x"]) % 40), swerve=swerve) + hold_cmds()

    def recruit(self, region, rows, w, now):
        if w["phase"] not in ("muster", "attack") or not w.get("rally"):
            return
        have = len(self.members(region, rows))
        want = w["size"] - have
        kitting = sum(1 for rec in self.s["workers"].values() if rec["role"] == "kit")
        # as many kitting at once as the largest wave; per pass, what the crafting time lets one wave take in
        biggest = max([x.get("size", 0) for x in self.s["waves"].values()] + [WAVE_MIN])
        batch = math.ceil(w["size"] * PASS / (G["kit_s"] + w["mags"] * 1.0))
        if want <= 0 or kitting >= biggest or (self.ups is not None and self.ups < UPS_MIN):
            return
        if not self.funding:
            return
        self.funding = False   # until this wave is full, the waves after it do not recruit
        cost = kit_cost(w["mags"])
        tok = self.s["tokens"]
        self.chest_list(now)
        used = set(self.s["workers"]) | set(rows)
        try:
            busy = set(crew.status())
        except Exception:
            busy = set()
        pool = [n for n in HORDE_NAMES if n not in used and n not in busy]
        out = []
        for _ in range(min(want, batch, biggest - kitting)):
            if not pool:
                break
            # the armoury first (the arsenal paid for it), then plates from the assault's own share
            smg = self.pick("submachine-gun", 1, w["rally"], most=1)
            mags = self.pick("firearm-magazine", w["mags"], w["rally"])
            pay = {"iron-plate": (0 if smg else G["smg"]["iron-plate"]) + (0 if mags else G["mag_iron"] * w["mags"]),
                   "copper-plate": 0 if smg else G["smg"]["copper-plate"]}
            if tok["iron-plate"] < pay["iron-plate"] or tok["copper-plate"] < pay["copper-plate"]:
                self.unpick(smg)
                self.unpick(mags)
                break
            gears = None if smg else self.pick("iron-gear-wheel", 10, w["rally"], most=1)
            need_iron = pay["iron-plate"] - (20 if gears else 0)
            iron = self.pick("iron-plate", need_iron, w["rally"]) if need_iron > 0 else []
            copper = self.pick("copper-plate", pay["copper-plate"], w["rally"], most=1) if pay["copper-plate"] else []
            if iron is None or copper is None:
                for t in (smg, mags, gears, iron, copper):
                    self.unpick(t)
                break
            cost = pay
            name = pool.pop(0)
            for k in cost:
                tok[k] -= cost[k]
                self.s["spent"][k] = self.s["spent"].get(k, 0) + cost[k]
            site = {"iron": iron, "copper": copper, "gears": gears, "smg": smg, "mags": mags}
            first = (smg or mags or copper or gears or iron)[0][0]["stand"]
            spot = spread(first, len(out), 1.0)
            out.append({"name": name, "x": spot[0], "y": spot[1], "wave": region,
                        "cmds": kit_cmds(site, w["mags"], spread(w["rally"], have + len(out)), spot)})
            self.s["workers"][name] = {"wave": region, "role": "kit", "since": now}
        if out:
            self.spawn(out)
            log(f"[{region}] {len(out)} recruits kit up ({w['mags']} magazines each); "
                f"wave {have + len(out)}/{w['size']}; tokens iron {tok['iron-plate']:.0f} copper {tok['copper-plate']:.0f}")

    def spawn(self, rows_):
        tpl = H_SPAWN.replace("{%s, %s, %s}", "{" + ", ".join(str(c) for c in COLOR) + "}")
        return batch_lua(tpl, rows_)

    def send(self, orders, wave=None):
        if orders:
            batch_lua(H_ORDER, [[n, cmds, wave] for n, cmds in orders.items()])

    def rearm(self, region, rows, w):
        out = {}
        tok = self.s["tokens"]
        for m in self.members(region, rows):
            rec, r = self.s["workers"][m], rows[m]
            if rec["role"] == "kit" and r["gun"] and r["doing"] == "wait":
                rec["role"] = "rally"
            low, rearm = low_mark(w.get("mags") or G["stack"]), w.get("mags") or G["stack"]
            cost = G["mag_iron"] * rearm
            if rec["role"] == "rearm" and r["doing"] == "wait" and r["mags"] >= low:
                rec["role"] = "rally"
            if rec["role"] in ("rally", "fight") and r["gun"] and r["mags"] < low and r["doing"] in ("wait", ""):
                ready_made = self.pick("firearm-magazine", rearm, (r["x"], r["y"]))
                if ready_made:
                    rec["role"] = "rearm"
                    out[m] = rearm_cmds(ready_made, rearm, spread(w.get("rally") or ready_made[0][0]["stand"], len(out)),
                                        (r["x"], r["y"]), "firearm-magazine")
                    continue
                if tok["iron-plate"] < cost:
                    continue
                chest = self.pick("iron-plate", cost, (r["x"], r["y"]))
                if not chest:
                    continue
                tok["iron-plate"] -= cost
                self.s["spent"]["iron-plate"] = self.s["spent"].get("iron-plate", 0) + cost
                rec["role"] = "rearm"
                out[m] = rearm_cmds(chest, rearm, spread(w.get("rally") or chest[0][0]["stand"], len(out)), (r["x"], r["y"]))
        if out:
            log(f"[{region}] {len(out)} go to rearm")
        self.send(out)

    def attack(self, region, rows, w, ready, now):
        sv = survey(*w["target"], 1.5 * G["join"])
        structs = [{**x, "worm": True} for x in sv["worms"]] + list(sv["spawners"])
        if not structs:
            self.fallen(region, rows, w, now, sv)
            return
        orders = {m: [{"type": "walk", "x": p[0], "y": p[1], "radius": 2}] + hold_cmds()
                  for m, p in slots(structs, ready, w["rally"]).items()}
        for m in ready:
            self.s["workers"][m]["role"] = "fight"
        self.send(orders)
        w.update(phase="attack", attack_at=now, last_kill=now, left=len(structs), fight_deaths=0, fighters=len(ready))
        log(f"[{region}] === WAVE OF {len(ready)} ATTACKS ({w['target'][0]:.0f},{w['target'][1]:.0f}): "
            f"{len(sv['spawners'])} spawners, {len(sv['worms'])} worms, {sum(sv['units'].values())} units ===")
        if len(ready) >= 100 and not self.s.get("first_march"):
            self.s["first_march"] = now
        say(f"{len(ready)}人の部隊が巣に突撃するのだ")

    def fight(self, region, rows, w, now):
        sv = survey(*w["target"], 1.5 * G["join"])
        structs = [{**x, "worm": True} for x in sv["worms"]] + list(sv["spawners"])
        if len(structs) < w.get("left", 0):
            self.s["measured"][0] += w["left"] - len(structs)
            w["kills"] = w.get("kills", 0) + w["left"] - len(structs)
            w["last_kill"] = now
            w["left"] = len(structs)
        if not structs:
            self.fallen(region, rows, w, now, sv)
            return
        fighters = self.members(region, rows, "fight")
        # a stall: no kill in the time a reinforcement needs to come from the depots and back
        stall = 2 * d(w["rally"], (0, 0)) / G["run"] + 60
        if len(fighters) < FALL_BACK * w.get("fighters", w["size"]) or now - w["last_kill"] > stall:
            why = f"{len(fighters)} fighters left" if len(fighters) < FALL_BACK * w.get("fighters", w["size"]) else f"no kill for {stall:.0f} s"
            self.s["measured"][1] += w.get("fight_deaths", 0)
            rec = self.s["nests"].setdefault(w["target_key"], {"x": w["target"][0], "y": w["target"][1]})
            rec["tries"] = rec.get("tries", 0) + 1
            log(f"[{region}] falls back from ({w['target'][0]:.0f},{w['target'][1]:.0f}): {why}; {len(structs)} structures left; "
                f"attempt {rec['tries']}")
            self.send({m: legs((rows[m]["x"], rows[m]["y"]), spread(w["rally"], i)) + hold_cmds() for i, m in enumerate(fighters)})
            for m in fighters:
                self.s["workers"][m]["role"] = "rally"
            # the next try brings what was lost on top, in the share of the nest still standing
            w["phase"] = "muster"
            lost = w.get("fighters", w["size"]) - len(fighters)
            w["size"] = (w["size"] + lost + math.ceil(w["size"] * len(structs) / max(1, w["structures"])))
            return
        # those who arrived and have nothing in range move on to the nearest structure left
        idle = [m for m in fighters if rows[m]["doing"] == "wait"
                and min(d((rows[m]["x"], rows[m]["y"]), xy(s)) for s in structs) > FIRE_REACH]
        if idle:
            self.send({m: [{"type": "walk", "x": p[0], "y": p[1], "radius": 2}] + hold_cmds()
                       for m, p in slots(structs, idle, (rows[idle[0]]["x"], rows[idle[0]]["y"])).items()})
        # reinforcements at the rally point join
        joined = [m for m in self.members(region, rows, "rally") if rows[m]["doing"] == "wait" and rows[m]["gun"]
                  and rows[m]["mags"] >= low_mark(w["mags"]) and d((rows[m]["x"], rows[m]["y"]), w["rally"]) < (w.get("gap") or d(w["rally"], w["target"])) / 2]
        if joined:
            for m in joined:
                self.s["workers"][m]["role"] = "fight"
            self.send({m: [{"type": "walk", "x": p[0], "y": p[1], "radius": 2}] + hold_cmds()
                       for m, p in slots(structs, joined, w["rally"]).items()})

    def fallen(self, region, rows, w, now, sv):
        t = w["target"]
        self.s["measured"][1] += w.get("fight_deaths", 0)
        self.s["nests"][w["target_key"]] = {"x": t[0], "y": t[1], "state": "cleared", "at": now}
        self.s["cleared"].append({"x": t[0], "y": t[1], "at": int(now), "region": region,
                                  "structures": w.get("structures"), "deaths": w.get("fight_deaths", 0),
                                  "evo": round(self.facts["evo"], 4)})
        n = len(self.s["cleared"])
        log(f"=== NEST ({t[0]:.0f}, {t[1]:.0f}) IS DEAD ({region}: {w.get('structures')} structures, "
            f"{w.get('fight_deaths', 0)} workers lost; {n} cleared; evolution {self.facts['evo']:.4f}) ===")
        if not self.s.get("first_kill"):
            self.s["first_kill"] = now
        say(f"巣をひとつ潰したのだ。これで{n}個目なのだ")
        # pick up what lies there (fallen comrades' kits, anything dropped), then the next nest
        litter = hjson(H_LITTER % (t[0], t[1], 1.5 * G["join"]))
        litter = litter if isinstance(litter, list) else []
        fighters = self.members(region, rows, "fight") + self.members(region, rows, "rally")
        jobs = {m: [] for m in fighters}
        for i, (x, y, corpse) in enumerate(litter):
            if not fighters:
                break
            m = min(fighters, key=lambda f: d((rows[f]["x"], rows[f]["y"]), (x, y)) + 30 * len(jobs[f]))
            jobs[m] += [{"type": "walk", "x": x, "y": y, "radius": 1.5}, {"type": "loot"},
                        {"type": "pickup", "x": x, "y": y, "radius": 6}]
        orders = {}
        for m in fighters:
            self.s["workers"][m]["role"] = "rally"
            orders[m] = jobs[m] + [{"type": "pickup", "x": rows[m]["x"], "y": rows[m]["y"], "radius": 8}] + hold_cmds()
        self.send(orders)
        if litter:
            log(f"[{region}] picking up {len(litter)} things in the nest area")
        w.update(target=None, target_key=None, phase="idle")

    def homebound(self, rows):
        """Workers sent home: walk to the return chests, hand everything in, leave."""
        returns = [dp for dp in DEPOTS if dp.get("returns")] or [dp for dp in DEPOTS if "item" not in dp]
        if not returns:
            return
        first = returns[0]
        go, arrived = {}, []
        for m, rec in self.s["workers"].items():
            if m not in rows or rec["role"] not in ("home", "leaving"):
                continue
            r = rows[m]
            if rec["role"] == "leaving" and r["gun"] and not self.s.get("stop") and not rec.get("dropped"):
                # an armed worker on its way home rejoins a mustering wave rather than walk off with its gun
                want = [(wr, ww) for wr, ww in self.s["waves"].items() if ww.get("phase") == "muster" and ww.get("rally")
                        and len(self.members(wr, rows)) < ww.get("size", 0)]
                if want:
                    wr, ww = min(want, key=lambda kv: d((r["x"], r["y"]), kv[1]["rally"]))
                    rec.update(role="rally", wave=wr, sent=time.time())
                    go[m] = legs((r["x"], r["y"]), spread(ww["rally"], len(go))) + hold_cmds()
                    continue
            if rec["role"] == "home":
                rec["role"] = "leaving"
                go[m] = legs((r["x"], r["y"]), first["stand"]) + hold_cmds()
            elif r["doing"] == "wait" and d((r["x"], r["y"]), first["stand"]) < 6:
                arrived.append(m)
            elif r["error"] or (not r["doing"] and not r["queued"]):
                if r["error"] and walk_failure(r["error"]):
                    rec["walk_errors"] = rec.get("walk_errors", 0) + 1
                near = min(d((r["x"], r["y"]), dp["stand"]) for dp in returns)
                if near < 2 * FIRE_REACH or rec.get("walk_errors", 0) >= 4:
                    # the return chests are full or the way is blocked: the director's hand-in (it finds a
                    # chest with room) takes over an idle stranger
                    rec["role"] = "handed"
                    log(f"  {m}: handed to the director's hand-in ({r['error'][:40] or 'idle'})")
                else:
                    go[m] = legs((r["x"], r["y"]), first["stand"], swerve=rec.get("walk_errors", 0)) + hold_cmds()
        self.send(go)
        if arrived:
            rcon.lua(H_DISARM % json.dumps(arrived, ensure_ascii=False))
            cmds = []
            for dp in returns:
                cmds += [{"type": "walk", "x": dp["stand"][0], "y": dp["stand"][1], "radius": 1},
                         {"type": "store", "x": dp["chest"][0], "y": dp["chest"][1], "skip": True}]
            self.send({m: cmds + [{"type": "leave"}] + hold_cmds() for m in arrived})

    def stop(self, rows):
        for m in self.s["workers"]:
            if m in rows and self.s["workers"][m]["role"] not in GONE:
                self.s["workers"][m]["role"] = "home"
        for w in self.s["waves"].values():
            w.update(target=None, target_key=None, phase="idle")
        self.homebound(rows)
        self.save()


def run_horde(first=None):
    for wait in range(1, 1000):   # a server restart: wait for it instead of dying
        try:
            ensure_module()
            break
        except Exception as e:
            log(f"game not reachable ({e!r}); again in {min(60, 5 * wait)} s")
            time.sleep(min(60, 5 * wait))
    try:
        pid = int(PID.read_text())
        if pid != os.getpid():
            os.kill(pid, 0)
            raise SystemExit(f"the assault supervisor runs already (pid {pid})")
    except (OSError, ValueError):
        pass
    PID.write_text(str(os.getpid()))
    h = Horde()
    h.s.pop("stop", None)
    for w in h.s["waves"].values():
        w.pop("need", None)   # computed again with the present rules
        w["rerally"] = True   # ... and the rally point
    if first:
        h.s["first"] = [list(f) for f in first]
        for w in h.s["waves"].values():   # waves with nobody at their rally point take the named nests
            if w.get("phase") != "attack" and not w.get("ready"):
                w.update(target=None, target_key=None, phase="idle")
        log("first: " + " ".join(f"({f[0]:.0f},{f[1]:.0f})" for f in first))
    log(f"horde: standing campaign against every charted nest; regions {', '.join(REGIONS)}; waves of {WAVE_MIN} and more; "
        f"own share {SHARE:.0%} of the plate income; recruiting only while the server keeps {UPS_MIN:.0f} UPS")
    while True:
        try:
            h.facts = facts()
            h.facts["_at"] = time.time()
            h.refresh_targets(force=True)
            break
        except Exception as e:
            log(f"start: {e!r}; again in 15 s")
            time.sleep(15)
    errors = 0
    try:
        while True:
            try:
                if STATE.exists() and json.loads(STATE.read_text(encoding="utf-8")).get("stop"):
                    h.s["stop"] = True
                    log("stop requested: everyone goes home")
                    h.stop(h.observe()["rows"])
                    return
                h.step()
                errors = 0
            except Exception as e:  # a dropped connection, a server restart: try again, never leave the field

                errors += 1
                log(f"pass failed ({e!r}); again in {PASS * errors:.0f} s")
                time.sleep(min(60, PASS * errors))
            time.sleep(PASS)
    finally:
        try:
            if int(PID.read_text()) == os.getpid():
                PID.unlink()
        except (OSError, ValueError):
            pass


def horde_status():
    try:
        s = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("no standing campaign yet (runtime/assault.json missing)")
        return
    alive = False
    try:
        os.kill(int(PID.read_text()), 0)
        alive = True
    except (OSError, ValueError):
        pass
    age = time.time() - s.get("saved", 0)
    print(f"assault supervisor: {'running' if alive else 'NOT running'}; state saved {age:.0f} s ago")
    roles = Counter(rec["role"] for rec in s["workers"].values())
    print(f"workers {len(s['workers'])}: " + ", ".join(f"{k} {v}" for k, v in sorted(roles.items())))
    tok = s.get("tokens") or {}
    print(f"own share: iron {tok.get('iron-plate', 0):.0f}, copper {tok.get('copper-plate', 0):.0f} tokens; "
          f"spent iron {s['spent'].get('iron-plate', 0)}, copper {s['spent'].get('copper-plate', 0)}")
    m = s.get("measured", [0, 0])
    print(f"measured: {m[0]} structures killed for {m[1]} workers lost in fights")
    for region, w in sorted(s["waves"].items()):
        n = sum(1 for rec in s["workers"].values() if rec["wave"] == region)
        tgt = f"({w['target'][0]:.0f},{w['target'][1]:.0f})" if w.get("target") else "-"
        print(f"  {region:3} {w.get('phase', '-'):7} target {tgt:12} size {w.get('size', '-')}, members {n}, "
              f"ready {w.get('ready', '-')}, kills {w.get('kills', 0)}, deaths {w.get('deaths', 0)}")
    h = s.get("history") or []
    if h:
        print("charted nests standing over time: " + "  ".join(
            f"{time.strftime('%H:%M', time.localtime(t))} {n} (evo {e if e is None else round(e, 3)})" for t, n, c, e in h[-8:]))
    print(f"cleared {len(s['cleared'])}: " + "  ".join(f"({c['x']:.0f},{c['y']:.0f})" for c in s["cleared"][-20:]))


def abort():
    ensure_module()
    st = state()
    if not st.get("active"):
        print("no assault is registered")
        return
    call("abort")
    try:
        pid = int(PID.read_text())
        os.kill(pid, 0)
        print(f"abort flagged: the running assault (pid {pid}) withdraws; follow {LOG}")
        return
    except (OSError, ValueError):
        pass
    wrap_up("abort requested")


def main():
    args = sys.argv[1:]
    opts = {}
    rest = []
    it = iter(args)
    for a in it:
        if a in ("--workers", "--from", "--mode", "--reach", "--first", "--deploy"):
            opts[a] = next(it)
        elif a.startswith("--") and "=" in a:
            k, v = a.split("=", 1)
            opts[k] = v
        else:
            rest.append(a)
    mode = opts.get("--mode", "auto")
    workers = int(opts["--workers"]) if "--workers" in opts else None
    origin = tuple(float(v) for v in opts["--from"].split(",")) if "--from" in opts else HOME
    cmd = rest[0] if rest else ""
    if cmd == "load":
        load_module()
        print("loaded")
    elif cmd in ("run", "campaign") and (len(rest) == 1 or "--first" in opts):
        run_horde([tuple(float(v) for v in f.split(",")) for f in opts["--first"].split(";")] if "--first" in opts else None)
    elif cmd == "stop":
        s = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
        s["stop"] = True
        from .paths import write_atomic
        write_atomic(STATE, json.dumps(s, ensure_ascii=False) + "\n")
        print("stop flagged: the supervisor sends everyone home (follow runtime/logs/assault.log)")
    elif cmd == "targets":
        h = Horde()
        h.refresh_targets(force=True)
    elif cmd == "compare" or (cmd in ("plan", "run") and len(rest) == 2 and mode == "heavy"):
        from . import heavy   # tanks (docs/heavy.md); reads with whatever assault module the game has
        ensure_module(reload=False)
        deploy = tuple(float(v) for v in opts["--deploy"].split(",")) if "--deploy" in opts else None
        sys.exit(heavy.cli(cmd, resolve(rest[1]) if len(rest) > 1 else None, origin, workers, deploy))
    elif cmd in ("plan", "run") and len(rest) == 2:
        ensure_module(reload=cmd == "run")
        nest = resolve(rest[1])
        if mode == "auto":
            mode, why = choose(survey(*nest))
            print(f"mode: {mode} ({why})")
            if mode == "none":
                sys.exit(1)
        if mode == "wave":
            workers = workers or 8
            if cmd == "run":
                sys.exit(0 if run_wave(nest, origin, workers) else 1)
            sv = survey(*nest)
            c = centre_of(sv["spawners"] or sv["worms"])
            u = unit(origin[0] - c[0], origin[1] - c[1])
            kits, info, problem = wave_kits(workers, wave_magazines(sv, workers))
            sys.exit(0 if describe_wave(sv, c, (round(c[0] + u[0] * RALLY, 1), round(c[1] + u[1] * RALLY, 1)),
                                        workers, kits, info, problem) else 1)
        grow = not workers
        workers = workers or creep_workers(survey(*nest))
        if cmd == "run":
            sys.exit(0 if run(nest, origin, workers, grow=grow) else 1)
        plan, kits, info, problem = creep_plan(nest, origin, workers, grow=grow)
        sys.exit(0 if describe(plan, kits, info, problem) else 1)
    elif cmd == "watch":
        sys.exit(watch(strike="--strike" in args, as_json="--json" in args, origin=origin))
    elif cmd == "loot" and len(rest) == 2:
        ensure_module(reload=False)
        if "--run" in args:
            sys.exit(0 if run_loot(resolve(rest[1]), origin) else 1)
        sys.exit(0 if describe_loot(loot_plan(resolve(rest[1]), origin)) else 1)
    elif cmd == "abort":
        abort()
    elif cmd == "status" and "--game" in args:
        ensure_module()
        print(json.dumps(state(), ensure_ascii=False, indent=1))
    elif cmd == "status":
        horde_status()
    elif cmd == "next":
        rank()
    elif cmd == "order" and len(rest) >= 2:
        ensure_module(reload=False)
        order_nests(rest[1:])
    else:
        sys.exit(__doc__)
