"""Perimeter defence: gun turrets on the outline of the factory, moving out as it grows.

  bin/perimeter              the outline, the ring's numbers and coverage (read-only, no RCON)
  bin/perimeter map          the outline, posts and turrets as a text picture
  bin/perimeter ring         write plans/defense-ring-*.json (one per sector) and print the queue lines
  bin/perimeter update       recompute the outline; add posts outward, drop unbuilt posts that
                             fell inside, list the turrets to pick up (--apply writes the ring files)
  bin/perimeter pickup       pick up the turrets that `update` lists as ready (--dry lists only):
                             takes them (and their feeding inserters) out of the owning plan
                             files, deletes a plan that becomes empty (the scheduler forgets
                             it with its file), then sends one helper to unbuild them
  bin/perimeter tick         what the director runs every few minutes (prints the result)

Enemies never spawn inside the factory, so the turrets belong on its edge (docs/defense.md,
"外周の防衛"). The outline is computed from the local map (world.db) and the queued plans:

  1. every building of ours that is not a defence, and every entity of the queued plans, marks
     a 4-tile cell;
  2. gaps up to 24 tiles are closed, parts thinner than 12 tiles (pipelines, pole lines, outpost
     belts) are opened away: what is left is the bulk; the thin parts are "links";
  3. the bulk grown by 8 tiles, with its holes filled, is the region to hold; each separate
     piece is a ring (the largest is the base, the others outposts);
  4. posts: every outline point needs NEED turrets within DESIGN tiles (range 18, designed at 16),
     NEED_HOT toward the nests the pollution cloud reaches (runtime/threat-nests.json, written by
     bin/threat). Outline points in or facing a lake need none. Turrets that stand or are
     queued count; the rest is chosen greedily among free ground that a hauler can walk to
     (agent/tidy.py Walk) and that no plan reserves. Links get one turret in reach of each cell.

Ammunition: a post is a turret placed with FILL magazines; the quartermaster's loop picks up
every turret that no belt or chest feeds (agent/quartermaster.py), so nothing else is built.
"""
import json
import math
import sys
import time

from . import safepath
from .paths import ROOT, RUNTIME, write_atomic

PLANS = ROOT / "plans"
STATE = RUNTIME / "perimeter.json"
NESTS = RUNTIME / "threat-nests.json"
PREFIX = "defense-ring-"
SITE = "defense-site-"   # defence v2 plans of the outposts (agent/defense.py site_plan)
SITE_MIN_SHARE = 0.3     # an outpost gets its v2 plan once this much of it stands, or it is queued

CELL = 4            # tiles a side of the coarse grid
CLOSE = 3           # cells: gaps up to 2 * CLOSE cells between buildings belong to the factory
OPEN = 1            # cells: parts under 2 * OPEN + 1 cells thick are links, not bulk
MARGIN = 2          # cells the outline stands off the bulk
OUTPOST_MIN = 12    # layout: cells of bulk (192 tiles) before a separate piece gets its own ring; an outpost does not shrink as the base grows
RANGE = 18          # game: gun turret range
DESIGN = 16         # physics: posts are spaced as if the range were this
NEED, NEED_HOT, NEED_NEAR = 2, 3, 4
NEAR_NEST = 160     # physics: an outline point this close to a hot nest takes its attacks first (medium biters from evolution 0.2: 4 turrets, 2026-12-20)
HOT_ANGLE = 40      # geometry: degrees either side of a hot nest's bearing
HOT_CLOUD, HOT_NEAR = 1, 150   # physics: a nest is hot when the pollution cloud is this many chunks away, or it is this close (biters' reach, not the base's size)
INSIDE = RANGE + 4  # physics: a turret this far inside the outline defends nothing on the edge
DEEP = 2 * RANGE + 4   # physics: ...and this far in, it may go even with no other turret near it
NEAR_RING = 2.5 * DESIGN   # physics: the stretch of outline (posts each side) that must stand before a turret behind it is taken
BAND = DESIGN // 2  # physics: an old post within half a post spacing of the outline stays where it is
FILL = 20           # game: magazines a post is placed with (one inserter-free load; the quartermaster's loop tops it up)
EMERGENCY = RANGE + 12  # physics: an emergency turret goes to a ring post at most this far from the enemies (range + its own footprint)
IRON = {"gun-turret": 40, "firearm-magazine": 4}
COPPER = {"gun-turret": 10}
NOT_FACTORY = {"ammo-turret", "electric-turret", "fluid-turret", "wall", "gate", "radar", "character"}
NOT_FACTORY_PLANS = ("defense-", "radar-", "sentinel-")
SECTORS = ["e", "se", "s", "sw", "w", "nw", "n", "ne"]  # y grows southwards


# --- morphology on sets of cells -----------------------------------------------------------

def dilate(cells, k):
    return {(x + i, y + j) for x, y in cells for i in range(-k, k + 1) for j in range(-k, k + 1)}


def erode(cells, k):
    return {(x, y) for x, y in cells
            if all((x + i, y + j) in cells for i in range(-k, k + 1) for j in range(-k, k + 1))}


def components(cells):
    todo, out = set(cells), []
    while todo:
        start = todo.pop()
        group, frontier = {start}, [start]
        while frontier:
            x, y = frontier.pop()
            for i in (-1, 0, 1):
                for j in (-1, 0, 1):
                    n = (x + i, y + j)
                    if n in todo:
                        todo.discard(n)
                        group.add(n)
                        frontier.append(n)
        out.append(group)
    return sorted(out, key=len, reverse=True)


def fill(cells):
    """The cells plus every hole they enclose."""
    xs, ys = [c[0] for c in cells], [c[1] for c in cells]
    x1, y1, x2, y2 = min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1
    outside, frontier = {(x1, y1)}, [(x1, y1)]
    while frontier:
        x, y = frontier.pop()
        for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if x1 <= n[0] <= x2 and y1 <= n[1] <= y2 and n not in cells and n not in outside:
                outside.add(n)
                frontier.append(n)
    return {(x, y) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1) if (x, y) not in outside}


def centre(cell):
    return (cell[0] * CELL + CELL / 2, cell[1] * CELL + CELL / 2)


# --- reading -------------------------------------------------------------------------------

class Site:
    """Everything the outline is computed from: the local map, the plan files, the queue."""

    def __init__(self):
        from . import defense, tidy
        from .world import World
        defense.register_sizes()
        self.world = World()
        self.files = tidy.plan_files()
        self.queue = [n for n in tidy.queued() if n in self.files]
        self.rows = self.world.db.execute(
            "select name, type, x, y, x1, y1, x2, y2 from entity where force = 'player' and type != 'character'").fetchall()
        self.standing = [(x, y) for n, t, x, y, *_ in self.rows if t == "ammo-turret" or t == "electric-turret"]
        self.owner = {}  # turret centre -> plan name (the last file that lists it)
        for name, plan in self.files.items():
            for e in plan["entities"]:
                if e["item"] in ("gun-turret", "laser-turret"):
                    self.owner[(e["x"], e["y"])] = name
        try:
            self.nests = json.loads(NESTS.read_text())
        except (OSError, ValueError):
            self.nests = []
        self.hot = [n for n in self.nests if (n.get("cloud_gap") if n.get("cloud_gap") is not None else 99) <= HOT_CLOUD
                    or (n.get("distance") or 1e9) < HOT_NEAR]
        self._walk = None
        self.safe = safepath.load(NESTS)   # nest circles no post, link or builder goes into

    def walk(self):
        if self._walk is None:
            from . import tidy
            self._walk = tidy.Walk(plans="queued", files=self.files)
        return self._walk

    def factory_cells(self):
        """Cells of the factory proper: what stands and is no defence, and the queued plans."""
        skip = set()
        for name, plan in self.files.items():
            if name.startswith(NOT_FACTORY_PLANS):
                skip.update((round(e["x"] * 2), round(e["y"] * 2)) for e in plan["entities"])
        cells = set()
        self.wired = set()  # cells that hold more than poles: a bare pole line is not worth a turret
        for name, kind, x, y, x1, y1, x2, y2 in self.rows:
            if kind in NOT_FACTORY or (round(x * 2), round(y * 2)) in skip:
                continue
            for cx in range(math.floor(x1 / CELL), math.floor((x2 - 0.01) / CELL) + 1):
                for cy in range(math.floor(y1 / CELL), math.floor((y2 - 0.01) / CELL) + 1):
                    cells.add((cx, cy))
                    if kind != "electric-pole":
                        self.wired.add((cx, cy))
        for name in self.queue:
            if name.startswith(NOT_FACTORY_PLANS):
                continue
            for e in self.files[name]["entities"]:
                cells.add((math.floor(e["x"] / CELL), math.floor(e["y"] / CELL)))
                if "pole" not in e["item"]:
                    self.wired.add((math.floor(e["x"] / CELL), math.floor(e["y"] / CELL)))
        return cells


# --- the outline ---------------------------------------------------------------------------

def outline(site):
    """{"rings": [{cells, edge: [points], centre}], "links": [points]}: the regions to hold,
    largest first, and the centres of the thin parts outside them."""
    cells = site.factory_cells()
    # The few far-off things of ours (an assault's turret creep) are no factory.
    groups = components(dilate(cells, CLOSE))
    cells = {c for c in cells if any(c in g for g in groups if len(g) >= (2 * CLOSE + 1) ** 2 + 8)} or cells
    closed = erode(dilate(cells, CLOSE), CLOSE)
    bulk = dilate(erode(closed, OPEN), OPEN) & closed
    bulk = set().union(*[g for g in components(bulk) if len(g) >= OUTPOST_MIN] or [bulk])
    rings = []
    for group in components(fill(dilate(bulk, MARGIN))):
        group = fill(group)
        edge = sorted(c for c in group if any(n not in group for n in
                                              ((c[0] + 1, c[1]), (c[0] - 1, c[1]), (c[0], c[1] + 1), (c[0], c[1] - 1))))
        cx = sum(c[0] for c in group) / len(group) * CELL + CELL / 2
        cy = sum(c[1] for c in group) / len(group) * CELL + CELL / 2
        rings.append({"cells": group, "edge": edge, "centre": (cx, cy)})
    held = set().union(*[r["cells"] for r in rings]) if rings else set()
    links = sorted(c for c in cells if c not in held and c in site.wired)
    return {"rings": rings, "links": links, "bulk": bulk, "cells": cells}


def normal(ring, cell):
    """Unit vector pointing out of the ring at an edge cell."""
    dx = dy = 0
    for i in (-1, 0, 1):
        for j in (-1, 0, 1):
            if (cell[0] + i, cell[1] + j) not in ring["cells"]:
                dx, dy = dx + i, dy + j
    k = math.hypot(dx, dy)
    if not k:
        px, py = centre(cell)
        dx, dy = px - ring["centre"][0], py - ring["centre"][1]
        k = math.hypot(dx, dy) or 1
    return dx / k, dy / k


def shielded(site, ring, cell):
    """An outline point that a lake covers: it stands in water, or the ground outside it is
    water along three rays for most of the first 34 tiles."""
    water = site.world.water
    px, py = centre(cell)
    if sum((math.floor(px) + i, math.floor(py) + j) in water for i in range(-2, 2) for j in range(-2, 2)) >= 12:
        return True
    nx, ny = normal(ring, cell)
    for turn in (-25, 0, 25):
        a = math.radians(turn)
        rx, ry = nx * math.cos(a) - ny * math.sin(a), nx * math.sin(a) + ny * math.cos(a)
        wet = sum((math.floor(px + rx * d), math.floor(py + ry * d)) in water for d in range(2, 34, 2))
        if wet < 10:  # of 16
            return False
    return True


def bearing(a, b):
    return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))


def turn(a, b):
    return abs((a - b + 180) % 360 - 180)


def sector_of(ring_centre, point):
    return SECTORS[round(bearing(ring_centre, point) / 45) % 8]


def demands(site, out):
    """The points to cover: [{x, y, need, ring, sector, hot}]. Ring 0 is the base."""
    pts = []
    for k, ring in enumerate(out["rings"]):
        for cell in ring["edge"]:
            if shielded(site, ring, cell):
                continue
            p = centre(cell)
            hot = [n for n in site.hot if turn(bearing(ring["centre"], p), bearing(ring["centre"], (n["x"], n["y"]))) <= HOT_ANGLE]
            close = any(math.dist(p, (n["x"], n["y"])) <= NEAR_NEST for n in site.hot)
            pts.append({"x": p[0], "y": p[1], "need": NEED_NEAR if close else NEED_HOT if hot else NEED, "ring": k,
                        "sector": sector_name(k, ring, p), "hot": bool(hot)})
    return pts


def sector_name(k, ring, p):
    if k == 0:
        return sector_of(ring["centre"], p)
    cx, cy = ring["centre"]
    tag = lambda v: ("m" if v < 0 else "p") + str(abs(round(v / 16)))
    return f"out-{tag(cx)}-{tag(cy)}"


# --- posts ---------------------------------------------------------------------------------

def ring_files(site):
    return {n: p for n, p in site.files.items() if n.startswith(PREFIX)}


class Ground:
    """Where a post fits: a free 2x2 with a tile of free ground around it, off every other
    plan's reserved ground, off the ore where possible, and where a hauler can walk up to it."""

    def __init__(self, site):
        from .layout import Plan
        others = {n for n in site.files if not n.startswith(PREFIX)}
        self.site = site
        self.plan = Plan(PREFIX + "check", world=site.world, reserve=others)
        self.taken = set()

    def fits(self, tx, ty, ore_ok=False):
        # No post where a nest's guards reach the builder (agent/safepath.py): that ground is
        # bin/assault's. Builders died there by the dozen on 2026-12-20.
        if safepath.near((tx + 1, ty + 1), self.site.safe):
            return False
        cells = [(tx + i, ty + j) for i in range(-1, 3) for j in range(-1, 3)]
        if any(c in self.taken or not self.plan._can(*c) for c in cells):
            return False
        if not ore_ok and any((tx + i, ty + j) in self.site.world.ore for i in range(2) for j in range(2)):
            return False
        walk = self.site.walk()
        cx, cy = tx + 1, ty + 1
        return any(walk.ok(cx + dx, cy + dy) for dx, dy in ((0, 2), (0, -2), (2, 0), (-2, 0)))

    def take(self, tx, ty):
        self.taken.update((tx + i, ty + j) for i in range(-1, 3) for j in range(-1, 3))

    def near(self, x, y, reach=3, limit=4):
        """Up to `limit` fitting top-left tiles around x,y, nearest first."""
        x0, y0 = round(x) - 1, round(y) - 1
        spots = sorted(((dx, dy) for dx in range(-reach, reach + 1) for dy in range(-reach, reach + 1)),
                       key=lambda d: math.hypot(*d))
        out = [(x0 + dx, y0 + dy) for dx, dy in spots if self.fits(x0 + dx, y0 + dy)]
        if not out:
            out = [(x0 + dx, y0 + dy) for dx, dy in spots if self.fits(x0 + dx, y0 + dy, ore_ok=True)]
        return out[:limit]


def cover(pts, turrets, r=RANGE):
    """How many of the turrets (centres) reach each point."""
    return [sum(1 for t in turrets if math.dist(t, (p["x"], p["y"])) <= r) for p in pts]


def choose(pts, have, candidates, r=DESIGN):
    """Greedy multi-cover: centres from `candidates` until every point has its `need` within
    r, counting the turrets in `have`. Returns (chosen, points still short)."""
    unmet = [max(0, p["need"] - c) for p, c in zip(pts, cover(pts, have, r))]
    reach = {c: [i for i, p in enumerate(pts) if math.dist(c, (p["x"], p["y"])) <= r] for c in candidates}
    chosen = []
    while any(unmet):
        best, gain = None, (0, 0)
        for c, idx in reach.items():
            g = (sum(1 for i in idx if unmet[i]), sum(unmet[i] for i in idx))
            if g > gain:
                best, gain = c, g
        if best is None:
            break
        chosen.append(best)
        for i in reach.pop(best):
            unmet[i] = max(0, unmet[i] - 1)
        for c in [c for c in reach if abs(c[0] - best[0]) < 4 and abs(c[1] - best[1]) < 4]:
            del reach[c]  # a tile of walkway between two posts
    return chosen, [p for p, u in zip(pts, unmet) if u]


def design(site=None):
    """The ring for the factory as it is and is queued. Returns a dict: outline, points,
    posts ({centre: sector}), kept (old posts that stay), dropped (old unbuilt posts no longer
    on the outline), turrets counted, coverage numbers."""
    site = site or Site()
    out = outline(site)
    pts = demands(site, out)
    ground = Ground(site)
    # Turrets far from every ring (an assault's creep) are not the perimeter's business.
    edges = [centre(c) for r in out["rings"] for c in r["edge"]]
    standing = {t for t in site.standing if any(abs(t[0] - e[0]) < 60 and abs(t[1] - e[1]) < 60 for e in edges)}
    old = {}  # centre -> ring file
    for name, plan in ring_files(site).items():
        for e in plan["entities"]:
            if e["item"] == "gun-turret":
                old[(e["x"], e["y"])] = name
    # Turrets that count: standing ones, and those of queued plans that are not ring files.
    # Defence v2 (bin/defense site) holds an outpost with belt-fed clusters: its turrets count
    # whether or not the scheduler has queued the plan yet, so no ring post doubles them.
    queued = [c for c, plan in site.owner.items()
              if (plan in site.queue or plan.startswith(SITE)) and not plan.startswith(PREFIX)]
    have = sorted(standing | set(queued))
    # A link inside a nest's circle is not held: the builder would not come back (the thin
    # thing there is lost to the nest until bin/assault clears it).
    link_pts = [{"x": centre(c)[0], "y": centre(c)[1], "need": 1, "ring": -1, "sector": "link", "hot": False}
                for c in out["links"] if not safepath.near(centre(c), site.safe)]
    # Old posts stay when they stand, or still lie on the outline (or by a link) and still fit.
    kept, dropped = [], []
    for c in sorted(old):
        d = min((math.dist(c, (p["x"], p["y"])) for p in pts + link_pts), default=1e9)
        tx, ty = round(c[0] - 1), round(c[1] - 1)
        if c in standing:
            kept.append(c)
            ground.take(tx, ty)
        elif d <= BAND and ground.fits(tx, ty, ore_ok=True):
            kept.append(c)
            ground.take(tx, ty)
        else:
            dropped.append(c)
    for c in have:
        ground.take(round(c[0] - 1), round(c[1] - 1))
    candidates = {}
    for p in pts:
        for tx, ty in ground.near(p["x"], p["y"]):
            candidates.setdefault((tx + 1.0, ty + 1.0), p)
    chosen, short = choose(pts, have + [c for c in kept if c not in standing], candidates)
    for c in chosen:
        ground.take(round(c[0] - 1), round(c[1] - 1))
    # Links: one turret in reach of every thin part outside the rings.
    link_cand = {}
    for p in link_pts:
        for tx, ty in ground.near(p["x"], p["y"], reach=5, limit=2):
            link_cand.setdefault((tx + 1.0, ty + 1.0), p)
    link_posts, link_short = choose(link_pts, have + kept + chosen, link_cand)

    def sector(c):
        if c in old and c in kept:
            return old[c][len(PREFIX):]
        if c in link_posts:
            return "link"
        p = min(pts, key=lambda p: math.dist(c, (p["x"], p["y"])))
        return p["sector"]

    posts = {c: sector(c) for c in kept + chosen + link_posts}
    after = have + [c for c in posts if c not in standing]
    return {"site": site, "outline": out, "points": pts, "links": link_pts, "posts": posts, "kept": kept,
            "dropped": dropped, "new": chosen + link_posts, "have": have, "standing": sorted(standing),
            "short": short + link_short, "after": after}


def coverage(pts, turrets):
    """(share of points with >= 1 turret, share with their full need, mean turrets per point)."""
    if not pts:
        return 1.0, 1.0, 0.0
    c = cover(pts, turrets)
    return (sum(1 for n in c if n) / len(pts), sum(1 for p, n in zip(pts, c) if n >= p["need"]) / len(pts),
            sum(c) / len(pts))


def priorities(d):
    """Sectors in the order to build them: those facing hot nests first (nearest nest first),
    then the others by their distance to any nest. [(sector, [nest centres faced], hot)]"""
    site, pts = d["site"], d["points"]
    out = []
    for s in sorted(set(d["posts"].values())):
        mine = [p for p in pts if p["sector"] == s] or [{"x": c[0], "y": c[1], "hot": False} for c, v in d["posts"].items() if v == s]
        cx, cy = sum(p["x"] for p in mine) / len(mine), sum(p["y"] for p in mine) / len(mine)
        hot = any(p.get("hot") for p in mine)
        pool = site.hot if hot else site.nests
        near = sorted(pool, key=lambda n: math.dist((n["x"], n["y"]), (cx, cy)))[:2]
        dist = math.dist((near[0]["x"], near[0]["y"]), (cx, cy)) if near else 1e9
        faced = [[round(n["x"], 1), round(n["y"], 1)] for n in near if math.dist((n["x"], n["y"]), (cx, cy)) < 400]
        # The base before outposts, outposts that stand before those only planned, links last.
        late = 2 if s == "link" else 0 if not s.startswith("out-") else 1 if built_share(d, s) >= 0.3 else 3
        out.append((not hot, late, dist, s, faced, hot))
    return [(s, faced, hot) for _, _, _, s, faced, hot in sorted(out)]


def built_share(d, sector):
    """How much of an outpost's ground holds buildings that stand (0..1); 1 for the base."""
    site, rings = d["site"], d["outline"]["rings"]
    for k, ring in enumerate(rings):
        if k and sector_name(k, ring, ring["centre"]) == sector:
            mine = [c for c in d["outline"]["cells"] if c in ring["cells"]]
            stand = getattr(site, "standing_cells", None)
            if stand is None:
                stand = site.standing_cells = {(math.floor(x / CELL), math.floor(y / CELL)) for _, kind, x, y, *_ in site.rows
                                               if kind not in NOT_FACTORY}
            return sum(1 for c in mine if c in stand) / max(1, len(mine))
    return 1.0


def numbers(d):
    posts = d["posts"]
    todo = [c for c in posts if c not in d["standing"]]
    before = coverage(d["points"], d["standing"])
    queued = coverage(d["points"], d["have"])
    after = coverage(d["points"], d["after"])
    return {"posts": len(posts), "to_build": len(todo), "standing_posts": len(posts) - len(todo),
            "iron": len(todo) * (IRON["gun-turret"] + FILL * IRON["firearm-magazine"]),
            "copper": len(todo) * COPPER["gun-turret"], "magazines": len(todo) * FILL,
            "outline_points": len(d["points"]), "outline_tiles": len(d["points"]) * CELL,
            "before": before, "queued": queued, "after": after, "short": len(d["short"])}


def hauling(d):
    """The quartermaster's loop once the ring stands: (seconds, haulers) for every turret that
    would be hauled (all ring posts and the loose turrets of today; line-fed ones are few)."""
    from . import quartermaster as qm
    turrets = [{"x": c[0], "y": c[1], "left": 1e9} for c in d["after"]]
    depot = (-0.5, -16.5)
    base = qm.stops(turrets)
    route = [base[i] for i in qm.tour(depot, [c for c, _ in base])]
    secs = qm.loop_seconds(depot, route)
    return secs, max(1, math.ceil(secs / qm.LOOP_MAX)), len(base)


# --- writing the ring ----------------------------------------------------------------------

def sector_plans(d):
    """{file name: (description, meta, [entities])} for every sector that has posts."""
    order = priorities(d)
    out = {}
    for rank, (s, faced, hot) in enumerate(order):
        posts = sorted((c for c, v in d["posts"].items() if v == s), key=lambda c: (c not in d["standing"], c))
        from .defense import turret_ammo   # piercing once the factory makes more than the turrets use
        ents = [{"item": "gun-turret", "x": c[0], "y": c[1], "put": {turret_ammo(): FILL}} for c in posts]
        what = ("links (pipelines, pole lines, outpost belts): one turret in reach of each stretch" if s == "link"
                else f"outpost ring {s}" if s.startswith("out-") else f"base outline, sector {s.upper()}")
        desc = (f"Perimeter ring, {what}: {len(posts)} gun turrets placed with {FILL} magazines each, fed by the "
                f"ammo hauler (bin/quartermaster). " + ("Faces nests the pollution cloud reaches. " if hot else "")
                + "Generated by bin/perimeter; regenerate, do not edit.")
        meta = {"defense": {"order": 10 + rank, "kind": "ring", "facing": faced if hot else [], "after": []},
                "ring": {"sector": s, "rank": rank, "hot": hot}}
        out[PREFIX + s] = (desc, meta, ents)
    return out


def plan_text(name, desc, meta, ents):
    extra = "".join(' %s: %s,\n' % (json.dumps(k), json.dumps(v, ensure_ascii=False)) for k, v in meta.items())
    lines = ",\n".join("  " + json.dumps(e, ensure_ascii=False) for e in ents)
    return '{\n "name": %s,\n "description": %s,\n%s "entities": [\n%s\n ]\n}\n' % (
        json.dumps(name), json.dumps(desc, ensure_ascii=False), extra, lines)


def write_ring(d):
    """Write the sector files (never an empty one: a plan without entities breaks readers),
    remove ring files that have no posts left, save the state. Returns (written, removed)."""
    plans = sector_plans(d)
    written, removed = [], []
    for name, (desc, meta, ents) in plans.items():
        text = plan_text(name, desc, meta, ents)
        path = PLANS / f"{name}.json"
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            write_atomic(path, text)
            written.append(name)
    for name in ring_files(d["site"]):
        if name not in plans:
            (PLANS / f"{name}.json").unlink(missing_ok=True)
            removed.append(name)
    save_state(d)
    return written, removed


def save_state(d):
    n = numbers(d)
    state = {"time": int(time.time()), "numbers": n,
             "rings": [{"centre": r["centre"], "edge": [centre(c) for c in r["edge"]]} for r in d["outline"]["rings"]],
             "posts": [{"x": c[0], "y": c[1], "sector": s, "stands": c in d["standing"]} for c, s in sorted(d["posts"].items())],
             "order": [s for s, _, _ in priorities(d)]}
    write_atomic(STATE, json.dumps(state))
    return state


# --- turrets that the factory has outgrown -------------------------------------------------

def depth(d, c):
    """How far inside the outline a point is: 0 outside the rings, else the distance to the
    nearest outline point (of all, shielded ones included)."""
    cell = (math.floor(c[0] / CELL), math.floor(c[1] / CELL))
    for ring in d["outline"]["rings"]:
        if cell in ring["cells"]:
            return min(math.dist(c, centre(e)) for e in ring["edge"])
    return 0.0


def feeders(site, c):
    """Planned inserters that drop into the turret at c: [(plan, entity)]. They go with it,
    or they would lay magazines on the ground where it stood."""
    step = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
    out = []
    for name, plan in site.files.items():
        for e in plan["entities"]:
            if "inserter" in e["item"] and e.get("drop") in step and abs(e["x"] - c[0]) <= 2 and abs(e["y"] - c[1]) <= 2:
                dx, dy = step[e["drop"]]
                if abs(e["x"] + dx - c[0]) <= 0.6 and abs(e["y"] + dy - c[1]) <= 0.6:
                    out.append((name, e))
    # Standing inserters on no plan (old belt-fed groups) go too: an inserter drops on the side
    # opposite its direction (world.db: 0 north, 4 east, 8 south, 12 west).
    drop = {0: (0, 1), 4: (-1, 0), 8: (0, -1), 12: (1, 0)}
    have = {(e["x"], e["y"]) for _, e in out}
    for name, x, y, d in site.world.db.execute(
            "select name, x, y, dir from entity where force = 'player' and type = 'inserter' "
            "and x between ? and ? and y between ? and ?", (c[0] - 2.5, c[0] + 2.5, c[1] - 2.5, c[1] + 2.5)):
        if (x, y) in have or d not in drop:
            continue
        dx, dy = drop[d]
        if abs(x + dx - c[0]) <= 1.0 and abs(y + dy - c[1]) <= 1.0:
            out.append((None, {"item": name, "x": x, "y": y}))
    return out


def pickups(d):
    """Standing turrets the factory has outgrown: [{x, y, plan, depth, others, ready, why}].
    A candidate lies more than INSIDE tiles inside the outline (so it reaches no outline
    point). It is ready to go when the outline around it stands (every point within NEAR_RING
    of its nearest outline point has its turrets standing, not counting this one) and either
    two other standing turrets are within range of it or it is more than DEEP inside."""
    site, pts = d["site"], d["points"]
    out = []
    for c in d["standing"]:
        dep = depth(d, c)
        if dep <= INSIDE:
            continue
        others = [t for t in d["standing"] if t != c and math.dist(t, c) <= RANGE]
        nearest = min(pts, key=lambda p: math.dist(c, (p["x"], p["y"])), default=None)
        stretch = [p for p in pts if nearest and math.dist((p["x"], p["y"]), (nearest["x"], nearest["y"])) <= NEAR_RING]
        rest = [t for t in d["standing"] if t != c]
        holes = sum(1 for p, n in zip(stretch, cover(stretch, rest)) if n < NEED)
        ready = bool(stretch) and not holes and (len(others) >= 2 or dep > DEEP)
        why = (f"{holes} of {len(stretch)} outline points near it lack {NEED} standing turrets" if holes or not stretch
               else "ready" if ready else f"only {len(others)} other turrets in range and {dep:.0f} < {DEEP} inside")
        out.append({"x": c[0], "y": c[1], "plan": site.owner.get(c), "depth": dep, "others": len(others),
                    "ready": ready, "why": why, "feeders": feeders(site, c)})
    return sorted(out, key=lambda t: (-t["ready"], -t["depth"]))


def planned_inside(d):
    """Unbuilt turrets of other plans that would be built inside the outline: [(plan, n, of)]."""
    site = d["site"]
    count = {}
    for c, plan in site.owner.items():
        if plan.startswith(PREFIX) or c in d["standing"]:
            continue
        total, inside = count.get(plan, (0, 0))
        count[plan] = (total + 1, inside + (depth(d, c) > INSIDE))
    return [(plan, inside, total) for plan, (total, inside) in sorted(count.items()) if inside]


def release(picks, dry=False):
    """Take the turrets (and their feeding inserters) out of the plan files that own them.
    A plan left without entities is deleted and dropped from the build queue. Returns
    ([(name, x, y)] to unbuild, [notes])."""
    from . import tidy
    files = tidy.plan_files()
    gone, notes, changed = [], [], {}
    for t in picks:
        gone.append(("gun-turret", t["x"], t["y"]))
        doomed = {("gun-turret", t["x"], t["y"])} | {(e["item"], e["x"], e["y"]) for _, e in t["feeders"]}
        gone += [(e["item"], e["x"], e["y"]) for _, e in t["feeders"]]
        for name, plan in files.items():
            keep = [e for e in plan["entities"] if (e["item"], e["x"], e["y"]) not in doomed]
            if len(keep) != len(plan["entities"]):
                plan["entities"] = keep
                changed[name] = plan
    for name, plan in changed.items():
        path = PLANS / f"{name}.json"
        if plan["entities"]:
            notes.append(f"{name}: {len(plan['entities'])} entities left")
            if not dry:
                meta = {k: v for k, v in plan.items() if k not in ("name", "description", "entities")}
                write_atomic(path, plan_text(plan.get("name", name), plan.get("description", ""), meta, plan["entities"]))
        else:
            notes.append(f"{name}: empty, deleted")
            if not dry:
                path.unlink(missing_ok=True)
    return gone, notes


def pickup(d=None, dry=True):
    """Pick up every ready turret: out of the plan files first (the foreman would rebuild
    it), then one helper unbuilds them; ammunition comes back in its hands."""
    from . import build
    d = d or design()
    ready = [t for t in pickups(d) if t["ready"]]
    if not ready:
        print("no turret is ready to be picked up")
        return []
    for t in ready:
        print(f"pick up ({t['x']:g},{t['y']:g}) [{t['plan'] or 'no plan'}] {t['depth']:.0f} tiles inside, "
              f"{t['others']} other turrets in range" + (f", with {len(t['feeders'])} feeding inserters" if t["feeders"] else ""))
    gone, notes = release(ready, dry=dry)
    for n in notes:
        print("  " + n)
    if dry:
        print("dry run: nothing changed")
        return []
    names = []
    xs, ys = [g[1] for g in gone], [g[2] for g in gone]
    # One scrap per 400-tile box (a scrap is refused above 512 a side).
    todo = list(gone)
    while todo:
        x0, y0 = todo[0][1], todo[0][2]
        part = [g for g in todo if abs(g[1] - x0) < 200 and abs(g[2] - y0) < 200]
        todo = [g for g in todo if g not in part]
        names += build.scrap(min(g[1] for g in part) - 1, min(g[2] for g in part) - 1, max(g[1] for g in part) + 1,
                             max(g[2] for g in part) + 1, workers=1, turrets=True, only=part)
    return names


# --- emergencies ---------------------------------------------------------------------------

def claim_posts(x, y, count=2, reach=EMERGENCY):
    """For the director's guard: the `count` unbuilt ring posts nearest to x,y (within
    `reach`), taken out of their ring files so that the emergency plan owns them. Returns
    top-left tiles [(tx, ty)], or [] when no post is near (the guard then builds on the spot)."""
    try:
        from . import tidy
        files = {n: p for n, p in tidy.plan_files().items() if n.startswith(PREFIX)}
    except SystemExit:
        return []
    if not files:
        return []
    from .world import connect
    db = connect()
    standing = {(tx, ty) for tx, ty in db.execute("select x, y from entity where type = 'ammo-turret' and force = 'player'")}
    db.close()
    posts = [(math.dist((e["x"], e["y"]), (x, y)), name, e) for name, plan in files.items() for e in plan["entities"]
             if e["item"] == "gun-turret" and (e["x"], e["y"]) not in standing]
    posts = sorted((p for p in posts if p[0] <= reach), key=lambda p: p[0])[:count]
    out = []
    for _, name, e in posts:
        plan = files[name]
        if len(plan["entities"]) <= 1:
            continue  # the last post of a sector stays with its file (no empty plan files)
        plan["entities"] = [o for o in plan["entities"] if o is not e]
        meta = {k: v for k, v in plan.items() if k not in ("name", "description", "entities")}
        write_atomic(PLANS / f"{name}.json", plan_text(plan.get("name", name), plan.get("description", ""), meta, plan["entities"]))
        out.append((round(e["x"] - 1), round(e["y"] - 1)))
    return out


# --- defence v2 follows the factory -------------------------------------------------------

def site_plan_names(d):
    """{ring index: defence v2 plan name} for every outpost ring that has one on disk."""
    from . import defense
    out = {}
    files = set(d["site"].files)
    for k in range(1, len(d["outline"]["rings"])):
        name = defense.site_name(defense.ring_sites(d, k), d, k)
        if name in files:
            out[k] = name
    return out


def cover_sites(d, notes, state=None):
    """The standing rule: every outpost ring whose site stands (SITE_MIN_SHARE) or is queued
    gets its defence v2 plan (agent/defense.py site_plan) the moment it appears. Existing
    plans are left alone (turrets do not wander); `bin/defense site PLAN --save` redoes one.
    Returns the names written."""
    from . import defense
    have = site_plan_names(d)
    made, chests = [], None
    for k in range(1, len(d["outline"]["rings"])):
        if k in have:
            continue
        sites = defense.ring_sites(d, k)
        failed = (state if state is not None else {}).setdefault("site_failed", {})
        if sites and time.time() < failed.get(sites[0], 0):
            continue   # tried within the hour and could not be laid out
        if not sites:
            continue
        sector = sector_name(k, d["outline"]["rings"][k], d["outline"]["rings"][k]["centre"])
        if not (set(sites) & set(d["site"].queue)) and built_share(d, sector) < SITE_MIN_SHARE:
            continue
        chests = chests if chests is not None else defense.iron_chests()
        name = defense.site_name(sites, d, k)
        try:
            p, meta, more = defense.site_plan(name, d, k, sites, chests)
        except (Exception, SystemExit) as error:   # never stops the tick
            notes.append(f"{name}: could not be laid out ({error!r})"[:300])
            continue
        if p.problems or not p.entities:
            failed[sites[0]] = time.time() + 3600
            notes.append(f"{name}: not laid out ({'; '.join(p.problems)[:200]}); the ring posts hold {', '.join(sites)}")
            continue
        defense.save(p, meta)
        made.append(name)
        notes.append(f"{name}: defence v2 for {', '.join(sites)} written "
                     f"({sum(1 for e in p.entities if e['item'] == 'gun-turret')} turrets on a {p.line_length}-tile ammo belt)")
    return made


def unbuilt_sites(d):
    """Defence v2 plans with turrets still to build, the most threatened outpost first."""
    standing = set(d["standing"])
    out = []
    for k, name in site_plan_names(d).items():
        ents = d["site"].files[name]["entities"]
        todo = sum(1 for e in ents if e["item"] == "gun-turret" and (e["x"], e["y"]) not in standing)
        if todo:
            meta = d["site"].files[name].get("defense") or {}
            near = min((math.dist(tuple(f), d["outline"]["rings"][k]["centre"]) for f in meta.get("facing") or []), default=1e9)
            out.append((near, name))
    return [n for _, n in sorted(out)]


# --- the director's tick -------------------------------------------------------------------

def tick(state=None, act=False):
    """Every few minutes, no RCON: recompute the outline from world.db. When the factory grew
    past the ring (outline points short of turrets, or unbuilt posts now inside), rewrite the
    ring files. Returns {"notes": [...], "queue": [ring plans with posts to build, most
    threatened first], "hot": [those of them that face a hot nest], "pickup": [turrets ready
    to be picked up], "names": [helpers sent]}. With `act`, ready turrets are picked up."""
    state = state if state is not None else {}
    d = design()
    made = cover_sites(d, notes := [], state)
    if made:
        d = design()   # the ring posts give way to the new clusters (their ground is reserved now)
    n = numbers(d)
    names = []
    unbuilt_old = sum(1 for c in d["kept"] if c not in d["standing"])
    has_ring = bool(ring_files(d["site"]))
    if has_ring and (d["new"] or d["dropped"]):
        written, removed = write_ring(d)
        if written or removed:
            notes.append(f"outline moved: {len(d['new'])} new posts, {len(d['dropped'])} unbuilt posts dropped "
                         f"({', '.join(written + removed)})")
    else:
        save_state(d)
    line = (f"{n['posts']} posts ({n['standing_posts']} stand), outline {n['outline_tiles']} tiles, "
            f"covered x{NEED}+ {n['before'][1] * 100:.0f}% now, {n['after'][1] * 100:.0f}% with the ring")
    if line != state.get("perimeter_line"):
        state["perimeter_line"] = line
        notes.append(line)
    picks = pickups(d)
    ready = [t for t in picks if t["ready"]]
    if ready and act:
        from . import build
        if build.helpers_free() > 0:
            names = pickup(d, dry=False)
            notes.append("picked up " + ", ".join(f"({t['x']:g},{t['y']:g})" for t in ready))
    order = [s for s, _, _ in priorities(d)]
    hot = {s for s, _, h in priorities(d) if h}
    todo = [PREFIX + s for s in order if any(v == s and c not in d["standing"] for c, v in d["posts"].items())
            and built_share(d, s) >= 0.3]
    sites = unbuilt_sites(d)
    return {"notes": notes, "queue": sites + (todo if has_ring else []),
            "hot": sites + [p for p in todo if p[len(PREFIX):] in hot], "sites": sites,
            "pickup": [(t["x"], t["y"]) for t in ready], "names": names, "unbuilt": unbuilt_old}


# --- output --------------------------------------------------------------------------------

def draw(d):
    site, out = d["site"], d["outline"]
    cells = set().union(*[r["cells"] for r in out["rings"]])
    edge = {c for r in out["rings"] for c in r["edge"]}
    needed = {(math.floor(p["x"] / CELL), math.floor(p["y"] / CELL)): p for p in d["points"]}
    xs, ys = [c[0] for c in cells | set(out["links"])], [c[1] for c in cells | set(out["links"])]
    marks = {}
    for c in out["cells"]:
        marks[c] = "#"
    for c in edge:
        marks[c] = ("!" if needed[c]["hot"] else "o") if c in needed else "~"
    for c in d["standing"]:
        marks[(math.floor(c[0] / CELL), math.floor(c[1] / CELL))] = "G"
    for c in d["posts"]:
        if c not in d["standing"]:
            marks[(math.floor(c[0] / CELL), math.floor(c[1] / CELL))] = "P"
    for t in pickups(d):
        marks[(math.floor(t["x"] / CELL), math.floor(t["y"] / CELL))] = "x"
    rows = [f"      x={min(xs) * CELL - 8}..{max(xs) * CELL + 12} (one character = {CELL} tiles)"]
    for y in range(min(ys) - 2, max(ys) + 3):
        rows.append(f"{y * CELL:5} " + "".join(marks.get((x, y), "." if (x, y) in cells else " ")
                                               for x in range(min(xs) - 2, max(xs) + 3)))
    rows.append("# buildings and queued plans   . inside the outline   o outline (needs 2)   ! outline toward a hot nest (needs 3)")
    rows.append("~ outline behind water   G turret standing   P post to build   x turret the factory has outgrown")
    return "\n".join(rows)


def report(d, verbose=True):
    site, n = d["site"], numbers(d)
    rings = d["outline"]["rings"]
    print(f"outline: {len(rings)} ring(s), {n['outline_tiles']} tiles to hold ({n['outline_points']} points, "
          f"{sum(len(r['edge']) for r in rings) - n['outline_points']} more behind water), {len(d['outline']['links'])} link cells")
    for k, r in enumerate(rings):
        xs, ys = [c[0] for c in r["cells"]], [c[1] for c in r["cells"]]
        print(f"  ring {k}: x {min(xs) * CELL}..{max(xs) * CELL + CELL}, y {min(ys) * CELL}..{max(ys) * CELL + CELL}, "
              f"centre ({r['centre'][0]:.0f},{r['centre'][1]:.0f})" + (" (the base)" if k == 0 else " (outpost)"))
    print("hot nests (cloud within %d chunk, or within %d tiles): " % (HOT_CLOUD, HOT_NEAR)
          + (", ".join(f"({h['x']:.0f},{h['y']:.0f})" for h in site.hot) or "none"))
    fmt = lambda c: f"{c[0] * 100:.0f}% reached, {c[1] * 100:.0f}% at full need, {c[2]:.1f} turrets per point"
    print(f"coverage of the outline (range {RANGE}):")
    print(f"  today ({len(d['standing'])} turrets standing):           {fmt(n['before'])}")
    print(f"  + queued defence plans ({len(d['have']) - len(d['standing'])} more turrets): {fmt(n['queued'])}")
    print(f"  + the ring ({n['to_build']} posts to build):            {fmt(n['after'])}")
    if d["short"]:
        print(f"  {len(d['short'])} points stay short (no free ground in reach): "
              + ", ".join(f"({p['x']:.0f},{p['y']:.0f})" for p in d["short"][:12]))
    print(f"ring: {n['posts']} posts, {n['standing_posts']} stand, {n['to_build']} to build = {n['iron']} iron, "
          f"{n['copper']} copper, {n['magazines']} magazines ({FILL} each)")
    secs, haulers, stops = hauling(d)
    print(f"hauling once all stands: {len(d['after'])} turrets in {stops} stops, one loop {secs:.0f} s -> {haulers} hauler(s)")
    plans = sector_plans(d)
    for rank, (s, faced, hot) in enumerate(priorities(d)):
        ents = plans[PREFIX + s][2]
        todo = sum(1 for e in ents if (e["x"], e["y"]) not in d["standing"])
        share = built_share(d, s)
        print(f"  {rank + 1:2}. {PREFIX + s:26} {len(ents):2} posts, {todo:2} to build, {todo * 120:5} iron"
              + ("  HOT, faces " + ", ".join(f"({f[0]:.0f},{f[1]:.0f})" for f in faced) if hot else "")
              + (f"  (outpost, {share * 100:.0f}% of its site stands)" if s.startswith("out-") else ""))
    picks = pickups(d)
    print(f"turrets the factory has outgrown (more than {INSIDE} inside the outline): {len(picks)}")
    for t in picks:
        print(f"  ({t['x']:g},{t['y']:g}) [{t['plan'] or 'no plan'}] {t['depth']:.0f} inside, {t['others']} others in range: "
              + ("READY" if t["ready"] else "not yet: " + t["why"]))
    for plan, inside, total in planned_inside(d):
        print(f"  note: {plan} would still build {inside} of its {total} unbuilt turrets inside the outline")
    return n


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    cmd = args[0] if args else "status"
    if cmd == "tick":
        print(json.dumps(tick({}, act="--act" in flags), ensure_ascii=False, indent=1))
        return
    d = design()
    if cmd == "status":
        report(d)
    elif cmd == "map":
        print(draw(d))
    elif cmd in ("ring", "update"):
        report(d)
        if d["dropped"]:
            print(f"{len(d['dropped'])} unbuilt posts are no longer on the outline and leave the ring: "
                  + ", ".join(f"({c[0]:g},{c[1]:g})" for c in d["dropped"]))
        if cmd == "update" and "--apply" not in flags:
            print(f"{len(d['new'])} new posts; nothing written (--apply writes the ring files)")
            return
        written, removed = write_ring(d)
        print("written: " + (", ".join(written) or "nothing changed") + ("; removed: " + ", ".join(removed) if removed else ""))
        print("queue lines (config/build-queue.json, most threatened first):")
        for s, _, hot in priorities(d):
            share = built_share(d, s)
            print(f'  "{PREFIX + s}",' + ("   # hot" if hot else "")
                  + (f"   # outpost, {share * 100:.0f}% of its site stands: queue it behind the site's own plans"
                     if s.startswith("out-") else ""))
    elif cmd == "pickup":
        print(pickup(d, dry="--dry" in flags))
    else:
        sys.exit(__doc__)
