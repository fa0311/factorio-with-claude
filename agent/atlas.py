"""Resource atlas: every charted patch, oil field, lake and free building site, what is still
uncharted, how to chart more (radars, scout walks), and what a megabase would need.

  bin/atlas build [--offline]   cluster runtime/world.db into the table `patch` (kinds ore, oil,
                                water, site); also refreshes the charted chunk list (one cheap
                                RCON call; --offline keeps the stored list)
  bin/atlas patches [ORE]       ore patches ranked by amount (from the table; run build first)
  bin/atlas oil                 oil fields and their yield
  bin/atlas water               lakes: size, shore point for offshore pumps
  bin/atlas sites               large free flat areas (whole chunks without ore, water, cliffs, buildings)
  bin/atlas map                 one character per chunk: charted / uncharted / radar backlog / patches
  bin/atlas radar [--write]     radar coverage, backlog, and the next ring (plans/radar-2-*.json)
  bin/atlas scout [N]           ordered scout walks -> runtime/scout-plan.txt (offline)
  bin/atlas scout-check [N]     dry run of the first N walks as a chain (reads nests and chunk flags: cheap)
  bin/atlas need                megabase needs at 90 / 300 / 1000 of every pack per minute vs the atlas

Read-only towards the game. The map comes from runtime/world.db (`bin/world scan --all`).
"""
import json
import math
import sys
import time
from collections import Counter, defaultdict

from . import rcon, world
from .paths import RUNTIME, ROOT, write_atomic

BASE = (0.0, -60.0)
HOME = (-40.0, -150.0)                 # bin/scout's default home (the base's north-west)
CHUNK = 32
DRILL_TILES = 18                       # ore tiles per electric drill with its belts (east band A, docs/outposts.md)
DRILL_RATE = 30.0                      # ore/min of one electric mining drill (0.5/s, no productivity)
WELL_FULL = 300000                     # crude-oil amount that yields 100% = 10/s per pumpjack
RADAR_SECTOR = 14                      # chunks: radar.get_max_distance_of_sector_revealed() (2.1.25)
RADAR_NEARBY = 3                       # chunks: always-visible area
RADAR_SECONDS = 33.3                   # 10 MJ per sector at 300 kW
NEST_KNOWN = 700                       # bin/threat lists spawners within this box around spawn
SCOUT_SPEED = 8.0                      # tiles/s (agent/scout.py)
CLEARANCE = 72
HOP = 260                              # a tour goes on to a block at most this far away
COMPASS16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
GLYPH = {"iron-ore": "i", "copper-ore": "c", "coal": "k", "stone": "s", "crude-oil": "O", "uranium-ore": "u"}
SCOUT_PLAN = RUNTIME / "scout-plan.txt"

SCHEMA = """
create table if not exists patch(id int primary key, kind text, name text, tiles int, amount int,
  cx real, cy real, x1 int, y1 int, x2 int, y2 int, dist real, bearing text,
  nest_dist real, nest_x real, nest_y real, nest_spawners int,
  water int, cliffs int, trees int, drills int, per_min real, partial int, note text, updated int);
create table if not exists charted(cx int, cy int, at int, primary key (cx, cy));  -- at: first seen charted
"""


# --- small helpers -------------------------------------------------------------------------

def bearing(x, y, origin=BASE):
    """Compass point from origin (y grows south)."""
    a = math.degrees(math.atan2(x - origin[0], -(y - origin[1]))) % 360
    return COMPASS16[round(a / 22.5) % 16]


def chunk_of(x, y):
    return (math.floor(x / CHUNK), math.floor(y / CHUNK))


def box_dist(p, box):
    x1, y1, x2, y2 = box
    dx = max(x1 - p[0], 0, p[0] - x2)
    dy = max(y1 - p[1], 0, p[1] - y2)
    return math.hypot(dx, dy)


def connect():
    db = world.connect()
    db.executescript(SCHEMA)
    return db


# --- the charted map -------------------------------------------------------------------------

def fetch_charted(db):
    """The force's charted chunks (one RCON call: chunk flags only, no search, no charting)."""
    lines = rcon.lua(world.CHARTED, timeout=30).split("\n")
    chunks = [tuple(map(int, l.split())) for l in lines if l.strip()]
    now = int(time.time())
    with db:
        db.execute("create temp table now_charted(cx int, cy int)")
        db.executemany("insert into now_charted values (?, ?)", chunks)
        db.execute("delete from charted where (cx, cy) not in (select cx, cy from now_charted)")
        db.executemany("insert or ignore into charted values (?, ?, ?)", [(a, b, now) for a, b in chunks])
        db.execute("drop table now_charted")
        db.execute("insert or replace into meta values ('atlas_charted', ?)", (str(int(time.time())),))
    return set(chunks)


def charted(db):
    return {(a, b) for a, b in db.execute("select cx, cy from charted")}


def scanned(db):
    """Charted chunks world.db has seen: charted before the last `bin/world scan --all`."""
    full = int(world.meta(db, "full_scanned") or 0)
    return {(a, b) for a, b in db.execute("select cx, cy from charted where at <= ?", (full,))}


# --- nests -----------------------------------------------------------------------------------

def nests(db):
    """Enemy nests: bin/threat's last list (spawner counts, within 700 of spawn) merged with the
    spawners in world.db (charted ground). [{x, y, spawners, worms}]"""
    out = []
    try:
        for n in json.loads((RUNTIME / "threat-nests.json").read_text()):
            out.append({"x": n["x"], "y": n["y"], "spawners": n.get("spawners") or 1, "worms": n.get("worms") or 0})
    except (OSError, ValueError):
        pass
    groups = []
    for x, y in db.execute("select x, y from entity where force = 'enemy' and type = 'unit-spawner'"):
        g = next((g for g in groups if abs(g[0][0] - x) < 24 and abs(g[0][1] - y) < 24), None)
        if g:
            g.append((x, y))
        else:
            groups.append([(x, y)])
    for g in groups:
        cx, cy = sum(p[0] for p in g) / len(g), sum(p[1] for p in g) / len(g)
        if not any(math.dist((cx, cy), (n["x"], n["y"])) < 40 for n in out):
            out.append({"x": cx, "y": cy, "spawners": len(g), "worms": 0})
    return out


def nearest_nest(p, ns, box=None):
    best, bd = None, math.inf
    for n in ns:
        d = box_dist((n["x"], n["y"]), box) if box else math.dist(p, (n["x"], n["y"]))
        if d < bd:
            best, bd = n, d
    return best, bd


# --- clustering ------------------------------------------------------------------------------

def flood(tiles, reach):
    """Group a set of tiles: neighbours within `reach` (Chebyshev) join."""
    todo, out = set(tiles), []
    while todo:
        start = todo.pop()
        group, frontier = {start}, [start]
        while frontier:
            x, y = frontier.pop()
            for dx in range(-reach, reach + 1):
                for dy in range(-reach, reach + 1):
                    n = (x + dx, y + dy)
                    if n in todo:
                        todo.discard(n)
                        group.add(n)
                        frontier.append(n)
        out.append(group)
    return out


def largest_rect(free, xs, ys, side=3):
    """Largest axis-aligned rectangle of cells in `free`, at least `side` cells each way, over
    the grid xs x ys. Returns (area, x1, y1, x2, y2) in cell coordinates, inclusive."""
    best = (0, 0, 0, -1, -1)
    fx = {x: i for i, x in enumerate(xs)}
    for y1i in range(len(ys)):
        ok = [True] * len(xs)       # column x is free in every row y1..y2
        for y2i in range(y1i, len(ys)):
            y2 = ys[y2i]
            run = 0
            for x in xs:
                i = fx[x]
                ok[i] = ok[i] and (x, y2) in free
                run = run + 1 if ok[i] else 0
                h = y2i - y1i + 1
                if run >= side and h >= side and run * h > best[0]:
                    best = (run * h, x - run + 1, ys[y1i], x, y2)
            if not any(ok):
                break
    return best


# --- build -----------------------------------------------------------------------------------

def planned_tiles():
    """Tiles every plan in plans/ reserves."""
    from .oil import footprint
    from .layout import PLANS
    out = set()
    for q in sorted(PLANS.glob("*.json")):
        try:
            data = json.loads(q.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for e in data.get("entities", []):
            out.update(footprint(e))
    return out


def build(offline=False):
    db = connect()
    ch = charted(db) if offline else fetch_charted(db)
    if not ch:
        ch = fetch_charted(db)
    ns = nests(db)
    ore = {}
    for x, y, name, amount in db.execute("select x, y, name, amount from resource"):
        ore[(x, y)] = (name, amount)
    water = {(x, y) for x, y in db.execute("select x, y from water")}
    cliffs, trees, ours, enemy = Counter(), Counter(), Counter(), Counter()
    cliff_pts, tree_pts = [], []
    for name, kind, force, x, y in db.execute("select name, type, force, x, y from entity"):
        c = chunk_of(x, y)
        if kind == "cliff":
            cliffs[c] += 1
            cliff_pts.append((x, y))
        elif kind == "tree":
            trees[c] += 1
            tree_pts.append((x, y))
        elif force == "player":
            ours[c] += 1
        elif force == "enemy":
            enemy[c] += 1
    now = int(time.time())
    rows = []

    def near_uncharted(tiles):
        cs = {chunk_of(x + dx, y + dy) for x, y in tiles for dx in (-3, 0, 3) for dy in (-3, 0, 3)}
        return any(c not in ch for c in cs)

    def count_in(points, box, margin=0):
        x1, y1, x2, y2 = box
        return sum(1 for x, y in points if x1 - margin <= x < x2 + margin and y1 - margin <= y < y2 + margin)

    # ore patches
    by_name = defaultdict(set)
    for t, (name, _) in ore.items():
        if name != "crude-oil":
            by_name[name].add(t)
    for name, tiles in by_name.items():
        for g in flood(tiles, 2):
            if len(g) < 20:
                continue
            xs, ys = [p[0] for p in g], [p[1] for p in g]
            box = (min(xs), min(ys), max(xs) + 1, max(ys) + 1)
            amount = sum(ore[p][1] for p in g)
            cx, cy = sum(xs) / len(g), sum(ys) / len(g)
            n, nd = nearest_nest((cx, cy), ns, box)
            w = sum(1 for x in range(box[0], box[2]) for y in range(box[1], box[3]) if (x, y) in water)
            cl = count_in(cliff_pts, box, 2)
            tr = count_in(tree_pts, box)
            drills = max(1, len(g) // DRILL_TILES)
            partial = near_uncharted(g)
            note = []
            if partial:
                note.append("continues into uncharted ground")
            if cl:
                note.append(f"{cl} cliffs")
            if w:
                note.append(f"{w} water tiles in its box")
            if nd < 80:
                note.append("nest too close: clear it first")
            rows.append(["ore", name, len(g), amount, cx, cy, *box, math.dist((cx, cy), BASE), bearing(cx, cy),
                         nd, n and n["x"], n and n["y"], n and n["spawners"], w, cl, tr, drills, drills * DRILL_RATE,
                         int(partial), "; ".join(note)])
    # oil fields: wells within 48 tiles
    wells = {t for t, (name, _) in ore.items() if name == "crude-oil"}
    for g in flood(wells, 48):
        xs, ys = [p[0] for p in g], [p[1] for p in g]
        box = (min(xs) - 1, min(ys) - 1, max(xs) + 2, max(ys) + 2)
        amount = sum(ore[p][1] for p in g)
        cx, cy = sum(xs) / len(g), sum(ys) / len(g)
        n, nd = nearest_nest((cx, cy), ns, box)
        rate = sum(ore[p][1] / WELL_FULL * 10 for p in g)  # crude/s now
        partial = near_uncharted(g)
        rows.append(["oil", "crude-oil", len(g), amount, cx, cy, *box, math.dist((cx, cy), BASE), bearing(cx, cy),
                     nd, n and n["x"], n and n["y"], n and n["spawners"], 0, count_in(cliff_pts, box, 4),
                     count_in(tree_pts, box), len(g), rate * 60, int(partial),
                     f"{rate:.1f}/s now, floor {len(g) * 2}/s" + ("; continues into uncharted ground" if partial else "")])
    # lakes: 4-neighbour water bodies
    todo = set(water)
    while todo:
        start = todo.pop()
        g, frontier = {start}, [start]
        while frontier:
            x, y = frontier.pop()
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n in todo:
                    todo.discard(n)
                    g.add(n)
                    frontier.append(n)
        if len(g) < 40:
            continue
        xs, ys = [p[0] for p in g], [p[1] for p in g]
        box = (min(xs), min(ys), max(xs) + 1, max(ys) + 1)
        shore = [p for p in g if any(q not in water for q in ((p[0] + 1, p[1]), (p[0] - 1, p[1]), (p[0], p[1] + 1), (p[0], p[1] - 1)))]
        sp = min(shore, key=lambda p: math.dist(p, BASE))
        cx, cy = sum(xs) / len(g), sum(ys) / len(g)
        n, nd = nearest_nest(sp, ns)
        rows.append(["water", "water", len(g), len(shore), cx, cy, *box, math.dist(sp, BASE), bearing(*sp),
                     nd, n and n["x"], n and n["y"], n and n["spawners"], len(g), count_in(cliff_pts, box), 0,
                     0, 0, int(near_uncharted(shore)), f"shore point nearest the base ({sp[0]},{sp[1]}); {len(shore)} shore tiles"])
    # free sites: whole charted chunks with no ore, water, cliff, building, plan or enemy
    reserved = Counter(chunk_of(x, y) for x, y in planned_tiles())
    ore_c = Counter(chunk_of(*t) for t in ore)
    water_c = Counter(chunk_of(*t) for t in water)
    # Only chunks world.db has seen count (a chunk charted after the last `bin/world scan --all`
    # has no rows yet); chunk centres within 80 tiles of a nest are left out.
    seen = scanned(db)
    # Trees, rocks, a few cliffs (cliff explosives) and a puddle (landfill) are fine; ore and buildings are not.
    free = {c for c in ch & seen if not (ore_c[c] or water_c[c] > 50 or cliffs[c] > 3 or ours[c] or enemy[c] or reserved[c])
            and all(math.dist(((c[0] + .5) * CHUNK, (c[1] + .5) * CHUNK), (n["x"], n["y"])) >= 80 for n in ns)}
    if ch:
        xs = list(range(min(c[0] for c in ch), max(c[0] for c in ch) + 1))
        ys = list(range(min(c[1] for c in ch), max(c[1] for c in ch) + 1))
        left = set(free)
        for _ in range(12):
            area, x1, y1, x2, y2 = largest_rect(left, xs, ys)
            if area < 9:
                break
            cells = {(x, y) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)}
            left -= cells
            box = (x1 * CHUNK, y1 * CHUNK, (x2 + 1) * CHUNK, (y2 + 1) * CHUNK)
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            n, nd = nearest_nest((cx, cy), ns, box)
            tr = sum(trees[c] for c in cells)
            cl = sum(cliffs[c] for c in cells)
            wt = sum(water_c[c] for c in cells)
            w, h = x2 - x1 + 1, y2 - y1 + 1
            rows.append(["site", f"{w}x{h} chunks", area * CHUNK * CHUNK, area, cx, cy, *box,
                         box_dist(BASE, box), bearing(cx, cy), nd, n and n["x"], n and n["y"], n and n["spawners"],
                         wt, cl, tr, 0, 0, int(any((x, y) not in ch for x in range(x1 - 1, x2 + 2) for y in range(y1 - 1, y2 + 2))),
                         f"{w * CHUNK}x{h * CHUNK} tiles; {tr} trees, {cl} cliffs, {wt} water tiles to clear"
                         + ("; nest within 150" if nd < 150 else "")])
    with db:
        db.execute("delete from patch")
        for i, r in enumerate(rows, 1):
            db.execute("insert into patch values (" + ",".join("?" * 25) + ")", [i, *r, now])
        db.execute("insert or replace into meta values ('atlas_built', ?)", (str(now),))
    kinds = Counter(r[0] for r in rows)
    print(f"charted chunks {len(ch)}; nests {len(ns)}; patch table: " + ", ".join(f"{k} {v}" for k, v in kinds.items()))
    return db


# --- reports ---------------------------------------------------------------------------------

def rows(db, kind, where="", order="amount desc"):
    cols = [d[1] for d in db.execute("pragma table_info(patch)")]
    return [dict(zip(cols, r)) for r in db.execute(f"select * from patch where kind = ? {where} order by {order}", (kind,))]


def need_built(db):
    if not db.execute("select count(*) from patch").fetchone()[0]:
        raise SystemExit("the patch table is empty: run bin/atlas build first")


def report_patches(db, only=None):
    need_built(db)
    ps = rows(db, "ore", "and name = ?" if only else "", "amount desc") if not only else \
        [r for r in rows(db, "ore") if r["name"] == only]
    totals = defaultdict(lambda: [0, 0, 0.0])
    print(" id ore         amount   tiles drills ore/min  centre        dist dir  nest(dist,spawners)  notes")
    for r in ps:
        t = totals[r["name"]]
        t[0] += r["amount"]
        t[1] += r["drills"]
        t[2] += r["per_min"]
        nest = f"{r['nest_dist']:4.0f} ({r['nest_spawners']})" if r["nest_x"] is not None else "  -"
        print(f"{r['id']:3} {r['name']:10} {r['amount']:9,} {r['tiles']:6} {r['drills']:5} {r['per_min']:7,.0f}  "
              f"({r['cx']:5.0f},{r['cy']:5.0f}) {r['dist']:5.0f} {r['bearing']:4} {nest:>12}        {r['note']}")
    print()
    for name, (a, d, m) in sorted(totals.items(), key=lambda kv: -kv[1][0]):
        print(f"total {name:10} {a:11,}  drills {d:4}  {m:7,.0f}/min  ({a / m / 60:.1f} h at that rate)")


def report_oil(db):
    need_built(db)
    total = 0
    print(" id wells amount     crude/min  centre        dist dir  nest(dist,spawners)  notes")
    for r in rows(db, "oil"):
        total += r["per_min"]
        print(f"{r['id']:3} {r['tiles']:5} {r['amount']:9,} {r['per_min']:9,.0f}  ({r['cx']:5.0f},{r['cy']:5.0f}) "
              f"{r['dist']:5.0f} {r['bearing']:4} {r['nest_dist']:6.0f} ({r['nest_spawners']})   {r['note']}")
    print(f"total crude now {total / 60:.0f}/s ({total:,.0f}/min); every well falls to 2/s (20%)")


def report_water(db):
    need_built(db)
    print(" id tiles  shore centre        box                     dist dir  nest  notes")
    for r in rows(db, "water", order="tiles desc"):
        print(f"{r['id']:3} {r['tiles']:6} {r['amount']:5} ({r['cx']:5.0f},{r['cy']:5.0f}) "
              f"({r['x1']},{r['y1']})-({r['x2']},{r['y2']})".ljust(58) +
              f"{r['dist']:5.0f} {r['bearing']:4} {r['nest_dist']:5.0f}  {r['note']}"
              + ("; lake goes on into uncharted ground" if r["partial"] else ""))
    print("one offshore pump = 1,200 water/s (enough for 60 boilers' steam or 2 refinery blocks)")


def report_sites(db):
    need_built(db)
    print(" id size         tiles      box                          from base dir  nest(dist)  notes")
    for r in rows(db, "site", order="tiles desc"):
        print(f"{r['id']:3} {r['name']:12} {r['tiles']:9,}  ({r['x1']},{r['y1']})-({r['x2']},{r['y2']})".ljust(66) +
              f"{r['dist']:5.0f} {r['bearing']:4} {r['nest_dist']:6.0f}    {r['note']}"
              + ("; touches uncharted ground" if r["partial"] else ""))
    print("free = every chunk in the box is charted (and in world.db), has no ore, building, planned entity or enemy, "
          "at most 3 cliffs and 50 water tiles, and its centre is 80+ tiles from every nest")


# --- radars ----------------------------------------------------------------------------------

def radars(db, planned=False):
    """Radar centres: standing (world.db) and, with planned=True, also in plans/."""
    out = [(x, y) for x, y in db.execute("select x, y from entity where name = 'radar' and force = 'player'")]
    if planned:
        from .layout import PLANS
        for q in sorted(PLANS.glob("*.json")):
            for e in json.loads(q.read_text(encoding="utf-8")).get("entities", []):
                if e["item"] == "radar" and not any(math.dist((e["x"], e["y"]), r) < 2 for r in out):
                    out.append((e["x"], e["y"]))
    return out


def coverage(points, r=RADAR_SECTOR):
    out = set()
    for x, y in points:
        cx, cy = chunk_of(x, y)
        out.update((cx + i, cy + j) for i in range(-r, r + 1) for j in range(-r, r + 1))
    return out


def radar_report(db, write=False):
    ch = charted(db)
    standing = radars(db)
    cover = coverage(standing)
    backlog = cover - ch
    print(f"radar: sector scan {RADAR_SECTOR} chunks ({RADAR_SECTOR * CHUNK} tiles) each way, square; always-visible "
          f"{RADAR_NEARBY} chunks; one sector per {RADAR_SECONDS:.0f} s at full power (10 MJ, 300 kW)")
    print(f"standing radars {len(standing)}: union of their ranges {len(cover)} chunks, charted {len(ch & cover)}, "
          f"backlog {len(backlog)} chunks")
    # Measured 2026-12-19: the 9 radars charted 41 new chunks in 161 s = one per radar per 33 s,
    # so radars with overlapping ranges split the uncharted chunks between them.
    print(f"  backlog takes about {len(backlog) * RADAR_SECONDS / 60 / max(1, len(standing)):.0f} min "
          f"(each radar charts its own next chunk every {RADAR_SECONDS:.0f} s; measured)")
    print(f"charted chunks outside every radar's range: {len(ch - cover)} (walks); total charted {len(ch)}")
    return ch, standing, cover


def radar_sites(db, ch, cover, count=5, write=False):
    """The next ring: radars hung on standing or planned poles, or at the end of a big-pole line,
    chosen greedily for new chunks per pole. Writes plans/radar-2-*.json with write=True."""
    from .oil import PROTOS, footprint
    from .layout import PLANS
    ns = nests(db)
    w = world.World()
    reserved = planned_tiles()
    poles = []  # (x, y, wire, supply, owner)
    for name, x, y in db.execute("select name, x, y from entity where type = 'electric-pole' and force = 'player'"):
        p = PROTOS.entity(name)
        poles.append((x, y, p["wire"], p["supply"], "standing"))
    for q in sorted(PLANS.glob("*.json")):
        if q.stem.startswith("radar-2"):
            continue
        for e in json.loads(q.read_text(encoding="utf-8")).get("entities", []):
            if e["item"].endswith("electric-pole"):
                p = PROTOS.entity(e["item"])
                poles.append((e["x"], e["y"], p["wire"], p["supply"], q.stem))
    big = PROTOS.entity("big-electric-pole")
    reach = big["wire"] - 2   # a little slack: pole centres move when a tile is blocked
    known = ch | cover
    taken = set(reserved)

    def safe(p, margin):
        return all(math.dist(p, (n["x"], n["y"])) >= margin for n in ns)

    def gain(x, y, done):
        cx, cy = chunk_of(x, y)
        cells = [(cx + i, cy + j) for i in range(-RADAR_SECTOR, RADAR_SECTOR + 1) for j in range(-RADAR_SECTOR, RADAR_SECTOR + 1)]
        return sum(1 for c in cells if c not in done)

    def tiles_ok(ts):
        return all(t not in taken and w.buildable(*t) and t not in w.ore for t in ts)

    def place_big(x, y):
        """A free 2x2 spot for a big pole near (x, y); its centre is on a tile corner."""
        for r in range(0, 5):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    px, py = round(x) + dx, round(y) + dy
                    ts = [(px - 1, py - 1), (px, py - 1), (px - 1, py), (px, py)]
                    if tiles_ok(ts):
                        return (px, py)
        return None

    def radar_next_to(px, py, supply, size):
        """A radar centre whose box meets the pole's supply area, not on the pole."""
        best = None
        for dx in range(-6, 7):
            for dy in range(-6, 7):
                rx, ry = math.floor(px) + dx + 0.5, math.floor(py) + dy + 0.5
                if not (rx - 1.5 < px + supply and rx + 1.5 > px - supply and ry - 1.5 < py + supply and ry + 1.5 > py - supply):
                    continue
                ts = footprint({"item": "radar", "x": rx, "y": ry})
                pole_ts = {(math.floor(px - size / 2) + i, math.floor(py - size / 2) + j) for i in range(size) for j in range(size)}
                if pole_ts & set(ts) or not tiles_ok(ts):
                    continue
                d = math.dist((rx, ry), (px, py))
                if not best or d < best[0]:
                    best = (d, rx, ry)
        return best and best[1:]

    def line(src, dst):
        """Big poles from pole src (x, y, wire) to near dst; None if blocked or near a nest."""
        out, here, first = [], src[:2], min(src[2], big["wire"])
        total = math.dist(here, dst)
        step_first = first - 1.5
        pos = 0.0
        while True:
            left = math.dist(here, dst)
            if left < 1:
                break
            step = min(step_first if not out else reach, left)
            t = step / left
            target = (here[0] + (dst[0] - here[0]) * t, here[1] + (dst[1] - here[1]) * t)
            p = place_big(*target)
            limit = first if not out else big["wire"]
            if not p or math.dist(p, here) > limit or not safe(p, 90):
                return None
            out.append(p)
            for t_ in [(p[0] - 1, p[1] - 1), (p[0], p[1] - 1), (p[0] - 1, p[1]), (p[0], p[1])]:
                taken.add(t_)
            here = p
            pos += step
            if pos > total + 60:
                return None
        return out

    chosen, done, bad = [], set(known), set()
    # Candidates: (a) next to an existing/planned pole; (b) a big-pole line toward a ring point.
    tries = 0
    while len(chosen) < count and tries < 60:
        tries += 1
        best = None
        for x, y, wire, supply, owner in poles:
            if math.dist((x, y), BASE) < 250 or not safe((x, y), 100):
                continue
            g = gain(x, y, done)
            if g and (not best or g > best[0]):
                best = (g, "pole", (x, y, wire, supply, owner))
        for i in range(16):
            a = math.radians(i * 22.5)
            for rad in (320, 400, 480):
                dst = (BASE[0] + rad * math.sin(a), BASE[1] - rad * math.cos(a))
                if (i, rad) in bad or not safe(dst, 110):
                    continue
                g = gain(*dst, done)
                src = min(poles, key=lambda p: math.dist(p[:2], dst))
                n_poles = math.dist(src[:2], dst) / reach + 1 + (5 if src[4] != "standing" else 0)
                score = g / (1 + n_poles / 10)  # a big pole is cheap (5 steel) but each is a build step far out
                if best and best[1] == "pole" and score <= best[0]:
                    continue
                if not best or score > best[0]:
                    best = (score, "line", (src, dst, (i, rad)))
        if not best or best[0] < 60:
            break
        if best[1] == "pole":
            x, y, wire, supply, owner = best[2]
            size = 2 if PROTOS.entity("big-electric-pole") and wire >= 30 else 1
            spot = radar_next_to(x, y, supply, size)
            if not spot:
                poles.remove(best[2])
                continue
            ents = [{"item": "radar", "x": spot[0], "y": spot[1]}]
            via = f"hung on a pole of {owner} at ({x}, {y})" + (" (powered once that plan stands)" if owner != "standing" else "")
        else:
            src, dst, key = best[2]
            ps = line(src, dst)
            if not ps and "-v" in sys.argv:
                print(f"  line {src[:2]} -> ({dst[0]:.0f},{dst[1]:.0f}) blocked")
            if not ps:
                bad.add(key)
                continue
            px, py = ps[-1]
            spot = radar_next_to(px, py, big["supply"], 2)
            if not spot:
                bad.add(key)
                continue
            ents = [{"item": "big-electric-pole", "x": p[0], "y": p[1]} for p in ps]
            ents.append({"item": "radar", "x": spot[0], "y": spot[1]})
            via = (f"{len(ps)} big poles from the {src[4]} pole at ({src[0]}, {src[1]})"
                   + (" (powered once that plan stands)" if src[4] != "standing" else ""))
            for p in ps:
                poles.append((p[0], p[1], big["wire"], big["supply"], "radar-2"))
        for t in (t for e in ents for t in footprint(e)):
            taken.add(t)
        new = gain(spot[0], spot[1], done)
        done |= coverage([spot])
        chosen.append({"radar": spot, "entities": ents, "via": via, "new": new,
                       "dir": bearing(*spot), "dist": math.dist(spot, BASE)})
    for i, c in enumerate(chosen, 1):
        c["name"] = f"radar-2-{c['dir'].lower()}"
        nb = sum(1 for e in c["entities"] if e["item"] == "big-electric-pole")
        print(f"{c['name']:14} radar ({c['radar'][0]}, {c['radar'][1]})  {c['dist']:4.0f} tiles {c['dir']:3}  "
              f"+{c['new']} new chunks ({c['new'] * RADAR_SECONDS / 3600:.1f} h of scanning); {c['via']}; "
              f"big poles {nb}")
        if write:
            plan = {"name": c["name"],
                    "description": f"A radar {c['dist']:.0f} tiles {c['dir']} of the base for the megabase survey "
                                   f"(+{c['new']} chunks); {c['via']}. Generated by bin/atlas radar --write.",
                    "entities": c["entities"]}
            write_atomic(PLANS / f"{c['name']}.json", json.dumps(plan, indent=1) + "\n")
    if write:
        for q in PLANS.glob("radar-2*.json"):
            if q.stem not in {c["name"] for c in chosen}:
                q.unlink()
    return chosen


# --- coarse map ------------------------------------------------------------------------------

def draw_map(db):
    ch = charted(db)
    cover = coverage(radars(db))
    ns = nests(db)
    rs = {chunk_of(*r) for r in radars(db)}
    ore_c = defaultdict(Counter)
    for x, y, name, amount in db.execute("select x, y, name, amount from resource"):
        ore_c[chunk_of(x, y)][name] += amount
    water_c = Counter(chunk_of(x, y) for x, y in db.execute("select x, y from water"))
    ours = Counter(chunk_of(x, y) for x, y in db.execute("select x, y from entity where force = 'player'"))
    nest_c = {chunk_of(n["x"], n["y"]) for n in ns}
    allc = ch | cover
    x1, x2 = min(c[0] for c in allc) - 2, max(c[0] for c in allc) + 2
    y1, y2 = min(c[1] for c in allc) - 2, max(c[1] for c in allc) + 2
    print("one character per chunk (32 tiles).  X nest  R radar  # our buildings  i c k s O ore/oil  ~ lake  "
          ". charted  : uncharted, inside a standing radar's range (comes by itself)  (blank) uncharted")
    print(f"x chunks {x1}..{x2} (tiles {x1 * 32}..{x2 * 32 + 31}); the base centre (0,-60) is chunk (0,-2)")
    for cy in range(y1, y2 + 1):
        row = []
        for cx in range(x1, x2 + 1):
            c = (cx, cy)
            if c in nest_c:
                g = "X"
            elif c in rs:
                g = "R"
            elif c in ore_c and ore_c[c]:
                g = GLYPH.get(ore_c[c].most_common(1)[0][0], "?")
            elif water_c[c] > 300:
                g = "~"
            elif ours[c] > 4:
                g = "#"
            elif c in ch:
                g = "."
            elif c in cover:
                g = ":"
            else:
                g = " "
            row.append(g)
        print(f"{cy * 32:6} " + "".join(row))


# --- scout walks -----------------------------------------------------------------------------

def scout_plan(db, count=40, block=4, tour=4):
    """Blocks of block x block chunks outside what is charted and what the standing radars will
    chart, inside the box where bin/threat knows every nest; ordered as tours of `tour` walks
    that start and end at the base, each walk ending inside its block (where the next starts)."""
    from . import scout
    ch = charted(db)
    cover = coverage(radars(db))
    expected = ch | cover
    ns = nests(db)
    nxy = [(n["x"], n["y"]) for n in ns]
    # Nests are known inside bin/threat's box around spawn and on charted ground (world.db). A chunk
    # is walked only if every chunk within 3 (96 tiles) of it is known: no nest can hide nearby.
    lim = NEST_KNOWN // CHUNK
    def known(c):
        return c in ch or (-lim <= c[0] < lim and -lim <= c[1] < lim)
    def eligible(c):
        return all(known((c[0] + i, c[1] + j)) for i in range(-3, 4) for j in range(-3, 4))
    leads = [(r["cx"], r["cy"], r["name"], r["amount"]) for r in rows(db, "ore") + rows(db, "oil") if r["partial"]]
    blocks = []
    lo = min([c[0] for c in ch] + [c[1] for c in ch] + [-lim]) - 6
    hi = max([c[0] for c in ch] + [c[1] for c in ch] + [lim]) + 6
    lo -= lo % block
    for bx in range(lo, hi, block):
        for by in range(lo, hi, block):
            cells = [(bx + i, by + j) for i in range(block) for j in range(block)]
            todo = [c for c in cells if c not in expected and eligible(c)
                    and all(math.dist(scout.centre(c), n) >= CLEARANCE + 8 for n in nxy)]
            if len(todo) < 3:
                continue
            # bin/scout go visits every uncharted chunk of its AREA: cut the rectangle down to the
            # todo chunks' box, then drop edge rows/columns holding a chunk that is not safe to walk.
            x1, x2 = min(c[0] for c in todo), max(c[0] for c in todo)
            y1, y2 = min(c[1] for c in todo), max(c[1] for c in todo)
            bad = lambda c: c not in ch and not eligible(c)
            while x1 <= x2 and y1 <= y2:
                edges = {"x1": [(x1, y) for y in range(y1, y2 + 1)], "x2": [(x2, y) for y in range(y1, y2 + 1)],
                         "y1": [(x, y1) for x in range(x1, x2 + 1)], "y2": [(x, y2) for x in range(x1, x2 + 1)]}
                worst = max(edges, key=lambda k: sum(map(bad, edges[k])))
                if not any(bad((x, y)) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)):
                    break
                if not sum(map(bad, edges[worst])):
                    x1 += 1     # a bad chunk inside: should not happen with eligible() being monotone
                    continue
                if worst == "x1": x1 += 1
                elif worst == "x2": x2 -= 1
                elif worst == "y1": y1 += 1
                else: y2 -= 1
            todo = [c for c in todo if x1 <= c[0] <= x2 and y1 <= c[1] <= y2]
            if len(todo) < 3:
                continue
            area = (x1 * CHUNK, y1 * CHUNK, (x2 + 1) * CHUNK, (y2 + 1) * CHUNK)
            mid = ((area[0] + area[2]) / 2, (area[1] + area[3]) / 2)
            lead = [l for l in leads if math.dist(l[:2], mid) < 200]
            blocks.append({"area": area, "mid": mid, "todo": todo, "lead": lead})
    out, left = [], list(blocks)
    while left and len(out) < count:
        trip, here = [], HOME
        while left and len(trip) < tour:
            def cost(b):
                # the first walk of a tour: nearest to home, leads (patches cut by the chart) first
                return math.dist(here, b["mid"]) / (1 + 0.5 * len(b["lead"])) / len(b["todo"]) ** 0.5
            b = min(left, key=cost) if not trip else min(left, key=lambda b: math.dist(here, b["mid"]))
            left.remove(b)
            targets = [scout.centre(c) for c in b["todo"]]
            end = min(targets, key=lambda t: math.dist(t, b["mid"]))
            near = [o for o in left if math.dist(end, o["mid"]) < HOP]
            last = len(trip) == tour - 1 or not near
            if last:
                end = HOME
            line, length, lost = scout.plan_route(here, targets, end, nxy, CLEARANCE)
            b.update(home=end, start=here, length=length, lost=lost)
            trip.append(b)
            here = end
            if last:
                break
        out.extend(trip)
    return out, nxy


def scout_lines(plan):
    lines = []
    for i, b in enumerate(plan, 1):
        x1, y1, x2, y2 = b["area"]
        hx, hy = b["home"]
        lead = ("; near " + ", ".join(f"{l[2]} cut by the chart at ({l[0]:.0f},{l[1]:.0f})" for l in b["lead"][:2])) if b["lead"] else ""
        lines.append(f"# {i}: {bearing(*b['mid'])} {math.dist(b['mid'], BASE):.0f} tiles out, {len(b['todo'])} chunks, "
                     f"from ({b['start'][0]:.0f},{b['start'][1]:.0f}) {b['length']:.0f} tiles ~{b['length'] / SCOUT_SPEED / 60:.1f} min"
                     + (" -> back at base" if (hx, hy) == HOME else "") + lead)
        lines.append(f"bin/scout go {x1} {y1} {x2} {y2} --home {hx:.0f} {hy:.0f} --player Claude --scan {x1} {y1} {x2} {y2}")
    return lines


def write_scout(db, count):
    plan, _ = scout_plan(db, count)
    head = ["# Scout walks for the megabase survey (bin/atlas scout). Run in order: each walk starts where the",
            "# previous one ended (its --home); a tour of up to 4 ends back at the base (-40,-150). Clearance 72 from every",
            "# nest bin/threat knows (spawners within 700 of spawn). Areas the standing radars will chart are skipped.",
            f"# generated {time.strftime('%Y-%m-%d %H:%M')}, {len(plan)} walks", ""]
    text = "\n".join(head + scout_lines(plan)) + "\n"
    write_atomic(SCOUT_PLAN, text)
    print(text)
    return plan


def scout_check(db, n):
    """Dry run of the first n walks as a chain, with live nests and chunk flags (cheap reads)."""
    from . import scout
    plan, _ = scout_plan(db, max(n, 10))
    live = scout.nests_now()
    total = 0.0
    for i, b in enumerate(plan[:n], 1):
        chunks = scout.chunks_of(b["area"])
        flags, _ = scout.poll(chunks)
        todo = [c for c in chunks if not flags[c]]
        targets = [scout.centre(c) for c in todo]
        line, length, lost = scout.plan_route(b["start"], targets, b["home"], live, CLEARANCE)
        worst = min((scout.seg_dist(nn, a, c) for a, c in zip(line, line[1:]) for nn in live), default=math.inf)
        total += length
        print(f"{i:2}: {b['area']} from ({b['start'][0]:.0f},{b['start'][1]:.0f}) to ({b['home'][0]:.0f},{b['home'][1]:.0f}): "
              f"{len(todo)} uncharted chunks, {length:.0f} tiles ~{length / SCOUT_SPEED / 60:.1f} min, "
              f"closest nest {worst:.0f}" + (f", left out {len(lost)}" if lost else ""))
    print(f"first {n}: {total:.0f} tiles, ~{total / SCOUT_SPEED / 60:.0f} min of walking")


# --- megabase needs --------------------------------------------------------------------------

# Raw needs per minute for every pack at 90/min + a satellite rocket every 12 min (bin/outposts targets:
# steel furnaces, advanced oil, assembling-machine-2, no modules, no mining productivity).
NEED90 = {"iron-ore": 12746, "copper-ore": 11529, "stone": 1950, "coal": 5627, "crude-oil": 32172}
POWER90 = 197  # MW


def need_report(db):
    need_built(db)
    have = defaultdict(lambda: [0, 0.0, 0])
    for r in rows(db, "ore") + rows(db, "oil"):
        h = have[r["name"]]
        h[0] += r["amount"]
        h[1] += r["per_min"]
        h[2] += 1
    print("ore/min; 'charted max' = every charted patch mined at once (1 drill per 18 tiles, 30/min each, no productivity);")
    print("crude = today's yield of every charted well (it falls to 20%). 'x' = how many times the charted maximum the need is.")
    print(f"{'':11} {'charted':>11} {'max/min':>8} | {'90 SPM':>8} {'300 SPM':>8} {'1000 SPM':>9} | {'x90':>4} {'x300':>5} {'x1000':>6} | "
          f"{'drills@1000':>11} | charted lasts at 300 / 1000")
    for name, n90 in NEED90.items():
        a, m, k = have[name]
        n300, n1000 = n90 * 300 / 90, n90 * 1000 / 90
        oil = name == "crude-oil"
        unit = 600 if oil else DRILL_RATE   # a pumpjack at 100% = 600/min
        lasts = "yield, not stock" if oil else f"{a / n300 / 60:.1f} h / {a / n1000 / 60:.1f} h"
        print(f"{name:11} {a:11,} {m:8,.0f} | {n90:8,.0f} {n300:8,.0f} {n1000:9,.0f} | {n90 / m:4.0f} {n300 / m:5.0f} {n1000 / m:6.0f} | "
              f"{n1000 / unit:7,.0f} {'pumpjacks' if oil else 'drills':9} | {lasts}")
    print(f"{'uranium':11} {have['uranium-ore'][0]:10,} {'':9} {have['uranium-ore'][2]:7} | none charted: nuclear power needs a find")
    print(f"power        90 SPM {POWER90} MW, 300 SPM {POWER90 * 300 / 90:,.0f} MW, 1000 SPM {POWER90 * 1000 / 90:,.0f} MW "
          f"(= {POWER90 * 1000 / 90 / 1.8:,.0f} boilers or {POWER90 * 1000 / 90 / 0.042:,.0f} solar panels by day-average)")


# --- main ------------------------------------------------------------------------------------

def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    cmd = args[0]
    if cmd == "build":
        build(offline="--offline" in args)
        return
    db = connect()
    if cmd == "patches":
        report_patches(db, args[1] if len(args) > 1 else None)
    elif cmd == "oil":
        report_oil(db)
    elif cmd == "water":
        report_water(db)
    elif cmd == "sites":
        report_sites(db)
    elif cmd == "map":
        draw_map(db)
    elif cmd == "radar":
        ch, standing, cover = radar_report(db)
        cover_planned = coverage(radars(db, planned=True))
        print(f"with the radars already in plans/: union {len(cover_planned)} chunks")
        print()
        radar_sites(db, ch, cover_planned, write="--write" in args)
    elif cmd == "scout":
        write_scout(db, int(args[1]) if len(args) > 1 else 40)
    elif cmd == "scout-check":
        scout_check(db, int(args[1]) if len(args) > 1 else 10)
    elif cmd == "need":
        need_report(db)
    else:
        sys.exit(__doc__)
