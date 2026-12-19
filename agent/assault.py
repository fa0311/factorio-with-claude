"""Clear an enemy nest with gun turrets carried by temporary crew workers (turret creep).

  bin/assault plan NEST               dry: survey, rings, stages, materials, ammunition, evolution cost
  bin/assault run NEST [--workers N]  do it and follow it to the end
      --mode creep   gun turrets carried by 2 to 4 workers (default 2)
      --mode wave    2 to 20 workers with submachine guns (default 8)
      --mode auto    (default) whichever the numbers favour for this nest
  bin/assault campaign [X,Y ...]      standing order: keep taking the nest the pollution cloud reaches
                                      (those named first), wait for the depot when it is short, stop
                                      when no nest is within 2 chunks of the cloud (--reach N)
  bin/assault abort                   everyone retreats, turrets are picked up, workers go home
  bin/assault status                  the registered assault as the game sees it
  bin/assault next                    which nest to take next, by threat

NEST is `X,Y` (about the middle of the nest), a compass word seen from spawn (ne, w, ...) or
`nearest`. `--from X,Y` sets the side to come from (default: the depot).

Only gameplay: workers take plates from the depot chests, craft turrets, magazines, a
submachine gun and light armour, walk out, and the turrets do the killing. Nothing is spawned,
no enemy is damaged or removed by script. The in-game half is lua/modules/assault.lua.

Stages (worked out from ranges read from the game, see docs/assault.md):
  1 base    every group sets its turrets just outside every worm's range; the defenders that
            come die there
  2 worms   one group at a time picks its turrets up and sets them inside turret range of the
            nearest worm, from a spot outside that worm's range (build reach bridges the gap)
  3 nest    with the worms dead nothing out-ranges a turret: groups leapfrog to the spawners
  4 home    every turret is picked up, the ground is checked, everything goes back to the depot
A lost worker, two lost turrets, a hurt worker or a stage that does not finish ends the
assault the same way as `abort`.
"""
import json
import math
import os
import sys
import time
from collections import Counter

from . import crew, rcon
from .build import DEPOTS, Kit, Stock
from .paths import ROOT, RUNTIME

HOME = (5.0, -30.0)             # the depot: the default side to come from
SPAWN = (5, -13)
NAMES = ["たける", "はやと", "りく", "げん"]  # the turret squad (not builders, not on the roster)
WAVE_NAMES = ["だいき", "しょうた", "けんた", "ゆうま", "そうた", "かいと", "れん", "ゆうと", "はると", "こうき",
              "りょう", "たくみ", "なおき", "しゅん", "けいた", "まこと", "あつし", "ごろう", "いさむ", "つよし"]  # the wave (given names, as every worker)
WAVE_MAGAZINES = 40             # per wave worker
GUN_RANGE, GUN_DPS = 18, 50     # submachine gun: 10 bullets a second (read from the game)
WORM_DPS = 27                   # a small worm on one target, measured on a turret in the first run
MAX_TURRETS, MAX_MAGAZINES = 12, 400       # what one assault may take from the depot
FLOORS = {(6.5, -34.5): {"iron-plate": 400}}  # a chest keeps this much for the builders (the base is being rebuilt)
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


def ensure_module():
    try:
        if call("ping") == "ok":
            return
    except Exception:
        pass
    crew.load("assault")


def load_module():
    crew.load("assault")


def survey(x, y, r=SURVEY_RADIUS):
    sv = json.loads(call("survey", x, y, r))
    sv["spawners"], sv["worms"] = _list(sv["spawners"]), _list(sv["worms"])
    sv["units"] = sv["units"] if isinstance(sv["units"], dict) else {}
    return sv


def state():
    st = json.loads(call("state"))
    for key in ("spawners", "worms", "turrets", "corpses", "names"):
        st[key] = _list(st.get(key))
    for key in ("kills", "lost", "errors", "retreats", "workers"):
        st[key] = st.get(key) if isinstance(st.get(key), dict) else {}
    return st


def placeable(points):
    if not points:
        return []
    return json.loads(call("sites", [list(p) for p in points]))


def depot_stock():
    """Depot chests and the recipes of the kit, in the form agent.build.Stock takes."""
    payload = json.dumps({"chests": [d["chest"] for d in DEPOTS],
                          "items": ["gun-turret", "firearm-magazine", "submachine-gun", "light-armor"]})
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


def base_stands(sv, origin, workers):
    """Stage 1: where each worker stands, outside every worm's range with room to spare."""
    worms, spawners = sv["worms"], sv["spawners"]
    c = centre_of(spawners or worms)
    u = unit(origin[0] - c[0], origin[1] - c[1])
    perp = (-u[1], u[0])
    for dist in range(18, 90):
        stands = []
        for j in range(workers):
            lat = (j - (workers - 1) / 2) * 9
            stands.append((round(c[0] + u[0] * dist + perp[0] * lat, 1), round(c[1] + u[1] * dist + perp[1] * lat, 1)))
        if all(d(s, xy(w)) >= w["range"] + 5 for s in stands for w in worms) and \
                all(d(s, xy(sp)) >= sv["turret"]["range"] + 8 for s in stands for sp in spawners):
            return c, u, stands
    raise SystemExit("no base line found within 90 tiles of the nest")


def base_rule(sv, c):
    worms, spawners = sv["worms"], sv["spawners"]
    ok = lambda t: all(d(t, xy(w)) >= w["range"] + 1.5 for w in worms) and all(d(t, xy(s)) >= 20 for s in spawners)
    return ok, (lambda t: d(t, c))


def worm_stand(worm, worms, spawners, toward, turret_range):
    """Stage 2: a spot just outside the target worm's range (and every other live worm's)
    from which turrets can be set inside turret range of it. None if there is none."""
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
                    all(d(s, xy(sp)) >= 12 for sp in spawners):
                return s
    return None


def worm_rule(worm, turret_range):
    w = xy(worm)
    return (lambda t: d(t, w) <= turret_range - RANGE_USED), (lambda t: d(t, w))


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


# --- the dry plan --------------------------------------------------------------------------

def group_size(workers):
    return min(4, MAX_TURRETS // workers)


def spare_for(sv, workers):
    """Magazines each worker carries besides the turrets' first load: 1.6 x the estimate in all."""
    g = group_size(workers)
    total = math.ceil(ammo_estimate(sv)[0] * 1.6)
    return max(RESERVE + OWN, math.ceil(total / workers) - g * LOAD)


def kit_for(workers, spare=RESERVE + OWN):
    """Reserve each worker's kit from the depot. Returns (kits, stock info, problem)."""
    info = depot_stock()
    stock = Stock(info)
    g = group_size(workers)
    kits = []
    for _ in range(workers):
        kit = Kit(stock)
        wanted = [{"item": "gun-turret", "put": {"firearm-magazine": LOAD}} for _ in range(g)]
        wanted += [{"item": "submachine-gun", "put": {"firearm-magazine": spare}}, {"item": "light-armor"}]
        for ent in wanted:
            problem = kit.add(ent)
            if problem:
                return kits, info, problem
        kits.append(kit)
    return kits, info, None


def kit_orders(kit):
    cmds, at = [], None
    for (i, item), n in sorted(kit.takes.items()):
        (cx, cy), stand = DEPOTS[i]["chest"], DEPOTS[i]["stand"]
        if stand != at:
            at = stand
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 1})
        cmds.append({"type": "take", "x": cx, "y": cy, "item": item, "count": n, "need": True})
    for recipe, runs in kit.ordered_crafts():
        cmds.append({"type": "craft", "recipe": recipe, "count": runs})
    return cmds


def ammo_estimate(sv):
    """Bullets the nest should take, from the prototypes: (magazines, the parts)."""
    units = sum(sv["units"].values())
    spawners, worms = sv["spawners"], sv["worms"]
    biters = units + 5 * len(spawners)        # those standing there plus those spawned during the fight
    biter_bullets = biters * math.ceil(15 / BULLET) * 1.5   # several guns fire at one target: overkill
    worm_bullets = sum(w["hp"] / BULLET * 1.2 for w in worms)
    spawner_bullets = sum(s["hp"] / ((BULLET - 2) * 0.85) * 1.2 for s in spawners)  # armour 2 / 15 %, regenerates
    total = biter_bullets + worm_bullets + spawner_bullets
    return math.ceil(total / 10), {"biters": biters, "biter": biter_bullets, "worm": worm_bullets, "spawner": spawner_bullets}


def evolution_cost(sv):
    evo = sv["evolution"]
    return len(sv["spawners"]) * sv["destroy_factor"]  # measured: 3 spawners = +0.0060 exactly


def draft(nest, origin, workers):
    """Survey and work out every stage as far as it can be known before the fight."""
    sv = survey(*nest)
    if not sv["spawners"] and not sv["worms"]:
        raise SystemExit(f"no spawner or worm within {SURVEY_RADIUS} tiles of {nest}")
    g = group_size(workers)
    tr = sv["turret"]["range"]
    c, u, stands = base_stands(sv, origin, workers)
    rally = (round(c[0] + u[0] * RALLY, 1), round(c[1] + u[1] * RALLY, 1))
    stages, problems = [], []
    ok, score = base_rule(sv, c)
    taken = []
    for j, s in enumerate(stands):
        sites = pick_sites(s, g, lambda t: ok(t) and d(t, s) <= 6.5, score, 3, avoid=stands + taken)
        taken += sites
        stages.append({"kind": "base", "worker": j, "stand": s, "sites": sites})
        if len(sites) < g:
            problems.append(f"base: only {len(sites)} of {g} turret spots near {s}")
    # worms, nearest to the approach first; then the spawners
    at = list(stands)
    order = 0
    worms = sorted(sv["worms"], key=lambda w: d(xy(w), stands[0]))
    live = list(worms)
    for w in worms:
        j = order % workers
        s = worm_stand(w, live, sv["spawners"], at[j], tr)
        if not s:
            problems.append(f"{w['name']} at ({w['x']:.0f},{w['y']:.0f}): range {w['range']} out-ranges turret range {tr} "
                            f"+ build reach {sv['character']['build']}: no spot to place from outside its range")
            continue
        okw, scorew = worm_rule(w, tr)
        sites = pick_sites(s, g, okw, scorew, 2, avoid=[s])
        stages.append({"kind": "worm", "worker": j, "stand": s, "sites": sites, "target": xy(w), "range": w["range"]})
        if len(sites) < 2:
            problems.append(f"worm at ({w['x']:.0f},{w['y']:.0f}): only {len(sites)} turret spots in range")
        at[j] = s
        live = [o for o in live if o is not w]
        order += 1
    left = list(sv["spawners"])
    guard = 0
    while left and guard < 8 and not live:
        guard += 1
        j = order % workers
        s = nest_stand(left, at[j])
        okn, scoren = nest_rule(left, tr)
        sites = pick_sites(s, g, okn, scoren, 3, avoid=[s])
        if not sites:
            problems.append(f"nest: no turret spot near {s}")
            break
        covered = [sp for sp in left if any(d(t, xy(sp)) <= tr - RANGE_USED for t in sites)]
        stages.append({"kind": "nest", "worker": j, "stand": s, "sites": sites, "targets": [xy(sp) for sp in covered]})
        left = [sp for sp in left if sp not in covered]
        at[j] = s
        order += 1
    return {"nest": nest, "centre": c, "origin": origin, "survey": sv, "stages": stages, "rally": rally,
            "problems": problems, "workers": workers, "group": g}


def describe(plan, kits, info, problem):
    sv = plan["survey"]
    c = plan["centre"]
    g, n = plan["group"], plan["workers"]
    units = sum(sv["units"].values())
    print(f"nest centre ({c[0]:.1f},{c[1]:.1f}): {len(sv['spawners'])} spawners, {len(sv['worms'])} worms, "
          f"{units} units {dict(sv['units'])}; {sv['ours']} buildings of ours within {SURVEY_RADIUS} tiles")
    for s in sv["spawners"]:
        print(f"  {s['name']:20} ({s['x']:6.1f},{s['y']:6.1f}) hp {s['hp']}")
    for w in sv["worms"]:
        print(f"  {w['name']:20} ({w['x']:6.1f},{w['y']:6.1f}) hp {w['hp']} range {w['range']}")
    tr, ch = sv["turret"]["range"], sv["character"]
    print(f"ranges: gun turret {tr}, build reach {ch['build']}; a worker stands {WORM_MARGIN} outside a worm's range, "
          f"a turret sits {RANGE_USED} inside its own")
    for w in sv["worms"]:
        ring = w["range"] + WORM_MARGIN
        print(f"  worm range {w['range']}: worker ring >= {ring:.1f}, turret ring <= {tr - RANGE_USED:.1f}, "
              f"gap {ring - (tr - RANGE_USED):.1f} of reach {REACH_USED} -> {'feasible' if ring - REACH_USED <= tr - RANGE_USED else 'NOT feasible'}")
    print(f"approach from ({plan['origin'][0]:.0f},{plan['origin'][1]:.0f}); rally and retreat point {plan['rally']}")
    print(f"squad: {n} workers x {g} turrets = {n * g} turrets")
    for k, st in enumerate(plan["stages"], 1):
        what = {"base": "base line, draws the defenders", "worm": "kill the worm", "nest": "kill spawners"}[st["kind"]]
        extra = ""
        if st["kind"] == "worm":
            extra = f"; target ({st['target'][0]:.0f},{st['target'][1]:.0f}) at {d(st['stand'], st['target']):.1f} from the worker"
        if st["kind"] == "nest":
            extra = f"; {len(st['targets'])} spawners in range"
        print(f"  step {k} [{st['kind']}] worker {st['worker'] + 1} stands at {st['stand']}: {what}{extra}")
        print("      turrets: " + " ".join(f"({t[0]:.0f},{t[1]:.0f})" for t in st["sites"]))
    mags, parts = ammo_estimate(sv)
    spare = spare_for(sv, n)
    carried = n * (g * LOAD + spare)
    print(f"ammunition: expect ~{mags} magazines ({parts['biters']} biters {parts['biter']:.0f} bullets, worms {parts['worm']:.0f}, "
          f"spawners {parts['spawner']:.0f}); carried {carried} ({LOAD} per turret, {spare} spare per worker incl. {OWN} for the gun)")
    takes, crafts, seconds = Counter(), Counter(), 0.0
    for kit in kits:
        for (_, item), count in kit.takes.items():
            takes[item] += count
        for recipe, runs in kit.crafts.items():
            crafts[recipe] += runs
            seconds += runs * info["recipes"][recipe].get("energy", 1)
    print("from the depot: " + (", ".join(f"{c_} {item}" for item, c_ in takes.items()) or "nothing"))
    print("hand-crafted: " + (", ".join(f"{c_} {item}" for item, c_ in crafts.items()) or "nothing")
          + f" (~{seconds / max(1, len(kits)):.0f} s per worker)")
    walk = d(HOME, c) / (ch["speed"] * 60)
    print(f"time: ~{seconds / max(1, len(kits)) + 2 * walk + 150:.0f} s (crafting, {walk:.0f} s walk each way, fighting)")
    cost = evolution_cost(sv)
    print(f"cost: evolution {sv['evolution']:.4f} -> +{cost:.4f} for {len(sv['spawners'])} spawners "
          f"(destroy_factor {sv['destroy_factor']} each); units and worms cost nothing; "
          f"returned afterwards: all turrets and unused magazines")
    bad = list(plan["problems"])
    if problem:
        bad.append("depot: " + problem)
    if n * g > MAX_TURRETS or carried > MAX_MAGAZINES:
        bad.append(f"over the depot allowance ({MAX_TURRETS} turrets, {MAX_MAGAZINES} magazines)")
    if carried < mags * 1.5:
        bad.append(f"carried magazines {carried} are under 1.5 x the estimate {mags}")
    for b in bad:
        print("PROBLEM: " + b)
    if not bad:
        print("ok: ready to run")
    return not bad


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


# --- the run -------------------------------------------------------------------------------

class Run:
    def __init__(self, plan, names):
        self.plan, self.names = plan, names
        self.sv = plan["survey"]
        self.tr = self.sv["turret"]["range"]
        self.g = plan["group"]
        self.stand = {}      # worker -> where it stands (actual position)
        self.sites = {}      # worker -> its turrets' spots
        self.turn = 0
        self.last = None
        self.seen_retreats = {}
        self.afield = False

    # orders and waiting ---------------------------------------------------------------

    def give(self, name, cmds):
        out = call("order", name, cmds + [HOLD])
        if out != "ok":
            raise Withdraw(f"{name}: order refused ({out})")

    def poll(self):
        st = state()
        self.last = st
        return st

    def check(self, st, names=None):
        """Raise Withdraw on anything that ends the assault."""
        if st.get("abort"):
            raise Withdraw("abort requested")
        for name in (names or self.names):
            if name not in st["workers"]:
                raise Withdraw(f"{name} is gone")
            if st["workers"][name].get("error"):
                raise Withdraw(f"{name}: {st['workers'][name]['error']}")
        for name, r in st["retreats"].items():
            if self.seen_retreats.get(name) != r["tick"]:
                self.seen_retreats[name] = r["tick"]
                raise Withdraw(f"{name} fell back ({r['why']})")
        if st["lost"].get("character"):
            raise Withdraw("a worker died")
        if st["lost"].get("gun-turret", 0) >= 2:
            raise Withdraw(f"{st['lost']['gun-turret']} turrets lost")

    def settle(self, names, timeout, what, checked=True):
        """Wait until the workers are through their orders (holding)."""
        deadline = time.time() + timeout
        while True:
            st = self.poll()
            if checked:
                self.check(st, names)
            ws = [st["workers"].get(n) for n in names]
            if all(w and w.get("hold") and not w["queued"] for w in ws):
                return st
            if time.time() > deadline:
                raise Withdraw(f"{what}: not finished after {timeout} s")
            time.sleep(0.7)

    def resupply(self, st):
        for name in self.names:
            w = st["workers"].get(name)
            if not (w and w.get("hold") and not w["queued"]):
                continue
            have = w["mags"] - OWN  # magazines sit in the gun's slot too; the worker keeps OWN
            cmds = []
            for t in sorted(st["turrets"], key=lambda t: t.get("ammo", 99)):
                if t["stands"] and t["ammo"] < 8 and have >= 5 and d((w["x"], w["y"]), xy(t)) <= 10:
                    give = min(15, have)
                    cmds.append({"type": "put", "x": t["x"], "y": t["y"], "item": "firearm-magazine", "count": give})
                    have -= give
            if cmds:
                log(f"  {name} reloads {len(cmds)} turrets")
                self.give(name, cmds)

    def fight(self, done, timeout, what, must=True):
        """Hold while the turrets work: until done(state) and the field is calm."""
        deadline = time.time() + timeout
        calm, shown = 0, None
        while True:
            st = self.poll()
            self.check(st)
            self.resupply(st)
            line = (f"{len(st['spawners'])} spawners, {len(st['worms'])} worms, {st['units']} units (nearest {st['near']}); "
                    f"kills {sum(st['kills'].values())}")
            if line != shown:
                log("  " + line)
                shown = line
            calm = calm + 1 if (st["units"] < 4 or st["near"] > 20) else 0
            if done(st) and calm >= 3:
                return st
            if time.time() > deadline:
                if must and not done(st):
                    raise Withdraw(f"{what}: not done after {timeout} s")
                return st
            time.sleep(1.0)

    # stages -----------------------------------------------------------------------------

    def place(self, name, sites, stand):
        call("claim", [{"x": t[0], "y": t[1], "sx": stand[0], "sy": stand[1], "owner": name} for t in sites])
        cmds = []
        for t in sites:
            cmds.append({"type": "place", "item": "gun-turret", "x": t[0], "y": t[1]})
            cmds.append({"type": "put", "x": t[0], "y": t[1], "item": "firearm-magazine", "count": LOAD})
        self.sites[name] = list(sites)
        self.stand[name] = stand
        return cmds

    def lift(self, name):
        """Orders that pick up the worker's own standing turrets (it stands where it set them)."""
        cmds = []
        for t in self.sites.get(name, []):
            cmds.append({"type": "unbuild", "x": t[0], "y": t[1], "name": "gun-turret"})
        return cmds

    def lifted(self, name):
        st = self.poll()
        gone = [t for t in st["turrets"] if t["owner"] == name and not t["stands"]]
        call("release", [{"x": t["x"], "y": t["y"]} for t in gone])
        self.sites[name] = [xy(t) for t in st["turrets"] if t["owner"] == name and t["stands"]]
        if self.sites[name]:
            raise Withdraw(f"{name} could not pick up {len(self.sites[name])} turrets")

    def here(self, name):
        w = self.poll()["workers"][name]
        return (w["x"], w["y"])

    def others(self, name):
        st = self.last
        return [(w["x"], w["y"]) for n, w in st["workers"].items() if n != name]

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
        self.settle(self.names, 600, "crafting")
        for name in self.names:
            call("equip", name)
        st = self.poll()
        for name in self.names:
            w = st["workers"][name]
            if not w["gun"] or not w["ammo"] or w["items"].get("gun-turret", 0) < self.g:
                raise Withdraw(f"{name} is not equipped: {w}")
        log("equipped: " + "; ".join(f"{n} {st['workers'][n]['items']}" for n in self.names))

    def march(self):
        rx, ry = self.plan["rally"]
        for k, name in enumerate(self.names):
            self.give(name, [{"type": "walk", "x": rx + (k % 2) * 2, "y": ry + (k // 2) * 2, "radius": 1.5}])
        self.afield = True
        log(f"walking to the rally point {self.plan['rally']}")
        self.settle(self.names, 300, "march")

    def base(self):
        sv = self.sv
        st = self.poll()
        fresh = survey(*self.plan["nest"])
        c, u, stands = base_stands(fresh, self.plan["origin"], len(self.names))
        ok, score = base_rule(fresh, c)
        for name, s in zip(self.names, stands):
            self.give(name, [{"type": "walk", "x": s[0], "y": s[1], "radius": 0.3}])
        self.settle(self.names, 120, "walk to the base line")
        taken = []
        for name in self.names:
            p = self.here(name)
            sites = pick_sites(p, self.g, lambda t: ok(t) and d(t, p) <= 6.5, score, 3, avoid=self.others(name) + taken)
            if len(sites) < self.g:
                raise Withdraw(f"base: only {len(sites)} turret spots for {name}")
            taken += sites
            self.give(name, self.place(name, sites, p))
        self.settle(self.names, 30, "placing the base line")
        log("stage 1: base line set: " + " ".join(f"({t[0]:.0f},{t[1]:.0f})" for t in taken))
        self.fight(lambda st: True, 45, "base", must=False)

    def advance(self, name, stand, rule, gap, minimum, what):
        """One leapfrog: `name` picks its turrets up, walks to `stand`, sets them by `rule`."""
        cmds = self.lift(name)
        if cmds:
            self.give(name, cmds)
            self.settle([name], 60, f"{name} picking up")
            self.lifted(name)
        self.give(name, [{"type": "walk", "x": stand[0], "y": stand[1], "radius": 0.2}])
        self.settle([name], 90, f"{name} walking to {stand}")
        p = self.here(name)
        st = self.last
        if not safe(p, st["worms"]):
            raise Withdraw(f"{name} ended up inside a worm's range at {p}")
        ok, score = rule
        sites = pick_sites(p, self.g, ok, score, gap, avoid=self.others(name) + [p])
        if len(sites) < minimum:
            raise Withdraw(f"{what}: only {len(sites)} turret spots from {p}")
        self.give(name, self.place(name, sites, p))
        self.settle([name], 30, f"{name} placing")
        log(f"{what}: {name} at ({p[0]:.1f},{p[1]:.1f}) set " + " ".join(f"({t[0]:.0f},{t[1]:.0f})" for t in sites))
        return sites

    def mover(self):
        name = self.names[self.turn % len(self.names)]
        self.turn += 1
        return name

    def worms(self):
        while True:
            st = self.poll()
            worms = st["worms"]
            if not worms:
                return
            name = self.mover()
            at = self.stand[name]
            target = min(worms, key=lambda w: d(xy(w), at))
            stand = worm_stand(target, worms, st["spawners"], at, self.tr)
            if not stand:
                raise Withdraw(f"worm at ({target['x']:.0f},{target['y']:.0f}) cannot be reached from outside its range")
            key = xy(target)
            self.advance(name, stand, worm_rule(target, self.tr), 2, 2, f"stage 2 (worm at {key[0]:.0f},{key[1]:.0f})")
            self.fight(lambda st: all(d(xy(w), key) > 0.5 for w in st["worms"]), 120, "killing the worm")
            log("  worm dead")

    def spawners(self):
        rounds = 0
        while True:
            st = self.poll()
            left = st["spawners"]
            if not left:
                return
            if st["worms"]:
                self.worms()
                continue
            rounds += 1
            if rounds > 10:
                raise Withdraw("spawners remain after 10 rounds")
            name = self.mover()
            stand = nest_stand(left, self.stand[name])
            sites = self.advance(name, stand, nest_rule(left, self.tr), 3, 2, "stage 3 (spawners)")
            reach = self.tr - RANGE_USED
            targets = [xy(s) for s in left if any(d(t, xy(s)) <= reach for t in sites)]
            self.fight(lambda st: not any(d(xy(s), t) < 0.5 for s in st["spawners"] for t in targets),
                       60 + 90 * max(1, len(targets)), "killing spawners")
            log(f"  {len(targets)} spawners in range dead")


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
        carried["firearm-magazine"] = carried.get("firearm-magazine", 0)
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
        used = taken.get("firearm-magazine", 0) - carried.get("firearm-magazine", 0)
        log(f"used: {used} magazines of {taken.get('firearm-magazine', 0)} ({used * 4} iron); "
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


def choose(sv, workers_wave=8):
    """Turret creep or wave for this nest. Returns (mode, reason)."""
    est = wave_estimate(sv, workers_wave)
    tr = sv["turret"]["range"]
    creep_ok = all(w["range"] + WORM_MARGIN - REACH_USED <= tr - RANGE_USED for w in sv["worms"])
    if est["hard"] or sv["evolution"] >= 0.2:
        why = "worms or biters with armour: a submachine gun does almost nothing to them"
        return ("creep", why) if creep_ok else ("none", why + "; and the worms out-range turret + reach")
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


def run(nest, origin, workers):
    if not 2 <= workers <= 4:
        raise SystemExit("2 to 4 workers")
    ensure_module()
    old = state()
    if old.get("active"):
        raise SystemExit("an assault is already registered: bin/assault status / abort")
    busy = crew.status()
    names = [n for n in NAMES if n not in busy][:workers]
    if len(names) < workers:
        raise SystemExit("assault workers from an earlier run are still in the game")
    plan = draft(nest, origin, workers)
    kits, info, problem = kit_for(workers, spare_for(plan["survey"], workers))
    if not describe(plan, kits, info, problem):
        raise SystemExit("not started")
    g = plan["group"]
    taken = {"gun-turret": workers * g, "firearm-magazine": workers * (g * LOAD + spare_for(plan["survey"], workers))}
    c = plan["centre"]
    PID.write_text(str(os.getpid()))
    call("begin", {"nest": {"x": round(c[0], 1), "y": round(c[1], 1), "r": WATCH_RADIUS}, "workers": names,
                   "rally": {"x": plan["rally"][0], "y": plan["rally"][1]}, "own_ammo": OWN,
                   "priority": sorted({w["name"] for w in plan["survey"]["worms"]})})
    r = Run(plan, names)
    reason = None
    try:
        r.prepare(kits)
        r.march()
        r.base()
        r.worms()
        r.spawners()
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


def affordable(nest, origin, mode, workers):
    """(mode, workers, problem): what would run against this nest now and whether the depot can pay."""
    sv = survey(*nest)
    if not sv["spawners"] and not sv["worms"]:
        return None, 0, "gone"
    why = ""
    if mode == "auto":
        mode, why = choose(sv)
    if mode == "none":
        return mode, 0, why
    if mode == "wave":
        n = workers or 6
        _, _, problem = wave_kits(n, wave_magazines(sv, n))
    else:
        n = workers or 2
        _, _, problem = kit_for(n, spare_for(sv, n))
    return mode, n, problem


def campaign(first, origin, mode="auto", workers=None, reach=2):
    """Keep the pollution cloud free of nests: take the nest the cloud reaches (or is nearest
    to reaching), nearest first, until none is within `reach` chunks of the cloud. Nests given
    in `first` go before the others. Waits when the depot cannot pay; a nest that fails twice
    is left for a person to look at."""
    ensure_module()
    failures, done, waiting = Counter(), [], None
    log(f"campaign: nests within {reach} chunks of the cloud" + (f", first {first}" if first else ""))
    while True:
        if state().get("active"):
            log("an assault is still registered; waiting")
            time.sleep(60)
            continue
        found = [n for n in nests() if n["cloud_gap"] <= reach or n["pollution"] > 0]
        found.sort(key=lambda n: (0 if (n["cloud_gap"] == 0 or n["pollution"] > 0) else n["cloud_gap"], n["distance"]))
        queue = [(round(n["x"], 1), round(n["y"], 1)) for n in found]
        ahead = [f for f in first if any(d(f, q) < 40 for q in queue)]
        queue = [min(queue, key=lambda q: d(q, f)) for f in ahead] + [q for q in queue if all(d(q, f) >= 40 for f in ahead)]
        queue = [q for q in queue if failures[q] < 2]
        if not queue:
            log(f"campaign over: no nest within {reach} chunks of the cloud"
                + (f" (left alone after two failures: {[q for q, c in failures.items() if c >= 2]})" if failures else "")
                + f"; cleared {done}")
            return
        nest = queue[0]
        m, n, problem = affordable(nest, origin, mode, workers)
        if problem == "gone":
            continue
        if m == "none":
            log(f"nest {nest}: no way to take it ({problem})")
            failures[nest] = 2
            continue
        if problem:
            if waiting != (nest, problem[:20]):
                log(f"nest {nest} ({m}, {n} workers): waiting for the depot: {problem}")
                waiting = (nest, problem[:20])
            time.sleep(60)
            continue
        waiting = None
        log(f"=== campaign: nest {nest} by {m} with {n} workers ===")
        try:
            ok = run_wave(nest, origin, n) if m == "wave" else run(nest, origin, n)
        except SystemExit as e:
            log(f"nest {nest}: not started ({e})")
            ok = False
            time.sleep(30)
        sv = survey(*nest)
        if not sv["spawners"] and not sv["worms"]:
            done.append(nest)
            log(f"=== NEST {nest} IS DEAD ({len(done)} cleared in this campaign) ===")
        else:
            failures[nest] += 1
            log(f"=== nest {nest} still stands ({len(sv['spawners'])} spawners, {len(sv['worms'])} worms); "
                f"attempt {failures[nest]} of 2 ===")
            time.sleep(30)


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
        if a in ("--workers", "--from", "--mode", "--reach"):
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
    elif cmd in ("plan", "run") and len(rest) == 2:
        ensure_module()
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
        workers = workers or 2
        if cmd == "run":
            sys.exit(0 if run(nest, origin, workers) else 1)
        plan = draft(nest, origin, workers)
        kits, info, problem = kit_for(workers, spare_for(plan["survey"], workers))
        sys.exit(0 if describe(plan, kits, info, problem) else 1)
    elif cmd == "campaign":
        first = [tuple(float(v) for v in a.split(",")) for a in rest[1:]]
        campaign(first, origin, mode, workers, int(opts.get("--reach", 2)))
    elif cmd == "abort":
        abort()
    elif cmd == "status":
        ensure_module()
        print(json.dumps(state(), ensure_ascii=False, indent=1))
    elif cmd == "next":
        rank()
    else:
        sys.exit(__doc__)
