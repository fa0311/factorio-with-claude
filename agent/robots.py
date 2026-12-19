"""Construction robots: what they cost, where the roboports go, ghosts for plans (docs/robots.md).

  bin/robots cost                     research path, recipes, raw cost of a network, build rates
                                      compared with the walking builders (world.db only, no RCON)
  bin/robots network PLAN... [--save=NAME] [--bots=N] [-q]
                                      roboports on free ground covering every entity of the plans
                                      (construction squares overlapping, logistic areas joined),
                                      a pole for each wired to the grid, storage chests at the hub
                                      and the robots to put in. Prints; --save writes plans/NAME.json
  bin/robots plan [-q]                plans/robots-1.json: the first network, over the bus and depots
  bin/robots ghost PLAN [--dry] [--assume-covered]
                                      put ghosts where the plan's missing entities go, inside robot
                                      coverage only; lower tiers get upgrade orders, trees and rocks in
                                      the way deconstruction orders. --dry changes nothing (and
                                      --assume-covered pretends every entity is covered, for testing)
  bin/robots status                   roboports, robots (free, charging), ghosts and missing materials

The rule of the run holds: robots build only with items that are in the logistic network, and
those come from our own stock (the builders carry them from the depots, or chests fed from the
bus). A ghost is an order, like a blueprint a player pastes; nothing is spawned.

Numbers are from Factorio 2.1.25 (base): recipes and technologies from runtime/world.db, the
roboport and robot prototypes read on 2026-12-19 (RCON and data/base/prototypes).
"""
import json
import math
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from .paths import ROOT

DB = ROOT / "runtime" / "world.db"
PLANS = ROOT / "plans"

# --- prototypes (read from the game) ------------------------------------------------------
ROBOPORT = {
    "logistic_radius": 25,        # 50x50 logistic area; two roboports join when these touch
    "construction_radius": 55,    # 110x110 construction area
    "size": 4,
    "idle_w": 50e3,               # energy_usage (drain) 50 kW
    "charge_w": 500e3,            # per charging slot
    "charge_slots": 4,            # charging_offsets
    "input_w": 5e6,               # input_flow_limit (refills its 100 MJ buffer)
    "buffer_j": 100e6,
    "recharge_minimum_j": 40e6,   # below this it charges no robots
    "robot_slots": 7,             # stacks of 50 robots
    "material_slots": 7,          # repair packs
    "health": 500,
}
ROBOT = {
    "speed": 0.06 * 60,           # tiles a second (logistic robot 0.05)
    "energy_j": 3e6,
    "per_tile_j": 5e3,            # energy_per_move
    "per_tick_j": 50,             # 3 kW while flying
    "charge_from": 0.2, "charge_to": 0.95,
    "slow_when_empty": 0.2,
    "payload": 1,
    "health": 100,
}
PERSONAL_ROBOPORT = {"construction_radius": 15, "robots": 10, "charge_w": 1000e3, "buffer_j": 35e6, "shape": "2x2"}
SPEED_TECH = {"worker-robots-speed-1": 0.35, "worker-robots-speed-2": 0.40, "worker-robots-speed-3": 0.45}
STORAGE_TECH = ["worker-robots-storage-1", "worker-robots-storage-2", "worker-robots-storage-3"]  # +1 each
# Measured on the live game: an inserter facing north drops to the south (2.x convention).
DROP_DIR = {"north": "south", "south": "north", "east": "west", "west": "east"}

WALKER_RATE = 1.0          # entities a second for six builders, trips and crafting included (measured)
LINK = 50                  # roboports join when |dx| and |dy| between them are at most this
REACH = ROBOPORT["construction_radius"] - 2   # plan entities this close are counted as covered
SPACING = 46               # grid of roboports: logistic areas overlap by 4 tiles
SNAP = 10                  # how far a roboport may move from its grid point to find free ground


# --- world.db -----------------------------------------------------------------------------

def _db():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    return db


def techs():
    db = _db()
    out = {}
    for name, done, units, seconds, packs, requires, trigger in db.execute("select * from tech"):
        out[name] = {"done": bool(done), "units": units, "seconds": seconds,
                     "packs": [] if packs in ("-", "", None) else packs.split(","),
                     "requires": [] if requires in ("-", "", None) else requires.split(","),
                     "trigger": None if trigger in ("-", "", None) else trigger}
    db.close()
    return out


def closure(tree, roots):
    seen, stack = set(), list(roots)
    while stack:
        n = stack.pop()
        if n not in seen and n in tree:
            seen.add(n)
            stack.extend(tree[n]["requires"])
    return seen


class Recipes:
    """Recipes from world.db, expanded down to plates and oil products."""
    STOP = {"iron-plate", "copper-plate", "steel-plate", "plastic-bar", "sulfuric-acid", "lubricant",
            "stone-brick", "petroleum-gas", "sulfur", "water", "coal", "stone", "iron-ore", "copper-ore"}

    def __init__(self):
        db = _db()
        self.seconds = {n: s for n, s in db.execute("select name, seconds from recipe")}
        self.category = {n: c for n, c in db.execute("select name, category from recipe")}
        self.ingredients, self.products = {}, {}
        for r, item, amount in db.execute("select recipe, item, amount from ingredient"):
            self.ingredients.setdefault(r, []).append((item, amount))
        for r, item, amount in db.execute("select recipe, item, amount from product"):
            self.products.setdefault(r, []).append((item, amount))
        db.close()

    def recipe_for(self, item):
        if item in self.seconds and any(p == item for p, _ in self.products.get(item, [])):
            return item
        for r, prods in self.products.items():
            if "barrel" not in r and any(p == item for p, _ in prods) and len(prods) == 1:
                return r
        return None

    def raw(self, demand):
        """{item: n} -> ({base item: n}, {recipe: crafts})."""
        need, raw, crafts = Counter(demand), Counter(), Counter()
        while need:
            item, n = need.popitem()
            r = None if item in self.STOP else self.recipe_for(item)
            if not r:
                raw[item] += n
                continue
            made = sum(a for p, a in self.products[r] if p == item)
            runs = n / made
            crafts[r] += runs
            for ing, a in self.ingredients.get(r, []):
                need[ing] += a * runs
        return raw, crafts


def iron_equivalent(raw):
    """Plates a bill costs, steel as five iron."""
    return raw.get("iron-plate", 0) + 5 * raw.get("steel-plate", 0)


def _fmt(raw):
    order = ["iron-plate", "steel-plate", "copper-plate", "plastic-bar", "sulfuric-acid", "lubricant"]
    keys = order + sorted(k for k in raw if k not in order)
    return ", ".join(f"{k} {raw[k]:,.0f}" for k in keys if raw.get(k))


# --- coverage plans -----------------------------------------------------------------------

def plan_points(names):
    """Tile of every entity of the named plans."""
    pts = set()
    for n in names:
        path = Path(n) if str(n).endswith(".json") else PLANS / f"{n}.json"
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            pts.add((math.floor(e["x"]), math.floor(e["y"])))
    return pts


def depot_points(box=None):
    out = []
    for d in json.loads((ROOT / "config" / "depots.json").read_text(encoding="utf-8")):
        if d.get("returns"):
            continue
        x, y = d["chest"]
        if box is None or (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
            out.append((math.floor(x), math.floor(y)))
    return out


def grid_nodes(points, spacing=SPACING, reach=REACH):
    """Grid points (centres) whose construction square holds at least one point, joined into
    one network: bridging grid points are added between separate groups."""
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    x0, y0 = min(xs) + reach - 4, min(ys) + reach - 4
    cols = max(1, math.ceil((max(xs) - x0 - reach + 1) / spacing) + 1)
    rows = max(1, math.ceil((max(ys) - y0 - reach + 1) / spacing) + 1)
    centre = lambda i, j: (x0 + i * spacing, y0 + j * spacing)
    used = set()
    for i in range(cols):
        for j in range(rows):
            cx, cy = centre(i, j)
            if any(abs(px - cx) <= reach and abs(py - cy) <= reach for px, py in points):
                used.add((i, j))
    # Join the groups: BFS over the whole grid from the first group to the nearest other one.
    def groups(nodes):
        left, out = set(nodes), []
        while left:
            g, stack = set(), [left.pop()]
            while stack:
                a = stack.pop()
                g.add(a)
                for di in (-1, 0, 1):
                    for dj in (-1, 0, 1):
                        b = (a[0] + di, a[1] + dj)
                        if b in left:
                            left.discard(b)
                            stack.append(b)
            out.append(g)
        return out

    gs = groups(used)
    while len(gs) > 1:
        a, b = min(((a, b) for a in gs[0] for g in gs[1:] for b in g),
                   key=lambda ab: max(abs(ab[0][0] - ab[1][0]), abs(ab[0][1] - ab[1][1])))
        i, j = a
        while (i, j) != b:
            i += (b[0] > i) - (b[0] < i)
            j += (b[1] > j) - (b[1] < j)
            used.add((i, j))
        gs = groups(used)
    return {(i, j): centre(i, j) for i, j in used}


POLES = ("small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation")


def network(name, names, bots=50, hub_near=None, extra_points=(), description=None):
    """Lay out a roboport network covering the plans `names` (and `extra_points`). Returns the
    layout.Plan (not saved) and a report dict."""
    from .layout import Plan
    points = plan_points(names) | set(extra_points)
    nodes = grid_nodes(points)
    p = Plan(name, description or f"roboport network over {', '.join(names)}")
    world = p.world
    world_poles = [t for t, n in world.solid.items() if n in POLES]
    ore = world.ore
    size = ROBOPORT["size"]
    if hub_near is None:
        xs, ys = [q[0] for q in points], [q[1] for q in points]
        box = (min(xs), min(ys), max(xs), max(ys))
        dep = depot_points(box) or list(points)
        hub_near = (sum(d[0] for d in dep) / len(dep), sum(d[1] for d in dep) / len(dep))
    hub_key = min(nodes, key=lambda k: math.dist(nodes[k], hub_near))
    ring = lambda x, y: ([(x - 1, y + k) for k in range(size)] + [(x + size, y + k) for k in range(size)]
                         + [(x + k, y - 1) for k in range(size)] + [(x + k, y + size) for k in range(size)])
    placed, problems, report = {}, [], {"roboports": [], "hub": None, "wire_poles": 0}

    def nearest_pole(t):
        return min(world_poles, key=lambda q: abs(q[0] - t[0]) + abs(q[1] - t[1])) if world_poles else None

    def site(key, cx, cy):
        """Best free 4x4 near the grid point: (score, x, y, pole tile or None)."""
        best = None
        for reach in (SNAP, 2 * SNAP):
            for dx in range(-reach, reach + 1):
                for dy in range(-reach, reach + 1):
                    x, y = cx - 2 + dx, cy - 2 + dy        # top-left tile; the centre is x+2, y+2
                    c = (x + 2, y + 2)
                    cells = [(x + i, y + j) for i in range(size) for j in range(size)]
                    if not all(p._can(*t) for t in cells):
                        continue
                    links = [placed[k][0] for k in placed if abs(k[0] - key[0]) <= 1 and abs(k[1] - key[1]) <= 1]
                    if any(abs(c[0] - o[0]) > LINK or abs(c[1] - o[1]) > LINK for o in links):
                        continue
                    if any(world.solid.get(t) in POLES for t in ring(x, y)):
                        pole, far = None, 0
                    else:
                        pole = next((t for t in ring(x, y) if p._can(*t)), None)
                        if pole is None:
                            continue
                        q = nearest_pole(pole)
                        far = abs(q[0] - pole[0]) + abs(q[1] - pole[1]) if q else 99
                    score = math.hypot(dx, dy) + 0.5 * sum(1 for t in cells if t in ore) + 0.15 * far
                    if best is None or score < best[0]:
                        best = (score, x, y, pole)
            if best:
                return best
        return None

    def chests(x, y, n, phase_of):
        """Storage chests on the roboport's ring, each with a free tile to stand on."""
        made = 0
        for t in ring(x, y):
            if made >= n or not p._can(*t):
                continue
            stand = next((s for s in ((t[0] + 1, t[1]), (t[0] - 1, t[1]), (t[0], t[1] + 1), (t[0], t[1] - 1))
                          if p._can(*s) and not (x <= s[0] < x + size and y <= s[1] < y + size)), None)
            if not stand:
                continue
            p.phase, extra = phase_of(made)
            p.add("storage-chest", *t, role="hub", stand=[stand[0] + 0.5, stand[1] + 0.5], **extra)
            p.held.add(stand)   # keep the courier's standing tile free
            made += 1
        return made

    # Row by row, so that every roboport can check its link to the ones placed before it.
    # Saved order: the other roboports with their poles, their storage chests, then the hub's
    # pole and chests, the hub roboport with the robots, last the repair packs.
    for key in sorted(nodes, key=lambda k: (k[1], k[0])):
        cx, cy = nodes[key]
        best = site(key, cx, cy)
        if best is None:
            problems.append(f"no free 4x4 ground within {2 * SNAP} tiles of ({cx}, {cy})")
            continue
        _, x, y, pole = best
        hub = key == hub_key
        p.phase = 2 if hub else 0
        if pole:
            q = nearest_pole(pole)
            before = len(p.entities)
            p.add("small-electric-pole", *pole)
            if q:
                p.wire(pole, q)
            report["wire_poles"] += len(p.entities) - before
        p.phase = 3 if hub else 0
        p.add("roboport", x, y, **({"put": {"construction-robot": bots}} if hub and bots else {}))
        placed[key] = ((x + 2, y + 2), hub)
        report["roboports"].append((x + 2, y + 2))
        if hub:
            report["hub"] = (x + 2, y + 2)
            got = chests(x, y, 3, lambda k: (4, {"put": {"repair-pack": 100}}) if k == 2 else (2, {}))
            if got < 3:
                problems.append(f"hub at ({x + 2}, {y + 2}): room for only {got} storage chests")
        elif not chests(x, y, 1, lambda k: (1, {})):
            problems.append(f"roboport at ({x + 2}, {y + 2}): no room for a storage chest")
    report["chests"] = [(e["x"], e["y"]) for e in p.entities if e["item"] == "storage-chest"]
    p.problems += problems
    covered = [pt for pt in points if any(abs(pt[0] - c[0]) <= REACH and abs(pt[1] - c[1]) <= REACH
                                          for c in report["roboports"])]
    report["points"], report["covered"] = len(points), len(covered)
    if len(covered) < len(points):
        miss = sorted(set(points) - set(covered))
        p.problems.append(f"{len(miss)} plan tiles outside coverage, e.g. {miss[:5]}")
    report["links_ok"] = _connected(report["roboports"])
    if not report["links_ok"]:
        p.problems.append("the roboports do not form one network")
    return p, report


def _connected(centres):
    if not centres:
        return True
    seen, stack = {0}, [0]
    while stack:
        a = stack.pop()
        for b, c in enumerate(centres):
            if b not in seen and abs(c[0] - centres[a][0]) <= LINK and abs(c[1] - centres[a][1]) <= LINK:
                seen.add(b)
                stack.append(b)
    return len(seen) == len(centres)


# --- robots-1: the first network ----------------------------------------------------------

ROBOTS_1 = ["factory", "steel-1", "brick-1", "blue-pipe", "blue-cable", "blue-engine", "blue-labs",
            "blue-circuit", "blue-pack"]
ROBOTS_1_BOTS = 100


def robots_1(quiet=False):
    """The bus, its rows and the depot chests next to them (not the outlying stone depots)."""
    p, report = network("robots-1", ROBOTS_1, bots=ROBOTS_1_BOTS, extra_points=depot_points((-40, -130, 30, 0)),
                        description="first roboport network: the main bus, its rows (factory, steel, bricks, blue) "
                                    "and the depot chests. Hub roboport (last, with the robots) has three storage "
                                    "chests: couriers put materials there; the third gets the repair packs.")
    return p, report


# --- costs and rates ----------------------------------------------------------------------

def trip_seconds(mean_tiles, speed_bonus=0.0):
    """One construction job: storage -> ghost -> nearest roboport, about three mean distances."""
    return 3 * mean_tiles / (ROBOT["speed"] * (1 + speed_bonus))


def mean_distance(points, centres, stores):
    """Mean tile distance from the nearest storage chest (where the courier left the materials)
    to the entities, and from each entity to its nearest roboport."""
    pts = list(points)
    to_hub = sum(min(math.dist(p, s) for s in stores) for p in pts) / len(pts)
    home = sum(min(math.dist(p, c) for c in centres) for p in pts) / len(pts)
    return to_hub, home


def print_cost():
    tree, rec = techs(), Recipes()
    rocket = closure(tree, ["rocket-silo"])
    print("== Research (from world.db)")
    for goal in ("construction-robotics", "logistic-robotics", "logistic-system", "personal-roboport-equipment",
                 "worker-robots-speed-1", "worker-robots-storage-1", "repair-pack"):
        path = sorted(n for n in closure(tree, [goal]) if not tree[n]["done"])
        extra = [n for n in path if n not in rocket]
        units = lambda ns: Counter({pk: tree[n]["units"] for n in ns for pk in tree[n]["packs"]})

        def packs(ns):
            c = Counter()
            for n in ns:
                for pk in tree[n]["packs"]:
                    c[pk.split("-")[0]] += tree[n]["units"]
            return ", ".join(f"{k} {v}" for k, v in c.items()) or "-"
        t = tree[goal]
        print(f"  {goal:30} {t['units']} x {t['seconds']:g}s [{'/'.join(pk.split('-')[0] for pk in t['packs'])}]"
              f"; {len(path)} techs still to research on the way")
        print(f"      not needed for the rocket anyway: {', '.join(extra) or '-'} ({packs(extra)})")
    trig = [n for n in closure(tree, ["construction-robotics"]) if tree[n]["trigger"] and not tree[n]["done"]]
    print(f"  triggers on the way: {', '.join(trig) or '-'}")

    print("\n== Recipes (seconds; ingredients) and raw cost each")
    for item in ("roboport", "construction-robot", "logistic-robot", "flying-robot-frame", "electric-engine-unit",
                 "battery", "storage-chest", "passive-provider-chest", "requester-chest", "repair-pack",
                 "personal-roboport-equipment", "substation"):
        r = rec.recipe_for(item)
        raw, _ = rec.raw({item: 1})
        ing = ", ".join(f"{a:g} {i}" for i, a in rec.ingredients.get(r, []))
        print(f"  {item:28} {rec.seconds.get(r, 0):5g}s {rec.category.get(r, ''):20} {ing}")
        print(f"  {'':28} = {_fmt(raw)}  (iron-eq {iron_equivalent(raw):,.0f})")

    print("\n== Prototypes")
    R, B = ROBOPORT, ROBOT
    print(f"  roboport: logistic {2 * R['logistic_radius']}x{2 * R['logistic_radius']}, construction "
          f"{2 * R['construction_radius']}x{2 * R['construction_radius']}, drain {R['idle_w'] / 1e3:.0f} kW, "
          f"{R['charge_slots']} charging slots x {R['charge_w'] / 1e3:.0f} kW, input {R['input_w'] / 1e6:.0f} MW, "
          f"buffer {R['buffer_j'] / 1e6:.0f} MJ, {R['robot_slots']} robot stacks, {R['material_slots']} repair stacks")
    per_charge = B["energy_j"] * (B["charge_to"] - B["charge_from"])
    print(f"  construction robot: {B['speed']:.1f} tiles/s (+35/40/45% speed 1-3), {B['energy_j'] / 1e6:g} MJ, "
          f"{B['per_tile_j'] / 1e3:g} kJ/tile + {B['per_tick_j'] * 60 / 1e3:g} kW; one charge "
          f"{per_charge / 1e6:.2f} MJ = {per_charge / (B['per_tile_j'] + B['per_tick_j'] * 60 / B['speed']):.0f} tiles, "
          f"{per_charge / R['charge_w']:.1f} s on a slot")
    print(f"  personal roboport: radius {PERSONAL_ROBOPORT['construction_radius']}, "
          f"{PERSONAL_ROBOPORT['robots']} robots, {PERSONAL_ROBOPORT['shape']} in modular armor")

    print("\n== Networks (layout from today's plans; not saved)")
    rows = [("(a) bus + depots = robots-1", robots_1),
            ("(b) a v2 block: slot A (v2-red + v2-green)",
             lambda: network("robots-v2a", ["v2-red", "v2-green"], bots=100, hub_near=(205, -40))),
            ("(b') v2 labs (v2-labs + v2-labs-2)",
             lambda: network("robots-v2labs", ["v2-labs", "v2-labs-2"], bots=100, hub_near=(165, -200)))]
    port_raw, _ = rec.raw({"roboport": 1})
    bot_raw, _ = rec.raw({"construction-robot": 1})
    for label, fn in rows:
        try:
            p, rep = fn()
        except (SystemExit, ValueError, OSError) as problem:
            print(f"  {label}: {problem}")
            continue
        bill = p.bill()
        n = bill.get("roboport", 0)
        bots = sum(e.get("put", {}).get("construction-robot", 0) for e in p.entities)
        total = Counter()
        for item, k in bill.items():
            raw, _ = rec.raw({item: k})
            total.update(raw)
        total.update({k: v * bots for k, v in bot_raw.items()})
        ents = rep["points"]
        to_hub, home = mean_distance(plan_points(ROBOTS_1) if "robots-1" in p.name else
                                     plan_points(["v2-red", "v2-green"]) if "v2a" in p.name else
                                     plan_points(["v2-labs", "v2-labs-2"]), rep["roboports"],
                                     rep["chests"] or rep["roboports"])
        trip = (to_hub * 2 + home) / ROBOT["speed"]   # roboport -> storage -> entity -> nearest roboport
        rate = bots / trip
        watts = n * ROBOPORT["idle_w"] + rate * (to_hub * 2 + home) * ROBOT["per_tile_j"] + bots * 3e3
        print(f"  {label}: {n} roboports, {bill.get('small-electric-pole', 0)} poles, {bill.get('storage-chest', 0)} "
              f"storage chests, {bots} robots; covers {rep['covered']}/{ents} entity tiles"
              + ("" if not p.problems else f"; PROBLEMS: {'; '.join(p.problems)[:300]}"))
        print(f"      cost: {_fmt(total)} (iron-eq {iron_equivalent(total):,.0f})")
        print(f"      trip: storage->entity {to_hub:.0f} tiles, entity->roboport {home:.0f}: {trip:.0f} s a job; "
              f"{bots} robots build {rate:.1f}/s ({rate / WALKER_RATE:.1f}x the six walkers), "
              f"{rate * 1.35:.1f}/s with speed-1; power ~{watts / 1e6:.1f} MW while building")
    print("\n  walkers today: ~1 entity/s for six builders, trips and hand-crafting included; they die in fights.")
    print("  robots need the items already made: hand-crafting by couriers stays the limit until a mall feeds"
          " the network (see docs/robots.md).")


# --- the game: coverage, ghosts, status ---------------------------------------------------

def roboport_sites():
    """Roboport centres: what plans/robots-*.json lay out and what the map (world.db) shows."""
    out = set()
    for path in PLANS.glob("robots-*.json"):
        try:
            for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
                if e["item"] == "roboport":
                    out.add((e["x"], e["y"]))
        except (OSError, ValueError, KeyError):
            pass
    try:
        db = _db()
        out.update((x, y) for x, y in db.execute("select x, y from entity where name = 'roboport' and force = 'player'"))
        db.close()
    except sqlite3.Error:
        pass
    return sorted(out)


def hub_chests():
    """Storage chests of the robots plans that couriers fill: [(chest (x, y), stand (x, y))]."""
    out = []
    for path in sorted(PLANS.glob("robots-*.json")):
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e.get("role") == "hub":
                out.append(((e["x"], e["y"]), tuple(e["stand"])))
    return out


def covered(x, y, sites):
    return any(abs(x - sx) <= REACH and abs(y - sy) <= REACH for sx, sy in sites)


GHOST_LUA = r'''
local p = helpers.json_to_table([==[%s]==])
local s, f = game.surfaces[1], game.forces.player
local out = {exists = {}, ghost = {}, place = {}, upgrade = {}, uncovered = {}, blocked = {}, waiting = {},
             walker = {}, wild = 0, ports = 0, stock = {}, researched = f.technologies["construction-robotics"].researched}
local ports = {}
for _, q in ipairs(p.sites) do
  local r = s.find_entity("roboport", q)
  if r then ports[#ports + 1] = r end
end
out.ports = #ports
local R = p.reach
local function covered(x, y)
  if p.assume then return true end
  for _, r in ipairs(ports) do
    if math.abs(r.position.x - x) <= R and math.abs(r.position.y - y) <= R then return true end
  end
  return false
end
local real = not p.dry and out.researched
for _, ent in ipairs(p.entities) do
  local item = prototypes.item[ent.item]
  local proto = item and item.place_result
  if not proto then
    out.blocked[#out.blocked + 1] = {ent.i, "not placeable: " .. ent.item}
  else
    local here, lower = standing(s, proto, ent.x, ent.y)
    if here and not lower then
      out.exists[#out.exists + 1] = ent.i
    elseif not covered(ent.x, ent.y) then
      out.uncovered[#out.uncovered + 1] = ent.i
    elseif lower then
      if here.to_be_upgraded() then
        out.ghost[#out.ghost + 1] = ent.i
      else
        if real then here.order_upgrade{target = proto.name, force = f} end
        out.upgrade[#out.upgrade + 1] = ent.i
      end
    elseif s.find_entities_filtered{ghost_name = proto.name, position = {ent.x, ent.y}, force = f, limit = 1}[1] then
      out.ghost[#out.ghost + 1] = ent.i
    else
      local dir = defines.direction[ent.dir or "north"]
      local b = proto.collision_box
      local r = math.max(-b.left_top.x, -b.left_top.y, b.right_bottom.x, b.right_bottom.y)
      local area = {{ent.x - r, ent.y - r}, {ent.x + r, ent.y + r}}
      local wild = s.find_entities_filtered{area = area, type = {"tree", "simple-entity"}}
      for _, w in pairs(wild) do
        if real and not w.to_be_deconstructed() then w.order_deconstruction(f) end
      end
      out.wild = out.wild + #wild
      local ok = s.can_place_entity{name = proto.name, position = {ent.x, ent.y}, direction = dir, force = f,
                                    build_check_type = defines.build_check_type.manual_ghost}
      if not ok and #wild > 0 then
        out.waiting[#out.waiting + 1] = ent.i         -- the trees go first; the next pass places it
      elseif not ok then
        local what = {}
        for _, o in pairs(s.find_entities_filtered{area = area}) do
          if o.type ~= "character" and o.type ~= "item-entity" and o.type ~= "corpse" then what[#what + 1] = o.name end
        end
        out.blocked[#out.blocked + 1] = {ent.i, "blocked by " .. (#what > 0 and table.concat(what, ",", 1, math.min(#what, 3)) or "terrain")}
      elseif not real then
        out.place[#out.place + 1] = ent.i
      else
        local g = s.create_entity{name = "entity-ghost", inner_name = proto.name, position = {ent.x, ent.y},
                                  direction = dir, force = f, type = ent.ug,
                                  build_check_type = defines.build_check_type.manual_ghost}
        if not g then
          out.blocked[#out.blocked + 1] = {ent.i, "the game refused the ghost"}
        elseif ent.recipe then
          local set = pcall(function() g.set_recipe(ent.recipe) end)
          local got = set and select(2, pcall(function() local r = g.get_recipe() return r and r.name end))
          if got ~= ent.recipe then
            g.destroy()                                    -- a machine without its recipe: leave it to the walkers
            out.walker[#out.walker + 1] = ent.i
          else
            out.place[#out.place + 1] = ent.i
          end
        else
          out.place[#out.place + 1] = ent.i
        end
      end
    end
  end
end
-- What the network holds of the items asked about (through the first roboport found).
local net = ports[1] and ports[1].logistic_network
if net then
  for _, name in ipairs(p.items) do out.stock[name] = net.get_item_count(name) end
end
rcon.print(helpers.table_to_json(out))
'''

CHUNK = 250   # entities per RCON call


def robot_entities(plan):
    """Indices of the plan entities robots may build: no `put`, `bar` or `replace` (those need a
    character), and an inserter's `drop` turned into its direction."""
    out = []
    for i, e in enumerate(plan["entities"]):
        if e.get("put") or e.get("bar") or e.get("replace"):
            continue
        out.append(i)
    return out


def ghost_payload(plan, indices):
    ents = []
    for i in indices:
        e = plan["entities"][i]
        d = {"i": i, "item": e["item"], "x": e["x"], "y": e["y"]}
        if e.get("drop"):
            d["dir"] = DROP_DIR[e["drop"]]
        elif e.get("dir"):
            d["dir"] = e["dir"]
        for k in ("ug", "recipe"):
            if e.get(k):
                d[k] = e[k]
        ents.append(d)
    return ents


def ghost(plan, indices=None, dry=True, assume=False, sites=None):
    """Ghosts (and upgrade and tree orders) for the plan entities `indices` (default: every one
    robots may build). Real only when construction-robotics is researched and not `dry`; only
    inside the construction area of a roboport that stands. Returns the merged Lua report
    (lists of entity indices per outcome)."""
    from .build import STANDING, lua_json
    indices = robot_entities(plan) if indices is None else list(indices)
    sites = roboport_sites() if sites is None else sites
    items = sorted({plan["entities"][i]["item"] for i in indices})
    merged = {"exists": [], "ghost": [], "place": [], "upgrade": [], "uncovered": [], "blocked": [], "waiting": [],
              "walker": [], "wild": 0, "ports": 0, "stock": {}, "researched": False}
    if not indices:
        return merged
    order = sorted(indices, key=lambda i: (plan["entities"][i]["x"], plan["entities"][i]["y"]))
    for k in range(0, len(order), CHUNK):
        part = order[k:k + CHUNK]
        payload = {"entities": ghost_payload(plan, part), "sites": [list(s) for s in sites], "reach": REACH,
                   "dry": dry, "assume": assume, "items": items if k == 0 else []}
        got = lua_json(STANDING + GHOST_LUA % json.dumps(payload))
        for key in ("exists", "ghost", "place", "upgrade", "uncovered", "blocked", "waiting", "walker"):
            v = got.get(key)
            merged[key] += v if isinstance(v, list) else []
        merged["wild"] += got.get("wild", 0)
        merged["ports"] = max(merged["ports"], got.get("ports", 0))
        merged["researched"] = got.get("researched", False)
        if isinstance(got.get("stock"), dict):
            merged["stock"].update(got["stock"])
    return merged


def print_ghost(path, dry=True, assume=False):
    from .build import load_plan
    plan = load_plan(path)
    r = ghost(plan, dry=dry, assume=assume)
    skipped = len(plan["entities"]) - len(robot_entities(plan))
    real = not dry and r["researched"]
    verb = "placed" if real else "would place"
    print(f"{plan.get('name', path)}: {len(plan['entities'])} entities; {skipped} left to walkers (put/bar/replace); "
          f"{r['ports']} roboports standing; construction-robotics {'researched' if r['researched'] else 'NOT researched'}")
    print(f"  stand {len(r['exists'])}, ghost already {len(r['ghost'])}, {verb} {len(r['place'])} ghosts, "
          f"{len(r['upgrade'])} upgrade orders, {r['wild']} trees/rocks to mark, waiting on trees {len(r['waiting'])}, "
          f"outside coverage {len(r['uncovered'])}, blocked {len(r['blocked'])}, recipe ghosts refused {len(r['walker'])}")
    for i, why in r["blocked"][:15]:
        e = plan["entities"][i]
        print(f"  blocked: {e['item']} at {e['x']},{e['y']}: {why}")
    need = Counter(plan["entities"][i]["item"] for i in r["place"] + r["upgrade"])
    if need:
        print("  items robots will need: " + ", ".join(f"{n} {k}" for k, n in need.most_common()))
    if not dry and not r["researched"]:
        print("  nothing placed: construction-robotics is not researched")
    return r


STATUS_LUA = r'''
local p = helpers.json_to_table([==[%s]==])
local s = game.surfaces[1]
local f = game.forces.player
local out = {researched = f.technologies["construction-robotics"].researched, ports = 0, nets = {}, ghosts = 0,
             need = {}, unpowered = 0, progress = f.technologies["construction-robotics"].researched and 1 or nil}
if f.current_research then out.current = f.current_research.name end
local seen = {}
for _, q in ipairs(p.sites) do
  local r = s.find_entity("roboport", q)
  if r then
    out.ports = out.ports + 1
    if r.energy < 1e6 then out.unpowered = out.unpowered + 1 end
    local n = r.logistic_network
    if n and not seen[n.network_id] then
      seen[n.network_id] = true
      local charging, waiting = 0, 0
      for _, c in pairs(n.cells) do
        charging = charging + c.charging_robot_count
        waiting = waiting + c.to_charge_robot_count
      end
      out.nets[#out.nets + 1] = {id = n.network_id, all = n.all_construction_robots, free = n.available_construction_robots,
                                 charging = charging, waiting = waiting, ports = #n.cells}
    end
    -- Ghosts in this roboport's square (110 x 110: bounded), counted once per position.
    if out.ghosts < p.limit then
      local R = 55
      for _, g in pairs(s.find_entities_filtered{area = {{q[1] - R, q[2] - R}, {q[1] + R, q[2] + R}}, type = "entity-ghost", force = f, limit = p.limit}) do
        local k = g.position.x .. "," .. g.position.y
        if not seen[k] then
          seen[k] = true
          out.ghosts = out.ghosts + 1
          local it = g.ghost_prototype.items_to_place_this
          if it and it[1] then out.need[it[1].name] = (out.need[it[1].name] or 0) + (it[1].count or 1) end
        end
      end
    end
  end
end
local first = nil
for _, q in ipairs(p.sites) do first = first or s.find_entity("roboport", q) end
out.stock = {}
if first and first.logistic_network then
  for name, _ in pairs(out.need) do out.stock[name] = first.logistic_network.get_item_count(name) end
  out.stock["construction-robot"] = first.logistic_network.get_item_count("construction-robot")
  out.stock["repair-pack"] = first.logistic_network.get_item_count("repair-pack")
end
rcon.print(helpers.table_to_json(out))
'''


def status():
    from .build import lua_json
    sites = roboport_sites()
    return lua_json(STATUS_LUA % json.dumps({"sites": [list(s) for s in sites], "limit": 2000})), sites


def print_status():
    r, sites = status()
    print(f"construction-robotics: {'researched' if r['researched'] else 'not researched'}"
          + (f" (researching {r['current']})" if r.get("current") else "")
          + f"; roboports standing {r['ports']} of {len(sites)} planned/known"
          + (f", {r['unpowered']} without power" if r.get("unpowered") else ""))
    for n in r["nets"] if isinstance(r["nets"], list) else []:
        print(f"  network {n['id']}: {n['ports']} roboports, robots {n['all']} ({n['free']} free), "
              f"charging {n['charging']}, waiting to charge {n['waiting']}")
    need = r["need"] if isinstance(r["need"], dict) else {}
    stock = r["stock"] if isinstance(r["stock"], dict) else {}
    short = {k: v - stock.get(k, 0) for k, v in need.items() if v > stock.get(k, 0)}
    print(f"  ghosts {r['ghosts']}" + (": missing " + ", ".join(f"{k} {v}" for k, v in sorted(short.items(), key=lambda kv: -kv[1]))
                                       if short else (" (all materials in the network)" if need else "")))
    return r


# --- the foreman's ghost mode -------------------------------------------------------------

def deconstruct(doomed, dry=False):
    """Deconstruction orders for [{name, x, y}] inside coverage (robots carry the items to storage
    chests). Returns the ones outside coverage, for the walkers."""
    from .build import lua_json
    sites = roboport_sites()
    inside = [e for e in doomed if covered(e["x"], e["y"], sites)]
    outside = [e for e in doomed if not covered(e["x"], e["y"], sites)]
    if inside and not dry:
        got = lua_json(r'''
local s, f, n = game.surfaces[1], game.forces.player, 0
if not f.technologies["construction-robotics"].researched then rcon.print("0") return end
for _, e in ipairs(helpers.json_to_table([==[''' + json.dumps(inside[:500]) + r''']==])) do
  local t = s.find_entity(e.name, {e.x, e.y})
  if t and t.force == f and not t.to_be_deconstructed() then t.order_deconstruction(f) n = n + 1 end
end
rcon.print(tostring(n))''')
        if not got:
            return doomed
    return outside


def prepare(path, workers=1, partial=False):
    """build.prepare for a network: entities robots can build inside coverage are ghosted (at
    start) and their materials carried to the hub storage chest by one courier; the rest is
    walked as before. Without a working network this is exactly build.prepare.

    Returns (plan, info, jobs, left) like build.prepare. plan["_ghost"] lists the indices to
    ghost when the jobs start (see start), plan["_pending"] counts ghosts already waiting for
    robots (the plan is not finished, but it needs no builder)."""
    from . import build
    sites = roboport_sites()
    hubs = hub_chests()
    plan = build.load_plan(path)
    candidates = [i for i in robot_entities(plan) if covered(plan["entities"][i]["x"], plan["entities"][i]["y"], sites)]
    if not (sites and hubs and candidates):
        return build.prepare(path, workers, partial)
    r = ghost(plan, candidates, dry=True, sites=sites)
    if not r["researched"] or not r["ports"]:
        return build.prepare(path, workers, partial)
    robot = set(r["place"]) | set(r["upgrade"])
    waiting = set(r["ghost"])
    walk = [i for i in range(len(plan["entities"])) if i not in robot and i not in waiting]
    sub = {**plan, "entities": [plan["entities"][i] for i in walk]}
    info = build.survey(sub, extra=[plan["entities"][i]["item"] for i in robot])
    later = build.later_recipes(path)
    for ent, res in zip(sub["entities"], info["entities"]):
        if (ent["x"], ent["y"]) in later:
            res.pop("recipe", None)
    stock = build.Stock(info)
    jobs, left = build.arrange(sub, info, stock, workers, partial)
    # The courier: what the ghosts need beyond what the network holds, from the depots.
    have = Counter({k: v for k, v in r["stock"].items()})
    kit, ghosted = build.Kit(stock), []
    for i in sorted(robot, key=lambda i: i):
        item = plan["entities"][i]["item"]
        if have[item] > 0:
            have[item] -= 1
            ghosted.append(i)
            continue
        if kit.add({"item": item}):
            if not partial:
                raise SystemExit(f"cannot build: short of {item} for the robots")
            left += len(robot) - len(ghosted)
            break
        ghosted.append(i)
    if kit.need:
        chest, stand = min(hubs, key=lambda h: math.dist(h[0], (plan["entities"][ghosted[0]]["x"],
                                                                  plan["entities"][ghosted[0]]["y"])))
        cmds = build.fetch(kit, stand)
        cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 0.5})
        for item, n in kit.need.items():
            cmds.append({"type": "put", "x": chest[0], "y": chest[1], "item": item, "count": n})
        jobs.append((ghosted, kit, cmds))
    elif ghosted:
        jobs.append((ghosted, None, []))      # everything is in the network already: ghosts only
    plan["_ghost"], plan["_pending"] = ghosted, len(waiting)
    # Map the walker jobs' indices back onto the whole plan (build.describe counts them only).
    return plan, info, jobs, left


def start(plan, jobs):
    """Place the ghosts the prepare chose, then send the builders and the courier."""
    from . import build
    if plan.get("_ghost"):
        ghost(plan, plan["_ghost"], dry=False)
    walking = [j for j in jobs if j[2]]
    return build.start(walking) if walking else []


# --- main ---------------------------------------------------------------------------------

def main():
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("-")}
    args = [a for a in args if a not in flags]
    opt = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in flags if "=" in a}
    if not args:
        sys.exit(__doc__)
    cmd = args[0]
    if cmd == "cost":
        print_cost()
    elif cmd in ("network", "plan"):
        if cmd == "plan":
            p, rep = robots_1()
        else:
            if len(args) < 2:
                sys.exit(__doc__)
            p, rep = network(opt.get("--save", "robots-x"), args[1:], bots=int(opt.get("--bots", ROBOTS_1_BOTS)))
        if "-q" not in flags:
            print(p.draw(margin=1))
        print(f"{p.name}: {len(p.entities)} entities: {p.bill()}; roboports at {rep['roboports']}, hub {rep['hub']}; "
              f"covers {rep['covered']}/{rep['points']} plan tiles; one network: {rep['links_ok']}")
        if cmd == "plan" or "--save" in opt:
            print(p.save())
            from . import oil
            oil.check([p.name])
        elif p.problems:
            print("problems:\n  " + "\n  ".join(p.problems))
    elif cmd == "ghost":
        if len(args) < 2:
            sys.exit(__doc__)
        print_ghost(args[1], dry="--dry" in flags, assume="--assume-covered" in flags)
    elif cmd == "status":
        print_status()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
