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
  bin/robots verify PLAN              build.verify, and how many of the missing are ghosts waiting for robots
  bin/robots mall [--logistic] [--dry] [-q]
                                      plans/mall-1.json: the builder-supply mall (stage 1, today's research),
                                      the demand table from every plan, the depot entries for its chests
  bin/robots cover PLAN... [--save=NAME] [--bots=N] [--hub=X,Y]   cover(): a network over any plans
  bin/robots frontier [--save] [--max=N]
                                      queued plans inside coverage (robots now / with planned ports), and the
                                      ring of roboports that brings the first uncovered one in (--save writes
                                      plans/robots-ring-NN.json)
  bin/robots extend PLAN... [--save=NAME] [--max=N]   rings toward any plans
  bin/robots grid I J ...             roboport sites of v2 grid cells (docs/scale.md lattice)
  bin/robots status                   roboports, robots (free, charging), ghosts and missing materials
  bin/robots stray [--dry] [--names=A,B | --all]
                                      cancel entity-ghosts (gun-turret unless named) that no plan of the
                                      build queue, the plan graph or a fresh plan file has within 1.5 tiles,
                                      read in one box per standing roboport (the deconstruction planner's
                                      cancel; the director runs it hourly). --dry only counts
  bin/robots fab [--dry] [-q]         plans/robots-fab.json: the robot factory (frames, electric engines,
                                      batteries, circuits, advanced circuits for roboports) east of the
                                      bus; robots go by inserter into its roboport
  bin/robots cloud [--save] [--max=N] the cloud rule: polluted chunks (+ one spacing) outside the construction area and
                                      the next ring of roboports that covers them (--save: plans/robots-ring-NN.json)
  bin/robots feed [--dry]             plans/robots-feed.json: capped passive providers fed from depot chests in coverage
  bin/robots fab2 [--dry] [-q]        plans/robots-fab-2.json: the 18 robots/min block (own input lanes)
  bin/robots depot [--dry] [-q]       plans/robots-depot.json: barred depot chests tapped off the plastic and
                                      advanced-circuit lanes (roboports are hand-crafted from them)
  bin/robots link [--dry]             plans/robots-link.json: roboports joining every planned network to
                                      the fab's, so one network's robots build all of them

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
    # Wire to a pole that stands, or to one of the covered plans (they are built before robots
    # matter there; a network over unbuilt plans would otherwise run long wires back to the base).
    world_poles = [t for t, n in world.solid.items() if n in POLES] + sorted(plan_poles(names))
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
    for key in sorted(nodes, key=lambda k: (k[1], k[0])):
        cx, cy = nodes[key]
        best = site(key, cx, cy)
        if best is None:
            problems.append(f"no free 4x4 ground within {2 * SNAP} tiles of ({cx}, {cy})")
            continue
        _, x, y, pole = best
        hub = key == hub_key
        # The roboport first: a partial build stops at it until construction-robotics is done,
        # instead of laying poles to nowhere. The hub's own roboport comes after its chests.
        # Saved order: the hub first (walkers bootstrap it: pole, chests, roboport with the robots,
        # repair packs), then the others by grid steps from the hub, so that each one is inside the
        # construction area of one before it and robots can build it.
        ring_no = 10 * max(abs(key[0] - hub_key[0]), abs(key[1] - hub_key[1]))
        p.phase = 2 if hub else ring_no + 10
        p.add("roboport", x, y, **({"put": {"construction-robot": bots}} if hub and bots else {}))
        p.phase = 2 if hub else ring_no + 10
        if pole:
            q = nearest_pole(pole)
            before = len(p.entities)
            p.add("small-electric-pole", *pole)
            if q:
                p.wire(pole, q)
            report["wire_poles"] += len(p.entities) - before
        placed[key] = ((x + 2, y + 2), hub)
        report["roboports"].append((x + 2, y + 2))
        if hub:
            report["hub"] = (x + 2, y + 2)
            got = chests(x, y, 3, lambda k: (3, {"put": {"repair-pack": 100}}) if k == 2 else (1, {}))
            if got < 3:
                problems.append(f"hub at ({x + 2}, {y + 2}): room for only {got} storage chests")
        elif not chests(x, y, 1, lambda k: (ring_no + 11, {})):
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


# --- growing the network: rings and the frontier ----------------------------------------------
#
# After the first roboport (walkers bootstrap it, with its robots), the network only grows by
# rings: every new roboport stands at most LINK (50) from one that is already there or planned,
# so it is inside that one's construction area (55): robots build the next ring themselves.
# The pole of each new roboport is wired to the nearest pole (world or robots plans), and the
# wire is checked to stay inside the coverage too.

STEP = SPACING              # how far a ring roboport stands from its parent (46: links at 50)
DIRS8 = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]


def plan_poles(names):
    out = set()
    for n in names:
        path = Path(n) if str(n).endswith(".json") else PLANS / f"{n}.json"
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] == "small-electric-pole":
                out.add((math.floor(e["x"]), math.floor(e["y"])))
    return out


def planned_poles():
    out = set()
    for path in PLANS.glob("robots-*.json"):
        try:
            for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
                if e["item"] in POLES:
                    out.add((math.floor(e["x"]), math.floor(e["y"])))
        except (OSError, ValueError, KeyError):
            pass
    return out


def extend(names, name, sites=None, limit=40, extra_points=(), chests=1):
    """Roboports to add so that the plans `names` come inside coverage, grown ring by ring from
    `sites` (default: every roboport standing or planned). Each new port links to one placed
    before it. Returns (layout.Plan, report); report["added"] in build order (nearest first)."""
    from .layout import Plan
    # Only ports joined to the fab's network (logistic areas within LINK, port by port) count:
    # the robots live there. A port of another group covers nothing until the chain reaches
    # it; then its whole group joins. (2026-12-20: robots-ring-north was grown from every port
    # standing or planned, whatever its network; it stood complete in four pieces with gaps of
    # 91, 96 and 285 tiles, no robot could enter and 1,634 robots idled at home.)
    others = []
    if sites is None:
        sites, others = joined_sites()
    sites = list(sites)
    points = {pt for pt in plan_points(names) | set(extra_points) if not covered(pt[0], pt[1], sites)}
    p = Plan(name, f"roboport ring(s) toward {', '.join(names)}: every port within {LINK} of one standing or "
                   "planned, so robots build it; each with a pole wired to the grid")
    world = p.world
    # Wire only to poles that stand or belong to a roboport plan (built before this one). Never
    # to a pole of the plans the ring is for: the ring exists so that robots build those, so its
    # ports need power first. (2026-12-20: five ports at x=-159 were wired toward the unbuilt
    # pole line of oil-f-m166-m1380 and stood without power, 15 tiles from the grid.)
    poles = [t for t, n in world.solid.items() if n in POLES] + sorted(planned_poles())
    size = ROBOPORT["size"]
    ring = lambda x, y: ([(x - 1, y + k) for k in range(size)] + [(x + size, y + k) for k in range(size)]
                         + [(x + k, y - 1) for k in range(size)] + [(x + k, y + size) for k in range(size)])
    report = {"added": [], "left": 0, "walk_poles": 0, "start": len(points)}
    if not sites:
        report["left"] = len(points)
        p.problems.append("no roboport stands or is planned: walkers build the first one (bin/robots plan)")
        return p, report

    def gain(c):
        return sum(1 for q in points if abs(q[0] - c[0]) <= REACH and abs(q[1] - c[1]) <= REACH)

    def free_site(cx, cy, parent):
        best = None
        for dx in range(-SNAP, SNAP + 1):
            for dy in range(-SNAP, SNAP + 1):
                x, y = cx - 2 + dx, cy - 2 + dy
                c = (x + 2, y + 2)
                if abs(c[0] - parent[0]) > LINK or abs(c[1] - parent[1]) > LINK:
                    continue
                if not all(p._can(x + i, y + j) for i in range(size) for j in range(size)):
                    continue
                pole = None if any(world.solid.get(t) in POLES for t in ring(x, y)) else \
                    next((t for t in ring(x, y) if p._can(*t)), "none")
                if pole == "none":
                    continue
                score = math.hypot(dx, dy) + 0.5 * sum(1 for i in range(size) for j in range(size)
                                                       if (x + i, y + j) in world.ore)
                if best is None or score < best[0]:
                    best = (score, x, y, pole)
        return best

    tried = set()
    danger, start = enemy_grid(), hub()
    while points and len(report["added"]) < limit:
        best = None
        for parent in sites:
            for dx, dy in DIRS8:
                c = (parent[0] + dx * STEP, parent[1] + dy * STEP)
                if any(abs(c[0] - s[0]) < STEP / 2 and abs(c[1] - s[1]) < STEP / 2 for s in sites + others) or c in tried:
                    continue        # a port stands about there already, or there is no ground
                if unsafe_flight(c, danger, start):
                    continue        # a port behind a nest sends every robot over the worms
                g = gain(c)
                # Toward the target when nothing is in reach yet: the nearest step to the points.
                near = min(math.dist(c, q) for q in points)
                score = (g, -near)
                if best is None or score > best[0]:
                    best = (score, c, parent)
        if best is None:
            break
        _, c, parent = best
        spot = free_site(c[0], c[1], parent)
        if spot is None:
            tried.add(c)
            report.setdefault("no_ground", []).append(c)
            if len(report["no_ground"]) > 20:
                break
            continue
        _, x, y, pole = spot
        centre = (x + 2, y + 2)
        p.add("roboport", x, y)
        if pole:
            p.add("small-electric-pole", *pole)
            q = min(poles, key=lambda t: abs(t[0] - pole[0]) + abs(t[1] - pole[1])) if poles else None
            if q:
                before = len(p.entities)
                p.wire(pole, q)
                for e in p.entities[before:]:
                    if not covered(e["x"], e["y"], sites + [centre]):
                        report["walk_poles"] += 1
            poles.append(pole)
        for t in ring(x, y)[::-1]:
            if chests and p._can(*t):
                stand = next((u for u in ((t[0] + 1, t[1]), (t[0] - 1, t[1]), (t[0], t[1] + 1), (t[0], t[1] - 1))
                              if p._can(*u) and not (x <= u[0] < x + size and y <= u[1] < y + size)), None)
                if stand:
                    p.add("storage-chest", *t, role="hub", stand=[stand[0] + 0.5, stand[1] + 0.5])
                    p.held.add(stand)
                    break
        sites.append(centre)
        report["added"].append(centre)
        reached, grew = [centre], True
        while grew:   # groups the chain has reached join the network, with all they cover
            near = [o for o in others if any(abs(o[0] - a[0]) <= LINK and abs(o[1] - a[1]) <= LINK for a in sites)]
            grew = bool(near)
            for o in near:
                others.remove(o)
                sites.append(o)
                reached.append(o)
        points = {q for q in points if not any(abs(q[0] - c[0]) <= REACH and abs(q[1] - c[1]) <= REACH for c in reached)}
    report["left"] = len(points)
    if points:
        p.problems.append(f"{len(points)} plan tiles still outside coverage after {len(report['added'])} roboports")
    return p, report


def joined_sites(root=None):
    """(ports joined to the network at `root`, the other ports): every roboport standing or
    planned (roboport_sites), split by groups_of. `root` defaults to the robot fab's roboport,
    else the largest group counts as the network."""
    sites = roboport_sites()
    if not sites:
        return [], []
    if root is None:
        fabp = PLANS / f"{FAB_NAME}.json"
        try:
            root = next(((e["x"], e["y"]) for e in json.loads(fabp.read_text(encoding="utf-8"))["entities"]
                         if e["item"] == "roboport"), None)
        except (OSError, ValueError, KeyError):
            root = None
    groups = groups_of(sites)
    main = next((g for g in groups if root in g), None) or max(groups, key=len)
    return list(main), [s for g in groups if g is not main for s in g]


def groups_of(centres):
    """The roboport centres split into networks (logistic areas joined: LINK)."""
    left, out = list(centres), []
    while left:
        group, stack = [left.pop(0)], None
        stack = list(group)
        while stack:
            a = stack.pop()
            near = [b for b in left if abs(b[0] - a[0]) <= LINK and abs(b[1] - a[1]) <= LINK]
            for b in near:
                left.remove(b)
                group.append(b)
                stack.append(b)
        out.append(group)
    return out


def link(name="robots-link", root=None, save=False):
    """Roboports that join every planned or standing network to the one at `root` (default: the
    robot fab's roboport, where the robots are made), so there is one network and its robots
    build everything the others cover. A straight chain toward the nearest port of each other
    network, one port per STEP, each on free ground within SNAP of its point and within LINK of
    the one before (so robots build the chain from the root outward). Each port gets a pole
    wired to the nearest pole. Returns (Plan, report)."""
    from .layout import Plan
    sites = roboport_sites()
    if root is None:
        fabp = PLANS / f"{FAB_NAME}.json"
        ports = [(e["x"], e["y"]) for e in json.loads(fabp.read_text(encoding="utf-8"))["entities"]
                 if e["item"] == "roboport"] if fabp.exists() else []
        root = ports[0] if ports else (sites[0] if sites else None)
    p = Plan(name, f"roboports joining every robot network to the one at {root}: one network, robots built in "
                   f"{FAB_NAME} reach all of them; agent/robots.py link()")
    report = {"added": [], "joined": [], "problems": []}
    if root is None:
        p.problems.append("no roboport planned")
        return p, report
    world = p.world
    poles = [t for t, n in world.solid.items() if n in POLES] + sorted(planned_poles())
    size = ROBOPORT["size"]
    ring = lambda x, y: ([(x - 1, y + k) for k in range(size)] + [(x + size, y + k) for k in range(size)]
                         + [(x + k, y - 1) for k in range(size)] + [(x + k, y + size) for k in range(size)])
    nets = groups_of([s for s in sites if s != root])
    joined = [root]
    for g in [n for n in nets if not any(abs(a[0] - b[0]) <= LINK and abs(a[1] - b[1]) <= LINK
                                         for a in n for b in [root])]:
        a, b = min(((a, b) for a in joined for b in g), key=lambda ab: math.dist(*ab))
        chain, cur = [], a
        while abs(b[0] - cur[0]) > LINK or abs(b[1] - cur[1]) > LINK:
            d = max(abs(b[0] - cur[0]), abs(b[1] - cur[1]))
            k = min(STEP, d - STEP / 2) / d
            want = (round(cur[0] + (b[0] - cur[0]) * k), round(cur[1] + (b[1] - cur[1]) * k))
            best = None
            for dx in range(-SNAP, SNAP + 1):
                for dy in range(-SNAP, SNAP + 1):
                    x, y = want[0] - 2 + dx, want[1] - 2 + dy
                    c = (x + 2, y + 2)
                    if abs(c[0] - cur[0]) > LINK or abs(c[1] - cur[1]) > LINK:
                        continue
                    if not all(p._can(x + i, y + j) for i in range(size) for j in range(size)):
                        continue
                    pole = next((t for t in ring(x, y) if p._can(*t)), None)
                    if pole is None:
                        continue
                    score = math.hypot(dx, dy) - 0.01 * (max(abs(b[0] - c[0]), abs(b[1] - c[1])) < d)
                    if best is None or score < best[0]:
                        best = (score, x, y, pole)
            if best is None:
                report["problems"].append(f"no ground for a roboport near {want} (from {cur} toward {b})")
                break
            _, x, y, pole = best
            p.phase = len(report["added"])
            p.add("roboport", x, y)
            p.add("small-electric-pole", *pole)
            q = min(poles, key=lambda t: abs(t[0] - pole[0]) + abs(t[1] - pole[1]))
            p.wire(pole, q)
            poles.append(pole)
            cur = (x + 2, y + 2)
            chain.append(cur)
            report["added"].append(cur)
        joined += g + chain
        report["joined"].append((b, len(chain)))
    p.problems += report["problems"]
    if save and report["added"] and not p.problems:
        print(p.save())
    return p, report


def queue_coverage():
    """Every plan of config/build-queue.json: share of its entity tiles inside the coverage of the
    roboports that stand (world.db) and of those standing or planned (plans/robots-*.json)."""
    queue = json.loads((ROOT / "config" / "build-queue.json").read_text(encoding="utf-8"))
    db = _db()
    built = [(x, y) for x, y in db.execute("select x, y from entity where name = 'roboport' and force = 'player'")]
    db.close()
    planned = roboport_sites()
    rows = []
    for n in queue:
        path = PLANS / f"{n}.json"
        if not path.exists():
            continue
        pts = plan_points([n])
        if not pts:
            continue
        now = sum(1 for q in pts if covered(q[0], q[1], built))
        later = sum(1 for q in pts if covered(q[0], q[1], planned))
        rows.append((n, len(pts), now, later))
    return rows


RING = "robots-ring"


def next_ring_name():
    k = 1
    while (PLANS / f"{RING}-{k:02d}.json").exists():
        k += 1
    return f"{RING}-{k:02d}"


def frontier(save=False, limit=12, quiet=False):
    """Which queued plans robots reach, and the ring that brings the next one in. With `save`
    the ring is written as plans/robots-ring-NN.json (the scheduler puts robots-* rings first:
    robots build them, and then the plan behind them)."""
    rows = queue_coverage()
    target = None
    if not quiet:
        print(f"{'plan':28} {'tiles':>6} {'robots now':>11} {'+ planned':>10}")
    for n, total, now, later in rows:
        if not quiet:
            print(f"  {n:26} {total:6} {100 * now / total:10.0f}% {100 * later / total:9.0f}%")
        if target is None and later < total and not n.startswith("robots-"):
            target = n
    if target is None:
        print("every queued plan is inside the planned coverage")
        return None
    name = next_ring_name()
    p, rep = extend([target], name, limit=limit)
    print(f"next: {target}: {rep['start']} tiles outside; {name} adds {len(rep['added'])} roboports "
          f"{rep['added']}" + (f", {rep['left']} tiles still outside" if rep["left"] else "")
          + (f", {rep['walk_poles']} poles outside coverage (walkers)" if rep["walk_poles"] else "")
          + (f"; no ground at {rep['no_ground']}" if rep.get("no_ground") else ""))
    if save and rep["added"]:
        p.problems = [q for q in p.problems if "still outside" not in q]
        print(p.save())
        from . import oil
        oil.check([p.name])
    return p, rep


# --- the cloud rule (2026-12-20) ------------------------------------------------------------
# The user's standing rule: the network's construction area is always larger than the pollution
# cloud. Biters attack only what the cloud reaches, so every polluted chunk lies inside some
# roboport's construction square, and the cover reaches one roboport spacing beyond the cloud:
# robots repair and rebuild every spot that can be hit. cloud_cover() reads the polluted chunks
# (one get_pollution per generated chunk inside the factory box plus a margin: bounded), lays
# roboports on a lattice of SPACING from the fab's roboport outward (each within LINK of one
# placed before it: one network, and the robots build it), a medium pole each wired to the
# nearest pole (a pole line where the cloud is far from power), and writes the next ring plan.
# A roboport is never placed inside a nest's circle (agent/safepath.py): those chunks are the
# assault's job and are reported. The director calls it every few minutes; uncovered chunks
# raise an attention item.
CLOUD_LUA = r"""
local a = helpers.json_to_table([==[%s]==])
local s = game.surfaces[1]
local out = {chunks = {}, radius = prototypes.entity["roboport"].construction_radius,
             logistic = prototypes.entity["roboport"].logistic_radius}
for cx = a[1], a[3] do
  for cy = a[2], a[4] do
    if s.is_chunk_generated{cx, cy} and s.get_pollution{cx * 32 + 16, cy * 32 + 16} > 0 then
      out.chunks[#out.chunks + 1] = {cx, cy}
    end
  end
end
rcon.print(helpers.table_to_json(out))
"""
CLOUD_MARGIN = 64        # tiles round the factory box (world.db meta base_box) that are read
CLOUD_ANCHOR = (108, -194)   # the fab's roboport: the lattice runs through it
CLOUD_PLAN_MAX = 30      # roboports in one ring plan (the scheduler puts robots-ring-* first)
CLOUD_SAMPLE = 8         # tiles between the points that stand for a chunk (and the margin round it)


def cloud_chunks():
    """(polluted chunks [(cx, cy)], roboport construction radius, logistic radius) from the game."""
    from .rcon import lua
    db = _db()
    row = db.execute("select value from meta where key = 'base_box'").fetchone()
    db.close()
    x1, y1, x2, y2 = (float(v) for v in row[0].split()) if row else (-512, -512, 512, 512)
    box = [math.floor((x1 - CLOUD_MARGIN) / 32), math.floor((y1 - CLOUD_MARGIN) / 32),
           math.floor((x2 + CLOUD_MARGIN) / 32), math.floor((y2 + CLOUD_MARGIN) / 32)]
    if (box[2] - box[0] + 1) * (box[3] - box[1] + 1) > 20000:
        raise SystemExit(f"cloud: the box {box} is too large for one call")
    got = json.loads(lua(CLOUD_LUA % json.dumps(box), timeout=30))
    return [tuple(c) for c in got.get("chunks") or []], got.get("radius", ROBOPORT["construction_radius"]), \
        got.get("logistic", ROBOPORT["logistic_radius"] if "logistic_radius" in ROBOPORT else 25)


def chunk_points(chunks, margin):
    """Sample tiles of the chunks grown by `margin` on every side (CLOUD_SAMPLE apart)."""
    pts = set()
    for cx, cy in chunks:
        x0, y0 = cx * 32 - margin, cy * 32 - margin
        n = (32 + 2 * margin) // CLOUD_SAMPLE
        for i in range(n + 1):
            for j in range(n + 1):
                pts.add((x0 + min(i * CLOUD_SAMPLE, 32 + 2 * margin), y0 + min(j * CLOUD_SAMPLE, 32 + 2 * margin)))
    return pts


def chunk_covered(c, sites, reach):
    x0, y0 = c[0] * 32, c[1] * 32
    corners = [(x0, y0), (x0 + 31, y0), (x0, y0 + 31), (x0 + 31, y0 + 31), (x0 + 16, y0 + 16)]
    return all(any(abs(x - sx) <= reach and abs(y - sy) <= reach for sx, sy in sites) for x, y in corners)


def cloud_cover(save=False, limit=CLOUD_PLAN_MAX, quiet=False, chunks=None):
    """The next ring plan that brings the polluted chunks (plus one SPACING) inside the network's
    construction area. Returns a report dict; with `save`, writes plans/robots-ring-NN.json."""
    from collections import deque
    from . import safepath
    from .layout import Plan
    if chunks is None:
        chunks, radius, _ = cloud_chunks()
    else:
        radius = ROBOPORT["construction_radius"]
    reach = radius - 2
    nests = safepath.load()
    sites = roboport_sites()
    standing = []
    try:
        db = _db()
        standing = [tuple(r) for r in db.execute("select x, y from entity where name = 'roboport' and force = 'player'")]
        db.close()
    except sqlite3.Error:
        pass
    rep = {"chunks": len(chunks), "uncovered_now": [c for c in chunks if not chunk_covered(c, standing, reach)],
           "uncovered_planned": [c for c in chunks if not chunk_covered(c, sites, reach)], "added": [], "nest_chunks": [],
           "plan": None, "radius": radius}
    points = {q for q in chunk_points(chunks, SPACING)
              if not any(abs(q[0] - sx) <= reach and abs(q[1] - sy) <= reach for sx, sy in sites)}
    in_nest = {q for q in points if safepath.near(q, nests)}
    rep["nest_chunks"] = sorted({(math.floor(q[0] / 32), math.floor(q[1] / 32)) for q in in_nest} & set(chunks))
    points -= in_nest
    ax, ay = CLOUD_ANCHOR
    node_of = lambda q: (round((q[0] - ax) / SPACING), round((q[1] - ay) / SPACING))
    centre = lambda n: (ax + n[0] * SPACING, ay + n[1] * SPACING)
    need = {node_of(q) for q in points}
    if not need:
        rep["left"] = 0
        _cloud_attention(rep)
        return rep
    # Lattice nodes, breadth first from the nodes that link to a roboport standing or planned.
    lo_i, hi_i = min(n[0] for n in need) - 3, max(n[0] for n in need) + 3
    lo_j, hi_j = min(n[1] for n in need) - 3, max(n[1] for n in need) + 3
    for sx, sy in sites:
        n = node_of((sx, sy))
        lo_i, hi_i, lo_j, hi_j = min(lo_i, n[0]), max(hi_i, n[0]), min(lo_j, n[1]), max(hi_j, n[1])
    taken = lambda n: any(abs(centre(n)[0] - sx) < SPACING / 2 and abs(centre(n)[1] - sy) < SPACING / 2 for sx, sy in sites)
    roots = {}
    for i in range(lo_i, hi_i + 1):
        for j in range(lo_j, hi_j + 1):
            n = (i, j)
            if taken(n):
                continue
            c = centre(n)
            near = [sxy for sxy in sites if abs(c[0] - sxy[0]) <= LINK - SNAP and abs(c[1] - sxy[1]) <= LINK - SNAP]
            if near:
                roots[n] = min(near, key=lambda sxy: math.dist(c, sxy))
    parent, depth = {}, {}
    queue = deque()
    for n, s_ in roots.items():
        if not safepath.near(centre(n), nests):
            parent[n], depth[n] = ("site", s_), 0
            queue.append(n)
    while queue:
        n = queue.popleft()
        for dx, dy in DIRS8:
            m = (n[0] + dx, n[1] + dy)
            if m in parent or not (lo_i <= m[0] <= hi_i and lo_j <= m[1] <= hi_j) or taken(m):
                continue
            if safepath.near(centre(m), nests):
                continue
            parent[m], depth[m] = ("node", n), depth[n] + 1
            queue.append(m)
    want = set()
    for n in need:
        if n not in parent:
            continue
        while n is not None and n not in want:
            want.add(n)
            kind, up = parent[n]
            n = up if kind == "node" else None
    rep["unreachable"] = len([n for n in need if n not in parent])
    order = sorted(want, key=lambda n: (depth[n], math.dist(centre(n), CLOUD_ANCHOR)))
    name = next_ring_name()
    p = Plan(name, "")
    mine = set()
    if (PLANS / f"{name}.json").exists():   # our own last version is not another plan's pole
        mine = {(math.floor(e["x"]), math.floor(e["y"])) for e in json.loads((PLANS / f"{name}.json").read_text())["entities"]}
    poles = [t for t, nm in p.world.solid.items() if nm in POLES] + sorted(t for t in planned_poles() if t not in mine)
    size = ROBOPORT["size"]
    placed = {}
    # Other plans' poles are walls for our lines (see below): never shared.
    for t, (owner, item) in list(p.reserved.items()):
        if item in POLES:
            p.reserved[t] = (owner, "pole:" + item)
    for n in order:
        if len(rep["added"]) >= limit:
            break
        kind, up = parent[n]
        anchor = up if kind == "site" else placed.get(up)
        if anchor is None:
            continue            # its parent did not fit: the next call tries again from what stands
        cx, cy = centre(n)
        best = None
        for dx in range(-SNAP, SNAP + 1):
            for dy in range(-SNAP, SNAP + 1):
                x, y = cx - 2 + dx, cy - 2 + dy
                c = (x + 2, y + 2)
                if abs(c[0] - anchor[0]) > LINK or abs(c[1] - anchor[1]) > LINK or safepath.near(c, nests):
                    continue
                if not all(p._can(x + i, y + j) for i in range(size) for j in range(size)):
                    continue
                pole = next(((x + i, y + j) for i, j in ((-1, 0), (size, 0), (-1, size - 1), (size, size - 1),
                                                         (0, -1), (0, size), (size - 1, -1), (size - 1, size))
                             if p._can(x + i, y + j)), None)
                if pole is None:
                    continue
                score = math.hypot(dx, dy) + 0.5 * sum(1 for i in range(size) for j in range(size) if (x + i, y + j) in p.world.ore)
                if best is None or score < best[0]:
                    best = (score, x, y, pole)
        if best is None:
            rep.setdefault("no_ground", []).append((cx, cy))
            continue
        _, x, y, pole = best
        p.add("roboport", x, y)
        q = min(poles, key=lambda t: abs(t[0] - pole[0]) + abs(t[1] - pole[1])) if poles else None
        # Medium poles of this plan only: the line ends on a free tile within 7 of the nearest
        # pole (a small one wires 7.5) and joins it there, so no tile is shared with another
        # plan (generators upgrade their poles at different times: a shared tile overlapped).
        p.add("medium-electric-pole", *pole)
        if q and math.dist(q, pole) > 7:
            ends = [(q[0] + dx, q[1] + dy) for dx in range(-7, 8) for dy in range(-7, 8)
                    if 0 < math.hypot(dx, dy) <= 7 and p._can(q[0] + dx, q[1] + dy)]
            end = min(ends, key=lambda t: math.dist(t, pole), default=None)
            if end is None:
                p.problems.append(f"no free tile within 7 of the pole {q} for the line from {pole}")
            elif end != pole:
                p.wire(pole, end, reach=7, item="medium-electric-pole")
        poles.append(pole)
        if (n[0] + n[1]) % 3 == 0:     # a storage chest at every third port: room for what robots take down
            for t in ((x - 1, y + size - 1), (x + size, y + size - 1), (x, y + size), (x + size - 1, y - 1)):
                if p._can(*t) and t != pole:
                    stand = next((u for u in ((t[0], t[1] + 1), (t[0], t[1] - 1), (t[0] + 1, t[1]), (t[0] - 1, t[1]))
                                  if p._can(*u) and not (x <= u[0] < x + size and y <= u[1] < y + size)), None)
                    if stand:
                        p.add("storage-chest", *t, role="hub", stand=[stand[0] + 0.5, stand[1] + 0.5])
                        p.held.add(stand)
                        break
        placed[n] = (x + 2, y + 2)
        rep["added"].append((x + 2, y + 2))
    rep["left"] = len(want) - len(rep["added"])
    p.description = (f"Cloud cover (rule of 2026-12-20): {len(rep['added'])} roboports bring the pollution cloud "
                     f"({len(chunks)} chunks, {len(rep['uncovered_planned'])} outside the planned cover) plus {SPACING} tiles "
                     f"inside the construction area; lattice {SPACING} through {CLOUD_ANCHOR}, each within {LINK} of one placed "
                     f"before it, a medium pole wired to the nearest pole. {rep['left']} more lattice ports to come. "
                     f"agent/robots.py cloud_cover()")
    if not quiet:
        print(f"cloud: {len(chunks)} polluted chunks, {len(rep['uncovered_now'])} outside the standing cover, "
              f"{len(rep['uncovered_planned'])} outside the planned; {name} adds {len(rep['added'])} roboports, "
              f"{rep['left']} more to come" + (f"; {rep['unreachable']} lattice cells cut off" if rep["unreachable"] else "")
              + (f"; no ground at {rep['no_ground'][:5]}" if rep.get("no_ground") else "")
              + (f"; in nest circles (assault): {rep['nest_chunks'][:12]}" if rep["nest_chunks"] else ""))
        if p.problems:
            print("problems:\n  " + "\n  ".join(p.problems[:10]))
    p.tiers = False     # the poles are chosen above: a pole shared with another plan keeps that plan's kind
    if save and rep["added"] and not p.problems:
        print(p.save()) if not quiet else p.save()
        rep["plan"] = name
    _cloud_attention(rep)
    return rep


def _cloud_attention(rep):
    from . import attention
    if rep["uncovered_planned"] and not rep.get("plan"):
        attention.note("robots", "cloud", f"{len(rep['uncovered_planned'])} polluted chunks lie outside every roboport's "
                       f"construction area, planned or standing (first {rep['uncovered_planned'][:4]})"
                       + (f"; {len(rep['nest_chunks'])} of them in nest circles: assault" if rep["nest_chunks"] else ""),
                       "bin/robots cloud --save")
    else:
        attention.clear("robots", "cloud")
    if rep["nest_chunks"]:
        attention.note("robots", "cloud-nests", f"{len(rep['nest_chunks'])} polluted chunks inside nest circles get no "
                       f"roboport: clear the nests (first {rep['nest_chunks'][:4]})", "bin/assault")
    else:
        attention.clear("robots", "cloud-nests")


# --- robots-1: the first network ----------------------------------------------------------

ROBOTS_1 = ["factory", "steel-1", "brick-1", "blue-pipe", "blue-cable", "blue-engine", "blue-labs",
            "blue-circuit", "blue-pack"]
ROBOTS_1_BOTS = 0   # robots come from robots-fab through robots-link (one network), not carried in by walkers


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


# --- coverage for any plan, and the v2 grid -------------------------------------------------

def cover(plan, bots=0, name=None, hub_near=None):
    """A roboport network over one plan (a name, a path, or a list of names): the generator any
    plan can call. Returns (layout.Plan, report); save it as plans/robots-<plan>.json."""
    names = plan if isinstance(plan, (list, tuple)) else [Path(str(plan)).stem]
    return network(name or f"robots-{names[0]}", names, bots=bots, hub_near=hub_near)


# docs/scale.md: grid lines x = 256 + 128 i, y = -32 + 128 j; a cell's inside is 120 x 120 from
# line + 4; its southern 30 rows are the station band. Three roboports a side at these offsets from
# the grid line: 42-44 tiles apart inside a cell and 44 / 48 across a line (a network joins at 50),
# the construction squares (110) cover the whole cell and the corridors, the station band included.
GRID_X0, GRID_Y0, CELL = 256, -32, 128
GRID_DX = (20, 62, 104)
GRID_DY = (12, 52, 92)     # centres; the roboport at 92 (rows 90..93) stays north of the station band (94..)


def grid_sites(i, j):
    """Roboport centres for cell (i, j) of the v2 grid."""
    return [(GRID_X0 + CELL * i + dx, GRID_Y0 + CELL * j + dy) for dy in GRID_DY for dx in GRID_DX]


def check_grid():
    """The lattice joins up: neighbours within LINK, across cell lines too."""
    xs = sorted(x for i in range(2) for x in [GRID_X0 + CELL * i + d for d in GRID_DX])
    ys = sorted(y for j in range(2) for y in [GRID_Y0 + CELL * j + d for d in GRID_DY])
    gaps = [b - a for a, b in zip(xs, xs[1:])] + [b - a for a, b in zip(ys, ys[1:])]
    return max(gaps) <= LINK, gaps


# --- the mall: building items for the build-out ------------------------------------------------

AM1, AM2 = "assembling-machine-1", "assembling-machine-2"
AC = "advanced-circuit"
FE, CU, GEAR, CABLE, CHIP, STEEL = ("iron-plate", "copper-plate", "iron-gear-wheel", "copper-cable",
                                    "electronic-circuit", "steel-plate")
# Stage 1 (today's research): its own little bus in the south of slot W (docs/scale.md: x 104..156,
# the military block takes the north part, beyond the stone patch at 141..152, -103..-91). Iron and
# copper come to the gates at y = GATE_Y like slot A's. Every machine of a chest row makes one item
# into its own chest; the chests are depots for the walking builders today and become passive
# provider chests the day robots come (bin/robots mall --logistic).
MALL_X, MALL_WEST = 150, 104
MALL_ROWS = [  # (items, inputs: lane -> item); one machine per item, three inputs at most
    # Sized from plans_demand() on 2026-12-19 (transport belts 9,851, inserters 838, pipes 611,
    # magazines 1,000; assembler 1 for the 197 assembler 2 the couriers hand-craft): one chest
    # takes about 50 items a minute (one inserter), so belts get three machines.
    (["transport-belt", "transport-belt", "transport-belt", "inserter", "inserter", "assembling-machine-1",
      "electric-mining-drill", "iron-gear-wheel", "pipe", "firearm-magazine", "lab"], None),
]
MALL_CHEST_INPUTS = {"N1": FE, "N2": GEAR, "S2": CHIP}
MALL_BAR = 4   # stacks each chest takes before its inserter stops


def mall_row(bus, items, inputs, chest="iron-chest", bar=MALL_BAR, machine=AM2):
    """One band of machines, each making its own item into a chest on the S1 row:

        y      N2  far belt (long-handed inserters)
        y+1    N1  near belt
        y+2    inserters, pole
        y+3..5 machines, one recipe each
        y+6    long-handed inserter from S2 (into the machine), inserter into the chest, pole
        y+7    the chests
        y+8    S2  belt
    Returns (top row, [(item, chest centre, stand centre)])."""
    from .layout import Row
    p = bus.p
    y = bus.top - bus.BAND * bus.bands
    bus.bands += 1
    p.phase = bus.bands
    n = len(items)
    x = bus.row_east - 3 * n + 1
    rows = {"N2": y, "N1": y + 1, "S2": y + 8}
    for lane in inputs:
        p.held.update((x + i, rows[lane]) for i in range(3 * n))
    depots = []
    for k, item in enumerate(items):
        mx = x + 3 * k
        p.add(machine, mx, y + 3, recipe=item)
        if "N1" in inputs:
            p.add("inserter", mx, y + 2, drop="south")
        if "N2" in inputs:
            p.add("long-handed-inserter", mx + 1, y + 2, drop="south")
        p.add("small-electric-pole", mx + 2, y + 2)
        if "S2" in inputs:
            p.add("long-handed-inserter", mx, y + 6, drop="north")
        p.add("inserter", mx + 1, y + 6, drop="south")
        p.add("small-electric-pole", mx + 2, y + 6)
        p.add(chest, mx + 1, y + 7, bar=bar, role="mall")
        depots.append((item, (mx + 1.5, y + 7.5), (mx + 2.5, y + 7.5)))
    row = Row(p, x, 3 * n, {lane: (rows[lane], "in", item) for lane, item in inputs.items()})
    for lane, item in inputs.items():
        bus.tap(item, rows[lane], row, band=y)
    bus._poles(y)
    return y, depots


def mall(logistic=False):
    """plans/mall-1.json: gears 3, cable>circuit 3 pairs, and a chest row of ten building items.
    Returns (Plan, depots [(item, chest, stand)])."""
    from . import scale
    from .layout import Bus, Plan
    chest = "passive-provider-chest" if logistic else "iron-chest"
    p = Plan("mall-1", "Builder-supply mall, stage 1 (today's research), south part of v2 slot W: own bus "
             f"(iron x={MALL_X}, copper x={MALL_X + 3}, gates at y={scale.GATE_Y}), 3 gear and 3 cable>circuit "
             "assembler 2, then one band of ten machines each filling its own chest: belt, inserter, "
             "assembler 1, electric drill, repair pack, pipe, iron chest, magazine, radar, lab. "
             "The chests are builder depots now and passive providers once construction-robotics is done "
             "(bin/robots mall --logistic).", reserve=[q.stem for q in PLANS.glob("*.json") if q.stem != "mall-1"])
    bus = Bus(p, MALL_X, top=scale.GATE_Y - 15, row_east=MALL_X - 4)
    bus.lane(FE, scale.GATE_Y)
    bus.lane(CU, scale.GATE_Y)
    bus.row(GEAR, 3, {"N1": FE}, GEAR, AM2, stock=0, double=("N1",))
    bus.row(CHIP, 3, {"S1": FE}, CHIP, AM2, stock=0, feeder={"recipe": CABLE, "inputs": {"N1": CU}})
    depots = []
    for items, inputs in MALL_ROWS:
        _, got = mall_row(bus, items, inputs or MALL_CHEST_INPUTS, chest=chest)
        depots += got
    if logistic:
        for e in p.entities:
            if e.get("role") == "mall":
                e["replace"] = True
                e.pop("bar", None)
    p.phase = 0
    # Power from the trunk's pole row (east-iron-1), 7 tiles at most between poles; y = -33 is
    # the corridor's middle row (docs/scale.md: poles and signals), clear of the rails at -35..-34.
    for y in (scale.GATE_Y - 6, scale.GATE_Y, scale.GATE_Y + 4, scale.TRUNK_POLE_Y):
        p.add("small-electric-pole", MALL_X - 1, y)
    return p, depots


def plans_demand(hours=3.0):
    """Building items the plans still need: every plan in config/plan-graph.json that is not
    optional, the v2 plans and the robots plans, less what the map (world.db) shows standing
    there. Returns {item: count}."""
    from .world import World
    graph = json.loads((ROOT / "config" / "plan-graph.json").read_text(encoding="utf-8"))["plans"]
    names = [n for n, g in graph.items() if not g.get("optional")]
    names += [q.stem for q in PLANS.glob("v2-*.json")] + [q.stem for q in PLANS.glob("robots-*.json")]
    world = World()
    need = Counter()
    for n in dict.fromkeys(names):
        path = PLANS / f"{n}.json"
        if not path.exists():
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if world.solid.get((math.floor(e["x"]), math.floor(e["y"]))) != e["item"]:
                need[e["item"]] += 1
                need.update(e.get("put") or {})
    return need


def print_mall(logistic=False, quiet=False, save=True):
    rec = Recipes()
    p, depots = mall(logistic)
    if not quiet:
        print(p.draw(margin=1))
    need = plans_demand()
    made = {item for item, _, _ in depots} | {GEAR, CHIP}
    print("Building items the plans still need (plan-graph + v2 + robots, less what stands), and who makes them:")
    for item, n in need.most_common(40):
        r = rec.recipe_for(item)
        rate = 60 * 0.75 / rec.seconds[r] * sum(a for q, a in rec.products.get(r, []) if q == item) if r in rec.seconds else 0
        per_min = min(rate, 50)          # one inserter into the chest: about 50 a minute
        how = (f"mall-1, {per_min:.0f}/min: {n / per_min:.0f} min" if item in made
               else "hand-crafted by couriers from mall items" if r else "not craftable")
        print(f"  {item:28} {n:6}  {how}")
    print(f"{p.name}: {len(p.entities)} entities: {p.bill()}")
    if p.problems:
        print("problems:\n  " + "\n  ".join(p.problems))
        return p, depots
    if save:
        print(p.save())
        from . import oil
        oil.check([p.name])
        print("config/depots.json entries for the mall chests (the owner adds them):")
        for item, chest, stand in depots:
            print("  " + json.dumps({"item": item, "chest": list(chest), "stand": list(stand), "mall": True}))
    return p, depots


# --- the robot fab: construction robots made by machines -------------------------------------
#
# Construction robots need flying robot frames, frames need electric engines (lubricant: a fluid
# recipe, not hand-craftable) and batteries (chemistry). Nothing in the factory made either on
# 2026-12-19, so plans/robots-fab.json is the robot supply: four bands east of the main bus, on
# the free ground between the bus lanes (x <= 63) and the trees (x >= 105), south of the north
# defence ring (y = -206) and north of the trunk (y = -153). Built like the late bands
# (agent/late.py: machines on rows y+3..y+5, belts N2 y, N1 y+1, S1 y+7, S2 y+8, a > b = direct
# insertion), but fed from the bus on the WEST (taps run east) with its own lanes on the east:
#
#   top   band       machines                                      belts
#   -203  frames     n x [electric engine > frame > robot]         N2 battery|engine  N1 circuit
#                                                                  S1 steel  S2 robots -> roboport
#   -191  chemistry  sulfuric acid (south) | battery (north)       N2 sulfur N1 iron S1 copper S2 battery
#   -179  engines    k x [gear > engine < pipe]                    N2 engines out  N1 steel  S1 iron
#   -167  circuits   m x [cable > circuit < cable]                 N2 copper N1 iron S1 circuits out
#
# The robots go by inserter straight into a roboport at the east end of the frame band: the
# fab's network grows its own robots. Lubricant comes from oil-advanced's lubricant plant,
# water from the oil block; acid is made here (sulfur from bus lane x = 38).
FAB_NAME = "robots-fab"
SULFUR = "sulfur"
FAB_TOP = {"frames": -203, "chem": -191, "engines": -179, "circuits": -167}
FAB_EAST = 103                   # east edge of the machines; the roboport and the lanes are east of it
FAB_WEST = 71                    # stone-north lanes on 62..63, an inner-ring turret on 69..70 (y -203..-202)
FAB_LANES = {"electronic-circuit": 111, "battery|engine-unit": 114, "engine-unit": 117}
FAB_UNIT = 11                    # one [a > b > c] unit: three machines and two gap columns
CRAFT_SPEED_AM2 = 0.75


def fab_rates(units):
    """Machines and flows a minute for `units` frame units (frames limit: one frame machine each).
    Recipe times from world.db."""
    db = _db()
    t = {r: e for r, e in db.execute("select name, seconds from recipe where name in "
                                     "('flying-robot-frame','electric-engine-unit','engine-unit','battery',"
                                     "'electronic-circuit','sulfuric-acid','construction-robot','advanced-circuit')")}
    db.close()
    robots = units * 60 * CRAFT_SPEED_AM2 / t["flying-robot-frame"]
    engine_cap = 60 * CRAFT_SPEED_AM2 / t["engine-unit"]
    battery_cap = 60 / t["battery"]                       # chemical plant speed 1
    chip_cap = 60 * CRAFT_SPEED_AM2 / t["electronic-circuit"]
    chips = robots * (3 + 2 + 2)                         # frame 3, electric engine 2, robot 2
    return {"robots": robots, "engines": math.ceil(robots / engine_cap - 1e-9),
            "batteries": math.ceil(2 * robots / battery_cap - 1e-9),
            "circuit_units": math.ceil(chips / chip_cap - 1e-9), "chips": chips,
            # per robot (recipes 2.1.25): gear 2 + pipes 2 + 2 batteries x (1 + 20/50 acid's iron) + 7 circuits
            "iron": robots * (2 + 2 + 2 * 1.4 + 7), "copper": robots * (2 + 7 * 1.5), "steel": robots * 2,
            "sulfur": robots * 2 * 20 / 50 * 5, "lubricant": robots * 15,
            # the advanced-circuit unit (roboports): 7.5/min, each 2 circuits + 4 cable + 2 plastic
            "advanced": 60 * CRAFT_SPEED_AM2 / t["advanced-circuit"]}


def fab(units=None, save=True, name=FAB_NAME, dx=0, dy=0, inputs=None, advanced=True, ports=1,
        water_box=(40, -160, 90, -120), margin=30, tiers=False):
    """plans/robots-fab.json (see the comment above). `units`: frame units, default as many as
    the frame band holds between FAB_WEST and FAB_EAST.

    The same block elsewhere (robots-fab-2, FAB2 below): `dx`, `dy` shift it; `inputs` =
    {item: (x, y)} are its own input lanes (a north belt starting at (x, y), fed from the south
    by whoever supplies the block) instead of the bus lane heads; `advanced` adds the
    advanced-circuit unit; `ports` roboports take the robots (a column south of the first,
    each holds 350); `tiers` lays the best researched tiers (fast belts and inserters, medium poles)."""
    from . import late, oil
    from .layout import STEP
    FAB_TOP = {k: v + dy for k, v in globals()["FAB_TOP"].items()}
    FAB_EAST, FAB_WEST = globals()["FAB_EAST"] + dx, globals()["FAB_WEST"] + dx
    FAB_LANES = {k: v + dx for k, v in globals()["FAB_LANES"].items()}
    FAB_NAME = name
    own = {name} if inputs else {name, *late.NAMES}
    units = units or (FAB_EAST - FAB_WEST + 1) // FAB_UNIT
    rates = fab_rates(units)
    oil.register_sizes([late.CHEM, AM2, late.FAST, "iron-chest", "roboport", "pump"])

    class FabPlan(late.LatePlan):
        def __init__(self, name, description, reserve):
            self.done = []
            oil.FluidPlan.__init__(self, name, description, reserve=reserve)

        def _foreign(self):
            # Pipes of every plan but ours and the late science plans (they are generated after
            # this one); of a plan and the plans it replaces, the later version (oil-advanced).
            skip = own
            ents = [e for _, e in oil.load([n for n in late.context(*skip)])]
            nets, _ = oil.fluid_networks(ents)
            fluid_of = {}
            for net in nets:
                fs = [f for f in net["fluids"] if f]
                for n, _ in net["members"]:
                    fluid_of[n] = fs[0] if len(fs) == 1 else "?"
            for n, e in enumerate(ents):
                fl = oil.box_fluids(e)
                for box, tile, d, kind, _ in oil.connections(e):
                    if e["item"] in oil.PIPES:
                        if kind == "normal":
                            self.pipe[tile] = (e.get("fluid") or fluid_of.get(n, "?"), e["item"], e.get("dir", "north"))
                    elif kind == "normal":
                        dx, dy = STEP[d]
                        self.port[(tile[0] + dx, tile[1] + dy)] = (fl.get(box) or e.get("fluid") or "?", late.OPPOSITE[d])
            for t, name in self.world.solid.items():
                if t not in self.pipe and (name in oil.PIPES or name in ("boiler", "steam-engine", "offshore-pump", "storage-tank")):
                    self.pipe[t] = ("?", "pipe", "north")
            # Nothing of ours on the line of another plan's underground pipe (as LatePlan).
            at = {oil.footprint(e)[0]: e for e in ents if e["item"] == "pipe-to-ground"}
            for (x, y), e in at.items():
                dx, dy = STEP[late.OPPOSITE[e.get("dir", "north")]]
                for k in range(1, self.UG + 1):
                    other = at.get((x + dx * k, y + dy * k))
                    if other is not None and other.get("dir") == late.OPPOSITE[e.get("dir", "north")]:
                        for j in range(1, k):
                            self.dive[(x + dx * j, y + dy * j)].update("xy")
                        break

    reserve = [q.stem for q in PLANS.glob("*.json") if q.stem not in own]
    p = FabPlan(FAB_NAME, "", reserve=reserve)

    class FabBand(late.Band):
        def __init__(self, y, east=FAB_EAST):
            super().__init__(p, y)
            self.x, self.west, self.east, self.edge = east + 1, east, {}, east

        def _mark(self, belt, x):
            self.east[belt] = max(self.east.get(belt, x), x)

        def take(self, belt, x, kind=None):
            super().take(belt, x, kind)
            self._mark(belt, x)

        def give(self, belt, x, kind=None):
            super().give(belt, x, kind)
            self._mark(belt, x)

        def poles(self, grid):
            """Small poles on free tiles of the inserter rows until every machine and inserter
            of the band is powered, wired to each other and to `grid`."""
            y = self.y
            need = []
            for e in p.entities:
                proto = oil.PROTOS.entity(e["item"])
                if not proto or not proto["electric"] or proto["type"] == "electric-pole":
                    continue
                if y + 2 <= e["y"] <= y + 7 and self.west - 1 <= e["x"] <= self.edge + 2:
                    need.append((e["x"] + proto["box"][0], e["y"] + proto["box"][1], e["x"] + proto["box"][2], e["y"] + proto["box"][3]))
            spots = [(x, yy) for x in range(self.west - 1, self.edge + 2) for yy in (y + 2, y + 6) if p._can(x, yy)]
            covers = lambda s, b: b[0] < s[0] + 3 and b[2] > s[0] - 2 and b[1] < s[1] + 3 and b[3] > s[1] - 2
            placed = []
            while need:
                best = max(spots, key=lambda s: (sum(covers(s, b) for b in need), s[0]), default=None)
                if best is None or not any(covers(best, b) for b in need):
                    p.problems.append(f"band {y}: no pole spot for {need[0]}")
                    break
                p.add(late.POLE, *best)
                placed.append(best)
                spots.remove(best)
                need = [b for b in need if not covers(best, b)]
            placed.sort()
            for a, b in zip(placed, placed[1:]):
                if math.dist(a, b) > 7.5:
                    p.wire(a, b)
            if placed and grid:
                p.wire(grid, placed[-1])
            return placed[-1] if placed else grid

    yard = late.Yard.__new__(late.Yard)
    yard.p, yard.flow = p, {}
    heads = {}                                  # late.lane_heads() without our own last version
    for q in sorted(PLANS.glob("*.json")):
        if q.stem in late.NAMES or q.stem == FAB_NAME:
            continue
        for e in json.loads(q.read_text(encoding="utf-8"))["entities"]:
            if e.get("dir") != "north" or e["item"] not in ("transport-belt", "underground-belt", "splitter"):
                continue
            yy = round(e["y"] - 0.5)
            for xx in ([round(e["x"] - 1), round(e["x"])] if e["item"] == "splitter" else [round(e["x"] - 0.5)]):
                heads[xx] = min(heads.get(xx, 0), yy)
    heads = {x: heads[x] - 1 if x in heads else late.UNLAID for x in late.SOURCE.values()}
    yard.lanes = {item: [x, heads[x]] for item, x in late.SOURCE.items() if x in heads}
    if inputs:
        yard.lanes = {item: [x, y] for item, (x, y) in inputs.items()}
    for x, head in yard.lanes.values():
        p.held.update((x, y) for y in range(head - 120, head + 1))
    gate = FAB_WEST - 1

    def tap(name, b, belt):
        """Bus lane `name` split at its head (a splitter on the lane; the lane goes on north
        from its west half), the branch found by search from the east half to the west end of
        the band's `belt` row, then straight along the row to the band's last inserter on it."""
        x, head = yard.lanes[name]
        row = b.rows[belt]
        for at in range(head, head - (12 if not inputs else 40), -1):   # the first row where the splitter fits
            if all(p._can(*t) or t in {(x, yy) for yy in range(at, head + 1)}
                   for t in ((x, at), (x + 1, at), (x + 1, at - 1))):
                break
        else:
            p.problems.append(f"tap {name}: no room for a splitter on lane {x} above {head}")
            return
        yard.extend(name, at + 1) if at < head else None
        p.held.difference_update({(x, at), (x + 1, at)})
        p.add("splitter", x, at, dir="north")
        yard.lanes[name][1] = at - 1
        w = b.reach[belt] - 1
        p.held.difference_update({(i, row) for i in range(w, b.east[belt] + 1)})
        p.route((x + 1, at - 1), (w, row), last="east")
        late.line(p, w + 1, b.east[belt], row)

    def out(b, belt, lane):
        """The band's product east along `belt` to the column before `lane`."""
        row = b.rows[belt]
        west = b.reach[belt]
        p.route((int(west), row), (lane - 1, row), straight=True)

    grid = p.nearest_pole(FAB_EAST, FAB_TOP["circuits"] + 10, built=True)   # a pole that stands: no island
    robot_row = FAB_TOP["frames"] + 8                 # the frame band's S2 row: robots east to the ports
    if ports > 1:   # the port column (belt x+2, inserters x+3, ports x+4..x+7) stays free for the frames band
        if ports > 3:
            p.problems.append("ports: at most 3 fit between the frame band and the chem band's product row")
        p.held.update((FAB_EAST + i, yy) for i in range(1, 8) for yy in range(robot_row - 1, robot_row + 4 * ports - 1))
    # --- circuits
    p.phase = 1
    b = FabBand(FAB_TOP["circuits"], east=FAB_LANES[CHIP] - 4)     # this band has no roboport beside it
    for _ in range(rates["circuit_units"]):
        x = b.unit(FAB_UNIT)
        b.machine(x, CABLE), b.machine(x + 4, CHIP), b.machine(x + 8, CABLE)
        b.pass_(x + 3, "east", late.FAST), b.pass_(x + 7, "west", late.FAST)
        b.take("N2", x + 1), b.take("N2", x + 9)
        b.take("N1", x + 5, late.FAST)
        b.give("S1", x + 5, late.FAST)
    fab_depots = []
    if advanced:
        # Advanced circuits for roboports (45 each; a roboport is hand-craftable, an advanced circuit
        # is not made anywhere but for the blue packs): [cable > circuit > ADVANCED < cable], the
        # product into a chest on the S1 row (free west of the circuit unit) = a depot.
        x = b.unit(FAB_UNIT + 4, gap=1)
        b.machine(x, CABLE), b.machine(x + 4, CHIP), b.machine(x + 8, AC), b.machine(x + 12, CABLE)
        b.pass_(x + 3, "east", late.FAST), b.pass_(x + 7, "east"), b.pass_(x + 11, "west", late.FAST)
        b.take("N2", x + 1), b.take("N2", x + 13)
        b.take("N1", x + 5, late.FAST)
        b.take("S2", x + 9)
        p.add(late.INS, x + 8, b.y + 6, drop="south")
        p.add("iron-chest", x + 8, b.y + 7, role="fab-depot")
        p.held.add((x + 9, b.y + 7))                        # where a builder stands to take from it
        fab_depots = [{"item": AC, "chest": [x + 8.5, b.y + 7.5], "stand": [x + 9.5, b.y + 7.5]}]
    tap(CU, b, "N2")
    tap(FE, b, "N1")
    if advanced:
        tap(late.PLASTIC, b, "S2")
    out(b, "S1", FAB_LANES[CHIP])
    yard.start(CHIP, FAB_LANES[CHIP], b.rows["S1"])
    grid = b.poles(grid)
    # --- engines
    p.phase = 2
    b = FabBand(FAB_TOP["engines"])
    for _ in range(rates["engines"]):
        x = b.unit(FAB_UNIT)
        b.machine(x, GEAR), b.machine(x + 4, "engine-unit"), b.machine(x + 8, "pipe")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "west")
        b.take("S1", x + 1), b.take("S1", x + 9)
        b.take("N1", x + 4)
        b.give("N2", x + 5)
    tap(FE, b, "S1")
    tap(STEEL, b, "N1")
    out(b, "N2", FAB_LANES["engine-unit"])
    yard.start("engine-unit", FAB_LANES["engine-unit"], b.rows["N2"])
    grid = b.poles(grid)
    # --- chemistry: acid (turned south: water in from the south, acid out north), batteries
    p.phase = 3
    b = FabBand(FAB_TOP["chem"])
    y = b.y
    ax = b.unit(3)
    b.machine(ax, "sulfuric-acid", late.CHEM, dir="south")
    b.take("N1", ax), b.take("N2", ax + 1)
    bxs = []
    for _ in range(rates["batteries"]):
        bx = b.unit(3, gap=1)
        b.machine(bx, "battery", late.CHEM)
        b.take("N1", bx + 1), b.take("S1", bx), b.give("S2", bx + 1)
        bxs.append(bx)
    tap(SULFUR, b, "N2")
    tap(FE, b, "N1")
    tap(CU, b, "S1")
    out(b, "S2", FAB_LANES["battery|engine-unit"])
    yard.turn_w("engine-unit", b.rows["S2"], FAB_LANES["battery|engine-unit"] + 1)
    yard.pair("battery|engine-unit", FAB_LANES["battery|engine-unit"], b.rows["S2"])
    p.phase += 1
    late.riser(p, ax + 2, y + 2, y - 1, "sulfuric-acid")
    for bx in bxs:
        late.riser(p, bx, y + 2, y - 1, "sulfuric-acid")
    p.line((min(bxs), y - 2), (ax + 2, y - 2), "sulfuric-acid")
    late.riser(p, ax + 2, y + 6, y + 9, "water")
    p.phase -= 1
    grid = b.poles(grid)
    p.phase += 1
    lanes_x = {x for x, _ in yard.lanes.values()} | set(FAB_LANES.values())
    avoid = {(x, yy) for x in lanes_x for yy in range(-215, -140)}
    p.connect(((ax + 2, y + 10), None), p.network_goals("water", foreign="only", box=water_box),
              "water", avoid=avoid, margin=margin)
    # --- frames: [electric engine > frame > robot], robots east into the roboport
    p.phase = 5
    b = FabBand(FAB_TOP["frames"])
    y = b.y
    lube = []
    for _ in range(units):
        x = b.unit(FAB_UNIT)
        b.machine(x, "electric-engine-unit"), b.machine(x + 4, "flying-robot-frame"), b.machine(x + 8, "construction-robot")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "east")
        b.take("N1", x), b.take("N2", x + 2)                                  # circuits, engines
        b.take("N1", x + 4), b.take("N2", x + 5), b.take("S1", x + 4)         # circuits, batteries, steel
        b.take("N1", x + 8)                                                   # circuits
        b.give("S2", x + 9)                                                   # robots
        lube.append(x + 1)
    tap(STEEL, b, "S1")
    yard.tap_w(CHIP, b.rows["N1"], b.west)
    yard.tap_w("battery|engine-unit", b.rows["N2"], b.west)
    row = b.rows["S2"]
    west = min(x + 9 for x in [b.west])
    if ports > 1:
        p.held.difference_update((FAB_EAST + i, yy) for i in range(1, 8) for yy in range(row - 1, row + 4 * ports - 1))
        p.route((b.west + 9, row), (FAB_EAST + 1, row), straight=True, last="east")
        p.belt([(FAB_EAST + 2, row), (FAB_EAST + 2, row + 4 * (ports - 1))])
        sites = [(FAB_EAST + 4, row - 1 + 4 * k) for k in range(ports)]
        for k in range(ports):
            p.add(late.INS, FAB_EAST + 3, row + 4 * k, drop="east")
    else:
        p.route((b.west + 9, row), (FAB_EAST + 1, row), straight=True, last="east")
        sites = [(FAB_EAST + 3, row - 1)]             # top-left of the roboport: rows row-1 .. row+2
        p.add(late.INS, FAB_EAST + 2, row, drop="east")
    port = sites[0]
    # The roboports last of all (phase 9): they are the pieces that wait for advanced circuits,
    # and the plan is built in order, so before them the frame band's poles and the lubricant
    # line waited with them (2026-12-20: 50 entities, the frame machines unpowered).
    keep, p.phase = p.phase, 9
    for site in sites:
        p.add("roboport", *site, role="fab")
    p.phase = keep + 1
    for x in lube:
        late.riser(p, x, y + 2, y - 1, "lubricant")
    p.phase -= 1
    grid = b.poles(grid)
    p.wire(grid, (port[0] - 1, row + 2))
    p.phase += 1
    late.header(p, sorted(lube, reverse=True), y - 2, "lubricant")
    p.connect(((min(lube) - 1, y - 2), "east"), p.network_goals("lubricant", foreign="only"), "lubricant",
              avoid=avoid, margin=max(40, margin))
    where = ("Input lanes start at " + ", ".join(f"{k} ({x},{y})" for k, (x, y) in inputs.items())
             + " going north: the supplier brings each belt to that tile from the south" if inputs
             else "Taps bus lanes iron 59, copper 11, steel 41, sulfur 38")
    p.description = (f"Robot fab: {units} x [electric engine > frame > construction robot] = {rates['robots']:.2f} robots/min "
                     f"({rates['robots'] * 60:.0f}/h) into {len(sites)} roboport(s) at "
                     + ", ".join(f"({a + 2},{b_ + 2})" for a, b_ in sites) + "; "
                     f"{rates['batteries']} battery + 1 acid plant, {rates['engines']} engine and {rates['circuit_units']} "
                     f"circuit units. {where}; lubricant from oil-advanced's network, water from the oil block. "
                     + ("Regenerate the late plans after it (bin/late all): it takes the lane heads. " if not inputs else "")
                     + "agent/robots.py fab()")
    if tiers:
        upgrade_tiers(p)
        p.tiers = False     # upgrade_tiers keeps another plan's shared pieces as that plan lays them
    if p.problems:
        print(p.draw(margin=1))
        raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
    if save:
        print(p.save(depots=fab_depots))
    return p, rates


# robots-fab-2: the 1,000-robot stage (2026-12-20: 1,000 first, 10,000 in the end). 8 frame units
# = 18 robots/min (frames are 20 s, 2.25/min in an assembling machine 2), 1,000 in 56 minutes,
# with fab-1's 6.75/min on top when its lanes run. The block is 117 x 50 tiles; the first free
# ground that wide (world.db, 2026-12-20): x 179..295, y -354..-304, north of the cliffs at
# (146..158, -293..-290) and the backbone poles at x 254 (y -290, -264), 60 tiles east of the
# north-east nests' circle (safepath: centre (-10,-460), radius 155). Its own input lanes
# start at y -304 and go north; the supplier brings the belts there from the south.
FAB2 = {"name": "robots-fab-2", "units": 8, "dx": 177, "dy": -149, "advanced": False, "ports": 3, "tiers": True,
        "margin": 120, "water_box": (40, -200, 120, -120)}
FAB2_LANES = {"iron-plate": 179, "copper-plate": 182, "steel-plate": 185, "sulfur": 188}


def fab2(save=True, **over):
    cfg = {**FAB2, **over}
    south = FAB_TOP["circuits"] + cfg["dy"] + 12
    inputs = {item: (x, south) for item, x in FAB2_LANES.items()}
    return fab(save=save, inputs=inputs, **cfg)


TIERS = {"transport-belt": "fast-transport-belt", "underground-belt": "fast-underground-belt",
         "splitter": "fast-splitter", "inserter": "fast-inserter", "small-electric-pole": "medium-electric-pole"}


def upgrade_tiers(p):
    """Every piece of a lower tier in the plan becomes the best researched one (same footprint:
    a fast underground reaches 6 where a yellow one reaches 4, a medium pole covers 7x7 and wires
    9 where a small one covers 5x5 and wires 7.5, so the layout stays valid)."""
    for e in p.entities:
        if e["item"] not in TIERS:
            continue
        tile = (math.floor(e["x"]), math.floor(e["y"]))
        if tile in p.reserved or p.world.solid.get(tile) == e["item"]:
            continue        # another plan's piece (or one that stands) shared by this plan: keep its tier
        e["item"] = TIERS[e["item"]]


# --- builders' depots for roboport materials ----------------------------------------------
#
# A roboport is hand-crafted from 45 advanced circuits, and an advanced circuit from 2 plastic
# bars, 2 electronic circuits and 4 cables. On 2026-12-20 over 6,000 plastic bars stood on the
# belts and none in a depot, so every roboport plan waited on "plastic-bar 0/90". The depots
# here are taps on the standing bus lanes: an inserter beside the lane drops into an iron chest
# whose bar is its limit (the inserter stops when the chest is full; what it does not take runs
# on). A pole between the chests; the builders stand on the tile beside the pole.
DEPOT_NAME = "robots-depot"
HUB_CHESTS = 3            # storage chests beside the fab roboport (the courier fills them)
DEPOT_TAPS = [  # (item, lane x, chests, bar in stacks, first and last row to look at): first fit wins
    ("plastic-bar", 35, 4, 8, -175, -140),           # 4 x 800 = 3,200 bars = 35 roboports
    ("advanced-circuit", 56, 2, 1, -194, -160),      # 2 x 200: what passes to blue packs until full
]


def depot_taps(save=True):
    """plans/robots-depot.json: depot chests on the plastic and advanced-circuit bus lanes."""
    from .layout import Plan
    p = Plan(DEPOT_NAME, "")
    depots, notes = [], []
    belts = ("transport-belt", "fast-transport-belt")
    for item, lane, chests, bar, y1, y2 in DEPOT_TAPS:
        need, mid = chests + 1, (chests + 1) // 2        # rows: the chests and the pole / stand row
        lay = [k for k in range(need) if k != mid]         # offsets of the chests
        found = None
        for y0 in range(y1, y2 - need + 1):
            rows = range(y0, y0 + need)
            if all(p.world.solid.get((lane, y)) in belts and p.reserved.get((lane, y), ("", "x"))[1] in belts
                   and p._can(lane + 1, y) and p._can(lane + 2, y) for y in rows):
                found = y0
                break
        if found is None:
            p.problems.append(f"{item}: no {need} free rows beside lane {lane} between y {y1} and {y2}")
            continue
        pole = (lane + 1, found + mid)
        for k in lay:
            y = found + k
            p.add("inserter", lane + 1, y, drop="east")
            p.add("iron-chest", lane + 2, y, bar=bar)
            depots.append({"item": item, "chest": [lane + 2.5, y + 0.5], "stand": [lane + 2.5, found + mid + 0.5],
                           "plan": DEPOT_NAME})
        p.add("small-electric-pole", *pole)
        p.held.add((lane + 2, found + mid))              # the builders' stand
        standing = [t for t, n in p.world.solid.items() if n == "small-electric-pole" and t != pole
                    and abs(t[0] - pole[0]) + abs(t[1] - pole[1]) < 40]
        if not standing:
            p.problems.append(f"{item}: no standing pole near {pole}")
            continue
        p.wire(min(standing, key=lambda t: math.dist(t, pole)), pole)
        notes.append(f"{item}: {len(lay)} chests x {bar} stacks at x {lane + 2}, y {found}..{found + max(lay)} (lane {lane})")
    # The fab's roboport is the first that stands and the one its robots are born in, but no
    # plan gave its network a storage chest: robots.prepare() ghosts a plan only where a hub
    # chest (role "hub") exists for the courier to fill. Three storage chests beside it.
    port = next((e for e in json.loads((PLANS / f"{FAB_NAME}.json").read_text(encoding="utf-8"))["entities"]
                 if e["item"] == "roboport"), None)
    if port:
        px, py = int(port["x"]), int(port["y"])
        best = None
        for dy in range(-12, 13):
            for dx in range(-12, 13):
                x, y = px + dx, py + dy
                cells = [(x, y + k) for k in range(HUB_CHESTS)] + [(x - 1, y + k) for k in range(HUB_CHESTS)]
                if all(p._can(*c) for c in cells):
                    d = abs(dx) + abs(dy)
                    if best is None or d < best[0]:
                        best = (d, x, y)
        if best is None:
            p.problems.append(f"no room for {HUB_CHESTS} hub chests within 12 tiles of the fab roboport {px},{py}")
        else:
            _, x, y = best
            for k in range(HUB_CHESTS):
                extra = {"put": {"repair-pack": 20}} if k == HUB_CHESTS - 1 else {}
                p.add("storage-chest", x, y + k, role="hub", stand=[x - 1 + 0.5, y + k + 0.5], **extra)
                p.held.add((x - 1, y + k))
            notes.append(f"fab network hub: {HUB_CHESTS} storage chests at x {x}, y {y}..{y + HUB_CHESTS - 1}")
    p.description = ("Builders' depots for roboports (hand-crafted from advanced circuits) and the fab network's "
                     "hub: " + "; ".join(notes)
                     + ". Inserters off the standing lanes into barred iron chests: each stops when its chest is "
                       "full, the rest runs on. agent/robots.py depot_taps()")
    if save and not p.problems:
        print(p.save(depots=depots))
    return p, depots


# --- network feed: depot stock the robots can reach (2026-12-20) ---------------------------
# Robots build only from what is in the network. The mall's chests are passive providers
# (agent/mall.py --logistic); what only the builders' depot chests hold (plates, bricks,
# intermediates, coal for furnace fuel) reaches the network by an inserter from the depot chest
# into a passive provider beside it, capped by the provider's bar (the depot keeps the rest for
# the walkers). A passive provider, not a storage chest: robots never put what they take down
# into it, so it holds only its item. Only depot chests inside a standing roboport's
# construction area of the network count.
FEED_NAME = "robots-feed"
FEED_ITEMS = {"iron-plate": 4, "copper-plate": 4, "steel-plate": 4, "stone-brick": 4,
              "iron-gear-wheel": 2, "electronic-circuit": 2, "coal": 2}   # item -> provider bar (stacks)
FEED_PER_ITEM = 1
POLE_REACH = {"small-electric-pole": 2.5, "medium-electric-pole": 3.5, "big-electric-pole": 2, "substation": 9}


def feed(save=True, quiet=False):
    """plans/robots-feed.json: one capped passive provider per FEED_ITEMS item, filled by an
    inserter from the fullest depot chest of that item inside the network's coverage."""
    from .layout import Plan, STEP
    p = Plan(FEED_NAME, "")
    for t, (owner, item) in list(p.reserved.items()):      # other plans' poles are not shared
        if item in POLES:
            p.reserved[t] = (owner, "pole:" + item)
    depots = json.loads((ROOT / "config" / "depots.json").read_text(encoding="utf-8"))
    db = _db()
    stock = {(x, y, item): n for x, y, item, n in db.execute("select x, y, item, count from stock")}
    ports = [tuple(r) for r in db.execute("select x, y from entity where name = 'roboport' and force = 'player'")]
    db.close()
    poles = {t: n for t, n in p.world.solid.items() if n in POLE_REACH}
    poles.update({t: it.split(":", 1)[1] for t, (_, it) in p.reserved.items() if it.startswith("pole:")
                  and it.split(":", 1)[1] in POLE_REACH})
    powered = lambda t: any(abs(t[0] - q[0]) <= POLE_REACH[n] and abs(t[1] - q[1]) <= POLE_REACH[n] for q, n in poles.items())
    out, notes = [], []
    stands = {(math.floor(d["stand"][0]), math.floor(d["stand"][1])) for d in depots if "stand" in d}
    for item, bar in FEED_ITEMS.items():
        cands = sorted((d for d in depots if d.get("item") == item and not d.get("returns")),
                       key=lambda d: -stock.get((d["chest"][0], d["chest"][1], item), 0))
        got = 0
        for d in cands:
            if got >= FEED_PER_ITEM:
                break
            cx, cy = math.floor(d["chest"][0]), math.floor(d["chest"][1])
            if not covered(cx, cy, ports) or not stock.get((d["chest"][0], d["chest"][1], item)):
                continue
            for side in ("north", "south", "east", "west"):
                dx, dy = STEP[side]
                ins, box = (cx + dx, cy + dy), (cx + 2 * dx, cy + 2 * dy)
                if not (p._can(*ins) and p._can(*box)) or ins in stands or box in stands:
                    continue
                pole = None
                if not powered(ins):
                    pole = next((t for t in ((ins[0] + dy, ins[1] + dx), (ins[0] - dy, ins[1] - dx),
                                              (box[0] + dy, box[1] + dx), (box[0] - dy, box[1] - dx))
                                 if p._can(*t) and t not in stands), None)
                    if pole is None:
                        continue
                p.add("inserter", *ins, drop=side)
                p.add("passive-provider-chest", *box, bar=bar, role="feed")
                if pole:
                    p.add("medium-electric-pole", *pole)
                    q = min(poles, key=lambda t: math.dist(t, pole))
                    if math.dist(q, pole) > 7:
                        ends = [(q[0] + a, q[1] + b) for a in range(-7, 8) for b in range(-7, 8)
                                if 0 < math.hypot(a, b) <= 7 and p._can(q[0] + a, q[1] + b)]
                        end = min(ends, key=lambda t: math.dist(t, pole), default=None)
                        if end and end != pole:
                            p.wire(pole, end, reach=7, item="medium-electric-pole")
                    poles[pole] = "medium-electric-pole"
                out.append((item, (cx, cy), box))
                notes.append(f"{item} from ({cx},{cy}) into ({box[0]},{box[1]}), {bar} stacks")
                got += 1
                break
        if not got:
            notes.append(f"{item}: no depot chest with stock inside the network's coverage")
    p.tiers = False
    p.description = ("Network feed: capped passive providers filled by an inserter from builders' depot chests, so "
                     "robots reach plates, bricks, intermediates and fuel: " + "; ".join(notes) + ". agent/robots.py feed()")
    if not quiet:
        print(p.description)
        if p.problems:
            print("problems:\n  " + "\n  ".join(p.problems))
    if save and out and not p.problems:
        print(p.save())
    return p, out


# --- the game: coverage, ghosts, status ---------------------------------------------------

ENEMY_REACH = 50         # tiles from a spawner or worm where no robot is sent (behemoth worm 48)


def enemy_grid(path=None):
    """Spawners and worms the map knows (world.db, kept by the game's journal: new nests arrive
    as they are built), in ENEMY_REACH cells. safepath's list holds only the nests walkers'
    routes pass (5 of 2,400 spawners on 2026-12-21), so it does not serve here."""
    grid = {}
    try:
        con = sqlite3.connect(f"file:{path or DB}?mode=ro", uri=True)
        rows = con.execute("select x, y from entity where force = 'enemy' and type in ('unit-spawner', 'turret')").fetchall()
        con.close()
    except sqlite3.Error:
        return grid
    for x, y in rows:
        grid.setdefault((math.floor(x / ENEMY_REACH), math.floor(y / ENEMY_REACH)), []).append((x, y))
    return grid


def unsafe(pt, grid):
    """Is pt within ENEMY_REACH of a spawner or worm of enemy_grid()?"""
    cx, cy = math.floor(pt[0] / ENEMY_REACH), math.floor(pt[1] / ENEMY_REACH)
    return any(math.dist(pt, q) < ENEMY_REACH
               for i in (cx - 1, cx, cx + 1) for j in (cy - 1, cy, cy + 1) for q in grid.get((i, j), ()))


def hub():
    """Where the robots and the building items start from: the robot fab's roboport, or None."""
    try:
        return next(((e["x"], e["y"]) for e in json.loads((PLANS / f"{FAB_NAME}.json").read_text(encoding="utf-8"))["entities"]
                     if e["item"] == "roboport"), None)
    except (OSError, ValueError, KeyError):
        return None


def unsafe_flight(pt, grid, start):
    """Is pt, or the straight flight to it from `start` (robots fly straight, over nests too),
    within ENEMY_REACH of a spawner or worm? (2026-12-21: robots from the base to ghosts 1,000
    tiles north crossed the nest at (45,-490) one after another.)"""
    if unsafe(pt, grid):
        return True
    if start is None:
        return False
    n = int(math.dist(pt, start) // (ENEMY_REACH / 2))
    return any(unsafe((start[0] + (pt[0] - start[0]) * k / (n + 1), start[1] + (pt[1] - start[1]) * k / (n + 1)), grid)
               for k in range(1, n + 1))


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
             walker = {}, adjust = {}, clearing = {}, set = 0, wild = 0, ports = 0, stock = {},
             researched = f.technologies["construction-robotics"].researched}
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
local I = defines.inventory
-- Which inventory of the entity a `put` item goes to (insert plans name it).
local function inventory_for(proto, name)
  local it = prototypes.item[name]
  if not it then return nil end
  if proto.type == "roboport" then
    return it.type == "repair-tool" and I.roboport_material or I.roboport_robot
  end
  if proto.type == "ammo-turret" then return I.turret_ammo end
  if it.type == "module" then
    if proto.type == "lab" then return I.lab_modules end
    if proto.type == "mining-drill" then return I.mining_drill_modules end
    if proto.type == "beacon" then return I.beacon_modules end
    return I.crafter_modules or I.assembling_machine_modules
  end
  if proto.burner_prototype and it.fuel_value and it.fuel_value > 0 then return I.fuel end
  if proto.type == "container" or proto.type == "logistic-container" then return I.chest end
  if proto.type == "lab" then return I.lab_input end
  return nil
end
local function insert_plan(proto, put)
  local plan = {}
  for name, count in pairs(put) do
    local inv = inventory_for(proto, name)
    if not inv then return nil end
    local size, positions, stack, left = prototypes.item[name].stack_size, {}, 0, count
    while left > 0 do
      local c = math.min(size, left)
      positions[#positions + 1] = {inventory = inv, stack = stack, count = c}
      stack, left = stack + 1, left - c
    end
    plan[#plan + 1] = {id = {name = name}, items = {in_inventory = positions}}
  end
  return plan
end
-- Settings a player makes by hand on a standing entity: chest bar, splitter priority.
local function settle(e, ent)
  local changed = false
  if ent.bar and (e.type == "container" or e.type == "logistic-container") then
    local inv = e.get_inventory(I.chest)
    if inv and inv.get_bar() > #inv then
      if real then inv.set_bar(ent.bar + 1) end
      changed = true
    end
  end
  if ent.priority and e.type == "splitter" and e.splitter_output_priority ~= ent.priority then
    if real then e.splitter_output_priority = ent.priority end
    changed = true
  end
  return changed
end
for _, ent in ipairs(p.entities) do
  local item = prototypes.item[ent.item]
  local proto = item and item.place_result
  if not proto then
    out.blocked[#out.blocked + 1] = {ent.i, "not placeable: " .. ent.item}
  else
    local dir = defines.direction[ent.dir or "north"]
    local here, lower = standing(s, proto, ent.x, ent.y)
    if here and not lower then
      out.exists[#out.exists + 1] = ent.i
      if settle(here, ent) then out.set = out.set + 1 end
      -- A belt the wrong way or a machine with another recipe: the walkers set it right.
      if (ent.dir and here.direction ~= dir and (here.type == "transport-belt" or here.type == "splitter"
          or here.type == "underground-belt")) or (ent.recipe and here.type == "assembling-machine"
          and (not here.get_recipe() or here.get_recipe().name ~= ent.recipe)) then
        out.adjust[#out.adjust + 1] = ent.i
      end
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
      local b = proto.collision_box
      local r = math.max(-b.left_top.x, -b.left_top.y, b.right_bottom.x, b.right_bottom.y)
      local area = {{ent.x - r, ent.y - r}, {ent.x + r, ent.y + r}}
      local wild = s.find_entities_filtered{area = area, type = {"tree", "simple-entity"}}
      for _, w in pairs(wild) do
        if real and not w.to_be_deconstructed() then w.order_deconstruction(f) end
      end
      out.wild = out.wild + #wild
      -- `replace`: our own buildings in the way are deconstructed first (robots take them home).
      local ours = 0
      if ent.replace then
        for _, o in pairs(s.find_entities_filtered{area = area, force = f}) do
          if o.type ~= "character" and o.type ~= "entity-ghost" and o.minable then
            ours = ours + 1
            if real and not o.to_be_deconstructed() then o.order_deconstruction(f) end
          end
        end
      end
      local ok = s.can_place_entity{name = proto.name, position = {ent.x, ent.y}, direction = dir, force = f,
                                    build_check_type = defines.build_check_type.manual_ghost}
      if not ok and ours > 0 then
        out.clearing[#out.clearing + 1] = ent.i         -- the old building goes first
      elseif not ok and #wild > 0 then
        out.waiting[#out.waiting + 1] = ent.i           -- the trees go first; the next pass places it
      elseif not ok then
        local what = {}
        for _, o in pairs(s.find_entities_filtered{area = area}) do
          if o.type ~= "character" and o.type ~= "item-entity" and o.type ~= "corpse" then what[#what + 1] = o.name end
        end
        out.blocked[#out.blocked + 1] = {ent.i, "blocked by " .. (#what > 0 and table.concat(what, ",", 1, math.min(#what, 3)) or "terrain")}
      elseif ent.put and not insert_plan(proto, ent.put) then
        out.walker[#out.walker + 1] = ent.i             -- no inventory for that item: a character puts it
      elseif not real then
        out.place[#out.place + 1] = ent.i
      else
        local g = s.create_entity{name = "entity-ghost", inner_name = proto.name, position = {ent.x, ent.y},
                                  direction = dir, force = f, type = ent.ug,
                                  build_check_type = defines.build_check_type.manual_ghost}
        local fine = g ~= nil
        if fine and ent.recipe then
          pcall(function() g.set_recipe(ent.recipe) end)
          local ok2, got = pcall(function() local rc = g.get_recipe() return rc and rc.name end)
          fine = ok2 and got == ent.recipe
        end
        if fine and ent.put then
          fine = pcall(function() g.insert_plan = insert_plan(proto, ent.put) end)
        end
        if fine and ent.priority then
          fine = pcall(function() g.splitter_output_priority = ent.priority end)
        end
        if not g then
          out.blocked[#out.blocked + 1] = {ent.i, "the game refused the ghost"}
        elseif not fine then
          g.destroy()                                     -- a ghost that would come out wrong: walkers
          out.walker[#out.walker + 1] = ent.i
        else
          out.place[#out.place + 1] = ent.i
        end
      end
    end
  end
end
-- Tile ghosts (landfill and the like) where a plan lists tiles.
out.tiles = 0
for _, t in ipairs(p.tiles or {}) do
  local here = s.get_tile(t.x, t.y)
  if here.name ~= t.name and covered(t.x, t.y) then
    local ok = s.can_place_entity{name = "tile-ghost", inner_name = t.name, position = {t.x, t.y}, force = f}
    if ok then
      if real then s.create_entity{name = "tile-ghost", inner_name = t.name, position = {t.x, t.y}, force = f} end
      out.tiles = out.tiles + 1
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

CHUNK = 250   # entities per RCON call: every call stays short
KEYS = ("exists", "ghost", "place", "upgrade", "uncovered", "blocked", "waiting", "walker", "adjust", "clearing")


def robot_entities(plan):
    """Indices of the plan entities robots may build: all of them. What a robot cannot do (a
    recipe ghost the game refuses, a `put` with no inventory to name) falls back to the walkers
    when the ghost is tried; a standing entity to turn or re-recipe goes to them too."""
    return list(range(len(plan["entities"])))


def ghost_payload(plan, indices):
    """The fields the walking builder handles (build.orders / survey), in the form the ghost
    code takes: dir (an inserter's `drop` turned into its direction), ug, recipe, put, bar,
    priority (splitters), replace."""
    ents = []
    for i in indices:
        e = plan["entities"][i]
        d = {"i": i, "item": e["item"], "x": e["x"], "y": e["y"]}
        if e.get("drop"):
            d["dir"] = DROP_DIR[e["drop"]]
        elif e.get("dir"):
            d["dir"] = e["dir"]
        for k in ("ug", "recipe", "put", "bar", "priority", "replace"):
            if e.get(k):
                d[k] = e[k]
        ents.append(d)
    return ents


def ghost(plan, indices=None, dry=True, assume=False, sites=None):
    """Ghosts (with recipes, directions, underground types, insert plans for `put`, splitter
    priorities), upgrade orders for lower tiers, deconstruction orders for trees, rocks and
    (with `replace`) our buildings in the way, chest bars on what stands, tile ghosts for a
    plan's `tiles`. Real only when construction-robotics is researched and not `dry`; only
    inside the construction area of a roboport that stands. In batches of CHUNK entities.
    Returns the merged report (lists of entity indices per outcome)."""
    from .build import STANDING, lua_json
    indices = robot_entities(plan) if indices is None else list(indices)
    sites = roboport_sites() if sites is None else sites
    # No ghost within a worm's reach of a nest, or behind one as the robot flies from the hub:
    # a robot flies to it and is shot, and the next one follows. They count as uncovered, so walkers and the assault have them.
    # (2026-12-21: 223 robots lost in 30 min after the north ring joined.)
    grid = enemy_grid()
    start = hub()
    unsafe_i = [i for i in indices if unsafe_flight((plan["entities"][i]["x"], plan["entities"][i]["y"]), grid, start)]
    if unsafe_i:
        gone = set(unsafe_i)
        indices = [i for i in indices if i not in gone]
    items = sorted({plan["entities"][i]["item"] for i in indices}
                   | {k for i in indices for k in (plan["entities"][i].get("put") or {})})
    merged = {k: [] for k in KEYS}
    merged.update({"wild": 0, "ports": 0, "stock": {}, "researched": False, "set": 0, "tiles": 0})
    merged["uncovered"] += unsafe_i
    order = sorted(indices, key=lambda i: (plan["entities"][i]["x"], plan["entities"][i]["y"]))
    tiles = plan.get("tiles") or []
    for k in range(0, max(len(order), 1), CHUNK):
        part = order[k:k + CHUNK]
        payload = {"entities": ghost_payload(plan, part), "sites": [list(s) for s in sites], "reach": REACH,
                   "dry": dry, "assume": assume, "items": items if k == 0 else [],
                   "tiles": tiles if k == 0 else []}
        got = lua_json(STANDING + GHOST_LUA % json.dumps(payload))
        for key in KEYS:
            v = got.get(key)
            merged[key] += v if isinstance(v, list) else []
        for key in ("wild", "set", "tiles"):
            merged[key] += got.get(key, 0)
        merged["ports"] = max(merged["ports"], got.get("ports", 0))
        merged["researched"] = got.get("researched", False)
        if isinstance(got.get("stock"), dict):
            merged["stock"].update(got["stock"])
    return merged


def print_ghost(path, dry=True, assume=False):
    from .build import load_plan
    plan = load_plan(path)
    r = ghost(plan, dry=dry, assume=assume)
    real = not dry and r["researched"]
    verb = "placed" if real else "would place"
    print(f"{plan.get('name', path)}: {len(plan['entities'])} entities; {r['ports']} roboports standing; "
          f"construction-robotics {'researched' if r['researched'] else 'NOT researched'}")
    print(f"  stand {len(r['exists'])} (settings to make {r['set']}, to turn/re-recipe by walkers {len(r['adjust'])}), "
          f"ghost already {len(r['ghost'])}, {verb} {len(r['place'])} ghosts, {len(r['upgrade'])} upgrade orders, "
          f"{r['wild']} trees/rocks to mark, waiting on trees {len(r['waiting'])}, our buildings to clear first "
          f"{len(r['clearing'])}, tile ghosts {r['tiles']}, outside coverage {len(r['uncovered'])}, "
          f"blocked {len(r['blocked'])}, left to walkers {len(r['walker'])}")
    for i, why in r["blocked"][:15]:
        e = plan["entities"][i]
        print(f"  blocked: {e['item']} at {e['x']},{e['y']}: {why}")
    need = Counter(plan["entities"][i]["item"] for i in r["place"] + r["upgrade"])
    for i in r["place"]:
        need.update(plan["entities"][i].get("put") or {})
    if need:
        print("  items robots will need: " + ", ".join(f"{n} {k}" for k, n in need.most_common()))
    if not dry and not r["researched"]:
        print("  nothing placed: construction-robotics is not researched")
    return r


def print_verify(path):
    """build.verify, plus what is still a ghost or an order (robots at work, not missing)."""
    from .build import load_plan, verify
    plan = load_plan(path)
    result = verify(plan)
    missing = [i for i, r in enumerate(result) if not r["ok"]]
    pending = ghost(plan, missing, dry=True) if missing else {"ghost": [], "uncovered": []}
    print(f"{sum(1 for r in result if r['ok'])} of {len(result)} entities stand; of the {len(missing)} missing, "
          f"{len(pending['ghost'])} are ghosts or upgrade orders waiting for robots, "
          f"{len(pending.get('uncovered', []))} are outside robot coverage")
    return result


ROBOT_TARGET, ROBOT_GOAL = 1000, 10000   # the user's order (2026-12-20): 1,000 first, 10,000 in the end
ROBOT_RATE = 6.75 + 18                  # robots-fab + robots-fab-2 at design, robots a minute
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
-- Robots made: the force's production statistics (what every assembler finished), all time
-- and over the last ten minutes, for the 1,000 / 10,000 target.
local ok, st = pcall(function() return f.get_item_production_statistics(s) end)
if ok and st then
  out.made = st.get_input_count("construction-robot")
  local ok2, ten = pcall(function() return st.get_flow_count{name = "construction-robot", category = "input",
                                                              precision_index = defines.flow_precision_index.ten_minutes, count = true} end)
  if ok2 then out.made_10min = ten end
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
    if r.get("made") is not None:
        rate = r.get("made_10min", 0) / 10
        total = sum(n["all"] for n in r["nets"]) if isinstance(r["nets"], list) else 0
        left = ROBOT_TARGET - r["made"]
        eta = f", {ROBOT_TARGET} in {left / rate:.0f} min at this rate" if rate > 0 and left > 0 else ""
        print(f"  robots made {r['made']} of {ROBOT_TARGET} ({100 * r['made'] / ROBOT_TARGET:.1f}%), "
              f"{rate:.1f}/min over 10 min (design {ROBOT_RATE:.0f}/min){eta}; in networks {total}; final target {ROBOT_GOAL}")
    need = r["need"] if isinstance(r["need"], dict) else {}
    stock = r["stock"] if isinstance(r["stock"], dict) else {}
    short = {k: v - stock.get(k, 0) for k, v in need.items() if v > stock.get(k, 0)}
    print(f"  ghosts {r['ghosts']}" + (": missing " + ", ".join(f"{k} {v}" for k, v in sorted(short.items(), key=lambda kv: -kv[1]))
                                       if short else (" (all materials in the network)" if need else "")))
    return r


# --- stray ghosts: orders no plan stands behind --------------------------------------------

STRAY_NAMES = ("gun-turret",)   # ghost names `stray` looks at unless told otherwise
STRAY_MATCH = 1.5               # tiles: a ghost this close to a plan entity of its name is the plan's
STRAY_BATCH = 200               # ghosts cancelled in one RCON call
STRAY_LIMIT = 5000              # ghosts read at most in one call
STRAY_EVERY = 3600              # seconds between two runs from the director
STRAY_FRESH = 7200              # plan files this new are kept like queued ones (not scheduled yet)
QUEUE = ROOT / "config" / "build-queue.json"
GRAPH = ROOT / "config" / "plan-graph.json"

STRAY_READ_LUA = r'''
local p = helpers.json_to_table([==[%s]==])
local s, f = game.surfaces[1], game.forces.player
local out, seen, R = {ghosts = {}, ports = 0, full = false}, {}, 55
for _, q in ipairs(p.sites) do
  local r = s.find_entity("roboport", q)
  if r then
    out.ports = out.ports + 1
    local filt = {area = {{q[1] - R, q[2] - R}, {q[1] + R, q[2] + R}}, type = "entity-ghost", force = f, limit = p.limit}
    if p.names then filt.ghost_name = p.names end
    for _, g in pairs(s.find_entities_filtered(filt)) do
      local k = g.unit_number or (g.position.x .. "," .. g.position.y)
      if not seen[k] then
        seen[k] = true
        if #out.ghosts >= p.limit then out.full = true break end
        local it = g.ghost_prototype.items_to_place_this
        out.ghosts[#out.ghosts + 1] = {g.ghost_name, g.position.x, g.position.y, it and it[1] and it[1].name or ""}
      end
    end
  end
end
rcon.print(helpers.table_to_json(out))
'''

STRAY_CANCEL_LUA = r'''
local p = helpers.json_to_table([==[%s]==])
local s, f = game.surfaces[1], game.forces.player
local gone = 0
for _, g in ipairs(p) do
  for _, e in pairs(s.find_entities_filtered{position = {g[2], g[3]}, radius = 0.5, type = "entity-ghost",
                                             ghost_name = g[1], force = f, limit = 1}) do
    e.destroy()
    gone = gone + 1
  end
end
rcon.print(gone)
'''


def protected_plans(queue_path=QUEUE, graph_path=GRAPH):
    """(queued, graphed): the plans whose ghosts are never stray, the build queue's and the plan
    graph's. Raises when the queue cannot be read or is empty: then nothing is known to be stray."""
    try:
        queue = json.loads(Path(queue_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as why:
        raise SystemExit(f"stray: the build queue cannot be read ({why}); nothing is cancelled")
    queued = [q if isinstance(q, str) else (q or {}).get("name") for q in queue]
    queued = [n for n in queued if n]
    if not queued:
        raise SystemExit("stray: the build queue is empty; nothing is cancelled")
    try:
        graphed = [n for n in json.loads(Path(graph_path).read_text(encoding="utf-8")).get("plans") or {}
                   if n not in queued]
    except (OSError, ValueError):
        graphed = []
    # plans written in the last STRAY_FRESH seconds that the scheduler has not queued yet
    import time
    for path in PLANS.glob("*.json"):
        try:
            if time.time() - path.stat().st_mtime < STRAY_FRESH and path.stem not in queued and path.stem not in graphed:
                graphed.append(path.stem)
        except OSError:
            pass
    return queued, graphed


def plan_index(queued, graphed=(), plans_dir=None):
    """{entity or item name: [(x, y), ...]} over the plans. A queued plan whose file cannot be read
    stops the run (its ghosts could not be told apart); a graph-only plan without a file is skipped."""
    plans_dir = Path(plans_dir or PLANS)
    queued = list(queued)
    index = {}
    for name in queued + [n for n in graphed if n not in queued]:
        path = plans_dir / f"{name}.json"
        try:
            ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        except FileNotFoundError:
            if name in queued:
                raise SystemExit(f"stray: queued plan {name} has no file; nothing is cancelled")
            continue
        except (OSError, ValueError, KeyError) as why:
            raise SystemExit(f"stray: plan {name} cannot be read ({why}); nothing is cancelled")
        for e in ents:
            for key in {e.get("name"), e.get("item")} - {None}:
                index.setdefault(key, []).append((float(e["x"]), float(e["y"])))
    return index


def split_stray(ghosts, index, match=STRAY_MATCH):
    """(stray, owned): ghosts [name, x, y, item] with and without a plan entity of their name
    (or item) within `match` tiles on both axes."""
    buckets = {}
    for key, pts in index.items():
        b = buckets.setdefault(key, {})
        for x, y in pts:
            b.setdefault((math.floor(x / 4), math.floor(y / 4)), []).append((x, y))
    stray, owned = [], []
    for g in ghosts:
        name, x, y = g[0], float(g[1]), float(g[2])
        hit = False
        for key in {name, g[3] if len(g) > 3 else None} - {None, ""}:
            b = buckets.get(key)
            if not b:
                continue
            cx, cy = math.floor(x / 4), math.floor(y / 4)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for px, py in b.get((cx + dx, cy + dy), ()):
                        if abs(px - x) <= match and abs(py - y) <= match:
                            hit = True
                            break
                    if hit:
                        break
                if hit:
                    break
            if hit:
                break
        (owned if hit else stray).append(g)
    return stray, owned


def stray(names=STRAY_NAMES, dry=True, call=None, sites=None, index=None):
    """Cancel entity-ghosts that belong to no queued or graphed plan, read in one 110 x 110 box per
    standing roboport (what a player's deconstruction planner does to a ghost). names=None: every
    ghost name. Returns {"ports", "read", "owned", "stray": {name: n}, "cancelled", "full", "where"}."""
    if call is None:
        from . import rcon
        from .build import lua_json

        def call(lua, arg):
            return lua_json(lua % json.dumps(arg)) if lua is STRAY_READ_LUA else rcon.lua(lua % json.dumps(arg))
    if index is None:
        index = plan_index(*protected_plans())
    sites = roboport_sites() if sites is None else sites
    got = call(STRAY_READ_LUA, {"sites": [list(s) for s in sites], "limit": STRAY_LIMIT,
                                **({"names": list(names)} if names else {})})
    ghosts = got.get("ghosts") if isinstance(got.get("ghosts"), list) else []
    bad, owned = split_stray(ghosts, index)
    rep = {"ports": got.get("ports", 0), "read": len(ghosts), "owned": len(owned), "full": bool(got.get("full")),
           "stray": dict(Counter(g[0] for g in bad)), "cancelled": 0, "where": None}
    if bad:
        xs, ys = [g[1] for g in bad], [g[2] for g in bad]
        rep["where"] = (math.floor(min(xs)), math.floor(min(ys)), math.ceil(max(xs)), math.ceil(max(ys)))
    if not dry:
        for i in range(0, len(bad), STRAY_BATCH):
            out = call(STRAY_CANCEL_LUA, [[g[0], g[1], g[2]] for g in bad[i:i + STRAY_BATCH]])
            try:
                rep["cancelled"] += int(str(out).strip() or 0)
            except ValueError:
                pass
    return rep


def print_stray(names=STRAY_NAMES, dry=True):
    rep = stray(names, dry=dry)
    total = sum(rep["stray"].values())
    print(f"stray ghosts ({', '.join(names) if names else 'all names'}): read {rep['read']} in {rep['ports']} roboport boxes"
          + (" (limit reached)" if rep["full"] else "") + f"; {rep['owned']} belong to a plan; {total} stray"
          + (": " + ", ".join(f"{k} {v}" for k, v in sorted(rep["stray"].items(), key=lambda kv: -kv[1])) if total else "")
          + (f" in {rep['where']}" if rep["where"] else ""))
    print("dry run: nothing cancelled" if dry else f"cancelled {rep['cancelled']}")
    return rep


def unsafe_ghosts(dry=True, call=None, sites=None, grid=None):
    """Cancel every entity-ghost within a worm's reach of a nest (read like stray(): one box per
    standing roboport). Returns {"read", "unsafe": {name: n}, "cancelled"}."""
    if call is None:
        from . import rcon
        from .build import lua_json

        def call(lua, arg):
            return lua_json(lua % json.dumps(arg)) if lua is STRAY_READ_LUA else rcon.lua(lua % json.dumps(arg))
    grid = enemy_grid() if grid is None else grid
    sites = roboport_sites() if sites is None else sites
    got = call(STRAY_READ_LUA, {"sites": [list(s) for s in sites], "limit": STRAY_LIMIT})
    ghosts = got.get("ghosts") if isinstance(got.get("ghosts"), list) else []
    start = hub()
    bad = [g for g in ghosts if unsafe_flight((g[1], g[2]), grid, start)]
    rep = {"read": len(ghosts), "unsafe": dict(Counter(g[0] for g in bad)), "cancelled": 0}
    if not dry:
        for i in range(0, len(bad), STRAY_BATCH):
            out = call(STRAY_CANCEL_LUA, [[g[0], g[1], g[2]] for g in bad[i:i + STRAY_BATCH]])
            try:
                rep["cancelled"] += int(str(out).strip() or 0)
            except ValueError:
                pass
    return rep


def stray_tick(state, log, now=None):
    """The director's hourly call: cancel stray ghosts of STRAY_NAMES. state keeps 'stray_next'."""
    import time
    now = now or time.time()
    # Every 5 minutes: ghosts a robot would die for (a nest grew, or the ghost is older than the rule).
    if now >= state.get("unsafe_next", 0):
        state["unsafe_next"] = now + 300
        danger = unsafe_ghosts(dry=False)
        if danger["cancelled"]:
            log(f"unsafe ghosts: cancelled {danger['cancelled']} within a worm's reach of a nest ({danger['unsafe']})")
    if now < state.get("stray_next", 0):
        return None
    state["stray_next"] = now + STRAY_EVERY
    rep = stray(STRAY_NAMES, dry=False)
    if rep["cancelled"] or rep["stray"]:
        log(f"stray ghosts: cancelled {rep['cancelled']} of {sum(rep['stray'].values())} ({rep['stray']}), "
            f"{rep['owned']} kept for their plans")
    return rep


# --- the foreman's ghost mode -------------------------------------------------------------

DECON_LUA = r'''
local a = helpers.json_to_table([==[%s]==])
local s, f = game.surfaces[1], game.forces.player
local out = {ordered = {}, declined = {}, gone = {}, researched = f.technologies["construction-robotics"].researched}
if not out.researched then rcon.print(helpers.table_to_json(out)) return end
local budget = a.budget          -- network id (as a string) -> orders it may still take
for k, e in ipairs(a.items) do
  local t = s.find_entity(e.name, {e.x, e.y})
  if not t or t.force ~= f then
    out.gone[#out.gone + 1] = k
  elseif t.to_be_deconstructed() then
    out.ordered[#out.ordered + 1] = k             -- ordered before: still the robots' job
  else
    local took = false
    for _, n in pairs(s.find_logistic_networks_by_construction_area(t.position, f) or {}) do
      local id = tostring(n.network_id)
      if budget[id] == nil then budget[id] = n.available_construction_robots * a.per_robot end
      if budget[id] > 0 then
        t.order_deconstruction(f)
        budget[id] = budget[id] - 1
        out.ordered[#out.ordered + 1] = k
        took = true
        break
      end
    end
    if not took then out.declined[#out.declined + 1] = k end
  end
end
out.budget = budget
rcon.print(helpers.table_to_json(out))
'''
DECON_BATCH = 250        # entities per RCON call (every one is looked at: none is dropped)
DECON_PER_ROBOT = 2      # orders a call may give a network per free construction robot


def split_deconstruct(results):
    """(for robots, for walkers, gone) from the per-batch Lua results [(batch, result)]: every
    entity lands in exactly one list. A batch with no answer goes to the walkers."""
    robots_, walkers, gone = [], [], []
    for batch, got in results:
        if not got or not got.get("researched"):
            walkers += batch
            continue
        seen = set()
        for key, into in (("ordered", robots_), ("declined", walkers), ("gone", gone)):
            for k in got.get(key) or []:
                if 1 <= k <= len(batch) and k not in seen:
                    seen.add(k)
                    into.append(batch[k - 1])
        walkers += [e for k, e in enumerate(batch, 1) if k not in seen]   # unanswered: walkers
    return robots_, walkers, gone


def deconstruct(doomed, dry=False, call=None):
    """Deconstruction orders for [{name, x, y}] where a covering network has free construction
    robots: at most DECON_PER_ROBOT orders per free robot of each network (read in the game),
    in batches of DECON_BATCH, every entity looked at. Returns the ones the walkers take down:
    outside coverage, or where the network has no robot to spare (2026-12-20: 1,061 entities
    were marked under a network with 0 robots, and all past the first 500 were dropped)."""
    from .build import lua_json
    call = call or (lambda payload: lua_json(DECON_LUA % json.dumps(payload)))
    sites = roboport_sites()
    inside = [e for e in doomed if covered(e["x"], e["y"], sites)]
    outside = [e for e in doomed if not covered(e["x"], e["y"], sites)]
    if not inside:
        return outside
    if dry:
        return doomed
    budget, results = {}, []
    for k in range(0, len(inside), DECON_BATCH):
        batch = inside[k:k + DECON_BATCH]
        got = call({"items": [{"name": e["name"], "x": e["x"], "y": e["y"]} for e in batch],
                    "budget": budget, "per_robot": DECON_PER_ROBOT})
        if isinstance(got, dict) and isinstance(got.get("budget"), dict):
            budget = got["budget"]
        results.append((batch, got if isinstance(got, dict) else None))
    _, walkers, _ = split_deconstruct(results)
    return outside + walkers


def _cut_stock(stock, taken=None, floor=None, budget=None):
    """What build.prepare leaves out of the depot stock: `taken` (other teams' reservations),
    `floor` (stays for repairs and ammunition), `budget` (this plan's share), the same rules."""
    order = list(getattr(stock, "order", range(len(stock.chests))))
    for (k, item), n in (taken or {}).items():
        if k < len(stock.chests):
            stock.chests[k][item] = max(0, stock.chests[k][item] - n)
    for item, keep in (floor or {}).items():
        for i in reversed(order):
            cut = min(keep, stock.chests[i][item])
            stock.chests[i][item] -= cut
            keep -= cut
    for item, allow in (budget or {}).items():
        cut = max(0, sum(stock.chests[i][item] for i in order) - max(0, int(allow)))
        for i in reversed(order):
            if cut <= 0:
                break
            k = min(cut, stock.chests[i][item])
            stock.chests[i][item] -= k
            cut -= k


def split_by_stock(plan, r):
    """(robot, waiting, walk) entity indices from a ghost() report: ghosts that stand first, then
    new ghosts and upgrades, while the network's stock (r["stock"]) lasts; trees and old
    buildings in the way are robot orders; everything else is walked."""
    have = Counter({k: int(v) for k, v in (r.get("stock") or {}).items()})

    def served(i):
        e = plan["entities"][i]
        want = Counter({e["item"]: 1, **(e.get("put") or {})})
        if all(have[k] >= n for k, n in want.items()):
            have.subtract(want)
            return True
        return False

    pending = [i for i in sorted(set(r.get("ghost", []))) if served(i)]
    placing = [i for i in sorted(set(r.get("place", [])) | set(r.get("upgrade", []))) if served(i)]
    robot = sorted(set(placing) | set(r.get("clearing", [])) | set(r.get("waiting", [])))
    waiting = set(pending)
    done = set(r.get("exists", [])) - set(r.get("adjust", []))
    walk = [i for i in range(len(plan["entities"])) if i not in set(robot) and i not in waiting and i not in done]
    return robot, waiting, walk


def prepare(path, workers=1, partial=False, taken=None, floor=None, budget=None):
    """build.prepare when robots build: entities inside coverage whose items the network holds
    (mall passive providers, robots-feed, storage) are ghosted (at start); everything else is
    walked as before: outside coverage, items the network lacks (also ghosts already standing
    that wait for such an item: the walker builds over them), turning or re-recipeing what
    stands, refused ghosts. Without a working network this is exactly build.prepare.

    Returns (plan, info, jobs, left) like build.prepare. plan["_ghost"] lists the indices to
    ghost when the jobs start (see start), plan["_pending"] counts ghosts and orders already
    waiting for robots (the plan is not finished, but it needs no builder)."""
    from . import build
    sites = roboport_sites()
    hubs = hub_chests()
    plan = build.load_plan(path)
    candidates = [i for i in robot_entities(plan) if covered(plan["entities"][i]["x"], plan["entities"][i]["y"], sites)]
    fallback = lambda: build.prepare(path, workers, partial, taken=taken, floor=floor, budget=budget)
    if not (sites and hubs and candidates):
        return fallback()
    r = ghost(plan, candidates, dry=True, sites=sites)
    if not r["researched"] or not r["ports"]:
        return fallback()
    # Robots get only what the network holds (2026-12-20: 496 ghosts of x-east-plant-a waited
    # for fast belts the network did not have while the walkers were kept off them). The ghosts
    # that stand first, then new ones, while the network's stock lasts; everything else, and
    # every ghost whose item is not in the network, is the walkers' (a walker builds over a ghost).
    robot, waiting, walk = split_by_stock(plan, r)
    sub = {**plan, "entities": [plan["entities"][i] for i in walk]}
    info = build.survey(sub, extra=[])
    later = build.later_recipes(path)
    for ent, res in zip(sub["entities"], info["entities"]):
        if (ent["x"], ent["y"]) in later:
            res.pop("recipe", None)
    stock = build.Stock(info)
    _cut_stock(stock, taken, floor, budget)
    jobs, left = build.arrange(sub, info, stock, workers, partial) if walk else ([], 0)
    ghosted = list(robot)
    if ghosted:
        jobs.append((ghosted, None, []))      # in the network already: ghosts only, no courier
    plan["_ghost"], plan["_pending"] = ghosted, len(waiting)
    return plan, info, jobs, left


def start(plan, jobs):
    """Place the ghosts the prepare chose, then send the walking builders."""
    from . import build
    if plan.get("_ghost"):
        ghost(plan, plan["_ghost"], dry=False)
    walking = [j for j in jobs if j[2]]
    return build.start(walking) if walking else []


# --- main ---------------------------------------------------------------------------------

def main():
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("--") or a == "-q"}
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
    elif cmd == "stray":
        names = None if "--all" in flags else (opt["--names"].split(",") if "--names" in opt else STRAY_NAMES)
        print_stray(names, dry="--dry" in flags)
    elif cmd == "mall":
        print_mall(logistic="--logistic" in flags, quiet="-q" in flags, save="--dry" not in flags)
    elif cmd == "cover":
        hub = tuple(map(float, opt["--hub"].split(","))) if "--hub" in opt else None
        p, rep = cover(args[1:], bots=int(opt.get("--bots", 0)), name=opt.get("--save"), hub_near=hub)
        print(p.draw(margin=1) if "-q" not in flags else "", rep)
        if "--save" in opt:
            print(p.save())
    elif cmd == "grid":
        ok, gaps = check_grid()
        print(f"lattice joins: {ok} (gaps {sorted(set(gaps))})")
        for i, j in zip(map(int, args[1::2]), map(int, args[2::2])):
            print(f"cell ({i},{j}): roboports at {grid_sites(i, j)}")
    elif cmd == "frontier":
        frontier(save="--save" in flags, limit=int(opt.get("--max", 12)))
    elif cmd == "extend":
        p, rep = extend(args[1:], opt.get("--save", next_ring_name()), limit=int(opt.get("--max", 40)))
        if "-q" not in flags and p.entities:
            print(p.draw(margin=1))
        print({k: v for k, v in rep.items()})
        if "--save" in opt and rep["added"]:
            print(p.save())
    elif cmd == "verify":
        print_verify(args[1])
    elif cmd == "fab":
        p, rates = fab(save="--dry" not in flags)
        if "-q" not in flags:
            print(p.draw(margin=1))
        print(f"{p.name}: {len(p.entities)} entities; " + ", ".join(f"{k} {v:g}" for k, v in rates.items()))
        if "--dry" not in flags:
            from . import late, oil
            oil.check([p.name], exclude=late.NAMES)
    elif cmd == "depot":
        p, deps = depot_taps(save="--dry" not in flags)
        if "-q" not in flags:
            print(p.draw(margin=1))
        print(p.description if not p.problems else "problems:\n  " + "\n  ".join(p.problems))
        for d in deps:
            print("  " + json.dumps(d) + ",")
    elif cmd == "feed":
        feed(save="--dry" not in flags)
    elif cmd == "cloud":
        cloud_cover(save="--save" in flags, limit=int(opt.get("--max", CLOUD_PLAN_MAX)))
    elif cmd == "fab2":
        p, rates = fab2(save="--dry" not in flags)
        if "-q" not in flags:
            print(p.draw(margin=1))
        print(f"{p.name}: {len(p.entities)} entities; " + ", ".join(f"{k} {v:g}" for k, v in rates.items()))
        if "--dry" not in flags:
            from . import oil
            oil.check([p.name])
    elif cmd == "link":
        p, rep = link(save="--dry" not in flags)
        print(f"{p.name}: roboports {rep['added']}; joins {rep['joined']}" + (f"; problems {p.problems}" if p.problems else ""))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
