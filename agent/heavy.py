"""Heavy assault: one nest cleared by tanks (docs/heavy.md).

  bin/assault plan NEST --mode heavy [--workers N] [--from X,Y] [--deploy X,Y]   dry: numbers, kit, route
  bin/assault run  NEST --mode heavy [--workers N] [--from X,Y] [--deploy X,Y]   do it and follow it
  bin/assault compare [NEST]          the candidate weapons against this evolution's enemies
  python3 -m agent.heavy stop         the running heavy assault drives home and ends
  python3 -m agent.heavy recall [X,Y] the drivers of a run that died drive home, pick up, store, leave
  python3 -m agent.heavy tanks X,Y    our tanks standing without a driver around X,Y (one bounded read)
  python3 -m agent.heavy board X,Y [NAME]   test: one driver walks out to the standing tank at X,Y,
                                      gets in, drives 30 tiles and back, gets out and goes home

Each worker first takes its piercing magazines (without MAG_SAFETY times the fight's own use the
run ends there, before anything is crafted), then a tank (one of ours that stands without a driver
near the deploy point, else a made one, else its parts: it is hand-crafted), fuel, repair packs and
poison capsules from the chests, walks under our own cover to the last building on the way, sets
the tank down there, gets in and drives to the rally point. From there the tanks fight
the nest (lua/modules/crew.lua: board, drive, engage, alight): the machine gun on whatever is in
range, a poison capsule on every pack, the nearest spawner or worm approached until it dies. A tank
below RETREAT of its health drives back to the rally point, is mended with repair packs and
goes in again. At the end, however the run ended, every driver that sits in a tank drives it back
and gets out, the tanks are picked up and brought home with the rest, and a tank that could not be
is written to runtime/heavy-tanks.json (the next plan uses it). A waiting driver holds (`hold`):
it is never idle, so the director does not take it home on foot.

Only gameplay: the driver is a character in a vehicle, the gun fires the magazines it was given,
the capsule leaves the inventory, the tank burns its fuel. Nothing is spawned but the workers.
Numbers come from the game (facts()); what is assumed is named in ASSUMED and docs/heavy.md.
"""
import json
import math
import sqlite3
import sys
import time
from collections import Counter

from . import assault as A
from . import crew, rcon, safepath
from .build import DEPOTS, Kit, Stock, refresh_depots
from .paths import ROOT, RUNTIME, write_atomic

NAMES = ["ばんじょう", "ごうりき", "てっしん", "こうてつ", "じゅうぞう", "らいでん"]   # the drivers (no other pool uses these)
MAX_TANKS = 6
SAFETY = 1.3            # ratio: the health a tank may spend before it retreats over the damage on the worst tank
                        # (on top of the worst case the sim already takes and of CROWD)
CROWD = 2.0             # one tank may draw this many times its even share of the nest's fire
RETREAT = 0.35          # share of its health below which a tank drives back to be mended
STANDOFF = 12           # tiles: a tank stops this far from the spawner or worm it attacks
OVERHEAD = 1.5          # ASSUMED: aiming, turret traverse and overkill stretch every kill by this
SWITCH = 0.3            # ASSUMED: seconds lost on every change of target
SPLASH = 1.5            # ASSUMED: a spitter's stream and the acid it leaves, over the stream alone
STREAM_BASE = A.STREAM_BASE   # acid of a stream before its damage_modifier (the API does not show it)
POISON_SECONDS = 20     # wiki (敵 > 投擲武器): a cloud does 320 in all = 8 every 30 ticks for 20 s
POISON_EVERY = 2        # seconds between two capsules of one tank while a pack is near (the throw's cooldown is 0.5)
COVER = 0.6             # ASSUMED: share of the units and worms that stand inside the clouds (radius 11 round the pack)
PACK = 4                # units within throwing range that are worth a capsule
CAPSULES = 20           # poison capsules per tank (taken made, the rest hand-crafted: 3 steel, 3 circuits, 10 coal)
ROLL = 6.0              # tiles a second a tank makes between two targets inside a nest (speed 0.12, turns)
CRUISE = 9.0            # ASSUMED: tiles a second on the way out (speed limit 0.2 = 12, less for turns)
LIMIT = 600             # seconds: a fight the sim has not finished by then is lost
MAGS_MIN, MAGS_MAX = 400, 3000   # magazines one tank carries when the chests have them
MAG_SAFETY = 1.5        # ratio: magazines a tank must have over its share of the fight's own use, or the run does not start
TANK_NEAR = 160         # tiles round the deploy point in which a tank of ours without a driver is used again
PARK_APART = 5.0        # tiles between two tanks set down
REACH = 8.0             # tiles: a tank this near a driver on foot is the one it picks up or gets into
HOLD = 1800             # seconds a driver holds before it counts as idle (the tool orders again long before)
REPAIR = 40             # repair packs per driver
OWN_MAGS = 20           # for the driver's own submachine gun (on foot only)
FUELS = ["rocket-fuel", "solid-fuel", "coal", "wood"]   # the best the chests hold
EXTRA = ["tank", "engine-unit", "piercing-rounds-magazine", "solid-fuel", "rocket-fuel", "repair-pack",
         "advanced-circuit", "poison-capsule", "iron-gear-wheel", "steel-plate", "submachine-gun"]
EXTRA_SHARE = 0.5       # of a chest that only world.db knows (somebody else's buffer): what may be taken
EXTRA_MIN = 20
CONTESTED = ("steel-plate",)
CONTESTED_FULL = 300    # a chest with this many is the one to take from
EXTRA_NEAR = 200        # tiles from the spawn: farther chests are not the base's
STATE = RUNTIME / "heavy.json"
TANKS = RUNTIME / "heavy-tanks.json"    # tanks the last run left standing (the game is asked again by every plan)
LOG = RUNTIME / "logs" / "heavy.log"
VEHICLE_VERSION = 2     # lua/modules/crew.lua VEHICLE_VERSION
MAG = "piercing-rounds-magazine"

ASSUMED = ("kill times x%.1f (aim, traverse, overkill), %.1f s per change of target, spitter acid x%.1f "
           "(pool), poison cloud %d s on %.0f%% of units and worms, one tank draws at most %.0fx its even share of the fire"
           % (OVERHEAD, SWITCH, SPLASH, POISON_SECONDS, COVER * 100, CROWD))

WEAPONS = {   # key: (label, where it sits, gun or entity, ammunition item)
    "mg": ("tank machine gun, piercing", "tank", "tank-machine-gun", "piercing-rounds-magazine"),
    "mg-plain": ("tank machine gun, firearm", "tank", "tank-machine-gun", "firearm-magazine"),
    "cannon": ("tank cannon, cannon shell", "tank", "tank-cannon", "cannon-shell"),
    "smg": ("submachine gun, piercing (on foot)", "gun", "submachine-gun", "piercing-rounds-magazine"),
    "gun-turret": ("gun turret, piercing", "turret", "gun-turret", "piercing-rounds-magazine"),
    "laser-turret": ("laser turret", "turret", "laser-turret", None),
    "pld": ("personal laser defence (one module)", "equip", "personal-laser-defense-equipment", None),
}

H_FACTS = r'''
local f = game.forces.player
local out = {bonus = {}, speed = {}, turret = {}, ammo = {}, gun = {}, ent = {}, enabled = {}, equip = {}, fuel = {}, throw = {}}
for _, c in pairs({"bullet", "cannon-shell", "laser", "grenade", "flamethrower"}) do
  out.bonus[c], out.speed[c] = f.get_ammo_damage_modifier(c), f.get_gun_speed_modifier(c)
end
for _, t in pairs({"gun-turret", "laser-turret"}) do out.turret[t] = f.get_turret_attack_modifier(t) end
local depth = 0
local function dmgs(action, acc)
  if type(action) ~= "table" or depth > 6 then return end
  depth = depth + 1
  for _, a in pairs(action) do
    for _, d in pairs(a.action_delivery or {}) do
      for _, list in pairs({d.target_effects or {}, d.source_effects or {}}) do
        for _, e in pairs(list) do
          if e.type == "damage" then acc[#acc + 1] = {e.damage.amount, e.damage.type, a.radius or 0}
          elseif e.action then dmgs(e.action, acc) end   -- a nested result (the API gives it no type)
        end
      end
      local pn = d.projectile or d.stream or d.beam
      local p = pn and prototypes.entity[pn]
      if p then
        local ok, ar = pcall(function() return p.attack_result end)
        if ok and ar then dmgs(ar, acc) end
      end
    end
  end
  depth = depth - 1
end
for _, a in pairs({"piercing-rounds-magazine", "firearm-magazine", "cannon-shell", "explosive-cannon-shell"}) do
  local p = prototypes.item[a]
  local acc = {}
  dmgs(p.get_ammo_type().action, acc)
  out.ammo[a] = {cat = p.ammo_category.name, dmg = acc, stack = p.stack_size, range_mod = p.get_ammo_type().range_modifier}
end
for _, g in pairs({"tank-cannon", "tank-machine-gun", "submachine-gun"}) do
  local a = prototypes.item[g].attack_parameters
  out.gun[g] = {range = a.range, min = a.min_range, cooldown = a.cooldown, mod = a.damage_modifier}
end
for _, n in pairs({"tank", "laser-turret", "gun-turret"}) do
  local p = prototypes.entity[n]
  local r = {}
  for k, v in pairs(p.resistances or {}) do r[k] = {v.decrease, v.percent} end
  local row = {hp = p.get_max_health(), res = r}
  local a = p.attack_parameters
  if a and p.type ~= "car" then
    local acc = {}
    if a.ammo_type then dmgs(a.ammo_type.action, acc) end
    row.range, row.cooldown, row.mod, row.dmg = a.range, a.cooldown, a.damage_modifier, acc
  end
  if p.type == "car" then
    row.box = {p.collision_box.right_bottom.x, p.collision_box.right_bottom.y}
    row.watts = p.get_max_energy_usage() * 60
    row.grid = p.grid_prototype and {p.grid_prototype.width, p.grid_prototype.height} or nil
  end
  out.ent[n] = row
end
do
  local p = prototypes.equipment["personal-laser-defense-equipment"]
  local a = p.attack_parameters
  local acc = {}
  dmgs(a.ammo_type.action, acc)
  out.equip[p.name] = {range = a.range, cooldown = a.cooldown, mod = a.damage_modifier, dmg = acc}
end
for _, a in pairs({"rocket-fuel", "solid-fuel", "coal", "wood"}) do out.fuel[a] = prototypes.item[a].fuel_value end
for _, a in pairs({"tank", "cannon-shell", "explosive-cannon-shell", "poison-capsule", "piercing-rounds-magazine",
                   "repair-pack", "laser-turret", "personal-laser-defense-equipment", "power-armor"}) do
  out.enabled[a] = f.recipes[a] and f.recipes[a].enabled or false
end
do
  local ap = prototypes.item["poison-capsule"].capsule_action.attack_parameters
  local cloud = prototypes.entity["poison-cloud"]
  local acc = {}
  dmgs(cloud.attack_result, acc)
  out.throw["poison-capsule"] = {range = ap.range, cooldown = ap.cooldown, dmg = acc, every = cloud.action_cooldown}
end
out.pack_hp = prototypes.item["repair-pack"].get_durability()
rcon.print(helpers.table_to_json(out))
'''

_F = {}


def facts():
    """The numbers of this mode, read once per process: research bonuses, guns, ammunition, the
    tank, and (under "cf") everything agent.assault.creep_facts reads about the enemy."""
    if not _F:
        f = json.loads(rcon.lua(H_FACTS).strip())
        f["cf"] = A.creep_facts()
        _F.update(f)
    return _F


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# --- damage --------------------------------------------------------------------------------

def resisted(amount, res):
    """One hit of `amount` through a resistance (flat decrease, percent), the game's rule: the flat
    part never takes a hit below 1 / (decrease - amount + 2)."""
    dec, pct = (res[0], res[1]) if res else (0.0, 0.0)
    left = amount - dec if amount - dec >= 1 else 1.0 / (dec - amount + 2)
    return left * (1 - pct)


def _hits(rows):
    return [(r[0], r[1]) for r in rows or [] if isinstance(r, list) and isinstance(r[0], (int, float))]


def weapon(f, key):
    """{label, range, rate (shots a second), hits [(damage with research, type)]} of WEAPONS[key]."""
    label, kind, name, ammo = WEAPONS[key]
    if kind in ("tank", "gun"):
        g, a = f["gun"][name], f["ammo"][ammo]
        bonus, speed = f["bonus"][a["cat"]], f["speed"][a["cat"]]
        hits = [(amt * (1 + bonus) * (g.get("mod") or 1), kind_) for amt, kind_ in _hits(a["dmg"])]
        return {"label": label, "range": g["range"] * (a.get("range_mod") or 1), "rate": 60 / g["cooldown"] * (1 + speed),
                "hits": hits, "ammo": ammo}
    if kind == "turret" and ammo:
        a, cf = f["ammo"][ammo], f["cf"]
        bonus = f["bonus"][a["cat"]] + f["turret"][name]
        return {"label": label, "range": f["ent"][name].get("range") or 18,
                "rate": A.turret_rate(cf), "hits": [(amt * (1 + bonus), k) for amt, k in _hits(a["dmg"])], "ammo": ammo}
    e = f["ent"][name] if kind == "turret" else f["equip"][name]
    bonus, speed = f["bonus"]["laser"] + (f["turret"].get(name, 0) if kind == "turret" else 0), f["speed"]["laser"]
    return {"label": label, "range": e["range"], "rate": 60 / e["cooldown"] * (1 + speed),
            "hits": [(amt * (e.get("mod") or 1) * (1 + bonus), k) for amt, k in _hits(e["dmg"])], "ammo": None}


def shot(f, w, target):
    """Damage of one shot of weapon `w` on `target` through its resistances."""
    res = (f["cf"].get("allres") or {}).get(target) or {}
    return sum(resisted(amt, res.get(kind)) for amt, kind in w["hits"])


def dps(f, w, target):
    return shot(f, w, target) * w["rate"]


def kill_seconds(f, w, target, hp=None, heal=0.0):
    hp = hp if hp is not None else f["cf"]["hp"].get(target, 100)
    rate = dps(f, w, target) - heal
    return hp / rate if rate > 0 else math.inf


def unit_on_tank(f, name):
    """Damage a second of one unit on a tank: the prototype's attack through the tank's
    resistances; a spitter's stream is STREAM_BASE x its damage_modifier, times SPLASH for the acid
    it leaves under a tank that stands."""
    u = (f["cf"].get("units") or {}).get(name)
    if not u:
        return 0.0
    res = f["ent"]["tank"]["res"]
    dmg = A._list(u.get("damage"))
    if dmg:
        per = sum(resisted(a, res.get(k)) for a, k in dmg)
    else:
        per = resisted(STREAM_BASE * (u.get("mod") or 1), res.get("acid")) * SPLASH
    return per * 60 / u["cooldown"]


def worm_on_tank(f, name):
    """A worm's acid on a tank: the measured fire on a bare turret (assault.worm_dps) less the
    tank's acid percent."""
    r = f["ent"]["tank"]["res"].get("acid") or [0, 0]
    return A.worm_dps(f["cf"], name) * (1 - r[1])


def melee(f, name):
    u = (f["cf"].get("units") or {}).get(name) or {}
    return (u.get("range") or 1) < A.MELEE


def tank_room(f, name):
    """Biters of this size that fit round one tank (the ring at their attack range off its box)."""
    u = (f["cf"].get("units") or {}).get(name) or {}
    r = u.get("radius") or 0.4
    bx, by = f["ent"]["tank"].get("box") or (0.9, 1.3)
    return max(1, int((4 * (bx + by) + 2 * math.pi * ((u.get("range") or 1) + r)) / (2 * r)))


def poison_dps(f):
    t = f["throw"].get("poison-capsule") or {}
    per = sum(a for a, _ in _hits(t.get("dmg")))
    return per * 60 / (t.get("every") or 30)


def breathes(name):
    """A poison cloud harms what breathes: units and worms, not spawners."""
    return not name.endswith("spawner")


# --- the fight, step by step ------------------------------------------------------------------

def tour(points, start):
    """Nearest-neighbour order of `points` from `start` and the hop to each: [(index, tiles)]."""
    left, at, out = list(range(len(points))), start, []
    while left:
        i = min(left, key=lambda k: math.dist(at, points[k]))
        out.append((i, math.dist(at, points[i])))
        at = points[i]
        left.remove(i)
    return out


def fight(f, sv, tanks, capsules=0, key="mg", dt=0.1):
    """The fight of `tanks` tanks against the surveyed nest, in steps of dt seconds, worst case in
    what it meets: every unit of the survey attacks from the first second, every worm fires until
    it is dead, every spawner makes a unit per spawn time until it is dead. Each tank kills one
    target at a time (the most fire removed per second of killing first, then worms, then
    spawners in the order of a nearest-neighbour tour, driving the hops between them at ROLL);
    `capsules` poison capsules per tank, one every POISON_EVERY seconds while PACK units live.
    Returns {ok, seconds, damage (on all tanks), worst (on the tank that draws CROWD shares),
    magazines (all tanks), capsules (thrown), spawned, left}."""
    cf, evo = f["cf"], sv["evolution"]
    w = weapon(f, key)
    units = [[n, float(cf["hp"].get(n, 100))] for n, k in sorted(sv["units"].items()) for _ in range(int(k))]
    worms = [[x["name"], float(x.get("hp") or cf["hp"].get(x["name"], 200)), A.xy(x)] for x in sv["worms"]]
    spawners = [[A.spawner_name(s), float(s.get("hp") or 350), A.xy(s), 0.0] for s in sv["spawners"]]
    structs = worms + spawners
    c = A.centre_of(sv["spawners"] or sv["worms"])
    start = (c[0], c[1] - 40)
    order = []
    for i, hop in tour([s[2] for s in structs], start):
        structs[i].append(hop)                               # the same rows: a hit on one is a hit on the nest
        order.append(structs[i])
    order.sort(key=lambda s: s[0].endswith("spawner"))          # worms first, the tour's order within
    mixes = {s[0]: sorted(A.spawner_mix(cf, s[0], evo).items()) for s in spawners}
    made = Counter()
    heal = {n: (cf.get("spawner") or {}).get(n, {}).get("heal", 0.0) for n in mixes}
    clouds, next_throw, thrown, pdps = [], [0.0] * tanks, 0, poison_dps(f)
    target, wait = [None] * tanks, [0.0] * tanks
    t = damage = bullets = 0.0
    spawned = 0

    def value(u):
        return unit_on_tank(f, u[0]) / max(1e-6, u[1] / max(1e-6, dps(f, w, u[0])) * OVERHEAD + SWITCH)

    while t < LIMIT and (any(s[1] > 0 for s in structs)):
        for s in spawners:                                   # the spawners make units
            if s[1] <= 0:
                continue
            s[3] += dt / A.spawn_seconds(cf, s[0], evo)
            s[1] = min(s[1] + heal[s[0]] * dt, float(cf["hp"].get(s[0], 350)) * 10)
            while s[3] >= 1:
                s[3] -= 1
                mix = mixes[s[0]]
                total = sum(made[(s[0], n)] for n, _ in mix) + 1
                name = max(mix, key=lambda m: m[1] * total - made[(s[0], m[0])])[0]
                made[(s[0], name)] += 1
                units.append([name, float(cf["hp"].get(name, 100))])
                spawned += 1
        live = [u for u in units if u[1] > 0]
        biters = sorted((unit_on_tank(f, u[0]) for u in live if melee(f, u[0])), reverse=True)
        room = tanks * max([tank_room(f, u[0]) for u in live if melee(f, u[0])] or [1])
        damage += dt * (sum(biters[:room]) + sum(unit_on_tank(f, u[0]) for u in live if not melee(f, u[0]))
                        + sum(worm_on_tank(f, s[0]) for s in worms if s[1] > 0))
        clouds = [e for e in clouds if e > t]                # poison on everything that breathes
        if capsules:
            for k in range(tanks):
                if t >= next_throw[k] and thrown < capsules * tanks and len(live) >= PACK:
                    clouds.append(t + POISON_SECONDS)
                    next_throw[k], thrown = t + POISON_EVERY, thrown + 1
            if clouds:
                for u in live:
                    u[1] -= pdps * COVER * len(clouds) * dt
                for s in worms:
                    if s[1] > 0:
                        s[1] -= pdps * COVER * len(clouds) * dt
        taken = {id(x) for x in target if x is not None and x[1] > 0}
        for k in range(tanks):                               # the guns
            if wait[k] > 0:
                wait[k] -= dt
                continue
            cur = target[k]
            if cur is None or cur[1] <= 0:
                free = [u for u in live if u[1] > 0 and id(u) not in taken]
                if free:
                    cur, wait[k] = max(free, key=value), SWITCH
                else:
                    nxt = next((s for s in order if s[1] > 0 and id(s) not in taken), None) \
                        or next((s for s in order if s[1] > 0), None)
                    if nxt is None:
                        continue
                    cur, wait[k] = nxt, SWITCH + max(0.0, nxt[-1] - w["range"] + STANDOFF) / ROLL
                    nxt[-1] = 0.0                            # the way there is driven once
                target[k] = cur
                taken.add(id(cur))
                continue
            if len(cur) > 2 and any(u[1] > 0 and id(u) not in taken for u in live):
                target[k] = None                             # a unit came: it is shot before the building
                continue
            cur[1] -= dps(f, w, cur[0]) / OVERHEAD * dt
            bullets += w["rate"] * dt
        t += dt
    left = sum(1 for s in structs if s[1] > 0)
    share = min(1.0, CROWD / tanks)
    return {"ok": left == 0, "seconds": round(t, 1), "damage": round(damage), "worst": round(damage * share),
            "magazines": math.ceil(bullets / 10), "capsules": thrown, "spawned": spawned, "left": left,
            "tanks": tanks, "weapon": key}


def enough(f, r):
    """The plan's rule: the nest dies and the worst tank keeps RETREAT of its health with SAFETY."""
    return r["ok"] and f["ent"]["tank"]["hp"] * (1 - RETREAT) >= r["worst"] * SAFETY


def size(f, sv, capsules, most=MAX_TANKS, least=1):
    """The fewest tanks whose fight is `enough`: (tanks, result); the largest tried when none is."""
    r = None
    for n in range(least, most + 1):
        r = fight(f, sv, n, capsules)
        if enough(f, r):
            break
    return r["tanks"], r


def magazines_each(r):
    """Magazines one tank carries: its share of the sim's, twice (a second round after a retreat)."""
    stacks = math.ceil(2 * r["magazines"] / r["tanks"] / 100)
    return int(min(MAGS_MAX, max(MAGS_MIN, stacks * 100)))


def fuel_each(f, fuel, tiles, seconds):
    """Pieces of `fuel` for the trip out and back and the fight, at full power, twice over."""
    burn = (2 * tiles / CRUISE + seconds) * f["ent"]["tank"]["watts"]
    return max(20, math.ceil(2 * burn / f["fuel"][fuel]))


# --- compare ----------------------------------------------------------------------------------

TARGETS = ["big-biter", "big-spitter", "biter-spawner", "medium-worm-turret", "big-worm-turret"]


def compare_rows(f, spawner_hp=None):
    """[(label, range, {target: (dps, seconds to kill)})] for every weapon in WEAPONS."""
    cf, rows = f["cf"], []
    for key in WEAPONS:
        try:
            w = weapon(f, key)
        except (KeyError, TypeError):
            continue
        cells = {}
        for t in TARGETS:
            hp = spawner_hp if t.endswith("spawner") and spawner_hp else cf["hp"].get(t, 0)
            heal = (cf.get("spawner") or {}).get(t, {}).get("heal", 0.0)
            cells[t] = (dps(f, w, t), kill_seconds(f, w, t, hp, heal))
        rows.append((w["label"], w["range"], cells))
    return rows


def costs():
    """Ingredients of the candidates' items from world.db (no game call): {item: text}."""
    out = {}
    try:
        from .world import DB
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        for item in ("tank", "cannon-shell", "piercing-rounds-magazine", "poison-capsule", "laser-turret",
                     "power-armor", "personal-laser-defense-equipment", "energy-shield-mk2-equipment"):
            rows = db.execute("select item, amount from ingredient where recipe = ?", (item,)).fetchall()
            out[item] = ", ".join(f"{a:g} {i}" for i, a in rows)
        db.close()
    except Exception:
        pass
    return out


def describe_compare(f, sv=None):
    cf = f["cf"]
    hp = sv["spawners"][0]["hp"] if sv and sv["spawners"] else None
    print("weapon                                range   " + "  ".join(f"{t.replace('-turret', '')[:13]:>13}" for t in TARGETS))
    for label, rng, cells in compare_rows(f, hp):
        print(f"{label:<37} {rng:5.1f}   " + "  ".join(
            f"{cells[t][0]:6.0f}/{cells[t][1]:5.1f}s" if cells[t][1] < 1e6 else f"{cells[t][0]:6.0f}/   -- " for t in TARGETS))
    print("  (damage a second / seconds to kill one; spawner at this evolution "
          f"{hp or cf['hp'].get('biter-spawner')} HP; research in the numbers)")
    rg = cf.get("range") or {}
    print("enemy reach: " + ", ".join(f"{n.replace('-turret', '')} {rg[n]:g}" for n in sorted(rg, key=rg.get) if "worm" in n)
          + "; " + ", ".join(f"{n} {u['range']:g}" for n, u in sorted((cf.get('units') or {}).items()) if "spitter" in n))
    tank = f["ent"]["tank"]
    print(f"on a tank ({tank['hp']} HP): " + ", ".join(
        f"{n} {unit_on_tank(f, n):.1f}/s" for n in ("medium-biter", "big-biter", "medium-spitter", "big-spitter"))
        + ", " + ", ".join(f"{n.replace('-turret', '')} {worm_on_tank(f, n):.1f}/s" for n in ("small-worm-turret", "medium-worm-turret", "big-worm-turret")))
    cf2 = dict(cf, worn="power-armor")
    print(f"on a worker in power armour ({cf['worker_hp']} HP): " + ", ".join(
        f"{n} {A.unit_on_worker(cf2, n):.1f}/s" for n in ("big-biter", "big-spitter"))
        + f", medium worm {A.worm_on_worker(cf2, 'medium-worm-turret'):.1f}/s")
    for item, text in costs().items():
        print(f"  cost {item}: {text}  [{'researched' if f['enabled'].get(item, True) else 'NOT researched'}]")


# --- stock --------------------------------------------------------------------------------------

H_STOCK = r'''
local p = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local out = {stock = {}, recipes = {}}
for i, c in ipairs(p.chests) do
  local chest = s.find_entities_filtered{position = c, type = {"container", "logistic-container"}, limit = 1}[1]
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
'''
KIT_ITEMS = ["tank", "piercing-rounds-magazine", "repair-pack", "poison-capsule", "submachine-gun"] + FUELS
MADE = ("piercing-rounds-magazine", "repair-pack", "submachine-gun")   # taken made, never crafted for a tank


def extra_chests(known):
    """Chests only world.db knows that hold an EXTRA item (the mall's buffers, the ammunition
    store): [{chest, stand, extra: True}], the fullest first, at most 6 per item. No game call."""
    try:
        from .world import DB
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        marks = ",".join("?" * len(EXTRA))
        rows = db.execute(f"select x, y, item, count from stock where holder like '%chest%' and item in ({marks}) "
                          f"and count >= ? order by count desc", (*EXTRA, EXTRA_MIN)).fetchall()
        db.close()
    except Exception:
        return []
    out, per, seen = [], Counter(), {tuple(k) for k in known}
    for x, y, item, _ in rows:
        # Only chests in the base, and no magazines: a far chest with magazines is a turret
        # post's own supply (2026-12-21: a driver walked 430 tiles to the north-west plant's
        # guard chest for them and was killed on the way).
        if (x, y) in seen or per[item] >= 6 or item == "piercing-rounds-magazine" \
                or math.dist((x, y), A.SPAWN) > EXTRA_NEAR:
            continue
        per[item] += 1
        seen.add((x, y))
        out.append({"chest": [x, y], "stand": [x, y], "extra": True})
    return out


def reserve_chests():
    """The assault's own chests (config/arsenal.json "reserve": [{chest, stand}]), which the
    ammunition haulers do not draw from (docs/heavy.md, 弾の備蓄). None until the operator sets one."""
    try:
        rows = json.loads((ROOT / "config" / "arsenal.json").read_text(encoding="utf-8")).get("reserve") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [{"chest": list(r["chest"]), "stand": list(r.get("stand") or r["chest"]), "reserve": True}
            for r in rows if isinstance(r, dict) and r.get("chest")]


def stock_info():
    """(info for agent.build.Stock, the chests in its order): the assault's reserve, the depots, the
    armoury, then the chests only world.db knows, of which EXTRA_SHARE may be taken. One bounded
    read of the game."""
    refresh_depots()
    chests = reserve_chests()
    seen = {tuple(c["chest"]) for c in chests}
    # Each chest once: an armoury chest that is also a depot was counted twice, and two drivers
    # were sent for the same magazines (2026-12-21: "has 7 of 103" four seconds after the start).
    for c in list(DEPOTS) + A.armoury_chests():
        if tuple(c["chest"]) not in seen:
            seen.add(tuple(c["chest"]))
            chests.append(c)
    chests += extra_chests([c["chest"] for c in chests])
    info = A.build_json(H_STOCK % json.dumps({"chests": [c["chest"] for c in chests], "items": KIT_ITEMS}))
    info["stock"] = A._list(info["stock"])
    for i, c in enumerate(chests):
        row = info["stock"][i] if i < len(info["stock"]) and isinstance(info["stock"][i], dict) else {}
        if c.get("extra"):
            row = {k: int(v * EXTRA_SHARE) for k, v in row.items()}
        for item, keep in A.FLOORS.get(tuple(c["chest"]), {}).items():
            if item in row:
                row[item] = max(0, row[item] - keep)
        if i < len(info["stock"]):
            info["stock"][i] = row
    # A chest the crafters empty all day (the small steel depot) is not counted when a full one
    # stands: the plan's steel was gone before the driver reached it, three starts in a row.
    rows = [r for r in info["stock"] if isinstance(r, dict)]
    for item in CONTESTED:
        if any(r.get(item, 0) >= CONTESTED_FULL for r in rows):
            for r in rows:
                if 0 < r.get(item, 0) < CONTESTED_FULL:
                    r[item] = 0
    return info, chests


def pick_fuel(have):
    return next((x for x in FUELS if have.get(x, 0) > 0), None)


def need_each(result):
    """Magazines one tank must have before the run starts: its share of the fight's own use
    (fight()) times MAG_SAFETY."""
    return math.ceil(MAG_SAFETY * result["magazines"] / result["tanks"])


def carry(have, tanks, need, full, standing=()):
    """Magazines for each tank from `have` in the chests: (per-tank counts, magazines missing).
    Every tank must get `need` (less what a standing tank still holds); what the chests hold beyond
    that is shared out up to `full` each. OWN_MAGS per driver for its own gun come on top."""
    held = [int(standing[k].get("rounds") or 0) if k < len(standing) else 0 for k in range(tanks)]
    least = [max(0, need - h) for h in held]
    short = sum(least) + OWN_MAGS * tanks - have
    if short > 0:
        return least, short
    more = (-short) // tanks
    return [n + max(0, min(more, full - h - n)) for n, h in zip(least, held)], 0


def kits_for(info, tanks, mags, fuel, fuel_n, capsules, standing=()):
    """One Kit per driver: a tank (made, or hand-crafted from the chests' parts; none for the first
    len(standing) drivers, who get into a tank that stands already), `mags` piercing magazines (a
    number, or one per driver), fuel, repair packs, capsules, a submachine gun with OWN_MAGS.
    The magazines are reserved first. (kits, problem)."""
    stock, kits = Stock(info), []
    each = list(mags) if isinstance(mags, (list, tuple)) else [mags] * tanks
    for k in range(tanks):
        kit = Kit(stock)
        wanted = [({"item": MAG}, each[k] + OWN_MAGS)]
        if k >= len(standing):
            wanted.append(({"item": "tank"}, 1))
        wanted += [({"item": "repair-pack"}, REPAIR), ({"item": "submachine-gun"}, 1)]
        if fuel:
            wanted.append(({"item": fuel}, fuel_n))
        if capsules:
            wanted.append(({"item": "poison-capsule"}, capsules))
        for ent, n in wanted:
            problem = kit._obtain(ent["item"], n, True)
            if problem:
                return kits, f"driver {len(kits) + 1}: {problem}"
            kit.need[ent["item"]] += n
        short = [f"{n} {r}" for r, n in kit.crafts.items() if r in MADE or r in FUELS]
        if short:
            return kits, f"driver {len(kits) + 1}: the chests lack made {', '.join(short)}"
        kits.append(kit)
    return kits, None


def take_cmds(kit, chests, only=None, without=()):
    """Walk to each chest of the kit and take from it: the items `only`, or all but `without`."""
    cmds, at = [], None
    for (i, item), n in sorted(kit.takes.items()):
        if (only is not None and item not in only) or item in without:
            continue
        (cx, cy), stand = chests[i]["chest"], chests[i]["stand"]
        if stand != at:
            at = stand
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 1.5 if chests[i].get("extra") else 1})
        # The magazines' chests are shared with the ammunition haulers, who empty them between the
        # plan and the take: each take brings what is there and `need` (ammo_cmds) judges the sum.
        cmds.append({"type": "take", "x": cx, "y": cy, "item": item, "count": n, "need": item not in (MAG, "repair-pack")})   # repair packs: what is there (the sentinel's menders share them)
    return cmds


def ammo_cmds(kit, chests, need):
    """The first thing a driver does: its magazines, and the check that it carries `need` of them
    (lua: need). Fewer ends its queue there, with the number missing, before any part is taken or
    crafted: a tank without rounds reached the rally point twice on 2026-12-21."""
    return take_cmds(kit, chests, only=(MAG,)) + ([{"type": "need", "item": MAG, "count": need}] if need > 0 else [])


def rest_cmds(kit, chests):
    """Everything else of the kit: the other takes, the crafts, the driver's own gun loaded."""
    return take_cmds(kit, chests, without=(MAG,)) + \
        [{"type": "craft", "recipe": recipe, "count": runs} for recipe, runs in kit.ordered_crafts()] + [{"type": "arm"}]


def kit_cmds(kit, chests, need=0):
    """The whole shopping of one driver, magazines first."""
    return ammo_cmds(kit, chests, need) + rest_cmds(kit, chests)


# --- ground -------------------------------------------------------------------------------------

H_LINE = r'''
local p = helpers.json_to_table([==[
%s]==])
local s = game.surfaces[1]
local out = {}
for i, q in ipairs(p.points) do
  -- our buildings: not a worker, a vehicle, a robot or a ghost passing by
  out[i] = {ours = s.count_entities_filtered{force = "player", position = q, radius = 10, limit = 1, invert = true,
              type = {"character", "car", "construction-robot", "logistic-robot", "combat-robot", "entity-ghost",
                      "tile-ghost", "character-corpse", "corpse"}} > 0,
            free = s.can_place_entity{name = "tank", position = q, force = "player"},
            walk = s.find_non_colliding_position("character", q, 1.5, 0.5) ~= nil,
            near = s.find_nearest_enemy{position = q, max_distance = 40, force = "player"} ~= nil}
end
rcon.print(helpers.table_to_json(out))
'''
LINE_STEP = 8


def line_points(a, b, step=LINE_STEP):
    n = max(1, int(math.dist(a, b) // step))
    return [(round(a[0] + (b[0] - a[0]) * k / n, 1), round(a[1] + (b[1] - a[1]) * k / n, 1)) for k in range(n + 1)]


def pick_deploy(points, rows, tanks):
    """Where the tanks are set down: beyond the last of our buildings on the line (so no tank
    drives through the factory and no worker walks far from cover), on ground that takes a tank
    with no enemy within 40 tiles. (index, problem)."""
    last = max((i for i, r in enumerate(rows) if r.get("ours")), default=0)
    for i in range(min(last + 2, len(rows) - 1), len(rows)):
        if rows[i].get("free") and not rows[i].get("near") and not rows[i].get("ours"):
            return i, None
    for i in range(len(rows) - 1, -1, -1):   # our buildings reach the rally: the free spot nearest the nest among them
        if rows[i].get("free") and not rows[i].get("near"):
            return i, None
    return None, "no free, quiet ground for the tanks beyond our last building on the line (give --deploy X,Y)"


H_TANKS = r'''
local p = helpers.json_to_table([==[
%s]==])
local out = {}
for _, c in pairs(game.surfaces[1].find_entities_filtered{name = "tank", force = "player",
    area = {{p.box[1], p.box[2]}, {p.box[3], p.box[4]}}, limit = 60}) do
  local fuel, ammo = c.get_fuel_inventory(), c.get_inventory(defines.inventory.car_ammo)
  out[#out + 1] = {x = c.position.x, y = c.position.y, hp = math.floor(c.health), driver = c.get_driver() ~= nil,
    fuel = fuel and fuel.get_item_count() or 0, rounds = ammo and ammo.get_item_count(p.ammo) or 0}
end
rcon.print(helpers.table_to_json(out))
'''


def box_of(points, margin):
    xs, ys = [q[0] for q in points], [q[1] for q in points]
    return [math.floor(min(xs) - margin), math.floor(min(ys) - margin), math.ceil(max(xs) + margin), math.ceil(max(ys) + margin)]


def standing(points, margin=TANK_NEAR):
    """Our tanks in the box round `points` (one bounded read, at most 60): [{x, y, hp, driver,
    fuel, rounds}]. The game is the record of where tanks stand; no file is trusted for it."""
    box = box_of(points, margin)
    if box[2] - box[0] > 1500 or box[3] - box[1] > 1500:
        raise RuntimeError(f"standing(): the box {box} is too large for one read")
    return A._list(A.build_json(H_TANKS % json.dumps({"box": box, "ammo": MAG})))


def reusable(tanks, deploy, n):
    """The n tanks without a driver nearest the deploy point, nearest first."""
    free = [t for t in tanks if not t.get("driver")]
    return sorted(free, key=lambda t: math.dist((t["x"], t["y"]), deploy))[:n]


def stand_of(park, u):
    """Where a driver stands to set its tank down at `park`: 3 tiles on the home side (the walk
    there has a radius of 1.5; board then walks at the tank itself)."""
    return (round(park[0] + u[0] * 3, 1), round(park[1] + u[1] * 3, 1))


def park_candidates(deploy, rally, u, n):
    """Places for n new tanks: a row across the way at the deploy point and one 8 tiles behind it
    (on the home side), wider than needed, the nearest to the deploy point first."""
    cands = spots(deploy, rally, n + 4) + spots((deploy[0] + u[0] * 8, deploy[1] + u[1] * 8), rally, n + 4)
    return sorted(cands, key=lambda q: math.dist(q, deploy))


def pick_parks(cands, park_rows, stand_rows, n, taken=()):
    """The first n candidates on which a tank can be set down (free, no enemy within 40 tiles),
    whose stand a worker can walk to, PARK_APART from each other and from `taken` (tanks that
    stand already). (parks, problem)."""
    out = []
    for q, pr, sr in zip(cands, park_rows, stand_rows):
        if len(out) == n:
            break
        if pr.get("free") and not pr.get("near") and sr.get("walk") \
                and all(math.dist(q, o) >= PARK_APART for o in list(out) + list(taken)):
            out.append(q)
    if len(out) < n:
        return out, (f"only {len(out)} of {n} tanks can be set down round {cands[0] if cands else '?'} "
                     f"(ground not free, the stand beside it not walkable, or an enemy within 40 tiles; give --deploy X,Y)")
    return out, None


def spots(point, toward, n, gap=6.0):
    """n places side by side at `point`, across the direction `toward`."""
    u = A.unit(toward[0] - point[0], toward[1] - point[1])
    return [(round(point[0] - u[1] * (k - (n - 1) / 2) * gap, 1), round(point[1] + u[0] * (k - (n - 1) / 2) * gap, 1))
            for k in range(n)]


def route(a, b, nest):
    """Waypoints from a to b round every other known nest (agent/safepath.py)."""
    nests = [n for n in safepath.load() if math.dist(n[:2], nest) > 70]
    return safepath.detour(tuple(a), tuple(b), nests)


# --- the plan -----------------------------------------------------------------------------------

def draft(nest, origin, tanks=None, deploy=None, probe=True):
    """Survey the nest and plan the heavy assault. Returns the plan (dict) with "problems"."""
    f = facts()
    sv = A.survey(*nest)
    plan = {"nest": nest, "sv": sv, "problems": [], "notes": []}
    if not sv["spawners"] and not sv["worms"]:
        plan["problems"].append(f"no spawner or worm within {A.SURVEY_RADIUS} tiles of {nest}")
        return plan
    A.named(sv["worms"], f["cf"])
    c, u, rally = A.approach(sv, origin)
    info, chests = stock_info()
    have = A.stock_totals(info)
    capsules = CAPSULES if f["enabled"].get("poison-capsule") else 0
    if tanks:
        result = fight(f, sv, tanks, capsules)
    else:
        tanks, result = size(f, sv, capsules)
    if not enough(f, result):
        plan["problems"].append(
            f"{tanks} tanks are not enough by the numbers: " + (
                f"the nest still has {result['left']} structures after {LIMIT} s" if not result["ok"] else
                f"the worst tank takes {result['worst']} of {f['ent']['tank']['hp']} HP (rule: {SAFETY:g}x under the retreat line)"))
    pts = line_points(origin, rally)
    if deploy is None and probe:
        rows = A._list(A.build_json(H_LINE % json.dumps({"points": [list(p) for p in pts]})))
        i, problem = pick_deploy(pts, rows, tanks)
        if problem:
            plan["problems"].append(problem)
        deploy = pts[i] if i is not None else pts[0]
    deploy = deploy or pts[0]
    fuel = pick_fuel(have)
    tiles = math.dist(deploy, rally)
    fuel_n = fuel_each(f, fuel, tiles, result["seconds"]) if fuel else 0
    if not fuel:
        plan["problems"].append("the chests hold no fuel (" + ", ".join(FUELS) + ")")
    # Tanks of ours that stand without a driver near the deploy point (earlier runs left six on
    # 2026-12-21) are used before a new one is crafted: one bounded read.
    old = reusable(standing([deploy]), deploy, tanks) if probe else []
    full, need = magazines_each(result), need_each(result)
    mags, short = carry(have.get(MAG, 0), tanks, need, full, old)
    if short:                                                # made magazines only: none is crafted for a tank
        plan["problems"].append(
            f"{short} piercing magazines missing: the chests hold {have.get(MAG, 0)}, {tanks} tank(s) need "
            f"{sum(mags) + OWN_MAGS * tanks} ({need} each = {MAG_SAFETY:g}x their share of the fight's {result['magazines']}"
            + (f", less the {sum(int(t.get('rounds') or 0) for t in old)} in the standing tanks" if old else "")
            + f", and {OWN_MAGS} per driver). bin/arsenal order {MAG}, and see docs/heavy.md (弾の備蓄)")
    # Capsules carried: twice the fight's own use shared out (one tank may throw more than its
    # share), not the full CAPSULES each: 5 tanks x 20 asked for 600 coal when the depot held 400.
    if capsules:
        capsules = min(CAPSULES, max(8, math.ceil(2 * result.get("capsules", capsules * tanks) / tanks)))
    kits, problem = kits_for(info, tanks, mags, fuel, fuel_n, capsules, old)
    if problem and not (short and MAG in problem):
        plan["problems"].append("kit: " + problem)
    if not f["enabled"].get("tank"):
        plan["problems"].append("the tank is not researched")
    if have.get("poison-capsule", 0) < capsules * tanks:
        plan["notes"].append(f"the chests hold {have.get('poison-capsule', 0)} poison capsules of {capsules * tanks}: the drivers "
                             f"craft the rest by hand (8 s each); bin/arsenal order poison-capsule 200 saves that")
    new = tanks - len(old)
    cands = park_candidates(deploy, rally, u, new) if new else []
    parks = cands[:new]
    if probe and new:
        stands = [stand_of(q, u) for q in cands]
        rows = A._list(A.build_json(H_LINE % json.dumps({"points": [list(q) for q in cands + stands]})))
        rows += [{}] * (2 * len(cands) - len(rows))
        parks, problem = pick_parks(cands, rows[:len(cands)], rows[len(cands):], new, [(t["x"], t["y"]) for t in old])
        if problem:
            plan["problems"].append(problem)
    # Driver k < len(old) gets into the standing tank old[k]; the others set a new one down at a park.
    homes = [(round(t["x"], 1), round(t["y"], 1)) for t in old] + list(parks)
    plan.update(c=c, u=u, rally=rally, rallies=spots(rally, c, tanks), deploy=deploy, old=old,
                parks=homes, via=route(deploy, rally, c), tanks=tanks, result=result,
                capsules=capsules, fuel=fuel, fuel_n=fuel_n, mags=mags, need=need, kits=kits, chests=chests, have=have,
                without=fight(f, sv, tanks, 0) if capsules else None)
    return plan


def describe(plan):
    """Print the plan; True when it can run."""
    f, sv = facts(), plan["sv"]
    print(f"nest {plan['nest']}: {len(sv['spawners'])} spawners, {len(sv['worms'])} worms "
          f"({', '.join(f'{k} {n}' for n, k in Counter(w['name'].replace('-worm-turret', '') for w in sv['worms']).items()) or 'none'}), "
          f"{sum(sv['units'].values())} units ({', '.join(f'{k} {n}' for n, k in sorted(sv['units'].items()))}), "
          f"evolution {sv['evolution']:.3f}")
    if "result" not in plan:
        for p in plan["problems"]:
            print("PROBLEM: " + p)
        return False
    r, tank = plan["result"], f["ent"]["tank"]
    w = weapon(f, "mg")
    hp = sv["spawners"][0]["hp"] if sv["spawners"] else 0
    print(f"method: {plan['tanks']} tank(s), machine gun with piercing rounds ({w['rate']:.1f} bullets/s, range {w['range']:g}), "
          f"{plan['capsules']} poison capsules each")
    print("  one gun: " + ", ".join(f"{t.replace('-turret', '')} {dps(f, w, t):.0f}/s" for t in TARGETS[:4])
          + (f"; a spawner ({hp:.0f} HP) in {kill_seconds(f, w, 'biter-spawner', hp, 1.2):.1f} s" if hp else ""))
    print(f"  the fight (worst case, {ASSUMED}):")
    print(f"    {r['seconds']:.0f} s, {r['spawned']} more units spawned, {r['magazines']} magazines, {r['capsules']} capsules; "
          f"damage on the tanks {r['damage']} in all, {r['worst']} on the worst one of {tank['hp']} HP "
          f"(retreat below {RETREAT:.0%}: {tank['hp'] * (1 - RETREAT):.0f} to spend, rule {SAFETY:g}x)")
    if plan.get("without"):
        o = plan["without"]
        print(f"    without capsules: {o['seconds']:.0f} s, worst tank {o['worst']}" + ("" if o["ok"] else f", {o['left']} structures left"))
    for n in range(1, MAX_TANKS + 1):
        if n != plan["tanks"]:
            o = fight(f, sv, n, plan["capsules"])
            print(f"    with {n} tank(s): {o['seconds']:.0f} s, worst tank {o['worst']}" + ("" if o["ok"] else f", {o['left']} structures left (lost)"))
    old = plan.get("old") or []
    print(f"tanks: {len(old)} standing tank(s) reused" + (" (" + ", ".join(
        f"({t['x']:.0f},{t['y']:.0f}) {t['hp']} HP, {t['rounds']} rounds" for t in old) + ")" if old else "")
        + f", {plan['tanks'] - len(old)} new (taken made or crafted)")
    print(f"route: workers walk to {plan['deploy']} (beyond our last building on the line), "
          + (f"set the new tanks at {', '.join(str(p) for p in plan['parks'][len(old):])}, " if plan["tanks"] > len(old) else "")
          + f"drive {math.dist(plan['deploy'], plan['rally']):.0f} tiles"
          + (f" via {plan['via']}" if plan["via"] else "") + f" to the rally points {', '.join(str(p) for p in plan['rallies'])} "
          f"({math.dist(plan['rally'], plan['c']):.0f} tiles from the nest centre ({plan['c'][0]:.0f},{plan['c'][1]:.0f}))")
    need = Counter()
    for kit in plan["kits"]:
        need.update(kit.need)
    per = (f"per driver: a tank, {MAG} {'/'.join(str(m + OWN_MAGS) for m in plan['mags'])} (taken first; the run "
           f"ends unless each tank has {plan['need']}), {plan['fuel']} {plan['fuel_n']}, "
           f"repair-pack {REPAIR}, poison-capsule {plan['capsules']}, submachine-gun 1")
    print("kit " + per)
    takes, crafts = Counter(), Counter()
    for kit in plan["kits"]:
        for (i, item), n in kit.takes.items():
            ch = plan["chests"][i]
            takes[(item, "reserve" if ch.get("reserve") else "world.db chest" if ch.get("extra") else "armoury" if ch.get("armoury") else "depot")] += n
        crafts.update(kit.crafts)
    if takes:
        print("  from the chests: " + ", ".join(f"{n} {item} ({src})" for (item, src), n in sorted(takes.items())))
    if crafts:
        print("  crafted by hand: " + ", ".join(f"{n} {item}" for item, n in crafts.items()))
    print(f"evolution cost: +{len(sv['spawners']) * sv.get('destroy_factor', 0.002):.3f}")
    for n in plan["notes"]:
        print("note: " + n)
    for p in plan["problems"]:
        print("PROBLEM: " + p)
    return not plan["problems"]


# --- the run ------------------------------------------------------------------------------------

class Withdraw(Exception):
    pass


def vehicles(names):
    out = crew.call("vehicles", {"names": names})
    try:
        got = json.loads(out)
    except ValueError:
        raise Withdraw(f"crew module: {out[:200]}")
    return got if isinstance(got, dict) else {}


def stop_asked():
    try:
        return bool(json.loads(STATE.read_text(encoding="utf-8")).get("stop"))
    except (OSError, ValueError):
        return False


def await_(names, done, timeout, what, lost_ok=0):
    """Poll until done(row) holds for every living driver. Returns the last rows."""
    deadline = time.time() + timeout
    missing = 0
    while True:
        rows = vehicles(names)
        gone = [n for n in names if n not in rows]
        # Three looks in a row: a driver spawned a moment ago is not in the first answer
        # (2026-12-21: "lost" 0 s after the start, with nobody hurt).
        missing = missing + 1 if len(gone) > lost_ok else 0
        if missing >= 3:
            raise Withdraw(f"{what}: lost {', '.join(gone)}")
        if gone and len(gone) > lost_ok:
            time.sleep(1.0)
            continue
        for n, r in rows.items():
            if r.get("error"):
                raise Withdraw(f"{what}: {n}: {r['error']}")
        if all(done(r) for r in rows.values()):
            return rows
        if stop_asked():
            raise Withdraw("stop asked")
        if time.time() > deadline:
            raise Withdraw(f"{what}: not finished after {timeout} s")
        time.sleep(1.0)


def settle(names, timeout, what):
    """Wait until every living driver is idle or stopped with an error; never raises (the way home
    must go on whatever one driver does). Returns the last rows."""
    deadline = time.time() + timeout
    rows = {}
    while True:
        try:
            rows = vehicles(names)
        except Withdraw as e:
            log(f"  {what}: {e}")
            return rows
        if all(idle(r) or r.get("error") for r in rows.values()):
            break
        if time.time() > deadline:
            log(f"  {what}: not finished after {timeout} s: " + ", ".join(
                f"{n} {r.get('doing')}" for n, r in rows.items() if not idle(r) and not r.get("error")))
            break
        time.sleep(1.0)
    for n, r in rows.items():
        if r.get("error"):
            log(f"  {what}: {n}: {r['error']}")
    return rows


def idle(r):
    """Nothing left to do: a driver that holds (its queue's last command) counts as idle here, and
    as busy for the director, which would take an idle worker off the roster home on foot."""
    return r.get("doing") in (None, "hold") and not r.get("queued")


HOLD_CMD = {"type": "hold", "seconds": HOLD}


def order(name, cmds, at=None, hold=True):
    """Replace the driver's queue. Walks are led round the nests from `at`, where the driver is
    (crew.order knows no start and leaves the first leg as it is); the queue ends in a hold."""
    cmds = safepath.walks(cmds, tuple(at) if at else None)
    return crew.order(name, cmds + ([dict(HOLD_CMD)] if hold else []), True)


def drive_cmds(via, goal, radius=4):
    return [{"type": "drive", "x": p[0], "y": p[1], "radius": 8, "pass": True} for p in via] + \
        [{"type": "drive", "x": goal[0], "y": goal[1], "radius": radius}]


def deploy_cmds(k, plan, board, rally):
    """What driver k does after its shopping: to its tank (a standing one: walk near it; a new one:
    walk to the stand and set it down), in (board walks the last tiles itself), out to the rally."""
    home = plan["parks"][k]
    if k < len(plan.get("old") or ()):
        cmds = [{"type": "walk", "x": home[0], "y": home[1], "radius": 6}]
    else:
        stand = stand_of(home, plan["u"])
        cmds = [{"type": "walk", "x": stand[0], "y": stand[1], "radius": 1.5},
                {"type": "place", "item": "tank", "x": home[0], "y": home[1]}]
    # No drive here: the tanks leave together once every driver sits in one (run()). A tank that
    # waits for the others at the rally point is alone 60 tiles from the nest (2026-12-21: the
    # first two there were destroyed while the rest were still shopping).
    return cmds + [dict(board, x=home[0], y=home[1])]


def save_state(state):
    write_atomic(STATE, json.dumps(state, ensure_ascii=False) + "\n")


def ready(rows, least):
    """Before round 1: every driver sits in a tank that has `least` rounds (its share of the
    fight's own use). The first problem, or None."""
    for n, r in rows.items():
        car = r.get("car")
        if not car:
            return f"{n} is not in a tank at the rally point"
        if (car.get("rounds") or 0) < max(1, least):
            return f"{n}'s tank has {car.get('rounds') or 0} rounds at the rally point (the fight takes {least} of each)"
    return None


def run(nest, origin, tanks=None, deploy=None):
    if crew.call("vehicle_version") != f"ok {VEHICLE_VERSION}":
        raise SystemExit(f"the game's crew module is not vehicle version {VEHICLE_VERSION}: bin/crew load, then run again")
    plan = draft(nest, origin, tanks, deploy)
    if not describe(plan):
        raise SystemExit("not started")
    busy = crew.status()
    names = [n for n in NAMES if n not in busy][:plan["tanks"]]
    if len(names) < plan["tanks"]:
        raise SystemExit("the drivers of an earlier heavy assault are still in the game ("
                         + ", ".join(n for n in NAMES if n in busy) + "): python3 -m agent.heavy recall")
    c, rally = plan["c"], dict(zip(names, plan["rallies"]))
    board = {"type": "board", "fuel": plan["fuel"], "ammo": MAG, "capsule": "poison-capsule" if plan["capsules"] else None}
    state = {"nest": list(nest), "centre": [round(c[0], 1), round(c[1], 1)], "names": names, "started": time.time(),
             "deploy": list(plan["deploy"]), "rally": list(plan["rally"]),
             "homes": {n: list(h) for n, h in zip(names, plan["parks"])}, "board": board}
    save_state(state)
    engage = {"type": "engage", "x": round(c[0], 1), "y": round(c[1], 1), "radius": A.SURVEY_RADIUS, "retreat": RETREAT,
              "standoff": STANDOFF, "seconds": LIMIT, "every": POISON_EVERY * 60, "pack": PACK}
    each = math.ceil(plan["result"]["magazines"] / plan["tanks"])
    old = plan.get("old") or []
    reason, rounds = None, 0
    try:
        spawn = {}
        for k, (name, kit) in enumerate(zip(names, plan["kits"])):
            spawn[name] = (A.SPAWN[0] + k, A.SPAWN[1])
            got = crew.spawn(name, *spawn[name])
            if not str(got).startswith("ok"):
                raise Withdraw(f"could not start {name}: {got}")
            # The magazines first, and nothing else until every driver has its own: the haulers
            # empty the same chests, and a run short of rounds ends here with nothing crafted.
            held = int(old[k].get("rounds") or 0) if k < len(old) else 0
            order(name, ammo_cmds(kit, plan["chests"], max(0, plan["need"] - held)), spawn[name])
        log(f"heavy assault on {nest}: {', '.join(names)} take their magazines ({plan['need']} for each tank at least)")
        try:
            rows = await_(names, idle, 600, "taking the magazines")
        except Withdraw as e:
            raise Withdraw(f"{e}; nothing was crafted (docs/heavy.md, 弾の備蓄)")
        for k, (name, kit) in enumerate(zip(names, plan["kits"])):
            at = (rows[name]["x"], rows[name]["y"]) if name in rows else spawn[name]
            order(name, rest_cmds(kit, plan["chests"]) + deploy_cmds(k, plan, board, rally[name]), at)
        log(f"  the magazines are there: {', '.join(names)} shop, craft and board")
        rows = await_(names, idle, 1500, "boarding")
        afoot = [n for n, r in rows.items() if not r.get("car")]
        if afoot or len(rows) < len(names):
            raise Withdraw("boarding: not in a tank: " + ", ".join(afoot or [n for n in names if n not in rows]))
        for n in names:
            order(n, drive_cmds(plan["via"], rally[n]))
        log(f"  all {len(names)} aboard: they drive out together")
        rows = await_(names, idle, 600, "getting to the rally points")
        problem = ready(rows, each)
        if problem:
            raise Withdraw(problem)
        while True:
            rounds += 1
            rows = vehicles(names)
            for n in rows:
                order(n, [dict(engage, back={"x": rally[n][0], "y": rally[n][1]})])
            log(f"round {rounds}: {len(rows)} tank(s) go in")
            rows = await_(list(rows), idle, LIMIT + 240, "the fight", lost_ok=len(rows) - 1)
            why = {n: (r.get("result") or {}).get("why") for n, r in rows.items()}
            log("  " + ", ".join(f"{n}: {why[n]} (tank {((r.get('car') or {}).get('hp'))})" for n, r in rows.items()))
            if any(v == "clear" for v in why.values()):
                sv = A.survey(*nest)
                if not sv["spawners"] and not sv["worms"]:
                    log("all spawners and worms are dead")
                    break
            if rounds >= 4 or all(v in ("no ammo", "timeout", "stuck") for v in why.values()):
                raise Withdraw(f"after {rounds} round(s): {why}")
            for n, r in rows.items():            # mend the tanks at the rally point, then go again
                if r.get("car"):
                    order(n, [{"type": "alight"}, {"type": "repair", "x": r["x"], "y": r["y"]},
                              dict(board, x=r["x"], y=r["y"])])
            await_(list(rows), idle, 300, "mending")
    except Withdraw as e:
        reason = str(e)
    except KeyboardInterrupt:
        reason = "interrupted"
    log("withdrawing: " + reason if reason else "going home")
    go_home(state)
    return reason is None


def returns_cmds(limit=4):
    """Walk to the return chests nearest the spawn and store everything there."""
    chests = sorted((dp for dp in DEPOTS if dp.get("returns")), key=lambda dp: math.dist(dp["stand"], A.SPAWN))[:limit]
    cmds, at = [], None
    for dp in chests:
        if dp["stand"] != at:
            at = dp["stand"]
            cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1})
        cmds.append({"type": "store", "x": dp["chest"][0], "y": dp["chest"][1], "skip": True})
    return cmds


def nearest_tank(tanks, at, used, reach=REACH):
    """The tank without a driver nearest `at` within `reach` that no other driver was given: (index, tank)."""
    best = None
    for i, t in enumerate(tanks):
        gap = math.dist((t["x"], t["y"]), at)
        if not t.get("driver") and i not in used and gap <= reach and (best is None or gap < best[2]):
            best = (i, t, gap)
    return best[:2] if best else None


def home_orders(rows, state, tanks):
    """The first orders of the way home, whatever stage the run ended in: {name: commands}.
    A driver in a tank drives it to its home spot (round the other nests) and gets out there. A
    driver on foot far from home with a tank of ours beside it (it was mending, or had just set
    it down) gets in and does the same. Everybody else on foot holds where it is (the pick-up and
    the walk home come next); a driver never walks while it sits in a vehicle."""
    out, used = {}, set()
    centre, deploy = tuple(state.get("centre") or state["nest"]), tuple(state["deploy"])
    for n, r in rows.items():
        at = (r["x"], r["y"])
        home = tuple((state.get("homes") or {}).get(n) or deploy)
        back = drive_cmds(route(at, home, centre), home) + [{"type": "alight"}]
        if r.get("car"):
            out[n] = back
            continue
        near = nearest_tank(tanks, at, used)
        if near and math.dist(at, home) > 30:
            used.add(near[0])
            out[n] = [dict(state["board"], x=round(near[1]["x"], 1), y=round(near[1]["y"], 1))] + back
        else:
            out[n] = []
    return out


def last_orders(rows, tanks):
    """After the drive home: {name: commands}. A driver still in a tank (the drive failed) gets
    out where it is; each driver picks up the tank beside it (with what is in it), then all walk
    to the return chests, store and leave. Returns (orders, the tanks nobody picks up)."""
    out, used = {}, set()
    for n, r in rows.items():
        at = (r["x"], r["y"])
        cmds = [{"type": "alight"}] if r.get("car") else []
        near = nearest_tank([dict(t, driver=False) if r.get("car") and math.dist((t["x"], t["y"]), at) < 1 else t
                             for t in tanks], at, used)
        if near:
            used.add(near[0])
            cmds.append({"type": "unbuild", "x": round(near[1]["x"], 2), "y": round(near[1]["y"], 2), "name": "tank"})
        out[n] = cmds + returns_cmds() + [{"type": "leave"}]
    return out, [t for i, t in enumerate(tanks) if i not in used]


def look(points):
    try:
        return standing(points)
    except Exception as e:          # the way home goes on without the look
        log(f"  could not look for standing tanks: {e}")
        return []


def go_home(state, names=None):
    """Bring every driver and every tank of the run home, whatever stage it ended in (see
    home_orders, last_orders). Tanks that stay are written to runtime/heavy-tanks.json and logged:
    the next plan uses them (draft asks the game). The state file stays until the end, so
    `python3 -m agent.heavy recall` can do this again for a run that died."""
    names = names or state["names"]
    spots_ = [tuple(state["deploy"]), tuple(state.get("rally") or state["deploy"])]
    left = []
    try:
        rows = vehicles(names)
        tanks = look(spots_ + [(r["x"], r["y"]) for r in rows.values()])
        for n, cmds in home_orders(rows, state, tanks).items():
            order(n, cmds, (rows[n]["x"], rows[n]["y"]))
        rows = settle(list(rows), 900, "driving home")
        tanks = look(spots_ + [(r["x"], r["y"]) for r in rows.values()])
        orders, left = last_orders(rows, tanks)
        for n, cmds in orders.items():
            order(n, cmds, (rows[n]["x"], rows[n]["y"]), hold=False)
        log("home: " + (", ".join(rows) or "nobody is left"))
        # The pick-ups take a moment; then the game says what still stands (a driver that died,
        # a full inventory): that is the record.
        deadline = time.time() + 60
        while rows and time.time() < deadline and any(
                r.get("doing") in ("alight", "unbuild") for r in vehicles(list(rows)).values()):
            time.sleep(1.0)
        left = [t for t in look(spots_ + [(r["x"], r["y"]) for r in rows.values()]) if not t.get("driver")]
    except Withdraw as e:
        log(f"  the way home stopped: {e} (python3 -m agent.heavy recall does it again)")
        return
    record = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "nest": state["nest"], "deploy": state["deploy"],
              "tanks": [{"x": round(t["x"], 1), "y": round(t["y"], 1), "hp": t["hp"], "fuel": t["fuel"], "rounds": t["rounds"]}
                        for t in left]}
    write_atomic(TANKS, json.dumps(record, ensure_ascii=False) + "\n")
    if left:
        log(f"  {len(left)} tank(s) stand without a driver (the next plan uses them): "
            + ", ".join(f"({t['x']:.0f},{t['y']:.0f})" for t in left))
    else:
        log("  no tank is left standing")
    STATE.unlink(missing_ok=True)


def recall(to=None):
    """The way home for the drivers of a run whose process died (they hold in their tanks).
    `to`: where the tanks drive when no state of the run is left."""
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    here = [n for n in NAMES if n in crew.status()]
    if not here:
        STATE.unlink(missing_ok=True)
        raise SystemExit("no driver of a heavy assault is in the game")
    if not state or "deploy" not in state:
        # No record of the run: a driver on foot stays where it is for the pick-up, a tank needs a spot.
        rows = vehicles(here)
        if to is None and any(r.get("car") for r in rows.values()):
            raise SystemExit("no state of the run is left and a driver sits in a tank: say where the tanks "
                             "drive to (outside the factory): python3 -m agent.heavy recall X,Y")
        state = {"nest": [0, 0], "names": here, "deploy": list(to or A.SPAWN),
                 "homes": {n: [r["x"], r["y"]] for n, r in rows.items() if not r.get("car")},
                 "board": {"type": "board", "ammo": MAG, "fuel": None, "capsule": None}}
    log(f"recall: {', '.join(here)}")
    go_home(state, here)


def board_test(at, name=None):
    """One driver and one standing tank near the base: walk out to it, board (the driver walks the
    last tiles at the tank itself), drive 30 tiles towards home and back, alight, hold; then the
    way home as after a run (the tank is picked up and stored)."""
    if crew.call("vehicle_version") != f"ok {VEHICLE_VERSION}":
        raise SystemExit(f"the game's crew module is not vehicle version {VEHICLE_VERSION}: bin/crew load, then run again")
    tanks = [t for t in standing([at], 12) if not t.get("driver")]
    if not tanks:
        raise SystemExit(f"no tank of ours without a driver within 12 tiles of {at}")
    t = min(tanks, key=lambda t: math.dist((t["x"], t["y"]), at))
    home = (round(t["x"], 1), round(t["y"], 1))
    busy = crew.status()
    name = name or next((n for n in NAMES if n not in busy), None)
    if not name or name in busy:
        raise SystemExit("no free driver name (python3 -m agent.heavy recall)")
    u = A.unit(A.SPAWN[0] - home[0], A.SPAWN[1] - home[1])
    out = (round(home[0] + u[0] * 30, 1), round(home[1] + u[1] * 30, 1))
    # Fuel for the drive (a tank that was set down and never boarded is empty): 5 pieces from the chests.
    info, chests = stock_info()
    fuel, kit = pick_fuel(A.stock_totals(info)), Kit(Stock(info))
    if not fuel or kit._obtain(fuel, 5, True):
        raise SystemExit("the chests hold no fuel for the test")
    board = {"type": "board", "fuel": fuel, "ammo": MAG, "capsule": None}
    state = {"nest": [0, 0], "names": [name], "started": time.time(), "deploy": list(home), "homes": {name: list(home)}, "board": board}
    save_state(state)
    got = crew.spawn(name, *A.SPAWN)
    if not str(got).startswith("ok"):
        raise SystemExit(f"could not start {name}: {got}")
    # 12 tiles short of the tank on purpose: the board command has to walk the rest.
    order(name, take_cmds(kit, chests) + [{"type": "walk", "x": home[0] + u[0] * 12, "y": home[1] + u[1] * 12, "radius": 3},
                 dict(board, x=home[0], y=home[1])] + drive_cmds([], out) + drive_cmds([], home) + [{"type": "alight"}], A.SPAWN)
    log(f"board test: {name} walks to the tank at {home} ({t['fuel']} fuel, {t['rounds']} rounds), boards, drives to {out} and back")
    ok = True
    try:
        rows = await_([name], idle, 600, "board test")
        r = rows.get(name) or {}
        log(f"  {name} is at ({r.get('x')},{r.get('y')}), " + ("still in the tank" if r.get("car") else "out of the tank"))
    except (Withdraw, KeyboardInterrupt) as e:
        ok = False
        log(f"  board test failed: {e or 'interrupted'}")
    go_home(state)
    return ok


def _xy(text):
    x, y = text.split(",")
    return float(x), float(y)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["stop"]:
        try:
            s = json.loads(STATE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SystemExit("no heavy assault is running")
        s["stop"] = True
        write_atomic(STATE, json.dumps(s, ensure_ascii=False) + "\n")
        print("stop flagged: the tanks drive home (runtime/logs/heavy.log)")
        return
    if args[:1] == ["recall"] and len(args) <= 2:
        return recall(_xy(args[1]) if len(args) == 2 else None)
    if args[:1] == ["tanks"] and len(args) == 2:
        for t in standing([_xy(args[1])]):
            print(f"({t['x']:.1f},{t['y']:.1f}) {t['hp']} HP, fuel {t['fuel']}, rounds {t['rounds']}"
                  + (", has a driver" if t.get("driver") else ""))
        return
    if args[:1] == ["board"] and len(args) in (2, 3):
        sys.exit(0 if board_test(_xy(args[1]), args[2] if len(args) == 3 else None) else 1)
    sys.exit(__doc__)


def cli(cmd, nest, origin, workers=None, deploy=None):
    """The dispatch from bin/assault: plan / run / compare with --mode heavy."""
    if cmd == "compare":
        describe_compare(facts(), A.survey(*nest) if nest else None)
        return 0
    if cmd == "run":
        return 0 if run(nest, origin, workers, deploy) else 1
    return 0 if describe(draft(nest, origin, workers, deploy)) else 1


if __name__ == "__main__":
    main()
